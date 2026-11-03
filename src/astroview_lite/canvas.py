"""Image canvas: zoom about the cursor, drag to pan, pixel-exact magnification."""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QWidget

BACKGROUND = QColor(22, 22, 24)
MESSAGE_COLOR = QColor(140, 140, 145)
MAX_ZOOM = 64.0
WHEEL_STEP = 1.25


class ImageCanvas(QWidget):
    """Draws a mipmap pyramid of QImages.

    Zoom is reported relative to device pixels, so 100 % shows one image pixel
    per physical screen pixel even with Windows display scaling.
    """

    hovered = Signal(object)  # QPointF in image pixels (top-left origin) or None
    zoomChanged = Signal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMinimumSize(200, 150)
        self._levels: list[QImage] = []
        self._scale = 1.0  # logical pixels per image pixel
        self._offset = QPointF()  # widget position of the image's top-left corner
        self._fit_mode = True
        self._smooth_magnify = False
        self._message = "拖入图像或文件夹，或按 Ctrl+O 打开"
        self._busy = False
        self._drag_from: QPointF | None = None
        self._mouse: QPointF | None = None

    # ------------------------------------------------------------ public API
    def has_image(self) -> bool:
        return bool(self._levels)

    def image_width(self) -> int:
        return self._levels[0].width() if self._levels else 0

    def image_height(self) -> int:
        return self._levels[0].height() if self._levels else 0

    def zoom(self) -> float:
        return self._scale * self.devicePixelRatioF()

    def is_fit(self) -> bool:
        return self._fit_mode

    def set_levels(self, levels: list[QImage], *, keep_view: bool = False,
                   smooth_magnify: bool = False) -> None:
        """Show a new image. ``keep_view`` keeps zoom and position when the size is unchanged."""
        same_size = bool(self._levels) and levels[0].size() == self._levels[0].size()
        self._levels = levels
        self._message = ""
        self._smooth_magnify = smooth_magnify
        if keep_view and same_size and not self._fit_mode:
            self._clamp()
            self.update()
        else:
            self.fit()
        self._emit_hover()

    def set_message(self, text: str) -> None:
        self._levels = []
        self._message = text
        self.update()
        self.hovered.emit(None)

    def set_busy(self, busy: bool) -> None:
        if busy != self._busy:
            self._busy = busy
            self.update()

    def fit(self) -> None:
        if not self._levels:
            return
        self._fit_mode = True
        self._scale = self._fit_scale()
        self._clamp()
        self.update()
        self.zoomChanged.emit(self.zoom())
        self._emit_hover()

    def actual_size(self, anchor: QPointF | None = None) -> None:
        self._set_scale(1.0 / self.devicePixelRatioF(), anchor)

    def zoom_by(self, factor: float, anchor: QPointF | None = None) -> None:
        self._set_scale(self._scale * factor, anchor)

    def toggle_fit_actual(self, anchor: QPointF | None = None) -> None:
        if abs(self.zoom() - 1.0) < 1e-6:
            self.fit()
        else:
            self.actual_size(anchor)

    def widget_to_image(self, point: QPointF) -> QPointF:
        return (point - self._offset) / self._scale

    # -------------------------------------------------------------- geometry
    def _fit_scale(self) -> float:
        width, height = self.image_width(), self.image_height()
        if not width or not height or self.width() <= 0 or self.height() <= 0:
            return 1.0
        return min(self.width() / width, self.height() / height)

    def _scale_limits(self) -> tuple[float, float]:
        fit, dpr = self._fit_scale(), self.devicePixelRatioF()
        return min(fit, 1.0 / dpr), max(fit, MAX_ZOOM / dpr)

    def _set_scale(self, scale: float, anchor: QPointF | None) -> None:
        if not self._levels:
            return
        low, high = self._scale_limits()
        scale = min(max(scale, low), high)
        if anchor is None:
            anchor = QPointF(self.width() / 2, self.height() / 2)
        image_point = self.widget_to_image(anchor)
        self._scale = scale
        self._offset = anchor - image_point * scale
        self._fit_mode = math.isclose(scale, self._fit_scale(), rel_tol=1e-9)
        self._clamp()
        self.update()
        self.zoomChanged.emit(self.zoom())
        self._emit_hover()

    def _clamp(self) -> None:
        """Centre an axis that fits in the view; otherwise never show empty margins."""
        shown_w = self.image_width() * self._scale
        shown_h = self.image_height() * self._scale

        def axis(offset: float, shown: float, view: float) -> float:
            if shown <= view:
                return (view - shown) / 2
            return min(0.0, max(view - shown, offset))

        self._offset = QPointF(axis(self._offset.x(), shown_w, self.width()),
                               axis(self._offset.y(), shown_h, self.height()))

    def _emit_hover(self) -> None:
        if self._mouse is not None and self._levels:
            self.hovered.emit(self.widget_to_image(self._mouse))
        else:
            self.hovered.emit(None)

    # ----------------------------------------------------------------- events
    def resizeEvent(self, event) -> None:
        if self._levels:
            if self._fit_mode:
                self._scale = self._fit_scale()
            else:
                old = event.oldSize()
                if old.isValid():
                    old_center = QPointF(old.width() / 2, old.height() / 2)
                    image_point = self.widget_to_image(old_center)
                    self._offset = QPointF(self.width() / 2, self.height() / 2) - image_point * self._scale
            self._clamp()
            self.zoomChanged.emit(self.zoom())
        super().resizeEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), BACKGROUND)
        if not self._levels:
            painter.setPen(MESSAGE_COLOR)
            font = QFont(self.font())
            font.setPointSizeF(font.pointSizeF() * 1.25)
            painter.setFont(font)
            painter.drawText(self.rect().adjusted(24, 24, -24, -24),
                             Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self._message)
        else:
            self._paint_image(painter)
        if self._busy:
            self._paint_badge(painter, "加载中…")
        painter.end()

    def _paint_image(self, painter: QPainter) -> None:
        dpr = self.devicePixelRatioF()
        device_zoom = self._scale * dpr
        base = self._levels[0]
        # Use the smallest level that still has at least one pixel per device pixel.
        level = base
        for candidate in self._levels[1:]:
            if candidate.width() / base.width() < device_zoom:
                break
            level = candidate
        ratio_x = level.width() / base.width()
        ratio_y = level.height() / base.height()
        step_x, step_y = self._scale / ratio_x, self._scale / ratio_y  # logical px per level px
        # Snap to the device pixel grid so 100 % stays crisp.
        origin_x = round(self._offset.x() * dpr) / dpr
        origin_y = round(self._offset.y() * dpr) / dpr
        x0 = max(0, math.floor(-origin_x / step_x))
        y0 = max(0, math.floor(-origin_y / step_y))
        x1 = min(level.width(), math.ceil((self.width() - origin_x) / step_x))
        y1 = min(level.height(), math.ceil((self.height() - origin_y) / step_y))
        if x1 <= x0 or y1 <= y0:
            return
        level_zoom = step_x * dpr
        smooth = level_zoom < 1.0 - 1e-9 or (self._smooth_magnify and device_zoom < 3.0)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, smooth)
        target = QRectF(origin_x + x0 * step_x, origin_y + y0 * step_y,
                        (x1 - x0) * step_x, (y1 - y0) * step_y)
        painter.drawImage(target, level, QRectF(x0, y0, x1 - x0, y1 - y0))

    def _paint_badge(self, painter: QPainter, text: str) -> None:
        metrics = painter.fontMetrics()
        box = QRectF(12, 12, metrics.horizontalAdvance(text) + 20, metrics.height() + 10)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 170))
        painter.drawRoundedRect(box, 6, 6)
        painter.setPen(QColor(230, 230, 230))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, text)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._levels:
            self._drag_from = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        self._mouse = event.position()
        if self._drag_from is not None:
            self._offset += event.position() - self._drag_from
            self._drag_from = event.position()
            self._clamp()
            self.update()
        self._emit_hover()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_from is not None:
            self._drag_from = None
            self.setCursor(Qt.CursorShape.CrossCursor)
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._levels:
            self.toggle_fit_actual(event.position())

    def wheelEvent(self, event) -> None:
        steps = event.angleDelta().y() / 120.0
        if steps and self._levels:
            self.zoom_by(WHEEL_STEP ** steps, event.position())
        event.accept()

    def leaveEvent(self, event) -> None:
        self._mouse = None
        self.hovered.emit(None)
        super().leaveEvent(event)
