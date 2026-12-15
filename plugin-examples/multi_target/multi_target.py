"""Multi-target tracking: several moving targets in one sequence, each with its own trajectory.

The trajectory model is moving_target's, offered by that plugin as the
``moving_target_model`` service: exposure mid-times, the straight-line and
curve models, robust fitting, tangent-plane sky coordinates and search radii
work as they do there. Measurements come from sep_centroid.

This plugin takes over moving_target's M, Shift+M and HUD while its mode is on
(1.1.0); "多目标模式" or the panels switch back to the single track, and the
positions go along. The settings are moving_target's, shared by both modes,
except whether target names are drawn.

Each target keeps at most one position per file and has its own model. Two
targets never share a source: a click on a source another target holds moves
it, and when two targets find the same source on a frame (their tracks
crossing), neither takes it, because the blended centroid would pull both
tracks. SEP measurements (Q) join a target only when they fall in exactly one
target's search radius on a frame where it has no position yet. After
batch tracking, positions far off their target's track are taken out
(or given to the target they fit) and the frame is searched again.

Frames without a celestial WCS of their own take the one altaz_radec derives
from the alt-az pointing, through moving_target's header cache (1.2.0): each
position then has its RA/Dec, azimuth and elevation, and tracks can be fitted
on the sky.

Pixel positions are zero-based pixel centres, as in the plugin API.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import itertools
import json
import logging
import math
from pathlib import Path

import numpy as np
from PySide6.QtCore import QAbstractTableModel, QItemSelectionModel, QModelIndex, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QFont, QGuiApplication, QIcon, QKeySequence, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QTableView,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

LOG = logging.getLogger("astroview_lite.multi_target")
TITLE = "多目标轨迹"
SETTINGS_KEY = "tracks/v1"
PANEL_POS_KEY = "panel_pos"

# Target colours: apart on dark and grey images, and from the status colours moving_target uses for
# unticked (grey), outlier (red) and re-detected (light blue, dashed) positions.
PALETTE = ("#33dd55", "#ffaa28", "#d77cff", "#ffe14d", "#26c6da", "#ff6fae", "#a5d65a", "#8c9eff")
TRACK_ALPHA = 160
OTHER_ALPHA = 190
OTHER_MARKS = 12  # at most this many rings per target for its positions on other frames
HUD_TARGETS = 8  # target rows in the HUD; the panel lists all
LABEL_CLUSTER = 12.0  # image px: names of targets closer than this are stacked
LABEL_STEP = 15.0  # screen px between stacked names
SAME_SOURCE = 1.5  # px: centroids closer than this (or than the target's half-light radius) are one source
CACHE_BYTES = 512 * 2 ** 20  # frames kept in memory while tracking every target
NAME_LENGTH = 24
NEW = "new"  # "a new target", as the answer to which target a click belongs to
CLEAN_ROUNDS = 2  # rounds of taking out foreign positions and searching those files again
CONSENSUS_TRIALS = 400  # subsets tried by the least-median-of-squares fit that finds foreign positions
CONSENSUS_FACTOR = 3.0  # positions within this many median distances of that fit are refitted
# Polynomial degree for that search: straight models (and the curved line) are judged by low-degree curves.
CONSENSUS_DEGREE = {"auto": 1, "linear": 1, "line_accel": 2, "quadratic": 2, "cubic": 3}


def nearest_gaps(times: np.ndarray, anchors: np.ndarray) -> np.ndarray:
    """Distance from each of ``times`` to the nearest of the sorted ``anchors``; inf for NaN times."""
    gaps = np.full(len(times), np.inf)
    known = np.isfinite(times)
    if len(anchors) and known.any():
        t = times[known]
        i = np.searchsorted(anchors, t)
        left = anchors[np.clip(i - 1, 0, len(anchors) - 1)]
        right = anchors[np.clip(i, 0, len(anchors) - 1)]
        gaps[known] = np.minimum(np.abs(t - left), np.abs(t - right))
    return gaps


def consensus(times, us, vs, degree: int, trials: int = CONSENSUS_TRIALS) -> np.ndarray:
    """Which positions agree with the track, judged by least median of squares.

    The polynomial of ``degree`` through each of ``trials`` subsets of
    degree + 1 positions (all subsets when there are not more) is scored by
    the median distance of all positions from it; positions within
    CONSENSUS_FACTOR times the best median agree. Unlike least squares, a few
    positions of another source cannot pull it, even at the ends of the track
    where they weigh most. Returns a mask.
    """
    t, u, v = (np.asarray(a, dtype=float) for a in (times, us, vs))
    n, k = len(t), degree + 1
    if n <= k:
        return np.ones(n, dtype=bool)
    half = float(np.ptp(t)) / 2
    design = np.vander((t - t.mean()) / (half if half > 0 else 1.0), k, increasing=True)
    if math.comb(n, k) <= trials:
        subsets = itertools.combinations(range(n), k)
    else:
        rng = np.random.default_rng(0)  # the same answer every time
        subsets = (rng.choice(n, k, replace=False) for _ in range(trials))
    best, distances = math.inf, None
    for subset in subsets:
        rows = design[list(subset)]
        try:
            cu, cv = np.linalg.solve(rows, u[list(subset)]), np.linalg.solve(rows, v[list(subset)])
        except np.linalg.LinAlgError:  # repeated times
            continue
        d = np.hypot(u - design @ cu, v - design @ cv)
        median = float(np.median(d))
        if median < best:
            best, distances = median, d
    if distances is None:
        return np.ones(n, dtype=bool)
    return distances <= max(CONSENSUS_FACTOR * best, 1e-9)


def faded(color: str, alpha: int) -> QColor:
    result = QColor(color)
    result.setAlpha(alpha)
    return result


def swatch(color: str) -> QIcon:
    pixmap = QPixmap(12, 12)
    pixmap.fill(QColor(color))
    return QIcon(pixmap)


@dataclass(eq=False)
class Target:
    """One moving target: its positions (at most one per file), model, colour and fit."""

    number: int
    name: str
    color: str
    model: str
    positions: dict = field(default_factory=dict)  # Path -> moving_target Position
    dismissed: set = field(default_factory=set)  # files whose position the user removed: not detected again
    crossings: dict = field(default_factory=dict)  # Path -> other targets that found the same source there
    visible: bool = True
    solution: object = None
    version: int = 0  # bumped by every fit
    force_index: bool = False  # a transferred candidate may require file order until the time rules change


@dataclass(frozen=True)
class Row:
    """One file of a target's table: the file list, then marked files no longer in it."""

    number: int | None
    path: Path
    time: object  # FrameTime; None with equal spacing
    position: object
    prediction: object
    residual: float | None
    crossing: str = ""  # names of the targets it crossed on this file, when it has no position there


class FrameCache:
    """Frames read while tracking every target, the most recently used kept within a memory budget."""

    def __init__(self, read, budget: int = CACHE_BYTES):
        self._read = read
        self._budget = budget
        self._frames: OrderedDict = OrderedDict()
        self._bytes = 0
        self.reads = 0
        self.unreadable = set()

    def get(self, path: Path):
        if path in self._frames:
            self._frames.move_to_end(path)
            return self._frames[path]
        self.reads += 1
        try:
            frame = self._read(path)
        except Exception as exc:
            LOG.info("跳过 %s：%s", path, exc)
            self.unreadable.add(path)
            frame = None
        self._frames[path] = frame
        self._bytes += frame[0].nbytes if frame is not None else 0
        while self._bytes > self._budget and len(self._frames) > 1:
            _, old = self._frames.popitem(last=False)
            self._bytes -= old[0].nbytes if old is not None else 0
        return frame


