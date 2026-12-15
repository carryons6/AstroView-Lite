"""Plugin API, version 1 — EXPERIMENTAL: names and behaviour may change until 1.0.

A plugin is a folder with ``plugin.json`` and a Python module, placed in a
plugins folder (``plugins`` beside the portable executable). The module
defines ``register(context)``; it receives a :class:`PluginContext` and adds
its menu actions there. Plugins only use this module, never the window or the
canvas directly.

``plugin.json`` holds ``id``, ``name``, ``version``, ``api_version`` (1),
``module`` and optionally ``requires``: ids of plugins that must load first
(for example a base plugin providing a library through :meth:`PluginContext.provide`).

Pixel coordinates (x, y) used by :meth:`PluginContext.frame`,
:meth:`PluginContext.pick_point` and overlays follow NumPy and SEP: zero-based,
the centre of ``data[row, col]`` is at ``(col, row)``. For FITS, row 0 is FITS
row y = 1 (drawn at the bottom), so the FITS pixel number is ``(x + 1, y + 1)``.
For ordinary images row 0 is the top row.

Threads: everything here runs on the GUI thread, including action callbacks.

Experimental extensions of API 1. AstroView Lite 0.2.0: :class:`Hud`,
:meth:`PluginContext.hud` and :meth:`PluginContext.on_frame_changed`.
AstroView Lite 0.3.0: :meth:`PluginContext.files`, :meth:`PluginContext.on_files_changed`,
:meth:`PluginContext.show_file`, :meth:`Overlay.add_cross`,
:meth:`Overlay.add_line` and dashed circles. AstroView Lite 0.3.1: manifest
``hud`` declaration, :class:`HudEntry`, :meth:`PluginContext.add_menu`,
``in_context_menu`` on :meth:`PluginContext.add_action`,
:meth:`PluginContext.set_action_in_context_menu`, :meth:`PluginContext.hud_plugins`,
:meth:`PluginContext.set_hud_visible`, :meth:`PluginContext.huds_collapsed`,
:meth:`PluginContext.set_huds_collapsed` and :meth:`PluginContext.on_plugins_changed`.
AstroView Lite 0.3.2: :meth:`Overlay.add_text`. AstroView Lite 0.3.3:
:meth:`PluginContext.open_window`. AstroView Lite 0.3.8: :meth:`PluginContext.export_layers`,
:class:`DisplayLayer` and the selected HDU's header on :class:`FrameView`.
AstroView Lite 0.3.9: primary_header, on_disable, utc_seconds and atomic_output.
The plugin API version stays 1; a plugin that needs them checks
``hasattr(context, "files")`` (or ``"hud"``, ``"hud_plugins"``, or
``hasattr(context.overlay(), "add_text")``) and declines to start, or does
without, on an older viewer.

Modules a plugin may import in the portable build: NumPy, Astropy, PySide6's
QtCore, QtGui, QtWidgets and QtNetwork, and the parts of the standard library
the viewer and those packages use (the build only ships what they import).
Anything else is not shipped; a plugin may carry its own compiled modules,
which must match the viewer's Python (CPython 3.12, 64-bit Windows, NumPy 2).
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable

from PySide6.QtGui import QAction, QColor, QImage, QPainter, QPicture

from . import APP_NAME, __version__ as APP_VERSION

if TYPE_CHECKING:
    import numpy as np
    from PySide6.QtWidgets import QMenu, QWidget

API_VERSION = 1
__all__ = ["API_VERSION", "APP_NAME", "APP_VERSION", "DisplayLayer", "DisplaySnapshot", "FileSequence", "FrameView", "Hud",
           "HudEntry", "Overlay", "PluginContext", "utc_seconds", "atomic_output"]


def utc_seconds(seconds: float | None, timesys: str) -> float | None:
    """Convert a header time (seconds since MJD 0) to the viewer's UTC convention."""
    if seconds is None or timesys in ("", "UTC", "UT", "GMT"):
        return seconds
    from astropy.time import Time
    scale = {"TAI": "tai", "GPS": "tai", "TT": "tt", "ET": "tt", "TDT": "tt", "TDB": "tdb"}.get(timesys)
    if scale is None:
        raise ValueError(f"无法识别 TIMESYS={timesys}")
    days, remainder = divmod(seconds + (19.0 if timesys == "GPS" else 0.0), 86400.0)
    return float(Time(days, remainder / 86400.0, format="mjd", scale=scale).utc.mjd * 86400.0)


