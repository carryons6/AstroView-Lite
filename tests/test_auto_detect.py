"""Blind discovery, registration and the boundary with the existing track editor."""
import csv
import io
import math
from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest
from unittest import mock

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS

from helpers import application, wait_for, wait_until
from astroview_lite.plugins import PluginHost
from astroview_lite.window import MainWindow

application()
from PySide6.QtCore import QSettings  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[1] / "plugin-examples"
if not (EXAMPLES / "auto_detect").exists():
    raise unittest.SkipTest("auto_detect is optional")
try:
    import sep
except ImportError:
    raise unittest.SkipTest("SEP is optional")

from test_multi_target import write_sequence  # noqa: E402

SHAPE = (110, 160)
YY, XX = np.mgrid[:SHAPE[0], :SHAPE[1]]


def stars(points, seed):
    data = np.random.default_rng(seed).normal(100, 1.5, SHAPE)
    for x, y in points:
        data += 140 * np.exp(-((XX - x)**2 + (YY - y)**2) / 4)
    data[0] = np.nan
    data[21, 53] = np.inf
    data[3, 7] = 65000
    return data.astype("f4")


def sequence(folder, *, shift=False, wcs=False, mover=True, times=(0, 1, 2, 3, 4, 5, 6, 7)):
    paths = []
    for i, t in enumerate(times):
        dx, dy = (2 * t, -t) if shift else (0, 0)
        points = [(14, 20), (32, 37), (65, 22), (100, 28), (95, 80), (26, 91), (55, 95)]
        if mover:
            points.append((22 + 4 * t, 64 - 0.5 * t))
        data = stars([(x + dx, y + dy) for x, y in points], i)
        header = fits.Header()
        if wcs:
            sky = WCS(naxis=2)
            sky.wcs.ctype = ["RA---TAN", "DEC--TAN"]
            sky.wcs.crval = [359.999, 45]
            sky.wcs.crpix = [80 + dx, 54 + dy]
            sky.wcs.cdelt = [-0.001, 0.001]
            header = sky.to_header()
        header["TICK"] = 2.0 * t - (i + 1) / 2
        header["EXP"] = float(i + 1)
        paths.append(folder / f"frame_{i}.fits")
        fits.writeto(paths[-1], data, header)
    return paths


class DetectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        settings = QSettings(str(self.folder / "test.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(settings)
        self.window.show()
        self.addCleanup(self.window.close)
        self.host = PluginHost(self.window, settings)
        self.window.set_plugin_host(self.host)
        self.host.load([EXAMPLES])
        self.assertIn("auto_detect", self.host.loaded(), self.host.get("auto_detect").error)
        self.tool = self.host.service("auto_detect")
        self.model = self.tool.model
        self.plugin = self.host.get("auto_detect").module_object
        self.engine = sys.modules[self.plugin.__name__ + ".scan"]

    def run_scan(self, paths, *, settings=None, hdu=0, plane=0, shape=SHAPE, **options):
        return self.engine.scan(list(enumerate(paths)), hdu, plane, shape, self.model, sep,
                                settings or self.model.DEFAULTS, self.engine.Options(**options))

    def open_panel(self, paths):
        self.window.open_paths(paths)
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.tool.action.shortcut().toString(), "Ctrl+M")
        self.tool.action.trigger()
        panel = self.tool.panel
        self.addCleanup(panel.close)
        self.assertTrue(panel.isVisible())
        self.assertTrue(panel.start_button.isEnabled())
        return panel

    def test_auto_aligns_drifting_stars_without_wcs_but_keeps_detector_positions(self):
        paths = sequence(self.folder, shift=True)
        result = self.run_scan(paths)
        self.assertIn("星场平移", result.method)
        self.assertFalse(result.seconds)
        self.assertIn("序号", "".join(result.notes))
        self.assertEqual(len(result.tracks), 1)
        track = result.tracks[0]
        self.assertAlmostEqual(track.vx, 4, delta=.04)
        self.assertAlmostEqual(track.vy, -.5, delta=.04)
        self.assertEqual(len(track.hits), 8)
        self.assertAlmostEqual(track.hits[-1].x, 64, delta=.1)
        self.assertAlmostEqual(track.hits[-1].y, 53.5, delta=.1)
        self.assertGreaterEqual(result.stationary, 8 * 7)

    def test_wcs_ra_wrap_custom_exposure_rule_and_irregular_order(self):
        paths = sequence(self.folder, shift=True, wcs=True, times=(3, 0, 1, 4, 8, 11, 6))
        settings = dict(self.model.DEFAULTS, time_mode="key", time_unit="s", time_key="TICK",
                        time_meaning="start", exposure_key="EXP")
        result = self.run_scan(paths, settings=settings)
        self.assertIn("WCS", result.method)
        self.assertTrue(result.seconds)
        self.assertEqual([f.clock.t for f in result.frames], [0, 2, 6, 8, 12, 16, 22])
        self.assertEqual(len(result.tracks), 1)
        self.assertAlmostEqual(result.tracks[0].vx, 2., delta=.02)
        self.assertAlmostEqual(result.tracks[0].vy, -.25, delta=.02)
        rows = list(csv.DictReader(io.StringIO(self.plugin.csv_text(result, self.model))))
        self.assertEqual(rows[0]["文件序号"], "2")
        self.assertEqual(rows[0]["速度单位"], "px/s")
        self.assertAlmostEqual(float(rows[0]["FITS_X"]), 23, delta=.1)
        self.assertAlmostEqual(float(rows[-1]["FITS_X"]), 89, delta=.1)
        self.assertTrue(0 <= float(rows[0]["RA_ICRS_deg"]) < 360)

    def test_static_scene_drift_and_single_frame_impulses_are_not_tracks(self):
        paths = sequence(self.folder, shift=True, mover=False)
        self.assertEqual(self.run_scan(paths).tracks, [])
        self.assertGreater(len(self.run_scan(paths, mode="pixel").tracks), 0)

    def test_star_like_drift_is_labeled_and_retained_in_explicit_pixel_mode(self):
        paths = sequence(self.folder, shift=True, wcs=True)
        panel = self.open_panel(paths)
        panel.mode.setCurrentIndex(panel.mode.findData("pixel"))
        panel.start()
        self.assertTrue(wait_until(lambda: panel.future is None))
        result = panel.result
        self.assertEqual(len(result.tracks), 8)
        self.assertEqual(result.tracks[0].sky_note, "有偏移")
        for c in result.tracks[1:]:
            self.assertEqual(c.sky_note, "近似固定")
            self.assertLess(c.fixed_rms, .1)
        self.assertIn("背景恒星", panel.status.text())
        rows = list(csv.DictReader(io.StringIO(self.plugin.csv_text(result, self.model))))
        self.assertEqual(rows[-1]["天球复核"], "近似固定")
        self.assertEqual(rows[-1]["天球坐标来源"], "WCS")

    def test_sparse_slow_mover_across_long_window_without_inserting_predictions(self):
        frames = []
        for i in range(120):
            x, y = 30 + .12 * i, 35 - .04 * i
            frames.append(np.array([[x, y, 12., x, y]]) if i % 4 == 1 else np.empty((0, 5)))
        tracks, _ = self.engine.link(frames, np.arange(120), self.engine.Options(), self.model.fit_track,
                                     lambda: None, lambda *_: None, set())
        self.assertEqual(len(tracks), 1)
        self.assertEqual([h.frame for h in tracks[0].hits], list(range(1, 120, 4)))
        self.assertAlmostEqual(tracks[0].vx, .12)

    def test_crossing_blend_is_neither_a_fourth_track_nor_two_measurements(self):
        truth = write_sequence(self.folder)
        paths = list(truth["A"])
        result = self.run_scan(paths, shape=(160, 200))
        self.assertIn("中值", result.method)
        self.assertEqual(len(result.tracks), 3)
        for name in truth:
            track = min(result.tracks, key=lambda t: math.dist((t.hits[0].x, t.hits[0].y), truth[name][paths[0]]))
            self.assertEqual(len(track.hits), 8 if name == "B" else 7)
            for h in track.hits:
                if name != "B":
                    self.assertNotEqual(h.frame, 4)
                self.assertLess(math.dist((h.x, h.y), truth[name][paths[h.frame]]), .1)

    def test_missing_observations_edges_and_hot_pixels(self):
        visible = [4, 5, 7, 8, 11, 12]
        paths = []
        for i in range(18):
            data = stars([(10 + 7*i, 60)] if i in visible else [], i)
            data[30 + i, 40 + 3 * i] += 30000  # moving single-pixel defect
            paths.append(self.folder / f"{i}.fits")
            fits.writeto(paths[-1], data)
        for mode in ("diff", "pixel"):
            result = self.run_scan(paths, mode=mode)
            self.assertEqual(len(result.tracks), 1)
            self.assertEqual([h.frame for h in result.tracks[0].hits], visible)
            self.assertAlmostEqual(result.tracks[0].vx, 7, delta=.05)
        self.assertFalse(self.run_scan(paths, minimum=7).tracks)
        self.assertFalse(self.run_scan(paths, distance=100).tracks)

    def test_exact_hdu_plane_skips_short_cube_and_preserves_index_gaps(self):
        paths = []
        for i in range(7):
            a = stars([(130 - i * 6, 30)], 100 + i)
            b = stars([(24 + 5 * i, 40)], i)
            cube = a[None] if i == 3 else np.stack([a, b])
            hdul = fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(cube)])
            paths.append(self.folder / f"cube{i}.fits")
            hdul.writeto(paths[-1])
        result = self.run_scan(paths, hdu=1, plane=1)
        self.assertEqual(len(result.frames), 6)
        self.assertIn("cube3.fits", "".join(result.notes))
        self.assertAlmostEqual(result.tracks[0].vx, 5, delta=.05)
        self.assertEqual((result.hdu, result.plane), (1, 1))
        with self.assertRaisesRegex(ValueError, "只有 0 帧"):
            self.run_scan(paths, hdu=1, plane=3)

    def test_incomplete_scan_never_published_after_rewrite(self):
        paths = sequence(self.folder)
        original = self.model.read_plane

        def replace(path, *args):
            result = original(path, *args)
            with path.open("ab") as handle:
                handle.write(b"\x00" * 2880)
            return result

        with mock.patch.object(self.model, "read_plane", side_effect=replace):
            with self.assertRaisesRegex(ValueError, "更改"):
                self.run_scan(paths)

    def test_actual_panel_navigation_export_transfer_and_clear(self):
        paths = sequence(self.folder)
        panel = self.open_panel(paths)
        panel.first.setValue(2)
        panel.count.setValue(6)
        panel.start_button.click()
        self.assertTrue(wait_until(lambda: panel.future is None))
        self.assertEqual(panel.tracks.rowCount(), 1, panel.status.text())
        self.assertEqual(panel.points.rowCount(), 6)
        self.assertFalse(self.tool.multi.targets)
        self.assertFalse(self.window.canvas.overlay("auto_detect"))
        panel.next.click()
        self.assertTrue(wait_until(lambda: self.window.frame.path == paths[1]))
        self.assertEqual(len(self.window.canvas.overlay("auto_detect")), 3)
        panel.prev.click()
        self.assertTrue(wait_until(lambda: self.window.frame.path == paths[6]))
        path = self.folder / "review.csv"
        with mock.patch.object(panel.context, "ask_save_path", return_value=path):
            panel.export.click()
        rows = list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[0]["速度单位"], "px/帧")
        self.assertAlmostEqual(float(rows[0]["FITS_X"]), 27., delta=.1)
        panel.add.click()
        multi = self.tool.multi
        self.addCleanup(multi.panel.close)
        self.assertTrue(multi.active.solution.ok)
        self.assertEqual(list(multi.active.positions), paths[1:7])
        p = multi.active.positions[paths[1]]
        self.assertEqual(p.file_stamp, self.model.file_stamp(paths[1]))
        self.assertEqual(p.kind, "auto")
        self.assertAlmostEqual(p.x, 26., delta=.1)
        panel.add.click()
        self.assertEqual(len(multi.targets), 1)
        panel.clear.click()
        self.assertFalse(self.window.canvas.overlay("auto_detect"))
        self.assertTrue(self.window.canvas.overlay("multi_target"))
        self.assertEqual(len(multi.active.positions), 6)

    def test_transfer_preserves_original_single_and_rejects_stale_files(self):
        paths = sequence(self.folder)
        panel = self.open_panel(paths)
        self.tool.single.set_multi(False)
        old = self.tool.single.mark(14, 20)
        panel.start()
        self.assertTrue(wait_until(lambda: panel.future is None))
        self.assertIsNotNone(panel.current())
        panel.add.click()
        multi = self.tool.multi
        self.addCleanup(multi.panel.close)
        self.assertTrue(multi.on)
        self.assertEqual(len(multi.targets), 2)
        self.assertAlmostEqual(multi.targets[0].positions[paths[0]].x, old.x)
        paths[-1].unlink()
        panel.add.click()
        self.assertIn("重新检测", panel.detail.text())
        self.assertEqual(len(multi.targets), 2)

    def test_cancels_running_scan_without_blocking_the_gui(self):
        paths = sequence(self.folder)
        panel = self.open_panel(paths)
        entered, resume = Event(), Event()
        original = self.model.read_plane

        def pause(*args):
            entered.set()
            resume.wait(5)
            return original(*args)

        with mock.patch.object(self.model, "read_plane", side_effect=pause):
            panel.start_button.click()
            try:
                self.assertTrue(wait_until(entered.is_set))
                self.assertFalse(panel.start_button.isEnabled())
                self.assertTrue(panel.cancel_button.isEnabled())
                panel.cancel_button.click()
            finally:
                resume.set()
            self.assertTrue(wait_until(lambda: panel.future is None))
        self.assertIn("已停止", panel.status.text())
        self.assertFalse(panel.result)
        self.assertFalse(self.tool.multi.targets)

    def test_new_time_rule_invalidates_overlay_and_results(self):
        panel = self.open_panel(sequence(self.folder))
        panel.start()
        self.assertTrue(wait_until(lambda: panel.future is None))
        self.assertTrue(self.window.canvas.overlay("auto_detect"))
        self.tool.single.update_settings({"time_mode": "index"})
        self.assertIsNone(panel.result)
        self.assertFalse(self.window.canvas.overlay("auto_detect"))
        self.assertFalse(panel.add.isEnabled())
