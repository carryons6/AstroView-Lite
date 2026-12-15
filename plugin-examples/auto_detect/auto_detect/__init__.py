"""Blind discovery of point-like moving sources for AstroView Lite."""
from __future__ import annotations

import csv
import io
import math

from .scan import validate


def csv_text(result, model):
    """Only observed centroids, including the raw FITS position before registration."""
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(["候选", "命中帧数", "文件序号", "文件路径", "HDU", "平面", "FITS_X", "FITS_Y",
                     "帧头时刻", "时刻来源", "RA_ICRS_deg", "Dec_ICRS_deg", "峰值除背景RMS", "残差_px",
                     "搜索坐标", "位移_px", "速度单位", "速度", "VX", "VY", "轨迹RMS_px", "阈值_sigma",
                     "最低帧数", "最小位移_px", "容差_px", "天球坐标来源", "天球复核", "固定天球位置RMS_px", "备注"])
    opt = result.options
    for n, track in enumerate(result.tracks, 1):
        for hit in track.hits:
            f = result.frames[hit.frame]
            clock = f.clock
            when = model.format_clock(clock.t, clock.absolute, full=True) if clock.t is not None else ""
            sky = model.pixel_to_sky(f.wcs, hit.x, hit.y) if f.wcs is not None else None
            ra, dec = (f"{v:.9f}" for v in sky) if sky else ("", "")
            source = "地平式指向" if getattr(f.wcs, "altaz", None) else ("WCS" if sky else "")
            writer.writerow([f"C{n:02}", len(track.hits), f.index + 1, str(f.path), result.hdu, result.plane + 1,
                             f"{hit.x + 1:.4f}", f"{hit.y + 1:.4f}", when, clock.source, ra, dec,
                             f"{hit.peak_sigma:.3f}", f"{hit.residual:.4f}", result.method, f"{track.distance:.4f}",
                             result.unit, f"{track.speed:.6f}", f"{track.vx:.6f}", f"{track.vy:.6f}",
                             f"{track.rms:.4f}", opt.sigma, opt.minimum, opt.distance, opt.tolerance,
                             source, track.sky_note, "" if track.fixed_rms is None else f"{track.fixed_rms:.4f}",
                             "；".join(result.notes)])
    return out.getvalue()


def add_candidate(result, track, model, single, multi):
    """Transfer real positions only, leaving existing targets, measurements and global fit settings intact."""
    validate(result.frames, model)
    if not multi.alive():
        raise ValueError("多目标插件未启用")
    positions = {}
    existing = [t.positions for t in multi.targets]
    if not multi.on:
        existing.append(single.positions)
    paths = [result.frames[h.frame].path for h in track.hits]
    single.headers.prefetch(paths, result.hdu)
    for hit in track.hits:
        f = result.frames[hit.frame]
        for group in existing:
            old = group.get(f.path)
            if old is not None and (old.hdu, old.plane) == (result.hdu, result.plane):
                if math.hypot(old.x - hit.x, old.y - hit.y) < 1.5:
                    break
        else:
            p = model.Position(f.path, hit.x, hit.y, "auto", hdu=result.hdu, plane=result.plane, file_stamp=f.stamp)
            # Difference-image peaks are not aperture photometry on the original image.
            positions[f.path] = model.set_world(p, single.headers.wcs(f.path, result.hdu))
    if len(positions) < result.options.minimum:
        raise ValueError("与已有轨迹重合，剩余独立位置不足，未加入")
    if single.settings["coords"] == "sky" and sum(p.lon is not None for p in positions.values()) < 2:
        raise ValueError("天球坐标不足，请先在移动目标面板切换到像素坐标")
    force_index = not result.seconds and single.settings["time_mode"] != "index"
    settings = {**single.settings, "model": "linear"}
    if force_index:
        settings["time_mode"] = "index"
    clocks = {f.path: f.clock for f in result.frames}
    solution = model.solve(positions, single.context.files().paths, clocks.get, settings)
    if not solution.ok:
        raise ValueError(f"候选无法拟合，未加入：{solution.reason}")
    validate(result.frames, model)
    if not multi.on and not single.set_multi(True):
        raise ValueError("无法切换到多目标模式")
    target = multi.new_target()
    target.model = "linear"
    target.force_index = force_index
    target.positions.update(positions)
    multi.refresh()
    return target


class Detector:
    def __init__(self, context):
        self.context = context
        self.model = context.service("moving_target_model")
        self.single = context.service("moving_target")
        self.multi = context.service("multi_target")
        self.sep = context.service("sep")
        self.panel = None
        if not hasattr(self.model, "discard_replaced") or not hasattr(self.single, "pointing_rules_changed"):
            raise RuntimeError("需要移动目标插件 1.5.4 或更新")
        self.action = context.add_action("自动检测移动目标…", self.open_panel, shortcut="Ctrl+M",
                                         tip="扫描 FITS 序列，无需预先标点即可搜索移动轨迹", name="scan",
                                         needs_image=True)
        context.on_frame_changed(self.changed)
        context.on_files_changed(self.changed)
        self.single.time_rules_changed.connect(self.rules_changed)
        self.single.pointing_rules_changed.connect(self.rules_changed)
        context.on_disable(self.disable)

    def disable(self):
        self.single.time_rules_changed.disconnect(self.rules_changed)
        self.single.pointing_rules_changed.disconnect(self.rules_changed)
        if self.panel is not None:
            self.panel.reset("插件已停用")
            self.panel.close()

    def changed(self):
        if self.panel is not None:
            self.panel.sync()

    def rules_changed(self):
        if self.panel is not None:
            self.panel.reset("曝光时间或指向标定已改变，请重新检测")

    def open_panel(self):
        from .panel import Panel
        if self.panel is None:
            self.panel = Panel(self)
        self.panel.show()
        self.panel.sync()
        self.panel.raise_()
        self.panel.activateWindow()


def register(context):
    from astroview_lite.plugin_api import FrameView
    if not hasattr(context, "on_disable") or not hasattr(FrameView, "file_stamp"):
        raise RuntimeError("自动检测需要 AstroView Lite 0.3.9 或更新")
    context.provide("auto_detect", Detector(context))
