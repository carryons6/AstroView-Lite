"""Map scientific pixels to 8-bit display values. Source pixels are never modified."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import CancelledError, ThreadPoolExecutor
import math
import os

import numpy as np

# key -> label shown in the UI
STRETCHES = {
    "linear": "线性",
    "sqrt": "平方根",
    "log": "对数",
    "asinh": "Asinh",
    "histeq": "直方图均衡",
}
INTERVALS = {
    "zscale": "ZScale",
    "minmax": "最小–最大",
    "99.5": "99.5%",
    "99": "99%",
    "98": "98%",
    "95": "95%",
}

DEFAULT_CONTRAST = 1.0
DEFAULT_BIAS = 0.5

LUT_SIZE = 65536
SAMPLE_SIZE = 200_000
_CHUNK_PIXELS = 1 << 20
_THREADS = min(8, os.cpu_count() or 1)


def check_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise CancelledError


def _blocks(data: np.ndarray, cancelled: Callable[[], bool] | None):
    # reshape(-1) can silently allocate an entire image for a transposed or
    # reversed plane. nditer presents bounded blocks in logical row order.
    for block in np.nditer(data, flags=["external_loop", "buffered", "zerosize_ok"],
                           order="C", buffersize=_CHUNK_PIXELS):
        check_cancelled(cancelled)
        yield block


def sample_pixels(data: np.ndarray, size: int = SAMPLE_SIZE, *,
                  cancelled: Callable[[], bool] | None = None) -> np.ndarray:
    """Return a reproducible random sample of the finite pixels as float64."""
    check_cancelled(cancelled)
    if size < 1:
        raise ValueError("sample size must be positive")
    if data.size <= size:
        return data[np.isfinite(data)].astype(np.float64)
    index = np.sort(np.random.default_rng(0).integers(0, data.size, size))
    values = (data.reshape(-1)[index] if data.flags.c_contiguous
              else data[np.unravel_index(index, data.shape)])
    finite = values[np.isfinite(values)]
    if finite.size:
        return finite.astype(np.float64)

    # Mostly blank images can hide every finite pixel from the random draw.
    # Keep up to size values while counting, then only if necessary revisit
    # the blocks to distribute that budget across the whole finite population.
    sample = np.empty(size, dtype=np.float64)
    found = 0
    for block in _blocks(data, cancelled):
        finite = block[np.isfinite(block)]
        if found < size:
            count = min(finite.size, size - found)
            sample[found:found + count] = finite[:count]
        found += finite.size
    if found <= size:
        return sample if found == size else sample[:found].copy()

    ranks = np.linspace(0, found - 1, num=size, dtype=np.intp)
    found = written = 0
    for block in _blocks(data, cancelled):
        finite = block[np.isfinite(block)]
        stop = ranks.searchsorted(found + finite.size)
        sample[written:stop] = finite[ranks[written:stop] - found]
        found += finite.size
        written = stop
    return sample


def finite_minmax(data: np.ndarray, *,
                  cancelled: Callable[[], bool] | None = None) -> tuple[float, float] | None:
    integer = np.issubdtype(data.dtype, np.integer)
    low, high = math.inf, -math.inf
    for block in _blocks(data, cancelled):
        if not integer:
            block = block[np.isfinite(block)]
        if block.size:
            low = min(low, float(block.min()))
            high = max(high, float(block.max()))
    return None if low == math.inf else (low, high)


def zscale(values: np.ndarray, n_samples: int = 1000, contrast: float = 0.25,
           max_reject: float = 0.5, min_pixels: int = 5, krej: float = 2.5,
           max_iterations: int = 5) -> tuple[float, float]:
    """IRAF ZScale limits for an array of finite values."""
    stride = max(1, values.size // n_samples)
    samples = np.sort(values[::stride][:n_samples])
    npix = samples.size
    if npix == 0:
        return 0.0, 1.0
    vmin, vmax = float(samples[0]), float(samples[-1])
    min_good = max(min_pixels, int(npix * max_reject))
    x = np.arange(npix)
    bad = np.zeros(npix, dtype=bool)
    kernel = np.ones(max(1, int(npix * 0.01)), dtype=np.int8)
    good, last_good, slope = npix, npix + 1, None
    for _ in range(max_iterations):
        if good >= last_good or good < min_good:
            break
        slope, intercept = np.polyfit(x, samples, 1, w=(~bad).astype(float))
        residual = samples - (slope * x + intercept)
        threshold = krej * residual[~bad].std()
        bad |= np.abs(residual) > threshold
        bad = np.convolve(bad.astype(np.int8), kernel, mode="same") > 0
        last_good, good = good, int(np.count_nonzero(~bad))
    if slope is not None and good >= min_good:
        slope /= contrast
        center = (npix - 1) // 2
        median = float(np.median(samples))
        vmin = max(vmin, median - (center - 1) * slope)
        vmax = min(vmax, median + (npix - center) * slope)
    return vmin, vmax


def display_limits(data: np.ndarray, sample: np.ndarray, interval: str, *,
                   cancelled: Callable[[], bool] | None = None) -> tuple[float, float]:
    if interval == "minmax":
        limits = finite_minmax(data, cancelled=cancelled)
        low, high = limits if limits else (0.0, 1.0)
    elif sample.size == 0:
        low, high = 0.0, 1.0
    elif interval == "zscale":
        low, high = zscale(sample)
    else:
        clip = (100.0 - float(interval)) / 2.0
        low, high = (float(v) for v in np.percentile(sample, (clip, 100.0 - clip)))
    if not (math.isfinite(low) and math.isfinite(high)):
        return 0.0, 1.0
    if high <= low:
        # Constant image: put the single value at the dark end.
        high = low + max(1.0, abs(low) * 1e-6)
    return float(low), float(high)


def build_lut(stretch: str, invert: bool = False, sample: np.ndarray | None = None,
              limits: tuple[float, float] | None = None) -> np.ndarray:
    """Return a LUT_SIZE-entry uint8 table indexed by the normalized pixel value."""
    t = np.linspace(0.0, 1.0, LUT_SIZE)
    if stretch == "sqrt":
        y = np.sqrt(t)
    elif stretch == "log":
        y = np.log1p(1000.0 * t) / math.log1p(1000.0)
    elif stretch == "asinh":
        y = np.arcsinh(10.0 * t) / math.asinh(10.0)
    elif stretch == "histeq" and sample is not None and sample.size and limits is not None:
        low, high = limits
        normalized = np.clip((sample - low) / (high - low), 0.0, 1.0)
        counts, edges = np.histogram(normalized, bins=1024, range=(0.0, 1.0))
        cdf = np.concatenate(([0.0], np.cumsum(counts) / max(1, counts.sum())))
        y = np.interp(t, edges, cdf)
    else:
        y = t
    if invert:
        y = 1.0 - y
    return np.rint(np.clip(y, 0.0, 1.0) * 255.0).astype(np.uint8)


def color_table(contrast: float = DEFAULT_CONTRAST, bias: float = DEFAULT_BIAS) -> list[int]:
    """256 grey QRgb entries applying DS9-style contrast and bias to 8-bit display values.

    A display value v in [0, 1] is shown as (v - bias) * contrast + 0.5, so a
    lower bias brightens and a higher contrast steepens. The defaults are the
    identity. Swapping a colour table is instant, unlike re-rendering pixels.
    """
    v = np.arange(256) / 255.0
    grey = np.rint(np.clip((v - bias) * contrast + 0.5, 0.0, 1.0) * 255.0).astype(np.uint32)
    return (0xFF000000 | (grey << 16) | (grey << 8) | grey).tolist()


def render(data: np.ndarray, limits: tuple[float, float], lut: np.ndarray, *,
           out: np.ndarray | None = None, cancelled: Callable[[], bool] | None = None) -> np.ndarray:
    """Map pixels to a uint8 array, optionally writing into caller-owned rows.

    Work proceeds in row blocks so temporary float buffers stay small even for
    very large images. NaN pixels take the lowest display value.
    """
    height, width = data.shape
    check_cancelled(cancelled)
    output = out if out is not None else np.empty((height, width), dtype=np.uint8)
    if output.shape != data.shape or output.dtype != np.uint8:
        raise ValueError("render output must be uint8 and match the input shape")
    low, high = limits
    top = LUT_SIZE - 1
    # Work relative to a common scale so ranges near the float64 limits cannot
    # overflow: index = x * gain + bias, with x outside the range clipped later.
    scale = max(abs(low), abs(high), 1.0)
    span = high / scale - low / scale
    if not span > 0:
        output.fill(lut[0])
        return output
    gain = top / span / scale
    bias = 0.5 - (low / scale) * (top / span)
    # float32 is ample for an 8-bit display unless the range is a tiny
    # fraction of the values (e.g. a narrow window on a large offset).
    small = data.dtype.itemsize <= 4 and scale / (high - low) < 1e4
    work = np.float32 if small else np.float64
    is_float = np.issubdtype(data.dtype, np.floating)
    rows = max(1, _CHUNK_PIXELS // max(1, width))

    def convert(start: int) -> None:
        check_cancelled(cancelled)
        block = data[start:start + rows].astype(work)
        with np.errstate(all="ignore"):
            block *= work(gain)
            block += work(bias)
            np.clip(block, 0.0, top, out=block)
        if is_float:
            np.nan_to_num(block, copy=False, nan=0.0)
        output[start:start + rows] = lut[block.astype(np.uint16)]

    starts = range(0, height, rows)
    if len(starts) > 1 and _THREADS > 1:
        # NumPy releases the GIL here; blocks write disjoint output rows.
        with ThreadPoolExecutor(max_workers=min(_THREADS, len(starts))) as pool:
            list(pool.map(convert, starts))
    else:
        for start in starts:
            convert(start)
    return output
