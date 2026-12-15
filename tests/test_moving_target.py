"""The moving_target example plugin: exposure times, trajectory models, and tracking in a window."""
from datetime import date, datetime, timedelta
import importlib.util
import math
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

from astropy.io import fits
from astropy.wcs import WCS
import numpy as np

from helpers import application, wait_for, wait_until, write_field_exit_sequence
from astroview_lite.loader import list_images
from astroview_lite.plugins import PluginHost
from astroview_lite.window import MainWindow

application()
from PySide6.QtCore import QEvent, QPointF, QSettings, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from astroview_lite.canvas import OverlayCircle, OverlayCross, OverlayLine  # noqa: E402

try:
    import sep
except ImportError:  # the core viewer does not need it
    sep = None

EXAMPLES = Path(__file__).resolve().parents[1] / "plugin-examples"
if not (EXAMPLES / "moving_target").exists():
    raise unittest.SkipTest("Optional plugin examples are not present in this checkout")


def _load():
    spec = importlib.util.spec_from_file_location("moving_target_under_test",
                                                  EXAMPLES / "moving_target" / "moving_target.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # as the plugin host does; dataclasses look the module up
    spec.loader.exec_module(module)
    return module


mt = _load()
DAY = 86400.0
BASE = datetime(2026, 3, 1, 20, 0, 0)
MJD_BASE = date(2026, 3, 1).toordinal() - date(1858, 11, 17).toordinal()  # MJD of 2026-03-01
BASE_SECONDS = MJD_BASE * DAY + 20 * 3600  # 2026-03-01T20:00:00 in seconds since MJD 0


def star(shape, x, y, sigma=1.5, flux=6000.0, background=100.0, noise=2.0, seed=1):
    yy, xx = np.mgrid[:shape[0], :shape[1]]
    image = background + flux / (2 * np.pi * sigma ** 2) * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * sigma ** 2))
    return image + np.random.default_rng(seed).normal(0, noise, shape)


