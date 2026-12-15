"""Read FITS images (2D HDUs and cube planes) and ordinary raster images.

Astropy is imported on first use: it is most of the start-up time, and the
window can appear before it is needed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import functools
import math
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING
import warnings

import numpy as np
from PySide6.QtGui import QImage, QImageReader

if TYPE_CHECKING:
    from astropy.io.fits import Header
    from astropy.wcs import WCS

FITS_SUFFIXES = (".fits", ".fit", ".fts", ".fz", ".fits.gz", ".fit.gz", ".fts.gz")
_RASTER_ALLOCATION_LIMIT_MB = 4096


class LoadError(Exception):
    """A file could not be shown; the message is meant for the user."""


def warm_up() -> None:
    """Import Astropy ahead of time (e.g. on a worker thread while idle)."""
    import astropy.io.fits  # noqa: F401
    import astropy.wcs  # noqa: F401


def _fits():
    from astropy.io import fits
    return fits


@dataclass(frozen=True)
class HduInfo:
    index: int
    name: str
    shape: tuple[int, ...]  # NumPy order: (..., NAXIS2, NAXIS1)

    @property
    def width(self) -> int:
        return self.shape[-1]

    @property
    def height(self) -> int:
        return self.shape[-2]

    @property
    def planes(self) -> int:
        return math.prod(self.shape[:-2])

    def label(self) -> str:
        size = " × ".join(str(n) for n in reversed(self.shape))
        return f"[{self.index}] {self.name}  {size}"


@dataclass
class Frame:
    """One displayable image.

    FITS pixels keep the file's row order: ``data[0]`` is FITS row y = 1, which
    is drawn at the bottom of the screen, as in DS9. Raster images keep Qt's
    top-left origin.
    """

    path: Path
    kind: str  # "fits" or "raster"
    width: int
    height: int
    description: str
    data: np.ndarray | None = None
    image: QImage | None = None
    header: str = ""
    unit: str = ""
    wcs: WCS | None = None
    hdus: tuple[HduInfo, ...] = ()
    hdu_index: int = 0
    plane: int = 0
    sample: np.ndarray | None = field(default=None, repr=False)  # cached by the renderer
    file_stamp: tuple[int, int] | None = None  # version of the pixels, supplied by the pipeline
    primary_header: str = ""

    @property
    def is_fits(self) -> bool:
        return self.kind == "fits"

    @property
    def hdu(self) -> HduInfo | None:
        return next((h for h in self.hdus if h.index == self.hdu_index), None)


@functools.cache
def raster_suffixes() -> tuple[str, ...]:
    return tuple("." + bytes(f).decode().lower() for f in QImageReader.supportedImageFormats())


def is_fits_name(path: Path) -> bool:
    return path.name.lower().endswith(FITS_SUFFIXES)


def is_supported(path: Path) -> bool:
    return is_fits_name(path) or path.suffix.lower() in raster_suffixes()


def natural_key(path: Path):
    # re.split with a capture group alternates text and digit runs, so the
    # items at each position always have the same type and compare cleanly.
    parts = re.split(r"(\d+)", path.name.lower())
    return [int(part) if i % 2 else part for i, part in enumerate(parts)]


def _is_file(entry: os.DirEntry) -> bool:
    try:
        return entry.is_file()  # no extra system call on Windows
    except OSError:
        return False


def list_images(directory: Path) -> list[Path]:
    try:
        with os.scandir(directory) as entries:
            paths = [Path(entry.path) for entry in entries
                     if _is_file(entry) and is_supported(Path(entry.name))]
    except OSError:
        return []
    return sorted(paths, key=natural_key)


def load(path: str | Path, hdu_index: int | None = None, plane: int = 0) -> Frame:
    path = Path(path)
    if not path.is_file():
        raise LoadError(f"找不到文件：{path}")
    if is_fits_name(path) or _looks_like_fits(path):
        return load_fits(path, hdu_index, plane)
    return load_raster(path)


def _looks_like_fits(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(9) == b"SIMPLE  ="
    except OSError:
        return False


# ---------------------------------------------------------------------- FITS

def _image_shape(hdu) -> tuple[int, ...] | None:
    fits = _fits()
    if (not isinstance(hdu, (fits.PrimaryHDU, fits.ImageHDU, fits.CompImageHDU))
            or isinstance(hdu, fits.GroupsHDU)):
        return None
    header = hdu.header
    naxis = header.get("NAXIS", 0)
    if isinstance(naxis, bool) or not isinstance(naxis, int) or naxis < 2:
        return None
    dims = [header.get(f"NAXIS{i}") for i in range(1, naxis + 1)]
    if any(isinstance(d, bool) or not isinstance(d, int) or d <= 0 for d in dims):
        return None
    return tuple(reversed(dims))


def _hdu_name(hdu, index: int) -> str:
    name = str(hdu.header.get("EXTNAME", "")).strip()
    return name or ("PRIMARY" if index == 0 else f"HDU {index}")


def _read_plane(hdu, shape: tuple[int, ...], plane: int) -> np.ndarray:
    if len(shape) == 2:
        return np.asarray(hdu.data)
    key = tuple(int(i) for i in np.unravel_index(plane, shape[:-2])) + (slice(None), slice(None))
    try:
        # ``section`` reads only the requested plane (also for tile-compressed HDUs).
        return np.asarray(hdu.section[key])
    except Exception:
        return np.asarray(hdu.data[key])


def _header_text(header: Header) -> str:
    try:
        return header.tostring(sep="\n", endcard=False, padding=False)
    except Exception:
        lines = []
        for card in header.cards:
            try:
                lines.append(card.image)
            except Exception:
                lines.append(repr(card))
        return "\n".join(lines)


def _celestial_wcs(header: Header) -> WCS | None:
    if not any(key.startswith("CTYPE") for key in header):
        return None
    from astropy.wcs import WCS
    try:
        candidate = WCS(header, naxis=2)
        candidate.wcs.set()
        return candidate if candidate.has_celestial else None
    except Exception:
        # An unreadable optional WCS must not hide valid pixels.
        return None


def load_fits(path: Path, hdu_index: int | None = None, plane: int = 0) -> Frame:
    fits = _fits()
    with warnings.catch_warnings():
        # Real-world headers trigger many harmless verification warnings.
        warnings.simplefilter("ignore")
        try:
            hdul = fits.open(path, memmap=False, lazy_load_hdus=True, ignore_missing_simple=True)
        except Exception as exc:
            raise LoadError(f"无法读取 FITS：{exc}") from exc
        with hdul:
            hdus = []
            try:
                for index, hdu in enumerate(hdul):
                    shape = _image_shape(hdu)
                    if shape is not None:
                        hdus.append(HduInfo(index, _hdu_name(hdu, index), shape))
            except Exception as exc:
                if not hdus:
                    raise LoadError(f"无法读取 FITS：{exc}") from exc
                # A damaged trailing extension still lets earlier images show.
            if not hdus:
                raise LoadError("文件中没有可显示的图像 HDU。")
            info = next((h for h in hdus if h.index == hdu_index), hdus[0])
            plane = min(max(0, int(plane)), info.planes - 1)
            hdu = hdul[info.index]
            # Copy before touching .data: Astropy rewrites BSCALE/BZERO afterwards.
            header = hdu.header.copy()
            primary_header = _header_text(hdul[0].header) if info.index else ""
            try:
                data = _read_plane(hdu, info.shape, plane)
            except Exception as exc:
                raise LoadError(f"无法解码图像数据：{exc}") from exc
    if data.shape != (info.height, info.width):
        raise LoadError("解码后的图像尺寸与头信息不一致。")
    if not (np.issubdtype(data.dtype, np.integer) or np.issubdtype(data.dtype, np.floating)):
        raise LoadError(f"不支持的像素类型：{data.dtype}")
    data = np.ascontiguousarray(data, dtype=data.dtype.newbyteorder("="))
    return Frame(
        path=path, kind="fits", width=info.width, height=info.height,
        description=str(data.dtype), data=data, header=_header_text(header),
        unit=str(header.get("BUNIT", "")).strip(), wcs=_celestial_wcs(header),
        hdus=tuple(hdus), hdu_index=info.index, plane=plane, primary_header=primary_header,
    )


# -------------------------------------------------------------------- Raster

def load_raster(path: Path) -> Frame:
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)  # honour EXIF orientation
    reader.setAllocationLimit(_RASTER_ALLOCATION_LIMIT_MB)
    image = reader.read()
    if image.isNull():
        raise LoadError(f"无法读取图像：{reader.errorString()}")
    fmt = bytes(reader.format()).decode().upper() or path.suffix.lstrip(".").upper()
    lines = [f"格式: {fmt}", f"尺寸: {image.width()} × {image.height()}", f"位深: {image.depth()} bit"]
    lines += [f"{key}: {image.text(key)}" for key in image.textKeys()]
    return Frame(
        path=path, kind="raster", width=image.width(), height=image.height(),
        description=fmt, image=image, header="\n".join(lines),
    )


# ----------------------------------------------------------- Coordinates

def _sexagesimal_ra(degrees: float) -> str:
    centiseconds = round((degrees % 360.0) / 15.0 * 360000) % (24 * 360000)
    h, rest = divmod(centiseconds, 360000)
    m, s = divmod(rest, 6000)
    return f"{h:02d}:{m:02d}:{s // 100:02d}.{s % 100:02d}"


def _sexagesimal_dec(degrees: float) -> str:
    sign = "-" if degrees < 0 else "+"
    deciseconds = round(abs(degrees) * 36000)
    d, rest = divmod(deciseconds, 36000)
    m, s = divmod(rest, 600)
    return f"{sign}{d:02d}:{m:02d}:{s // 10:02d}.{s % 10}"


def format_world(wcs: WCS | None, x0: float, y0: float) -> str:
    """Format the celestial position of a zero-based pixel position.

    The text has a fixed width for a given coordinate system, so a read-out
    does not jitter while the cursor moves.
    """
    if wcs is None:
        return ""
    try:
        world = wcs.pixel_to_world_values(x0, y0)
        lon, lat = float(world[wcs.wcs.lng]), float(world[wcs.wcs.lat])
    except Exception:
        return ""
    if not (math.isfinite(lon) and math.isfinite(lat)):
        return ""
    ctype_lon = wcs.wcs.ctype[wcs.wcs.lng].upper()
    if ctype_lon.startswith("RA"):
        return f"RA {_sexagesimal_ra(lon)}  Dec {_sexagesimal_dec(lat)}"
    lon_name = ctype_lon.split("-")[0] or "LON"
    lat_name = wcs.wcs.ctype[wcs.wcs.lat].upper().split("-")[0] or "LAT"
    return f"{lon_name} {lon:9.5f}°  {lat_name} {lat:+9.5f}°"
