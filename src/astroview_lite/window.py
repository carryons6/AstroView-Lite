"""Main window: file browsing, display controls, status read-out."""
from __future__ import annotations

import bisect
from concurrent.futures import Future, ThreadPoolExecutor
import math
import os
from pathlib import Path
import subprocess
import sys

import numpy as np
from PySide6.QtCore import QFileSystemWatcher, QPoint, QPointF, QSettings, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QActionGroup, QDesktopServices, QFontDatabase, QGuiApplication, QImage, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDockWidget, QFileDialog, QLabel, QLineEdit, QMainWindow, QMenu,
    QPlainTextEdit, QSizePolicy, QSpinBox, QToolBar, QToolButton, QVBoxLayout, QWidget,
)

from . import APP_NAME
from .canvas import DEFAULT_MESSAGE, ImageCanvas
from .display import DisplaySettings
from .loader import (
    FITS_SUFFIXES, Frame, format_world, is_supported, list_images, natural_key, raster_suffixes,
)
from .pipeline import FramePipeline, Result, file_stamp
from .plugin_api import DisplaySnapshot
from .stretch import DEFAULT_BIAS, DEFAULT_CONTRAST, INTERVALS, STRETCHES, color_table
from .widgets import ElidedLabel, HelpOverlay, LimitsDialog

_DEEP_FORMATS = {
    QImage.Format.Format_Grayscale16, QImage.Format.Format_RGBX64,
    QImage.Format.Format_RGBA64, QImage.Format.Format_RGBA64_Premultiplied,
}
_GRAY_FORMATS = {QImage.Format.Format_Grayscale8, QImage.Format.Format_Grayscale16}
RECENT_LIMIT = 10
WELCOME_LINKS = 6
ZOOM_MENU = (1 / 8, 1 / 4, 1 / 2, 1, 2, 4, 8, 16)
FOLDER_SETTLE_MS = 400  # directory events arrive in bursts while a file is written
WARMUP_IDLE_MS = 500  # delay Astropy import until the viewer is idle
FOLLOW_POLL_MS = 700
FOLLOW_MAX_POLLS = 120
FOLLOW_SLOW_MS = 5000  # stay responsive to late writers even without a directory notification
FOLLOW_RETRIES = 3
FITS_BLOCK = 2880


def format_value(value) -> str:
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    number = float(value)
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "+Inf" if number > 0 else "-Inf"
    return f"{number:.6g}"


def format_zoom(zoom: float) -> str:
    percent = zoom * 100
    return f"{percent:.0f}%" if percent >= 10 else f"{percent:.1f}%"


def _value_width(dtype: np.dtype) -> int:
    """Characters needed for any value of ``dtype`` as written by format_value."""
    if np.issubdtype(dtype, np.integer):
        info = np.iinfo(dtype)
        return max(len(str(info.min)), len(str(info.max)))
    return len("-1.23457e+06")


def _looks_complete(path: Path, size: int) -> bool:
    """A FITS file that is still being written is rarely a whole number of blocks."""
    if path.name.lower().endswith((".fits", ".fit", ".fts", ".fz")):
        return size % FITS_BLOCK == 0
    return True


