"""Non-modal scan, review and transfer panel. All plugin API calls stay on the GUI thread."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
from threading import Event

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDialog, QDoubleSpinBox, QGridLayout, QHBoxLayout,
    QHeaderView, QLabel, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from . import add_candidate, csv_text
from .scan import Cancelled, MODES, Options, scan, sky_review, validate

LOG = logging.getLogger("astroview_lite.auto_detect")
FITS_SUFFIXES = (".fits", ".fit", ".fts", ".fz", ".fits.gz", ".fit.gz", ".fts.gz")
LIMIT = 300


def _label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def _number(initial, lo, hi, suffix="", *, integral=False):
    spin = QSpinBox() if integral else QDoubleSpinBox()
    if not integral:
        spin.setDecimals(1)
        spin.setSingleStep(0.5)
    spin.setRange(lo, hi)
    spin.setValue(initial)
    spin.setSuffix(suffix)
    return spin


def _table(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().hide()
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.setMinimumHeight(106)
    return table


def _fill(table, rows):
    table.setRowCount(0)
    table.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, text in enumerate(row):
            item = QTableWidgetItem(str(text))
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item.setToolTip(str(text))
            table.setItem(i, j, item)


class Panel(QDialog):
    def __init__(self, tool):
        super().__init__(tool.context.dialog_parent())
        self.setWindowTitle("自动检测移动目标")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.resize(750, 610)
        self.tool, self.context = tool, tool.context
        self.entries = []
        self.selection = ()
        self.geometry_key = None
        self.future = self.result = None
        self.stop = Event()
        self.progress = ""
        self.timer = QTimer(self)
        self.timer.setInterval(60)
        self.timer.timeout.connect(self.poll)
        QApplication.instance().aboutToQuit.connect(self.stop.set)
        self.destroyed.connect(self.stop.set)

        layout = QVBoxLayout(self)
        self.location = _label()
        layout.addWidget(self.location)

        self.controls = QWidget()
        grid = QGridLayout(self.controls)
        grid.setContentsMargins(0, 4, 0, 4)
        self.first = _number(1, 1, 1, integral=True)
        self.first.setToolTip("按主窗口列表中的 FITS 文件计数，从 1 开始。其他格式不计入范围。")
        self.count = _number(24, 1, LIMIT, " 帧", integral=True)
        self.count.setToolTip("从起始帧往后取，最多 300 帧。高帧率下的慢目标可先尝试 240 帧。")
        self.here = QPushButton("从当前帧")
        self.mode = QComboBox()
        for value, text in MODES.items():
            self.mode.addItem(text, value)
        self.mode.setToolTip("自动优先使用各帧天球 WCS，其次尝试匹配星场平移，最后用中值差分抑制固定背景。")
        self.sigma = _number(4, 1, 50, " σ")
        self.sigma.setToolTip("SEP 提取阈值。调低可找暗源，也会增加误报。")
        self.minimum = _number(4, 3, LIMIT, " 帧", integral=True)
        self.distance = _number(6, 1, 50000, " px")
        self.distance.setToolTip("在搜索坐标系中，首末实测时刻之间的最小拟合位移。")
        self.tolerance = _number(2.5, 0.2, 20, " px")
        self.tolerance.setToolTip("每个实测点到匀速直线拟合位置的最大距离。")
        for i, (caption, widget) in enumerate((("起始帧", self.first), ("帧数", self.count),
                                                ("", self.here), ("", self.mode),
                                                ("阈值", self.sigma), ("命中 ≥", self.minimum),
                                                ("位移 ≥", self.distance), ("容差", self.tolerance))):
            row, col = divmod(i, 4)
            if caption:
                grid.addWidget(QLabel(caption), row, col * 2)
            grid.addWidget(widget, row, col * 2 + bool(caption), 1, 1 if caption else 2)
        layout.addWidget(self.controls)

        actions = QHBoxLayout()
        self.range_label = _label()
        actions.addWidget(self.range_label, 1)
        self.start_button = QPushButton("开始检测")
        self.start_button.setDefault(True)
        self.cancel_button = QPushButton("停止")
        actions.addWidget(self.start_button)
        actions.addWidget(self.cancel_button)
        layout.addLayout(actions)
        self.status = _label("无需标点。搜索近似匀速直线运动的点源。高帧率下寻找慢目标可将帧数增至 240。")
        layout.addWidget(self.status)
        self.tracks = _table(["候选", "命中", "首末文件序号", "位移 px", "速度", "RMS px", "天球复核"])
        self.tracks.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.tracks.horizontalHeaderItem(6).setToolTip("按帧头 WCS 或地平式指向复核。天球位置近似固定的轨迹可能是背景恒星。")
        layout.addWidget(self.tracks, 1)
        review = QHBoxLayout()
        self.detail = _label("双击候选跳到首次命中，双击下表逐帧查看。")
        review.addWidget(self.detail, 1)
        self.prev = QPushButton("上一命中")
        self.next = QPushButton("下一命中")
        review.addWidget(self.prev)
        review.addWidget(self.next)
        layout.addLayout(review)
        self.points = _table(["文件序号", "时刻", "FITS X", "FITS Y", "峰值/σ", "残差 px"])
        self.points.horizontalHeaderItem(4).setToolTip("搜索图上的峰值除以 SEP 背景噪声。差分模式下两者都在差分图上测量。")
        self.points.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.points, 1)
        buttons = QHBoxLayout()
        self.add = QPushButton("加入多目标")
        self.add.setToolTip("只加入当前候选的实测位置。保留已有目标，并按移动目标面板当前坐标系重新拟合。")
        self.export = QPushButton("导出全部 CSV…")
        self.clear = QPushButton("清空候选")
        close = QPushButton("关闭")
        for widget in (self.add, self.export, self.clear):
            buttons.addWidget(widget)
        buttons.addStretch()
        buttons.addWidget(close)
        layout.addLayout(buttons)

        self.first.valueChanged.connect(self.update_range)
        self.count.valueChanged.connect(self.update_range)
        self.here.clicked.connect(self.from_current)
        self.start_button.clicked.connect(self.start)
        self.cancel_button.clicked.connect(self.cancel)
        self.tracks.currentCellChanged.connect(self.select)
        self.tracks.cellDoubleClicked.connect(lambda *_: self.jump(0))
        self.points.cellDoubleClicked.connect(lambda row, _: self.jump(row))
        self.next.clicked.connect(lambda: self.step(1))
        self.prev.clicked.connect(lambda: self.step(-1))
        self.export.clicked.connect(self.save_csv)
        self.add.clicked.connect(self.transfer)
        self.clear.clicked.connect(lambda: self.reset("已清空候选，已加入的目标保留"))
        close.clicked.connect(self.close)
        self.update_buttons()

    def hideEvent(self, event):
        self.cancel()
        self.context.overlay().clear()
        super().hideEvent(event)

    def from_current(self):
        i = self.context.files().index
        self.first.setValue(next((k for k, (idx, _) in enumerate(self.entries, 1) if idx == i), 1))
        self.update_range()

    def selected(self):
        start = self.first.value() - 1
        return tuple(self.entries[start:start + self.count.value()])

    def update_range(self):
        selected = self.selected()
        if selected:
            lo, hi = selected[0][0] + 1, selected[-1][0] + 1
            self.range_label.setText(f"文件序号 {lo} – {hi}    ·    实取 {len(selected)} 帧")
            self.range_label.setToolTip(f"{selected[0][1].name}\n{selected[-1][1].name}")
        else:
            self.range_label.setText("请打开一个 FITS 序列")
        self.update_buttons()

    def update_buttons(self):
        busy = self.future is not None
        ready = bool(self.result and self.result.tracks)
        self.start_button.setEnabled(not busy and self.geometry_key is not None and bool(self.entries))
        self.cancel_button.setEnabled(busy and not self.stop.is_set())
        self.controls.setEnabled(not busy)
        self.clear.setEnabled(self.result is not None)
        self.export.setEnabled(ready)
        self.add.setText("加入多目标" if self.tool.multi.on else "切至多目标并加入")
        for button in (self.add, self.prev, self.next):
            button.setEnabled(ready and self.tracks.currentRow() >= 0)

    def sync(self):
        frame = self.context.frame()
        seq = self.context.files()
        key = (frame.hdu, frame.plane, frame.data.shape) if (
            frame and frame.is_fits and frame.data is not None and seq.index >= 0) else None
        if self.selection and (key != self.geometry_key or any(
                i >= len(seq.paths) or seq.paths[i] != p for i, p in self.selection)):
            self.reset("文件列表、尺寸或 HDU/平面已改变，请重新检测")
        if self.result and frame and frame.file_stamp is not None:
            if any(f.path == frame.path and f.stamp != frame.file_stamp for f in self.result.frames):
                self.reset("当前帧已更新，请重新检测")
        self.geometry_key = key
        if not self.isVisible():
            self.context.overlay().clear()
            return
        entries = [(i, p) for i, p in enumerate(seq.paths) if p.name.lower().endswith(FITS_SUFFIXES)]
        if entries != self.entries:
            self.entries = entries
            self.first.setMaximum(max(1, len(entries)))
            if not self.selection:
                self.from_current()
        if key is not None:
            number = next((k for k, (i, _) in enumerate(entries, 1) if i == seq.index), "—")
            self.location.setText(f"当前 FITS 第 {number} / {len(entries)} 帧    ·    HDU {key[0]}    ·    "
                                  f"平面 {key[1] + 1}    ·    {frame.width} × {frame.height}")
            self.location.setToolTip(frame.path.name)
        else:
            self.location.setText("等待 FITS 图像和文件列表就绪")
        self.update_range()
        self.draw()

    def cancel(self):
        if self.future is not None:
            self.stop.set()
            self.status.setText("正在停止…")
            self.update_buttons()

    def reset(self, message):
        self.cancel()
        self.result = None
        self.selection = ()
        self.tracks.setRowCount(0)
        self.points.setRowCount(0)
        self.context.overlay().clear()
        self.status.setText(message)
        self.detail.setText("双击候选跳到首次命中，双击下表逐帧查看。")
        self.update_buttons()

    def start(self):
        if self.future is not None:
            return
        self.sync()
        if self.geometry_key is None:
            return
        options = Options(self.sigma.value(), self.minimum.value(), self.distance.value(),
                          self.tolerance.value(), self.mode.currentData())
        if len(self.selected()) < options.minimum:
            self.detail.setText(f"所选范围只有 {len(self.selected())} 帧，至少需要 {options.minimum} 帧")
            return
        self.reset("准备检测…")
        self.selection = self.selected()
        hdu, plane, shape = self.geometry_key
        self.stop.clear()
        self.progress = "准备检测…"
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="FITS-detect")
        self.future = pool.submit(scan, self.selection, hdu, plane, shape, self.tool.model, self.tool.sep,
                                  dict(self.tool.single.settings), options, self.stop.is_set, self._progress)
        pool.shutdown(wait=False)
        self.timer.start()
        self.update_buttons()

    def _progress(self, message):
        # Worker writes one string. Only the GUI timer reads it and updates Qt.
        self.progress = message

    def poll(self):
        if not self.future.done():
            if not self.stop.is_set():
                self.status.setText(self.progress)
            return
        self.timer.stop()
        future, self.future = self.future, None
        try:
            if self.stop.is_set():
                raise Cancelled()
            result = future.result()
            self.result = result
            self.sync()
            if self.result is None:
                return
            try:
                self.result = sky_review(result, self.tool.model, self.tool.single.pointing_service())
            except Exception:
                LOG.exception("天球复核失败，保留像素检测结果")
            self.show_result()
        except Cancelled:
            if self.selection:
                self.reset("已停止，未保留不完整的搜索结果")
        except Exception as exc:
            LOG.exception("自动检测失败")
            self.reset(f"检测失败 · {exc}")
        finally:
            self.update_buttons()

    def show_result(self):
        result = self.result
        lo, hi = self.selection[0][0] + 1, self.selection[-1][0] + 1
        summary = (f"{len(result.tracks)} 条候选    ·    文件 {lo} – {hi}，有效 {len(result.frames)} 帧    ·    {result.method}    ·    "
                   f"{result.sources} 次检出，剔除 {result.stationary} 个静止点")
        if any(c.sky_note == "近似固定" for c in result.tracks):
            summary += "\n天球位置近似固定的候选与背景恒星漂移相符，请检查指向和标定。"
        if not result.tracks:
            summary += "\n可尝试调低阈值、减小最小位移或调整范围。"
        self.status.setText("\n".join((summary, *result.notes)))
        self.tracks.horizontalHeaderItem(4).setText(f"速度 {result.unit}")
        rows = []
        for i, track in enumerate(result.tracks, 1):
            lo, hi = (result.frames[h.frame].index + 1 for h in (track.hits[0], track.hits[-1]))
            rows.append((f"C{i:02}", len(track.hits), f"{lo} → {hi}", f"{track.distance:.2f}",
                         f"{track.speed:.4g}", f"{track.rms:.2f}", track.sky_note))
        _fill(self.tracks, rows)
        for i, track in enumerate(result.tracks):
            check = "缺少可用的天球坐标或比例" if track.fixed_rms is None else (
                f"各点相对固定 ICRS 位置的 RMS 为 {track.fixed_rms:.2f} px，≤ 2.5 px 标为近似固定。"
                "指向、时间及几何标定误差也会产生偏移，不能据此确定身份。")
            self.tracks.item(i, 6).setToolTip(check)
        if rows:
            self.tracks.setCurrentCell(0, 0)

    def current(self):
        row = self.tracks.currentRow()
        if self.result and 0 <= row < len(self.result.tracks):
            return self.result.tracks[row]
        return None

    def select(self):
        track = self.current()
        if track is None:
            return
        self.detail.setText(f"C{self.tracks.currentRow() + 1:02}    ·    双击下表跳帧，虚线连接原图实测位置")
        rows = []
        for hit in track.hits:
            f = self.result.frames[hit.frame]
            t = f.clock
            when = self.tool.model.format_clock(t.t, t.absolute) if t.t is not None else "—"
            rows.append((f.index + 1, when, f"{hit.x + 1:.2f}", f"{hit.y + 1:.2f}",
                         f"{hit.peak_sigma:.1f}", f"{hit.residual:.2f}"))
        _fill(self.points, rows)
        for i, hit in enumerate(track.hits):
            self.points.item(i, 0).setToolTip(str(self.result.frames[hit.frame].path))
        self.update_buttons()
        self.draw()

    def draw(self):
        overlay, frame = self.context.overlay(), self.context.frame()
        overlay.clear()
        track = self.current()
        if not self.isVisible() or not track or frame is None:
            return
        self.points.clearSelection()
        for i, hit in enumerate(track.hits):
            f = self.result.frames[hit.frame]
            if f.path != frame.path:
                continue
            if (frame.hdu, frame.plane) != (self.result.hdu, self.result.plane) or f.stamp != frame.file_stamp:
                return
            self.points.selectRow(i)
            overlay.add_line([(h.x, h.y) for h in track.hits], "#b468d5ff", dashed=True)
            overlay.add_circle(hit.x, hit.y, 7, "#43e7e0")
            # Place labels inward near the edges, including sources just entering at the top.
            dx = -48 if hit.x > frame.width * .8 else 14
            dy = 14 if hit.y > frame.height * .8 else -14
            overlay.add_text(hit.x, hit.y, f"C{self.tracks.currentRow() + 1:02}", "#43e7e0", offset=(dx, dy))
            break

    def jump(self, i):
        track = self.current()
        if track is None or not 0 <= i < len(track.hits):
            return
        f = self.result.frames[track.hits[i].frame]
        if self.tool.model.file_stamp(f.path) != f.stamp:
            self.reset("文件已更新，请重新检测")
        elif not self.context.show_file(f.path):
            self.context.toast("无法跳到该帧")

    def step(self, delta):
        track = self.current()
        if track:
            shown = self.context.frame()
            row = next((i for i, h in enumerate(track.hits) if self.result.frames[h.frame].path == shown.path),
                       -1 if delta > 0 else 0)
            self.jump((row + delta) % len(track.hits))

    def transfer(self):
        track = self.current()
        if track is None:
            return
        try:
            target = add_candidate(self.result, track, self.tool.model, self.tool.single, self.tool.multi)
        except ValueError as exc:
            self.detail.setText(str(exc))
            return
        self.update_buttons()
        basis = "文件序号" if target.solution.basis == "index" else "曝光时刻"
        self.detail.setText(f"已加入 {target.name}，采用 {len(target.positions)} / {len(track.hits)} 个位置，按{basis}拟合")
        self.tool.multi.open_panel()

    def save_csv(self):
        result = self.result
        if not result or not result.tracks:
            return
        suggested = result.frames[0].path.with_name("移动目标候选.csv")
        path = self.context.ask_save_path("导出全部候选", suggested, "CSV 文件 (*.csv)")
        if not path or result is not self.result:
            return
        if path.suffix.lower() != ".csv":
            self.detail.setText("请使用 .csv 扩展名")
            return
        try:
            validate(result.frames, self.tool.model)
            from astroview_lite.plugin_api import atomic_output
            with atomic_output(path, protected=(f.path for f in result.frames)) as temp:
                temp.write_text(csv_text(result, self.tool.model), encoding="utf-8-sig", newline="")
        except (ValueError, OSError) as exc:
            self.detail.setText(f"导出失败 · {exc}")
            return
        self.detail.setText(f"已导出 {len(result.tracks)} 条候选到 {path.name}")