class MultiTargetTracker:
    """The targets of one window: positions, fits, assignment of clicks, detection, overlays, HUD and panel."""

    def __init__(self, context, centroid, m, single):
        self.context = context
        self.centroid = centroid
        self.m = m  # moving_target's module
        self.single = single  # moving_target's tracker: its settings, keys and HUD switch are shared
        self.labels = self._read_labels()
        self.targets: list[Target] = []
        self.active: Target | None = None
        self.linked: Target | None = None  # the target that goes to and comes from the single track
        self._serial = 0
        self.headers = getattr(single, "headers", None) or m.HeaderCache(single.pointing_service)  # shared cache (1.2.2)
        self._times: dict = {}  # (path, HDU, file stamp) -> FrameTime
        self._fit_paths: tuple[Path, ...] = ()
        self._crossed: set = set()
        self.last_clean = (0, 0)  # positions dropped and given to another target by the last track_all
        self._added: list = []  # (target, file, position) detected during track_all
        self.previews: dict = {}  # Target -> winpos search on the frame shown, when it has no position there
        self.panel: TargetPanel | None = None
        self.choose = self._menu_choice  # which target a click belongs to; replaceable in tests
        self.labels_supported = callable(getattr(context.overlay(), "add_text", None))  # AstroView Lite 0.3.2
        self.hud = context.hud()
        self.hud.set_title(TITLE)
        self.hud.on_click(self.open_panel)
        # M, Shift+M and the HUD switch stay moving_target's; while this mode is on they act on the targets.
        panel_action = getattr(single, "panel_action", None)
        self.menu = None
        use_menu = (
            panel_action is not None
            and callable(getattr(context, "add_menu", None))
            and callable(getattr(context, "set_action_in_context_menu", None))
        )
        if use_menu:
            try:
                context.set_action_in_context_menu(panel_action, False)
            except ValueError:
                use_menu = False
        if use_menu:
            self.new_action = context.add_action("标记新目标", lambda: self.start_mark(new=True), name="mark_new",
                                                 needs_image=True, tip="单击移动目标，作为一个新目标（多目标模式）",
                                                 in_context_menu=False)
            self.mode_action = context.add_action("多目标模式", self._mode_triggered, name="mode",
                                                  tip="勾选时 M、Shift+M 和移动目标 HUD 作用于多个目标；取消即回到单目标，"
                                                      "当前目标成为单目标轨迹",
                                                  in_context_menu=False)
            self.menu = context.add_menu("移动目标", tip="移动目标面板、标记新目标与多目标模式切换")
            self.menu.aboutToShow.connect(self._populate_menu)
        else:
            self.new_action = context.add_action("标记新目标", lambda: self.start_mark(new=True), name="mark_new",
                                                 needs_image=True, tip="单击移动目标，作为一个新目标（多目标模式）")
            self.mode_action = context.add_action("多目标模式", self._mode_triggered, name="mode",
                                                  tip="勾选时 M、Shift+M 和移动目标 HUD 作用于多个目标；取消即回到单目标，"
                                                      "当前目标成为单目标轨迹")
        self.mode_action.setCheckable(True)
        self.mode_action.setChecked(False)
        self._show_new_action(False)
        context.on_frame_changed(self._frame_changed)
        if callable(getattr(context, "on_files_changed", None)):
            context.on_files_changed(self._files_changed)
        self.refresh()
        unsubscribe = centroid.subscribe_picks(self._on_sep_pick)
        if hasattr(context, "on_disable"):
            context.on_disable(unsubscribe)
            context.on_disable(lambda: self.panel.close() if self.panel else None)
        parent = context.dialog_parent()
        if parent is not None:
            parent.destroyed.connect(unsubscribe)

    # ------------------------------------------------------------ settings
    def _read_labels(self) -> bool:
        raw = self.context.setting(SETTINGS_KEY)
        try:
            stored = json.loads(raw) if raw is not None else {}
        except (TypeError, ValueError):
            LOG.warning("多目标轨迹设置损坏，恢复默认值")
            stored = {}
        labels = stored.get("labels") if isinstance(stored, dict) else None
        return labels if isinstance(labels, bool) else True

    @property
    def settings(self) -> dict:
        """moving_target's settings (``model`` is the model of new targets) and whether names are drawn."""
        return {**self.single.settings, "labels": self.labels}

    def update_settings(self, changes: dict) -> None:
        changes = dict(changes)
        labels = changes.pop("labels", self.labels)
        if isinstance(labels, bool) and labels != self.labels:
            self.labels = labels
            self.context.set_setting(SETTINGS_KEY, json.dumps({"labels": labels}))
            self.refresh()
        if changes:
            self.single.update_settings(changes)  # calls settings_changed while this mode is on

    def settings_changed(self, changed: set) -> None:
        """moving_target's settings changed while this mode is on."""
        if changed - {"link_sep_picks", "hud", "model", "multi"}:  # predictions or detection changed
            self._times.clear()
            if changed & self.m.TIME_KEYS:  # altaz_radec converts at these exposure times
                self.single.update_world(self.all_positions())
            self._solve_all()
            self._detect_here()
        self.refresh()

    # ----------------------------------------------------------------- mode
    @property
    def on(self) -> bool:
        """Whether this mode is on: the targets are shown and M, Shift+M and the HUD act on them."""
        return self.single.multi is self and self.single.multi_active

    def alive(self) -> bool:
        return self.mode_action.isEnabled()  # the viewer disables a plugin's actions when it switches it off

    def _mode_triggered(self) -> None:
        if not self.single.set_multi(self.mode_action.isChecked()):
            self.mode_action.setChecked(self.on)

    def _populate_menu(self) -> None:
        if self.menu is None:
            return
        self.menu.clear()
        self.menu.addAction(self.single.panel_action)
        if self.on:
            self.menu.addAction(self.new_action)
        self.menu.addSeparator()
        self.menu.addAction(self.mode_action)

    def _show_new_action(self, visible: bool) -> None:
        if self.menu is not None:
            self._populate_menu()
            return
        if callable(getattr(self.context, "set_action_in_context_menu", None)):
            self.context.set_action_in_context_menu(self.new_action, visible)

    def enter(self, carried) -> None:
        """Take over from the single track; its positions become (or update) the linked target."""
        positions, dismissed = carried
        if positions or self.linked in self.targets:
            target = self.linked if self.linked in self.targets else self.new_target()
            target.positions, target.dismissed, target.crossings = dict(positions), set(dismissed), {}
            target.force_index = self.single.force_index
            self.linked = self.active = target
        self.mode_action.setChecked(True)
        self._show_new_action(True)
        self._times.clear()
        self.single.update_world(self.all_positions())
        self.refresh()

    def leave(self):
        """Hand over to the single track: hide, and return the current target's (positions, dismissed)."""
        if self.panel is not None and self.panel.isVisible():
            self.panel.close()
        if self.context.is_picking():
            self.context.cancel_pick()
        self.mode_action.setChecked(False)
        self._show_new_action(False)
        self._stand_down()
        target = self.active
        if target is None:
            return None
        self.linked = target
        return {path: self.m.copy_position(p) for path, p in target.positions.items()}, set(target.dismissed)

    def _stand_down(self) -> None:
        if self.context.frame() is not None:
            self.context.overlay().clear()
        self.previews = {}
        self.hud.set_visible(False)

    def panel_visible(self) -> bool:
        return self.panel is not None and self.panel.isVisible()

    # --------------------------------------------------------------- frames
    def _hdu_of(self, path: Path, target=None) -> int | None:
        target = target or self.active
        if target is not None and target.positions:
            return (target.positions.get(path) or next(iter(target.positions.values()))).hdu
        frame = self.context.frame()
        return frame.hdu if frame is not None and frame.is_fits else None

    def frame_time(self, path: Path, target=None):
        hdu = self._hdu_of(path, target)
        key = (path, hdu, self.m.file_stamp(path))
        if key not in self._times:
            self._times[key] = self.m.frame_time(self.headers.cards(path, hdu), self.settings)
        return self._times[key]

    def wcs_of(self, path: Path, target=None):
        return self.headers.wcs(path, self._hdu_of(path, target))

    def frame_wcs(self, frame):
        """The celestial WCS of ``frame``: its header's, else one from its alt-az pointing (altaz_radec)."""
        if frame is None or not frame.is_fits:
            return None
        if frame.wcs is not None:
            return frame.wcs
        return self.headers.wcs(frame.path, frame.hdu)

    def fit_wcs(self, frame):
        """What predictions on ``frame`` need: its WCS on the sky, nothing in pixels."""
        return self.frame_wcs(frame) if self.settings["coords"] == "sky" else None

    def _solve(self, target: Target, progress=None, *, run=None):
        settings = {**self.settings, "model": target.model}
        if target.force_index:
            settings["time_mode"] = "index"

        def clock(path):
            return self.frame_time(path, target)

        if run is not None:
            target.solution = run.fit(target, clock, settings)
        else:
            removed = self.m.discard_replaced(target.positions, progress=progress)
            if removed:
                self.context.toast(f"{target.name} 文件已变化，移除 {removed} 个失效位置")
            target.solution = self.m.solve(target.positions, self._fit_paths, clock, settings, progress=progress,
                                           index=progress.index if progress else None)
        target.version += 1
        return target.solution

    def _solve_all(self, progress=None) -> None:
        self._fit_paths = progress.paths if progress else self.context.files().paths
        for target in self.targets:
            self._solve(target, progress)

    def _set_world(self, position, wcs):
        return self.single.bind_measurement(position, wcs)

    def all_positions(self) -> list:
        return [p for target in self.targets for p in target.positions.values()]

    def pointing_changed(self) -> None:
        """altaz_radec's settings changed: convert the positions it placed again, and fit anew."""
        if not self.on:
            return
        self.single.update_world(self.all_positions())
        self._times.clear()
        self._solve_all()
        self._detect_here()
        self.refresh()

    def prediction(self, target: Target, path: Path, wcs=None):
        frame = self.context.frame()
        if frame is not None and frame.path == path and not self.m.matches_plane(target.positions, frame):
            return None
        return self.headers.prediction(target.solution, path, self._hdu_of(path, target), frame=frame, wcs=wcs)

    def r50(self, target: Target) -> float | None:
        """The target's half-light radius: the median of the positions SEP measured."""
        sizes = [p.r50 for p in target.positions.values() if p.r50 is not None]
        return float(np.median(sizes)) if sizes else None

    def _same_source(self, a, b, r50=None, *targets: Target) -> bool:
        """Whether centroids ``a`` and ``b`` (on one frame) are one source."""
        limit = max([SAME_SOURCE, r50 or 0.0] + [self.r50(t) or 0.0 for t in targets])
        return math.hypot(a[0] - b[0], a[1] - b[1]) < limit

    # -------------------------------------------------------------- targets
    def _next_number(self):
        used = {t.name.casefold() for t in self.targets}
        number = self._serial + 1
        while f"t{number}" in used:
            number += 1
        return number

    def new_target(self) -> Target:
        self._serial = self._next_number()
        target = Target(self._serial, f"T{self._serial}", PALETTE[(self._serial - 1) % len(PALETTE)],
                        self.settings["model"])
        self.targets.append(target)
        self.active = target
        self._solve(target)
        return target

    def target(self, name: str) -> Target | None:
        return next((t for t in self.targets if t.name == name), None)

    def set_active(self, target: Target | None) -> None:
        if target is not self.active and (target is None or target in self.targets):
            self.active = target
            self.refresh()

    def set_model(self, target: Target, model: str) -> None:
        """Change ``target``'s model; new targets take the model chosen last."""
        if model not in self.m.NEEDED or target.model == model:
            return
        target.model = model
        self.single.update_settings({"model": model})  # the model of new targets, shared with the single track
        self._solve(target)
        self._detect_here()
        self.refresh()

    def rename(self, target: Target, name: str) -> bool:
        name = " ".join(str(name).split())[:NAME_LENGTH]
        if not name or name == target.name:
            return False
        if any(t is not target and t.name.casefold() == name.casefold() for t in self.targets):
            self.context.toast("已有同名目标，请换一个名称")
            return False
        target.name = name
        self.refresh()
        return True

    def set_visible(self, target: Target, visible: bool) -> None:
        if target.visible != visible:
            target.visible = visible
            self.refresh()

    def delete_target(self, target: Target) -> None:
        if target not in self.targets:
            return
        index = self.targets.index(target)
        self.targets.remove(target)
        for other in self.targets:
            for path in list(other.crossings):
                rest = tuple(o for o in other.crossings[path] if o is not target)
                if rest:
                    other.crossings[path] = rest
                else:
                    del other.crossings[path]
        if self.active is target:
            self.active = self.targets[min(index, len(self.targets) - 1)] if self.targets else None
        self.refresh()

    def merge(self, source: Target, into: Target) -> int:
        """Move ``source``'s positions to ``into`` (files where ``into`` has none) and delete ``source``."""
        if source is into or source not in self.targets or into not in self.targets:
            return 0
        if not self.m.matches_plane(into.positions, next(iter(source.positions.values()), None)):
            self.context.toast("不同 HDU 或平面的轨迹不能合并")
            return 0
        moved = 0
        for path, position in source.positions.items():
            if path not in into.positions:
                into.positions[path] = position
                into.dismissed.discard(path)
                into.crossings.pop(path, None)
                moved += 1
        self.active = into
        self.delete_target(source)
        return moved

    def clear_all(self) -> None:
        self.targets.clear()
        self.active = None
        self._serial = 0
        self.refresh()

    def set_use(self, target: Target, path: Path, use: bool) -> None:
        position = target.positions.get(path)
        if position is not None and position.use != use:
            position.use = use
            self.refresh()

    def remove_positions(self, target: Target, paths) -> int:
        removed = 0
        for path in paths:
            if target.positions.pop(path, None) is not None:
                target.dismissed.add(path)
                removed += 1
        if removed:
            self.refresh()
        return removed

    def show(self, path: Path) -> bool:
        return self.context.show_file(path)

    # ------------------------------------------------------------- marking
    def start_mark(self, new: bool = False) -> None:
        if not self.on:
            self.context.toast("多目标模式未开启：在右键菜单勾选“多目标模式”后可标记多个目标")
            return
        if self.context.is_picking():
            self.context.cancel_pick()
            return
        frame = self.context.frame()
        if frame is None or not frame.is_fits or frame.data is None:
            self.context.toast("多目标轨迹只适用于 FITS 图像")
            return
        action = self.new_action if new else self.single.mark_action
        key = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        cancel = f"再按 {key} 或 Esc 取消" if key else "按 Esc 取消"
        what = "单击新目标" if new else "单击移动目标"
        self.context.pick_point(lambda x, y: self.mark(x, y, new=new), f"{what}（{cancel}）")

    def mark(self, x: float, y: float, *, new: bool = False):
        """Measure near pixel (x, y) of the frame shown and give the source to a target; None when cancelled."""
        frame = self.context.frame()
        if not self.alive() or frame is None or not frame.is_fits or frame.data is None:
            return None
        result = self.centroid.measure_current(x, y)
        return self._assign(frame, result, new=new) if result is not None else None

    def _on_sep_pick(self, frame, result) -> None:
        """A successful SEP measurement (Q) joins a target only where it cannot disturb a track.

        It must fall in exactly one target's search radius, on a frame where
        that target has no position yet (or the same source). It never asks,
        starts a target or replaces another source; otherwise a toast says why.
        """
        if not self.on or not self.settings["link_sep_picks"] or result is None or not result.ok:
            return
        path, point = frame.path, (result.x, result.y)
        gated = []
        wcs = self.fit_wcs(frame)
        for target in self.targets:
            prediction = self.prediction(target, path, wcs)
            if prediction is None or prediction.outside:
                continue
            distance = math.hypot(point[0] - prediction.x, point[1] - prediction.y)
            if distance <= self.m.search_radius(prediction, self.settings["radius"]):
                gated.append(target)
        if len(gated) != 1:
            names = "、".join(t.name for t in gated)
            reason = f"同时落在 {names} 的预测范围内" if gated else "不在任何目标的预测范围内"
            self.context.toast(f"SEP 测量未加入轨迹：{reason}")
            return
        target = gated[0]
        held = target.positions.get(path)
        if held is not None and not self._same_source(point, (held.x, held.y), result.r50, target):
            self.context.toast(f"SEP 测量未加入轨迹：{target.name} 在本帧已有另一个位置")
            return
        holder = next((o for o in self.targets if o is not target and path in o.positions
                       and self.m.matches_plane(o.positions, frame)
                       and self._same_source(point, (o.positions[path].x, o.positions[path].y), result.r50, o)), None)
        if holder is not None:
            self.context.toast(f"SEP 测量未加入轨迹：这个源属于 {holder.name}")
            return
        position = self.m.Position(path, result.x, result.y, "click", hdu=frame.hdu, plane=frame.plane,
                                   radius=result.radius(), snr=result.snr, r50=result.r50,
                                   sep=self.m.sep_values(result))
        target.positions[path] = self._set_world(position, self.frame_wcs(frame))
        target.dismissed.discard(path)
        target.crossings.pop(path, None)
        self.active = target
        self.refresh()

    def _nearest(self, target: Target, frame, point) -> float | None:
        """Distance on the frame shown from ``point`` to the nearest of ``target``'s positions."""
        distances = []
        wcs = self.fit_wcs(frame)
        for position in target.positions.values():
            here = self._on_frame(position, wcs)
            if here is not None:
                distances.append(math.hypot(point[0] - here[0], point[1] - here[1]))
        return min(distances) if distances else None

    def _choose(self, frame, point, r50):
        """The target a source at ``point`` belongs to: the one whose search radius it falls in, else the user's
        choice (nearest first). NEW for a new target, None when cancelled."""
        gated, options, holder = [], [], None
        wcs = self.fit_wcs(frame)
        for target in self.targets:
            if not self.m.matches_plane(target.positions, frame):
                continue
            held = target.positions.get(frame.path)
            same = held is not None and self._same_source(point, (held.x, held.y), r50, target)
            if same:
                holder = target
            prediction = self.prediction(target, frame.path, wcs)
            if prediction is not None and not prediction.outside:
                distance = math.hypot(point[0] - prediction.x, point[1] - prediction.y)
                radius = self.m.search_radius(prediction, self.settings["radius"])
                if distance <= radius:
                    gated.append((distance / radius, target))
                text = f"{target.name} · 离预测 {distance:.1f} px"
            else:
                distance = self._nearest(target, frame, point)
                text = target.name if distance is None else f"{target.name} · 离最近位置 {distance:.0f} px"
            if same:
                text += "（本帧已是此源）"
            elif held is not None:
                text += "（替换本帧位置）"
            options.append((math.inf if distance is None else distance, target.number, target, text,
                            held is not None and not same))
        if len(gated) == 1 and holder in (None, gated[0][1]):
            return gated[0][1]
        options.sort(key=lambda option: option[:2])
        if holder is not None:
            default = holder
        elif gated:
            default = min(gated, key=lambda g: g[0])[1]
        else:
            default = next((target for _, _, target, _, replaces in options if not replaces), NEW)
        if not options:
            return NEW
        choices = [(text, target) for _, _, target, text, _ in options] + [(f"新目标 T{self._next_number()}", NEW)]
        return self.choose("归入哪个目标？", choices, default)

    def _menu_choice(self, title: str, choices, default):
        menu = QMenu(self.context.dialog_parent())
        heading = menu.addAction(title)
        heading.setEnabled(False)
        menu.addSeparator()
        values, default_action = {}, None
        for text, value in choices:
            action = menu.addAction(text)
            if isinstance(value, Target):
                action.setIcon(swatch(value.color))
            values[action] = value
            if value is default:
                default_action = action
        menu.addSeparator()
        menu.addAction("取消")
        if default_action is not None:
            menu.setActiveAction(default_action)
        chosen = menu.exec(QCursor.pos(), default_action)
        menu.deleteLater()
        return values.get(chosen)

    def _assign(self, frame, result, *, new: bool = False):
        path = frame.path
        point = (result.x, result.y) if result.ok else tuple(result.click)
        r50 = result.r50 if result.ok else None
        if new or not self.targets:
            target = self.new_target()
        else:
            target = self._choose(frame, point, r50)
            if target is None:
                return None
            if target == NEW:
                target = self.new_target()
        moved = []
        for other in self.targets:
            held = other.positions.get(path) if other is not target and self.m.matches_plane(other.positions, frame) else None
            if held is not None and self._same_source(point, (held.x, held.y), r50, other, target):
                del other.positions[path]
                other.dismissed.add(path)  # the user gave this source to another target
                other.crossings.pop(path, None)
                moved.append(other)
        if result.ok:
            position = self.m.Position(path, result.x, result.y, "click", hdu=frame.hdu, plane=frame.plane,
                                       radius=result.radius(), snr=result.snr, r50=result.r50,
                                       sep=self.m.sep_values(result))
        else:
            position = self.m.Position(path, *result.click, "manual", hdu=frame.hdu, plane=frame.plane)
        target.positions[path] = self._set_world(position, self.frame_wcs(frame))
        target.dismissed.discard(path)
        target.crossings.pop(path, None)
        self.active = target
        self.refresh()
        if moved:
            self.context.toast(f"该源已从 {'、'.join(o.name for o in moved)} 改归 {target.name}")
        elif not result.ok:
            self.context.toast(f"未找到源，按单击位置记录到 {target.name}（{result.reason}）")
        return position

    # ------------------------------------------------------------ detection
    def search(self, target: Target, data: np.ndarray, prediction):
        """Look for ``target`` near ``prediction`` on ``data``, by winpos from the prediction or by extraction."""
        return self.m.search_image(data, prediction, self.centroid, self.settings, lambda: self.r50(target))

    def _cross(self, target: Target, path: Path, others) -> None:
        known = target.crossings.get(path, ())
        target.crossings[path] = known + tuple(o for o in others if o not in known)
        self._crossed.add((target, path))

    def _try(self, target: Target, path: Path, data: np.ndarray, wcs, hdu, plane, prediction, *, stamp=None, run=None) -> str:
        """Look for ``target`` on one frame: "found", "crossing" (the source is another target's) or "miss".

        A source another target detected on that frame goes to neither of
        them; one the user gave another target stays with it.
        """
        found = self.search(target, data, prediction)
        if not found.ok or (stamp is not None and stamp != self.m.file_stamp(path)):
            return "miss"
        result = found.result
        point = (result.x, result.y)
        clash = [other for other in self.targets if other is not target and path in other.positions
                 and other.positions[path].hdu in (None, hdu) and other.positions[path].plane == plane
                 and self._same_source(point, (other.positions[path].x, other.positions[path].y), result.r50,
                                       target, other)]
        if clash:
            self._cross(target, path, clash)
            for other in clash:
                if other.positions[path].kind == "auto":
                    del other.positions[path]
                    self._cross(other, path, (target,))
                    self._solve(other, run=run)
            return "crossing"
        position = self.m.Position(path, result.x, result.y, "auto", hdu=hdu, plane=plane, radius=result.radius(),
                                   snr=result.snr, r50=result.r50, sep=self.m.sep_values(result))
        target.positions[path] = self._set_world(position, wcs)
        if stamp is not None:
            position.file_stamp = stamp
        target.crossings.pop(path, None)
        if run is not None:
            self._added.append((target, path, position))
        if run is None or run.should_refit(target):
            self._solve(target, run=run)
        return "found"

    def _needs(self, target: Target, path: Path) -> bool:
        return (target.solution is not None and target.solution.ok and path not in target.positions
                and path not in target.dismissed)

    def _detect_here(self) -> int:
        """With 自动优化: look for every target without a position on the frame shown."""
        frame = self.context.frame()
        if not self.settings["auto"] or frame is None or not frame.is_fits or frame.data is None:
            return 0
        found = 0
        for target in list(self.targets):
            if self._needs(target, frame.path):
                prediction = self.prediction(target, frame.path)
                if prediction is not None and not prediction.outside:
                    found += self._try(target, frame.path, frame.data, self.frame_wcs(frame), frame.hdu,
                                       frame.plane, prediction) == "found"
        return found

    def _previews(self) -> dict:
        """With winpos re-detection on: each target's search on the frame shown where it has no position."""
        frame = self.context.frame()
        if not self.settings["winpos"] or frame is None or not frame.is_fits or frame.data is None:
            return {}
        previews = {}
        wcs = self.fit_wcs(frame)
        for target in self.targets:
            if target.visible and self._needs(target, frame.path):
                prediction = self.prediction(target, frame.path, wcs)
                if prediction is not None and not prediction.outside:
                    previews[target] = self.search(target, frame.data, prediction)
        return previews

    def _frame_changed(self) -> None:
        frame = self.context.frame()
        for target in self.targets:
            self.m.discard_replaced(target.positions, frame)
        if not self.on:
            self._stand_down()
            return
        self._times.clear()
        self._solve_all()
        self._detect_here()
        self.refresh()

    def _files_changed(self) -> None:
        if self.on and self.context.files().paths != self._fit_paths:
            self._times.clear()
            self.refresh()

    def _read(self, path: Path, hdu, plane):
        data, used = self.m.read_plane(path, hdu, plane)
        return data, used, self.headers.wcs(path, used)

    def track_all(self, *, bounds=None, exhaustive=False) -> tuple[int, int]:
        """Track each target from its own anchors. Shared images are decoded at most once while cached."""
        if not self.alive() or self.single.busy:
            return 0, 0
        self._times.clear()
        self._crossed, self._added = set(), []
        invalid = removed = moved = 0
        stopped = ""
        original_counts = [len(t.positions) for t in self.targets]
        cache = None
        self.single.busy = True
        try:
            with self.m.TrackRun(self.context, self.alive, bounds, exhaustive) as run:
                run.pulse("正在检查实测帧…")
                invalid = sum(self.headers.drop_outside_detections(t.positions, progress=run) for t in self.targets)
                self._solve_all(run)
                ready = [t for t in self.targets if t.solution.ok]
                if not ready:
                    self._display_solution()
                    self.context.toast("还没有能预测位置的目标" if self.targets else "还没有目标，按 M 单击目标")
                    return 0, 0
                frame = self.context.frame()
                reference = frame if frame is not None and frame.is_fits else ready[0].solution.usable[0]
                hdu, plane = reference.hdu, reference.plane
                ready = [t for t in ready if self.m.matches_plane(t.positions, reference)]
                if not ready:
                    self._display_solution()
                    self.context.toast("请切回目标所在的 HDU 和平面再检测")
                    return 0, 0
                cache = FrameCache(lambda key: self._read(key[0], hdu, plane))
                pairs = run.pairs(ready)
                for attempt in range(CLEAN_ROUNDS + 1):
                    for target, path in pairs:
                        if target not in self.targets or not self._needs(target, path):
                            continue
                        run.pulse(f"正在检查 {target.name} · {path.name}")
                        stamp = self.m.file_stamp(path)
                        prediction = self.headers.prediction(target.solution, path, hdu)
                        if prediction is None:
                            continue
                        if prediction.outside:
                            run.outside += 1
                            continue
                        frame_data = cache.get((path, stamp))
                        if frame_data is None or stamp is None or self.m.file_stamp(path) != stamp:
                            continue
                        data, used_hdu, wcs = frame_data
                        if not self.m.in_image(data.shape, prediction.x, prediction.y):
                            run.outside += 1
                            continue
                        run.checked += 1
                        self._try(target, path, data, wcs, used_hdu, plane, prediction, stamp=stamp, run=run)
                    if attempt == CLEAN_ROUNDS:
                        break
                    for target in ready:
                        if run.pending.get(target):
                            self._solve(target, run=run)
                            run.pending[target] = 0
                    pairs, gone, given = self._clean(ready, run)
                    removed, moved = removed + gone, moved + given
                    if not pairs:
                        break
                self.refresh(progress=run)
        except self.m.Stopped as exc:
            stopped = str(exc)
            if self._added or self._crossed or original_counts != [len(t.positions) for t in self.targets]:
                self.m.refresh_after_stop(self, self.alive)
        finally:
            self.single.busy = False
        checked, outside = run.checked, run.outside
        found = sum(1 for t, path, p in self._added if t in self.targets and t.positions.get(path) is p)
        self._added = []
        crossed = {path for target, path in self._crossed if path in target.crossings and target in self.targets}
        note = f"，{len(crossed)} 帧轨迹交会未加入" if crossed else ""
        if outside:
            note += f"，跳过 {outside} 次视场外预测"
        if cache and cache.unreadable:
            note += f"，缺少平面或无法读取 {len(cache.unreadable)} 帧"
        if invalid:
            note += f"，移除 {invalid} 个越界自动位置"
        if removed or moved:
            note += f"；移除 {removed + moved} 个不属于轨迹的位置" + (f"（{moved} 个改归其他目标）" if moved else "")
        suffix = f" · {stopped}" if stopped else run.summary()
        reads = cache.reads if cache else 0
        self.context.toast(f"检测到 {found} 个位置（搜索了 {checked} 次，读取 {reads} 帧）{note}{suffix}")
        self.last_clean = (removed, moved)
        return found, checked

    def _clean(self, ready=None, run=None) -> tuple[list, int, int]:
        """Take positions that do not belong to their target's track out of it.

        Such a position (see :meth:`foreign`) lies further from the track than
        the search radius a detection there would get, so it is another
        source: a star measured with Q, or another target. It goes
        to the one other target whose search radius it falls in (and that has
        no position on that file); otherwise it is dropped. Unticked positions
        are left alone. Returns the (target, file) pairs vacated and how many
        positions were dropped and given to another target.
        """
        vacated, removed, moved = [], 0, 0
        for target in list(self.targets if ready is None else ready):
            foreign = self.foreign(target, run)
            for position in foreign:
                if run is not None and not run.contains(position.path):
                    continue
                del target.positions[position.path]
                vacated.append((target, position.path))
                home = self._home(position, target)
                if home is not None:
                    home.positions[position.path] = position
                    home.crossings.pop(position.path, None)
                    self._solve(home, run=run)
                    moved += 1
                else:
                    removed += 1
            if foreign:
                self._solve(target, run=run)
        return vacated, removed, moved

    def foreign(self, target: Target, run=None) -> list:
        """``target``'s positions that do not belong to its track.

        The track is fitted (with the target's model and robust fitting) to the
        positions that agree by :func:`consensus`; a position further from it
        than the search radius a detection there would get is foreign. Needs
        two positions more than the model's minimum, as robust fitting does;
        unticked positions are never foreign.
        """
        m, solution = self.m, target.solution
        if solution is None or not solution.ok:
            return []
        points = []
        for position in target.positions.values():
            t = solution.time_of(position.path) if position.use else None
            here = solution.coordinates(position) if t is not None else None
            if here is not None:
                points.append((position, t, here))
        needed = m.NEEDED[target.model]
        if len(points) < needed + 2:
            return []
        t = np.array([p[1] for p in points])
        u, v = np.array([p[2][0] for p in points]), np.array([p[2][1] for p in points])
        agree = consensus(t, u, v, CONSENSUS_DEGREE[target.model])
        if agree.sum() < needed:
            return []
        fit, _ = m.robust_fit(target.model, t[agree], u[agree], v[agree], needed, self.settings["robust"],
                              self.settings["clip"])
        if fit is None:
            return []
        foreign = []
        for position, ti, (ui, vi) in points:
            if run is not None:
                run.pulse(f"正在复核 {target.name} 的位置…")
                if not run.contains(position.path):
                    continue
            scale = 1.0 if solution.coords == "pixel" else m.pixel_scale(self.wcs_of(position.path, target))
            if not scale:
                continue
            pu, pv = fit.at(ti)
            error = fit.error(ti)
            radius = self.settings["radius"]
            gate = radius if error is None else min(radius, max(m.GATE_SIGMAS * error / scale, m.GATE_FLOOR))
            if math.hypot(ui - pu, vi - pv) / scale > gate:
                foreign.append(position)
        return foreign

    def _home(self, position, former: Target) -> Target | None:
        """The one target other than ``former`` whose search radius ``position`` falls in, free on that file."""
        homes = []
        for target in self.targets:
            if (target is former or not target.solution.ok or position.path in target.positions
                    or position.path in target.dismissed or not self.m.matches_plane(target.positions, position)):
                continue
            prediction = self.headers.prediction(target.solution, position.path, position.hdu)
            if prediction is None or prediction.outside:
                continue
            distance = math.hypot(position.x - prediction.x, position.y - prediction.y)
            if distance <= self.m.search_radius(prediction, self.settings["radius"]):
                homes.append(target)
        return homes[0] if len(homes) == 1 else None

    # ------------------------------------------------------------- display
    def refresh(self, *, progress=None) -> None:
        if not self.on:
            self._stand_down()
            return
        self._solve_all(progress)
        self._display_solution()

    def _display_solution(self):
        self.previews = self._previews()
        self._draw()
        self._update_hud()
        if self.panel is not None and self.panel.isVisible():
            self.panel.refresh()

    def _on_frame(self, position, wcs) -> tuple[float, float] | None:
        """Where ``position`` (marked on another file) falls on the frame shown."""
        if self.settings["coords"] == "pixel":
            return position.x, position.y
        if position.lon is None or wcs is None:
            return None
        return self.m.sky_to_pixel(wcs, position.lon, position.lat)

    def _track_points(self, target: Target, frame) -> list[tuple[float, float]]:
        solution = target.solution
        times = [solution.time_of(p.path) for p in solution.usable]
        t = solution.time_of(frame.path)
        if t is not None:
            times.append(t)
        start, stop = min(times), max(times)
        if stop <= start:
            return []
        points = []
        wcs = self.fit_wcs(frame)
        for t in np.linspace(start, stop, self.m.TRACK_SAMPLES):
            point = solution.point(float(t), wcs)
            if point is not None and abs(point[0]) < 1e6 and abs(point[1]) < 1e6:
                points.append(point)
        return points

    def _other_marks(self, target: Target, shown: Path) -> list:
        others = [p for p in target.positions.values() if p.path != shown]
        if len(others) <= OTHER_MARKS:
            return others
        time_of = target.solution.time_of
        others.sort(key=lambda p: (time_of(p.path) is None, time_of(p.path) or 0.0))
        picks = sorted(set(np.linspace(0, len(others) - 1, OTHER_MARKS).round().astype(int)))
        return [others[i] for i in picks]

    def _draw(self) -> None:
        frame = self.context.frame()
        if frame is None:
            return
        overlay = self.context.overlay()
        overlay.clear()
        if not frame.is_fits:
            return
        labels = self.settings["labels"] and self.labels_supported
        wcs = self.fit_wcs(frame)
        ordered = [t for t in self.targets if t is not self.active] + ([self.active] if self.active else [])
        placed = []  # label anchors so far
        for target in ordered:
            if not target.visible or not self.m.matches_plane(target.positions, frame):
                continue
            active = target is self.active
            solution = target.solution
            if solution.ok:
                points = self._track_points(target, frame)
                if len(points) >= 2:
                    overlay.add_line(points, faded(target.color, TRACK_ALPHA), 1.8 if active else 1.2)
            for position in self._other_marks(target, frame.path):
                point = self._on_frame(position, wcs)
                if point is not None:
                    overlay.add_circle(*point, 1.0, faded(target.color, OTHER_ALPHA), 1.0)
            preview = self.previews.get(target)
            if preview is not None and preview.ok:
                found = preview.result
                overlay.add_circle(found.x, found.y, found.radius(), self.m.COLORS["auto"], 1.5, dashed=True)
            anchor = None
            prediction = self.prediction(target, frame.path, wcs)
            if prediction is not None and not prediction.outside:
                radius = self.m.search_radius(prediction, self.settings["radius"])
                overlay.add_circle(prediction.x, prediction.y, radius, target.color, 1.2, dashed=True)
                overlay.add_cross(prediction.x, prediction.y, 7.0, target.color, 1.5)
                anchor = (prediction.x, prediction.y, radius)
            position = target.positions.get(frame.path)
            if position is not None:
                key = self.status_key(target, position)
                color = self.m.COLORS[key] if key in ("excluded", "outlier") else target.color
                overlay.add_circle(position.x, position.y, position.radius, color, 2.6 if active else 2.0)
                anchor = (position.x, position.y, position.radius)
            if labels and anchor is not None:
                x, y, radius = anchor
                reach = radius * math.sqrt(0.5)  # FITS rows go up: the label sits up and to the right
                # Names of targets close together (crossing tracks) are stacked rather than drawn over each other.
                stacked = sum(1 for px, py in placed if math.hypot(px - x, py - y) < LABEL_CLUSTER)
                placed.append((x, y))
                overlay.add_text(x + reach, y + reach, target.name, target.color,
                                 offset=(3.0, -6.0 + LABEL_STEP * stacked))

    def status_key(self, target: Target, position) -> str:
        """"excluded" (unticked), "outlier" (left out by robust fitting) or the kind of mark."""
        if not position.use:
            return "excluded"
        solution = target.solution
        return "outlier" if solution is not None and solution.is_outlier(position) else position.kind

    def status_text(self, target: Target, position) -> str:
        key = self.status_key(target, position)
        kind = self.m.KIND_TEXT[position.kind]
        if key == "excluded":
            return kind + "（不参与拟合）"
        if key == "outlier":
            return kind + "（离群，未参与拟合）"
        return kind

    def crossing_names(self, target: Target, path: Path | None) -> str:
        others = target.crossings.get(path, ()) if path is not None else ()
        return "、".join(o.name for o in others if o in self.targets)

    def frame_status(self, target: Target, path: Path | None, prediction, *, short: bool = False) -> str:
        frame = self.context.frame()
        if frame is not None and frame.path == path and not self.m.matches_plane(target.positions, frame):
            return "其他 HDU 或平面"
        position = target.positions.get(path) if path is not None else None
        if position is not None:
            if short:
                key = self.status_key(target, position)
                return {"excluded": "不拟合", "outlier": "离群"}.get(key, self.m.KIND_TEXT[position.kind])
            return self.status_text(target, position)
        if prediction is not None and prediction.outside:
            return prediction.status
        crossing = self.crossing_names(target, path)
        if crossing:
            return "交会" if short else f"交会（与 {crossing}），未加入"
        if prediction is not None:
            return prediction.status
        return "—"

    def time_text(self, path: Path | None = None) -> str:
        reference = self.active or (self.targets[0] if self.targets else None)
        solution = reference.solution if reference is not None else None
        if self.settings["time_mode"] == "index" or (solution is not None and solution.basis == "index"):
            return "等间隔（按帧序号）"
        if path is not None:
            found = self.frame_time(path)
            if found.t is not None:
                return found.source
        return "指定关键字" if self.settings["time_mode"] == "key" else "自动（头信息）"

    def speed_text(self, target: Target, prediction) -> str:
        return self.m.rate_text(target.solution, prediction.t) if prediction is not None else ""

    def summary(self, target: Target, path: Path | None, prediction) -> str:
        solution = target.solution
        parts = [f"{len(solution.usable)} 点"]
        if not solution.ok:
            parts.append(f"需 {solution.needed} 点")
        parts.append(self.frame_status(target, path, prediction, short=True))
        speed = self.speed_text(target, prediction)
        if speed:
            parts.append(speed.split(" · ")[0])
        return " · ".join(parts)

    def hud_rows(self) -> list[tuple[str, str]]:
        frame = self.context.frame()
        path = frame.path if frame is not None else None
        wcs = self.fit_wcs(frame)
        located = sum(1 for t in self.targets if path in t.positions and self.m.matches_plane(t.positions, frame))
        rows = [("目标", f"{len(self.targets)} 个 · 本帧已定位 {located} 个"), ("时刻", self.time_text(path)),
                ("", "")]
        listed = self.targets[:HUD_TARGETS]
        if self.active is not None and self.active not in listed:
            listed[-1] = self.active
        predictions = {t: self.prediction(t, path, wcs) if path is not None else None for t in self.targets}
        for target in listed:
            mark = "→" if target is self.active else "·"  # GB2312 glyphs: every Chinese font has them
            rows.append((f"{mark} {target.name}", self.summary(target, path, predictions[target])))
        if len(self.targets) > len(listed):
            rows.append(("…", f"另有 {len(self.targets) - len(listed)} 个目标，见面板"))
        target = self.active
        if target is None:
            return rows
        solution = target.solution
        rows.append(("", ""))
        outliers = f"，离群 {len(solution.outliers)} 个" if solution.outliers else ""
        rows.append(("当前", f"{target.name} · {solution.model_text}{outliers}"))
        if not solution.ok:
            rows.append(("状态", solution.reason))
        rows.extend(("注意", note) for note in solution.notes[:2])
        if frame is None:
            return rows
        if not self.m.matches_plane(target.positions, frame):
            rows.append(("本帧", "轨迹位于其他 HDU 或平面"))
            return rows
        position = target.positions.get(path)
        prediction = predictions[target]
        rows.append(("本帧", self.frame_status(target, path, prediction)))
        if position is not None:
            rows.append(("位置", f"{position.x + 1:.2f}, {position.y + 1:.2f}"))
            if position.lon is not None:
                rows.append(("赤经赤纬", self.m.sky_cells(position)[0]))
        if prediction is not None and not prediction.outside:
            error = f" ± {prediction.error:.2f}" if prediction.error is not None else ""
            rows.append(("预测", f"{prediction.x + 1:.2f}, {prediction.y + 1:.2f}{error}"))
        if position is not None and solution.residuals and path in solution.residuals:
            rows.append(("残差", f"{solution.residuals[path]:.2f} {solution.unit}"))
        flux = self.m.flux_text(position)
        if flux is not None:
            rows.append(("流量", flux))
        preview = self.previews.get(target)
        if preview is not None:
            if preview.ok:
                found = preview.result
                offset = math.hypot(found.x - preview.prediction.x, found.y - preview.prediction.y)
                rows.append(("重新检测", f"{found.x + 1:.2f}, {found.y + 1:.2f}（离预测 {offset:.2f} px）"))
            else:
                rows.append(("重新检测", f"未找到：{preview.reason}"))
        if prediction is not None:
            rows.append(("速度", self.speed_text(target, prediction)))
        return rows

    def _update_hud(self) -> None:
        shown = any(t.positions for t in self.targets)
        self.hud.set_visible(self.settings["hud"] and shown)
        if shown:
            self.hud.set_rows(self.hud_rows())

    def open_panel(self) -> None:
        if not self.on:
            self.single.open_panel()
            return
        if self.panel is None:
            self.panel = TargetPanel(self, self.context.dialog_parent())
        self.panel.refresh()
        self.panel.show()
        self.panel.raise_()
        self.panel.activateWindow()

    # ---------------------------------------------------------------- table
    def table_paths(self, target: Target | None) -> tuple[tuple[Path, ...], int]:
        sequence = self.context.files().paths
        if target is None:
            return (), 0
        listed = set(sequence)
        extra = tuple(path for path in target.positions if path not in listed)
        return sequence + extra, len(sequence)

    def table_row(self, target: Target, path: Path, number: int | None) -> Row:
        solution = target.solution
        time = (self.frame_time(path, target)
                if not target.force_index and self.settings["time_mode"] != "index" else None)
        position = target.positions.get(path)
        prediction = self.prediction(target, path)
        residual = solution.residuals.get(path) if solution.residuals and position is not None else None
        crossing = self.crossing_names(target, path) if position is None and not (prediction and prediction.outside) else ""
        return Row(number, path, time, position, prediction, residual, crossing)

    def _export(self, *, bounds=None, include_empty=False, progress=None):
        m = self.m
        self._solve_all(progress)
        index = progress.index if progress else {p: i for i, p in enumerate(self._fit_paths)}
        columns = [m.Column("目标", "target", False), m.Column("模型", "model", False)]
        columns += m.export_columns("arcsec" if self.settings["coords"] == "sky" else "px")
        columns.append(m.Column("目标编号", "target_id"))
        return columns, self._export_cells(index, bounds, include_empty)

    def _export_cells(self, index, bounds, include_empty):
        m = self.m
        for target in self.targets:
            solution = target.solution
            flags = solution.fit_flags()
            fitted = solution.fit.model if solution.ok else ""
            model = (solution.model_text, f"{target.model}->{fitted}" if target.model == "auto" and fitted else target.model)
            for path, number in m.export_paths(target.positions, self._fit_paths, index, bounds, include_empty):
                row = self.table_row(target, path, number)
                position = row.position
                if position is not None:
                    status = (self.status_text(target, position), m.STATUS_CODE[position.kind])
                    in_fit = flags.get(position.path, ("否", "no"))
                elif row.crossing:
                    status, in_fit = (f"交会（与 {row.crossing}）", "crossing"), ("", "")
                else:
                    status = row.prediction.export_status if row.prediction else ("", "")
                    in_fit = ("", "")
                yield ([(target.name, target.name), model] + m.export_cells(row, status, in_fit)
                       + [(str(target.number), str(target.number))])

    def export_rows(self, **options) -> tuple[list, list]:
        columns, rows = self._export(**options)
        return columns, list(rows)

    def export_notes(self) -> list[str]:
        lines = [self.m.fit_note(t.name, t.model, t.solution) for t in self.targets]
        lines += self.m.pointing_notes(self.single.pointing_service(), self.all_positions())
        return self.m.table_notes("multi_target 1.2.5", self.settings, lines)

    def csv_text(self, **options) -> str:
        return self.m.table_text(*self._export(**options), "csv")

    def txt_text(self, **options) -> str:
        return self.m.table_text(*self._export(**options), "txt", self.export_notes())

    def export_table(self, *, bounds=None, include_empty=False) -> Path | None:
        if not self.alive() or self.single.busy:
            return None
        first = next((p for t in self.targets for p in t.positions), None)
        if first is None:
            self.context.toast("还没有目标位置")
            return None

        def prepare(progress):
            return (*self._export(bounds=bounds, include_empty=include_empty, progress=progress), self.export_notes())

        self.single.busy = True
        try:
            return self.m.save_table(self.context, "导出多目标轨迹", first.parent / "multi_target.csv",
                                     prepare=prepare, alive=self.alive)
        finally:
            self.single.busy = False


