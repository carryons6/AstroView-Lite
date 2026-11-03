"""Map scientific pixels to 8-bit display values. Source pixels are never modified."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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

LUT_SIZE = 65536
SAMPLE_SIZE = 200_000
_CHUNK_PIXELS = 1 << 20
_THREADS = min(8, os.cpu_count() or 1)


def sample_pixels(data: np.ndarray, size: int = SAMPLE_SIZE) -> np.ndarray:
    """Return a reproducible random sample of the finite pixels as float64."""
    flat = data.reshape(-1)
    if flat.size > size:
        index = np.sort(np.random.default_rng(0).integers(0, flat.size, size))
        values = flat[index].astype(np.float64)
        values = values[np.isfinite(values)]
        if values.size:
            return values
        # Mostly-blank images can hide all valid pixels from a sparse sample.
    values = flat.astype(np.float64)
    return values[np.isfinite(values)]


def finite_minmax(data: np.ndarray) -> tuple[float, float] | None:
    if np.issubdtype(data.dtype, np.integer):
        return float(data.min()), float(data.max())
    low, high = math.inf, -math.inf
    flat = data.reshape(-1)
    for start in range(0, flat.size, _CHUNK_PIXELS):
        block = flat[start:start + _CHUNK_PIXELS]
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


def display_limits(data: np.ndarray, sample: np.ndarray, interval: str) -> tuple[float, float]:
    if interval == "minmax":
        limits = finite_minmax(data)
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


def render(data: np.ndarray, limits: tuple[float, float], lut: np.ndarray) -> np.ndarray:
    """Map ``data`` through ``limits`` and ``lut`` to a new contiguous uint8 array.

    Work proceeds in row blocks so temporary float buffers stay small even for
    very large images. NaN pixels take the lowest display value.
    """
    height, width = data.shape
    output = np.empty((height, width), dtype=np.uint8)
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
        block = data[start:start + rows].astype(work)
        with np.errstate(all="ignore"):
            block *= work(gain)
            block += work(bias)
            np.clip(block, 0.0, top, out=block)
        if is_float:
            np.nan_to_num(block, copy=False, nan=0.0)
        np.take(lut, block.astype(np.uint16), out=output[start:start + rows])

    starts = range(0, height, rows)
    if len(starts) > 1 and _THREADS > 1:
        # NumPy releases the GIL here; blocks write disjoint output rows.
        with ThreadPoolExecutor(max_workers=min(_THREADS, len(starts))) as pool:
            list(pool.map(convert, starts))
    else:
        for start in starts:
            convert(start)
    return output