@contextmanager
def atomic_output(path: Path, *, protected=(), appended=False):
    """Stage an export beside its destination. Only explicitly chosen existing paths may be replaced."""
    # For an overwrite, compare file identities without re-statting the destination for every input.
    if path.is_symlink():
        raise ValueError("不能覆盖输入文件或符号链接，请另选文件名")
    try:
        existing = path.stat()
    except FileNotFoundError:
        existing = None
    if appended and existing is not None:
        raise ValueError(f"补全扩展名后 {path.name} 已存在，请明确选择保存位置")
    for source in protected:
        if path == source:
            raise ValueError("不能覆盖输入文件或符号链接，请另选文件名")
        if existing is not None:
            try:
                source_stat = source.stat()
            except FileNotFoundError:
                continue
            if os.path.samestat(existing, source_stat):
                raise ValueError("不能覆盖输入文件或符号链接，请另选文件名")
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".avl-", suffix=path.suffix)
    os.close(fd)
    temp = Path(name)
    try:
        yield temp
        if appended and os.name == "nt":
            temp.rename(path)  # Windows rename refuses to replace existing files, including on exFAT.
        elif appended:
            # Creating a link refuses a concurrent writer even on platforms where rename replaces.
            os.link(temp, path)
        else:
            temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


@dataclass(frozen=True)
class DisplayLayer:
    """One independently selectable drawing, frozen in full-resolution display coordinates.

    Draw selected layers in their original order, on top of the snapshot. A
    painter can be scaled for a preview. No live viewer objects are retained.
    """

    group: str
    label: str
    kind: str
    picture: QPicture

    def paint(self, painter: QPainter) -> None:
        # QPicture otherwise rescales the geometry for an image with a custom print DPI.
        painter.save()
        device = painter.device()
        painter.scale(self.picture.logicalDpiX() / device.logicalDpiX(),
                      self.picture.logicalDpiY() / device.logicalDpiY())
        painter.drawPicture(0, 0, self.picture)
        painter.restore()


@dataclass(frozen=True)
class DisplaySnapshot:
    """The image that is on screen at the moment of the call, as displayed.

    ``image`` is full resolution in screen orientation (FITS row y = 1 at the
    bottom), with stretch, display range, inversion, contrast and bias already
    applied, and without cursor, marker or other overlays. FITS images are
    Grayscale8; ordinary images are RGB32 or ARGB32. The image owns its pixels.

    While another image or new display settings are still being prepared, the
    snapshot still describes the image that is visible.
    """

    image: QImage
    path: Path
    kind: str  # "fits" or "raster"
    hdu: int | None = None  # FITS HDU index shown
    plane: int = 0  # cube plane shown (0-based)
    stretch: str | None = None  # FITS only, e.g. "linear"
    interval: str | None = None  # FITS only; ignored while ``locked`` is true
    invert: bool = False
    limits: tuple[float, float] | None = None  # display range used for the FITS image
    locked: bool = False  # the range was fixed by the user, not computed
    contrast: float = 1.0  # FITS only
    bias: float = 0.5  # FITS only

    @property
    def is_fits(self) -> bool:
        return self.kind == "fits"


