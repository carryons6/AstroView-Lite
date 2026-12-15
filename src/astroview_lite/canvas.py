"""Image canvas: zoom about the cursor, drag to pan, pixel-exact magnification.

It also draws the transient overlays (loading badge, toast, pinned-pixel
marker, overview map, full-screen information bar, shapes and information
panels added by plugins) and turns raw mouse input into intents: a click, a
right-click for the menu, a right-drag to adjust contrast and bias, a picked
point while a plugin waits for one, or a click on an information panel.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QFontMetrics, QFontMetricsF, QImage, QPainter, QPainterPath, QPen, QPicture,
)
from PySide6.QtWidgets import QApplication, QWidget

from .plugin_api import DisplayLayer

BACKGROUND = QColor(22, 22, 24)
MESSAGE_COLOR = QColor(140, 140, 145)
DIM_COLOR = QColor(105, 105, 112)
LINK_COLOR = QColor(110, 165, 235)
LINK_HOVER_COLOR = QColor(160, 200, 250)
ACCENT = QColor(255, 170, 40)
OVERLAY = QColor(0, 0, 0, 175)
OVERLAY_TEXT = QColor(232, 232, 236)
DEFAULT_MESSAGE = "拖入图像或文件夹，或按 Ctrl+O 打开\n按 F1 查看快捷键"

MAX_ZOOM = 64.0
# Zoom stops for buttons, keys and the wheel (device pixels per image pixel).
# Magnification uses whole numbers only, so every image pixel is drawn the same size.
ZOOM_STEPS = (1 / 64, 1 / 48, 1 / 32, 1 / 24, 1 / 16, 1 / 12, 1 / 8, 1 / 6, 1 / 4, 1 / 3, 1 / 2, 2 / 3,
              1, 2, 3, 4, 5, 6, 8, 10, 12, 16, 20, 24, 32, 40, 48, 64)
WHEEL_NOTCH = 120
DRAG_THRESHOLD = 4  # logical pixels before a press becomes a drag
MINIMAP_SIDE = 180
MARGIN = 12
INFO_IDLE_MS = 2500
_IDENTITY_TABLE = [0xFF000000 | i * 0x010101 for i in range(256)]
MIN_OVERLAY_RADIUS = 3.0  # logical pixels, so a circle stays visible when zoomed out
HUD_MAX_WIDTH = 340.0  # logical pixels
HUD_GAP = 6.0  # between panels, and from the overview map and badges
HUD_PAD_X, HUD_PAD_Y, HUD_COLUMN_GAP, HUD_SEPARATOR = 10.0, 6.0, 14.0, 7.0
HUD_LABEL = QColor(178, 178, 186)
HUD_RULE = QColor(255, 255, 255, 60)


@dataclass
class OverlayCircle:
    """A circle over the image; centre in image coordinates (top-left origin, pixel i spans [i, i + 1))."""

    x: float
    y: float
    radius: float  # image pixels
    color: QColor
    width: float = 2.0  # logical pixels at every zoom
    dashed: bool = False


@dataclass
class OverlayCross:
    """An upright cross centred on an image position; ``size`` is the arm length in logical pixels."""

    x: float
    y: float
    size: float
    color: QColor
    width: float = 2.0


@dataclass
class OverlayLine:
    """A polyline through image positions (at least two)."""

    points: tuple[tuple[float, float], ...]
    color: QColor
    width: float = 1.5
    dashed: bool = False


@dataclass
class OverlayText:
    """A one-line label next to an image position, with a dark outline so it reads on any image.

    The text's left end, centred vertically, sits ``dx``, ``dy`` logical pixels
    (right, down) from the position. ``size`` is a point size; 0 uses the
    canvas font.
    """

    x: float
    y: float
    text: str
    color: QColor
    size: float = 0.0
    dx: float = 0.0
    dy: float = 0.0


OverlayShape = OverlayCircle | OverlayCross | OverlayLine | OverlayText


@dataclass(frozen=True)
class HudPanel:
    """An information panel in the top-right corner (for example one plugin's).

    ``rows`` are ``(label, value)`` pairs; ``("", "")`` is a separator line, a
    row with only a label uses the whole width.
    """

    title: str = ""
    rows: tuple[tuple[str, str], ...] = ()
    order: int = 0  # panels are stacked by order, then by key
    clickable: bool = False


def _bounds(points: list[QPointF], margin: float) -> QRectF:
    xs, ys = [p.x() for p in points], [p.y() for p in points]
    return QRectF(min(xs) - margin, min(ys) - margin, max(xs) - min(xs) + 2 * margin, max(ys) - min(ys) + 2 * margin)


class ImageCanvas(QWidget):
    """Draws a mipmap pyramid of QImages.

    Zoom is reported relative to device pixels, so 100 % shows one image pixel
    per physical screen pixel even with Windows display scaling.
    """

    hovered = Signal(object)  # QPointF in image pixels (top-left origin) or None
    zoomChanged = Signal(float)
    clicked = Signal(object)  # QPointF in image pixels: a single left click (not a drag)
    contextMenuRequested = Signal(object)  # QPoint in widget coordinates
    adjustStarted = Signal()
    adjustMoved = Signal(float, float)  # right-drag distance as fractions of the view size
    adjustFinished = Signal()
    linkActivated = Signal(str)
    picked = Signal(object)  # QPointF in image pixels: the click that ended pick mode
    pickCancelled = Signal()
    hudClicked = Signal(str)  # key of the information panel clicked with the left button

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        # Right button is ours (menu on click, contrast on drag); do not let
        # QMainWindow show its toolbar menu.
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMinimumSize(200, 150)
        self._levels: list[QImage] = []
        self._color_table = _IDENTITY_TABLE
        self._scale = 1.0  # logical pixels per image pixel
        self._offset = QPointF()  # widget position of the image's top-left corner
        self._fit_mode = True
        self._smooth_magnify = False
        self._message = DEFAULT_MESSAGE
        self._links: list[tuple[str, str, str]] = []  # (name, detail, payload)
        self._hover_link = -1
        self._busy_text = ""
        self._toast = ""
        self._marker: QPointF | None = None
        self._overlays: dict[str, list[OverlayShape]] = {}
        self._huds: dict[str, HudPanel] = {}
        self._hud_cache: tuple[tuple, list] | None = None  # (inputs, layout)
        self._hud_press: str | None = None  # panel under a left press
        self._pick_prompt: str | None = None  # waiting for a click on the image
        self._ignore_double = False  # the second half of a double-click that picked a point
        self._press: tuple[Qt.MouseButton, QPointF] | None = None
        self._moved = False
        self._drag_from: QPointF | None = None
        self._minimap_drag = False
        self._mouse: QPointF | None = None
        self._wheel = 0
        self._click_point: QPointF | None = None
        self._click_timer = QTimer(self, singleShot=True, interval=QApplication.doubleClickInterval())
        self._click_timer.timeout.connect(lambda: self.clicked.emit(self._click_point))
        self._toast_timer = QTimer(self, singleShot=True)
        self._toast_timer.timeout.connect(self._clear_toast)
        self._info_enabled = False
        self._info_hold = False
        self._info_text = ("", "", "")
        self._info_opacity = 0.0
        self._info_idle = QTimer(self, singleShot=True, interval=INFO_IDLE_MS)
        self._info_idle.timeout.connect(self._fade_info)
        self._info_fade = QVariantAnimation(self)
        self._info_fade.setDuration(400)
        self._info_fade.valueChanged.connect(self._set_info_opacity)

    # ------------------------------------------------------------ public API
    def has_image(self) -> bool:
        return bool(self._levels)

    def image_width(self) -> int:
        return self._levels[0].width() if self._levels else 0

    def image_height(self) -> int:
        return self._levels[0].height() if self._levels else 0

    def displayed_image(self) -> QImage | None:
        """A full-resolution copy of the image on screen, as displayed, without overlays.

        Indexed levels (FITS) get the current colour table (contrast and bias)
        applied: Grayscale8 while the table is grey, RGB32 otherwise. The copy
        owns its pixels, so it stays valid however the levels are held or
        released afterwards.
        """
        if not self._levels:
            return None
        base = self._levels[0]
        if base.format() == QImage.Format.Format_Indexed8:
            table = np.asarray(self._color_table, dtype=np.uint32)
            red, green, blue = (table >> 16) & 0xFF, (table >> 8) & 0xFF, table & 0xFF
            if table.size == 256 and np.array_equal(red, green) and np.array_equal(green, blue):
                width, height, stride = base.width(), base.height(), base.bytesPerLine()
                indices = np.frombuffer(base.constBits(), np.uint8, count=stride * height)
                gray = blue.astype(np.uint8)[indices.reshape(height, stride)[:, :width]]
                return QImage(gray.data, width, height, width, QImage.Format.Format_Grayscale8).copy()
            image = base.copy()
            image.setColorTable(self._color_table)
            return image.convertToFormat(QImage.Format.Format_RGB32)
        target = QImage.Format.Format_ARGB32 if base.hasAlphaChannel() else QImage.Format.Format_RGB32
        return base.copy() if base.format() == target else base.convertToFormat(target)

    def zoom(self) -> float:
        return self._scale * self.devicePixelRatioF()

    def is_fit(self) -> bool:
        return self._fit_mode

    def set_levels(self, levels: list[QImage], *, keep_view: bool = False,
                   smooth_magnify: bool = False) -> None:
        """Show a new image. ``keep_view`` keeps zoom and position when the size is unchanged."""
        same_size = bool(self._levels) and levels[0].size() == self._levels[0].size()
        self._levels = levels
        self._apply_color_table()
        self._message = ""
        self._links = []
        self._smooth_magnify = smooth_magnify
        if keep_view and same_size and not self._fit_mode:
            self._clamp()
            self.update()
        else:
            self.fit()
        self._emit_hover()

    def set_message(self, text: str, links: list[tuple[str, str, str]] = ()) -> None:
        """Replace the image by a centred message, optionally with clickable links."""
        self.cancel_pick()
        self._levels = []
        self._message = text
        self._links = list(links)
        self._hover_link = -1
        self.update()
        self.hovered.emit(None)

    def set_color_table(self, table: list[int]) -> None:
        """Colour table for Indexed8 levels (FITS); instant, the pixels stay as they are."""
        self._color_table = table
        self._apply_color_table()
        self.update()

    def set_busy(self, busy: bool, text: str = "加载中…") -> None:
        text = text if busy else ""
        if text != self._busy_text:
            self._busy_text = text
            self.update()

    def show_toast(self, text: str, msec: int = 1400) -> None:
        self._toast = text
        self._toast_timer.start(msec)
        self.update()

    def toast(self) -> str:
        return self._toast

    def set_marker(self, point: QPointF | None) -> None:
        """Mark a pixel (image coordinates, e.g. its centre), or remove the mark."""
        self._marker = QPointF(point) if point is not None else None
        self.update()

    def set_overlay(self, key: str, shapes: list[OverlayShape]) -> None:
        """Replace the shapes of one layer (e.g. one plugin's); an empty list removes the layer."""
        if shapes:
            self._overlays[key] = list(shapes)
        else:
            self._overlays.pop(key, None)
        self.update()

    def overlay(self, key: str) -> list[OverlayShape]:
        return list(self._overlays.get(key, []))

    def set_hud(self, key: str, panel: HudPanel | None) -> None:
        """Show or replace one information panel, or remove it with None.

        Panels are drawn while an image is shown, top-right, below the overview
        map. Setting the content a panel already has does not repaint.
        """
        if panel is None:
            if self._huds.pop(key, None) is not None:
                self.update()
        elif self._huds.get(key) != panel:
            self._huds[key] = panel
            self.update()

    def hud(self, key: str) -> HudPanel | None:
        return self._huds.get(key)

    def hud_rects(self) -> list[tuple[str, QRectF]]:
        """Where the panels are drawn (widget coordinates), top to bottom; empty without an image."""
        return [(key, QRectF(rect)) for key, rect, _lines in self._hud_layout()]

    def badge_rects(self) -> list[QRectF]:
        """Where the loading badge and the pick prompt are drawn, if shown."""
        return [rect for rect, _text in self._badges()]

    def begin_pick(self, prompt: str) -> None:
        """Wait for one left click on the image and report it with ``picked``.

        Dragging still pans and the click is not reported as ``clicked``.
        Clicks beside the image are ignored. A wait already running is
        cancelled first.
        """
        self.cancel_pick()
        self._pick_prompt = prompt
        self.update()

    def cancel_pick(self) -> bool:
        """End a wait for a click; False when there was none."""
        if self._pick_prompt is None:
            return False
        self._pick_prompt = None
        self.update()
        self.pickCancelled.emit()
        return True

    def is_picking(self) -> bool:
        return self._pick_prompt is not None

    def pick_prompt(self) -> str:
        return self._pick_prompt or ""

    def set_info_bar(self, enabled: bool) -> None:
        """Bottom information bar for full screen: shown on mouse movement, fades when idle."""
        self._info_enabled = enabled
        if enabled:
            self._poke_info()
        else:
            self._info_idle.stop()
            self._info_fade.stop()
            self._info_opacity = 0.0
            self.update()

    def set_info_text(self, left: str, middle: str, right: str) -> None:
        text = (left, middle, right)
        if text != self._info_text:
            self._info_text = text
            if self._info_enabled and self._info_opacity > 0:
                self.update()

    def hold_info_bar(self, hold: bool) -> None:
        """Keep the information bar visible (e.g. while a read-out is pinned)."""
        self._info_hold = hold
        if self._info_enabled:
            self._poke_info()

    def info_bar_visible(self) -> bool:
        return self._info_enabled and self._info_opacity > 0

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

    def zoom_to(self, zoom: float, anchor: QPointF | None = None) -> None:
        """Zoom to ``zoom`` device pixels per image pixel."""
        self._set_scale(zoom / self.devicePixelRatioF(), anchor)

    def zoom_step(self, direction: int, anchor: QPointF | None = None) -> None:
        """Go to the next zoom stop up (direction > 0) or down; fitting the window is a stop too."""
        if not self._levels or not direction:
            return
        current, stops = self._scale, self._zoom_stops()
        if direction > 0:
            larger = [s for s in stops if s > current * 1.005]
            target = larger[0] if larger else None
        else:
            smaller = [s for s in stops if s < current / 1.005]
            target = smaller[-1] if smaller else None
        if target is not None:
            self._set_scale(target, anchor)

    def zoom_stops(self) -> list[float]:
        """Available zoom stops in device pixels per image pixel."""
        dpr = self.devicePixelRatioF()
        return [s * dpr for s in self._zoom_stops()]

    def zoom_range(self) -> tuple[float, float]:
        low, high = self._scale_limits()
        dpr = self.devicePixelRatioF()
        return low * dpr, high * dpr

    def toggle_fit_actual(self, anchor: QPointF | None = None) -> None:
        if abs(self.zoom() - 1.0) < 1e-6:
            self.fit()
        else:
            self.actual_size(anchor)

    def pan_by(self, dx: float, dy: float) -> None:
        """Move the image by (dx, dy) logical pixels."""
        if not self._levels:
            return
        self._offset += QPointF(dx, dy)
        self._clamp()
        self.update()
        self._emit_hover()

    def center_on(self, point: QPointF) -> None:
        """Scroll so the image point is in the middle of the view (as far as allowed)."""
        if not self._levels:
            return
        self._offset = QPointF(self.width() / 2, self.height() / 2) - point * self._scale
        self._clamp()
        self.update()
        self._emit_hover()

    def widget_to_image(self, point: QPointF) -> QPointF:
        return (point - self._offset) / self._scale

    def image_to_widget(self, point: QPointF) -> QPointF:
        return self._offset + point * self._scale

    def visible_image_rect(self) -> QRectF:
        """Part of the image inside the view, in image pixels."""
        top_left = self.widget_to_image(QPointF(0, 0))
        bottom_right = self.widget_to_image(QPointF(self.width(), self.height()))
        bounds = QRectF(0, 0, self.image_width(), self.image_height())
        return QRectF(top_left, bottom_right).intersected(bounds)

    def minimap_visible(self) -> bool:
        if not self._levels:
            return False
        return (self.image_width() * self._scale > self.width() + 0.5
                or self.image_height() * self._scale > self.height() + 0.5)

    def minimap_rect(self) -> QRectF:
        width, height = self.image_width(), self.image_height()
        if not width or not height:
            return QRectF()
        side = MINIMAP_SIDE / max(width, height)
        shown_w, shown_h = max(2.0, width * side), max(2.0, height * side)
        return QRectF(self.width() - MARGIN - shown_w, MARGIN, shown_w, shown_h)

    # -------------------------------------------------------------- geometry
    def _fit_scale(self) -> float:
        width, height = self.image_width(), self.image_height()
        if not width or not height or self.width() <= 0 or self.height() <= 0:
            return 1.0
        return min(self.width() / width, self.height() / height)

    def _scale_limits(self) -> tuple[float, float]:
        fit, dpr = self._fit_scale(), self.devicePixelRatioF()
        return min(fit, 1.0 / dpr), max(fit, MAX_ZOOM / dpr)

    def _zoom_stops(self) -> list[float]:
        dpr = self.devicePixelRatioF()
        low, high = self._scale_limits()
        stops = {self._fit_scale()}
        stops.update(z / dpr for z in ZOOM_STEPS if low / 1.0001 <= z / dpr <= high * 1.0001)
        return sorted(stops)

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

    def _apply_color_table(self) -> None:
        for level in self._levels:
            if level.format() == QImage.Format.Format_Indexed8:
                level.setColorTable(self._color_table)

    def _on_minimap(self, point: QPointF) -> bool:
        return self.minimap_visible() and self.minimap_rect().adjusted(-3, -3, 3, 3).contains(point)

    def _center_from_minimap(self, point: QPointF) -> None:
        rect = self.minimap_rect()
        x = (point.x() - rect.left()) / rect.width() * self.image_width()
        y = (point.y() - rect.top()) / rect.height() * self.image_height()
        self.center_on(QPointF(x, y))

    def _emit_hover(self) -> None:
        if (self._mouse is not None and self._levels and not self._on_minimap(self._mouse)
                and self._hud_at(self._mouse) is None):
            self.hovered.emit(self.widget_to_image(self._mouse))
        else:
            self.hovered.emit(None)

    # --------------------------------------------------------------- overlays
    def _clear_toast(self) -> None:
        self._toast = ""
        self.update()

    def _poke_info(self) -> None:
        if not self._info_enabled:
            return
        self._info_fade.stop()
        if self._info_opacity != 1.0:
            self._info_opacity = 1.0
            self.update()
        self._info_idle.start()

    def _fade_info(self) -> None:
        if self._info_hold or not self._info_enabled:
            return
        self._info_fade.stop()
        self._info_fade.setStartValue(self._info_opacity)
        self._info_fade.setEndValue(0.0)
        self._info_fade.start()

    def _set_info_opacity(self, value) -> None:
        self._info_opacity = float(value)
        self.update()

    def _message_font(self) -> QFont:
        font = QFont(self.font())
        font.setPointSizeF(font.pointSizeF() * 1.25)
        return font

    def _message_layout(self):
        """Rectangles for the centred message, the links heading and each link."""
        area = QRectF(self.rect()).adjusted(24, 24, -24, -24)
        big = QFontMetricsF(self._message_font())
        flags = int(Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextWordWrap)
        text_height = big.boundingRect(area, flags, self._message).height()
        metrics = QFontMetricsF(self.font())
        row = metrics.height() * 1.6
        links_height = (len(self._links) + 1.5) * row if self._links else 0.0
        top = area.top() + max(0.0, (area.height() - text_height - links_height) / 2)
        message = QRectF(area.left(), top, area.width(), text_height)
        heading = QRectF(area.left(), message.bottom() + row / 2, area.width(), row)
        links = []
        gap = metrics.horizontalAdvance("    ")
        y = heading.bottom()
        for name, detail, payload in self._links:
            name_width = metrics.horizontalAdvance(name)
            room = max(0.0, min(area.width(), 640.0) - name_width - gap)
            detail = metrics.elidedText(detail, Qt.TextElideMode.ElideMiddle, room)
            width = name_width + (gap + metrics.horizontalAdvance(detail) if detail else 0.0)
            rect = QRectF(area.center().x() - width / 2, y, width, row)
            links.append((rect, name, detail, payload, name_width + gap))
            y += row
        return message, heading, links

    def _link_at(self, point: QPointF) -> int:
        if self._levels or not self._links:
            return -1
        for i, (rect, *_rest) in enumerate(self._message_layout()[2]):
            if rect.contains(point):
                return i
        return -1

    def _badges(self) -> list[tuple[QRectF, str]]:
        """The loading badge and the pick prompt, top-left, one row each."""
        metrics = QFontMetrics(self.font())
        badges = []
        for text in (self._busy_text, self._pick_prompt):
            if text:
                text = metrics.elidedText(text, Qt.TextElideMode.ElideMiddle, max(40, self.width() // 2))
                height = metrics.height() + 10
                badges.append((QRectF(MARGIN, MARGIN + len(badges) * (height + 6),
                                      metrics.horizontalAdvance(text) + 20, height), text))
        return badges

    def _hud_fonts(self) -> tuple[QFont, QFont, QFont]:
        """Title, label and value fonts; values use a fixed-width font of the same size."""
        label = QFont(self.font())
        title = QFont(label)
        title.setBold(True)
        value = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        if label.pointSizeF() > 0:
            value.setPointSizeF(label.pointSizeF())
        return title, label, value

    def _hud_layout(self) -> list[tuple[str, QRectF, list[tuple[str, QRectF, str]]]]:
        """Panels top to bottom as (key, rect, lines); a line is (kind, rect, elided text)."""
        if not self._levels or not self._huds:
            return []
        minimap = self.minimap_rect() if self.minimap_visible() else None
        badges = self.badge_rects()
        inputs = (self.width(), self.height(), minimap.getRect() if minimap is not None else None,
                  tuple(b.getRect() for b in badges), self.font().key(), tuple(self._huds.items()))
        if self._hud_cache is not None and self._hud_cache[0] == inputs:
            return self._hud_cache[1]
        title_font, label_font, value_font = self._hud_fonts()
        title_m, label_m, value_m = (QFontMetricsF(f) for f in (title_font, label_font, value_font))
        right_elide = Qt.TextElideMode.ElideRight
        line = max(label_m.height(), value_m.height()) + 2
        title_line = title_m.height() + 2
        right = self.width() - MARGIN + 3  # flush with the overview map's backdrop
        top = MARGIN if minimap is None else minimap.bottom() + 3 + HUD_GAP
        widest = max(60.0, min(HUD_MAX_WIDTH, self.width() - 2 * MARGIN)) - 2 * HUD_PAD_X
        layout = []
        for key, panel in sorted(self._huds.items(), key=lambda item: (item[1].order, item[0])):
            if not panel.title and not panel.rows:
                continue
            pairs = [(label, value) for label, value in panel.rows if label and value]
            label_w = max((label_m.horizontalAdvance(label) for label, _ in pairs), default=0.0)
            value_w = max((value_m.horizontalAdvance(value) for _, value in pairs), default=0.0)
            pair_w = label_w + HUD_COLUMN_GAP + value_w if pairs else 0.0
            single = max([title_m.horizontalAdvance(panel.title)]
                         + [label_m.horizontalAdvance(label) for label, value in panel.rows if label and not value]
                         + [value_m.horizontalAdvance(value) for label, value in panel.rows if value and not label])
            inner = math.ceil(min(max(pair_w, single), widest))
            if pair_w > inner:  # too wide: shorten labels to at most 40 %, values take the rest
                label_w = min(label_w, max(inner * 0.4, inner - HUD_COLUMN_GAP - value_w))

            def panel_height(rows) -> float:
                return (2 * HUD_PAD_Y + (title_line if panel.title else 0.0)
                        + sum(line if label or value else HUD_SEPARATOR for label, value in rows))

            rect = QRectF(right - inner - 2 * HUD_PAD_X, top, inner + 2 * HUD_PAD_X, panel_height(panel.rows))
            for badge in badges:  # never cover the loading badge or the pick prompt
                if rect.intersects(badge.adjusted(-HUD_GAP, -HUD_GAP, HUD_GAP, HUD_GAP)):
                    rect.moveTop(badge.bottom() + HUD_GAP)
            rows = panel.rows
            room = self.height() - MARGIN - rect.top()
            if rect.height() > room:  # too tall: keep the rows that fit and end with "…"
                rows = rows[:-1]
                while rows and panel_height(rows) + line > room:
                    rows = rows[:-1]
                rows = (*rows, ("…", ""))
                rect.setHeight(panel_height(rows))
                if rect.height() > room or not (panel.title or len(rows) > 1):
                    break  # no room for this panel or the ones below it
            x, y = rect.left() + HUD_PAD_X, rect.top() + HUD_PAD_Y
            lines = []
            if panel.title:
                lines.append(("title", QRectF(x, y, inner, title_line),
                              title_m.elidedText(panel.title, right_elide, inner)))
                y += title_line
            for label, value in rows:
                if not label and not value:
                    lines.append(("rule", QRectF(x, y, inner, HUD_SEPARATOR), ""))
                    y += HUD_SEPARATOR
                    continue
                if label and value:
                    lines.append(("label", QRectF(x, y, label_w, line), label_m.elidedText(label, right_elide, label_w)))
                    room = inner - label_w - HUD_COLUMN_GAP
                    lines.append(("value", QRectF(x + inner - room, y, room, line),
                                  value_m.elidedText(value, right_elide, room)))
                elif label:
                    lines.append(("label", QRectF(x, y, inner, line), label_m.elidedText(label, right_elide, inner)))
                else:
                    lines.append(("value", QRectF(x, y, inner, line), value_m.elidedText(value, right_elide, inner)))
                y += line
            layout.append((key, rect, lines))
            top = rect.bottom() + HUD_GAP
        self._hud_cache = (inputs, layout)
        return layout

    def _hud_at(self, point: QPointF) -> str | None:
        for key, rect, _lines in self._hud_layout():
            if rect.contains(point):
                return key
        return None

    # -------------------------------------------------------------- painting
    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), BACKGROUND)
        if not self._levels:
            self._paint_message(painter)
        else:
            self._paint_image(painter)
            if self._overlays:
                self._paint_overlays(painter)
            if self._marker is not None:
                self._paint_marker(painter)
            if self.minimap_visible():
                self._paint_minimap(painter)
            if self._huds:
                self._paint_huds(painter)
        if self._info_enabled and self._info_opacity > 0:
            self._paint_info_bar(painter)
        if self._toast:
            self._paint_toast(painter)
        for box, text in self._badges():
            self._paint_box(painter, box, text)
        painter.end()

    def _paint_message(self, painter: QPainter) -> None:
        message, heading, links = self._message_layout()
        painter.setPen(MESSAGE_COLOR)
        painter.setFont(self._message_font())
        painter.drawText(message, Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextWordWrap, self._message)
        if not links:
            return
        painter.setFont(self.font())
        painter.setPen(DIM_COLOR)
        painter.drawText(heading, Qt.AlignmentFlag.AlignCenter, "最近打开")
        for i, (rect, name, detail, _payload, detail_x) in enumerate(links):
            font = QFont(self.font())
            font.setUnderline(i == self._hover_link)
            painter.setFont(font)
            painter.setPen(LINK_HOVER_COLOR if i == self._hover_link else LINK_COLOR)
            painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, name)
            if detail:
                painter.setFont(self.font())
                painter.setPen(DIM_COLOR)
                painter.drawText(rect.adjusted(detail_x, 0, 0, 0),
                                 Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, detail)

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

    def export_layers(self, names: dict[str, str], *, fits: bool) -> tuple[DisplayLayer, ...]:
        """Record the visible drawings without changing the current frame, zoom or HUD state."""
        if not self._levels:
            return ()
        w, h = self.image_width(), self.image_height()
        vw, vh = max(self.width(), 1), max(self.height(), 1)
        factor = min(w / vw, h / vh)
        layers = []

        def record(group, label, kind, draw, anchor="image"):
            pic = QPicture()
            p = QPainter(pic)
            try:
                p.setFont(self.font())
                if anchor != "image":
                    # Screen furniture stays attached to its edge. Image shapes use native pixels.
                    dx = w - vw * factor
                    if anchor == "bottom":
                        p.translate(0, h - vh * factor)
                        p.scale(w / vw, factor)
                    else:
                        p.translate({"right": dx, "centre": dx / 2, "left": 0}[anchor], 0)
                        p.scale(factor, factor)
                draw(p)
            finally:
                p.end()
            if not pic.boundingRect().isEmpty():
                layers.append(DisplayLayer(group, label, kind, pic))

        # Keep text above all line work, just as _paint_overlays does on screen.
        shapes = [(key, s) for key, items in self._overlays.items() for s in items]
        for key, s in sorted(shapes, key=lambda pair: isinstance(pair[1], OverlayText)):
            if isinstance(s, OverlayText):
                kind, label = "text", f"文字 · {s.text}"
            elif isinstance(s, OverlayLine):
                kind, label = "line", f"{'虚线' if s.dashed else '实线'}轨迹 · {len(s.points)} 点"
            elif isinstance(s, OverlayCircle):
                kind, label = "circle", f"{'虚线' if s.dashed else '实线'}圆 · 半径 {s.radius:g} px"
            else:
                kind, label = "cross", "十字"
            if not isinstance(s, OverlayText):
                # Disambiguate repeated shapes with the same coordinates as the status bar.
                x, y = s.points[0] if isinstance(s, OverlayLine) else (s.x, s.y)
                x, y = (x + .5, h - y + .5) if fits else (x - .5, y - .5)
                label += f"  ({x:.1f}, {y:.1f})"
            record(names.get(key, key), label, kind, lambda p: self._paint_overlays(p, s))
        if self._marker is not None:
            record("画布", "固定像素标记", "marker", lambda p: self._paint_marker(p, native=True))
        if self.minimap_visible():
            record("画布", "导航小图与视野框", "minimap", self._paint_minimap, "right")
        for panel in self._hud_layout():
            key = panel[0]
            title = self._huds[key].title or names.get(key, key)
            record("信息面板", title, "hud", lambda p: self._paint_huds(p, [panel]), "right")
        if self.info_bar_visible():
            record("画布", "全屏信息栏", "info", self._paint_info_bar, "bottom")
        if self._toast:
            record("临时提示", self._toast, "toast", self._paint_toast, "centre")
        for box, text in self._badges():
            record("临时提示", text, "badge", lambda p: self._paint_box(p, box, text), "left")
        return tuple(layers)

    def _paint_overlays(self, painter: QPainter, native_shape: OverlayShape | None = None) -> None:
        if native_shape is None:
            dpr = self.devicePixelRatioF()
            # The same device-pixel snapping as the image, so shapes stay on their pixels.
            origin = QPointF(round(self._offset.x() * dpr) / dpr, round(self._offset.y() * dpr) / dpr)
            view, scale = QRectF(self.rect()), self._scale
            layers = self._overlays.values()
        else:
            origin = QPointF()
            view, scale = QRectF(0, 0, self.image_width(), self.image_height()), 1.0
            layers = ((native_shape,),)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        labels = []
        for shapes in layers:
            for shape in shapes:
                if isinstance(shape, OverlayText):
                    labels.append(shape)
                    continue
                pen = QPen(shape.color, shape.width)
                pen.setCosmetic(native_shape is None)
                if getattr(shape, "dashed", False):
                    pen.setStyle(Qt.PenStyle.DashLine)
                if isinstance(shape, OverlayLine):
                    points = [origin + QPointF(x, y) * scale for x, y in shape.points]
                    if len(points) < 2 or not view.intersects(_bounds(points, shape.width)):
                        continue
                    painter.setPen(pen)
                    painter.drawPolyline(points)
                    continue
                centre = origin + QPointF(shape.x, shape.y) * scale
                if isinstance(shape, OverlayCross):
                    reach = shape.size + shape.width
                else:
                    radius = max(MIN_OVERLAY_RADIUS, shape.radius * scale)
                    reach = radius + shape.width
                if not view.intersects(QRectF(centre.x() - reach, centre.y() - reach, 2 * reach, 2 * reach)):
                    continue
                painter.setPen(pen)
                if isinstance(shape, OverlayCross):
                    arm = shape.size
                    painter.drawLine(QPointF(centre.x() - arm, centre.y()), QPointF(centre.x() + arm, centre.y()))
                    painter.drawLine(QPointF(centre.x(), centre.y() - arm), QPointF(centre.x(), centre.y() + arm))
                else:
                    painter.drawEllipse(centre, radius, radius)
        for label in labels:  # over the shapes, so a track line does not cross the text
            self._paint_label(painter, origin + QPointF(label.x, label.y) * scale, label, view)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

    def _paint_label(self, painter: QPainter, anchor: QPointF, label: OverlayText, view: QRectF) -> None:
        font = QFont(self.font())
        if label.size > 0:
            font.setPointSizeF(label.size)
        font.setBold(True)
        metrics = QFontMetricsF(font)
        left = anchor.x() + label.dx
        baseline = anchor.y() + label.dy + (metrics.ascent() - metrics.descent()) / 2
        box = QRectF(left, baseline - metrics.ascent(), metrics.horizontalAdvance(label.text), metrics.height())
        if not view.intersects(box.adjusted(-3, -3, 3, 3)):
            return
        path = QPainterPath()
        path.addText(QPointF(left, baseline), font, label.text)
        outline = QPen(QColor(0, 0, 0, 200), 3.0)
        outline.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.strokePath(path, outline)
        painter.fillPath(path, label.color)

    def _paint_marker(self, painter: QPainter, *, native=False) -> None:
        centre = self._marker if native else self.image_to_widget(self._marker)
        scale = 1.0 if native else self._scale
        half = scale / 2
        gap = max(4.0, half + 2.0)
        arm = gap + 9.0
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for color, width in ((QColor(0, 0, 0, 210), 3.5), (ACCENT, 1.5)):
            pen = QPen(color, width)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            painter.setPen(pen)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                painter.drawLine(QPointF(centre.x() + dx * gap, centre.y() + dy * gap),
                                 QPointF(centre.x() + dx * arm, centre.y() + dy * arm))
            if scale >= 6:
                painter.drawRect(QRectF(centre.x() - half, centre.y() - half, 2 * half, 2 * half))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

    def _paint_minimap(self, painter: QPainter) -> None:
        rect = self.minimap_rect()
        dpr = self.devicePixelRatioF()
        level = self._levels[0]
        for candidate in self._levels[1:]:
            if max(candidate.width(), candidate.height()) < MINIMAP_SIDE * dpr:
                break
            level = candidate
        painter.fillRect(rect.adjusted(-3, -3, 3, 3), OVERLAY)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawImage(rect, level)
        view = self.visible_image_rect()
        sx, sy = rect.width() / self.image_width(), rect.height() / self.image_height()
        frame = QRectF(rect.left() + view.left() * sx, rect.top() + view.top() * sy,
                       max(2.0, view.width() * sx), max(2.0, view.height() * sy))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(ACCENT, 1.5))
        painter.drawRect(frame)

    def _paint_info_bar(self, painter: QPainter) -> None:
        alpha = self._info_opacity
        fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        metrics = QFontMetricsF(self.font())
        height = max(metrics.height(), QFontMetricsF(fixed).height()) + 16
        bar = QRectF(0, self.height() - height, self.width(), height)
        painter.fillRect(bar, QColor(0, 0, 0, int(175 * alpha)))
        text_color = QColor(OVERLAY_TEXT)
        text_color.setAlphaF(alpha)
        painter.setPen(text_color)
        inner = bar.adjusted(14, 0, -14, 0)
        left, middle, right = self._info_text
        centre = Qt.AlignmentFlag.AlignVCenter
        painter.setFont(self.font())
        painter.drawText(inner, Qt.AlignmentFlag.AlignLeft | centre,
                         metrics.elidedText(left, Qt.TextElideMode.ElideMiddle, inner.width() * 0.28))
        painter.drawText(inner, Qt.AlignmentFlag.AlignRight | centre,
                         metrics.elidedText(right, Qt.TextElideMode.ElideRight, inner.width() * 0.14))
        painter.setFont(fixed)
        painter.drawText(inner, Qt.AlignmentFlag.AlignHCenter | centre,
                         QFontMetricsF(fixed).elidedText(middle, Qt.TextElideMode.ElideRight, inner.width() * 0.55))
        painter.setFont(self.font())

    def _paint_box(self, painter: QPainter, box: QRectF, text: str) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(OVERLAY)
        painter.drawRoundedRect(box, 6, 6)
        painter.setPen(OVERLAY_TEXT)
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

    def _paint_toast(self, painter: QPainter) -> None:
        metrics = painter.fontMetrics()
        text = metrics.elidedText(self._toast, Qt.TextElideMode.ElideRight, max(40, self.width() - 80))
        width, height = metrics.horizontalAdvance(text) + 28, metrics.height() + 14
        self._paint_box(painter, QRectF((self.width() - width) / 2, 16, width, height), text)

    def _paint_huds(self, painter: QPainter, panels=None) -> None:
        title_font, label_font, value_font = self._hud_fonts()
        styles = {"title": (title_font, OVERLAY_TEXT, Qt.AlignmentFlag.AlignLeft),
                  "label": (label_font, HUD_LABEL, Qt.AlignmentFlag.AlignLeft),
                  "value": (value_font, OVERLAY_TEXT, Qt.AlignmentFlag.AlignRight)}
        for _key, rect, lines in self._hud_layout() if panels is None else panels:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(OVERLAY)
            painter.drawRoundedRect(rect, 6, 6)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            for kind, box, text in lines:
                if kind == "rule":
                    painter.setPen(QPen(HUD_RULE, 1))
                    middle = math.floor(box.center().y()) + 0.5
                    painter.drawLine(QPointF(box.left(), middle), QPointF(box.right(), middle))
                    continue
                font, color, align = styles[kind]
                painter.setFont(font)
                painter.setPen(color)
                painter.drawText(box, align | Qt.AlignmentFlag.AlignVCenter, text)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setFont(self.font())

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

    def mousePressEvent(self, event) -> None:
        position = event.position()
        button = event.button()
        self._ignore_double = False
        if button == Qt.MouseButton.LeftButton:
            if self._on_minimap(position):
                self._minimap_drag = True
                self._center_from_minimap(position)
                return
            if self._press is None:
                hud = self._hud_at(position)
                if hud is not None:  # only the panel's own click: no pan, pin or pick
                    self._hud_press = hud
                    return
            link = self._link_at(position)
            if link >= 0:
                self.linkActivated.emit(self._links[link][2])
                return
        if button in (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton) and self._press is None:
            self._press = (button, position)
            self._moved = False
            self._drag_from = position
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        position = event.position()
        self._mouse = position
        self._poke_info()
        if self._minimap_drag:
            self._center_from_minimap(position)
            return
        if self._hud_press is not None:
            self._update_hover_cursor(position)
            self._emit_hover()
            return
        if self._press is not None:
            button, start = self._press
            if not self._moved and (position - start).manhattanLength() >= DRAG_THRESHOLD:
                self._moved = True
                if button == Qt.MouseButton.RightButton:
                    self.adjustStarted.emit()
                elif self._levels:
                    self.setCursor(Qt.CursorShape.ClosedHandCursor)
            if self._moved:
                if button == Qt.MouseButton.LeftButton and self._levels:
                    self._offset += position - self._drag_from
                    self._clamp()
                    self.update()
                elif button == Qt.MouseButton.RightButton:
                    self.adjustMoved.emit((position.x() - start.x()) / max(1, self.width()),
                                          (position.y() - start.y()) / max(1, self.height()))
            self._drag_from = position
        else:
            self._update_hover_cursor(position)
        self._emit_hover()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._minimap_drag:
            self._minimap_drag = False
            return
        if event.button() == Qt.MouseButton.LeftButton and self._hud_press is not None:
            key, self._hud_press = self._hud_press, None
            if self._hud_at(event.position()) == key:
                self.hudClicked.emit(key)
            return
        if self._press is not None and event.button() == self._press[0]:
            button, start = self._press
            self._press = None
            if button == Qt.MouseButton.LeftButton:
                self.setCursor(Qt.CursorShape.CrossCursor)
                self._update_hover_cursor(event.position())
                if not self._moved and self._levels:
                    point = self.widget_to_image(start)
                    if self._pick_prompt is not None:
                        self._finish_pick(point)
                    else:
                        # Wait for a possible double-click before reporting a click.
                        self._click_point = point
                        self._click_timer.start()
            elif self._moved:
                self.adjustFinished.emit()
            else:
                self.contextMenuRequested.emit(event.position().toPoint())
        super().mouseReleaseEvent(event)

    def _finish_pick(self, point: QPointF) -> None:
        if not (0 <= point.x() < self.image_width() and 0 <= point.y() < self.image_height()):
            return  # beside the image: keep waiting
        self._pick_prompt = None
        self._ignore_double = True
        self.update()
        self.picked.emit(point)

    def mouseDoubleClickEvent(self, event) -> None:
        position = event.position()
        if self._ignore_double:  # the first click already picked a point
            self._ignore_double = False
            return
        if event.button() == Qt.MouseButton.LeftButton and self._hud_at(position) is not None:
            return  # a double-click on a panel neither zooms nor counts as another click
        if (event.button() == Qt.MouseButton.LeftButton and self._levels
                and not self._on_minimap(position)):
            self._click_timer.stop()
            self.toggle_fit_actual(position)
        else:
            self.mousePressEvent(event)

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        if delta and self._levels:
            if (delta > 0) != (self._wheel > 0):
                self._wheel = 0  # changing direction drops any partial notch
            self._wheel += delta
            # Touchpads send small deltas; a stop is taken once a full notch is collected.
            while abs(self._wheel) >= WHEEL_NOTCH:
                direction = 1 if self._wheel > 0 else -1
                self._wheel -= direction * WHEEL_NOTCH
                self.zoom_step(direction, event.position())
        event.accept()

    def leaveEvent(self, event) -> None:
        self._mouse = None
        if self._hover_link >= 0:
            self._hover_link = -1
            self.update()
        self.hovered.emit(None)
        super().leaveEvent(event)

    def _update_hover_cursor(self, position: QPointF) -> None:
        link = self._link_at(position)
        if link != self._hover_link:
            self._hover_link = link
            self.update()
        hud = self._hud_at(position)
        if link >= 0 or self._on_minimap(position) or (hud is not None and self._huds[hud].clickable):
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        elif hud is not None:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        else:
            self.setCursor(Qt.CursorShape.CrossCursor)
