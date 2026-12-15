"""Deterministic short-arc search in a common pixel grid, without SciPy."""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np


@dataclass(frozen=True)
class Options:
    sigma: float = 4.0
    minimum: int = 4
    distance: float = 6.0
    tolerance: float = 2.5
    mode: str = "auto"


@dataclass(frozen=True)
class Hit:
    frame: int
    x: float  # zero-based, in the original image
    y: float
    peak_sigma: float
    residual: float


@dataclass(frozen=True)
class Candidate:
    hits: tuple[Hit, ...]
    vx: float  # in the common grid, per second or per index
    vy: float
    distance: float
    rms: float
    fixed_rms: float | None = None  # residual about a fixed sky position, in equivalent pixels

    @property
    def speed(self):
        return math.hypot(self.vx, self.vy)

    @property
    def sky_note(self):
        if self.fixed_rms is None:
            return "缺坐标"
        return "近似固定" if self.fixed_rms <= 2.5 else "有偏移"


MAX_SOURCES = 48  # after stationary-source rejection, per frame
MAX_GAP = 2       # missed exposures between successive detections on a short arc
MAX_TRACKS = 50
MAX_SPAN = 9      # local seeds, not the length of the final arc


def stationary(xy, frames, count):
    """Repeated over a long baseline in a 2 px cell. Shift the grid to straddle cell edges."""
    blocked = np.zeros(len(xy), bool)
    for dx in (0, 1):
        for dy in (0, 1):
            grid = np.floor((xy + [dx, dy]) / 2).astype(np.int64)
            _, cell = np.unique(grid, axis=0, return_inverse=True)
            cell = cell.ravel()
            # Count distinct frames, even when a blend has several components.
            unique = np.unique(cell * count + frames)
            bins = unique // count
            visits = np.bincount(bins)
            first = np.full(len(visits), count)
            last = np.zeros(len(visits), dtype=int)
            np.minimum.at(first, bins, unique % count)
            np.maximum.at(last, bins, unique % count)
            repeated = (visits >= max(3, math.ceil(0.35 * count))) & (last - first >= 0.5 * (count - 1))
            blocked |= repeated[cell]
    return blocked


def _seeds(groups, times, xy, options, check, notes):
    """Pairs on both sides of a local segment, checked against independent interior hits.

    Using short overlapping segments lets an object enter and leave mid-sequence.
    The per-frame cap bounds the largest distance array even in a crowded field.
    """
    needed = min(5, options.minimum)
    for i, left in enumerate(groups):
        if not len(left):
            continue
        for j in range(i + needed - 1, min(len(groups), i + MAX_SPAN + 1)):
            check()
            right = groups[j]
            if not len(right):
                continue
            a, b = np.repeat(left, len(right)), np.tile(right, len(left))
            start, delta = xy[a], xy[b] - xy[a]
            votes = np.zeros(len(a), dtype=int)
            cost = np.zeros(len(a))
            for k in range(i + 1, j):
                if not len(groups[k]):
                    continue
                fraction = (times[k] - times[i]) / (times[j] - times[i])
                x, y = (start + fraction * delta).T
                cx, cy = xy[groups[k]].T
                d2 = ((x[:, None] - cx) ** 2 + (y[:, None] - cy) ** 2).min(axis=1)
                votes += d2 <= options.tolerance ** 2
                cost += np.minimum(d2, options.tolerance ** 2)
            good = np.flatnonzero(votes >= max(needed, math.ceil((j - i + 1) / 2)) - 2)
            if len(good) > MAX_SOURCES:
                notes.add("局部连线过密，仅复核每对帧得分最高的 48 组")
                good = good[np.lexsort((cost[good], -votes[good]))[:MAX_SOURCES]]
            for n in good:
                yield int(a[n]), int(b[n])