@dataclass(frozen=True)
class FrameView:
    """The frame on screen: its pixel values, read-only (see the coordinate note above).

    ``data`` is the displayed FITS plane as a read-only NumPy array (copy it
    before changing it); None for ordinary images. ``wcs`` is the celestial
    Astropy WCS or None. ``file_stamp`` (0.3.6+) is the displayed file's
    (mtime_ns, size) or None if unknown, not a live stat of its path.
    """

    path: Path
    kind: str
    width: int
    height: int
    data: np.ndarray | None = None
    hdu: int | None = None
    plane: int = 0
    unit: str = ""
    wcs: Any = None
    file_stamp: tuple[int, int] | None = None
    header: str = ""  # selected FITS HDU, one card per line (0.3.8+)
    primary_header: str = ""  # primary header when displaying an extension (0.3.9+)

    @property
    def is_fits(self) -> bool:
        return self.kind == "fits"


@dataclass(frozen=True)
class FileSequence:
    """The files the viewer steps through with ←/→ (experimental, AstroView Lite 0.3.0).

    ``paths`` are in display order: the folder's images in natural order, or
    the files opened together. ``index`` is the position of the file on
    screen in ``paths``, or -1 when nothing is shown or the file shown is not
    in the list. The list changes when files are added to or removed from the
    folder, or another folder is opened; ask again rather than keeping it.
    """

    paths: tuple[Path, ...] = ()
    index: int = -1

    @property
    def current(self) -> Path | None:
        return self.paths[self.index] if 0 <= self.index < len(self.paths) else None


class Overlay:
    """A plugin's own drawing layer over the image (pixel coordinates as above).

    Shapes belong to the frame they were drawn on: the file, HDU and cube
    plane shown at the time. They stay when display settings change, are
    hidden while another frame is shown and come back when that frame is
    shown again, until the viewer is closed. (Since 0.2.0; before, they were
    removed when another frame was shown.) Line widths are in screen pixels,
    so they look the same at every zoom.
    """

    def __init__(self, host, info):
        self._host = host
        self._info = info

    def add_circle(self, x: float, y: float, radius: float, color: QColor | str = "#33dd55",
                   width: float = 2.0, *, dashed: bool = False) -> None:
        """Circle of ``radius`` image pixels centred on pixel position (x, y) of the frame shown.

        ``dashed`` is an experimental extension (AstroView Lite 0.3.0).
        """
        self._host.overlay_add_circle(self._info, x, y, radius, QColor(color), width, dashed=bool(dashed))

    def add_cross(self, x: float, y: float, size: float = 8.0, color: QColor | str = "#ffaa28",
                  width: float = 2.0) -> None:
        """Upright cross centred on pixel position (x, y); ``size`` is the arm length in screen pixels.

        Experimental extension of API 1 (AstroView Lite 0.3.0).
        """
        self._host.overlay_add_cross(self._info, x, y, size, QColor(color), width)

    def add_line(self, points: Iterable[tuple[float, float]], color: QColor | str = "#ffaa28",
                 width: float = 1.5, *, dashed: bool = False) -> None:
        """Polyline through pixel positions ``points`` (at least two) of the frame shown.

        Experimental extension of API 1 (AstroView Lite 0.3.0).
        """
        checked = []
        for point in points:
            if isinstance(point, (str, bytes)) or len(point) != 2:
                raise TypeError(f"折线的点须为 (x, y) 二元组：{point!r}")
            checked.append((float(point[0]), float(point[1])))
        if len(checked) < 2:
            raise ValueError("折线至少需要两个点")
        self._host.overlay_add_line(self._info, tuple(checked), QColor(color), width, dashed=bool(dashed))

    def add_text(self, x: float, y: float, text: str, color: QColor | str = "#ffffff", *,
                 size: float = 0.0, offset: tuple[float, float] = (6.0, -6.0)) -> None:
        """One line of ``text`` beside pixel position (x, y), outlined in black so it reads on any image.

        The text's left end, centred vertically, is placed ``offset`` screen
        pixels (right, down) from the position, so it keeps its distance at
        every zoom; the default puts it up and to the right. ``size`` is a
        point size; 0 uses the viewer's font. Line breaks become spaces.

        Experimental extension of API 1 (AstroView Lite 0.3.2).
        """
        label = " ".join(str(text).split())
        if not label:
            raise ValueError("文字不能为空")
        if isinstance(offset, (str, bytes)) or len(offset) != 2:
            raise TypeError(f"offset 须为 (dx, dy) 二元组：{offset!r}")
        self._host.overlay_add_text(self._info, float(x), float(y), label, QColor(color), max(float(size), 0.0),
                                    float(offset[0]), float(offset[1]))

    def clear(self) -> None:
        """Remove this plugin's shapes from the frame shown; other frames keep theirs."""
        self._host.overlay_clear(self._info)

    def count(self) -> int:
        """Number of this plugin's shapes on the frame shown."""
        return self._host.overlay_count(self._info)


