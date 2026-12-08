"""Plugin manager and plugin action shortcuts."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFileDialog, QGridLayout, QHeaderView,
                               QKeySequenceEdit, QLabel, QMessageBox, QPushButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout)

from .plugins import install_directory

_PORTABLE = QKeySequence.SequenceFormat.PortableText
_NATIVE = QKeySequence.SequenceFormat.NativeText


def _text(sequence: QKeySequence) -> str:
    return sequence.toString(_PORTABLE)


class PluginManagerDialog(QDialog):
    """Import portable plugins and show their current status in this viewer."""

    STATUS = {"found": "等待加载", "loaded": "已加载", "failed": "加载失败", "incompatible": "版本不兼容",
              "invalid": "清单无效", "duplicate": "重复", "disabled": "已停用"}

    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.setWindowTitle("插件管理")
        self.resize(660, 350)

        self.listing = QTreeWidget()
        self.listing.setRootIsDecorated(False)
        self.listing.setHeaderLabels(["插件", "状态", "依赖", "说明"])
        header = self.listing.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(0, 170)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.empty = QLabel("尚未安装插件。可导入插件 ZIP、单个插件文件夹或解压后的插件包文件夹。")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setWordWrap(True)
        self.notice.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.notice.hide()
        trust = QLabel("插件与本程序在同一进程中运行，拥有与你相同的权限。只导入来源可信的插件。")
        trust.setStyleSheet("color: #a6a6ae")
        trust.setWordWrap(True)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        self.import_zip = buttons.addButton("导入 ZIP…", QDialogButtonBox.ButtonRole.ActionRole)
        self.import_folder = buttons.addButton("导入文件夹…", QDialogButtonBox.ButtonRole.ActionRole)
        self.open_folder = buttons.addButton("打开插件目录", QDialogButtonBox.ButtonRole.ActionRole)
        self.import_zip.clicked.connect(self.choose_zip)
        self.import_folder.clicked.connect(self.choose_folder)
        self.open_folder.clicked.connect(self.open_install_directory)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(self.listing, 1)
        layout.addWidget(self.empty, 1)
        layout.addWidget(self.notice)
        layout.addWidget(trust)
        layout.addWidget(buttons)
        self.host.pluginsChanged.connect(self.refresh)
        self.refresh()

    def refresh(self):
        self.listing.clear()
        for info in self.host.plugins:
            details = "\n".join(filter(None, [info.error, *info.warnings]))
            item = QTreeWidgetItem([info.name or info.id, self.STATUS.get(info.status, info.status),
                                    "、".join(info.requires), details])
            self.listing.addTopLevelItem(item)
            item.setToolTip(0, f"{info.id}  {info.version}".strip())
            item.setToolTip(3, details)
        self.listing.setVisible(bool(self.host.plugins))
        self.empty.setVisible(not self.host.plugins)

    def choose_zip(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入插件 ZIP", "", "插件 ZIP (*.zip)")
        self._import(path)

    def choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, "选择插件文件夹或解压后的插件包文件夹")
        self._import(path)

    def open_install_directory(self):
        directory = install_directory()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
                return
            message = f"请在文件管理器中打开：{directory}"
        except OSError as exc:
            message = f"无法打开插件目录 {directory}：{exc}"
        self.notice.setText(message)
        self.notice.show()

    def _import(self, path):
        if not path:
            return
        try:
            imported = self.host.import_plugin(Path(path))
        except ValueError as exc:
            self.notice.setText(str(exc))
        else:
            self.notice.setText("、".join(f"{info.name or info.id}（{self.STATUS.get(info.status, info.status)}）"
                                         for info in imported))
        self.notice.setVisible(bool(self.notice.text()))


class ShortcutDialog(QDialog):
    """One row per plugin action: the key, “清除” and “默认”. Changes apply on OK."""

    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.setWindowTitle("插件快捷键")
        self.rows: list[tuple[object, QKeySequenceEdit]] = []
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        for row, action in enumerate(host.plugin_shortcut_actions()):
            info = host.get(action.property("pluginId"))
            label = QLabel(f"{action.text()}  <span style='color:gray'>({info.name if info else ''})</span>")
            edit = QKeySequenceEdit(action.shortcut())
            edit.setMaximumSequenceLength(1)
            edit.setClearButtonEnabled(False)
            clear = QPushButton("清除")
            clear.clicked.connect(edit.clear)
            default = QPushButton("默认")
            default.setToolTip(f"默认：{QKeySequence(action.property('defaultShortcut') or '').toString(_NATIVE) or '无'}")
            default.clicked.connect(lambda _=False, e=edit, a=action:
                                    e.setKeySequence(QKeySequence(a.property("defaultShortcut") or "")))
            grid.addWidget(label, row, 0)
            grid.addWidget(edit, row, 1)
            grid.addWidget(clear, row, 2)
            grid.addWidget(default, row, 3)
            self.rows.append((action, edit))
        note = QLabel("点击输入框后按下新的按键。更改会保存，下次启动仍然有效。")
        note.setWordWrap(True)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(grid)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def wanted(self) -> list[tuple[object, str]]:
        return [(action, _text(edit.keySequence())) for action, edit in self.rows]

    def apply(self) -> str:
        """Put the chosen keys on the actions; on any problem change nothing and return it."""
        wanted = self.wanted()
        seen: dict[str, str] = {}
        for action, text in wanted:
            if text and text in seen:
                key = QKeySequence(text).toString(_NATIVE)
                return f"快捷键 {key} 同时用于“{seen[text]}”和“{action.text()}”"
            if text:
                seen[text] = action.text()
        changed = [action for action, text in wanted if text != _text(action.shortcut())]
        settings = self.host.settings
        before = {action: (_text(action.shortcut()), settings.value(self.host.shortcut_key(action)))
                  for action in changed}
        # Free the old keys first, so two actions can swap theirs.
        for action in changed:
            action.setShortcut(QKeySequence())
        for action, text in wanted:
            if action not in before:
                continue
            error = self.host.set_shortcut(action, text)
            if error:
                for other in changed:
                    other.setShortcut(QKeySequence())
                for other, (old, stored) in before.items():
                    self.host.apply_shortcut(other, old)
                    if stored is None:
                        settings.remove(self.host.shortcut_key(other))
                    else:
                        settings.setValue(self.host.shortcut_key(other), stored)
                return error
        return ""

    def accept(self) -> None:
        error = self.apply()
        if error:
            QMessageBox.warning(self, "插件快捷键", error)
            return
        super().accept()
