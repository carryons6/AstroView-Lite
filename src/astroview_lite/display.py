"""Turn a loaded frame into display textures. Safe to run on a worker thread."""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from .loader import Frame
from .stretch import build_lut, display_limits, render, sample_pixels

PYRAMID_MIN_SIDE = 256


@dataclass(frozen=True)
class DisplaySettings:
    stretch: str = "linear"
    interval: str = "zscale"
    invert: bool = False


@dataclass
class Rendered:
    levels: list[QImage]  # levels[0] is full resolution, each next one half size
    limits: tuple[float, float] | None = None


def build_pyramid(image: QImage) -> list[QImage]:
    """Area-averaged half-size levels so zoomed-out views do not alias."""
    levels = [image]
    while max(levels[-1].width(), levels[-1].height()) > PYRAMID_MIN_SIDE:
        previous = levels[-1]
        levels.append(previous.scaled(
            max(1, (previous.width() + 1) // 2), max(1, (previous.height() + 1) // 2),
            Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation))
    return levels


def render_frame(frame: Frame, settings: DisplaySettings) -> Rendered:
    if frame.is_fits:
        if frame.sample is None:
            frame.sample = sample_pixels(frame.data)
        limits = display_limits(frame.data, frame.sample, settings.interval)
        lut = build_lut(settings.stretch, settings.invert, frame.sample, limits)
        # Flip rows so FITS y = 1 is at the bottom of the screen.
        gray = render(frame.data[::-1], limits, lut)
        height, width = gray.shape
        image = QImage(gray.data, width, height, width, QImage.Format.Format_Grayscale8).copy()
        return Rendered(build_pyramid(image), limits)
    target = (QImage.Format.Format_ARGB32_Premultiplied if frame.image.hasAlphaChannel()
              else QImage.Format.Format_RGB32)
    image = frame.image if frame.image.format() == target else frame.image.convertToFormat(target)
    return Rendered(build_pyramid(image))