# ------------------------------------------------------------------- panel

class FrameTableModel(QAbstractTableModel):
    """One target's rows over the whole sequence, reading headers and predicting only for requested rows."""

    COLUMNS = ("序号", "文件", "时刻", "状态", "X", "Y", "流量", "SNR", "FWHM", "残差", "赤经 赤纬", "拟合")
    SEP_COLUMN = 6  # flux; its tooltip lists every SEP value
    RESIDUAL_COLUMN = 9
    SKY_COLUMN = 10  # RA/Dec of the position; its tooltip adds degrees, azimuth and elevation
    FIT_COLUMN = 11

    def __init__(self, tracker: MultiTargetTracker, table: QTableView):
        super().__init__(table)
        self.tracker = tracker
        self.target: Target | None = None
        self.paths: tuple[Path, ...] = ()
        self.listed = 0
        self.current: Path | None = None
        self._cells = {}
        self._bold = QFont(table.font())
        self._bold.setBold(True)

    def refresh(self, target: Target | None, paths, listed: int, current: Path | None) -> None:
        reset = paths != self.paths or target is not self.target
        if reset:
            self.beginResetModel()
        self.target, self.paths, self.listed, self.current = target, paths, listed, current
        self._cells.clear()
        if reset:
            self.endResetModel()
        elif paths:
            self.dataChanged.emit(self.index(0, 0), self.index(len(paths) - 1, len(self.COLUMNS) - 1))

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.paths)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if (role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal
                and 0 <= section < len(self.COLUMNS)):
            return self.COLUMNS[section]
        return super().headerData(section, orientation, role)

    def _row_cells(self, i):
        if i in self._cells:
            return self._cells[i]
        tracker, target, m = self.tracker, self.target, self.tracker.m
        row = tracker.table_row(target, self.paths[i], i + 1 if i < self.listed else None)
        position, prediction, time = row.position, row.prediction, row.time
        if time is None:
            time_text, tip = (f"#{row.number}" if row.number else "—"), "等间隔：按文件列表中的序号"
        elif time.t is None:
            time_text, tip = "无", time.note
        else:
            time_text = m.format_clock(time.t, time.absolute)
            mjd = f" · MJD {time.t / m.DAY:.6f}" if time.absolute else ""
            tip = f"{m.format_clock(time.t, time.absolute, full=True)}{mjd}\n来源：{time.source}"
            if time.note:
                tip += f"\n{time.note}"
        x = y = ""
        if position is not None:
            key = tracker.status_key(target, position)
            color = QColor(m.COLORS[key]) if key in ("excluded", "outlier") else None
            status = tracker.status_text(target, position).replace("（不参与拟合）", "").replace("（离群，未参与拟合）", "·离群")
            x, y = f"{position.x + 1:.2f}", f"{position.y + 1:.2f}"
        elif row.crossing:
            color = QColor(m.COLORS["outlier"])
            status = f"交会（与 {row.crossing}）"
        elif prediction is not None:
            color, status = (None if prediction.outside else QColor(m.PREDICTION_COLOR)), prediction.status
        else:
            status, color = "", None
        if position is None and prediction is not None and not prediction.outside:
            x, y = f"{prediction.x + 1:.2f}", f"{prediction.y + 1:.2f}"
        residual = f"{row.residual:.2f} {target.solution.unit}" if row.residual is not None else ""
        flux, snr, fwhm, sep_tip = m.sep_cells(position)
        sky, sky_tip = m.sky_cells(position)
        self._cells[i] = (time_text, status, x, y, flux, snr, fwhm, residual, sky), tip, color, sep_tip, sky_tip
        return self._cells[i]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or self.target is None:
            return None
        i, column = index.row(), index.column()
        path = self.paths[i]
        if role == Qt.ItemDataRole.DisplayRole:
            if column == 0:
                return str(i + 1) if i < self.listed else "—"
            if column == 1:
                return path.name
            if column != self.FIT_COLUMN:
                return self._row_cells(i)[0][column - 2]
        elif role == Qt.ItemDataRole.ToolTipRole:
            if column == 1:
                return str(path)
            if column == 2:
                return self._row_cells(i)[1]
            if self.SEP_COLUMN <= column < self.RESIDUAL_COLUMN:
                return self._row_cells(i)[3] or None
            if column == self.SKY_COLUMN:
                return self._row_cells(i)[4] or None
        elif role == Qt.ItemDataRole.FontRole and path == self.current:
            return self._bold
        elif role == Qt.ItemDataRole.TextAlignmentRole and column in (0, 4, 5, 6, 7, 8, 9):
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        elif role == Qt.ItemDataRole.ForegroundRole:
            if column in (3, 4, 5) or (column == self.RESIDUAL_COLUMN and path in self.target.positions):
                return self._row_cells(i)[2]
        elif role == Qt.ItemDataRole.CheckStateRole and column == self.FIT_COLUMN:
            position = self.target.positions.get(path)
            if position is not None:
                return Qt.CheckState.Checked if position.use else Qt.CheckState.Unchecked
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if (index.column() == self.FIT_COLUMN and self.target is not None
                and self.paths[index.row()] in self.target.positions):
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if (role != Qt.ItemDataRole.CheckStateRole or not index.isValid() or index.column() != self.FIT_COLUMN
                or self.target is None or self.paths[index.row()] not in self.target.positions):
            return False
        self.tracker.set_use(self.target, self.paths[index.row()], Qt.CheckState(value) == Qt.CheckState.Checked)
        return True


