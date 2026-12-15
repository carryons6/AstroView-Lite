"""User-initiated updates. Checking never downloads or installs a release."""
from __future__ import annotations

from pathlib import Path
import shutil
import threading
import time

from PySide6.QtCore import QSettings, Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
                               QProgressBar, QPushButton, QVBoxLayout)

from . import APP_NAME, __version__, updates


class _Job(QThread):
    progress = Signal(str, int)

    def __init__(self, parent, release: updates.Release | None, mirror: str):
        super().__init__(parent)
        self.release = release
        self.mirror = mirror
        self.cancel = threading.Event()
        self.error = ""
        self.stage: Path | None = None
        self.helper = None

    def _report(self, text: str, percent: int) -> None:
        # A fast connection can otherwise queue thousands of GUI repaints.
        now = time.monotonic()
        if percent in (-1, 0, 100) or now - self._last_report > 0.1:
            self.progress.emit(text, percent)
            self._last_report = now

    def run(self) -> None:
        try:
            if self.release is None:
                self.release = updates.check_release()
                return
            directory = updates.portable_directory()
            if directory is None:
                raise updates.UpdateError("只有 Windows 便携版支持自动安装。")
            self._last_report = 0.0
            self.stage = updates.prepare_update(self.release, self.mirror, directory,
                                                self._report, self.cancel.is_set)
            self._report("正在准备重启…", -1)
            self.helper = updates.start_installer(self.stage, self.cancel.is_set)
        except updates.Cancelled:
            pass
        except updates.UpdateError as exc:
            self.error = str(exc)
        except PermissionError:
            self.error = "无法写入程序目录。请将便携版放在可写目录后重试。"
        except Exception as exc:
            self.error = f"更新失败，当前版本未改动。{exc}"
        finally:
            if self.stage and self.helper is None:
                self.discard()

    def discard(self) -> None:
        if self.stage:
            # Without the commit file, the helper cannot replace any program files.
            shutil.rmtree(self.stage, ignore_errors=True)
            self.stage = None