class MainWindow(QMainWindow):
    frameChanged = Signal()  # a load or render finished (successfully or not)
    folderReady = Signal()  # an initial listing is ready or a rescan changed the navigation list
    _folderScanned = Signal(int, int, object, object, bool, bool)  # queued from scanner thread

    def __init__(self, settings: QSettings | None = None):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setAcceptDrops(True)
        self.resize(1280, 860)
        self._settings = settings if settings is not None else QSettings()
        self._files: list[Path] = []
        self._folder: Path | None = None  # set when browsing a whole folder
        self._folder_generation = 0
        self._folder_ready = True
        self._scan_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="astroview-scan")
        self._scan_id = 0
        self._applied_scan_id = 0
        self._scan_future: Future | None = None
        self._scan_in_flight = False
        self._rescan_needed = False
        self._index = -1  # the file requested last (shown, or on its way)
        self._direction = 1  # direction of travel, for read-ahead
        self._frame: Frame | None = None
        self._limits: tuple[float, float] | None = None
        self._shown_settings: DisplaySettings | None = None  # settings that rendered the image on screen
        self._pending: dict | None = None  # request on its way
        self._shown: dict | None = None  # request whose result (or error) is on screen
        self._shown_stamp = None
        self._hdu_choice: int | None = None
        self._plane_choice = 0
        self._was_maximized = False
        self._header_lines: list[str] = []
        self._locked_limits: tuple[float, float] | None = None
        self._contrast, self._bias = DEFAULT_CONTRAST, DEFAULT_BIAS
        self._adjust_from: tuple[float, float] | None = None
        self._hover: QPointF | None = None
        self._pin: QPointF | None = None
        self._follow_path: Path | None = None  # new file waiting to be completely written
        self._initial_follow_names: set[str] | None = None
        self._follow_size = -1
        self._follow_polls = 0
        self._follow_loading: Path | None = None  # followed file being loaded (retried on error)
        self._follow_retries = 0
        self.plugin_actions: list[QAction] = []  # added by plugins; listed in the context menu and help
        self._plugin_host = None

        self.canvas = ImageCanvas(self)
        self.setCentralWidget(self.canvas)
        self.help_overlay = HelpOverlay(self.canvas)

        self._pipeline = FramePipeline(self)
        self._pipeline.shown.connect(self._on_shown)
        self._busy_timer = QTimer(self, singleShot=True, interval=200)
        self._busy_timer.timeout.connect(self._show_busy)
        self._watcher = QFileSystemWatcher(self)
        self._folder_timer = QTimer(self, singleShot=True, interval=FOLDER_SETTLE_MS)
        self._folder_timer.timeout.connect(self._refresh_folder_async)
        self._watcher.directoryChanged.connect(lambda _path: self._folder_timer.start())
        self._folderScanned.connect(self._on_folder_scanned)
        self._follow_timer = QTimer(self, singleShot=True, interval=FOLLOW_POLL_MS)
        self._follow_timer.timeout.connect(self._check_follow)
        self._warmup_timer = QTimer(self, singleShot=True, interval=WARMUP_IDLE_MS)
        self._warmup_timer.timeout.connect(self._maybe_warm_up)

        self._build_actions()
        self._build_toolbar()
        self._build_status_bar()
        self._build_header_dock()
        self.canvas.hovered.connect(self._show_cursor)
        self.canvas.zoomChanged.connect(self._on_zoom_changed)
        self.canvas.clicked.connect(self._on_canvas_clicked)
        self.canvas.contextMenuRequested.connect(self._show_context_menu)
        self.canvas.adjustStarted.connect(self._on_adjust_started)
        self.canvas.adjustMoved.connect(self._on_adjust_moved)
        self.canvas.adjustFinished.connect(self._on_adjust_finished)
        self.canvas.linkActivated.connect(lambda path: self.open_paths([Path(path)]))
        self._restore_settings()
        self._update_controls()
        self._show_welcome()
        self.canvas.setFocus()
        self._warmup_timer.start()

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
        a = self._action
        self.act_open = a("打开", ["Ctrl+O"], self.choose_files, tip="打开文件")
        self.act_open_dir = a("打开文件夹", ["Ctrl+Shift+O"], self.choose_folder)
        self.act_prev = a("‹ 上一张", ["Left", "PgUp", "Backspace"], lambda: self.step(-1))
        self.act_next = a("下一张 ›", ["Right", "PgDown", "Space"], lambda: self.step(1))
        self.act_first = a("第一张", ["Home"], lambda: self.go_to(0, direction=1))
        self.act_last = a("最后一张", ["End"], lambda: self.go_to(len(self._files) - 1, direction=-1))
        self.act_reload = a("重新载入", ["F5"], self.reload)
        self.act_follow = a("跟随最新文件", ["Ctrl+L"], self._set_follow, checkable=True,
                            tip="文件夹里出现新文件时，等它写完后自动显示")
        self.act_fit = a("适应窗口", ["F", "Ctrl+0"], self.canvas.fit)
        self.act_actual = a("1:1", ["1", "Ctrl+1"], lambda: self.canvas.actual_size(), tip="原始像素大小")
        self.act_zoom_in = a("放大", ["+", "=", "Ctrl++"], lambda: self.canvas.zoom_step(1))
        self.act_zoom_out = a("缩小", ["-", "Ctrl+-"], lambda: self.canvas.zoom_step(-1))
        self.act_pan = [a(text, [key], lambda _=False, d=d: self._pan(*d)) for text, key, d in (
            ("向左平移", "Shift+Left", (-1, 0)), ("向右平移", "Shift+Right", (1, 0)),
            ("向上平移", "Shift+Up", (0, -1)), ("向下平移", "Shift+Down", (0, 1)))]
        self.act_stretch_next = a("下一种拉伸", ["S"], lambda: self._cycle(self.stretch_combo, 1))
        self.act_stretch_prev = a("上一种拉伸", ["Shift+S"], lambda: self._cycle(self.stretch_combo, -1))
        self.act_interval_next = a("下一种显示范围", ["R"], lambda: self._cycle(self.interval_combo, 1))
        self.act_interval_prev = a("上一种显示范围", ["Shift+R"], lambda: self._cycle(self.interval_combo, -1))
        self.act_invert = a("反色", ["I"], self._on_invert, checkable=True)
        self.act_lock = a("锁定范围", ["L"], self._set_lock, checkable=True,
                          tip="锁定当前显示范围，翻页时沿用，便于逐帧比对")
        self.act_limits = a("手动设置显示范围…", [], self.edit_limits)
        self.act_reset_adjust = a("重置对比度/亮度", ["Ctrl+R"], self.reset_adjust)
        self.act_plane_prev = a("上一平面", ["["], lambda: self.step_plane(-1))
        self.act_plane_next = a("下一平面", ["]"], lambda: self.step_plane(1))
        self.act_hdu_prev = a("上一个 HDU", ["Ctrl+["], lambda: self.step_hdu(-1))
        self.act_hdu_next = a("下一个 HDU", ["Ctrl+]"], lambda: self.step_hdu(1))
        self.act_copy = a("复制坐标", ["Ctrl+C"], self.copy_readout, tip="复制光标处（或固定处）的坐标和像素值")
        self.act_copy_path = a("复制文件路径", ["Ctrl+Shift+C"], self.copy_path)
        self.act_reveal = a("在资源管理器中显示", [], self.reveal_in_explorer)
        self.act_fullscreen = a("全屏", ["F11"], self._set_fullscreen, checkable=True)
        self.act_escape = a("取消 / 退出全屏 / 取消固定", ["Esc"], self._escape)
        self.act_help = a("快捷键", ["F1", "?"], self.toggle_help)
        self.act_update = a("检查更新…", slot=self.check_updates, tip="检查主程序新版本，设置 GitHub 下载镜像")
        self.act_plugins = a("插件…", slot=self.show_plugin_manager, tip="查看已安装的插件或导入新插件")
        self.act_plugins.setEnabled(False)

    def check_updates(self) -> None:
        from .update_dialog import UpdateDialog
        dialog = UpdateDialog(self._settings, self)
        dialog.exec()
        dialog.deleteLater()
        if dialog.committed:
            self.close()
            QApplication.quit()
        else:
            self.canvas.setFocus()

    def set_plugin_host(self, host) -> None:
        self._plugin_host = host
        self.act_plugins.setEnabled(host is not None)
        if self.help_overlay.isVisible():
            self.help_overlay.set_sections(self._help_sections())

    def show_plugin_manager(self) -> None:
        if self._plugin_host is not None:
            from .plugin_dialogs import PluginManagerDialog
            dialog = PluginManagerDialog(self._plugin_host, self)
            dialog.exec()
            dialog.deleteLater()
            if self.help_overlay.isVisible():
                self.help_overlay.set_sections(self._help_sections())
            self.activateWindow()
            self.canvas.setFocus()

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

        self.recent_menu = QMenu("最近打开", self)
        self.recent_menu.setToolTipsVisible(True)
        self.recent_menu.aboutToShow.connect(lambda: self._fill_recent_menu(self.recent_menu))
        self.open_button = QToolButton(self)
        self.open_button.setDefaultAction(self.act_open)
        self.open_button.setMenu(self.recent_menu)
        self.open_button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.open_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        bar.addWidget(self.open_button)
        bar.addAction(self.act_plugins)
        bar.addAction(self.act_update)
        bar.addSeparator()
        bar.addAction(self.act_prev)
        bar.addAction(self.act_next)
        bar.addSeparator()
        bar.addAction(self.act_fit)
        bar.addAction(self.act_actual)
        bar.addSeparator()

        self.hdu_combo = QComboBox(self)
        self.hdu_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hdu_combo.setToolTip("选择 HDU  (Ctrl+[ / Ctrl+])")
        self.hdu_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.hdu_combo.activated.connect(self._choose_hdu)
        self._hdu_action = bar.addWidget(self.hdu_combo)

        self.plane_spin = QSpinBox(self)
        self.plane_spin.setPrefix("平面 ")
        self.plane_spin.setKeyboardTracking(False)
        self.plane_spin.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.plane_spin.setToolTip("数据立方体的平面  ([ / ])")
        self.plane_spin.valueChanged.connect(self._choose_plane)
        self.plane_spin.editingFinished.connect(self.canvas.setFocus)
        self._plane_action = bar.addWidget(self.plane_spin)

        self.stretch_combo = self._combo(STRETCHES, "拉伸函数  (S / Shift+S)")
        self.interval_combo = self._combo(INTERVALS, "显示范围  (R / Shift+R)")
        self.stretch_combo.currentIndexChanged.connect(self._on_stretch_changed)
        self.interval_combo.currentIndexChanged.connect(self._on_interval_changed)
        self.interval_combo.activated.connect(self._on_interval_activated)
        bar.addWidget(self.stretch_combo)
        bar.addWidget(self.interval_combo)
        bar.addAction(self.act_invert)
        bar.addAction(self.act_lock)

        spacer = QWidget(self)
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        bar.addWidget(spacer)

    def _build_status_bar(self) -> None:
        status = self.statusBar()
        status.setSizeGripEnabled(False)
        self._file_label = ElidedLabel(self, max_width=380)
        self._info_label = QLabel(self)
        self._cursor_label = QLabel(self)
        # Fixed-width digits and padded fields: the read-out does not jump while the cursor moves.
        self._cursor_label.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self._cursor_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._cursor_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        for label in (self._file_label, self._info_label, self._cursor_label):
            label.setContentsMargins(6, 0, 6, 0)

        self._limits_button = QToolButton(self)
        self._limits_button.setAutoRaise(True)
        self._limits_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._limits_button.setToolTip("当前显示范围；点击手动设置")
        self._limits_button.clicked.connect(self.edit_limits)

        self.zoom_menu = QMenu(self)
        self.zoom_menu.aboutToShow.connect(self._fill_zoom_menu)
        self._zoom_button = QToolButton(self)
        self._zoom_button.setAutoRaise(True)
        self._zoom_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._zoom_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._zoom_button.setMenu(self.zoom_menu)
        self._zoom_button.setToolTip("缩放比例；点击选择")
        self._zoom_button.setMinimumWidth(64)

        status.addWidget(self._file_label)
        status.addWidget(self._info_label)
        status.addWidget(self._cursor_label, 1)
        status.addPermanentWidget(self._limits_button)
        status.addPermanentWidget(self._zoom_button)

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
                               self.act_invert.isChecked(), self._locked_limits)

    def recent_paths(self) -> list[str]:
        value = self._settings.value("recent", [])
        if isinstance(value, str):  # INI files store a one-item list as a plain string
            value = [value]
        return [str(p) for p in (value or []) if p]

    def _add_recent(self, path: Path) -> None:
        items = [p for p in self.recent_paths() if Path(p) != path]
        self._settings.setValue("recent", ([str(path)] + items)[:RECENT_LIMIT])

    def _clear_recent(self) -> None:
        self._settings.setValue("recent", [])

    @staticmethod
    def _recent_label(path: str) -> tuple[str, str]:
        p = Path(path)
        return (p.name or path), (str(p.parent) if p.name else "")

    def _fill_recent_menu(self, menu: QMenu) -> None:
        menu.clear()
        items = [p for p in self.recent_paths() if Path(p).exists()]
        if not items:
            menu.addAction("（无）").setEnabled(False)
            return
        for path in items:
            name, folder = self._recent_label(path)
            action = menu.addAction(f"{name}    {folder}" if folder else name)
            action.setToolTip(path)
            action.triggered.connect(lambda _=False, p=path: self.open_paths([Path(p)]))
        menu.addSeparator()
        menu.addAction("清除记录", self._clear_recent)

    def _show_welcome(self) -> None:
        links = [(*self._recent_label(p), p) for p in self.recent_paths() if Path(p).exists()]
        self.canvas.set_message(DEFAULT_MESSAGE, links[:WELCOME_LINKS])

    # ------------------------------------------------------------- opening
    @property
    def frame(self) -> Frame | None:
        return self._frame

    def display_snapshot(self) -> DisplaySnapshot | None:
        """The image on screen at full resolution, as displayed (experimental plugin API).

        Describes what is visible now, not a request still on its way.
        """
        frame = self._frame
        image = self.canvas.displayed_image()
        if frame is None or image is None:
            return None
        if not frame.is_fits:
            return DisplaySnapshot(image=image, path=frame.path, kind=frame.kind)
        settings = self._shown_settings or self.display_settings()
        return DisplaySnapshot(
            image=image, path=frame.path, kind=frame.kind, hdu=frame.hdu_index, plane=frame.plane,
            stretch=settings.stretch, interval=settings.interval, invert=settings.invert,
            limits=self._limits, locked=settings.limits is not None,
            contrast=self._contrast, bias=self._bias)

    def _shown_path(self) -> Path | None:
        return self._shown["path"] if self._shown else None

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
        """Open one file (load it immediately, scan its folder in background), one folder, or a list."""
        paths = [Path(p).resolve() for p in paths if Path(p).exists()]
        if not paths:
            self.canvas.show_toast("找不到要打开的文件")
            return
        self._hdu_choice, self._plane_choice = None, 0
        self._folder_generation += 1
        self._folder_timer.stop()
        self._follow_timer.stop()
        self._warmup_timer.stop()
        self._rescan_needed = False
        self._follow_path = self._follow_loading = None
        self._initial_follow_names = None
        self._settings.setValue("lastDir", str(paths[0] if paths[0].is_dir() else paths[0].parent))
        self._add_recent(paths[0] if len(paths) == 1 else paths[0].parent)

        if len(paths) == 1 and paths[0].is_dir():
            folder = paths[0]
            self._folder = folder
            self._files = []
            self._clear_selection()
            self._folder_ready = False
            self._watch(folder)
            self._remember_initial_follow_names()
            self._update_controls()
            self._start_folder_scan(folder, initial_open=True, announce=False)
            return

        if len(paths) == 1:
            target = paths[0]
            folder = target.parent
            self._folder = folder
            self._files = [target]
            self._index = 0
            self._folder_ready = False
            self._watch(folder)
            self.go_to(0, keep_view=False, direction=1)
            self._remember_initial_follow_names()
            self._start_folder_scan(folder, initial_open=True, announce=False)
            return

        files = []
        for path in paths:
            files += list_images(path) if path.is_dir() else [path]
        files = sorted(dict.fromkeys(files), key=natural_key)
        self._folder, self._files = None, files
        self._folder_ready = True
        self._watch(None)
        if self.act_follow.isChecked():
            self.act_follow.setChecked(False)
        if not files:
            self._show_empty_folder(paths[0])
        else:
            self.go_to(0, keep_view=False, direction=1)
        self.folderReady.emit()

    def open_from_instance(self, paths: list[str]) -> None:
        """Files handed over by a second launch (e.g. a double-click in Explorer)."""
        self.bring_to_front()
        if paths:
            self.open_paths([Path(p) for p in paths])

    def bring_to_front(self) -> None:
        if self.isMinimized():
            self.setWindowState((self.windowState() & ~Qt.WindowState.WindowMinimized)
                                | Qt.WindowState.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()

    def _clear_selection(self) -> None:
        if self._index >= 0:
            self._pipeline.cancel_pending()
        self._index = -1
        self._pending = None

    def _show_empty_folder(self, folder: Path) -> None:
        self._clear_selection()
        self._shown = None
        self._frame, self._limits, self._shown_settings = None, None, None
        self._busy_timer.stop()
        self.canvas.set_busy(False)
        self._set_pin(None, quiet=True)
        self.canvas.set_message(f"文件夹中没有可打开的图像：\n{folder}")
        self._set_header("")
        self._update_controls()

    def go_to(self, index: int, *, keep_view: bool = True, direction: int | None = None) -> None:
        if not self._files:
            return
        self._index = max(0, min(index, len(self._files) - 1))
        if direction:
            self._direction = 1 if direction > 0 else -1
        self._request(self._files[self._index], self._hdu_choice, self._plane_choice, keep_view)

    def file_list(self) -> list[Path]:
        """The files ←/→ step through, in order."""
        return list(self._files)

    def show_file(self, path: Path) -> bool:
        """Show ``path`` from the file list, keeping the view; False when it is not in the list."""
        try:
            index = self._files.index(Path(path))
        except ValueError:
            return False
        self.go_to(index, keep_view=True, direction=1 if index >= self._index else -1)
        return True

    def step(self, delta: int) -> None:
        count = len(self._files)
        if count < 2:
            return
        target = self._index + delta
        if target >= count:
            self.canvas.show_toast("已回到第一张")
        elif target < 0:
            self.canvas.show_toast("已跳到最后一张")
        self.go_to(target % count, direction=delta)

    def reload(self) -> None:
        if not self._files:
            if self._folder is not None:
                self._refresh_folder(announce=False)
            return
        target = self._files[self._index]
        self._pipeline.forget(target)
        if self._folder is not None:
            self._refresh_folder(announce=False)  # shows a neighbour if the file is gone
            if target not in self._files:
                return
        frame = self._frame
        if frame is not None and frame.path == target:
            hdu, plane = frame.hdu_index, frame.plane
        else:
            hdu, plane = self._hdu_choice, self._plane_choice
        self._request(target, hdu, plane, True)

    def _choose_hdu(self, row: int) -> None:
        if self._frame is None:
            return
        self._hdu_choice, self._plane_choice = self.hdu_combo.itemData(row), 0
        self._request(self._frame.path, self._hdu_choice, 0, True)

    def _choose_plane(self, value: int) -> None:
        if self._frame is None:
            return
        self._hdu_choice, self._plane_choice = self._frame.hdu_index, value - 1
        self._request(self._frame.path, self._hdu_choice, value - 1, True)

    def step_plane(self, delta: int) -> None:
        frame = self._frame
        planes = frame.hdu.planes if frame is not None and frame.is_fits and frame.hdu else 1
        if planes < 2:
            return
        plane = (self.plane_spin.value() - 1 + delta) % planes  # the spin box holds the latest request
        self.plane_spin.setValue(plane + 1)
        self.canvas.show_toast(f"平面 {plane + 1} / {planes}")

    def step_hdu(self, delta: int) -> None:
        if self._frame is None or self.hdu_combo.count() < 2:
            return
        row = (self.hdu_combo.currentIndex() + delta) % self.hdu_combo.count()
        self.hdu_combo.setCurrentIndex(row)
        self._choose_hdu(row)
        self.canvas.show_toast(f"HDU {self.hdu_combo.itemText(row)}")

    # ---------------------------------------------------------- background
    def _request(self, path: Path, hdu: int | None, plane: int, keep_view: bool) -> None:
        payload = {"path": path, "hdu": hdu, "plane": plane, "keep_view": keep_view}
        self._pending = payload
        if self._pipeline.request(path, hdu, plane, self.display_settings(), payload):
            self._busy_timer.stop()  # cached: on screen at the next event-loop turn
        else:
            self._busy_timer.start()

    def _request_render(self) -> None:
        """Display settings changed: redo the request in flight, or the frame on screen."""
        request = self._pending
        if request is None and self._frame is not None and self._frame.is_fits:
            request = dict(self._shown, keep_view=True)
        if request is not None:
            self._request(request["path"], request["hdu"], request["plane"], request["keep_view"])

    def _show_busy(self) -> None:
        if self._pending is None:
            return
        path = self._pending["path"]
        self.canvas.set_busy(True, f"加载中  {self._position_text(path)}  {path.name}")

    def _on_shown(self, payload: dict, result) -> None:
        if payload is not self._pending:
            return
        self._pending = None
        self._busy_timer.stop()
        self.canvas.set_busy(False)
        path = payload["path"]
        if not isinstance(result, Result) and self._retry_follow_later(path):
            return  # keep the previous image while a just-written file settles
        previous = self._frame
        self._shown = payload
        self._shown_stamp = result.frame.file_stamp if isinstance(result, Result) else file_stamp(path)
        if not isinstance(result, Result):
            self._frame, self._limits, self._shown_settings = None, None, None
            self.canvas.set_message(f"无法打开 {path.name}\n\n{result}")
            self._set_header("")
            self._set_pin(None, quiet=True)
        else:
            frame = result.frame
            self._frame, self._limits = frame, result.rendered.limits
            self._shown_settings = result.settings
            self.canvas.set_levels(result.rendered.levels, keep_view=payload["keep_view"],
                                   smooth_magnify=not frame.is_fits)
            if frame is not previous:
                self._set_header(frame.header)
            same_size = previous is not None and (previous.width, previous.height) == (frame.width, frame.height)
            if self._pin is not None and not same_size:
                self._set_pin(None, quiet=True)
            if path == self._follow_loading:
                self._follow_loading = None
        self._flush_completed_scan()
        self._update_controls()
        self._refresh_readout()
        self._schedule_read_ahead()
        self._schedule_warm_up()
        self.frameChanged.emit()

    def _schedule_warm_up(self) -> None:
        if not self._pipeline._warmed_up:
            self._warmup_timer.start()

    def _maybe_warm_up(self) -> None:
        if self._pipeline._warmed_up:
            return
        if not self._pipeline.busy and self._pending is None and self._folder_ready:
            self._pipeline.warm_up()
        else:
            self._warmup_timer.start()

    def _schedule_read_ahead(self) -> None:
        count = len(self._files)
        if count < 2 or not 0 <= self._index < count:
            return
        order = []
        for j in ((self._index + self._direction) % count, (self._index - self._direction) % count):
            if j != self._index and j not in order:
                order.append(j)
        items = [(self._files[j], self._hdu_choice, self._plane_choice) for j in order]
        self._pipeline.read_ahead(items, self.display_settings())

    # ------------------------------------------------------- folder watching
    def _watch(self, folder: Path | None) -> None:
        watched = self._watcher.directories()
        if watched:
            self._watcher.removePaths(watched)
        if folder is not None:
            self._watcher.addPath(str(folder))

    def _start_folder_scan(self, folder: Path, *, initial_open: bool, announce: bool) -> None:
        if self._scan_in_flight and not initial_open:
            self._rescan_needed = True
            return
        self._scan_id += 1
        scan_id = self._scan_id
        generation = self._folder_generation
        self._scan_in_flight = True
        self._scan_future = self._scan_pool.submit(
            self._run_folder_scan, scan_id, generation, folder, initial_open, announce
        )

    def _run_folder_scan(self, scan_id: int, generation: int, folder: Path,
                         initial_open: bool, announce: bool):
        files = list_images(folder)
        payload = (scan_id, generation, folder, files, initial_open, announce)
        try:
            self._folderScanned.emit(*payload)
        except RuntimeError:
            pass  # window already destroyed
        return payload

    def _flush_completed_scan(self) -> None:
        """Apply a background folder scan immediately if it already finished before the first frame."""
        future = self._scan_future
        if future is None or not future.done():
            return
        try:
            payload = future.result()
        except Exception:
            return
        self._on_folder_scanned(*payload)

    def _on_folder_scanned(self, scan_id: int, generation: int, folder: Path,
                           files: list[Path], initial_open: bool, announce: bool) -> None:
        if scan_id <= self._applied_scan_id:
            return
        self._applied_scan_id = scan_id
        if scan_id == self._scan_id:
            self._scan_in_flight = False
            self._scan_future = None
        if generation != self._folder_generation or self._folder != folder:
            return  # stale scan from a previous folder: discard
        self._apply_folder_files(folder, files, initial_open=initial_open, announce=announce)
        if self._rescan_needed and self._folder == folder:
            self._rescan_needed = False
            self._start_folder_scan(folder, initial_open=False, announce=True)

    def _refresh_folder_async(self) -> None:
        if self._folder is not None:
            self._start_folder_scan(self._folder, initial_open=False, announce=True)

    def _refresh_folder(self, *, announce: bool = True) -> None:
        """Synchronously re-list the current folder (used by reload and tests)."""
        folder = self._folder
        if folder is None:
            return
        self._apply_folder_files(folder, list_images(folder), initial_open=False, announce=announce)

    def _apply_folder_files(self, folder: Path, files: list[Path], *,
                            initial_open: bool, announce: bool) -> None:
        """Merge a scanned directory listing into the active file list."""
        target = self._files[self._index] if 0 <= self._index < len(self._files) else None
        if target is not None and target not in files and target.is_file():
            files = sorted(files + [target], key=natural_key)  # opened explicitly, unusual name
        known = set(self._files)
        added = [p for p in files if p not in known]
        notify = initial_open or not self._folder_ready or files != self._files
        self._files = files
        was_ready = self._folder_ready
        self._folder_ready = True
        if not was_ready and self.act_follow.isChecked():
            names = self._initial_follow_names
            added = [p for p in added if names is not None and p.name not in names]
            self._initial_follow_names = None
        if not files:
            self._show_empty_folder(folder)
            if notify:
                self.folderReady.emit()
            return
        if target in files:
            self._index = files.index(target)
        elif initial_open and target is None:
            self.go_to(0, keep_view=False, direction=1)
        else:
            keys = [natural_key(p) for p in files]
            index = bisect.bisect_left(keys, natural_key(target)) if target is not None else 0
            self.go_to(min(index, len(files) - 1), keep_view=True)
        if self.act_follow.isChecked():
            if added and (not initial_open or not was_ready):
                self._start_follow(max(added, key=lambda p: (file_stamp(p) or (0, 0))[0]))
            elif self._follow_path is not None and self._follow_polls >= FOLLOW_MAX_POLLS:
                # The late file is already listed: a rescan won't report it in `added` again.
                self._start_follow(self._follow_path)
            elif (not initial_open and self._shown_path() in files and self._follow_path is None
                  and file_stamp(self._shown_path()) != self._shown_stamp):
                self._start_follow(self._shown_path())  # the file on screen was rewritten
        elif not initial_open and added and announce:
            self.canvas.show_toast(f"新增 {len(added)} 个文件，共 {len(files)} 个")
        self._update_controls()
        self._schedule_read_ahead()
        if notify:
            self.folderReady.emit()

    def _remember_initial_follow_names(self) -> None:
        # A directoryChanged notification does not say which names were added.
        # When follow is enabled before the first full scan, capture names once
        # at activation; metadata, format checks and sorting stay on the scanner.
        self._initial_follow_names = None
        if self._folder_ready or self._folder is None or not self.act_follow.isChecked():
            return
        try:
            self._initial_follow_names = set(os.listdir(self._folder))
        except OSError:
            pass  # do not treat an unreadable baseline as an empty directory

    def _set_follow(self, enabled: bool) -> None:
        if enabled and self._folder is None:
            self.act_follow.setChecked(False)
            self.canvas.show_toast("跟随最新文件只在浏览文件夹时可用")
            return
        self._follow_path = self._follow_loading = None
        self._remember_initial_follow_names()
        self._follow_timer.stop()
        self.canvas.show_toast("跟随最新文件：开（新文件写完后自动显示）" if enabled else "跟随最新文件：关")
        self._update_controls()

    def _start_follow(self, path: Path) -> None:
        self._follow_timer.stop()
        if self._follow_timer.interval() == FOLLOW_SLOW_MS:
            self._follow_timer.setInterval(FOLLOW_POLL_MS)
        self._follow_path, self._follow_size, self._follow_polls = path, -1, 0
        self._check_follow()

    def _check_follow(self) -> None:
        path = self._follow_path
        if path is None or not self.act_follow.isChecked():
            return
        stamp = file_stamp(path)
        if stamp is None:
            self._follow_path = None
            return
        size = stamp[1]
        if size > 0 and size == self._follow_size and _looks_complete(path, size):
            self._follow_path = None
            if path in self._files:
                self._follow_loading, self._follow_retries = path, 0
                self.go_to(self._files.index(path), keep_view=True, direction=1)
            return
        if self._follow_polls >= FOLLOW_MAX_POLLS and size != self._follow_size:
            self._follow_polls = 0  # resume the usual stability check when writing resumes
            self._follow_timer.setInterval(FOLLOW_POLL_MS)
        self._follow_size = size
        self._follow_polls += 1
        if self._follow_polls == FOLLOW_MAX_POLLS:
            self.canvas.show_toast(f"{path.name} 尚未写完，继续低频检查")
            self._follow_timer.setInterval(FOLLOW_SLOW_MS)
        self._follow_timer.start()

    def _retry_follow_later(self, path: Path) -> bool:
        if (path != self._follow_loading or not self.act_follow.isChecked()
                or self._follow_retries >= FOLLOW_RETRIES):
            return False
        self._follow_retries += 1
        QTimer.singleShot(1000, lambda: self._retry_follow(path))
        return True

    def _retry_follow(self, path: Path) -> None:
        if (path == self._follow_loading and self._pending is None
                and 0 <= self._index < len(self._files) and self._files[self._index] == path):
            self._request(path, self._hdu_choice, self._plane_choice, True)

    # --------------------------------------------------- display adjustments
    def _cycle(self, combo: QComboBox, delta: int) -> None:
        if combo.isEnabled():
            combo.setCurrentIndex((combo.currentIndex() + delta) % combo.count())

    def _on_stretch_changed(self) -> None:
        self.canvas.show_toast(f"拉伸：{self.stretch_combo.currentText()}")
        self._request_render()

    def _on_interval_changed(self) -> None:
        unlocked = self._locked_limits is not None
        self._locked_limits = None
        self.act_lock.setChecked(False)
        self.canvas.show_toast(f"显示范围：{self.interval_combo.currentText()}" + ("（已解除锁定）" if unlocked else ""))
        self._request_render()

    def _on_interval_activated(self, row: int) -> None:
        # Re-selecting the active interval in the toolbar combo unlocks a fixed range.
        if row == self.interval_combo.currentIndex() and self._locked_limits is not None:
            self._on_interval_changed()

    def _on_invert(self) -> None:
        self.canvas.show_toast("反色：开" if self.act_invert.isChecked() else "反色：关")
        self._request_render()

    def _set_lock(self, enabled: bool) -> None:
        if enabled:
            if self._limits is None:
                self.act_lock.setChecked(False)
                return
            self._locked_limits = self._limits
            low, high = self._limits
            self.canvas.show_toast(f"已锁定显示范围 {format_value(low)} … {format_value(high)}")
            self._schedule_read_ahead()  # neighbours must use the locked range
        else:
            self._locked_limits = None
            self.canvas.show_toast(f"已解除锁定，按 {self.interval_combo.currentText()} 计算")
            self._request_render()
        self._update_controls()

    def edit_limits(self) -> None:
        frame = self._frame
        if frame is None or not frame.is_fits:
            return
        low, high = self._limits or (0.0, 1.0)
        dialog = LimitsDialog(self, low, high, frame.unit)
        if dialog.exec() and dialog.limits() is not None:
            self.lock_limits(dialog.limits())

    def lock_limits(self, limits: tuple[float, float]) -> None:
        """Show every frame with this fixed display range until unlocked."""
        self._locked_limits = (float(limits[0]), float(limits[1]))
        self.act_lock.setChecked(True)
        self._request_render()
        self._update_controls()

    def _adjusted(self) -> bool:
        return abs(self._contrast - DEFAULT_CONTRAST) > 1e-3 or abs(self._bias - DEFAULT_BIAS) > 1e-3

    def _adjust_text(self) -> str:
        return f"对比度 {self._contrast:.2f}  亮度 {DEFAULT_BIAS - self._bias:+.2f}"

    def set_adjust(self, contrast: float, bias: float) -> None:
        self._contrast = min(max(contrast, 0.1), 10.0)
        self._bias = min(max(bias, 0.0), 1.0)
        self.canvas.set_color_table(color_table(self._contrast, self._bias))
        self._update_info_label()
        self.act_reset_adjust.setEnabled(self._adjusted())

    def _on_adjust_started(self) -> None:
        frame = self._frame
        self._adjust_from = (self._contrast, self._bias) if frame is not None and frame.is_fits else None

    def _on_adjust_moved(self, dx: float, dy: float) -> None:
        if self._adjust_from is None:
            return
        contrast, bias = self._adjust_from
        # Up: more contrast (a quarter of the view height doubles it); right: brighter.
        self.set_adjust(contrast * 2.0 ** (-4.0 * dy), bias - dx)
        self.canvas.show_toast(self._adjust_text())

    def _on_adjust_finished(self) -> None:
        self._adjust_from = None

    def reset_adjust(self) -> None:
        self.set_adjust(DEFAULT_CONTRAST, DEFAULT_BIAS)
        self.canvas.show_toast("已重置对比度/亮度")

    # ------------------------------------------------------------ view
    def _pan(self, dx: int, dy: int) -> None:
        # Look left = move the image right, by a quarter of the view.
        self.canvas.pan_by(-dx * self.canvas.width() / 4, -dy * self.canvas.height() / 4)

    def _on_zoom_changed(self, zoom: float) -> None:
        text = format_zoom(zoom)
        self._zoom_button.setText(f"适应 {text}" if self.canvas.is_fit() else text)
        self._refresh_info_bar()

    def _fill_zoom_menu(self) -> None:
        menu = self.zoom_menu
        menu.clear()
        menu.addAction(self.act_fit)
        menu.addSeparator()
        low, high = self.canvas.zoom_range()
        current = self.canvas.zoom()
        for zoom in ZOOM_MENU:
            action = menu.addAction(format_zoom(zoom))
            action.setCheckable(True)
            action.setChecked(abs(current - zoom) < 1e-6)
            action.setEnabled(low / 1.0001 <= zoom <= high * 1.0001)
            action.triggered.connect(lambda _=False, z=zoom: self.canvas.zoom_to(z))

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
        self.canvas.set_info_bar(enabled)
        self._refresh_info_bar()
        self.act_fullscreen.setChecked(enabled)

    def toggle_help(self) -> None:
        if self.help_overlay.isVisible():
            self.help_overlay.hide()
            return
        self.help_overlay.set_sections(self._help_sections())
        self.help_overlay.show()
        self.help_overlay.raise_()

    def _help_sections(self) -> list[tuple[str, list[tuple[str, str]]]]:
        def rows(*actions):
            return [(action.text().strip("‹› "), " / ".join(
                s.toString(QKeySequence.SequenceFormat.NativeText) for s in action.shortcuts()))
                for action in actions]

        plugin_entry = (
            ("插件管理", "工具栏或右键菜单中的“插件…”")
            if self.act_plugins.isEnabled()
            else ("插件管理", "已禁用（安全模式）")
        )
        plugin_rows = [plugin_entry] + rows(*(a for a in self.plugin_actions if a.menu() is None))

        return [
            ("浏览", rows(self.act_open, self.act_open_dir, self.act_prev, self.act_next,
                          self.act_first, self.act_last, self.act_reload, self.act_follow)
             + [("拖放打开", "把文件或文件夹拖进窗口")]),
            ("缩放与平移", rows(self.act_fit, self.act_actual, self.act_zoom_in, self.act_zoom_out)
             + [("缩放", "滚轮（以光标为中心）"), ("适应窗口 ↔ 1:1", "双击"),
                ("平移", "左键拖动 / Shift+方向键"), ("跳到某处", "单击右上角小地图")]),
            ("显示", rows(self.act_stretch_next, self.act_stretch_prev, self.act_interval_next,
                          self.act_interval_prev, self.act_invert, self.act_lock, self.act_reset_adjust)
             + [("对比度 / 亮度", "右键上下 / 左右拖动"), ("手动设置范围", "单击状态栏的“显示”")]),
            ("数据", rows(self.act_plane_prev, self.act_plane_next, self.act_hdu_prev, self.act_hdu_next,
                          self.act_header, self.act_copy, self.act_copy_path)
             + [("固定读数", "单击图像（再单击或 Esc 解除）")]),
            ("窗口", rows(self.act_fullscreen, self.act_help, self.act_escape)
             + [("菜单", "右键单击")]),
            ("插件", plugin_rows),
        ]

    def _escape(self) -> None:
        if self.help_overlay.isVisible():
            self.help_overlay.hide()
        elif self.canvas.cancel_pick():
            pass  # a plugin was waiting for a click on the image (e.g. SEP 质心)
        elif self.isFullScreen():
            self._set_fullscreen(False)
        elif self._pin is not None:
            self._set_pin(None)

    # -------------------------------------------------------- context menu
    def _show_context_menu(self, position: QPoint) -> None:
        menu = self.context_menu(position)
        menu.exec(self.canvas.mapToGlobal(position))
        menu.deleteLater()

    def context_menu(self, position: QPoint) -> QMenu:
        menu = QMenu(self)
        menu.setToolTipsVisible(True)

        point = self.canvas.widget_to_image(QPointF(position)) if self.canvas.has_image() else None
        text = self._copy_text(point)
        copy_here = menu.addAction("复制此处坐标")
        copy_here.setEnabled(bool(text))
        copy_here.triggered.connect(lambda: self._copy_to_clipboard(text, "已复制坐标"))

        file_menu = menu.addMenu("文件")
        file_menu.setToolTipsVisible(True)
        file_menu.addAction(self.act_open)
        file_menu.addAction(self.act_open_dir)
        file_menu.addSeparator()
        file_menu.addAction(self.act_copy_path)
        file_menu.addAction(self.act_reveal)
        file_menu.addSeparator()
        file_menu.addAction(self.act_follow)

        recent = menu.addMenu("最近打开")
        recent.setToolTipsVisible(True)
        self._fill_recent_menu(recent)
        menu.addSeparator()

        is_fits = self._frame is not None and self._frame.is_fits
        for title, combo in (("拉伸", self.stretch_combo), ("显示范围", self.interval_combo)):
            sub = menu.addMenu(title)
            sub.setEnabled(is_fits)
            group = QActionGroup(sub)
            for row in range(combo.count()):
                action = sub.addAction(combo.itemText(row))
                action.setCheckable(True)
                action.setChecked(row == combo.currentIndex()
                                  and not (combo is self.interval_combo and self._locked_limits))
                group.addAction(action)
                action.triggered.connect(lambda _=False, c=combo, r=row: self._choose_combo(c, r))
        menu.addAction(self.act_invert)
        menu.addAction(self.act_lock)

        view_menu = menu.addMenu("视图与调整")
        view_menu.setToolTipsVisible(True)
        view_menu.addAction(self.act_fit)
        view_menu.addAction(self.act_actual)
        view_menu.addSeparator()
        view_menu.addAction(self.act_limits)
        view_menu.addAction(self.act_reset_adjust)
        view_menu.addSeparator()
        view_menu.addAction(self.act_header)
        view_menu.addAction(self.act_fullscreen)

        visible_plugin = [a for a in self.plugin_actions if not a.property("contextMenuHidden")]
        plugin_manage = [a for a in visible_plugin if a.property("pluginManagement")]
        plugin_direct = [a for a in visible_plugin if not a.property("pluginManagement") and a.menu() is None]
        plugin_submenus = [a for a in visible_plugin if not a.property("pluginManagement") and a.menu() is not None]
        if plugin_direct or plugin_submenus:
            menu.addSeparator()
            for action in plugin_direct:
                menu.addAction(action)
            if plugin_direct and plugin_submenus:
                menu.addSeparator()
            for action in plugin_submenus:
                menu.addAction(action)

        menu.addSeparator()
        if plugin_manage:
            manage_menu = menu.addMenu("插件管理")
            manage_menu.setToolTipsVisible(True)
            manage_menu.addAction(self.act_plugins)
            for action in plugin_manage:
                manage_menu.addAction(action)
        else:
            menu.addAction(self.act_plugins)
        menu.addAction(self.act_update)
        menu.addAction(self.act_help)
        return menu

    def _choose_combo(self, combo: QComboBox, row: int) -> None:
        if combo.currentIndex() != row:
            combo.setCurrentIndex(row)
        elif combo is self.interval_combo and self._locked_limits is not None:
            self._on_interval_changed()  # re-choosing the same range still unlocks

    # ------------------------------------------------------ copy and reveal
    def _copy_to_clipboard(self, text: str, message: str) -> None:
        QGuiApplication.clipboard().setText(text)
        self.canvas.show_toast(message)

    def copy_readout(self) -> None:
        focus = QApplication.focusWidget()
        if focus is self.header_view and self.header_view.textCursor().hasSelection():
            self.header_view.copy()  # Ctrl+C in the header panel copies the selected cards
            return
        text = self._copy_text(self._pin if self._pin is not None else self._hover)
        if text:
            self._copy_to_clipboard(text, "已复制坐标")
        else:
            self.canvas.show_toast("光标不在图像上")

    def copy_path(self) -> None:
        path = self._shown_path()
        if path is not None:
            self._copy_to_clipboard(str(path), "已复制文件路径")

    def reveal_in_explorer(self) -> None:
        path = self._shown_path()
        if path is None:
            return
        if sys.platform == "win32":
            subprocess.Popen(f'explorer /select,"{path}"')
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))

    # -------------------------------------------------------------- status
    def _position_text(self, path: Path) -> str:
        try:
            return f"{self._files.index(path) + 1} / {len(self._files)}"
        except ValueError:
            return f"– / {len(self._files)}"

    def _update_file_label(self) -> None:
        path = self._shown_path()
        if path is None:
            self._file_label.set_full_text("")
            self._file_label.setToolTip("")
            self.setWindowTitle(APP_NAME)
            return
        self._file_label.set_full_text(f"{self._position_text(path)}   {path.name}")
        self._file_label.setToolTip(str(path))
        self.setWindowTitle(f"{path.name} — {APP_NAME}")

    def _update_info_label(self) -> None:
        frame = self._frame
        if frame is None:
            self._info_label.setText("")
            return
        parts = [f"{frame.width} × {frame.height}", frame.description]
        if frame.unit:
            parts.append(frame.unit)
        if frame.is_fits and self._adjusted():
            parts.append(self._adjust_text())
        if self.act_follow.isChecked():
            parts.append("跟随最新")
        self._info_label.setText("   ".join(parts))

    def _update_controls(self) -> None:
        frame = self._frame
        is_fits = frame is not None and frame.is_fits
        has_image = self.canvas.has_image()
        for action in (self.act_prev, self.act_next, self.act_first, self.act_last):
            action.setEnabled(len(self._files) > 1)
        self.act_reload.setEnabled(bool(self._files) or self._folder is not None)
        self.act_follow.setEnabled(self._folder is not None)
        for action in (self.act_fit, self.act_actual, self.act_zoom_in, self.act_zoom_out,
                       self.act_copy, *self.act_pan):
            action.setEnabled(has_image)
        for action in (self.act_copy_path, self.act_reveal):
            action.setEnabled(self._shown is not None)
        for widget in (self.stretch_combo, self.interval_combo):
            widget.setEnabled(is_fits)
        for action in (self.act_invert, self.act_lock, self.act_limits, self.act_stretch_next,
                       self.act_stretch_prev, self.act_interval_next, self.act_interval_prev):
            action.setEnabled(is_fits)
        self.act_reset_adjust.setEnabled(self._adjusted())

        hdus = frame.hdus if is_fits else ()
        self.hdu_combo.blockSignals(True)
        self.hdu_combo.clear()
        for hdu in hdus:
            self.hdu_combo.addItem(hdu.label(), hdu.index)
        if hdus:
            self.hdu_combo.setCurrentIndex(self.hdu_combo.findData(frame.hdu_index))
        self.hdu_combo.blockSignals(False)
        self._hdu_action.setVisible(len(hdus) > 1)
        for action in (self.act_hdu_prev, self.act_hdu_next):
            action.setEnabled(len(hdus) > 1)

        planes = frame.hdu.planes if is_fits and frame.hdu else 1
        self.plane_spin.blockSignals(True)
        self.plane_spin.setRange(1, planes)
        self.plane_spin.setSuffix(f" / {planes}")
        self.plane_spin.setValue(frame.plane + 1 if is_fits else 1)
        self.plane_spin.blockSignals(False)
        self._plane_action.setVisible(planes > 1)
        for action in (self.act_plane_prev, self.act_plane_next):
            action.setEnabled(planes > 1)

        self._update_file_label()
        self._update_info_label()
        if is_fits and self._limits is not None:
            low, high = self._limits
            locked = "  · 锁定" if self._locked_limits is not None else ""
            self._limits_button.setText(f"显示 {format_value(low)} … {format_value(high)}{locked}")
            self._limits_button.show()
        else:
            self._limits_button.hide()
        if has_image:
            self._on_zoom_changed(self.canvas.zoom())
        else:
            self._zoom_button.setText("")
        self._zoom_button.setEnabled(has_image)
        self._refresh_info_bar()

    def _show_cursor(self, point: QPointF | None) -> None:
        self._hover = point
        self._refresh_readout()

    def _readout_parts(self, point: QPointF | None) -> list[str]:
        """Read-out fields with fixed widths for the current frame; empty off the image."""
        frame = self._frame
        if point is None or frame is None or not self.canvas.has_image():
            return []
        u, v = point.x(), point.y()
        if not (0 <= u < frame.width and 0 <= v < frame.height):
            return []
        column, row = int(u), int(v)
        wx, wy = len(str(frame.width)), len(str(frame.height))
        if frame.is_fits:
            data_row = frame.height - 1 - row  # display is flipped: FITS y grows upwards
            value = format_value(frame.data[data_row, column])
            parts = [f"X {column + 1:>{wx}}", f"Y {data_row + 1:>{wy}}",
                     f"值 {value:>{_value_width(frame.data.dtype)}} {frame.unit}".rstrip()]
            world = format_world(frame.wcs, u - 0.5, frame.height - v - 0.5)
            if world:
                parts.append(world)
            return parts
        return [f"X {column:>{wx}}", f"Y {row:>{wy}}", self._raster_value(frame.image, column, row)]

    def _copy_text(self, point: QPointF | None) -> str:
        parts = self._readout_parts(point)
        if not parts:
            return ""
        # Drop the alignment padding: "X    7" becomes "X 7".
        return "  ".join([self._frame.path.name] + [" ".join(part.split()) for part in parts])

    def _refresh_readout(self) -> None:
        pinned = self._pin is not None
        parts = self._readout_parts(self._pin if pinned else self._hover)
        text = "   ".join(parts)
        if parts and pinned:
            text = "固定  " + text
        self._cursor_label.setText(text)
        self._refresh_info_bar()

    def _refresh_info_bar(self) -> None:
        if not self.isFullScreen():
            return
        self.canvas.set_info_text(self._file_label.full_text(), self._cursor_label.text(),
                                  self._zoom_button.text())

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

    def _on_canvas_clicked(self, point: QPointF | None) -> None:
        if self._pin is not None:
            self._set_pin(None)
            return
        frame = self._frame
        if point is None or frame is None:
            return
        if 0 <= point.x() < frame.width and 0 <= point.y() < frame.height:
            self._set_pin(QPointF(int(point.x()) + 0.5, int(point.y()) + 0.5))

    def _set_pin(self, point: QPointF | None, *, quiet: bool = False) -> None:
        was_pinned = self._pin is not None
        self._pin = point
        self.canvas.set_marker(point)
        self.canvas.hold_info_bar(point is not None)
        self._refresh_readout()
        if not quiet and (point is not None or was_pinned):
            self.canvas.show_toast("读数已固定（再单击或按 Esc 解除）" if point is not None else "已解除固定")

    def _set_header(self, text: str) -> None:
        self._header_lines = text.splitlines()
        self._filter_header(self.header_filter.text())

    def _filter_header(self, needle: str) -> None:
        lines = self._header_lines
        needle = needle.strip().lower()
        if needle:
            lines = [line for line in lines if needle in line.lower()]
        self.header_view.setPlainText("\n".join(lines))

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
        self._folder_generation += 1
        for timer in (self._busy_timer, self._folder_timer, self._follow_timer, self._warmup_timer):
            timer.stop()
        self._save_settings()
        future = self._scan_future
        if future is not None and not future.done():
            try:
                future.result(timeout=0.2)
            except Exception:
                pass
        self._scan_pool.shutdown(wait=False, cancel_futures=True)
        self._pipeline.shutdown()
        self._watch(None)
        super().closeEvent(event)
