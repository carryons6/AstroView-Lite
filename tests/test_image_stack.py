"""The image_stack example plugin: time order, ranges, stacking methods, the header and the panel."""
from datetime import datetime, timedelta
import importlib.util
import math
import os
from pathlib import Path
import sys
import tempfile
import time
import tracemalloc
import unittest
from unittest import mock

from astropy.io import fits
import numpy as np

from helpers import application, wait_for
from astroview_lite.plugins import PluginHost
from astroview_lite.window import MainWindow

application()
from PySide6.QtCore import QEvent, QSettings, Qt  # noqa: E402
from PySide6.QtGui import QKeyEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[1] / "plugin-examples"
if not (EXAMPLES / "image_stack").exists():
    raise unittest.SkipTest("Optional plugin examples are not present in this checkout")


def _load():
    spec = importlib.util.spec_from_file_location("image_stack_under_test", EXAMPLES / "image_stack" / "image_stack.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


st = _load()
BASE = datetime(2026, 3, 1, 20, 0, 0)
SHAPE = (12, 16)


def frame(i, value=None, shape=SHAPE):
    rng = np.random.default_rng(i)
    data = rng.normal(100.0 + i, 3.0, shape).astype(np.float32)
    return data if value is None else np.full(shape, value, np.float32)


def write(path: Path, data, start=None, exposure=30.0, **cards):
    header = fits.Header()
    if start is not None:
        header["DATE-OBS"] = start.isoformat(timespec="milliseconds")
    if exposure is not None:
        header["EXPTIME"] = exposure
    for key, value in cards.items():
        header[key.replace("_", "-")] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    fits.PrimaryHDU(np.asarray(data), header).writeto(path)
    return path


def write_sequence(folder: Path, count=8):
    """Files named in reverse time order: f01 is the last exposure. Returns the paths in time order."""
    paths = []
    for i in range(count):
        name = f"f{count - i:02d}.fits"
        paths.append(write(folder / name, frame(i), BASE + timedelta(seconds=60 * i)))
    return paths


def key(widget, code, text, modifiers=Qt.KeyboardModifier.NoModifier):
    for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
        QApplication.sendEvent(widget, QKeyEvent(kind, code, modifiers, text))


class OrderAndRangeTests(unittest.TestCase):
    def test_frame_range(self):
        self.assertEqual(st.frame_range("forward", 50, 10, 100), (10, 59, ""))
        self.assertEqual(st.frame_range("forward", 50, 70, 100), (70, 99, "当前帧之后只有 29 帧，只能叠加 30 帧"))
        self.assertEqual(st.frame_range("backward", 5, 10, 100), (6, 10, ""))
        self.assertEqual(st.frame_range("backward", 5, 2, 100), (0, 2, "当前帧之前只有 2 帧，只能叠加 3 帧"))
        self.assertEqual(st.frame_range("centered", 5, 10, 100), (8, 12, ""))
        self.assertEqual(st.frame_range("centered", 5, 1, 100), (0, 4, ""))  # shifted to stay inside
        self.assertEqual(st.frame_range("centered", 5, 99, 100), (95, 99, ""))
        self.assertEqual(st.frame_range("centered", 50, 3, 8), (0, 7, "序列只有 8 帧"))
        self.assertEqual(st.frame_range("custom", 4, 0, 100, first=20), (20, 23, ""))
        self.assertEqual(st.frame_range("custom", 4, 0, 10, first=8), (8, 9, "第 9 帧之后只有 1 帧，只能叠加 2 帧"))
        self.assertEqual(st.frame_range("forward", 5, 0, 0)[:2], (0, -1))

    def test_order_by_time_falls_back_to_files(self):
        paths = [Path(f"f{i}.fits") for i in range(4)]
        times = {paths[0]: st.FrameTime(30.0), paths[1]: st.FrameTime(10.0), paths[2]: st.FrameTime(20.0),
                 paths[3]: st.FrameTime(10.0)}
        ordering = st.order_frames(paths, times.get)
        self.assertTrue(ordering.by_time)
        self.assertEqual(ordering.paths, (paths[1], paths[3], paths[2], paths[0]))  # ties keep the file order
        times[paths[2]] = st.FrameTime(note="缺少 DATE-OBS")
        ordering = st.order_frames(paths, times.get)
        self.assertEqual((ordering.paths, ordering.by_time), (tuple(paths), False))
        self.assertIn("f2.fits没有曝光时刻（缺少 DATE-OBS），按文件顺序排列", ordering.note)
        times[paths[2]] = st.FrameTime(5.0, absolute=False)
        self.assertFalse(st.order_frames(paths, times.get).by_time)

    def test_date_obs_without_moving_target(self):
        with tempfile.TemporaryDirectory() as folder:
            dated = write(Path(folder) / "a.fits", frame(0), BASE, exposure=12.5)
            found = st.date_obs_time(dated, 0)
            self.assertEqual((found.source, found.exposure, found.mid), ("DATE-OBS", 12.5, False))
            self.assertAlmostEqual(found.t, (BASE - st.MJD_EPOCH).total_seconds())
            undated = write(Path(folder) / "b.fits", frame(1), None, DATE_OBS="2026-03-01")
            self.assertIsNone(st.date_obs_time(undated, 0).t)
            reader = st.TimeReader(mock.Mock(service=mock.Mock(side_effect=LookupError)))
            self.assertEqual(reader.time(dated, 0).source, "DATE-OBS")
            self.assertEqual(reader.rules_text(), "DATE-OBS（未安装移动目标插件）")
            pair = write(Path(folder) / "c.fits", frame(2), BASE, exposure=None,
                         DATE_END=(BASE + timedelta(seconds=20)).isoformat())
            self.assertEqual(reader.time(pair, 0).interval(), (found.t, found.t + 10, found.t + 20))


class StackingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def frames(self, count=6, prefix="s", **options):
        return [write(self.dir / f"{prefix}{i}.fits", frame(i), BASE + timedelta(seconds=60 * i), **options)
                for i in range(count)]

    def test_mean_is_the_sum_divided_by_the_frames(self):
        paths = self.frames()
        data = np.array([fits.getdata(p).astype(np.float64) for p in paths])
        result = st.stack_frames(paths, 0, 0, "mean")
        np.testing.assert_allclose(result.data, data.mean(axis=0), rtol=1e-6)
        self.assertEqual(result.data.dtype, np.float32)
        self.assertAlmostEqual(float(result.data.mean()), float(data.mean()), places=3)  # not the sum
        self.assertEqual((result.used, result.skipped, result.coverage, result.nan_pixels), (paths, [], (6, 6), 0))
        # A NaN pixel is left out of that pixel only.
        with fits.open(paths[2], mode="update") as hdul:
            hdul[0].data[3, 4] = np.nan
        result = st.stack_frames(paths, 0, 0, "mean")
        others = np.delete(data[:, 3, 4], 2)
        self.assertAlmostEqual(float(result.data[3, 4]), float(others.mean()), places=4)
        self.assertEqual(result.coverage, (5, 6))

    def test_median_and_clipping_reject_a_cosmic_ray(self):
        paths = self.frames(7)
        data = np.array([fits.getdata(p).astype(np.float64) for p in paths])
        with fits.open(paths[3], mode="update") as hdul:
            hdul[0].data[5, 6] = 60000.0
        hit = data.copy()
        hit[3, 5, 6] = 60000.0
        mean = st.stack_frames(paths, 0, 0, "mean").data
        median = st.stack_frames(paths, 0, 0, "median")
        clipped = st.stack_frames(paths, 0, 0, "clipped", clip=3.0)
        self.assertGreater(mean[5, 6], 5000)
        np.testing.assert_allclose(median.data, np.median(hit, axis=0), rtol=1e-6)
        self.assertAlmostEqual(float(clipped.data[5, 6]), float(np.delete(data[:, 5, 6], 3).mean()), places=3)
        self.assertEqual((clipped.clip, median.clip), (3.0, None))
        clean = np.ones(SHAPE, bool)
        clean[5, 6] = False
        # Honest values are rarely clipped (a 3σ cut drops about 0.3 % of Gaussian values), and the clipped
        # mean stays well within the noise of the mean.
        same = np.isclose(clipped.data, data.mean(axis=0), rtol=1e-6)[clean]
        self.assertGreater(same.mean(), 0.85)
        self.assertLess(float(np.std((clipped.data - data.mean(axis=0))[clean])), 0.5 * 3 / math.sqrt(7))
        many = self.frames(50, prefix="many")
        stack = np.array([fits.getdata(p).astype(np.float64) for p in many])
        clipped_many = st.stack_frames(many, 0, 0, "clipped", clip=3.0).data
        self.assertLess(float(np.std(clipped_many - stack.mean(axis=0))), 0.3 * 3 / math.sqrt(50))
        # Blocks of rows within a small memory budget give the same answer.
        small = st.stack_frames(paths, 0, 0, "clipped", clip=3.0, budget=7 * SHAPE[1] * 4 * 8 * 5)
        np.testing.assert_array_equal(small.data, clipped.data)
        steps = []
        st.stack_frames(paths, 0, 0, "median", budget=7 * SHAPE[1] * 4 * 3 * 5,
                        progress=lambda done, total, text: steps.append((done, total, text)) or True)
        self.assertEqual(steps[0][1], 3 * 7)  # 12 rows in blocks of 5
        self.assertIn("第 1–5 行", steps[0][2])
        # High-pedestal images avoid catastrophic cancellation in clipped_mean variance.
        pedestal = np.full((10, 4, 4), 1.0e7, dtype=np.float64)
        pedestal += np.linspace(-1.0, 1.0, 10)[:, None, None]
        pedestal[0, 2, 2] += 500.0  # outlier must be clipped despite 1e7 pedestal
        cleaned, _ = st.clipped_mean(pedestal, 3.0)
        self.assertAlmostEqual(float(cleaned[2, 2]), float(np.mean(pedestal[1:, 2, 2])), delta=0.5)

    def test_median_and_coverage_use_the_same_finite_pixels(self):
        values = [[1, 1, np.inf, np.nan], [3, 3, -np.inf, 9], [np.inf, -np.inf, np.nan, np.inf]]
        paths = [write(self.dir / f"{i}.fits", np.array([row], np.float32)) for i, row in enumerate(values)]
        result = st.stack_frames(paths, 0, 0, "median")
        np.testing.assert_equal(result.data, [[2, 2, np.nan, 9]])
        self.assertEqual((result.coverage, result.nan_pixels), ((0, 2), 1))

    def test_clipping_does_not_depend_on_a_neighbour_in_the_same_tile(self):
        # At pixel zero the median retains 3 but the next (mean) pass rejects it. The
        # neighbouring cosmic ray must not be what decides whether that pass occurs.
        block = np.array([[0, 0, 0, 1, 1, 1, 3], [0, 0, 0, 1, 1, 1, 100]], np.float32).T.copy()[:, None, :]
        for budget in (1, st.MEMORY_BUDGET):
            values, count = st.clipped_mean(block, 2, budget=budget)
            np.testing.assert_equal(values, [[.5, .5]])
            np.testing.assert_equal(count, [[6, 6]])

    def test_clipping_scratch_fits_budget_with_and_without_nans(self):
        # Scale the production block down. Include the input, output and all NumPy temporaries.
        budget = 16 * 1024**2
        for nan in (False, True):
            with self.subTest(nan=nan):
                tracemalloc.start()
                try:
                    block = np.full((16, 128, 256), 1e7, np.float32)
                    block[0, 0, 0] = np.nan if nan else 1e7
                    block[1, 0, 1] += 500
                    block[2, 0, 1] -= 2
                    block[3:10, 0, 1] += 1
                    mean, count = st.clipped_mean(block, 3, budget=budget)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertLessEqual(peak, budget)
                self.assertEqual(count[0, 0], 15 if nan else 16)
                self.assertLess(mean[0, 1], 1e7 + 1)

    def test_skipped_frames_cubes_and_stopping(self):
        paths = self.frames(3)
        odd = write(self.dir / "odd.fits", frame(9, shape=(5, 5)), BASE)
        broken = self.dir / "broken.fits"
        broken.write_bytes(b"not a FITS file")
        result = st.stack_frames(paths[:1] + [odd, broken] + paths[1:], 0, 0, "mean")
        self.assertEqual(result.used, paths)
        self.assertEqual([p for p, _ in result.skipped], [odd, broken])
        self.assertIn("尺寸 5×5 与 16×12 不同", result.skipped[0][1])
        with self.assertRaisesRegex(ValueError, "只有 1 帧可以叠加"):
            st.stack_frames([paths[0], odd], 0, 0, "mean")
        with self.assertRaises(st.Stopped):
            st.stack_frames(paths, 0, 0, "mean", progress=lambda done, total, text: done < 1)
        cube = np.arange(2 * 3 * 4 * 5, dtype=np.float32).reshape(2, 3, 4, 5)
        cubes = [self.dir / f"c{i}.fits" for i in range(2)]
        for i, path in enumerate(cubes):
            fits.PrimaryHDU(cube + i).writeto(path)
        result = st.stack_frames(cubes, 0, 4, "median")  # plane 5 of 6: [1, 1]
        np.testing.assert_allclose(result.data, cube[1, 1] + 0.5)

    def test_header_describes_the_stack(self):
        paths = [write(self.dir / f"h{i}.fits", frame(i), BASE + timedelta(seconds=100 * i), exposure=20.0 + 10 * i,
                       DATE_MOD="START", OBJECT="M42", FILTER3="R", TIME_OBS="20:00:00")
                 for i in range(3)]
        result = st.stack_frames(paths, 0, 0, "clipped", clip=2.5)
        times = {p: st.FrameTime((BASE - st.MJD_EPOCH).total_seconds() + 100 * i, exposure=20.0 + 10 * i, mid=False)
                 for i, p in enumerate(paths)}
        header = st.stack_header(result, times)
        self.assertEqual((header["NCOMBINE"], header["STACKMTD"], header["STACKSIG"]), (3, "sigma-clipped mean", 2.5))
        self.assertEqual(header["DATE-BEG"], "2026-03-01T20:00:00.000")
        self.assertEqual(header["DATE-OBS"], header["DATE-BEG"])
        self.assertEqual(header["DATE-END"], "2026-03-01T20:04:00.000")  # starts at 200 s, 40 s exposure
        self.assertEqual(header["DATE-AVG"], "2026-03-01T20:01:55.000")  # mean of 10, 115, 220 s
        self.assertEqual((header["EXPTIME"], header["EXPTOTAL"]), (30.0, 90.0))
        self.assertEqual((header["OBJECT"], header["FILTER3"]), ("M42", "R"))
        for gone in ("DATE-MOD", "TIME-OBS", "NAXIS1"):
            self.assertNotIn(gone, header)
        history = "\n".join(header["HISTORY"])
        self.assertIn("Stacked 3 frames (sigma-clipped mean)", history)
        self.assertIn("frame h2.fits", history)
        out = self.dir / "out.fits"
        st.write_fits(out, result.data, header)
        with fits.open(out) as hdul:
            self.assertEqual((hdul[0].header["BITPIX"], hdul[0].header["NAXIS"]), (-32, 2))
            np.testing.assert_array_equal(hdul[0].data, result.data)
        # A cube's third axis leaves the WCS of the 2-D stack.
        cube = fits.Header()
        for k, v in (("WCSAXES", 3), ("CTYPE1", "RA---TAN"), ("CTYPE3", "FREQ"), ("PC1_3", 0.0), ("PC1_2", 0.1),
                     ("CRVAL3", 1e9)):
            cube[k] = v
        fits.PrimaryHDU(np.zeros((2, 4, 5), np.float32), cube).writeto(self.dir / "cube1.fits")
        fits.PrimaryHDU(np.ones((2, 4, 5), np.float32), cube).writeto(self.dir / "cube2.fits")
        result = st.stack_frames([self.dir / "cube1.fits", self.dir / "cube2.fits"], 0, 0, "mean")
        header = st.stack_header(result, {})
        self.assertEqual((header["WCSAXES"], header["CTYPE1"], header["PC1_2"]), (2, "RA---TAN", 0.1))
        for gone in ("CTYPE3", "PC1_3", "CRVAL3"):
            self.assertNotIn(gone, header)
        self.assertIn("Frame times unknown", "\n".join(header["HISTORY"]))

    def test_missing_plane_skips_whole_frame_and_unicode_history_round_trips(self):
        first = write(self.dir / "观测.fits", np.full((3, 4, 4), 10, np.float32))
        second = write(self.dir / "valid.fits", np.full((3, 4, 4), 20, np.float32))
        short = write(self.dir / "short.fits", np.full((1, 4, 4), 90, np.float32))
        flat = write(self.dir / "flat.fits", np.full((2, 2), 90, np.float32))
        result = st.stack_frames([flat, short, first, second], 0, 2)
        self.assertEqual(result.used, [first, second])
        self.assertTrue(all("缺少第 3 个平面" in reason for _, reason in result.skipped))
        np.testing.assert_array_equal(result.data, np.full((4, 4), 15))
        target = self.dir / "叠加.fits"
        st.write_fits(target, result.data, st.stack_header(result, {}))
        header = fits.getheader(target)
        self.assertEqual(header["NCOMBINE"], 2)
        history = "".join(header["HISTORY"])
        self.assertIn("HDU 0, plane 3", history)
        self.assertIn(r"frame \u89c2\u6d4b.fits", history)
        self.assertIn("skipped short.fits", history)

    def test_pixel_read_failure_excludes_frame_from_every_band(self):
        paths = [write(self.dir / f"{value}.fits", np.full((4, 4), value, np.float32)) for value in (10, 20, 90)]
        read_rows = st.read_rows

        def partial_read(path, hdu, plane, rows):
            if path == paths[-1] and rows.start == 1:
                raise OSError("short read")
            return read_rows(path, hdu, plane, rows)

        with mock.patch.object(st, "read_rows", side_effect=partial_read):
            for method in ("median", "clipped"):
                with self.subTest(method=method):
                    result = st.stack_frames(paths, 0, 0, method, budget=1)
                    self.assertEqual(result.used, paths[:2])
                    self.assertEqual([p for p, _ in result.skipped], paths[2:])
                    self.assertEqual(result.coverage, (2, 2))
                    np.testing.assert_array_equal(result.data, np.full((4, 4), 15))
                    self.assertEqual(st.stack_header(result, {})["NCOMBINE"], 2)

    def test_fewer_than_two_pixel_readable_frames_stops_all_methods(self):
        paths = self.frames(2)
        read_rows = st.read_rows
        for survivors in (0, 1):
            def read(path, *args):
                if path in paths[survivors:]:
                    raise OSError("short read")
                return read_rows(path, *args)
            with mock.patch.object(st, "read_rows", side_effect=read):
                for method in ("mean", "median", "clipped"):
                    with self.subTest(survivors=survivors, method=method), self.assertRaisesRegex(
                            ValueError, f"只有 {survivors} 帧可以叠加"):
                        st.stack_frames(paths, 0, 0, method)

    def test_old_stacks_are_cleaned_from_the_temporary_folder(self):
        with mock.patch.object(st.tempfile, "gettempdir", return_value=str(self.dir)):
            folder = st.temp_folder()
            old, new = folder / "old.fits", folder / "new.fits"
            old.write_bytes(b"x")
            new.write_bytes(b"x")
            os.utime(old, (time.time() - 2 * st.TEMP_MAX_AGE,) * 2)
            self.assertEqual(st.clean_temp(), 1)
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["new.fits"])
        self.assertEqual(st.safe_name(' a:b*c?\n "d" . '), "a_b_c_ _d_")