def click(widget, point: QPointF) -> None:
    left = Qt.MouseButton.LeftButton
    for kind, buttons in ((QEvent.Type.MouseButtonPress, left), (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
        event = QMouseEvent(kind, QPointF(point), QPointF(widget.mapToGlobal(point.toPoint())), left, buttons,
                            Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(widget, event)


def settings(**changes):
    return mt.check_settings({**mt.DEFAULTS, **changes})


def xy(prediction):
    return round(prediction.x, 9), round(prediction.y, 9)


def position(path, x, y, kind="click", **more):
    return mt.Position(Path(path), x, y, kind, **more)


class TimeTests(unittest.TestCase):
    """Exposure mid-times from FITS headers."""

    def test_dates(self):
        self.assertEqual(mt.parse_date("1858-11-17T00:00:00"), (0.0, True))
        seconds, clock = mt.parse_date("2026-03-01T20:00:00.250")
        self.assertTrue(clock)
        self.assertAlmostEqual(seconds, BASE_SECONDS + 0.25, places=6)
        self.assertEqual(mt.parse_date("2026-03-01 20:00:00.25Z")[0], seconds)
        self.assertAlmostEqual(mt.parse_date("2026-03-01T20:00:00.1234567")[0], BASE_SECONDS + 0.1234567, places=5)
        self.assertEqual(mt.parse_date("2026-03-01"), (BASE_SECONDS - 20 * 3600, False))
        self.assertEqual(mt.parse_date("17/11/58"), (36524 * DAY, False))  # DD/MM/YY, 1958
        for bad in ("2026-02-30T00:00:00", "2026-03-01T25:00:00", "yesterday", "60369.5"):
            self.assertIsNone(mt.parse_date(bad), bad)
        self.assertEqual(mt.parse_clock("01:02:03.5"), 3723.5)
        self.assertIsNone(mt.parse_clock("1:2:3:4"))

    def test_automatic_keywords_give_mid_exposure(self):
        start = "2026-03-01T20:00:00"
        cases = [
            ({"DATE-OBS": start, "EXPTIME": 60}, 30, "DATE-OBS + EXPTIME/2", True),
            ({"DATE-OBS": "2026-03-01", "TIME-OBS": "20:00:00", "EXPOSURE": 20.0}, 10, "DATE-OBS+TIME-OBS + EXPOSURE/2", True),
            ({"DATE-OBS": start, "EXPTIME": 60, "DATE-AVG": "2026-03-01T20:00:45"}, 45, "DATE-AVG", True),
            ({"MJD-OBS": MJD_BASE + 20 / 24, "EXPTIME": 10}, 5, "MJD-OBS + EXPTIME/2", True),
            ({"DATE-OBS": start, "DATE-END": "2026-03-01T20:01:40"}, 50, "(DATE-OBS + DATE-END)/2", True),
            ({"DATE-END": "2026-03-01T20:01:00", "EXPTIME": 60}, 30, "DATE-END − EXPTIME/2", True),
            ({"JD": 2400000.5 + MJD_BASE + 20 / 24}, 0, "JD", False),
            # YaoAn-01 frames: DATE-MOD says DATE-OBS is already the middle of the exposure.
            ({"DATE-OBS": start, "DATE-MOD": "MIDDLE", "EXPTIME": 0.01}, 0, "DATE-OBS（DATE-MOD=MIDDLE）", True),
            ({"DATE-OBS": start, "DATE-MOD": "end", "EXPTIME": 8}, -4, "DATE-OBS（DATE-MOD=END） − EXPTIME/2", True),
            ({"DATE-OBS": start, "DATE-MOD": "START", "EXPTIME": 8}, 4, "DATE-OBS + EXPTIME/2", True),
            ({"DATE-OBS": start, "DATE-MOD": "2026-03-02", "EXPTIME": 8}, 4, "DATE-OBS + EXPTIME/2", True),
        ]
        for cards, offset, source, mid in cases:
            with self.subTest(cards=cards):
                found = mt.auto_time(mt.Cards(cards))
                self.assertAlmostEqual(found.t, BASE_SECONDS + offset, delta=1e-3)
                self.assertEqual((found.source, found.mid, found.absolute), (source, mid, True))
                self.assertEqual(bool(found.note), not mid)
        nothing = mt.auto_time(mt.Cards({"DATE-OBS": "2026-03-01", "OBJECT": "x"}))  # a date is not a time
        self.assertIsNone(nothing.t)
        self.assertIn("没有曝光时刻", nothing.note)
        # Dates in the primary header, the image in an extension.
        both = mt.auto_time(mt.Cards({"EXTNAME": "SCI"}, {"DATE-OBS": start, "EXPTIME": 4}))
        self.assertAlmostEqual(both.t, BASE_SECONDS + 2, places=6)

    def test_named_keyword(self):
        cards = mt.Cards({"UTSHUT": "2026-03-01T20:00:00", "EXPT": 40, "MJDMID": 60369.5, "JDSTART": 2460370.0,
                          "TSEC": 123.5, "BAD": "soon", "DAYONLY": "2026-03-01"})
        cases = [
            (("UTSHUT", "start", "auto", "EXPT"), BASE_SECONDS + 20, "UTSHUT + EXPT/2", True, True),
            (("UTSHUT", "end", "iso", "EXPT"), BASE_SECONDS - 20, "UTSHUT − EXPT/2", True, True),
            (("UTSHUT", "mid", "auto", ""), BASE_SECONDS, "UTSHUT", True, True),
            (("mjdmid", "mid", "auto", ""), 60369.5 * DAY, "MJDMID", True, True),
            (("JDSTART", "mid", "jd", ""), 60369.5 * DAY, "JDSTART", True, True),
            (("TSEC", "start", "auto", "EXPT"), 143.5, "TSEC + EXPT/2", False, True),
            (("TSEC", "mid", "mjd", ""), 123.5 * DAY, "TSEC", True, True),
            (("UTSHUT", "start", "auto", "NOPE"), BASE_SECONDS, "UTSHUT", True, False),
        ]
        for (key, meaning, unit, exposure), t, source, absolute, mid in cases:
            with self.subTest(key=key, meaning=meaning, unit=unit):
                found = mt.key_time(cards, key, meaning, unit, exposure)
                self.assertAlmostEqual(found.t, t, delta=1e-3)
                self.assertEqual((found.source, found.absolute, found.mid), (source, absolute, mid))
        for key, unit, note in (("MISSING", "auto", "缺少 MISSING"), ("BAD", "auto", "无法解析"),
                                ("DAYONLY", "iso", "无法解析"), ("TSEC", "iso", "无法解析"), ("", "auto", "未指定")):
            found = mt.key_time(cards, key, "mid", unit, "")
            self.assertIsNone(found.t)
            self.assertIn(note, found.note)

    def test_settings_are_checked(self):
        checked = mt.check_settings({"model": "spline", "coords": "sky", "radius": 500, "auto": "yes",
                                     "time_key": " date-avg ", "unknown": 1})
        self.assertEqual(checked, {**mt.DEFAULTS, "coords": "sky", "time_key": "DATE-AVG"})
        self.assertEqual(mt.check_settings(None), mt.DEFAULTS)


class ModelTests(unittest.TestCase):
    """Fitting and prediction without a window."""

    def test_pixel_footprint_and_outside_centroids_for_both_search_methods(self):
        data = np.zeros((4, 7))
        centroid = mock.Mock()
        for winpos in (True, False):
            options = settings(winpos=winpos)
            for x, y in ((-0.50001, 1), (6.5, 1), (3, -0.50001), (3, 3.5), (math.nan, 0), (1, math.inf)):
                self.assertFalse(mt.search_image(data, mt.Prediction(x, y, None, 0), centroid, options, lambda: 2).ok)
            centroid.refine_at.assert_not_called()
            centroid.measure_at.assert_not_called()
            method = centroid.refine_at if winpos else centroid.measure_at
            for x, y in ((-0.5, -0.5), (0, 0), (6, 3), (6.4999, 3.4999)):
                method.return_value = mock.Mock(ok=True, x=x, y=y)
                prediction = mt.Prediction(x, y, None, 0)
                self.assertTrue(mt.search_image(data, prediction, centroid, options, lambda: 2).ok)
            method.return_value = mock.Mock(ok=True, x=6.6, y=3)
            rejected = mt.search_image(data, mt.Prediction(6, 3, None, 0), centroid, options, lambda: 2)
            self.assertFalse(rejected.ok)
            self.assertIn("质心在图像之外", rejected.reason)
            centroid.reset_mock()

    def test_sky_prediction_uses_the_selected_image_extension_on_each_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / f"dither_{i}.fits" for i in range(4)]
            anchors = {}
            for i, (path, shift) in enumerate(zip(paths, (0, 0, 35, 0))):
                w = WCS(naxis=2)
                w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
                w.wcs.crval, w.wcs.crpix, w.wcs.cdelt = [150, 2], [11 + shift, 7], [-1/3600, 1/3600]
                # Extension has a different size from the primary; the third frame points away.
                primary = fits.PrimaryHDU(np.zeros((80, 90), np.int16))
                image = fits.CompImageHDU(np.zeros((12, 20), np.int16), header=w.to_header())
                fits.HDUList([primary, image]).writeto(path)
                if i < 2:
                    lon, lat = mt.pixel_to_sky(w, 6 + i, 5)
                    anchors[path] = position(path, 6 + i, 5, hdu=1, lon=lon, lat=lat)
            solution = mt.solve(anchors, paths, lambda _: mt.FrameTime(None),
                                settings(model="linear", coords="sky", time_mode="index"))
            headers = mt.HeaderCache()
            self.assertEqual(headers.shape(paths[2], 0), (80, 90))
            self.assertEqual(headers.shape(paths[2], 1), (12, 20))
            self.assertTrue(headers.prediction(solution, paths[2], 1).outside)
            inside = headers.prediction(solution, paths[3], 1)
            self.assertFalse(inside.outside)
            self.assertAlmostEqual(inside.x, 9.0, places=4)

    def test_read_plane_uses_exact_indices_in_compressed_extension(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "cube.fits"
            cube = np.arange(360, dtype=np.int16).reshape(2, 3, 6, 10)
            fits.HDUList([fits.PrimaryHDU(), fits.CompImageHDU(cube)]).writeto(path)
            data, hdu = mt.read_plane(path, None, 4)
            self.assertEqual(hdu, 1)
            np.testing.assert_array_equal(data, cube[1, 1])
            for index in (-1, 6):
                with self.assertRaisesRegex(ValueError, "平面"):
                    mt.read_plane(path, 1, index)

    def test_icrs_positions_round_trip_through_galactic_and_fk5_wcs(self):
        for axes, system in ((["GLON-TAN", "GLAT-TAN"], ""), (["DEC--TAN", "RA---TAN"], "FK5")):
            with self.subTest(axes=axes):
                w = WCS(naxis=2)
                w.wcs.ctype = axes
                w.wcs.crval = [30, 55]
                w.wcs.crpix, w.wcs.cdelt = [80, 60], [-0.001, 0.001]
                if system:
                    w.wcs.radesys = system
                    w.wcs.equinox = 1975.0
                w.wcs.set()
                expected = w.pixel_to_world(25., 45.).icrs
                sky = mt.pixel_to_sky(w, 25., 45.)
                np.testing.assert_allclose(sky, (expected.ra.deg, expected.dec.deg), atol=1e-9, rtol=0)
                np.testing.assert_allclose(mt.sky_to_pixel(w, *sky), (25., 45.), atol=1e-7, rtol=0)
                # The anchors are ICRS; the destination WCS is not.
                paths = [Path(f"{i}.fits") for i in range(3)]
                marked = {p: position(p, 0, 0, lon=sky[0], lat=sky[1]) for p in paths[:2]}
                sol = mt.solve(marked, paths, lambda _: None, settings(coords="sky", time_mode="index"))
                np.testing.assert_allclose(xy(mt.predict(sol, paths[2], w)), (25., 45.), atol=1e-7, rtol=0)

    def test_polynomials_and_their_minimum_positions(self):
        times = np.array([0.0, 100.0, 250.0, 400.0, 700.0])
        x, y = 10 + 0.03 * times + 2e-5 * times ** 2, 20 - 0.01 * times
        for degree in (1, 2, 3):
            self.assertIsNone(mt.fit_track(times[:degree], x[:degree], y[:degree], degree))
        line = mt.fit_track(times[:2], x[:2], y[:2], 1)
        self.assertIsNone(line.sigma)  # two points only just fix a line
        self.assertIsNone(line.error(1000))
        np.testing.assert_allclose(line.at(100.0), (x[1], y[1]))
        quad = mt.fit_track(times, x, y, 2)
        np.testing.assert_allclose(quad.at(1000.0), (10 + 30 + 20, 20 - 10), atol=1e-9)
        np.testing.assert_allclose(quad.rate(500.0), (0.03 + 2 * 2e-5 * 500, -0.01), atol=1e-12)
        self.assertLess(quad.sigma, 1e-9)
        noisy = mt.fit_track(times, x + [0.1, -0.1, 0.05, 0, -0.05], y, 1)
        self.assertGreater(noisy.sigma, 0)
        self.assertGreater(noisy.error(2000.0), noisy.error(300.0))  # extrapolation is less certain
        self.assertGreater(noisy.error(300.0), noisy.sigma)  # a new position scatters at least as much
        self.assertIsNone(mt.fit_track([5.0, 5.0, 5.0], [1, 2, 3], [1, 2, 3], 1))  # same time three times

    def test_search_radius(self):
        def at(error):
            return mt.Prediction(0, 0, error, 0)
        self.assertEqual(mt.search_radius(at(None), 8.0), 8.0)  # no spare positions: the user's radius
        self.assertEqual(mt.search_radius(at(0.01), 8.0), mt.GATE_FLOOR)
        self.assertAlmostEqual(mt.search_radius(at(1.0), 8.0), 4.0)
        self.assertEqual(mt.search_radius(at(10.0), 8.0), 8.0)

    def test_straight_path_with_acceleration(self):
        rng = np.random.default_rng(11)
        theta, t = 0.6, np.linspace(0, 20, 10)
        along = 3 * t + 0.02 * t ** 2
        x = 10 + math.cos(theta) * along + rng.normal(0, 0.05, t.size)
        y = 5 + math.sin(theta) * along + rng.normal(0, 0.05, t.size)
        fit = mt.fit_line(t, x, y)
        self.assertEqual(fit.model, "line_accel")
        far = 3 * 30 + 0.02 * 900
        self.assertLess(math.hypot(fit.at(30)[0] - 10 - math.cos(theta) * far,
                                   fit.at(30)[1] - 5 - math.sin(theta) * far), 0.3)
        speed = 3 + 0.04 * 10
        np.testing.assert_allclose(fit.rate(10), (math.cos(theta) * speed, math.sin(theta) * speed), atol=0.02)
        self.assertAlmostEqual(fit.sigma, 0.05, delta=0.03)
        self.assertGreater(fit.error(30), fit.error(10))
        self.assertGreater(fit.error(10), fit.sigma)
        # Every prediction lies on one straight line, whatever the jitter.
        points = np.array([fit.at(tt) for tt in (-10, 5, 25, 60)])
        cross = np.cross(points[1:] - points[0], [math.cos(fit.p[2]), math.sin(fit.p[2])])
        self.assertLess(np.max(np.abs(cross)), 1e-9)
        three = mt.fit_line(t[:3], x[:3], y[:3])
        self.assertIsNotNone(three.sigma)  # six coordinates, five parameters
        self.assertIsNone(mt.fit_line(t[:2], x[:2], y[:2]))
        self.assertIsNone(mt.fit_line([1, 1, 2], [0, 1, 2], [0, 1, 2]))  # two distinct times
        still = mt.fit_line(t, np.full(10, 4.0), np.full(10, 7.0))  # a target that does not move
        np.testing.assert_allclose(still.at(50), (4.0, 7.0), atol=1e-9)

    def test_auto_takes_acceleration_only_when_it_shows(self):
        rng = np.random.default_rng(12)
        t = np.linspace(0, 10, 12)
        noise = rng.normal(0, 0.3, (2, t.size))
        steady = mt.fit_model("auto", t, 2 * t + noise[0], -t + noise[1])
        self.assertEqual(steady.model, "linear")
        speeding = mt.fit_model("auto", t, 2 * t + 0.5 * t ** 2 + noise[0], -(t + 0.25 * t ** 2) + noise[1])
        self.assertEqual(speeding.model, "line_accel")
        self.assertEqual(mt.fit_model("auto", t[:3], t[:3] ** 2, t[:3]).model, "linear")  # too few to tell
        exact = mt.fit_model("auto", t, 2 * t, -t)
        self.assertEqual(exact.model, "linear")

    def test_robust_fitting_leaves_out_outliers(self):
        rng = np.random.default_rng(13)
        t = np.linspace(0, 9, 10)
        x, y = 3 * t + rng.normal(0, 0.1, 10), 20 - t + rng.normal(0, 0.1, 10)
        x[8] += 4.5  # near the end, where it tilts a plain fit most
        y[8] -= 4.0
        fit, keep = mt.robust_fit("linear", t, x, y, needed=2)
        self.assertEqual(list(np.flatnonzero(~keep)), [8])
        self.assertLess(math.hypot(fit.at(20)[0] - 60, fit.at(20)[1] - 0), 0.3)
        plain, kept = mt.robust_fit("linear", t, x, y, needed=2, robust=False)
        self.assertTrue(kept.all())
        self.assertGreater(math.hypot(plain.at(20)[0] - 60, plain.at(20)[1] - 0), 0.5)
        self.assertGreater(plain.sigma, 5 * fit.sigma)
        few, kept = mt.robust_fit("linear", t[:3], x[2:5], y[2:5], needed=2)  # needs two spare positions
        self.assertTrue(kept.all())
        _, kept = mt.robust_fit("linear", t, 3 * t, 20 - t, needed=2)  # exact data: nothing clipped
        self.assertTrue(kept.all())
        # Through solve(): the outlier is listed, keeps its residual and is out of the fit.
        sequence = tuple(Path(f"r{i}.fits") for i in range(10))
        marked = {p: position(p, x[i], y[i]) for i, p in enumerate(sequence)}
        solution = mt.solve(marked, sequence, lambda p: mt.FrameTime(None), settings())
        self.assertEqual([p.path for p in solution.outliers], [sequence[8]])
        self.assertEqual(len(solution.usable), 9)
        self.assertGreater(solution.residuals[sequence[8]], 5)
        self.assertTrue(solution.is_outlier(marked[sequence[8]]))
        self.assertEqual(solution.model_text, "自动 → 直线匀速")
        off = mt.solve(marked, sequence, lambda p: mt.FrameTime(None), settings(robust=False))
        self.assertEqual((off.outliers, len(off.usable)), ((), 10))
        lenient = mt.solve(marked, sequence, lambda p: mt.FrameTime(None), settings(clip=10.0))
        self.assertEqual(lenient.outliers, ())  # the unclipped fit leans towards it: within 10σ, so kept
        self.assertEqual(mt.check_settings({"clip": 1.0})["clip"], mt.CLIP_SIGMAS)
        self.assertEqual(mt.check_settings({"clip": 4.5})["clip"], 4.5)

    def test_tangent_plane_round_trip(self):
        for lon0, lat0, lon, lat in ((10, 20, 10.01, 20.02), (359.99, -30, 0.01, -29.99), (180, 89.9, 0, 89.95)):
            xi, eta = mt.to_plane(lon, lat, lon0, lat0)
            back = mt.from_plane(xi, eta, lon0, lat0)
            self.assertAlmostEqual((back[0] - lon + 180) % 360 - 180, 0, places=7)
            self.assertAlmostEqual(back[1], lat, places=9)
        xi, eta = mt.to_plane(10.0, 20.001, 10, 20)
        self.assertAlmostEqual(eta, 3.6, places=3)
        self.assertAlmostEqual(xi, 0, places=9)

    def times_from(self, table):
        return lambda path: table.get(path.name, mt.FrameTime(note="头信息中没有曝光时刻"))

    def test_mid_exposure_with_unequal_exposures(self):
        # Start every 300 s, exposures of different lengths; the target is where it was at mid-exposure.
        names = [f"f{i}.fits" for i in range(5)]
        exposures = [30, 120, 30, 60, 300]
        table, truth = {}, {}
        for i, (name, exposure) in enumerate(zip(names, exposures)):
            start = BASE_SECONDS + 300 * i
            mid = start + exposure / 2
            table[name] = mt.auto_time(mt.Cards({"DATE-OBS": mt.format_clock(start, True, full=True).replace(" ", "T"),
                                                 "EXPTIME": exposure}))
            truth[name] = (50 + 0.04 * (mid - BASE_SECONDS), 30 - 0.01 * (mid - BASE_SECONDS))
        sequence = tuple(Path(n) for n in names)
        marked = {Path(n): position(n, *truth[n]) for n in (names[0], names[2])}  # frame 2 skipped
        solution = mt.solve(marked, sequence, self.times_from(table), settings())
        self.assertTrue(solution.ok, solution.reason)
        self.assertEqual((solution.basis, solution.needed, len(solution.usable)), ("time", 2, 2))
        for name in names:
            predicted = mt.predict(solution, Path(name))
            self.assertLess(math.hypot(predicted.x - truth[name][0], predicted.y - truth[name][1]), 0.01, name)
        # Fitting start times instead would miss by half the difference in exposure × speed.
        starts = {n: mt.FrameTime(table[n].t - exposures[i] / 2, True, "DATE-OBS") for i, n in enumerate(names)}
        wrong = mt.predict(mt.solve(marked, sequence, self.times_from(starts), settings()), Path(names[4]))
        self.assertGreater(math.hypot(wrong.x - truth[names[4]][0], wrong.y - truth[names[4]][1]), 5)
        self.assertEqual(mt.rate_text(solution, 0.0), f"{math.hypot(2.4, 0.6):.3g} px/min")
        fast = mt.solve({p: position(p, 40 * i, 3 * i) for i, p in enumerate(sequence[:2])}, sequence,
                        lambda p: mt.FrameTime(0.038 * sequence.index(p), True, "DATE-OBS"), settings())
        self.assertEqual(mt.rate_text(fast, 0.0), f"{math.hypot(40, 3) / 0.038:.3g} px/s")  # a satellite
        self.assertEqual(mt.format_clock(BASE_SECONDS + 40.5679996, True), "20:00:40.568")
        self.assertEqual(mt.format_clock(BASE_SECONDS + 40.5679996, True, full=True), "2026-03-01 20:00:40.568")

    def test_counts_exclusions_and_equal_spacing(self):
        sequence = tuple(Path(f"g{i}.fits") for i in range(6))
        times = {p.name: mt.FrameTime(BASE_SECONDS + 60 * i, True, "DATE-AVG") for i, p in enumerate(sequence)}
        marked = {sequence[0]: position(sequence[0], 10, 10)}
        one = mt.solve(marked, sequence, self.times_from(times), settings(model="quadratic"))
        self.assertFalse(one.ok)
        self.assertEqual((one.needed, len(one.usable)), (3, 1))
        self.assertIn("至少需要 3 个", one.reason)
        self.assertIsNone(mt.predict(one, sequence[1]))
        marked[sequence[2]] = position(sequence[2], 14, 12)
        marked[sequence[3]] = position(sequence[3], 99, 99, use=False)  # an outlier the user unticked
        line = mt.solve(marked, sequence, self.times_from(times), settings())
        self.assertEqual((line.chosen, len(line.usable)), (2, 2))
        self.assertEqual(xy(mt.predict(line, sequence[5])), (20, 15))
        self.assertAlmostEqual(line.residuals[sequence[3]], math.hypot(99 - 16, 99 - 13))
        self.assertAlmostEqual(line.residuals[sequence[0]], 0)
        # One ticked frame without a time: the whole track falls back to equal spacing.
        del times[sequence[2].name]
        fallback = mt.solve(marked, sequence, self.times_from(times), settings())
        self.assertEqual(fallback.basis, "index")
        self.assertIn("g2.fits 无曝光时刻", fallback.notes[0])
        self.assertIn("已改用等间隔", fallback.notes[0])
        self.assertEqual(mt.rate_text(fallback, 1.0), f"{math.hypot(2, 1):.3g} px/帧")
        index = mt.solve(marked, sequence, self.times_from({}), settings(time_mode="index"))
        self.assertEqual((index.basis, index.notes), ("index", ()))
        self.assertEqual(xy(mt.predict(index, sequence[1])), (12, 11))
        marked[Path("elsewhere.fits")] = position("elsewhere.fits", 0, 0)
        outside = mt.solve(marked, sequence, self.times_from({}), settings(time_mode="index"))
        self.assertIn("1 个位置不在当前文件列表中", outside.notes[0])
        self.assertEqual(len(outside.usable), 2)
        same = {p: position(p, i, i) for i, p in enumerate(sequence[:2])}
        repeated = mt.solve(same, sequence, lambda p: mt.FrameTime(5.0, True, "X"), settings())
        self.assertFalse(repeated.ok)
        self.assertIn("时刻重复", repeated.reason)

    def test_sky_model_follows_the_pointing(self):
        def wcs(ra, dec):
            w = WCS(naxis=2)
            w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
            w.wcs.crval, w.wcs.crpix, w.wcs.cdelt = [ra, dec], [50, 50], [-1 / 3600, 1 / 3600]
            w.wcs.set()
            return w

        # The telescope dithers between frames; the target moves 2″ per frame on the sky.
        sequence = tuple(Path(f"s{i}.fits") for i in range(4))
        dithers = ((0, 0), (0.004, 0), (0, 0.003), (0.004, 0.003))
        frames = {p: wcs(150 + dithers[i][0], 2.0 + dithers[i][1]) for i, p in enumerate(sequence)}
        world = {p: (150.001 + 2 / 3600 * i / math.cos(math.radians(2)), 2.0005) for i, p in enumerate(sequence)}
        pixels = {p: mt.sky_to_pixel(frames[p], *world[p]) for p in sequence}
        marked = {}
        for p in sequence[:2]:
            marked[p] = position(p, *pixels[p])
            marked[p].lon, marked[p].lat = mt.pixel_to_sky(frames[p], *pixels[p])
        times = lambda p: mt.FrameTime(60.0 * sequence.index(p), True, "DATE-AVG")  # noqa: E731
        sky = mt.solve(marked, sequence, times, settings(coords="sky"))
        self.assertTrue(sky.ok, sky.reason)
        self.assertEqual(sky.unit, "″")
        predicted = mt.predict(sky, sequence[3], frames[sequence[3]])
        self.assertLess(math.hypot(predicted.x - pixels[sequence[3]][0], predicted.y - pixels[sequence[3]][1]), 0.01)
        self.assertIsNone(mt.predict(sky, sequence[3]))  # needs that frame's WCS
        self.assertIn("″/min · PA 90°", mt.rate_text(sky, 60.0))
        flat = mt.predict(mt.solve(marked, sequence, times, settings()), sequence[3])
        self.assertGreater(math.hypot(flat.x - pixels[sequence[3]][0], flat.y - pixels[sequence[3]][1]), 10)
        marked[sequence[2]] = position(sequence[2], 1, 1)  # a frame without WCS
        without = mt.solve(marked, sequence, times, settings(coords="sky"))
        self.assertIn("1 个位置所在帧没有天球 WCS", without.notes[0])
        self.assertEqual(len(without.usable), 2)


def mt_loaded():
    """The plugin module the host loaded (not this file's own copy)."""
    return sys.modules["astroview_lite_plugin_moving_target"]


def write_sequence(folder: Path, count=6, *, dated=True, exposures=(30, 90, 30, 60, 120, 30), static=(130, 95),
                   neighbours=None, fluxes=None):
    """FITS frames, one every 300 s, with a target moving 0.05 px/s right and 0.02 px/s up at mid-exposure.

    ``neighbours`` maps a frame index to (dx, dy, flux) of a star beside the target on that frame;
    ``fluxes`` a frame index to the target's flux there (default 6000).
    """
    folder.mkdir(parents=True, exist_ok=True)
    truth = {}
    for i in range(count):
        exposure = exposures[i % len(exposures)]
        start = 300.0 * i
        mid = start + exposure / 2
        x, y = 25 + 0.05 * mid, 20 + 0.02 * mid
        flux = (fluxes or {}).get(i, 6000.0)
        data = star((120, 160), x, y, flux=flux, seed=10 + i) + star((120, 160), *static, seed=50 + i) - 100
        if neighbours and i in neighbours:
            dx, dy, flux = neighbours[i]
            data += star((120, 160), x + dx, y + dy, flux=flux, noise=0, background=0)
        header = fits.Header()
        if dated:
            header["DATE-OBS"] = (BASE + timedelta(seconds=start)).isoformat(timespec="milliseconds")
            header["EXPTIME"] = float(exposure)
        path = folder / f"frame_{i + 1:02d}.fits"
        fits.PrimaryHDU(data.astype(np.float32), header).writeto(path)
        truth[path] = (x, y)
    return truth


@unittest.skipIf(sep is None, "sep is not installed")
class TrackerTests(unittest.TestCase):
    """The plugin loaded with sep_base and sep_centroid into a window."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(800, 600)
        self.window.show()
        self.canvas = self.window.canvas
        self.host = PluginHost(self.window, self.settings)
        self.host.load([EXAMPLES])
        self.assertIn("moving_target", self.host.loaded(), self.host.get("moving_target").error)
        self.tracker = self.host.service("moving_target")
        if self.tracker.multi is not None:  # multi_target is in plugin-examples too: test the single track
            self.assertTrue(self.tracker.set_multi(False))

    def tearDown(self):
        if self.tracker.panel is not None:
            self.tracker.panel.close()
        self.window.close()
        self._tmp.cleanup()

    def open(self, folder):
        self.window.open_paths([folder])
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def go(self, path):
        self.assertTrue(self.tracker.show(path))
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")
        self.assertEqual(self.window.frame.path, path)

    def mark_near(self, truth, path, dx=1.2, dy=-0.8):
        self.go(path)
        x, y = truth[path]
        return self.tracker.mark(x + dx, y + dy)

    def shapes(self, kind):
        return [s for s in self.canvas.overlay("moving_target") if isinstance(s, kind)]

    def test_actions_and_shortcuts(self):
        info = self.host.get("moving_target")
        self.assertEqual([a.text() for a in info.actions], ["标记移动目标", "移动目标面板…", "移动目标 HUD"])
        self.assertEqual([a.shortcut().toString() for a in info.actions], ["M", "Shift+M", ""])
        self.assertEqual(info.warnings, [])

    def test_only_new_successful_sep_picks_join_the_track_when_enabled(self):
        truth = write_sequence(self.dir / "seq", count=4)
        frames = list(truth)
        self.open(self.dir / "seq")
        api = self.tracker.centroid
        action = self.host.get("sep_centroid").actions[0]
        self.tracker.open_panel()
        link = self.tracker.panel.sep_picks_check
        self.assertFalse(link.isChecked())

        def q_pick(x, y):
            action.trigger()
            self.assertTrue(self.canvas.is_picking())
            self.canvas.picked.emit(QPointF(x + 0.5, self.window.frame.height - y - 0.5))
            return api.last()

        self.assertTrue(q_pick(*truth[frames[0]]).ok)
        self.assertFalse(self.tracker.positions)
        link.click()
        self.assertFalse(self.tracker.positions)  # enabling does not import an old result
        self.assertTrue(self.tracker._read_settings()["link_sep_picks"])
        module = sys.modules[type(api).__module__]
        with mock.patch.object(module, "measure", wraps=module.measure) as measure:
            result = q_pick(*truth[frames[0]])
            self.assertEqual(measure.call_count, 1)
        point = self.tracker.positions[frames[0]]
        self.assertEqual((point.kind, point.x, point.y, point.r50, point.snr),
                         ("click", result.x, result.y, result.r50, result.snr))
        self.assertEqual((point.hdu, point.plane), (self.window.frame.hdu_index, self.window.frame.plane))
        self.assertFalse(q_pick(5, 5).ok)
        self.assertIs(self.tracker.positions[frames[0]], point)
        replacement = q_pick(130, 95)
        self.assertTrue(replacement.ok)
        self.assertEqual(len(self.tracker.positions), 1)
        self.assertEqual(self.tracker.positions[frames[0]].x, replacement.x)
        self.assertTrue(q_pick(*truth[frames[0]]).ok)
        for path in frames[1:3]:
            self.go(path)
            self.assertTrue(q_pick(*truth[path]).ok)
        self.assertTrue(self.tracker.solution.ok)
        self.tracker.new_track()
        self.go(frames[1])  # restores the successful SEP result from this frame
        self.assertTrue(api.last().ok)
        self.assertTrue(api.remeasure().ok)
        self.assertFalse(self.tracker.positions)
        link.click()
        self.assertTrue(q_pick(*truth[frames[1]]).ok)
        self.assertFalse(self.tracker.positions)

    def test_m_mark_updates_sep_hud_without_changing_sep_circles(self):
        truth = write_sequence(self.dir / "seq", count=3)
        frames = list(truth)
        self.open(self.dir / "seq")
        api = self.tracker.centroid
        hud = self.host.get("sep_hud").actions[0]
        hud.trigger()
        api.pick(130, 95)  # a reference star measured separately
        saved = list(self.canvas.overlay("sep_centroid"))
        self.assertEqual(len(saved), 1)
        self.tracker.open_panel()
        self.tracker.panel.sep_picks_check.setChecked(True)
        module = sys.modules[type(api).__module__]
        with mock.patch.object(module, "measure", wraps=module.measure) as measure:
            self.tracker.mark_action.trigger()
            x, y = truth[frames[0]]
            self.canvas.picked.emit(QPointF(x + 0.5, self.window.frame.height - y - 0.5))
            self.assertEqual(measure.call_count, 1)
        point = self.tracker.positions[frames[0]]
        result = api.last()
        self.assertEqual((point.x, point.y, point.snr), (result.x, result.y, result.snr))
        self.assertEqual(dict(self.canvas.hud("sep_hud").rows)["X"], f"{point.x + 1:.3f}")
        self.assertEqual(self.canvas.overlay("sep_centroid"), saved)
        self.go(frames[1])
        self.assertIsNone(api.last())
        self.go(frames[0])
        self.assertIs(api.last(), result)
        self.assertTrue(api.remeasure().ok)
        self.assertEqual(self.canvas.overlay("sep_centroid"), saved)
        manual = self.tracker.mark(5, 5)
        self.assertEqual(manual.kind, "manual")
        self.assertFalse(api.last().ok)
        self.assertEqual(dict(self.canvas.hud("sep_hud").rows)["原因"], api.last().reason)
        self.assertEqual(self.canvas.overlay("sep_centroid"), saved)

    def test_mark_skip_predict_and_refine(self):
        truth = write_sequence(self.dir / "seq")
        frames = list(truth)
        self.open(self.dir / "seq")
        self.assertEqual(self.tracker.context.files().paths, tuple(frames))
        # Mark with M and a click on frame 1.
        self.tracker.mark_action.trigger()
        self.assertTrue(self.canvas.is_picking())
        x, y = truth[frames[0]]
        click(self.canvas, self.canvas.image_to_widget(QPointF(x + 1.5, self.window.frame.height - y - 0.5 + 1)))
        first = self.tracker.positions[frames[0]]
        self.assertEqual(first.kind, "click")
        self.assertLess(math.hypot(first.x - x, first.y - y), 0.1)
        self.assertIsNotNone(self.canvas.hud("moving_target"))  # shown once the track has a position
        # Frame 3 (frame 2 skipped).
        self.mark_near(truth, frames[2])
        solution = self.tracker.solution
        self.assertTrue(solution.ok, solution.reason)
        self.assertEqual(solution.basis, "time")
        # Every other frame is predicted within the centroid noise, before and after the marks.
        for path in (frames[1], frames[5]):
            self.go(path)
            prediction = mt.predict(self.tracker.solution, path)
            self.assertLess(math.hypot(prediction.x - truth[path][0], prediction.y - truth[path][1]), 0.3)
            cross, = self.shapes(OverlayCross)
            self.assertAlmostEqual(cross.x, prediction.x + 0.5)
            self.assertAlmostEqual(cross.y, self.window.frame.height - prediction.y - 0.5)
            dashed = [s for s in self.shapes(OverlayCircle) if s.dashed and s.color.name() == mt.PREDICTION_COLOR]
            self.assertEqual(len(dashed), 1)
            self.assertEqual(dashed[0].radius, 8.0)
            # winpos re-detection (on by default) is drawn but not fitted while 自动优化 is off.
            redetected, = [s for s in self.shapes(OverlayCircle) if s.dashed and s.color.name() == "#4fc3f7"]
            self.assertLess(math.hypot(redetected.x - 0.5 - truth[path][0],
                                       self.window.frame.height - redetected.y - 0.5 - truth[path][1]), 0.1)
            self.assertTrue(dict(self.tracker.hud_rows())["重新检测"].endswith("px）"))
            self.assertNotIn(path, self.tracker.positions)
            self.assertEqual(len(self.shapes(OverlayLine)), 1)
            self.assertEqual(len([s for s in self.shapes(OverlayCircle) if not s.dashed]), 2)  # other marks
        rows = dict(self.tracker.hud_rows())
        self.assertEqual(rows["模型"], "自动 → 直线匀速 · 2 个位置（至少 2 个）")
        self.assertEqual(rows["时刻"], "DATE-OBS + EXPTIME/2")
        self.assertEqual(rows["本帧"], "预测")
        self.assertEqual(rows["速度"], f"{math.hypot(3.0, 1.2):.3g} px/min")
        self.assertIsNotNone(self.canvas.hud("moving_target"))
        self.canvas.grab()  # the new shapes paint
        # Refinement: frames reached later are detected at the prediction and join the fit.
        self.tracker.update_settings({"auto": True})
        self.assertEqual(self.tracker.positions[frames[5]].kind, "auto")  # the frame shown
        self.go(frames[3])
        detected = self.tracker.positions[frames[3]]
        self.assertEqual(detected.kind, "auto")
        self.assertLess(math.hypot(detected.x - truth[frames[3]][0], detected.y - truth[frames[3]][1]), 0.1)
        self.assertEqual(len(self.tracker.solution.usable), 4)
        self.assertIsNotNone(self.tracker.solution.fit.sigma)
        # Removed targets are not detected again; unticked ones stay but leave the fit.
        self.tracker.remove([frames[3]])
        self.go(frames[4])
        self.go(frames[3])
        self.assertNotIn(frames[3], self.tracker.positions)
        self.tracker.set_use(frames[4], False)
        self.go(frames[4])
        self.assertEqual(len(self.tracker.solution.usable), 3)
        grey = [s for s in self.shapes(OverlayCircle) if s.color.name() == "#8c8c8c"]
        self.assertEqual(len(grey), 1)
        self.assertEqual(dict(self.tracker.hud_rows())["本帧"], "自动（不参与拟合）")

    def test_quadratic_needs_three_and_track_all(self):
        truth = write_sequence(self.dir / "seq", count=8)
        frames = list(truth)
        self.open(self.dir / "seq")
        self.tracker.update_settings({"model": "quadratic"})
        self.mark_near(truth, frames[0])
        self.mark_near(truth, frames[3])
        self.assertFalse(self.tracker.solution.ok)
        self.assertEqual(dict(self.tracker.hud_rows())["状态"], "已有 2 个可用位置，二次曲线至少需要 3 个")
        self.assertEqual(self.tracker.track_all(), (0, 0))
        self.mark_near(truth, frames[5])
        self.assertEqual(self.tracker.remove([frames[7]]), 0)  # no target there: nothing to remove
        self.tracker.dismissed.add(frames[7])  # as if the user had removed its target
        found, checked = self.tracker.track_all()
        self.assertEqual((found, checked), (4, 4))
        self.assertEqual(set(self.tracker.positions), set(frames) - {frames[7]})
        for path, p in self.tracker.positions.items():
            self.assertLess(math.hypot(p.x - truth[path][0], p.y - truth[path][1]), 0.1, path.name)
        fit = self.tracker.solution.fit
        self.assertLess(abs(fit.cu[2]), 0.2)  # straight motion: little curvature
        with mock.patch.object(mt_loaded(), "OTHER_MARKS", 3):  # a long pass: the other frames' rings are thinned
            self.tracker.refresh()
            rings = [s for s in self.shapes(OverlayCircle) if not s.dashed and s.width == 1.0]
            self.assertEqual(len(rings), 3)

    def test_a_well_constrained_track_ignores_a_neighbour_star(self):
        truth = write_sequence(self.dir / "seq", count=6, neighbours={4: (4.5, -4.0, 60000.0)})
        frames = list(truth)
        self.open(self.dir / "seq")
        x, y = truth[frames[4]]
        blended = self.tracker.centroid.measure_at(fits.getdata(frames[4], memmap=False), x, y, max_offset=8)
        self.assertGreater(math.hypot(blended.x - x, blended.y - y), 3)  # SEP's centroid lands on the star
        for path in frames[:3]:
            self.mark_near(truth, path)
        self.assertIsNotNone(mt.predict(self.tracker.solution, frames[4]).error)  # a spare position
        found, checked = self.tracker.track_all()
        self.assertEqual((found, checked), (2, 3))
        self.assertNotIn(frames[4], self.tracker.positions)
        self.go(frames[4])
        dashed, = [s for s in self.shapes(OverlayCircle) if s.dashed]
        self.assertEqual(dashed.radius, mt.GATE_FLOOR)
        # Without spare positions the user's radius applies, and the star would be taken.
        self.tracker.new_track()
        self.mark_near(truth, frames[0])
        self.mark_near(truth, frames[2])
        self.tracker.update_settings({"auto": True})
        self.go(frames[4])
        self.assertGreater(math.hypot(self.tracker.positions[frames[4]].x - x,
                                      self.tracker.positions[frames[4]].y - y), 3)
        self.assertGreater(self.tracker.solution.residuals[frames[4]], 0.1)

    def test_batch_skips_outside_before_read_and_recovers_on_a_wider_frame(self):
        paths = write_field_exit_sequence(self.dir / "seq")
        self.tracker.update_settings({"time_mode": "index"})
        self.open(paths[0].parent)
        for i in (0, 1):
            self.go(paths[i])
            self.tracker.mark(20 + 8*i, 16)
        self.tracker.open_panel()
        model = mt_loaded()
        # A previous automatic measurement outside its own image must not pull the fit.
        self.tracker.positions[paths[7]] = model.Position(paths[7], 90, 16, "auto", hdu=0)
        with mock.patch.object(model, "read_plane", wraps=model.read_plane) as read, mock.patch.object(
                self.tracker, "search", wraps=self.tracker.search) as search:
            self.tracker.panel.track_button.click()
            self.assertEqual({c.args[0] for c in read.call_args_list}, {paths[2], paths[5]})
            self.assertEqual((read.call_count, search.call_count), (2, 2))
            self.assertEqual(set(self.tracker.positions), {paths[i] for i in (0, 1, 2, 5)})
            self.assertEqual(self.tracker.track_all(), (0, 0))
            self.assertEqual((read.call_count, search.call_count), (2, 2))
            self.tracker.update_settings({"auto": True})
            self.go(paths[3])
            self.assertEqual(search.call_count, 2)
        self.assertIsNone(self.tracker.preview)
        self.assertFalse(self.shapes(OverlayCross))
        self.assertEqual(dict(self.tracker.hud_rows())["本帧"], "视场外")
        self.assertNotIn(paths[3], self.tracker.dismissed)
        self.assertNotIn("视场外", self.tracker.csv_text())
        self.assertIn("视场外", self.tracker.csv_text(include_empty=True))
        self.assertIn("outside", self.tracker.txt_text(include_empty=True))
        cells = self.tracker.panel.table_model._row_cells(3)[0]
        self.assertEqual(cells[1:4], ("视场外", "", ""))

    def test_winpos_finds_a_faint_target_and_can_be_switched_off(self):
        truth = write_sequence(self.dir / "seq", count=5, fluxes={3: 120.0})
        frames = list(truth)
        self.open(self.dir / "seq")
        x, y = truth[frames[3]]
        data = fits.getdata(frames[3], memmap=False)
        self.assertFalse(self.tracker.centroid.measure_at(data, x, y).ok)  # below the extraction threshold
        for path in frames[:3]:
            self.mark_near(truth, path)
        self.assertAlmostEqual(self.tracker.track_r50(), 1.1774 * 1.5, delta=0.2)
        # Preview only (自动优化 off): drawn and in the HUD, not fitted.
        self.go(frames[3])
        self.assertTrue(self.tracker.preview.ok, self.tracker.preview.reason)
        self.assertNotIn(frames[3], self.tracker.positions)
        # Switched off: extraction is used and finds nothing; nothing is drawn or listed.
        with mock.patch.object(self.tracker.centroid, "refine_at", wraps=self.tracker.centroid.refine_at) as winpos:
            self.tracker.update_settings({"winpos": False})
            self.assertIsNone(self.tracker.preview)
            self.assertNotIn("重新检测", dict(self.tracker.hud_rows()))
            self.tracker.update_settings({"auto": True})
            self.assertNotIn(frames[3], self.tracker.positions)
            winpos.assert_not_called()
            # winpos on with 自动优化 on, but a threshold above the target's SNR: no position, the HUD says why.
            self.tracker.centroid.set_params({"detect_sigma": 50})
            self.tracker.update_settings({"winpos": True})
            winpos.assert_called()
        self.assertNotIn(frames[3], self.tracker.positions)
        self.assertFalse(self.tracker.preview.ok)
        self.assertIn("低于检测阈值 50.0", dict(self.tracker.hud_rows())["重新检测"])
        # The usual threshold: back on the frame, the re-detection joins the fit.
        self.tracker.centroid.reset()
        self.go(frames[2])
        self.go(frames[3])
        found = self.tracker.positions[frames[3]]
        self.assertEqual(found.kind, "auto")
        self.assertLess(math.hypot(found.x - x, found.y - y), 0.5)
        self.assertEqual(len(self.tracker.solution.usable), 4)
        self.assertIsNone(self.tracker.preview)  # now a position: nothing left to preview
        self.tracker.remove([frames[3]])
        self.go(frames[2])
        self.go(frames[3])
        self.assertIsNone(self.tracker.preview)  # removed by the user: not searched again
        self.assertNotIn(frames[3], self.tracker.positions)
        self.tracker.open_panel()
        self.assertTrue(self.tracker.panel.winpos_check.isChecked())
        self.tracker.panel.winpos_check.setChecked(False)
        self.assertFalse(self.tracker.settings["winpos"])

    def test_outliers_are_shown_and_robust_fitting_can_be_switched_off(self):
        truth = write_sequence(self.dir / "seq", count=6)
        frames = list(truth)
        self.open(self.dir / "seq")
        for path in frames[:5]:
            self.mark_near(truth, path)
        self.go(frames[2])
        x, y = truth[frames[2]]
        self.tracker.mark(x + 15, y + 0.2)  # a misclick in empty sky: kept as a manual position 15 px off
        self.assertEqual(self.tracker.positions[frames[2]].kind, "manual")
        self.assertTrue(self.tracker.solution.is_outlier(self.tracker.positions[frames[2]]))
        red, = [s for s in self.shapes(OverlayCircle) if s.color.name() == "#ff5252"]
        self.assertEqual(dict(self.tracker.hud_rows())["本帧"], "手动（离群，未参与拟合）")
        self.assertIn("离群 1 个", dict(self.tracker.hud_rows())["模型"])
        prediction = mt.predict(self.tracker.solution, frames[5])
        self.assertLess(math.hypot(prediction.x - truth[frames[5]][0], prediction.y - truth[frames[5]][1]), 0.3)
        self.tracker.open_panel()
        panel = self.tracker.panel
        model = panel.table.model()
        self.assertIn("抗差剔除离群 1 个", panel.count_label.text())
        self.assertIn("当前自动 → 直线匀速", panel.count_label.text())
        self.assertEqual(model.index(2, 3).data(), "手动·离群")
        self.assertIn("离群", self.tracker.csv_text().splitlines()[3])
        panel.robust_check.setChecked(False)
        self.assertFalse(self.tracker.settings["robust"])
        self.assertEqual(self.tracker.solution.outliers, ())
        moved = mt.predict(self.tracker.solution, frames[5])
        self.assertGreater(math.hypot(moved.x - prediction.x, moved.y - prediction.y), 0.5)

    def test_equal_spacing_without_times_and_panel(self):
        truth = write_sequence(self.dir / "plain", count=5, dated=False, exposures=(60,))
        frames = list(truth)
        self.open(self.dir / "plain")
        self.mark_near(truth, frames[0])
        self.mark_near(truth, frames[2])
        solution = self.tracker.solution
        self.assertEqual(solution.basis, "index")
        self.assertIn("已改用等间隔", solution.notes[0])
        self.assertEqual(dict(self.tracker.hud_rows())["时刻"], "等间隔（按帧序号）")
        prediction = mt.predict(solution, frames[1])
        self.assertLess(math.hypot(prediction.x - truth[frames[1]][0], prediction.y - truth[frames[1]][1]), 0.2)
        self.tracker.open_panel()
        panel = self.tracker.panel
        model = panel.table.model()
        self.assertTrue(panel.isVisible())
        self.assertEqual(model.rowCount(), 5)
        self.assertEqual(model.index(1, 3).data(), "预测")
        self.assertEqual(model.index(2, 3).data(), "单击")
        self.assertEqual(model.index(2, 2).data(), "无")
        self.assertTrue(model.index(2, 0).data(Qt.ItemDataRole.FontRole).bold())  # the frame shown
        self.assertIn("至少需要 2 个", panel.count_label.text())
        # Unticking in the table leaves the fit; the counts show it.
        self.assertTrue(model.setData(model.index(0, model.FIT_COLUMN), Qt.CheckState.Unchecked, Qt.ItemDataRole.CheckStateRole))
        self.assertFalse(self.tracker.positions[frames[0]].use)
        self.assertIn("已选 2 个位置，参与拟合 1 个", panel.count_label.text())
        self.assertTrue(model.setData(model.index(0, model.FIT_COLUMN), Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole))
        # Model choice in the panel shows the minimum.
        panel.model_combo.setCurrentIndex(panel.model_combo.findData("cubic"))
        self.assertEqual(self.tracker.settings["model"], "cubic")
        self.assertIn("三次曲线至少需要 4 个", panel.count_label.text())
        panel.model_combo.setCurrentIndex(0)
        panel.time_combo.setCurrentIndex(panel.time_combo.findData("index"))
        self.assertEqual(self.tracker.solution.notes, ())
        self.assertEqual(model.index(1, 2).data(), "#2")
        # Double-click jumps; delete removes.
        panel.table.doubleClicked.emit(model.index(3, 1))
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.frame.path, frames[3])
        panel.table.selectRow(2)
        panel.delete_selected()
        self.assertNotIn(frames[2], self.tracker.positions)
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            panel.new_track()
        self.assertEqual(self.tracker.positions, {})
        self.assertIsNone(self.canvas.hud("moving_target"))
        self.assertEqual(self.canvas.overlay("moving_target"), [])

    def test_new_track_then_open_large_sequence(self):
        old = self.dir / "old"
        truth = write_sequence(old, count=4)
        self.open(old)
        self.tracker.update_settings({"model": "quadratic", "auto": True})
        for path in list(truth)[:3]:
            self.mark_near(truth, path)
        self.tracker.open_panel()
        panel = self.tracker.panel
        model = panel.table.model()
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            panel.new_button.click()
        self.assertFalse(self.tracker.positions)
        self.assertFalse(self.tracker.solution.ok)

        folder = self.dir / "large"
        folder.mkdir()
        frames = [folder / f"frame_{i:03}.fits" for i in range(160)]
        header = fits.Header({"DATE-OBS": "2026-03-01T20:00:00", "EXPTIME": 2})
        fits.writeto(frames[0], np.zeros((8, 8), dtype=np.int16), header)
        image = frames[0].read_bytes()
        for path in frames[1:]:
            path.write_bytes(image)

        with mock.patch.object(mt_loaded(), "_read_cards", wraps=mt_loaded()._read_cards) as reads:
            self.open(folder)
            QApplication.processEvents()
            self.assertEqual(model.rowCount(), len(frames))
            self.assertEqual(model.index(len(frames) - 1, 1).data(), frames[-1].name)
            self.assertTrue(model.index(0, 0).data(Qt.ItemDataRole.FontRole).bold())
            self.assertFalse(panel.track_button.isEnabled())
            self.assertEqual(model.index(0, 3).data(), "")
            self.assertIsNone(model.index(0, model.FIT_COLUMN).data(Qt.ItemDataRole.CheckStateRole))

            panel.table.selectRow(0)
            self.window.step(1)
            self.assertTrue(wait_for(self.window.frameChanged))
            self.assertEqual(self.window.frame.path, frames[1])
            self.assertTrue(model.index(1, 0).data(Qt.ItemDataRole.FontRole).bold())
            self.assertNotIn(frames[-1], [call.args[0] for call in reads.call_args_list])

            panel.table.doubleClicked.emit(model.index(len(frames) - 1, 1))
            self.assertTrue(wait_for(self.window.frameChanged))
            QApplication.processEvents()
            self.assertEqual(self.window.frame.path, frames[-1])
            self.assertEqual(panel.selected_paths(), [frames[0]])
            self.assertTrue(model.index(len(frames) - 1, 0).data(Qt.ItemDataRole.FontRole).bold())
            self.assertIn("20:00:01", model.index(len(frames) - 1, 2).data())
            self.assertNotIn(frames[len(frames) // 2], [call.args[0] for call in reads.call_args_list])
            self.assertLess(reads.call_count, len(frames) // 2)
        self.assertEqual(len(self.tracker.csv_text().splitlines()), 1)
        self.assertEqual(len(self.tracker.csv_text(include_empty=True).splitlines()), len(frames) + 1)

    def test_open_single_file_updates_panel_when_scan_finishes_later(self):
        old = write_sequence(self.dir / "old", count=3)
        self.open(self.dir / "old")
        self.mark_near(old, next(iter(old)))
        self.tracker.update_settings({"time_mode": "index"})
        self.tracker.open_panel()
        panel = self.tracker.panel
        panel.table.setFixedHeight(100)  # row 9 must scroll into view when the twelve files arrive
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            panel.new_button.click()

        frames = tuple(write_sequence(self.dir / "new", count=12))
        target = frames[8]
        release = threading.Event()

        def delayed_scan(folder):
            release.wait(timeout=5)
            return list_images(folder)

        with mock.patch("astroview_lite.window.list_images", delayed_scan):
            try:
                self.window.open_paths([target])
                self.assertTrue(wait_until(lambda: self.window.frame and self.window.frame.path == target))
                model = panel.table.model()
                self.assertEqual(model.paths, (target,))
                panel.table.selectRow(0)
                frame = self.window.frame
            finally:
                release.set()
            self.assertTrue(wait_until(lambda: self.window.file_list() == list(frames)))

        self.assertIs(self.window.frame, frame)
        self.assertEqual(model.paths, frames)
        self.assertEqual(panel.selected_paths(), [target])
        self.assertTrue(model.index(8, 0).data(Qt.ItemDataRole.FontRole).bold())
        self.assertTrue(panel.table.visualRect(model.index(8, 0)).intersects(panel.table.viewport().rect()))
        self.assertEqual(self.tracker.solution.time_of(target), 8)
        self.assertFalse(self.tracker.positions)
        panel.table.doubleClicked.emit(model.index(11, 1))
        self.assertTrue(wait_until(lambda: self.window.frame.path == frames[-1]))

    def test_panel_tracks_file_addition_and_removal_without_stepping(self):
        folder = self.dir / "seq"
        frames = list(write_sequence(folder, count=3))
        self.open(folder)
        self.tracker.open_panel()
        model = self.tracker.panel.table.model()
        current = self.window.frame
        added = folder / "frame_00.fits"
        added.write_bytes(frames[0].read_bytes())
        self.assertTrue(wait_until(lambda: added in self.window.file_list()))
        self.assertEqual(model.paths, (added, *frames))
        added.unlink()
        self.assertTrue(wait_until(lambda: added not in self.window.file_list()))
        self.assertEqual(model.paths, tuple(frames))
        self.assertIs(self.window.frame, current)
        with mock.patch.object(self.tracker, "refresh") as refresh:
            self.window._refresh_folder(announce=False)
            refresh.assert_not_called()

    def test_named_keyword_and_csv(self):
        truth = write_sequence(self.dir / "seq", count=4)
        frames = list(truth)
        for i, path in enumerate(frames):  # a mid-exposure time in seconds under another name
            with fits.open(path, mode="update") as hdul:
                hdul[0].header["TMID"] = 300.0 * i + hdul[0].header["EXPTIME"] / 2
                del hdul[0].header["DATE-OBS"]
        self.open(self.dir / "seq")
        self.tracker.update_settings({"time_mode": "key", "time_key": "tmid", "time_meaning": "mid"})
        self.mark_near(truth, frames[0])
        self.mark_near(truth, frames[1])
        solution = self.tracker.solution
        self.assertEqual((solution.basis, solution.absolute), ("time", False))
        prediction = mt.predict(solution, frames[3])
        self.assertLess(math.hypot(prediction.x - truth[frames[3]][0], prediction.y - truth[frames[3]][1]), 0.3)
        target = self.dir / "out" / "track"
        target.parent.mkdir()
        self.host.save_dialog = lambda caption, suggested, file_filter: str(target)
        written = self.tracker.export_csv()
        self.assertEqual(written, target.with_suffix(".csv"))
        lines = written.read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("序号,文件,状态,参与拟合,时刻,MJD,时刻来源,X,Y"))
        first = lines[1].split(",")
        self.assertEqual(first[:4], ["1", str(frames[0]), "单击", "是"])
        self.assertEqual(first[6], "TMID")
        diagnostic = self.tracker.csv_text(include_empty=True).splitlines()
        self.assertEqual(len(diagnostic), 5)
        self.assertEqual(diagnostic[4].split(",")[2], "预测")

    def test_sep_values_columns_and_txt_export(self):
        truth = write_sequence(self.dir / "seq", count=5)
        frames = list(truth)
        self.open(self.dir / "seq")
        self.mark_near(truth, frames[0])
        self.mark_near(truth, frames[2])
        self.tracker.track_all()
        clicked, found = self.tracker.positions[frames[0]].sep, self.tracker.positions[frames[1]].sep
        self.assertEqual((clicked["method"], found["method"]), ("extract", "winpos"))
        self.assertIsNotNone(clicked["a"])
        self.assertIsNone(found["fwhm"])
        self.assertGreater(found["snr"], 10)
        self.go(frames[0])
        self.assertIn(" · SNR ", dict(self.tracker.hud_rows())["流量"])
        self.tracker.open_panel()
        model = self.tracker.panel.table_model
        self.assertEqual(model.index(0, 6).data(), f"{clicked['flux']:.5g}")
        self.assertEqual(model.index(1, 8).data(), "—")
        self.assertIsNotNone(model.index(1, 7).data())
        self.assertFalse(self.tracker.panel.mode_button.isHidden())  # multi_target is installed
        csv = self.tracker.csv_text().splitlines()
        self.assertEqual(csv[0].split(",")[9:14], ["RA_deg", "Dec_deg", "方位角_deg", "高度角_deg", "天球坐标来源"])
        self.assertEqual(csv[0].split(",")[18:21], ["检测方式", "流量", "流量误差"])
        self.assertEqual(csv[1].split(",")[18], "提取")
        self.assertEqual(csv[1].split(",")[11:14], ["", "", ""])  # no WCS and no alt-az pointing
        txt = self.tracker.txt_text()
        self.assertTrue(txt.isascii())
        self.assertIn("# track: model auto->linear, 5 positions in the fit", txt)
        from astropy.io import ascii as astropy_ascii
        table = astropy_ascii.read(txt, format="commented_header")
        self.assertEqual(len(table), len(frames))
        self.assertEqual(list(table["method"]), ["extract", "winpos", "extract", "winpos", "winpos"])
        self.assertEqual(list(table["time_source"][:1]), ["DATE-OBS+EXPTIME/2"])
        self.assertTrue(np.isnan(table["fwhm_px"][1]))
        self.host.save_dialog = lambda caption, suggested, file_filter: str(self.dir / "track.TXT")
        written = self.tracker.export_csv()  # the old name exports TXT too, by the extension

        def without_time(text):
            return [line for line in text.splitlines() if not line.startswith("# AstroView Lite")]
        self.assertEqual(without_time(written.read_text(encoding="utf-8")), without_time(txt))

    def test_header_cache_shape_hdu_alias_and_missing_time(self):
        path = self.dir / "bad_shape.fits"
        fits.PrimaryHDU(np.zeros((10, 12), np.float32)).writeto(path)
        cache = mt.HeaderCache()
        self.assertEqual(cache.shape(path, None), (10, 12))
        for bad_w, bad_h in ((0, 10), (12, -3), (True, 10), (12, False)):
            entry = cache._entry(path, 0)
            entry["cards"] = (mt.Cards({"NAXIS1": bad_w, "NAXIS2": bad_h}), 0)
            self.assertIsNone(cache.shape(path, 0))
        # prefetch(paths, None) aliases the resolved HDU so wcs(path, 0) reuses the prefetched pointing WCS.
        calls = {"many": 0, "one": 0}
        sentinel = object()

        class FakePointing:
            def key(self):
                return ("k", 1)

            def wcs_many(self, cards_list):
                calls["many"] += 1
                return [sentinel for _ in cards_list]

            def wcs(self, cards):
                calls["one"] += 1
                return object()

        aliased = mt.HeaderCache(lambda: FakePointing())
        aliased.prefetch([path], None)
        self.assertIs(aliased.wcs(path, 0), sentinel)
        self.assertEqual(calls, {"many": 1, "one": 0})
        # prediction() short-circuits when solution.time_of(path) is None without reading headers/WCS.
        fake_sol = mock.Mock(ok=True, coords="sky", time_of=lambda _p: None)
        with mock.patch.object(aliased, "shape") as shape, mock.patch.object(aliased, "wcs") as wcs:
            self.assertIsNone(aliased.prediction(fake_sol, path, None))
            shape.assert_not_called()
            wcs.assert_not_called()

    def test_register_needs_new_host_and_centroid(self):
        context = mock.Mock(spec=["hud", "on_frame_changed", "service"])
        with self.assertRaisesRegex(RuntimeError, "0.3.0"):
            mt.register(context)
        context = mock.Mock()
        context.service.side_effect = LookupError("none")
        with self.assertRaisesRegex(RuntimeError, "sep_centroid 1.5.0"):
            mt.register(context)
        context.service.side_effect = None
        context.service.return_value = mock.Mock(spec=["measure_at", "refine_at"])  # sep_centroid 1.4.0
        with self.assertRaisesRegex(RuntimeError, "sep_centroid 1.5.0"):
            mt.register(context)


if __name__ == "__main__":
    unittest.main()
