"""Read-only FITS sequence scan. No Qt or viewer state is accessed by the worker."""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from pathlib import Path

import numpy as np

from .linking import Candidate, Options, link

REFERENCE_BYTES = 192 * 1024 ** 2
MAX_CATALOG = 1500
MODES = {"auto": "自动配准", "diff": "像素 · 中值差分", "pixel": "像素 · 原图"}


@dataclass(frozen=True)
class Exposure:
    path: Path
    index: int  # index in viewer, including skipped frames
    stamp: tuple[int, int]
    clock: object
    wcs: object
    cards: object


@dataclass(frozen=True)
class Result:
    frames: list[Exposure]
    hdu: int
    plane: int
    options: Options
    method: str
    seconds: bool
    tracks: list[Candidate]
    sources: int
    stationary: int
    notes: tuple[str, ...]

    @property
    def unit(self):
        return "px/s" if self.seconds else "px/帧"


class Cancelled(Exception):
    pass


def validate(frames, model):
    for f in frames:
        if model.file_stamp(f.path) != f.stamp:
            raise ValueError(f"{f.path.name} 已更改或移走，请重新检测")


def _metadata(selected, hdu, plane, shape, model, settings, check, progress, notes):
    cache = model.HeaderCache()
    frames, skipped = [], []
    seen = set()
    for n, (i, path) in enumerate(selected):
        check()
        progress(f"读取帧头  ·  {n + 1} / {len(selected)}")
        stamp = model.file_stamp(path)
        if path in seen or stamp is None or cache.shape(path, hdu) != shape:
            skipped.append(path)
            continue
        seen.add(path)
        cards = cache.cards(path, hdu)
        header = cards.image
        planes = math.prod(header.get(f"NAXIS{k}", 0) for k in range(3, header["NAXIS"] + 1))
        if not 0 <= plane < planes:
            skipped.append(path)
            continue
        clock = model.frame_time(cards, settings)
        frames.append(Exposure(path, i, stamp, clock, cache.wcs(path, hdu), cards))
    if skipped:
        notes.add(f"跳过 {len(skipped)} 帧（重复、不可读、尺寸或 HDU/平面不符），首个为 {skipped[0].name}")
    seconds = settings["time_mode"] != "index"
    if seconds:
        times = {f.clock.t for f in frames if f.clock.t is not None and math.isfinite(f.clock.t)}
        if len(times) < len(frames) or len({f.clock.absolute for f in frames}) > 1:
            notes.add("时刻缺失、重复或基准不一致，整段按文件序号等间隔计算")
            seconds = False
        else:
            frames.sort(key=lambda f: f.clock.t)
            if any(not f.clock.mid for f in frames):
                notes.add("部分帧缺少曝光时长，未全部换算到曝光中点")
    return frames, seconds