@dataclass(frozen=True)
class HudEntry:
    """A loaded plugin that declared itself as a HUD in ``plugin.json`` (experimental, 0.3.1).

    ``label`` is the display label declared in ``plugin.json`` (or derived from
    its toggle action, HUD title or plugin name). ``toggle_action`` is the
    plugin's HUD toggle :class:`QAction`, if any. ``visible`` is whether the
    plugin currently asks for its HUD panel to be shown (ignoring global HUD
    collapse).
    """

    plugin_id: str
    plugin_name: str
    label: str
    toggle_action: QAction | None = None
    visible: bool = False


class Hud:
    """A plugin's information panel in the top-right corner of the image.

    Experimental extension of API 1 (AstroView Lite 0.2.0). Each plugin has one
    panel, hidden until :meth:`set_visible`. Panels of several plugins are
    stacked top to bottom in plugin load order, below the overview map while it
    is shown; toasts are drawn over them. Panels are not part of
    :meth:`PluginContext.snapshot` and so not of exported images.

    The panel keeps its title and rows when another image is shown; the plugin
    updates them (see :meth:`PluginContext.on_frame_changed`). The viewer
    removes the panel when the plugin fails to register or is switched off.
    """

    def __init__(self, host, info):
        self._host = host
        self._info = info

    def set_title(self, title: str) -> None:
        """Heading line of the panel; "" for none."""
        self._host.hud_update(self._info, title=str(title))

    def set_rows(self, rows: Iterable[tuple[str, str]]) -> None:
        """Replace the rows: ``(label, value)`` pairs of text.

        The label is left-aligned, the value right-aligned in a fixed-width
        font; text too long for the panel is shortened with an ellipsis.
        ``("", "")`` draws a separator line.
        """
        checked = []
        for row in rows:
            if isinstance(row, (str, bytes)) or len(row) != 2:
                raise TypeError(f"HUD 行须为 (标签, 数值) 二元组：{row!r}")
            checked.append((str(row[0]), str(row[1])))
        self._host.hud_update(self._info, rows=tuple(checked))

    def set_visible(self, visible: bool) -> None:
        self._host.hud_update(self._info, visible=bool(visible))

    def is_visible(self) -> bool:
        """True when the plugin asked for the panel to be shown (also while no image is open)."""
        return self._host.hud_visible(self._info)

    def on_click(self, callback: Callable[[], None] | None) -> None:
        """Call ``callback()`` when the panel is clicked with the left button; None removes it.

        A click on the panel does nothing else: it does not pan, pin the
        read-out or end :meth:`PluginContext.pick_point`. Exceptions from
        ``callback`` count as the plugin's failures, as for actions.
        """
        self._host.hud_on_click(self._info, callback)