class UpdateDialog(QDialog):
    def __init__(self, settings: QSettings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("检查更新")
        self.setMinimumWidth(490)
        self.settings = settings
        self.job: _Job | None = None
        self.release: updates.Release | None = None
        self.committed = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        title = QLabel(f"{APP_NAME}   {__version__}")
        font = title.font()
        font.setPointSizeF(font.pointSizeF() + 3)
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        layout.addWidget(self.progress)
        self.notes = QPlainTextEdit()
        self.notes.setReadOnly(True)
        self.notes.setMaximumHeight(135)
        self.notes.hide()
        layout.addWidget(self.notes)

        row = QHBoxLayout()
        row.addWidget(QLabel("下载线路"))
        self.route = QComboBox()
        self.route.addItem("镜像优先（gh-proxy.com）", "mirror")
        self.route.addItem("GitHub 直连", "direct")
        self.route.addItem("自定义镜像", "custom")
        self.route.setCurrentIndex(max(0, self.route.findData(settings.value("updates/route", "mirror"))))
        row.addWidget(self.route, 1)
        layout.addLayout(row)
        self.prefix = QLineEdit(str(settings.value("updates/prefix", "")))
        self.prefix.setPlaceholderText("HTTPS 镜像前缀，例如 https://example.org/")
        layout.addWidget(self.prefix)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color: #b6b6bf")
        layout.addWidget(self.hint)
        self.route.currentIndexChanged.connect(self._route_changed)
        self._route_changed()

        buttons = QHBoxLayout()
        self.page = QPushButton("查看发布页")
        self.page.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(updates.RELEASES)))
        buttons.addWidget(self.page)
        buttons.addStretch(1)
        self.action = QPushButton()
        self.action.clicked.connect(self._start)
        self.dismiss = QPushButton("关闭")
        self.dismiss.clicked.connect(self.reject)
        for button in (self.page, self.action, self.dismiss):
            button.setAutoDefault(False)
        buttons.addWidget(self.action)
        buttons.addWidget(self.dismiss)
        layout.addLayout(buttons)
        self._start()

    def _route_changed(self) -> None:
        mode = self.route.currentData()
        self.prefix.setVisible(mode == "custom")
        self.hint.setText("版本信息和更新包均从 GitHub 获取。" if mode == "direct" else
                          "仅更新包经过镜像。按 GitHub 的 SHA-256 校验，失败时自动直连。")

    def _save_route(self) -> str:
        mode = self.route.currentData()
        if mode == "custom":
            prefix = updates.mirror_prefix(self.prefix.text())
            self.settings.setValue("updates/prefix", prefix)
        else:
            prefix = updates.DEFAULT_MIRROR if mode == "mirror" else ""
        self.settings.setValue("updates/route", mode)
        return prefix

    def _start(self) -> None:
        if self.job:
            return
        try:
            mirror = self._save_route() if self.release else ""
        except updates.UpdateError as exc:
            self.status.setText(str(exc))
            self.prefix.setFocus()
            return
        self.action.hide()
        self.dismiss.setText("取消")
        self.route.setEnabled(not self.release)
        self.prefix.setEnabled(not self.release)
        self.notes.hide()
        self._show_progress("正在下载更新…" if self.release else "正在检查 GitHub 最新正式版…", -1)
        self.job = _Job(self, self.release, mirror)
        self.job.progress.connect(self._show_progress)
        self.job.finished.connect(self._finished)
        self.job.start()

    def _show_progress(self, message: str, percent: int) -> None:
        if self.job and self.job.cancel.is_set():
            return
        self.status.setText(message)
        self.progress.setRange(0, 0 if percent < 0 else 100)
        self.progress.setValue(max(percent, 0))
        self.progress.show()

    def _finished(self) -> None:
        job = self.job
        job.wait()
        self.job = None
        job.deleteLater()
        if job.cancel.is_set():
            job.discard()
            self.reject()
            return
        if job.stage:
            try:
                if job.helper.poll() is not None:
                    raise OSError("更新程序已退出。")
                self.settings.sync()
                (job.stage / "commit").touch(exist_ok=False)
            except OSError as exc:
                job.discard()
                job.error = f"无法开始安装，当前版本未改动。{exc}"
            else:
                self.committed = True
                self.accept()
                return

        self.progress.hide()
        self.dismiss.setText("关闭")
        self.route.setEnabled(True)
        self.prefix.setEnabled(True)
        self.action.show()
        if job.error:
            self.status.setText(job.error)
        else:
            latest = job.release
            if not latest.newer:
                self.status.setText(f"无需更新。GitHub 最新正式版为 {latest.version}。")
            else:
                self.notes.setPlainText(latest.notes)
                self.notes.setVisible(bool(latest.notes))
                message = f"发现新版本 {latest.version}。"
                if not latest.url:
                    message += "尚无可校验的 Windows 便携包，请稍后重试或查看发布页。"
                elif updates.portable_directory() is None:
                    message += "当前从源码运行，请通过发布页获取新版。"
                else:
                    self.release = latest
                    message += (f"下载大小 {latest.size / 2**20:.1f} MiB。\n"
                                "请先保存测量并关闭其他窗口。更新后自动重启，保留设置和插件。")
                self.status.setText(message)
        self.action.setText("自动更新并重启" if self.release else "重新检查")
        if self.release:
            self.action.setStyleSheet("QPushButton { background-color: #3268ad; color: white; }")
        self.adjustSize()

    def reject(self) -> None:
        if self.job:
            self.job.cancel.set()
            self.status.setText("正在取消，等待当前网络请求或文件操作结束…")
            self.dismiss.setEnabled(False)
            return
        try:
            self._save_route()
        except updates.UpdateError:
            pass  # Never persist an incomplete or invalid custom address.
        super().reject()