def sky_review(result, model, pointing):
    """Independent check of the fixed-star hypothesis. Never reject a candidate on pointing alone.

    Called on the GUI thread: the optional altaz_radec service reads live settings.
    Pass the already-read headers for only the frames contributing measurements.
    """
    frames = list(result.frames)
    used = {hit.frame for track in result.tracks for hit in track.hits}
    missing = sorted(i for i in used if frames[i].wcs is None)
    if missing and pointing is not None:
        directions = pointing.wcs_many([frames[i].cards for i in missing])
        for i, wcs in zip(missing, directions):
            frames[i] = replace(frames[i], wcs=wcs)

    def fixed_rms(track):
        positions, scales = [], []
        for hit in track.hits:
            wcs = frames[hit.frame].wcs
            if wcs is None:
                return None
            pos = model.pixel_to_sky(wcs, hit.x, hit.y)
            scale = model.pixel_scale(wcs)
            if pos is None or scale is None:
                return None
            positions.append(pos)
            scales.append(scale)
        origin = positions[len(positions) // 2]
        points = np.array([model.to_plane(*p, *origin) for p in positions])
        offsets = (points - points.mean(axis=0)) / np.asarray(scales)[:, None]
        rms = float(np.sqrt(np.mean(np.sum(offsets ** 2, axis=1))))
        return rms if math.isfinite(rms) else None

    tracks = [replace(c, fixed_rms=fixed_rms(c)) for c in result.tracks]
    tracks.sort(key=lambda c: c.sky_note == "近似固定")
    return replace(result, frames=frames, tracks=tracks)


def _pixels(model, f, hdu, plane):
    validate((f,), model)
    try:
        data, _ = model.read_plane(f.path, hdu, plane)
    except Exception as exc:
        raise ValueError(f"无法读取 {f.path.name} · {exc}") from exc
    validate((f,), model)
    # Subtract the pedestal before casting. A large FITS BZERO can otherwise swallow faint signals.
    sample = data.ravel()[::max(1, data.size // 100000)]
    valid = sample[np.isfinite(sample)]
    if len(valid):
        data -= np.median(valid)
    return np.ascontiguousarray(data, dtype=np.float32)


def _reference(frames, shape, read, check, progress):
    # Bound the reference stack independently of sequence length. Median operates in place.
    count = min(len(frames), 15, REFERENCE_BYTES // (4 * math.prod(shape)))
    if count < 3:
        return None
    stack = np.empty((count, *shape), dtype=np.float32)
    for k, i in enumerate(np.linspace(0, len(frames) - 1, count, dtype=int)):
        check()
        progress(f"估计固定背景  ·  {k + 1} / {count}")
        stack[k] = read(frames[i])
        stack[k][~np.isfinite(stack[k])] = 0
    check()
    return np.median(stack, axis=0, overwrite_input=True)


def extract(sep, data, sigma, notes):
    """SEP barycentres on a locally background-subtracted image. Return peak / background RMS."""
    mask = ~np.isfinite(data)
    mask[[0, -1], :] = True
    mask[:, [0, -1]] = True
    if mask.all():
        return np.empty((0, 3))
    data[mask] = 0
    bg = sep.Background(data, mask=mask, bw=32, bh=32)
    bg.subfrom(data)
    data[mask] = 0
    rms = float(bg.globalrms)
    if not math.isfinite(rms) or rms <= 0:
        return np.empty((0, 3))
    s = sep.extract(data, sigma, err=rms, mask=mask, minarea=4)
    # SEP's convolution can turn a single hot pixel into a nine-pixel footprint.
    # Require signal in the unfiltered image too, before any sky registration.
    keep = ((s["tnpix"] >= 2) & (s["flux"] >= 1.5 * s["peak"])
            & (s["flag"] < 2) & (s["b"] >= 0.4) & (s["a"] <= 12) & (s["a"] <= 5 * s["b"])
            & (s["peak"] > 0) & (s["x"] >= 1) & (s["x"] <= data.shape[1] - 2)
            & (s["y"] >= 1) & (s["y"] <= data.shape[0] - 2))
    catalog = np.column_stack((s["x"], s["y"], s["peak"] / rms))[keep]
    catalog = catalog[np.isfinite(catalog).all(axis=1)]
    if len(catalog) > MAX_CATALOG:
        notes.add(f"密集星场，每帧仅保留峰值最高的 {MAX_CATALOG} 个源")
    return catalog[np.argsort(-catalog[:, 2], kind="stable")[:MAX_CATALOG]]


def translation(reference, catalog):
    """Estimate the dominant shift by a vote and one-to-one matching of bright sources."""
    a, b = reference[:60, :2], catalog[:60, :2]
    if min(len(a), len(b)) < 5:
        return None
    delta = a[:, None, :] - b
    bins, votes = np.unique(np.rint(delta.reshape(-1, 2) / 2), axis=0, return_counts=True)
    for offset in 2 * bins[np.argsort(-votes)[:4]]:
        for radius in (2.1, 1.2):
            d2 = ((delta - offset) ** 2).sum(axis=2)
            j = d2.argmin(axis=1)
            i = np.arange(len(a))
            matched = (d2[i, j] <= radius ** 2) & (d2.argmin(axis=0)[j] == i)
            if matched.sum() < max(5, 0.25 * min(len(a), len(b))):
                break
            offset = np.median(delta[i[matched], j[matched]], axis=0)
        else:
            return offset
    return None


def _catalogs(frames, shape, read, sep, options, check, progress, notes):
    def sources(n, ref=None):
        check()
        f = frames[n]
        progress(f"提取光源  ·  {n + 1} / {len(frames)}")
        pixels = read(f)
        if ref is not None:
            pixels -= ref
        try:
            return extract(sep, pixels, options.sigma, notes)
        except (ValueError, RuntimeError, OverflowError) as exc:
            raise ValueError(f"{f.path.name} · SEP 提取失败 · {exc}") from exc

    if options.mode == "auto":
        if all(f.wcs is not None for f in frames):
            catalogs = []
            for i, f in enumerate(frames):
                s = sources(i)
                if len(s):
                    try:
                        sky = f.wcs.pixel_to_world(s[:, 0], s[:, 1]).icrs
                        x, y = frames[0].wcs.world_to_pixel(sky)
                        registered = np.column_stack((s, x, y))
                        if not np.isfinite(registered).all():
                            raise ValueError("投影超出有效区域")
                    except Exception as exc:
                        raise ValueError(f"{f.path.name} 的 WCS 投影失败，可手动选择像素模式 · {exc}") from exc
                else:
                    registered = np.empty((0, 5))
                catalogs.append(registered)
            return catalogs, "天球 WCS → 首帧像素"
        first = sources(0)
        if len(first) >= 5:
            catalogs = [np.column_stack((first, first[:, :2]))]
            for i in range(1, len(frames)):
                s = sources(i)
                shift = translation(first, s)
                if shift is None:
                    break
                catalogs.append(np.column_stack((s, s[:, :2] + shift)))
            else:
                return catalogs, "星场平移 → 首帧像素"
        notes.add("原生 WCS 或匹配星数不足，按探测器像素搜索，注意星场漂移。")

    reference = None
    if options.mode != "pixel":
        reference = _reference(frames, shape, read, check, progress)
        if reference is None:
            if options.mode == "diff":
                raise ValueError("三帧参考图超过 192 MiB，请选择像素原图")
            notes.add("参考图超过 192 MiB，使用像素原图")
    catalogs = []
    for i in range(len(frames)):
        s = sources(i, reference)
        catalogs.append(np.column_stack((s, s[:, :2])))
    return catalogs, MODES["diff" if reference is not None else "pixel"]


def scan(selected, hdu, plane, shape, model, sep, settings, options, cancelled=lambda: False, progress=lambda s: None):
    """Scan (original list index, Path) pairs. Publish only a complete, version-checked result."""
    def check():
        if cancelled():
            raise Cancelled()

    def read(frame):
        return _pixels(model, frame, hdu, plane)

    check()
    if (options.mode not in MODES or options.minimum < 3 or not 0 < options.sigma <= 100
            or not 0 < options.tolerance <= 20 or not options.distance > 0):
        raise ValueError("请检查搜索参数")
    notes = set()
    frames, seconds = _metadata(selected, hdu, plane, shape, model, settings, check, progress, notes)
    if len(frames) < options.minimum:
        raise ValueError(f"选定 HDU、平面和尺寸只有 {len(frames)} 帧可用，至少需要 {options.minimum} 帧")
    catalogs, method = _catalogs(frames, shape, read, sep, options, check, progress, notes)
    check()
    progress("排除静止源并关联轨迹")
    times = [f.clock.t if seconds else f.index for f in frames]
    tracks, rejected = link(catalogs, times, options, model.fit_track, check, progress, notes)
    check()
    validate(frames, model)
    return Result(frames, hdu, plane, options, method, seconds, tracks, sum(map(len, catalogs)),
                  rejected, tuple(sorted(notes)))