class PluginContext:
    """What a plugin may use. One per plugin; given to ``register``."""

    def __init__(self, host, info):
        self._host = host
        self._info = info
        self._overlay: Overlay | None = None
        self._hud: Hud | None = None

    @property
    def api_version(self) -> int:
        return API_VERSION

    @property
    def plugin_id(self) -> str:
        return self._info.id

    @property
    def plugin_dir(self) -> Path:
        return self._info.folder

    # ------------------------------------------------------------ actions
    def add_action(self, text: str, callback: Callable[[], None], *, shortcut: str = "",
                   tip: str = "", needs_image: bool = False, name: str = "",
                   in_context_menu: bool = True) -> QAction:
        """Add an entry to the image's context menu and the shortcut help.

        ``shortcut`` is the default; the user can change it in “插件快捷键…”,
        which is remembered under ``name`` (default: ``text``). A shortcut the
        viewer already uses is dropped with a warning. With ``needs_image`` the
        action is disabled while nothing is shown. With ``in_context_menu=False``
        (experimental, 0.3.1) the action is omitted from the top-level context
        menu while keeping its shortcut and remaining available for submenus.
        Exceptions from ``callback`` are caught and reported; a plugin whose
        callbacks keep failing is switched off for the session.
        """
        return self._host.add_action(self._info, text, callback, shortcut=shortcut, tip=tip,
                                     needs_image=needs_image, name=name, in_context_menu=in_context_menu)

    def add_menu(self, title: str, *, tip: str = "") -> QMenu:
        """Add a submenu to the image's context menu (experimental, AstroView Lite 0.3.1)."""
        return self._host.add_menu(self._info, title, tip=tip)

    # -------------------------------------------------------- the image
    def snapshot(self) -> DisplaySnapshot | None:
        """The image on screen as displayed (see :class:`DisplaySnapshot`); None when nothing is shown."""
        return self._host.snapshot()

    def export_layers(self) -> tuple[DisplayLayer, ...]:
        """Capture the visible frame's drawings (0.3.8+). Call together with snapshot() before opening a dialog."""
        return self._host.export_layers()

    def frame(self) -> FrameView | None:
        """The pixel values on screen (see :class:`FrameView`); None when nothing is shown."""
        return self._host.frame_view()

    def overlay(self) -> Overlay:
        """This plugin's drawing layer."""
        if self._overlay is None:
            self._overlay = Overlay(self._host, self._info)
        return self._overlay

    def pick_point(self, callback: Callable[[float, float], None], prompt: str) -> None:
        """Wait for one left click on the image, then call ``callback(x, y)`` once.

        ``prompt`` is shown over the image meanwhile. Dragging still pans, a
        click beside the image is ignored and the click does not pin the
        read-out. Esc, :meth:`cancel_pick`, another pick request or closing the
        image ends the wait without a call.
        """
        self._host.pick_point(self._info, callback, prompt)

    def is_picking(self) -> bool:
        """True while this plugin waits for a click."""
        return self._host.is_picking(self._info)

    def cancel_pick(self) -> None:
        self._host.cancel_pick(self._info)

    # ------------------------------------------- experimental (0.2.0)
    def hud(self) -> Hud:
        """This plugin's information panel (experimental extension of API 1, see :class:`Hud`)."""
        if self._hud is None:
            self._hud = Hud(self._host, self._info)
        return self._hud

    def on_frame_changed(self, callback: Callable[[], None]) -> None:
        """Call ``callback()`` after another image, HDU or cube plane is shown, or the image is closed.

        A new file version at the same path also counts (0.3.6+).
        Experimental extension of API 1. Not called when only display settings
        (stretch, range, contrast) change. By then the overlay shows the
        shapes drawn on the new frame earlier, if any, and :meth:`frame`
        describes it (None when nothing is shown). Exceptions count as the
        plugin's failures.
        """
        self._host.on_frame_changed(self._info, callback)

    # ------------------------------------------- experimental (0.3.0)
    def files(self) -> FileSequence:
        """The files the viewer steps through, and which one is shown (see :class:`FileSequence`)."""
        return self._host.file_sequence()

    def on_files_changed(self, callback: Callable[[], None]) -> None:
        """Call back when a file list is ready or a folder rescan changes its paths or order.

        A single file can appear before its directory scan finishes. Use :meth:`files`
        in the callback for the updated sequence, even if the frame on screen stayed the same.
        """
        self._host.on_files_changed(self._info, callback)

    def show_file(self, path: Path | str) -> bool:
        """Show ``path``, a file of :meth:`files`, as ←/→ would; False when it is not in the list.

        The HDU and cube plane chosen for the other files are kept. The image
        appears after the call returns, when :meth:`on_frame_changed` fires.
        """
        return self._host.show_file(Path(path))

    # ------------------------------------------- experimental (0.3.3)
    def open_window(self, path: Path | str) -> bool:
        """Open the image ``path`` in a new viewer window, as ``--new-window`` does.

        The window belongs to a second viewer process with the same plugins and
        settings; it stays open when this one closes, and the file must stay
        until it has loaded. False when ``path`` does not exist or the process
        could not be started. Experimental extension of API 1 (AstroView Lite 0.3.3).
        """
        return self._host.open_window(Path(path))

    # ------------------------------------------- experimental (0.3.1)
    def hud_plugins(self) -> list[HudEntry]:
        """Loaded plugins that declared ``hud`` in ``plugin.json``, in load order."""
        return self._host.hud_plugins()

    def set_hud_visible(self, plugin_id: str, visible: bool) -> bool:
        """Show or hide a HUD-declared plugin's panel directly; False when not loaded as a HUD."""
        return self._host.set_hud_visible(plugin_id, bool(visible))

    def huds_collapsed(self) -> bool:
        """True while all HUD panels on the canvas are temporarily collapsed."""
        return self._host.huds_collapsed()

    def set_huds_collapsed(self, collapsed: bool) -> None:
        """Temporarily hide or restore all HUD panels without changing each plugin's own state."""
        self._host.set_huds_collapsed(self._info, bool(collapsed))

    def set_action_in_context_menu(self, action: QAction, visible: bool) -> None:
        """Show or fold a plugin action in the top-level context menu without affecting its shortcut."""
        self._host.set_action_in_context_menu(self._info, action, bool(visible))

    def on_disable(self, callback: Callable[[], None]) -> None:
        """Clean up workers, subscriptions and dialogs when the host disables the plugin (0.3.9+)."""
        self._info.disable_callbacks.append(callback)

    def on_plugins_changed(self, callback: Callable[[], None]) -> None:
        """Call back after plugins are loaded, imported, disabled or updated."""
        self._host.on_plugins_changed(self._info, callback)

    # ------------------------------------------------- between plugins
    def provide(self, name: str, service: Any) -> None:
        """Offer ``service`` (any object) to plugins that list this one in ``requires``."""
        self._host.provide(self._info, name, service)

    def service(self, name: str) -> Any:
        """A service another plugin provided; LookupError when there is none."""
        return self._host.service(name)

    # ------------------------------------------------------------ other
    def ask_save_path(self, caption: str, suggested: Path, file_filter: str) -> Path | None:
        """Ask the user where to save; None when cancelled."""
        return self._host.ask_save_path(caption, suggested, file_filter)

    def toast(self, text: str) -> None:
        """Show a short message over the image."""
        self._host.toast(text)

    def dialog_parent(self) -> QWidget:
        """Parent for the plugin's own dialogs."""
        return self._host.window

    def setting(self, key: str, default=None):
        """A value the plugin saved earlier (kept in the viewer's settings, per plugin)."""
        return self._host.settings.value(self._settings_key(key), default)

    def set_setting(self, key: str, value) -> None:
        self._host.settings.setValue(self._settings_key(key), value)

    def _settings_key(self, key: str) -> str:
        return f"plugins/{self._info.id}/{key}"
