"""The multi_target example plugin: several moving targets in one sequence."""
from datetime import datetime, timedelta
import math
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from astropy.io import fits
from astropy.wcs import WCS
import numpy as np

from helpers import application, wait_for, write_field_exit_sequence
from astroview_lite.plugins import PluginHost
from astroview_lite.window import MainWindow

application()
from PySide6.QtCore import QEvent, QSettings, Qt  # noqa: E402
from PySide6.QtGui import QKeyEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from astroview_lite.canvas import OverlayCircle, OverlayLine, OverlayText  # noqa: E402

try:
    import sep
except ImportError:  # the core viewer does not need it
    sep = None

EXAMPLES = Path(__file__).resolve().parents[1] / "plugin-examples"
if not (EXAMPLES / "multi_target").exists():
    raise unittest.SkipTest("Optional plugin examples are not present in this checkout")

BASE = datetime(2026, 3, 1, 20, 0, 0)
SHAPE = (160, 200)  # rows, columns
STEP = 300.0  # s between frame starts
EXPOSURE = 60.0


def motion(name, t):
    """Position of target A, B or C at ``t`` seconds after BASE. A and C meet at frame 5 (index 4)."""
    if name == "A":
        return 30 + 0.05 * t, 30 + 0.02 * t
    if name == "B":
        return 170 - 0.04 * t, 40 + 0.03 * t
    meet = 4 * STEP + EXPOSURE / 2
    ax, ay = motion("A", meet)
    return ax - 0.02 * (t - meet), ay + 0.03 * (t - meet)


def gaussian(x, y, sigma=1.5, flux=6000.0):
    yy, xx = np.mgrid[:SHAPE[0], :SHAPE[1]]
    return flux / (2 * np.pi * sigma ** 2) * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * sigma ** 2))


def key(widget, code, text, modifiers=Qt.KeyboardModifier.NoModifier):
    for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
        QApplication.sendEvent(widget, QKeyEvent(kind, code, modifiers, text))


def write_sequence(folder: Path, count=8, names="ABC"):
    """FITS frames with a static star and moving targets; returns {name: {path: (x, y)}} at mid-exposure."""
    folder.mkdir(parents=True, exist_ok=True)
    truth = {name: {} for name in names}
    for i in range(count):
        mid = STEP * i + EXPOSURE / 2
        data = 100 + gaussian(130, 95) + np.random.default_rng(10 + i).normal(0, 2.0, SHAPE)
        path = folder / f"frame_{i + 1:02d}.fits"
        for name in names:
            x, y = motion(name, mid)
            data += gaussian(x, y)
            truth[name][path] = (x, y)
        header = fits.Header()
        header["DATE-OBS"] = (BASE + timedelta(seconds=STEP * i)).isoformat(timespec="milliseconds")
        header["EXPTIME"] = EXPOSURE
        fits.PrimaryHDU((data - 100).astype(np.float32), header).writeto(path)
    return truth


class Chooser:
    """Stands in for the menu that asks which target a click belongs to."""

    def __init__(self):
        self.calls = []
        self.answers = []

    def __call__(self, title, choices, default):
        self.calls.append((title, choices, default))
        return self.answers.pop(0) if self.answers else default