class TargetPanel(QDialog):
    """Non-modal panel: the targets, the shared settings and the selected target's frames."""

    TARGET_COLUMNS = ("目标", "模型", "位置", "本帧", "速度", "σ", "显示")
    NAME_COLUMN, SHOW_COLUMN = 0, 6

    def __init__(self, tracker: MultiTargetTracker, parent: QWidget | None = None):
        super().__init__(parent)
        self.tracker = tracker
        m = tracker.m
        self._syncing = False
        # Earlier 0.3.0 portable builds expose files() but have no file-list notification.
        self._file_timer = None
        if not callable(getattr(tracker.context, "on_files_changed", None)):
            self._file_timer = QTimer(self, interval=500)
            self._file_timer.timeout.connect(tracker._files_changed)
        self.setWindowTitle(TITLE)
        self.setModal(False)
        self.resize(840, 800)
        root = QVBoxLayout(self)

        target_box = QGroupBox("目标", self)
        target_layout = QVBoxLayout(target_box)
        self.target_table = QTableWidget(0, len(self.TARGET_COLUMNS), self)
        self.target_table.setHorizontalHeaderLabels(self.TARGET_COLUMNS)
        self.target_table.verticalHeader().hide()
        self.target_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.target_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.target_table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked
                                          | QAbstractItemView.EditTrigger.EditKeyPressed)
        self.target_table.setToolTip("选中目标后，下方列出它在各帧的位置；双击名称改名；取消“显示”只隐藏图上的标记")
        header = self.target_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.target_table.setMinimumHeight(130)
        target_layout.addWidget(self.target_table)
        target_row = QHBoxLayout()
        self.model_combo = QComboBox(self)
        for index, (key, label, needed, tip) in enumerate(m.MODELS):
            self.model_combo.addItem(f"{label} · 至少 {needed} 个位置", key)
            self.model_combo.setItemData(index, tip, Qt.ItemDataRole.ToolTipRole)
        self.model_combo.setToolTip("所选目标的轨迹模型；新目标沿用最近选择的模型")
        self.new_button = QPushButton("新目标…", self)
        self.new_button.setToolTip("单击图像上的目标，作为新目标")
        self.delete_target_button = QPushButton("删除目标", self)
        self.merge_button = QPushButton("合并到…", self)
        self.merge_button.setToolTip("把所选目标的位置并入另一个目标（那个目标已有位置的帧保留它自己的），然后删除所选目标")
        target_row.addWidget(QLabel("模型", self))
        target_row.addWidget(self.model_combo, 1)
        for button in (self.new_button, self.delete_target_button, self.merge_button):
            target_row.addWidget(button)
        target_layout.addLayout(target_row)
        self.count_label = QLabel(self)
        self.count_label.setWordWrap(True)
        target_layout.addWidget(self.count_label)
        root.addWidget(target_box)

        shared = QGroupBox("共用设置", self)
        form = QFormLayout(shared)
        self.coords_combo = self._combo(m.COORDS)
        self.robust_check = QCheckBox("抗差拟合", self)
        self.robust_check.setToolTip("每个目标分别做：位置数比模型最少数量多 2 个起，反复剔除离轨迹超过阈值的位置，"
                                     "被剔除的标为“离群”、画红圈，不参与拟合")
        self.clip_spin = QDoubleSpinBox(self)
        self.clip_spin.setRange(*m.CLIP_RANGE)
        self.clip_spin.setSingleStep(0.5)
        self.clip_spin.setDecimals(1)
        self.clip_spin.setSuffix(" σ")
        fit_row = QHBoxLayout()
        fit_row.addWidget(self.coords_combo, 1)
        fit_row.addWidget(self.robust_check)
        fit_row.addWidget(self.clip_spin)
        form.addRow("坐标", fit_row)
        self.time_combo = self._combo(m.TIME_MODES)
        self.key_edit = QLineEdit(self)
        self.key_edit.setPlaceholderText("DATE-OBS")
        self.key_edit.setMaxLength(70)
        self.meaning_combo = self._combo(m.MEANINGS)
        self.unit_combo = self._combo(m.UNITS)
        self.exposure_edit = QLineEdit(self)
        self.exposure_edit.setPlaceholderText("EXPTIME")
        self.exposure_edit.setMaxLength(70)
        self.exposure_edit.setToolTip("曝光时长（秒）的关键字，用于把开始或结束时刻换算到曝光中点")
        time_row = QHBoxLayout()
        time_row.addWidget(self.time_combo, 2)
        time_row.addWidget(self.key_edit, 2)
        time_row.addWidget(self.meaning_combo, 1)
        time_row.addWidget(self.unit_combo, 1)
        time_row.addWidget(self.exposure_edit, 1)
        form.addRow("曝光时刻", time_row)
        self.note_label = QLabel(self)
        self.note_label.setWordWrap(True)
        form.addRow(self.note_label)
        options = QHBoxLayout()
        self.winpos_check = QCheckBox("winpos 重新检测", self)
        self.winpos_check.setToolTip("在预测位置直接用 sep.winpos 求窗口质心；关闭时先用 sep.extract 找源再定质心。"
                                     "不勾选“自动优化”时，结果只用蓝色虚线圈显示，不加入拟合")
        self.auto_check = QCheckBox("自动优化", self)
        self.auto_check.setToolTip("翻到某帧时，在每个目标的预测处检测；检测到的位置加入该目标的拟合。"
                                   "两个目标检测到同一个源（轨迹交会）时，都不加入")
        self.radius_spin = QDoubleSpinBox(self)
        self.radius_spin.setRange(1, m.MAX_RADIUS)
        self.radius_spin.setDecimals(1)
        self.radius_spin.setSuffix(" px")
        self.radius_spin.setToolTip("在预测位置周围检测的半径。目标的位置数多于模型最少数量后，改用 4 倍预测误差"
                                    f"（至少 {m.GATE_FLOOR:g} px），但不超过此值")
        options.addWidget(self.winpos_check)
        options.addWidget(self.auto_check)
        options.addWidget(QLabel("搜索半径", self))
        options.addWidget(self.radius_spin)
        options.addStretch(1)
        form.addRow("检测", options)
        display = QHBoxLayout()
        self.hud_check = QCheckBox("HUD", self)
        self.labels_check = QCheckBox("图上显示目标名称", self)
        if not tracker.labels_supported:
            self.labels_check.setEnabled(False)
            self.labels_check.setToolTip("需要 AstroView Lite 0.3.2 或更新；目前只用颜色区分目标")
        self.sep_picks_check = QCheckBox("SEP 测量加入轨迹", self)
        self.sep_picks_check.setToolTip("用“测量质心”（默认 Q）单击成功后，只在测到的源恰好落在一个目标的预测范围内、"
                                        "且该目标本帧还没有位置时加入；不弹菜单、不建新目标、不替换已有位置")
        for widget in (self.hud_check, self.labels_check, self.sep_picks_check):
            display.addWidget(widget)
        display.addStretch(1)
        form.addRow("显示", display)
        root.addWidget(shared)

        self.frames_box = QGroupBox("各帧", self)
        frames_layout = QVBoxLayout(self.frames_box)
        self.table = QTableView(self)
        self.table_model = FrameTableModel(tracker, self.table)
        self.table.setModel(self.table_model)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setToolTip("双击跳到该帧；取消“拟合”保留位置但不参与拟合")
        frame_header = self.table.horizontalHeader()
        frame_header.setResizeContentsPrecision(16)
        frame_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for column in (0, *range(2, len(FrameTableModel.COLUMNS))):
            frame_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        frames_layout.addWidget(self.table)
        root.addWidget(self.frames_box, 1)

        buttons = QHBoxLayout()
        self.delete_button = QPushButton("删除所选位置", self)
        self.track_button = QPushButton("跟踪目标", self)
        self.track_button.setToolTip("从各目标的已测位置向两侧搜索。指定帧号或全序列可跨过长时间未命中的区段。"
                                     "之后复核范围内的位置并重新检查偏离轨迹的帧。")
        self.batch = m.BatchControls(tracker, self)
        root.addWidget(self.batch)
        self.export_button = QPushButton("导出…", self)
        self.export_button.setToolTip("保存为 CSV（Excel 等表格软件）或 TXT（空格分隔，可用 astropy、TOPCAT 读取），按扩展名区分")
        self.clear_button = QPushButton("清空全部", self)
        self.mode_button = QPushButton("切换到单目标", self)
        self.mode_button.setToolTip("回到单目标：当前目标成为单目标轨迹；M、Shift+M 和 HUD 随之改为单目标的")
        self.close_button = QPushButton("关闭", self)
        for button in (self.delete_button, self.track_button, self.export_button, self.clear_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.mode_button)
        buttons.addWidget(self.close_button)
        root.addLayout(buttons)

        self.target_table.itemSelectionChanged.connect(self._target_selected)
        self.target_table.itemChanged.connect(self._target_edited)
        self.model_combo.currentIndexChanged.connect(self._model_changed)
        self.new_button.clicked.connect(lambda: tracker.start_mark(new=True))
        self.delete_target_button.clicked.connect(self.delete_target)
        self.merge_button.clicked.connect(self.merge_target)
        for combo in (self.coords_combo, self.time_combo, self.meaning_combo, self.unit_combo):
            combo.currentIndexChanged.connect(self._controls_changed)
        for edit in (self.key_edit, self.exposure_edit):
            edit.editingFinished.connect(self._controls_changed)
        for check in (self.robust_check, self.winpos_check, self.auto_check, self.hud_check, self.labels_check,
                      self.sep_picks_check):
            check.toggled.connect(self._controls_changed)
        self.clip_spin.valueChanged.connect(self._controls_changed)
        self.radius_spin.valueChanged.connect(self._controls_changed)
        self.table.doubleClicked.connect(self._double_clicked)
        self.delete_button.clicked.connect(self.delete_selected)
        self.track_button.clicked.connect(self.batch.track)
        self.export_button.clicked.connect(self.batch.export)
        self.mode_button.clicked.connect(lambda: tracker.single.set_multi(False))
        self.clear_button.clicked.connect(self.clear_all)
        self.close_button.clicked.connect(self.close)
        self._restore_position()

    def _combo(self, choices) -> QComboBox:
        combo = QComboBox(self)
        for key, label in choices:
            combo.addItem(label, key)
        return combo

    # ---------------------------------------------------------- controls
    def _controls_changed(self, *_args) -> None:
        if self._syncing:
            return
        labels = self.labels_check.isChecked() if self.tracker.labels_supported else self.tracker.settings["labels"]
        self.tracker.update_settings({
            "robust": self.robust_check.isChecked(), "clip": self.clip_spin.value(),
            "coords": self.coords_combo.currentData(),
            "time_mode": self.time_combo.currentData(),
            "time_key": self.key_edit.text() or self.tracker.m.DEFAULTS["time_key"],
            "time_meaning": self.meaning_combo.currentData(), "time_unit": self.unit_combo.currentData(),
            "exposure_key": self.exposure_edit.text(), "auto": self.auto_check.isChecked(),
            "winpos": self.winpos_check.isChecked(), "radius": self.radius_spin.value(),
            "hud": self.hud_check.isChecked(), "labels": labels,
            "link_sep_picks": self.sep_picks_check.isChecked(),
        })

    def _sync_controls(self) -> None:
        s = self.tracker.settings
        for combo, key in ((self.coords_combo, "coords"), (self.time_combo, "time_mode"),
                           (self.meaning_combo, "time_meaning"), (self.unit_combo, "time_unit")):
            combo.setCurrentIndex(max(0, combo.findData(s[key])))
        for edit, key in ((self.key_edit, "time_key"), (self.exposure_edit, "exposure_key")):
            if not edit.hasFocus():  # keep what the user is typing
                edit.setText(s[key])
        self.robust_check.setChecked(s["robust"])
        self.clip_spin.setValue(s["clip"])
        self.clip_spin.setEnabled(s["robust"])
        self.auto_check.setChecked(s["auto"])
        self.winpos_check.setChecked(s["winpos"])
        self.radius_spin.setValue(s["radius"])
        self.hud_check.setChecked(s["hud"])
        self.labels_check.setChecked(s["labels"] and self.tracker.labels_supported)
        self.sep_picks_check.setChecked(s["link_sep_picks"])
        by_key = s["time_mode"] == "key"
        for widget in (self.key_edit, self.meaning_combo, self.unit_combo):
            widget.setEnabled(by_key)
        self.exposure_edit.setEnabled(by_key and s["time_meaning"] != "mid")
        active = self.tracker.active
        self.model_combo.setEnabled(active is not None)
        self.model_combo.setCurrentIndex(max(0, self.model_combo.findData(active.model if active else s["model"])))
        for button in (self.delete_target_button, self.merge_button):
            button.setEnabled(active is not None)
        self.merge_button.setEnabled(active is not None and len(self.tracker.targets) > 1)

    def _model_changed(self, *_args) -> None:
        if not self._syncing and self.tracker.active is not None:
            self.tracker.set_model(self.tracker.active, self.model_combo.currentData())

    # ----------------------------------------------------------- targets
    def _fill_targets(self) -> None:
        tracker = self.tracker
        frame = tracker.context.frame()
        path = frame.path if frame is not None else None
        wcs = tracker.fit_wcs(frame)
        table = self.target_table
        table.setRowCount(len(tracker.targets))
        for row, target in enumerate(tracker.targets):
            solution = target.solution
            prediction = tracker.prediction(target, path, wcs) if path is not None else None
            outliers = f"，离群 {len(solution.outliers)}" if solution.outliers else ""
            sigma = solution.fit.sigma if solution.ok else None
            cells = (
                target.name,
                solution.model_text.replace("自动 → ", "自动→") if solution.ok else tracker.m.MODEL_LABEL[target.model],
                f"{len(solution.usable)}/{len(target.positions)}{outliers}",
                tracker.frame_status(target, path, prediction, short=True),
                tracker.speed_text(target, prediction),
                "" if sigma is None else f"{sigma:.2f} {solution.unit}",
                "",
            )
            for column, text in enumerate(cells):
                # Items are updated in place: this also runs from an item's own itemChanged (a rename).
                item = table.item(row, column)
                if item is None:
                    item = QTableWidgetItem()
                    table.setItem(row, column, item)
                item.setText(text)
                item.setToolTip("")
                flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                if column == self.NAME_COLUMN:
                    item.setIcon(swatch(target.color))
                    flags |= Qt.ItemFlag.ItemIsEditable
                elif column == self.SHOW_COLUMN:
                    flags |= Qt.ItemFlag.ItemIsUserCheckable
                    item.setCheckState(Qt.CheckState.Checked if target.visible else Qt.CheckState.Unchecked)
                if column == 1 and not solution.ok:
                    item.setToolTip(solution.reason)
                item.setFlags(flags)
        if tracker.active in tracker.targets:
            table.selectRow(tracker.targets.index(tracker.active))
        else:
            table.clearSelection()

    def _target_selected(self) -> None:
        if self._syncing:
            return
        rows = {index.row() for index in self.target_table.selectionModel().selectedRows()}
        if len(rows) == 1:
            self.tracker.set_active(self.tracker.targets[rows.pop()])

    def _target_edited(self, item: QTableWidgetItem) -> None:
        if self._syncing or not 0 <= item.row() < len(self.tracker.targets):
            return
        target = self.tracker.targets[item.row()]
        if item.column() == self.NAME_COLUMN:
            if not self.tracker.rename(target, item.text()):
                self.refresh()  # empty or unchanged: show the name again
        elif item.column() == self.SHOW_COLUMN:
            self.tracker.set_visible(target, item.checkState() == Qt.CheckState.Checked)

    def delete_target(self) -> None:
        target = self.tracker.active
        if target is None:
            return
        if target.positions:
            answer = QMessageBox.question(self, TITLE, f"删除目标 {target.name} 及其 {len(target.positions)} 个位置？")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.tracker.delete_target(target)

    def merge_target(self) -> None:
        source = self.tracker.active
        others = [t for t in self.tracker.targets if t is not source]
        if source is None or not others:
            return
        menu = QMenu(self)
        actions = {}
        for target in others:
            action = menu.addAction(swatch(target.color), target.name)
            actions[action] = target
        chosen = menu.exec(self.merge_button.mapToGlobal(self.merge_button.rect().bottomLeft()))
        menu.deleteLater()
        if chosen in actions:
            moved = self.tracker.merge(source, actions[chosen])
            self.tracker.context.toast(f"已将 {source.name} 的 {moved} 个位置并入 {actions[chosen].name}")

    def clear_all(self) -> None:
        if self.tracker.targets:
            count = sum(len(t.positions) for t in self.tracker.targets)
            answer = QMessageBox.question(self, TITLE, f"清除全部 {len(self.tracker.targets)} 个目标和 {count} 个位置？")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.tracker.clear_all()

    # ------------------------------------------------------------- table
    def refresh(self) -> None:
        tracker = self.tracker
        self._syncing = True
        try:
            self._sync_controls()
            self._fill_targets()
            total = sum(len(t.positions) for t in tracker.targets)
            ready = sum(1 for t in tracker.targets if t.solution.ok)
            if tracker.targets:
                text = f"{len(tracker.targets)} 个目标，共 {total} 个位置，{ready} 个目标可以预测"
                active = tracker.active
                if active is not None and not active.solution.ok:
                    text += f" · {active.name}：{active.solution.reason}"
            else:
                text = "还没有目标：按 M 单击图像上的移动目标"
            self.count_label.setText(text)
            notes = list(tracker.active.solution.notes) if tracker.active is not None else []
            if not notes and tracker.active is not None and tracker.active.solution.basis == "time":
                notes = ["时间轴：头信息中的曝光中点（悬停在“时刻”列上查看来源）"]
            self.note_label.setText("\n".join(notes))
            self.note_label.setVisible(bool(notes))
            has_notes = tracker.active is not None and bool(tracker.active.solution.notes)
            self.note_label.setStyleSheet("color: #e0a040;" if has_notes else "color: #888888;")
            self.frames_box.setTitle(f"{tracker.active.name} 的各帧" if tracker.active is not None else "各帧")
            self.batch.sync()
            self.track_button.setEnabled(ready > 0)
            self._refresh_table()
        finally:
            self._syncing = False

    def _refresh_table(self) -> None:
        model = self.table_model
        target = self.tracker.active
        frame = self.tracker.context.frame()
        current = frame.path if frame is not None else None
        follow_current = current != model.current or target is not model.target
        paths, listed = self.tracker.table_paths(target)
        changed = model.paths != paths
        if changed and not follow_current and current in model.paths:
            index = model.index(model.paths.index(current), 0)
            follow_current = self.table.visualRect(index).intersects(self.table.viewport().rect())
        selected = set(self.selected_paths()) if changed and target is model.target else set()
        scroll = self.table.verticalScrollBar().value()
        model.refresh(target, paths, listed, current)
        if changed:
            self.table.doItemsLayout()  # apply the new scroll range before restoring the visible row
            self.table.verticalScrollBar().setValue(scroll)
        if selected:
            selection = self.table.selectionModel()
            for i, path in enumerate(paths):
                if path in selected:
                    selection.select(model.index(i, 0),
                                     QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
        if follow_current and current in paths:
            self.table.scrollTo(model.index(paths.index(current), 0), QAbstractItemView.ScrollHint.EnsureVisible)

    def _double_clicked(self, index: QModelIndex) -> None:
        if index.isValid() and index.column() != self.table_model.FIT_COLUMN:
            if not self.tracker.show(self.table_model.paths[index.row()]):
                self.tracker.context.toast("该文件不在当前文件列表中")

    def selected_paths(self) -> list[Path]:
        return [self.table_model.paths[index.row()] for index in self.table.selectionModel().selectedRows()]

    def delete_selected(self) -> None:
        target = self.tracker.active
        if target is None or not self.tracker.remove_positions(target, self.selected_paths()):
            self.tracker.context.toast("所选行没有目标位置")

    # -------------------------------------------------- geometry & focus
    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._file_timer is not None:
            self.tracker._files_changed()
            self._file_timer.start()

    def hideEvent(self, event) -> None:
        if self._file_timer is not None:
            self._file_timer.stop()
        super().hideEvent(event)

    def _restore_position(self) -> None:
        raw = self.tracker.context.setting(PANEL_POS_KEY)
        try:
            x, y = (int(v) for v in str(raw).split(","))
        except (TypeError, ValueError):
            return
        if any(s.availableGeometry().contains(x + 20, y + 20) for s in QGuiApplication.screens()):
            self.move(x, y)

    def _save_position(self) -> None:
        if self.isVisible():
            self.tracker.context.set_setting(PANEL_POS_KEY, f"{self.pos().x()},{self.pos().y()}")

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._save_position()

    def closeEvent(self, event) -> None:
        self._save_position()
        super().closeEvent(event)
        parent = self.parentWidget()
        if parent is not None:
            parent.activateWindow()


def register(context):
    needed = ("hud", "on_frame_changed", "files", "show_file")
    if not all(callable(getattr(context, name, None)) for name in needed):
        raise RuntimeError("需要 AstroView Lite 0.3.0 或更新")
    try:
        m = context.service("moving_target_model")
        single = context.service("moving_target")
    except LookupError as exc:
        raise RuntimeError("需要移动目标插件 moving_target 1.5.5 或更新") from exc
    if not all(callable(getattr(single, name, None)) for name in ("attach_multi", "bind_measurement")) or not all(
            callable(getattr(m, name, None)) for name in ("set_world", "search_image", "discard_replaced", "matches_plane", "TrackRun")):
        raise RuntimeError("需要移动目标插件 moving_target 1.5.5 或更新")
    try:
        centroid = context.service("sep_centroid")
    except LookupError as exc:
        raise RuntimeError("需要 sep_centroid 1.5.0 或更新") from exc
    methods = ("measure_at", "refine_at", "measure_current", "subscribe_picks")
    if not all(callable(getattr(centroid, name, None)) for name in methods):
        raise RuntimeError("需要 sep_centroid 1.5.0 或更新")
    tracker = MultiTargetTracker(context, centroid, m, single)
    context.provide("multi_target", tracker)
    single.attach_multi(tracker)
    return tracker