class PanelTests(unittest.TestCase):
    """The plugin loaded from plugin-examples (with moving_target, whose time rules it uses) into a window."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(800, 600)
        self.window.show()
        self.host = PluginHost(self.window, self.settings)
        self.host.load([EXAMPLES])
        self.assertIn("image_stack", self.host.loaded(), self.host.get("image_stack").error)
        self.tool = self.host.service("image_stack")
        self.opened = []
        self.tool.opener = lambda path: self.opened.append(path) or True
        self.temp = mock.patch.object(sys.modules["astroview_lite_plugin_image_stack"].tempfile, "gettempdir",
                                      return_value=str(self.dir / "tmp"))
        self.temp.start()

    def tearDown(self):
        self.temp.stop()
        if self.tool.panel is not None:
            self.tool.panel.close()
        self.window.close()
        self._tmp.cleanup()

    def open(self, path):
        self.window.open_paths([path])
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def go(self, path):
        if self.window.frame.path != path:
            self.assertTrue(self.window.show_file(path))
            self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def test_action_and_register(self):
        info = self.host.get("image_stack")
        self.assertEqual([(a.text(), a.shortcut().toString()) for a in info.actions], [("图像叠加…", "A")])
        self.assertEqual(info.warnings, [])
        with self.assertRaisesRegex(RuntimeError, "0.3.3"):
            st.register(mock.Mock(spec=["files", "on_frame_changed", "add_action"]))

    def test_time_order_uses_moving_target_rules(self):
        # By DATE-OBS a comes first; by mid-exposure (DATE-MOD = MIDDLE for b) b does.
        a = write(self.dir / "seq" / "a.fits", frame(0), BASE, exposure=100.0)
        b = write(self.dir / "seq" / "b.fits", frame(1), BASE + timedelta(seconds=40), exposure=10.0, DATE_MOD="MIDDLE")
        self.open(self.dir / "seq")
        ordering = self.tool.ordering()
        self.assertEqual(ordering.paths, (b, a))
        self.assertIn("移动目标插件", self.tool.times.rules_text())
        single = self.host.service("moving_target")
        single.update_settings({"time_mode": "index"})
        self.assertFalse(self.tool.ordering().by_time)  # the user's choice there applies here too
        # Custom exposure_key and cache invalidation when moving_target time rules change.
        c = write(self.dir / "custom" / "c.fits", frame(0), BASE, exposure=0.0, MYTIME="2026-03-01T20:00:00", MYEXP=120.0)
        d = write(self.dir / "custom" / "d.fits", frame(1), BASE, exposure=0.0, MYTIME="2026-03-01T20:00:30", MYEXP=10.0)
        self.open(self.dir / "custom")
        single.update_settings({"time_mode": "key", "time_key": "MYTIME", "time_meaning": "start",
                                "exposure_key": "MYEXP"})
        self.assertFalse(self.tool.times.cached(c, 0))  # rule change invalidated stale cache
        self.assertEqual(self.tool.ordering().paths, (d, c))  # d mid = +35s < c mid = +60s
        # Re-entrancy guard blocks a second concurrent stack() call.
        self.tool._stacking = True
        try:
            with mock.patch.object(st, "stack_frames") as run_stack:
                self.assertIsNone(self.tool.stack([c, d], "blocked"))
                run_stack.assert_not_called()
        finally:
            self.tool._stacking = False

    def test_time_mode_updates_open_panel_and_header_uses_only_active_exposure(self):
        d = self.dir / "order"
        a, b, c = [write(d / f"{i}.fits", frame(i, value=v), BASE + timedelta(seconds=30*i), exposure=10.,
                         MYEXP=100., MYTIME=(BASE + timedelta(seconds=30*j)).isoformat())
                   for i, (v, j) in enumerate(((1, 0), (3, 2), (9, 1)))]
        self.open(d)
        self.tool.open_panel()
        panel = self.tool.panel
        panel.count_spin.setValue(2)
        self.assertEqual(panel.selection, [a, b])
        single = self.host.service("moving_target")
        single.update_settings({"time_mode": "key", "time_key": "MYTIME", "exposure_key": "MYEXP"})
        self.assertEqual(panel.selection, [a, c])
        self.assertIn("指定关键字", panel.where_label.text())
        result = panel.stack()
        self.assertEqual((result.used, result.data.mean(), result.header["EXPTOTAL"]), ([a, c], 5, 200))
        single.update_settings({"time_mode": "auto"})
        self.assertEqual(panel.selection, [a, b])
        header = fits.getheader(panel.stack().temp_path)
        self.assertEqual((header["EXPTIME"], header["EXPTOTAL"]), (10, 20))
        self.assertEqual(header["DATE-OBS"], "2026-03-01T20:00:00.000")
        self.assertEqual(header["DATE-END"], "2026-03-01T20:00:40.000")

    def test_silent_time_change_requires_confirmation_of_new_range(self):
        paths = write_sequence(self.dir / "seq", 3)
        self.open(self.dir / "seq")
        self.go(paths[0])
        self.tool.open_panel()
        panel = self.tool.panel
        panel.count_spin.setValue(2)
        self.assertEqual(panel.selection, paths[:2])
        stamp = paths[1].stat().st_mtime_ns
        fits.setval(paths[1], "DATE-OBS", value=(BASE + timedelta(minutes=5)).isoformat())
        os.utime(paths[1], ns=(stamp + 2_000_000_000,) * 2)
        self.assertIsNone(panel.stack())
        self.assertFalse(self.opened)
        self.assertEqual(panel.selection, [paths[0], paths[2]])
        self.assertEqual(panel.stack().used, panel.selection)

    def test_time_snapshot_survives_rule_change_during_stack(self):
        paths = write_sequence(self.dir / "seq", 3)
        self.open(self.dir / "seq")
        self.go(paths[0])
        self.tool.open_panel()
        tracker = self.host.service("moving_target")
        module = sys.modules[type(self.tool).__module__]
        original = module.stack_frames

        def change_during_read(*args, **kwargs):
            tracker.update_settings({"time_mode": "index"})
            return original(*args, **kwargs)

        with mock.patch.object(module, "stack_frames", change_during_read):
            result = self.tool.panel.stack()
        self.assertEqual(result.used, paths)
        self.assertEqual(result.header["DATE-AVG"], "2026-03-01T20:01:15.000")
        self.assertFalse(self.tool.panel.ordering.by_time)

    def test_stack_uses_known_bounds_and_does_not_invent_missing_ones(self):
        for mode in ("pair", "start", "mid", "end"):
            with self.subTest(mode=mode):
                paths = []
                for i in range(2):
                    start = BASE + timedelta(minutes=i)
                    cards = {}
                    if mode in ("pair", "end"):
                        cards["DATE_END"] = (start + timedelta(seconds=20)).isoformat()
                    if mode == "mid":
                        cards["DATE_AVG"] = (start + timedelta(seconds=10)).isoformat()
                    paths.append(write(self.dir / mode / f"{i}.fits", frame(i),
                                       start if mode in ("pair", "start") else None, exposure=None, **cards))
                self.open(self.dir / mode)
                header = fits.getheader(self.tool.stack(paths).temp_path)
                if mode in ("pair", "start"):
                    self.assertEqual(header["DATE-BEG"], "2026-03-01T20:00:00.000")
                else:
                    self.assertNotIn("DATE-BEG", header)
                if mode in ("pair", "end"):
                    self.assertEqual(header["DATE-END"], "2026-03-01T20:01:20.000")
                else:
                    self.assertNotIn("DATE-END", header)
                if mode in ("pair", "mid"):
                    self.assertEqual(header["DATE-AVG"], "2026-03-01T20:00:40.000")
                else:
                    self.assertNotIn("DATE-AVG", header)
                if mode == "pair":
                    self.assertEqual(header["EXPTOTAL"], 40)

    def test_panel_ranges_stack_and_export(self):
        paths = write_sequence(self.dir / "seq")  # f08 … f01 in time order
        self.open(self.dir / "seq")
        self.go(paths[2])
        key(self.window.canvas, Qt.Key.Key_A, "a")
        panel = self.tool.panel
        self.assertTrue(panel.isVisible())
        self.assertIn("f06.fits：按曝光时刻排序第 3 / 8 帧，之前 2 帧，之后 5 帧", panel.where_label.text())
        # The default: 50 frames from the frame shown on, as many as there are.
        self.assertEqual((panel.count_spin.value(), panel.mode_combo.currentData()), (50, "forward"))
        self.assertEqual((panel.first_spin.value(), panel.last_spin.value()), (3, 8))
        self.assertIn("当前帧之后只有 5 帧，只能叠加 6 帧", panel.range_label.text())
        self.assertIn("2026-03-01 20:02:15.000 至 2026-03-01 20:07:15.000（跨 5.0 min）", panel.range_label.text())
        panel.count_spin.setValue(4)
        self.assertEqual(panel.selection, paths[2:6])
        self.assertEqual(panel.name_edit.text(), "stack_f06_4")
        panel.mode_combo.setCurrentIndex(panel.mode_combo.findData("backward"))
        self.assertEqual(panel.selection, paths[0:3])
        panel.mode_combo.setCurrentIndex(panel.mode_combo.findData("centered"))
        self.assertEqual(panel.selection, paths[1:5])
        panel.last_spin.setValue(7)  # editing the range makes it custom
        self.assertEqual((panel.mode_combo.currentData(), panel.count_spin.value()), ("custom", 6))
        self.assertEqual(panel.selection, paths[1:7])
        self.go(paths[5])  # a custom range stays where it is
        self.assertEqual(panel.selection, paths[1:7])
        self.assertIn("第 6 / 8 帧", panel.where_label.text())
        panel.mode_combo.setCurrentIndex(panel.mode_combo.findData("forward"))
        panel.count_spin.setValue(3)
        self.assertEqual(panel.selection, paths[5:8])
        # Stack: the mean, opened in a new window, with a name the user gave.
        panel.method_combo.setCurrentIndex(panel.method_combo.findData("mean"))
        panel.name_edit.setText("my stack")
        panel.name_edit.textEdited.emit("my stack")
        result = panel.stack()
        self.assertIsNotNone(result)
        temp, = self.opened
        self.assertEqual(temp.name, "my stack.fits")
        with fits.open(temp) as hdul:
            expected = np.mean([fits.getdata(p).astype(np.float64) for p in paths[5:8]], axis=0)
            np.testing.assert_allclose(hdul[0].data, expected, rtol=1e-6)
            self.assertEqual(hdul[0].header["NCOMBINE"], 3)
            self.assertEqual(hdul[0].header["DATE-AVG"], "2026-03-01T20:06:15.000")
        self.assertIn("上次叠加：3 帧，平均，16×12", panel.result_label.text())
        self.assertTrue(panel.export_button.isEnabled())
        # Export: the name suggested in the frames' folder, .fits added.
        asked = []

        def save(caption, suggested, file_filter):
            asked.append(suggested)
            return str(self.dir / "out" / "final")
        (self.dir / "out").mkdir()
        self.host.save_dialog = save
        panel.name_edit.setText("renamed")
        written = panel.export()
        self.assertEqual(asked, [str(paths[0].parent / "renamed.fits")])
        self.assertEqual(written, self.dir / "out" / "final.fits")
        np.testing.assert_allclose(fits.getdata(written), result.data)
        # The exported name is kept; stacking again with the same name opens a second temporary file.
        self.assertEqual(panel.name_edit.text(), "final")
        panel.stack()
        panel.stack()
        self.assertEqual([p.name for p in self.opened[1:]], ["final.fits", "final-2.fits"])
        self.assertEqual(self.tool._read_settings()["count"], 3)

    def test_reading_many_times_can_be_stopped(self):
        paths = write_sequence(self.dir / "seq", 6)
        self.open(self.dir / "seq")
        module = sys.modules["astroview_lite_plugin_image_stack"]
        with mock.patch.object(module, "SLOW_ORDER", 2), mock.patch.object(module, "PROGRESS_EVERY", 2), \
                mock.patch.object(module.QProgressDialog, "wasCanceled", return_value=True), \
                mock.patch.object(module.TimeReader, "time", autospec=True,
                                  side_effect=lambda reader, path, hdu: module.FrameTime(1.0)) as read:
            with mock.patch.object(module.TimeReader, "cached", return_value=False):
                self.tool.open_panel()
        panel = self.tool.panel
        self.assertIn("已停止读取曝光时刻，按文件顺序排列", panel.where_label.text())
        self.assertTrue(self.tool.reading_stopped)
        self.assertEqual(panel.ordering.paths, tuple(sorted(paths)))  # the file order
        self.assertLess(read.call_count, 6)
        self.go(paths[1])  # stepping does not ask again
        self.assertIn("已停止读取", panel.where_label.text())
        self.tool.open_panel()  # opening the panel reads on
        self.assertTrue(panel.ordering.by_time)
        self.assertEqual(panel.ordering.paths, tuple(paths))

    def test_median_from_the_panel_and_messages(self):
        toasts = []
        self.tool.context.toast = toasts.append
        self.tool.open_panel()
        self.assertIn("没有显示 FITS 图像", self.tool.panel.where_label.text())
        self.assertFalse(self.tool.panel.stack_button.isEnabled())
        paths = write_sequence(self.dir / "seq", 4)
        self.open(self.dir / "seq")
        self.go(paths[0])
        panel = self.tool.panel
        panel.method_combo.setCurrentIndex(panel.method_combo.findData("median"))
        self.assertFalse(panel.clip_spin.isEnabled())
        panel.count_spin.setValue(4)
        result = panel.stack()
        np.testing.assert_allclose(result.data, np.median([fits.getdata(p) for p in paths], axis=0), rtol=1e-6)
        self.assertEqual(toasts[-1], "叠加了 4 帧，正在新窗口中打开")
        self.tool.opener = lambda path: False
        panel.stack()
        self.assertTrue(toasts[-1].startswith("无法打开新窗口；叠加结果在 "))


if __name__ == "__main__":
    unittest.main()
