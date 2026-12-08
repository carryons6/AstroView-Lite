"""Turn a loaded frame into display textures. Safe to run on a worker thread."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from .loader import Frame
from .stretch import build_lut, check_cancelled, color_table, display_limits, render, sample_pixels

PYRAMID_MIN_SIDE = 256
GREY_TABLE = color_table()


@dataclass(frozen=True)
class DisplaySettings:
    stretch: str = "linear"
    interval: str = "zscale"
    invert: bool = False
    limits: tuple[float, float] | None = None  # fixed display range; overrides ``interval``


@dataclass
class Rendered:
    # levels[0] is full resolution, each next one half size. FITS levels are
    # Indexed8 so contrast and bias only swap their colour table.
    levels: list[QImage]
    limits: tuple[float, float] | None = None


def _gray_pixels(image: QImage, *, writable: bool = False) -> np.ndarray:
    """Borrow QImage-owned rows, excluding Qt's alignment padding."""
    if image.isNull():
        raise MemoryError("Could not allocate the grayscale image")
    buffer = image.bits() if writable else image.constBits()
    rows = np.frombuffer(buffer, np.uint8).reshape(image.height(), image.bytesPerLine())
    return rows[:, :image.width()]


def _half_gray(image: QImage, cancelled: Callable[[], bool] | None) -> QImage:
    src = _gray_pixels(image)
    height, width = src.shape
    half_height, half_width = height // 2, width // 2
    result = QImage((width + 1) // 2, (height + 1) // 2, QImage.Format.Format_Grayscale8)
    dst = _gray_pixels(result, writable=True)
    # Average each footprint with a uint16 accumulator. Only the last row or
    # column can have fewer than four contributors. Keep scratch below ~1 MiB.
    rows = max(1, (1 << 19) // dst.shape[1])
    even = slice(0, 2 * half_width, 2)
    odd = slice(1, 2 * half_width, 2)
    for start in range(0, half_height, rows):
        check_cancelled(cancelled)
        stop = min(start + rows, half_height)
        top = src[2 * start:2 * stop:2]
        bottom = src[2 * start + 1:2 * stop:2]
        total = np.add(top[:, even], bottom[:, even], dtype=np.uint16)
        total += top[:, odd]
        total += bottom[:, odd]
        total += 2
        total >>= 2
        dst[start:stop, :half_width] = total
        if width % 2:
            dst[start:stop, -1] = (np.add(top[:, -1], bottom[:, -1], dtype=np.uint16) + 1) // 2
    if height % 2:
        last = src[-1]
        pair_sum = np.add(last[even], last[odd], dtype=np.uint16)
        dst[-1, :half_width] = (pair_sum + 1) // 2
        if width % 2:
            dst[-1, -1] = last[-1]
    return result


def build_pyramid(image: QImage, *, cancelled: Callable[[], bool] | None = None) -> list[QImage]:
    """Area-averaged half-size levels so zoomed-out views do not alias."""
    levels = [image]
    while max(levels[-1].width(), levels[-1].height()) > PYRAMID_MIN_SIDE:
        previous = levels[-1]
        check_cancelled(cancelled)
        if previous.format() == QImage.Format.Format_Grayscale8:
            levels.append(_half_gray(previous, cancelled))
        else:
            levels.append(previous.scaled(
                max(1, (previous.width() + 1) // 2), max(1, (previous.height() + 1) // 2),
                Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation))
    return levels


def _indexed(levels: list[QImage]) -> list[QImage]:
    for level in levels:
        level.reinterpretAsFormat(QImage.Format.Format_Indexed8)  # same bytes, now palette indices
        level.setColorTable(GREY_TABLE)
    return levels


def render_frame(frame: Frame, settings: DisplaySettings, *,
                 cancelled: Callable[[], bool] | None = None) -> Rendered:
    check_cancelled(cancelled)
    if frame.is_fits:
        if frame.sample is None:
            frame.sample = sample_pixels(frame.data, cancelled=cancelled)
        if settings.limits is not None:
            limits = settings.limits
        else:
            limits = display_limits(frame.data, frame.sample, settings.interval, cancelled=cancelled)
        lut = build_lut(settings.stretch, settings.invert, frame.sample, limits)
        # Flip rows so FITS y = 1 is at the bottom of the screen.
        height, width = frame.data.shape
        image = QImage(width, height, QImage.Format.Format_Grayscale8)
        render(frame.data[::-1], limits, lut, out=_gray_pixels(image, writable=True), cancelled=cancelled)
        levels = build_pyramid(image, cancelled=cancelled)
        check_cancelled(cancelled)
        return Rendered(_indexed(levels), limits)
    target = (QImage.Format.Format_ARGB32_Premultiplied if frame.image.hasAlphaChannel()
              else QImage.Format.Format_RGB32)
    image = frame.image if frame.image.format() == target else frame.image.convertToFormat(target)
    levels = build_pyramid(image, cancelled=cancelled)
    check_cancelled(cancelled)
    return Rendered(levels)
