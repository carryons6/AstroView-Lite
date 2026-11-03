"""Main window: file browsing, display controls, status read-out."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import math
from pathlib import Path

import numpy as np
from PySide6.QtCore import QObject, QPointF, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QFontDatabase, QImage, QKeySequence
from PySide6.QtWidgets import (
    QComboBox, QDockWidget, QFileDialog, QLabel, QLineEdit, QMainWindow,
    QPlainTextEdit, QSizePolicy, QSpinBox, QToolBar, QVBoxLayout, QWidget,
)

from . import APP_NAME
from .canvas import ImageCanvas
from .display import DisplaySettings, Rendered, render_frame
from .loader import (
    FITS_SUFFIXES, Frame, LoadError, format_world, is_supported, list_images, load,
    natural_key, raster_suffixes,
)
from .stretch import INTERVALS, STRETCHES

_DEEP_FORMATS = {
    QImage.Format.Format_Grayscale16, QImage.Format.Format_RGBX64,
    QImage.Format.Format_RGBA64, QImage.Format.Format_RGBA64_Premultiplied,
}
_GRAY_FORMATS = {QImage.Format.Format_Grayscale8, QImage.Format.Format_Grayscale16}


@dataclass
class _Result:
    frame: Frame
    rendered: Rendered


def _load_job(path: Path, hdu: int | None, plane: int, settings: DisplaySettings) -> _Result:
    frame = load(path, hdu, plane)
    return _Result(frame, render_frame(frame, settings))


def _render_job(frame: Frame, settings: DisplaySettings) -> _Result:
    return _Result(frame, render_frame(frame, settings))


class _Worker(QObject):
    """One background thread. A newer request makes older results obsolete."""

    done = Signal(int, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="astroview-lite")
        self._ticket = 0
        self._closed = False

    def submit(self, function, *args) -> int:
        self._ticket += 1
        ticket = self._ticket

        def run():
            if ticket != self._ticket or self._closed:
                return  # superseded before it started
            try:
                result = function(*args)
            except LoadError as exc:
                result = exc
            except MemoryError:
                result = LoadError("内存不足，无法显示这幅图像。")
            except Exception as exc:  # keep the viewer alive for any broken file
                result = LoadError(f"{type(exc).__name__}: {exc}")
            if ticket == self._ticket and not self._closed:
                try:
                    self.done.emit(ticket, result)
                except RuntimeError:
                    pass  # window already destroyed

        self._pool.submit(run)
        return ticket

    def is_current(self, ticket: int) -> bool:
        return ticket == self._ticket

    def shutdown(self) -> None:
        self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=True)


def format_value(value) -> str:
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    number = float(value)
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "+Inf" if number > 0 else "-Inf"
    return f"{number:.6g}"


class MainWindow(QMainWindow):
    frameChanged = Signal()  # a load or render finished (successfully or not)

    def __init__(self, settings: QSettings | None = None):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setAcceptDrops(True)
        self.resize(1280, 860)
        self._settings = settings if settings is not None else QSettings()
        self._files: list[Path] = []
        self._folder: Path | None = None  # set when browsing a whole folder
        self._index = -1
        self._frame: Frame | None = None
        self._limits: tuple[float, float] | None = None
        self._pending: dict | None = None
        self._hdu_choice: int | None = None
        self._plane_choice = 0
        self._was_maximized = False
        self._header_lines: list[str] = []

        self.canvas = ImageCanvas(self)
        self.setCentralWidget(self.canvas)

        self._worker = _Worker(self)
        self._worker.done.connect(self._on_done)
        self._busy_timer = QTimer(self, singleShot=True, interval=200)
        self._busy_timer.timeout.connect(lambda: self.canvas.set_busy(True))

        self._build_actions()
        self._build_toolbar()
        self._build_status_bar()
        self._build_header_dock()
        self.canvas.hovered.connect(self._show_cursor)
        self.canvas.zoomChanged.connect(lambda zoom: self._zoom_label.setText(f"{zoom * 100:.0f}%"))
        self._restore_settings()
        self._update_controls()
        self.canvas.setFocus()

    # ------------------------------------------------------------------ UI
    def _action(self, text: str, shortcuts=(), slot=None, *, checkable=False, tip="") -> QAction:
        action = QAction(text, self)
        action.setShortcuts([QKeySequence(s) for s in shortcuts])
        action.setCheckable(checkable)
        keys = " / ".join(QKeySequence(s).toString(QKeySequence.SequenceFormat.NativeText) for s in shortcuts)
        action.setToolTip(f"{tip or text}  ({keys})" if keys else (tip or text))
        if slot is not None:
            action.triggered.connect(slot)
        self.addAction(action)  # shortcuts work even while the toolbar is hidden
        return action

    def _build_actions(self) -> None:
        self.act_open = self._action("打开", ["Ctrl+O"], self.choose_files, tip="打开文件")
        self.act_open_dir = self._action("打开文件夹", ["Ctrl+Shift+O"], self.choose_folder)
        self.act_prev = self._action("‹ 上一张", ["Left", "PgUp", "Backspace"], lambda: self.step(-1))
        self.act_next = self._action("下一张 ›", ["Right", "PgDown", "Space"], lambda: self.step(1))
        self.act_first = self._action("第一张", ["Home"], lambda: self.go_to(0))
        self.act_last = self._action("最后一张", ["End"], lambda: self.go_to(len(self._files) - 1))
        self.act_reload = self._action("重新载入", ["F5"], self.reload)
        self.act_fit = self._action("适应窗口", ["F", "Ctrl+0"], self.canvas.fit)
        self.act_actual = self._action("1:1", ["1", "Ctrl+1"], lambda: self.canvas.actual_size(),
                                       tip="原始像素大小")
        self.act_zoom_in = self._action("放大", ["+", "=", "Ctrl++"], lambda: self.canvas.zoom_by(1.25))
        self.act_zoom_out = self._action("缩小", ["-", "Ctrl+-"], lambda: self.canvas.zoom_by(0.8))
        self.act_invert = self._action("反色", ["I"], self._request_render, checkable=True)
        self.act_fullscreen = self._action("全屏", ["F11"], self._set_fullscreen, checkable=True)
        self.act_exit_fullscreen = self._action("退出全屏", ["Esc"], lambda: self._set_fullscreen(False))

    def _combo(self, items: dict[str, str], tip: str) -> QComboBox:
        combo = QComboBox(self)
        combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        combo.setToolTip(tip)
        for key, label in items.items():
            combo.addItem(label, key)
        return combo

    def _build_toolbar(self) -> None:
        bar = QToolBar("工具栏", self)
        bar.setObjectName("mainToolbar")
        bar.setMovable(False)
        bar.setFloatable(False)
        bar.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, bar)
        self.toolbar = bar

        bar.addAction(self.act_open)
        bar.addSeparator()
        bar.addAction(self.act_prev)
        bar.addAction(self.act_next)
        bar.addSeparator()
        bar.addAction(self.act_fit)
        bar.addAction(self.act_actual)
        bar.addSeparator()

        self.hdu_combo = QComboBox(self)
        self.hdu_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hdu_combo.setToolTip("选择 HDU")
        self.hdu_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.hdu_combo.activated.connect(self._choose_hdu)
        self._hdu_action = bar.addWidget(self.hdu_combo)

        self.plane_spin = QSpinBox(self)
        self.plane_spin.setPrefix("平面 ")
        self.plane_spin.setKeyboardTracking(False)
        self.plane_spin.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.plane_spin.setToolTip("数据立方体的平面")
        self.plane_spin.valueChanged.connect(self._choose_plane)
        self.plane_spin.editingFinished.connect(self.canvas.setFocus)
        self._plane_action = bar.addWidget(self.plane_spin)

        self.stretch_combo = self._combo(STRETCHES, "拉伸函数")
        self.interval_combo = self._combo(INTERVALS, "显示范围")
        self.stretch_combo.currentIndexChanged.connect(self._request_render)
        self.interval_combo.currentIndexChanged.connect(self._request_render)
        bar.addWidget(self.stretch_combo)
        bar.addWidget(self.interval_combo)
        bar.addAction(self.act_invert)

        spacer = QWidget(self)
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        bar.addWidget(spacer)

    def _build_status_bar(self) -> None:
        status = self.statusBar()
        status.setSizeGripEnabled(False)
        self._file_label = QLabel(self)
        self._info_label = QLabel(self)
        self._cursor_label = QLabel(self)
        self._zoom_label = QLabel(self)
        self._zoom_label.setMinimumWidth(56)
        self._zoom_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        for label in (self._file_label, self._info_label, self._cursor_label, self._zoom_label):
            label.setContentsMargins(6, 0, 6, 0)
        self._cursor_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        status.addWidget(self._file_label)
        status.addWidget(self._info_label)
        status.addWidget(self._cursor_label, 1)
        status.addPermanentWidget(self._zoom_label)

    def _build_header_dock(self) -> None:
        dock = QDockWidget("头信息", self)
        dock.setObjectName("headerDock")
        dock.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea)
        panel = QWidget(dock)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(6, 6, 6, 6)
        self.header_filter = QLineEdit(panel)
        self.header_filter.setPlaceholderText("筛选关键字…")
        self.header_filter.setClearButtonEnabled(True)
        self.header_filter.textChanged.connect(self._filter_header)
        self.header_view = QPlainTextEdit(panel)
        self.header_view.setReadOnly(True)
        self.header_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.header_view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        layout.addWidget(self.header_filter)
        layout.addWidget(self.header_view)
        dock.setWidget(panel)
        dock.hide()
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        self.header_dock = dock

        self.act_header = dock.toggleViewAction()
        self.act_header.setText("头信息")
        self.act_header.setShortcut(QKeySequence("H"))
        self.act_header.setToolTip("显示头信息  (H)")
        self.addAction(self.act_header)
        self.toolbar.addAction(self.act_header)
        self.toolbar.addAction(self.act_fullscreen)

    # ------------------------------------------------------------ settings
    def _restore_settings(self) -> None:
        s = self._settings
        geometry = s.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        state = s.value("windowState")
        if state is not None:
            self.restoreState(state)
        for combo, key, default in ((self.stretch_combo, "stretch", "linear"),
                                    (self.interval_combo, "interval", "zscale")):
            index = combo.findData(s.value(key, default))
            combo.blockSignals(True)
            combo.setCurrentIndex(max(0, index))
            combo.blockSignals(False)
        self.act_invert.setChecked(str(s.value("invert", "false")).lower() == "true")

    def _save_settings(self) -> None:
        s = self._settings
        s.setValue("geometry", self.saveGeometry())
        s.setValue("windowState", self.saveState())
        s.setValue("stretch", self.stretch_combo.currentData())
        s.setValue("interval", self.interval_combo.currentData())
        s.setValue("invert", self.act_invert.isChecked())

    def display_settings(self) -> DisplaySettings:
        return DisplaySettings(self.stretch_combo.currentData(), self.interval_combo.currentData(),
                               self.act_invert.isChecked())

    # ------------------------------------------------------------- opening
    @property
    def frame(self) -> Frame | None:
        return self._frame

    def _dialog_directory(self) -> str:
        return str(self._settings.value("lastDir", str(Path.home())))

    def choose_files(self) -> None:
        fits_patterns = " ".join("*" + s for s in FITS_SUFFIXES)
        raster_patterns = " ".join("*" + s for s in raster_suffixes())
        filters = (f"图像 ({fits_patterns} {raster_patterns});;FITS ({fits_patterns});;"
                   f"其他图像 ({raster_patterns});;所有文件 (*)")
        paths, _ = QFileDialog.getOpenFileNames(self, "打开图像", self._dialog_directory(), filters)
        if paths:
            self.open_paths([Path(p) for p in paths])

    def choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "打开文件夹", self._dialog_directory())
        if folder:
            self.open_paths([Path(folder)])

    def open_paths(self, paths: list[Path]) -> None:
        """Open one file (browse its folder), one folder, or an explicit list of files."""
        paths = [Path(p).resolve() for p in paths if Path(p).exists()]
        if not paths:
            return
        self._hdu_choice, self._plane_choice = None, 0
        if len(paths) == 1 and paths[0].is_dir():
            folder, files, index = paths[0], list_images(paths[0]), 0
        elif len(paths) == 1:
            folder, files = paths[0].parent, list_images(paths[0].parent)
            if paths[0] not in files:  # e.g. an unusual extension opened explicitly
                files = sorted(files + [paths[0]], key=natural_key)
            index = files.index(paths[0])
        else:
            files = []
            for path in paths:
                files += list_images(path) if path.is_dir() else [path]
            folder, files, index = None, sorted(dict.fromkeys(files), key=natural_key), 0
        self._settings.setValue("lastDir", str(paths[0] if paths[0].is_dir() else paths[0].parent))
        self._folder, self._files = folder, files
        if not files:
            self._index = -1
            self._frame = None
            self.canvas.set_message(f"文件夹中没有可打开的图像：\n{paths[0]}")
            self._update_controls()
            return
        self.go_to(index, keep_view=False)

    def go_to(self, index: int, *, keep_view: bool = True) -> None:
        if not self._files:
            return
        self._index = max(0, min(index, len(self._files) - 1))
        self._request_load(self._files[self._index], self._hdu_choice, self._plane_choice, keep_view)

    def step(self, delta: int) -> None:
        if len(self._files) > 1:
            self.go_to((self._index + delta) % len(self._files))

    def reload(self) -> None:
        if not self._files:
            return
        current = self._files[self._index]
        if self._folder is not None:
            files = list_images(self._folder)
            if current in files:
                self._files, self._index = files, files.index(current)
        hdu, plane = (self._frame.hdu_index, self._frame.plane) if self._frame else (self._hdu_choice, 0)
        self._request_load(current, hdu, plane, True)

    def _choose_hdu(self, row: int) -> None:
        if self._frame is None:
            return
        self._hdu_choice, self._plane_choice = self.hdu_combo.itemData(row), 0
        self._request_load(self._frame.path, self._hdu_choice, 0, True)

    def _choose_plane(self, value: int) -> None:
        if self._frame is None or value - 1 == self._frame.plane:
            return
        self._hdu_choice, self._plane_choice = self._frame.hdu_index, value - 1
        self._request_load(self._frame.path, self._hdu_choice, value - 1, True)

    # ---------------------------------------------------------- background
    def _request_load(self, path: Path, hdu: int | None, plane: int, keep_view: bool) -> None:
        self._pending = {"kind": "load", "path": path, "hdu": hdu, "plane": plane, "keep_view": keep_view}
        self._worker.submit(_load_job, path, hdu, plane, self.display_settings())
        self._busy_timer.start()
        self._update_file_label()

    def _request_render(self) -> None:
        pending = self._pending
        if pending and pending["kind"] == "load":
            # Reload with the new display settings instead of rendering the old frame.
            self._request_load(pending["path"], pending["hdu"], pending["plane"], pending["keep_view"])
        elif self._frame is not None and self._frame.is_fits:
            self._pending = {"kind": "render"}
            self._worker.submit(_render_job, self._frame, self.display_settings())
            self._busy_timer.start()

    def _on_done(self, ticket: int, result) -> None:
        if not self._worker.is_current(ticket) or self._pending is None:
            return
        pending, self._pending = self._pending, None
        self._busy_timer.stop()
        self.canvas.set_busy(False)
        if isinstance(result, Exception):
            path = pending.get("path") or (self._frame.path if self._frame else None)
            self._frame, self._limits = None, None
            name = path.name if path else ""
            self.canvas.set_message(f"无法打开 {name}\n\n{result}")
            self._set_header("")
        else:
            self._frame, self._limits = result.frame, result.rendered.limits
            keep_view = pending["kind"] == "render" or pending["keep_view"]
            self.canvas.set_levels(result.rendered.levels, keep_view=keep_view,
                                   smooth_magnify=not self._frame.is_fits)
            if pending["kind"] == "load":
                self._set_header(self._frame.header)
        self._update_controls()
        self.frameChanged.emit()

    # -------------------------------------------------------------- status
    def _update_file_label(self) -> None:
        if not self._files or self._index < 0:
            self._file_label.setText("")
            self.setWindowTitle(APP_NAME)
            return
        path = self._files[self._index]
        self._file_label.setText(f"{self._index + 1} / {len(self._files)}   {path.name}")
        self._file_label.setToolTip(str(path))
        self.setWindowTitle(f"{path.name} — {APP_NAME}")

    def _update_controls(self) -> None:
        frame = self._frame
        is_fits = frame is not None and frame.is_fits
        has_image = self.canvas.has_image()
        for action in (self.act_prev, self.act_next, self.act_first, self.act_last):
            action.setEnabled(len(self._files) > 1)
        self.act_reload.setEnabled(bool(self._files))
        for action in (self.act_fit, self.act_actual, self.act_zoom_in, self.act_zoom_out):
            action.setEnabled(has_image)
        for widget in (self.stretch_combo, self.interval_combo):
            widget.setEnabled(is_fits)
        self.act_invert.setEnabled(is_fits)

        hdus = frame.hdus if is_fits else ()
        self.hdu_combo.blockSignals(True)
        self.hdu_combo.clear()
        for hdu in hdus:
            self.hdu_combo.addItem(hdu.label(), hdu.index)
        if hdus:
            self.hdu_combo.setCurrentIndex(self.hdu_combo.findData(frame.hdu_index))
        self.hdu_combo.blockSignals(False)
        self._hdu_action.setVisible(len(hdus) > 1)

        planes = frame.hdu.planes if is_fits and frame.hdu else 1
        self.plane_spin.blockSignals(True)
        self.plane_spin.setRange(1, planes)
        self.plane_spin.setSuffix(f" / {planes}")
        self.plane_spin.setValue(frame.plane + 1 if is_fits else 1)
        self.plane_spin.blockSignals(False)
        self._plane_action.setVisible(planes > 1)

        self._update_file_label()
        if frame is None:
            self._info_label.setText("")
        else:
            info = f"{frame.width} × {frame.height}   {frame.description}"
            if frame.unit:
                info += f"   {frame.unit}"
            if self._limits is not None:
                low, high = self._limits
                info += f"   显示 {format_value(low)} … {format_value(high)}"
            self._info_label.setText(info)
        if not has_image:
            self._zoom_label.setText("")

    def _show_cursor(self, point: QPointF | None) -> None:
        frame = self._frame
        if point is None or frame is None or not self.canvas.has_image():
            self._cursor_label.setText("")
            return
        u, v = point.x(), point.y()
        if not (0 <= u < frame.width and 0 <= v < frame.height):
            self._cursor_label.setText("")
            return
        column, row = int(u), int(v)
        if frame.is_fits:
            data_row = frame.height - 1 - row  # display is flipped: FITS y grows upwards
            value = format_value(frame.data[data_row, column])
            parts = [f"X {column + 1}", f"Y {data_row + 1}",
                     f"值 {value} {frame.unit}".rstrip()]
            world = format_world(frame.wcs, u - 0.5, frame.height - v - 0.5)
            if world:
                parts.append(world)
        else:
            parts = [f"X {column}", f"Y {row}", self._raster_value(frame.image, column, row)]
        self._cursor_label.setText("    ".join(parts))

    @staticmethod
    def _raster_value(image: QImage, x: int, y: int) -> str:
        color = image.pixelColor(x, y)
        if image.format() in _DEEP_FORMATS:
            rgba = color.rgba64()
            channels = (rgba.red(), rgba.green(), rgba.blue(), rgba.alpha())
        else:
            channels = (color.red(), color.green(), color.blue(), color.alpha())
        if image.format() in _GRAY_FORMATS:
            return f"值 {channels[0]}"
        text = f"RGB {channels[0]}, {channels[1]}, {channels[2]}"
        return text + f"   A {channels[3]}" if image.hasAlphaChannel() else text

    def _set_header(self, text: str) -> None:
        self._header_lines = text.splitlines()
        self._filter_header(self.header_filter.text())

    def _filter_header(self, needle: str) -> None:
        lines = self._header_lines
        needle = needle.strip().lower()
        if needle:
            lines = [line for line in lines if needle in line.lower()]
        self.header_view.setPlainText("\n".join(lines))

    # ---------------------------------------------------------- full screen
    def _set_fullscreen(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self.isFullScreen():
            self.act_fullscreen.setChecked(enabled)
            return
        if enabled:
            self._was_maximized = self.isMaximized()
            self.toolbar.hide()
            self.statusBar().hide()
            self.showFullScreen()
        else:
            self.toolbar.show()
            self.statusBar().show()
            self.showMaximized() if self._was_maximized else self.showNormal()
        self.act_fullscreen.setChecked(enabled)

    # --------------------------------------------------------------- events
    def dragEnterEvent(self, event) -> None:
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        paths = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        paths = [p for p in paths if p.is_dir() or is_supported(p)] or paths[:1]
        if paths:
            event.acceptProposedAction()
            self.open_paths(paths)

    def closeEvent(self, event) -> None:
        if self.isFullScreen():
            self._set_fullscreen(False)
        self._save_settings()
        self._worker.shutdown()
        super().closeEvent(event)
