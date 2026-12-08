"""Small widgets used by the main window."""
from __future__ import annotations

import html
import math

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QFrame, QLabel, QLineEdit, QScrollArea,
    QVBoxLayout, QWidget,
)


class ElidedLabel(QLabel):
    """A label that shortens long text in the middle instead of growing."""

    def __init__(self, parent=None, max_width: int = 360):
        super().__init__(parent)
        self._full = ""
        self._max_width = max_width

    def full_text(self) -> str:
        return self._full

    def set_full_text(self, text: str) -> None:
        self._full = text
        self.setText(self.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, self._max_width))


class HelpOverlay(QWidget):
    """Translucent keyboard and mouse reference drawn over its parent; any click closes it."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._cells: list[str] = []
        self._max_columns = 3
        self._scroll = QScrollArea(self)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._scroll.viewport().setAutoFillBackground(False)
        self._label = QLabel()
        self._label.setTextFormat(Qt.TextFormat.RichText)
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self._scroll.setWidget(self._label)
        self._label.setAutoFillBackground(False)
        self._label.installEventFilter(self)
        self._scroll.viewport().installEventFilter(self)
        layout = QVBoxLayout(self)
        layout.addWidget(self._scroll)
        parent.installEventFilter(self)
        self.setGeometry(parent.rect())
        self.hide()

    def set_sections(self, sections: list[tuple[str, list[tuple[str, str]]]], columns: int = 3) -> None:
        cells = []
        for title, rows in sections:
            body = "".join(
                f"<tr><td style='color:#c9c9ce; padding:2px 18px 2px 0'>{html.escape(name)}</td>"
                f"<td style='color:#8fb8ef; padding:2px 0'>{html.escape(keys)}</td></tr>"
                for name, keys in rows)
            cells.append(f"<div style='color:#ececf0; font-weight:600; margin-bottom:4px'>"
                         f"{html.escape(title)}</div><table cellspacing='0'>{body}</table>")
        self._cells, self._max_columns = cells, max(1, columns)
        self._fit_sections()
        if not self.isVisible():
            self._scroll.verticalScrollBar().setValue(0)
            self._scroll.horizontalScrollBar().setValue(0)

    def _fit_sections(self) -> None:
        if not self._cells:
            self._label.clear()
            return
        area = self.rect().marginsRemoved(self.layout().contentsMargins())
        for columns in range(min(self._max_columns, len(self._cells)), 0, -1):
            rows = []
            for start in range(0, len(self._cells), columns):
                cells = self._cells[start:start + columns]
                row = "".join(f"<td valign='top' style='padding:0 26px 18px 0'>{cell}</td>" for cell in cells)
                rows.append(f"<tr>{row}</tr>")
            self._label.setText(
                f"<table>{''.join(rows)}</table>"
                "<p style='color:#8a8a92' align='center'>按 Esc、F1 或单击任意位置关闭</p>")
            size = self._label.sizeHint()
            width = area.width()
            if size.height() > area.height():
                width -= self._scroll.verticalScrollBar().sizeHint().width()
            if size.width() <= width:
                break
        self._label.resize(size)

    def text(self) -> str:
        return self._label.text()

    def eventFilter(self, watched, event) -> bool:
        if watched is self.parent() and event.type() == QEvent.Type.Resize:
            self.setGeometry(self.parent().rect())
        elif watched is self._label and event.type() == QEvent.Type.FontChange:
            QTimer.singleShot(0, self._fit_sections)
        elif event.type() == QEvent.Type.MouseButtonPress:
            if watched is self._label or watched is self._scroll.viewport():
                self.hide()
                return True
        return False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_sections()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(12, 12, 14, 220))
        painter.end()

    def mousePressEvent(self, event) -> None:
        self.hide()


def _number(value: float) -> str:
    return f"{value:.10g}"


class LimitsDialog(QDialog):
    """Ask for a fixed display range."""

    def __init__(self, parent, low: float, high: float, unit: str = ""):
        super().__init__(parent)
        self.setWindowTitle("显示范围")
        self._limits: tuple[float, float] | None = None
        self.low_edit = QLineEdit(_number(low), self)
        self.high_edit = QLineEdit(_number(high), self)
        suffix = f"（{unit}）" if unit else ""
        form = QFormLayout()
        form.addRow(f"下限{suffix}", self.low_edit)
        form.addRow(f"上限{suffix}", self.high_edit)
        note = QLabel("设定后翻页时沿用这一范围（锁定）。在“显示范围”中另选一项即可恢复自动计算。", self)
        note.setWordWrap(True)
        self._error = QLabel(self)
        self._error.setStyleSheet("color: #f08080")
        self._error.hide()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(self._error)
        layout.addWidget(buttons)
        self.low_edit.selectAll()
        self.setMinimumWidth(340)

    def limits(self) -> tuple[float, float] | None:
        return self._limits

    def _accept(self) -> None:
        try:
            low, high = float(self.low_edit.text()), float(self.high_edit.text())
        except ValueError:
            self._show_error("请输入数字。")
            return
        if not (math.isfinite(low) and math.isfinite(high)):
            self._show_error("请输入有限的数值。")
            return
        if high <= low:
            self._show_error("上限必须大于下限。")
            return
        self._limits = (low, high)
        self.accept()

    def _show_error(self, text: str) -> None:
        self._error.setText(text)
        self._error.show()