@unittest.skipIf(sep is None, "sep is not installed")
class MultiTargetTests(unittest.TestCase):
    """The plugin loaded with moving_target, sep_base and sep_centroid into a window."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(800, 600)
        self.window.show()
        self.canvas = self.window.canvas
        self.host = PluginHost(self.window, self.settings)
        self.host.load([EXAMPLES])
        self.assertIn("multi_target", self.host.loaded(), self.host.get("multi_target").error)
        self.tracker = self.host.service("multi_target")
        self.single = self.host.service("moving_target")
        self.module = sys.modules["astroview_lite_plugin_multi_target"]
        self.chooser = self.tracker.choose = Chooser()
        self.assertTrue(self.tracker.on)  # the default once multi_target is installed

    def tearDown(self):
        for panel in (self.tracker.panel, self.single.panel):
            if panel is not None:
                panel.close()
        self.window.close()
        self._tmp.cleanup()

    def open(self, folder):
        self.window.open_paths([folder])
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def go(self, path):
        if self.window.frame.path != path:
            self.assertTrue(self.tracker.show(path))
            self.assertTrue(wait_for(self.window.frameChanged), "load timed out")
        self.assertEqual(self.window.frame.path, path)

    def mark(self, truth, name, path, *, dx=1.0, dy=-0.8, **options):
        self.go(path)
        x, y = truth[name][path]
        return self.tracker.mark(x + dx, y + dy, **options)

    def shapes(self, kind):
        return [s for s in self.canvas.overlay("multi_target") if isinstance(s, kind)]

    def start_three(self, truth, frames, marked=(0, 2)):
        """T1 = A, T2 = C, T3 = B, each marked on ``marked`` frames."""
        for i in marked:
            for name in "ACB":
                self.mark(truth, name, frames[i])
        return [self.tracker.target(n) for n in ("T1", "T2", "T3")]

    def assert_near(self, position, xy, limit=0.15):
        self.assertLess(math.hypot(position.x - xy[0], position.y - xy[1]), limit)

    def test_takes_over_m_shift_m_and_the_hud(self):
        info = self.host.get("multi_target")
        direct = [a for a in info.actions if a.menu() is None]
        self.assertEqual([a.text() for a in direct], ["标记新目标", "多目标模式"])
        self.assertEqual([a.shortcut().toString() for a in direct], ["", ""])
        submenus = [a for a in info.actions if a.menu() is not None]
        self.assertEqual([a.text() for a in submenus], ["移动目标"])
        submenus[0].menu().aboutToShow.emit()
        self.assertEqual([a.text() for a in submenus[0].menu().actions() if not a.isSeparator()],
                         ["移动目标面板…", "标记新目标", "多目标模式"])
        self.assertEqual(info.warnings, [])
        self.assertTrue(self.tracker.mode_action.isChecked())
        self.assertIs(self.tracker.headers, self.single.headers)
        model = self.host.service("moving_target_model")
        self.assertIs(model, sys.modules["astroview_lite_plugin_moving_target"])
        self.assertIs(self.tracker.m, model)
        self.assertTrue(self.tracker.labels_supported)
        self.assertNotIn("multi_target", {e.plugin_id for e in self.host.hud_plugins()})  # one HUD switch
        truth = write_sequence(self.dir / "seq", names="AB", count=4)
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        # M picks a point for the targets, Shift+M opens their panel.
        key(self.canvas, Qt.Key.Key_M, "m")
        self.assertTrue(self.canvas.is_picking())
        key(self.canvas, Qt.Key.Key_M, "m")
        self.assertFalse(self.canvas.is_picking())
        self.mark(truth, "A", frames[0])
        self.assertEqual(len(self.tracker.targets), 1)
        self.assertEqual(self.single.positions, {})
        self.assertIsNotNone(self.canvas.hud("multi_target"))
        self.assertIsNone(self.canvas.hud("moving_target"))
        self.assertEqual(self.canvas.overlay("moving_target"), [])
        key(self.canvas, Qt.Key.Key_M, "M", Qt.KeyboardModifier.ShiftModifier)
        # Offscreen Qt keeps the last press's modifiers even after a synthetic release.
        # Clear Shift before other tests use QTableView.selectRow().
        key(self.canvas, Qt.Key.Key_unknown, "")
        self.assertTrue(self.tracker.panel.isVisible())
        self.assertIsNone(self.single.panel)
        # 移动目标 HUD switches the targets' HUD; the settings are moving_target's.
        self.single.hud_action.trigger()
        self.assertFalse(self.single.settings["hud"])
        self.assertIsNone(self.canvas.hud("multi_target"))
        self.single.hud_action.trigger()
        self.assertIsNotNone(self.canvas.hud("multi_target"))
        self.tracker.update_settings({"radius": 6.0})
        self.assertEqual(self.single.settings["radius"], 6.0)

    def test_clicks_go_to_the_predicted_target_or_the_chosen_one(self):
        truth = write_sequence(self.dir / "seq")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        new = self.module.NEW
        # The first click starts T1; another source on that frame defaults to a new target.
        self.mark(truth, "A", frames[0])
        self.assertEqual([t.name for t in self.tracker.targets], ["T1"])
        self.assertEqual(self.chooser.calls, [])
        self.mark(truth, "C", frames[0])
        (_, choices, default), = self.chooser.calls
        self.assertEqual(default, new)
        self.assertIn("替换本帧位置", choices[0][0])
        self.mark(truth, "B", frames[0], new=True)  # 标记新目标 does not ask
        self.assertEqual(len(self.chooser.calls), 1)
        t1, t2, t3 = self.tracker.targets
        self.assertEqual((t1.color, t2.color, t3.color), self.module.PALETTE[:3])
        self.assertIs(self.tracker.active, t3)
        # Without predictions the nearest target is offered first and preselected.
        for name, target in (("A", t1), ("C", t2), ("B", t3)):
            self.mark(truth, name, frames[2])
            _, choices, default = self.chooser.calls[-1]
            self.assertIs(default, target, name)
            self.assertIs(choices[0][1], target)
            self.assertEqual(choices[-1], ("新目标 T4", new))
            self.assertIn(frames[2], target.positions)
        self.assertEqual(len(self.chooser.calls), 4)
        self.assertTrue(all(t.solution.ok for t in self.tracker.targets))
        # With predictions a click inside one target's search radius goes straight to it.
        for name, target in (("A", t1), ("B", t3)):
            position = self.mark(truth, name, frames[5])
            self.assertIs(target.positions[frames[5]], position)
            self.assert_near(position, truth[name][frames[5]])
        self.assertEqual(len(self.chooser.calls), 4)
        # Cancelling the menu records nothing.
        self.chooser.answers = [None]
        self.go(frames[6])
        self.assertIsNone(self.tracker.mark(20, 140))
        self.assertFalse(any(frames[6] in t.positions for t in self.tracker.targets))
        # A source another target holds moves to the target the user names, and stays off the first one.
        moved = self.mark(truth, "A", frames[5], new=True)
        t4 = self.tracker.targets[-1]
        self.assertIs(t4.positions[frames[5]], moved)
        self.assertNotIn(frames[5], t1.positions)
        self.assertIn(frames[5], t1.dismissed)
        self.tracker.delete_target(t4)
        self.assertIs(self.tracker.active, t3)
        self.tracker.track_all()
        self.assertNotIn(frames[5], t1.positions)  # still removed

    def test_track_all_finds_each_target_and_leaves_crossings_out(self):
        truth = write_sequence(self.dir / "seq")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        t1, t2, t3 = self.start_three(truth, frames)
        reads = mock.patch.object(self.tracker, "_read", wraps=self.tracker._read)
        with reads as read:
            found, checked = self.tracker.track_all()
        self.assertEqual(checked, 18)  # three targets, six frames each
        self.assertEqual(read.call_count, 6)  # every frame read once
        self.assertEqual(found, 16)
        crossing = frames[4]
        for target, name in ((t1, "A"), (t2, "C"), (t3, "B")):
            for path, position in target.positions.items():
                self.assert_near(position, truth[name][path])
            expected = set(frames) - ({crossing} if name != "B" else set())
            self.assertEqual(set(target.positions), expected, name)
        self.assertEqual(t1.crossings, {crossing: (t2,)})
        self.assertEqual(t2.crossings, {crossing: (t1,)})
        self.assertEqual(t3.crossings, {})
        # The crossing is reported where the targets are listed, and the two names do not overlap.
        self.go(crossing)
        labels = {label.text: label.dy for label in self.shapes(OverlayText)}
        self.assertEqual(labels, {"T1": -6.0, "T2": -6.0 + self.module.LABEL_STEP, "T3": -6.0})
        rows = self.tracker.hud_rows()
        self.assertIn(("· T1", f"{len(t1.solution.usable)} 点 · 交会 · " + self.tracker.speed_text(
            t1, self.tracker.prediction(t1, crossing)).split(" · ")[0]), rows)
        self.tracker.set_active(t1)
        self.assertEqual(dict(self.tracker.hud_rows())["本帧"], "交会（与 T2），未加入")
        row = self.tracker.table_row(t1, crossing, 5)
        self.assertEqual(row.crossing, "T2")
        self.assertNotIn("交会", self.tracker.csv_text())
        self.assertIn("交会（与 T2）", self.tracker.csv_text(include_empty=True))
        self.assertEqual(self.tracker.track_all(), (0, 2))  # only the crossing is left, and it is still one
        # The well-constrained fits predict the crossing frame within the centroid noise.
        for target, name in ((t1, "A"), (t2, "C")):
            prediction = self.tracker.prediction(target, crossing)
            self.assertLess(math.hypot(prediction.x - truth[name][crossing][0],
                                       prediction.y - truth[name][crossing][1]), 0.15)

    def test_outside_is_per_target_and_all_outside_never_reads_pixels(self):
        paths = write_field_exit_sequence(self.dir / "seq")
        self.single.update_settings({"time_mode": "index"})
        self.open(paths[0].parent)
        for i in (0, 1):
            self.go(paths[i])
            self.tracker.mark(20 + 8*i, 16)
            self.tracker.mark(12 + i, 32, new=(i == 0))
        a, b = self.tracker.targets
        self.tracker.set_active(a)
        self.tracker.open_panel()
        with mock.patch.object(self.tracker, "_read", wraps=self.tracker._read) as read, mock.patch.object(
                self.tracker, "_try", wraps=self.tracker._try) as detect:
            self.tracker.panel.track_button.click()
            self.assertEqual({c.args[1] for c in detect.call_args_list if c.args[0] is a}, {paths[2], paths[5]})
            self.assertEqual({c.args[1] for c in detect.call_args_list if c.args[0] is b}, set(paths[2:7]))
            self.assertEqual({c.args[0] for c in read.call_args_list}, set(paths[2:7]))
            self.assertEqual((read.call_count, detect.call_count), (5, 7))
            self.assertEqual(self.tracker.track_all(), (0, 0))
            self.assertEqual((read.call_count, detect.call_count), (5, 7))
        self.assertEqual(set(a.positions), {paths[i] for i in (0, 1, 2, 5)})
        self.assertEqual(set(b.positions), set(paths[:7]))
        self.go(paths[3])
        self.assertNotIn(a, self.tracker.previews)
        self.assertEqual(dict(self.tracker.hud_rows())["本帧"], "视场外")
        self.assertFalse(a.crossings)
        self.assertNotIn("视场外", self.tracker.csv_text())
        self.assertIn("视场外", self.tracker.csv_text(include_empty=True))
        self.assertIn("outside", self.tracker.txt_text(include_empty=True))
        self.assertEqual(self.tracker.panel.table_model._row_cells(3)[0][1:4], ("视场外", "", ""))

    def test_edge_star_cannot_be_assigned_to_target_predicted_outside(self):
        paths = write_field_exit_sequence(self.dir / "seq")
        self.single.update_settings({"time_mode": "index", "link_sep_picks": True})
        self.open(paths[0].parent)
        for i in (0, 1):
            self.go(paths[i])
            self.tracker.mark(20 + 8*i, 16)
        target, = self.tracker.targets
        self.go(paths[3])
        frame = self.tracker.context.frame()
        star = self.tracker.centroid.measure_current(40, 16)
        self.assertTrue(star.ok)
        prediction = self.tracker.prediction(target, paths[3], frame.wcs)
        self.assertTrue(prediction.outside)
        self.assertLess(math.hypot(star.x - prediction.x, star.y - prediction.y), self.tracker.settings["radius"])
        self.tracker._on_sep_pick(frame, star)
        self.assertNotIn(paths[3], target.positions)
        other = self.tracker.new_target()
        edge = self.tracker.m.Position(paths[3], star.x, star.y, "auto", hdu=0)
        self.assertIsNone(self.tracker._home(edge, other))

    def test_auto_refinement_detects_every_target_on_the_frame_shown(self):
        truth = write_sequence(self.dir / "seq", names="AB")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        for i in (0, 2):
            for name in "AB":
                self.mark(truth, name, frames[i])
        t1, t2 = self.tracker.targets
        self.go(frames[3])
        self.assertEqual(len(self.tracker.previews), 2)  # winpos re-detection, drawn but not fitted
        self.assertTrue(all(s.ok for s in self.tracker.previews.values()))
        self.assertNotIn(frames[3], t1.positions)
        self.tracker.update_settings({"auto": True})
        for target, name in ((t1, "A"), (t2, "B")):
            self.assertEqual(target.positions[frames[3]].kind, "auto")
            self.assert_near(target.positions[frames[3]], truth[name][frames[3]])
        self.go(frames[6])
        self.assertEqual({frames[6]} & set(t1.positions) & set(t2.positions), {frames[6]})
        self.assertEqual(dict(self.tracker.hud_rows())["目标"], "2 个 · 本帧已定位 2 个")

    def test_drawing_labels_and_visibility(self):
        truth = write_sequence(self.dir / "seq", names="AB")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        for i in (0, 2):
            for name in "AB":
                self.mark(truth, name, frames[i])
        t1, t2 = self.tracker.targets
        self.go(frames[2])
        labels = self.shapes(OverlayText)
        self.assertEqual(sorted(label.text for label in labels), ["T1", "T2"])
        self.assertEqual({label.color.name() for label in labels}, {t1.color, t2.color})
        self.assertEqual(len(self.shapes(OverlayLine)), 2)
        rings = [s for s in self.shapes(OverlayCircle) if not s.dashed and s.width >= 2]
        self.assertEqual({ring.color.name() for ring in rings}, {t1.color, t2.color})
        self.assertEqual(max(r.width for r in rings if r.color.name() == t2.color), 2.6)  # the active target
        self.canvas.grab()
        self.tracker.update_settings({"labels": False})
        self.assertEqual(self.shapes(OverlayText), [])
        self.tracker.update_settings({"labels": True})
        self.tracker.set_visible(t1, False)
        self.assertEqual([label.text for label in self.shapes(OverlayText)], ["T2"])
        self.assertEqual(len(self.shapes(OverlayLine)), 1)
        self.tracker.set_visible(t1, True)
        self.tracker.labels_supported = False  # as on AstroView Lite 0.3.1
        self.tracker.refresh()
        self.assertEqual(self.shapes(OverlayText), [])
        self.assertEqual(len(self.shapes(OverlayLine)), 2)
        self.tracker.open_panel()
        self.assertFalse(self.tracker.panel.labels_check.isEnabled())
        self.tracker.panel.auto_check.click()  # another setting does not switch the labels off
        self.assertTrue(self.tracker.settings["labels"])

    def test_panel_models_names_merge_and_csv(self):
        truth = write_sequence(self.dir / "seq")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        t1, t2, t3 = self.start_three(truth, frames)
        self.tracker.open_panel()
        panel = self.tracker.panel
        self.assertEqual(panel.target_table.rowCount(), 3)
        self.assertEqual([panel.target_table.item(r, 0).text() for r in range(3)], ["T1", "T2", "T3"])
        self.assertEqual(panel.target_table.item(0, 2).text(), "2/2")
        # Selecting a row makes that target active and lists its frames.
        panel.target_table.selectRow(0)
        self.assertIs(self.tracker.active, t1)
        self.assertIs(panel.table_model.target, t1)
        self.assertEqual(panel.table_model.rowCount(), len(frames))
        self.assertEqual(panel.frames_box.title(), "T1 的各帧")
        # Models are per target; new targets take the one chosen last.
        panel.model_combo.setCurrentIndex(panel.model_combo.findData("quadratic"))
        self.assertEqual((t1.model, t2.model), ("quadratic", "auto"))
        self.assertFalse(t1.solution.ok)
        self.assertEqual(self.tracker.settings["model"], "quadratic")
        panel.model_combo.setCurrentIndex(panel.model_combo.findData("linear"))
        self.assertTrue(t1.solution.ok)
        # Renaming and hiding from the target table.
        panel.target_table.item(0, 0).setText("  Ceres  ")
        self.assertEqual(t1.name, "Ceres")
        panel.target_table.item(0, 0).setText("")
        self.assertEqual(panel.target_table.item(0, 0).text(), "Ceres")
        panel.target_table.item(1, panel.SHOW_COLUMN).setCheckState(Qt.CheckState.Unchecked)
        self.assertFalse(t2.visible)
        # Unticking a frame keeps the position out of the fit.
        index = panel.table_model.index(0, panel.table_model.FIT_COLUMN)
        self.assertTrue(panel.table_model.setData(index, Qt.CheckState.Unchecked.value, Qt.ItemDataRole.CheckStateRole))
        self.assertFalse(t1.positions[frames[0]].use)
        self.assertFalse(t1.solution.ok)  # one position left in the fit
        self.tracker.set_use(t1, frames[0], True)
        # Default CSV contains measurements. The optional diagnostic table also includes gaps.
        self.assertEqual(len(self.tracker.csv_text().splitlines()), 1 + sum(len(t.positions) for t in self.tracker.targets))
        lines = self.tracker.csv_text(include_empty=True).splitlines()
        self.assertEqual(lines[0].split(",")[:4], ["目标", "模型", "序号", "文件"])
        self.assertEqual(len(lines), 1 + 3 * len(frames))
        self.assertTrue(lines[1].startswith("Ceres,直线匀速,1,"))
        # Merging moves the positions the other target lacks, then deletes the merged one.
        extra = self.tracker.new_target()
        extra.positions[frames[7]] = self.tracker.m.Position(frames[7], 1.0, 2.0, "manual")
        extra.positions[frames[0]] = self.tracker.m.Position(frames[0], 9.0, 9.0, "manual")
        self.assertEqual(self.tracker.merge(extra, t1), 1)
        self.assertNotIn(extra, self.tracker.targets)
        self.assertEqual((t1.positions[frames[7]].x, t1.positions[frames[0]].kind), (1.0, "click"))
        self.assertIs(self.tracker.active, t1)
        self.assertEqual(panel.target_table.rowCount(), 3)
        # Deleting the active target selects its neighbour; clearing starts the names again.
        self.tracker.delete_target(t1)
        self.assertIs(self.tracker.active, t2)
        self.tracker.clear_all()
        self.assertEqual(panel.target_table.rowCount(), 0)
        self.assertIsNone(panel.table_model.target)
        self.assertIsNone(self.canvas.hud("multi_target"))
        self.mark(truth, "A", frames[1])
        self.assertEqual([t.name for t in self.tracker.targets], ["T1"])

    def test_sep_picks_only_join_where_they_cannot_disturb_a_track(self):
        truth = write_sequence(self.dir / "seq", names="AB", count=6)
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        api = self.tracker.centroid
        toasts = []
        self.tracker.context.toast = toasts.append
        self.tracker.update_settings({"link_sep_picks": True})
        self.assertTrue(self.single.settings["link_sep_picks"])
        x, y = truth["A"][frames[0]]
        api.pick(x + 1, y)
        self.assertEqual(self.tracker.targets, [])  # no target is started from Q
        self.assertIn("不在任何目标的预测范围内", toasts[-1])
        for i in (0, 2):
            for name in "AB":
                self.mark(truth, name, frames[i])
        t1, t2 = self.tracker.targets
        self.assertEqual(len(self.chooser.calls), 3)
        # A star measured with Q is outside every search radius: nothing changes, nothing is asked.
        self.go(frames[3])
        api.pick(130, 95)
        self.assertIn("不在任何目标的预测范围内", toasts[-1])
        self.assertFalse(any(frames[3] in t.positions for t in self.tracker.targets))
        self.assertEqual(len(self.chooser.calls), 3)
        # Another source inside a target's search radius does not replace the position it has there.
        x, y = truth["A"][frames[3]]
        held = self.tracker.m.Position(frames[3], x, y, "auto", use=False)  # unticked: the radius stays 8 px
        t1.positions[frames[3]] = held
        frame = self.tracker.context.frame()
        other = SimpleNamespace(ok=True, x=x + 3.0, y=y, r50=1.8)
        self.tracker._on_sep_pick(frame, other)
        self.assertIs(t1.positions[frames[3]], held)
        self.assertIn("T1 在本帧已有另一个位置", toasts[-1])
        # On a frame without a position, a measurement in one target's search radius joins it, without asking.
        del t1.positions[frames[3]]
        api.pick(x + 0.6, y - 0.4)
        joined = t1.positions[frames[3]]
        self.assertEqual((joined.kind, joined.sep["method"]), ("click", "extract"))
        self.assert_near(joined, (x, y))
        self.assertIs(self.tracker.active, t1)
        self.assertEqual(len(self.chooser.calls), 3)
        api.pick(5, 5)  # a failed measurement
        self.assertEqual(sum(len(t.positions) for t in self.tracker.targets), 5)
        # In the single mode the single track takes the measurement and the targets stay as they are.
        self.single.set_multi(False)
        api.pick(*truth["B"][frames[3]])
        self.assertNotIn(frames[3], t2.positions)
        self.assert_near(self.single.positions[frames[3]], truth["B"][frames[3]])

    def test_switching_modes_carries_the_track_and_swaps_marks_hud_and_panel(self):
        truth = write_sequence(self.dir / "seq", names="AB")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        # Start in the single mode and mark a track there.
        self.tracker.mode_action.trigger()
        self.assertFalse(self.tracker.on)
        self.assertFalse(self.single.settings["multi"])
        x, y = truth["B"][frames[0]]
        self.single.mark(x + 1, y)
        self.go(frames[2])
        x, y = truth["B"][frames[2]]
        self.single.mark(x + 1, y)
        self.assertTrue(self.single.solution.ok)
        self.assertIsNotNone(self.canvas.hud("moving_target"))
        self.assertIsNone(self.canvas.hud("multi_target"))
        self.single.open_panel()
        self.assertTrue(self.single.panel.mode_button.isVisible())
        # To the multi-target mode: the track becomes T1, the panel and HUD are the targets'.
        self.single.panel.mode_button.click()
        self.assertTrue(self.tracker.on and self.tracker.mode_action.isChecked())
        t1, = self.tracker.targets
        self.assertEqual(set(t1.positions), {frames[0], frames[2]})
        self.assertIsNot(t1.positions[frames[0]], self.single.positions[frames[0]])  # a copy
        self.assertFalse(self.single.panel.isVisible())
        self.assertTrue(self.tracker.panel.isVisible())
        self.assertIsNone(self.canvas.hud("moving_target"))
        self.assertIsNotNone(self.canvas.hud("multi_target"))
        self.assertEqual(self.canvas.overlay("moving_target"), [])
        self.go(frames[0])  # the single track's marks drawn there earlier stay hidden
        self.assertEqual(self.canvas.overlay("moving_target"), [])
        self.assertTrue(self.shapes(OverlayCircle))
        # Add a second target and a position to T1, select T2 and go back: T2 becomes the single track.
        self.mark(truth, "A", frames[0], new=True)
        t2 = self.tracker.targets[1]
        self.chooser.answers = [t2]
        self.mark(truth, "A", frames[3])
        self.assertEqual(set(t2.positions), {frames[0], frames[3]})
        self.tracker.panel.mode_button.click()
        self.assertFalse(self.tracker.on)
        self.assertEqual(set(self.single.positions), {frames[0], frames[3]})
        self.assertTrue(self.single.panel.isVisible())
        self.assertFalse(self.tracker.panel.isVisible())
        self.assertEqual(self.canvas.overlay("multi_target"), [])
        self.assertIsNone(self.canvas.hud("multi_target"))
        self.single.mark_action.trigger()  # M marks the single track again
        self.assertTrue(self.canvas.is_picking())
        self.single.mark_action.trigger()
        self.tracker.start_mark(new=True)  # 标记新目标 is the multi mode's only
        self.assertFalse(self.canvas.is_picking())
        # Edits in the single mode go back to the same target; no duplicate is made.
        self.single.remove([frames[3]])
        self.single.set_multi(True)
        self.assertEqual([t.name for t in self.tracker.targets], ["T1", "T2"])
        self.assertEqual(set(t2.positions), {frames[0]})
        self.assertIn(frames[3], t2.dismissed)
        self.assertEqual(set(t1.positions), {frames[0], frames[2]})
        # The mode is remembered.
        self.assertTrue(self.single._read_settings()["multi"])

    def test_enter_refreshes_non_linked_targets_world_coords(self):
        truth = write_sequence(self.dir / "seq", names="AB", count=3)
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        t1 = self.tracker.target("T1") if self.tracker.targets else None
        self.mark(truth, "A", frames[0])
        self.mark(truth, "B", frames[0], new=True)
        t1, t2 = self.tracker.targets
        self.assertIs(self.tracker.active, t2)
        self.assertTrue(self.single.set_multi(False))
        # Simulate altaz_radec updating while in single mode: enter() must refresh T1 too.
        with mock.patch.object(self.single, "update_world", wraps=self.single.update_world) as upd:
            self.assertTrue(self.single.set_multi(True))
            upd.assert_called_once()
            refreshed = list(upd.call_args.args[0])
            self.assertIn(t1.positions[frames[0]], refreshed)
            self.assertIn(t2.positions[frames[0]], refreshed)

    def test_track_all_takes_out_positions_that_do_not_belong(self):
        truth = write_sequence(self.dir / "seq")
        frames = list(truth["A"])
        self.open(self.dir / "seq")
        t1, t2, t3 = self.start_three(truth, frames)
        self.assertEqual(self.tracker.track_all(), (16, 18))
        self.assertEqual(self.tracker.last_clean, (0, 0))  # honest scatter is never taken out
        self.assertEqual([self.tracker.foreign(t) for t in (t1, t2, t3)], [[], [], []])
        # As if Q had put a star into T1 on frame 4 and B into T1 on frame 7, where B had not been found.
        position = self.tracker.m.Position
        t1.positions[frames[3]] = position(frames[3], 130.0, 95.0, "click")
        x, y = truth["B"][frames[6]]
        t1.positions[frames[6]] = position(frames[6], x, y, "click")
        del t3.positions[frames[6]]
        self.tracker.refresh()
        self.assertEqual({p.path for p in self.tracker.foreign(t1)}, {frames[3], frames[6]})
        self.assertEqual([self.tracker.foreign(t) for t in (t2, t3)], [[], []])
        found, checked = self.tracker.track_all()
        self.assertEqual(self.tracker.last_clean, (1, 1))
        self.assert_near(t1.positions[frames[3]], truth["A"][frames[3]])  # found again where it belongs
        self.assert_near(t1.positions[frames[6]], truth["A"][frames[6]])
        self.assertEqual(t1.positions[frames[6]].kind, "auto")
        self.assertEqual((t3.positions[frames[6]].x, t3.positions[frames[6]].kind), (x, "click"))  # given to B
        self.assertNotIn(frames[6], t3.crossings)
        self.assertFalse(t1.solution.outliers)
        self.assertEqual(found, 2)
        # Unticked positions are the user's to keep.
        t2.positions[frames[1]] = position(frames[1], 20.0, 20.0, "click", use=False)
        self.tracker.track_all()
        self.assertIn(frames[1], t2.positions)

    def test_sep_values_table_and_exports(self):
        truth = write_sequence(self.dir / "seq a", names="AB", count=5)  # a space in the path
        frames = list(truth["A"])
        self.open(self.dir / "seq a")
        for i in (0, 2):
            for name in "AB":
                self.mark(truth, name, frames[i])
        t1, t2 = self.tracker.targets
        clicked = t1.positions[frames[0]].sep
        self.assertEqual(clicked["method"], "extract")
        for key_ in ("flux", "flux_err", "snr", "peak", "background", "rms", "r50", "fwhm", "a", "b", "theta", "npix"):
            self.assertIsNotNone(clicked[key_], key_)
        self.assertAlmostEqual(clicked["flux"], 6000, delta=600)
        self.tracker.track_all()
        found = t1.positions[frames[1]].sep
        self.assertEqual(found["method"], "winpos")
        self.assertIsNotNone(found["flux"])
        self.assertIsNone(found["fwhm"])  # not measured from a prediction
        # The table and the HUD show them.
        self.tracker.set_active(t1)
        self.tracker.open_panel()
        model = self.tracker.panel.table_model
        self.assertEqual(model.COLUMNS[6:9], ("流量", "SNR", "FWHM"))
        flux = model.index(0, 6).data()
        self.assertEqual(flux, f"{clicked['flux']:.5g}")
        self.assertIn("椭圆", model.index(0, 6).data(Qt.ItemDataRole.ToolTipRole))
        self.assertEqual(model.index(1, 8).data(), "—")
        self.assertIn("不测形状", model.index(1, 6).data(Qt.ItemDataRole.ToolTipRole))
        self.go(frames[0])
        self.assertTrue(dict(self.tracker.hud_rows())["流量"].startswith(f"{clicked['flux']:.5g} ± "))
        # CSV: Chinese headers and every SEP value.
        csv = self.tracker.csv_text().splitlines()
        header = csv[0].split(",")
        self.assertEqual(header[:4], ["目标", "模型", "序号", "文件"])
        self.assertEqual(header[20:33], ["检测方式", "流量", "流量误差", "SNR", "峰值", "背景", "背景rms", "r50_px",
                                        "FWHM_px", "a_px", "b_px", "theta_deg", "像素数"])
        self.assertEqual(header[33:], ["HDU", "平面", "孔径标志", "目标编号"])
        self.assertEqual(len(csv), 1 + 2 * len(frames))
        # TXT: one '#' header line, then aligned rows that astropy reads, notes at the end.
        from astropy.io import ascii as astropy_ascii
        written = []

        def save(caption, suggested, file_filter):
            written.append(file_filter)
            return str(self.dir / "out.txt")
        self.host.save_dialog = save
        path = self.tracker.export_table()
        self.assertEqual(path, self.dir / "out.txt")
        self.assertIn("*.txt", written[0])
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# target "))
        self.assertTrue(text.isascii())  # readers that assume the system code page still work
        self.assertIn("# T1: model auto->linear, ", text)
        self.assertIn(" DATE-OBS+EXPTIME/2 ", text)
        table = astropy_ascii.read(str(path), format="commented_header")
        self.assertEqual(table.colnames[:4], ["target", "model", "frame", "file"])
        self.assertEqual(len(table), 2 * len(frames))
        self.assertEqual(list(table["target"][:2]), ["T1", "T1"])
        self.assertEqual(table["file"][0], str(frames[0]))  # quoted: the path has a space
        self.assertEqual((table["status"][0], table["in_fit"][0], table["method"][1]), ("click", "yes", "winpos"))
        self.assertAlmostEqual(float(table["flux"][0]), clicked["flux"], delta=0.01 * clicked["flux"])
        self.assertTrue(np.isnan(table["fwhm_px"][1]))
        self.assertTrue(np.isfinite(table["mjd"]).all())
        guessed = astropy_ascii.read(str(path))  # astropy's own guess finds the same columns
        self.assertEqual(guessed.colnames, table.colnames)
        # CSV by its extension, or without one.
        self.host.save_dialog = lambda caption, suggested, file_filter: str(self.dir / "out")
        self.assertEqual(self.tracker.export_table(), self.dir / "out.csv")
        self.assertTrue((self.dir / "out.csv").read_text(encoding="utf-8-sig").startswith("目标,模型,"))

    def test_register_needs_the_model_service(self):
        class Context:
            def __init__(self, services):
                self.services = services

            def service(self, name):
                if name not in self.services:
                    raise LookupError(name)
                return self.services[name]

            hud = on_frame_changed = files = show_file = staticmethod(lambda *a: None)

        with self.assertRaisesRegex(RuntimeError, "moving_target 1.5.5"):
            self.module.register(Context({"sep_centroid": object()}))
        with self.assertRaisesRegex(RuntimeError, "moving_target 1.5.5"):  # 1.3.0: no attach_multi
            self.module.register(Context({"moving_target_model": self.tracker.m, "moving_target": object(),
                                          "sep_centroid": object()}))
        with self.assertRaisesRegex(RuntimeError, "moving_target 1.5.5"):  # 1.5.0: no shared bounded search
            self.module.register(Context({"moving_target_model": SimpleNamespace(set_world=lambda p, w: p),
                                          "moving_target": self.single, "sep_centroid": object()}))
        with self.assertRaisesRegex(RuntimeError, "sep_centroid 1.5.0"):
            self.module.register(Context({"moving_target_model": self.tracker.m, "moving_target": self.single,
                                          "sep_centroid": object()}))

    def _check_planes(self, multi):
        if not multi:
            self.single.set_multi(False)
        tr = self.tracker if multi else self.single
        d = self.dir / "cube"
        truth = write_sequence(d, count=4, names="A")["A"]
        paths = list(truth)
        for i in (0, 1, 3):
            pix, header = fits.getdata(paths[i], header=True, memmap=False)
            cube = np.stack([np.zeros_like(pix), pix]) if i < 2 else pix[None, :, :]
            fits.writeto(paths[i], cube, header, overwrite=True)
        self.open(d)
        self.window.step_plane(1)
        self.assertTrue(wait_for(self.window.frameChanged))
        for path in paths[:2]:
            self.go(path)
            self.assertEqual(tr.mark(*truth[path]).plane, 1)
        with mock.patch.object(tr, "search", wraps=tr.search) as search:
            self.assertEqual(tr.track_all(), (0, 0))
            search.assert_not_called()
        target = tr.active if multi else tr
        self.assertEqual(set(target.positions), set(paths[:2]))
        self.assertEqual(len(target.solution.usable), 2)

    def test_single_skips_missing_planes(self):
        self._check_planes(False)

    def test_multi_skips_missing_planes(self):
        self._check_planes(True)

    def _check_sky_export(self, multi):
        if not multi:
            self.single.set_multi(False)
        tr = self.tracker if multi else self.single
        d = self.dir / "sky"
        truth = write_sequence(d, count=3, names="A")["A"]
        paths = list(truth)
        w = WCS(naxis=2)
        w.wcs.ctype = ["GLON-TAN", "GLAT-TAN"]
        w.wcs.crval, w.wcs.crpix, w.wcs.cdelt = [120., 30.], [81, 61], [-0.001, 0.001]
        for path in paths[:2]:
            with fits.open(path, mode="update") as hdul:
                hdul[0].header.update(w.to_header())
        self.open(d)
        self.single.update_settings({"coords": "sky", "model": "linear"})
        for path in paths:
            self.go(path)
            tr.mark(*truth[path])
        target = tr.active if multi else tr
        self.assertTrue(target.solution.ok)
        self.assertEqual(len(target.solution.usable), 2)
        columns, rows = tr.export_rows()
        col = {column.txt: i for i, column in enumerate(columns)}
        self.assertEqual([row[col["in_fit"]] for row in rows], [("是", "yes"), ("是", "yes"), ("否", "no")])
        p = target.positions[paths[0]]
        icrs = w.pixel_to_world(p.x, p.y).icrs
        self.assertAlmostEqual(float(rows[0][col["ra_deg"]][0]), icrs.ra.deg, places=6)
        self.assertAlmostEqual(float(rows[0][col["dec_deg"]][0]), icrs.dec.deg, places=6)

    def test_single_export_uses_actual_sky_fit(self):
        self._check_sky_export(False)

    def test_multi_export_uses_actual_sky_fit(self):
        self._check_sky_export(True)

    def test_nearest_gaps_and_frame_cache(self):
        gaps = self.module.nearest_gaps(np.array([0.0, 4.0, np.nan, 11.0]), np.array([1.0, 5.0, 10.0]))
        self.assertEqual(gaps.tolist(), [1.0, 1.0, math.inf, 1.0])
        self.assertTrue(np.isinf(self.module.nearest_gaps(np.array([1.0]), np.array([]))).all())
        reads = []

        def read(path):
            reads.append(path)
            if path == "bad":
                raise OSError("unreadable")
            return np.zeros((10, 10)), 0, None

        cache = self.module.FrameCache(read, budget=1500)  # room for one 800-byte frame
        for path in ("a", "a", "b", "a", "bad", "bad"):
            cache.get(path)
        self.assertEqual(reads, ["a", "b", "a", "bad"])
        self.assertIsNone(cache.get("bad"))


if __name__ == "__main__":
    unittest.main()