def _long_seeds(groups, times, xy, options, check, notes):
    """Give slow movers a longer time baseline than the centroid jitter.

    Thin the seed list only. Nearest-point checks and refits still use all frames.
    Choose a populated frame from each block so regular dropouts do not erase a track.
    """
    if len(groups) < 20:
        return
    for step in sorted({4, max(4, len(groups) // 12)}):
        sample = []
        for i in range(0, len(groups), step):
            block = range(i, min(i + step, len(groups)))
            sample.append(max(block, key=lambda k: (len(groups[k]), -abs(k - i - step // 2))))
        yield from _seeds([groups[k] for k in sample], times[sample], xy, options, check, notes)


def _segment(indices, frame, center, gap):
    """Keep the continuous group at the seed."""
    gaps = np.flatnonzero(np.diff(frame[indices]) > gap + 1) + 1
    if len(gaps):
        for part in np.split(indices, gaps):
            if frame[part[0]] <= center <= frame[part[-1]]:
                return part
        return indices[:0]
    return indices


def _fit(indices, xy, t, fit_track):
    coords = xy[indices]
    return fit_track(t[indices], coords[:, 0], coords[:, 1], 1)


def _residuals(fit, xy, t):
    vx, vy = fit.rate(fit.t0)
    x, y = fit.at(fit.t0)
    return np.hypot(xy[:, 0] - x - vx * (t - fit.t0), xy[:, 1] - y - vy * (t - fit.t0))


def _grow(a, b, xy, frame, times, t, options, fit_track, gap):
    """Alternate nearest detection per epoch and least squares. Never insert predictions."""
    keep = np.array([a, b])
    center = (frame[a] + frame[b]) / 2
    for _ in range(6):
        fit = _fit(keep, xy, t, fit_track)
        if fit is None:
            return None
        residual = _residuals(fit, xy, t)
        close = np.flatnonzero(residual <= options.tolerance)
        if len(close) < 3:
            return None
        best = np.full(len(times), np.inf)
        np.minimum.at(best, frame[close], residual[close])
        nearest = close[residual[close] == best[frame[close]]]
        # Detections are time-ordered. Break an exact tie by brightness.
        indices = nearest[np.r_[True, np.diff(frame[nearest]) != 0]]
        indices = _segment(indices, frame, center, gap)
        if len(indices) < 3:
            return None
        if np.array_equal(keep, indices):
            break
        keep = indices
    return keep if len(keep) >= options.minimum else None


def _finish(indices, xy, raw, frame, t, options, fit_track):
    if len(indices) < options.minimum:
        return None
    # Refit after removing positions already claimed by a stronger track.
    span = frame[indices[-1]] - frame[indices[0]] + 1
    gap = np.diff(frame[indices]).max() - 1
    dense = len(indices) * 2 >= span and gap <= MAX_GAP
    sparse = len(indices) >= 10 and len(indices) * 5 >= span and gap <= min(30, span // 8)
    if not (dense or sparse):
        return None
    fit = _fit(indices, xy, t, fit_track)
    if fit is None:
        return None
    residuals = _residuals(fit, xy[indices], t[indices])
    vx, vy = fit.rate(fit.t0)
    distance = float(math.hypot(vx, vy) * (t[indices[-1]] - t[indices[0]]))
    if (not math.isfinite(distance) or distance < options.distance
            or not np.all(residuals <= options.tolerance)):
        return None
    hits = tuple(Hit(int(frame[k]), *map(float, raw[k]), float(r)) for k, r in zip(indices, residuals))
    return Candidate(hits, vx, vy, distance, float(np.sqrt(np.mean(residuals ** 2))))


def link(catalogs, times, options, fit_track, check, progress, notes):
    """Each catalog row is (x, y, peak/rms, common_x, common_y), brightest first."""
    count = len(catalogs)
    frame = np.repeat(np.arange(count), [len(c) for c in catalogs])
    if not len(frame):
        return [], 0
    sources = np.concatenate(catalogs)
    blocked = stationary(sources[:, 3:], frame, count)
    groups = []
    offset = 0
    for chunk in np.split(~blocked, np.cumsum([len(c) for c in catalogs[:-1]])):
        group = np.flatnonzero(chunk)
        if len(group) > MAX_SOURCES:
            notes.add(f"有帧剩余源过多，每帧仅关联最亮的 {MAX_SOURCES} 个")
        groups.append(group[:MAX_SOURCES] + offset)
        offset += len(chunk)
    if sum(bool(len(g)) for g in groups) < options.minimum:
        return [], int(blocked.sum())
    selected = np.concatenate(groups)
    frame, sources = frame[selected], sources[selected]
    groups = np.split(np.arange(len(frame)), np.cumsum([len(g) for g in groups[:-1]]))
    xy, raw = sources[:, 3:], sources[:, :3]
    times = np.array(times, dtype=np.float64)
    times -= times[0]
    t = times[frame]
    tested, proposals = set(), {}
    last = -1

    def seeds():
        for a, b in _long_seeds(groups, times, xy, options, check, notes):
            yield a, b, min(30, count // 8)
        for a, b in _seeds(groups, times, xy, options, check, notes):
            yield a, b, MAX_GAP

    for a, b, gap in seeds():
        check()
        if frame[a] != last:
            last = int(frame[a])
            progress(f"关联轨迹  ·  {last + 1} / {count}")
        if (a, b) in tested:
            continue
        indices = _grow(a, b, xy, frame, times, t, options, fit_track, gap)
        if indices is None:
            continue
        candidate = _finish(indices, xy, raw, frame, t, options, fit_track)
        if candidate is None:
            continue
        proposals[tuple(indices)] = candidate
        for n, k in enumerate(indices):
            for l in indices[n + 1:n + 1 + MAX_SPAN]:
                tested.add((k, l))
        if len(proposals) >= 1500:
            notes.add("候选过多，已停止新增搜索，请提高阈值或缩短范围")
            break

    def priority(pair):
        track = pair[1]
        return -len(track.hits), track.rms, -track.distance

    claimed, shared, chosen = set(), set(), []
    for ids, track in sorted(proposals.items(), key=priority):
        overlap = claimed.intersection(ids)
        if overlap:
            ids = tuple(k for k in ids if k not in claimed)
            track = _finish(np.asarray(ids, dtype=int), xy, raw, frame, t, options, fit_track)
            if track is None:
                continue
        if len(chosen) == MAX_TRACKS:
            notes.add(f"只显示排名前 {MAX_TRACKS} 的候选")
            break
        shared.update(overlap)
        claimed.update(ids)
        chosen.append((ids, track))
    tracks = []
    for ids, track in chosen:
        if shared.intersection(ids):
            # Once both independent arcs are established, a blended centroid belongs to neither.
            keep = np.asarray([k for k in ids if k not in shared], dtype=int)
            track = _finish(keep, xy, raw, frame, t, options, fit_track)
        if track is not None:
            tracks.append(track)
    tracks.sort(key=lambda c: (-len(c.hits), c.rms, -c.distance))
    return tracks, int(blocked.sum())
