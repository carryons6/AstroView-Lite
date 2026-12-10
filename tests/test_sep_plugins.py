"""The SEP example plugins: sep_base (provides SEP) and sep_centroid (Q, click, green circle)."""
import importlib.util
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from astropy.io import fits
import numpy as np

from helpers import application, wait_for
from astroview_lite.plugins import PluginHost
from astroview_lite.window import MainWindow

application()
from PySide6.QtCore import QEvent, QPointF, QSettings, Qt  # noqa: E402
from PySide6.QtGui import QImage, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

try:
    import sep
except ImportError:  # the core viewer does not need it
    sep = None

EXAMPLES = Path(__file__).resolve().parents[1] / "plugin-examples"
LOGGER = "astroview_lite.plugins"


def setUpModule():
    if not EXAMPLES.exists():
        raise unittest.SkipTest("Optional plugin examples are not present in this checkout")


def load_example(name):
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / name / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def star(shape, x, y, sigma, flux=5000.0, background=100.0, noise=2.0, seed=1):
    """Gaussian star centred on zero-based pixel position (x, y), plus noise."""
    yy, xx = np.mgrid[:shape[0], :shape[1]]
    image = background + flux / (2 * np.pi * sigma ** 2) * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * sigma ** 2))
    return (image + np.random.default_rng(seed).normal(0, noise, shape)).astype(np.float32)


def click(widget, point: QPointF) -> None:
    left = Qt.MouseButton.LeftButton
    for kind, buttons in ((QEvent.Type.MouseButtonPress, left), (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
        event = QMouseEvent(kind, QPointF(point), QPointF(widget.mapToGlobal(point.toPoint())), left, buttons,
                            Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(widget, event)


@unittest.skipIf(sep is None, "sep is not installed")
class MeasureTests(unittest.TestCase):
    """sep_centroid.measure() on synthetic stars."""

    @classmethod
    def setUpClass(cls):
        cls.measure = staticmethod(load_example("sep_centroid").measure)

    def test_centroid_is_found_from_an_offset_click(self):
        rng = np.random.default_rng(7)
        for sigma in (1.2, 2.5):
            for seed in range(10):
                x, y = 50 + rng.uniform(-0.5, 0.5), 40 + rng.uniform(-0.5, 0.5)
                data = star((80, 100), x, y, sigma, seed=seed)
                result = self.measure(sep, data, x + 2.0, y - 1.5)
                self.assertTrue(result.ok, result.reason)
                self.assertLess(np.hypot(result.x - x, result.y - y), 0.05, (sigma, seed))
                self.assertAlmostEqual(result.r50, 1.1774 * sigma, delta=0.1 * 1.1774 * sigma)

    def test_circle_grows_with_the_star(self):
        small = self.measure(sep, star((80, 80), 40.2, 39.7, 1.2), 40, 40).r50
        large = self.measure(sep, star((80, 80), 40.2, 39.7, 2.5), 40, 40).r50
        self.assertAlmostEqual(large / small, 2.5 / 1.2, delta=0.25)
        big = self.measure(sep, star((200, 200), 100.2, 99.6, 9.0, flux=2e5), 103, 98)  # needs the large cutout
        self.assertLess(np.hypot(big.x - 100.2, big.y - 99.6), 0.1)
        self.assertAlmostEqual(big.r50, 1.1774 * 9.0, delta=1.0)
        self.assertEqual(big.cutout, 97)

    def test_awkward_data(self):
        data = star((60, 60), 30.3, 29.7, 2.0)
        data[25:27, 20:40] = np.nan  # blank pixels next to the star
        result = self.measure(sep, data, 31, 29)
        self.assertLess(np.hypot(result.x - 30.3, result.y - 29.7), 0.1)
        for converted in (data.astype(">f8"), star((60, 60), 30.3, 29.7, 2.0).astype(np.int16),
                          star((60, 60), 30.3, 29.7, 2.0, noise=0.0)):
            result = self.measure(sep, converted, 31, 29)
            self.assertLess(np.hypot(result.x - 30.3, result.y - 29.7), 0.1)
        edge = self.measure(sep, star((60, 60), 1.2, 30.4, 1.5), 1, 30)  # cut by the edge
        self.assertLess(np.hypot(edge.x - 1.2, edge.y - 30.4), 0.5)

    def test_full_width_native_float64_cutout_preserves_source(self):
        x, y = 14.3, 12.1
        original = star((25, 29), x, y, 2.0, flux=20_000).astype(np.float64)
        original[0, 0] = np.nan
        for writable in (False, True):
            with self.subTest(writable=writable):
                data = original.copy()
                data.flags.writeable = writable
                result = self.measure(sep, data, 14, 12)
                self.assertLess(np.hypot(result.x - x, result.y - y), 0.05)
                np.testing.assert_array_equal(data, original)

    def test_nothing_there(self):
        for data, x, y, reason in ((star((60, 60), 30, 30, 2.0, flux=0.0), 30, 30, "未检测到源"),
                                   (star((80, 80), 40, 40, 1.5), 40, 25, "超过"),
                                   (np.full((60, 60), np.nan, np.float32), 30, 30, "有限像素"),
                                   (np.zeros((3, 60), np.float32), 30, 1, "切片过小")):
            result = self.measure(sep, data, x, y)
            self.assertFalse(result.ok)
            self.assertIn(reason, result.reason)
            self.assertIsNone(result.x)
            self.assertIsNone(result.snr)

    def test_refine_starts_winpos_at_a_known_position(self):
        refine = load_example("sep_centroid").refine
        data = star((80, 100), 50.3, 40.6, 1.5)
        for start in ((51.2, 39.9), (49.5, 41.4)):
            result = refine(sep, data, *start, r50=1.77)
            self.assertTrue(result.ok, result.reason)
            self.assertLess(np.hypot(result.x - 50.3, result.y - 40.6), 0.05)
            self.assertTrue(result.winpos_converged and result.snr > 50)
        self.assertEqual(refine(sep, data, 51, 40).r50, 1.5)  # the default window
        # A faint source that extraction misses.
        faint = star((100, 120), 60.3, 50.6, 1.5, flux=120, noise=2.0, seed=3)
        self.assertFalse(self.measure(sep, faint, 61, 50).ok)
        found = refine(sep, faint, 61, 50.1, r50=1.77)
        self.assertTrue(found.ok, found.reason)
        self.assertLess(np.hypot(found.x - 60.3, found.y - 50.6), 0.5)
        # Nothing there, too far, outside.
        for seed in range(5):
            empty = refine(sep, star((60, 60), 30, 30, 1.5, flux=0.0, seed=seed), 30, 30, r50=1.5)
            self.assertFalse(empty.ok)  # no signal, too faint, or the window wandered off
            self.assertTrue(any(word in empty.reason for word in ("信号", "信噪比", "超过")), empty.reason)
        far = refine(sep, data, 50.3 + 3, 40.6, r50=1.77, max_offset=1.0)
        self.assertFalse(far.ok)
        self.assertIn("超过 1 px", far.reason)
        self.assertIn("图像范围之外", refine(sep, data, -3, 40).reason)

    def test_extract_threshold_on_weak_star(self):
        # Peak signal is 2.5 times the injected rms, prior to convolution.
        yy, xx = np.mgrid[:65, :65]
        data = (np.random.default_rng(45).normal(100., 1., xx.shape)
                + 2.5 * np.exp(-((xx - 32.25)**2 + (yy - 32.5)**2) / (2 * 0.85**2))).astype("f4")
        faint = self.measure(sep, data, 32, 32)
        self.assertFalse(faint.ok)
        self.assertIn("阈值 3.0σ", faint.reason)
        detected = self.measure(sep, data, 32, 32, {"detect_sigma": 2})
        self.assertTrue(detected.ok, detected.reason)
        self.assertLess(math.hypot(detected.x - 32.25, detected.y - 32.5), 1)

    def test_winpos_modes_and_rejected_solution(self):
        data = star((65, 65), 32.3, 31.7, 2)
        real = sep.winpos
        for settings in ({"winpos_factor": 1.3}, {"winpos_mode": "fixed", "winpos_sigma": 0.3}):
            with mock.patch.object(sep, "winpos", wraps=real) as call:
                m = self.measure(sep, data, 32, 32, settings)
            self.assertTrue(m.winpos_converged)
            expected = 1.3 * m.r50 if "winpos_factor" in settings else 0.3
            self.assertEqual(float(call.call_args.args[3][0]), expected)
            self.assertEqual(call.call_args.kwargs["minsig"], 0.0)
        def wandering(_data, ox, oy, sig, **kw):
            self.detection_xy = (float(ox[0]) + 16, float(oy[0]) + 16)
            return ox + 60, oy, np.array([0])
        with mock.patch.object(sep, "winpos", side_effect=wandering):
            m = self.measure(sep, data, 32, 32)
        self.assertFalse(m.winpos_converged)
        self.assertEqual((m.x, m.y), self.detection_xy)
        with mock.patch.object(sep, "winpos", side_effect=ValueError("invalid window")):
            fallback = self.measure(sep, data, 32, 32)
        self.assertTrue(fallback.ok)
        self.assertFalse(fallback.winpos_converged)
        self.assertEqual((fallback.x, fallback.y), self.detection_xy)

    def test_photometry_and_zero_origin_wcs(self):
        from astropy.wcs import WCS
        data = star((101, 101), 50.1, 49.8, 2, flux=9000)
        wcs = WCS(naxis=2)
        wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
        wcs.wcs.crval, wcs.wcs.crpix, wcs.wcs.cdelt = [130, 23], [51, 51], [-0.001, 0.002]
        m = self.measure(sep, data, 50, 50, wcs=wcs)
        self.assertTrue(m.ok)
        self.assertEqual(m.fwhm, 2 * m.r50)
        self.assertTrue(m.a >= m.b > 0 and -90 <= m.theta <= 90)
        self.assertTrue(m.npix > 0 and m.n_sources >= 1 and m.peak > 100 and m.elapsed_ms > 0)
        flux, err, _ = sep.sum_circle(data.astype("f8") - m.background, [m.x], [m.y], [m.radius()], err=m.rms)
        np.testing.assert_allclose([m.flux, m.flux_err, m.snr], [flux[0], err[0], flux[0]/err[0]], rtol=1e-10)
        np.testing.assert_allclose((m.ra, m.dec), wcs.all_pix2world([[m.x, m.y]], 0)[0], atol=1e-10, rtol=0)
        self.assertIsNone(self.measure(sep, data, 50, 50).ra)

    def test_extract_and_aperture_receive_advanced_parameters(self):
        data = star((65, 65), 32.3, 31.7, 2, flux=12000)
        params = dict(filter_kernel=False, minarea=5, deblend_nthresh=9, deblend_cont=0.07,
                      radius_per_r50=2.0, min_radius=9.0)
        with mock.patch.object(sep, "extract", wraps=sep.extract) as find, \
                mock.patch.object(sep, "sum_circle", wraps=sep.sum_circle) as aperture:
            m = self.measure(sep, data, 32, 32, params)
        self.assertTrue(m.ok, m.reason)
        call = find.call_args.kwargs
        self.assertEqual((call["filter_kernel"], call["minarea"], call["deblend_nthresh"], call["deblend_cont"]),
                         (None, 5, 9, 0.07))
        self.assertEqual(m.radius(), 9.0)
        self.assertEqual(aperture.call_args.args[3][0], m.radius())
        self.assertEqual(aperture.call_args.kwargs["err"], m.rms)
        self.assertIsNone(aperture.call_args.kwargs["gain"])


@unittest.skipIf(sep is None, "sep is not installed")
class CentroidPluginTests(unittest.TestCase):
    """Both plugins loaded into a window from plugin-examples."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(700, 500)
        self.window.show()
        self.canvas = self.window.canvas
        self.host = PluginHost(self.window, self.settings)
        self.host.load([EXAMPLES])
        self.measure_action, self.clear_action = self.host.get("sep_centroid").actions

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def open(self, path):
        self.window.open_paths([path])
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def at(self, x, y):
        """Widget position of zero-based FITS pixel position (x, y)."""
        return self.canvas.image_to_widget(QPointF(x + 0.5, self.window.frame.height - y - 0.5))

    def test_loaded_with_defaults(self):
        self.assertIn("sep_base", self.host.loaded())
        self.assertIn("sep_centroid", self.host.loaded())
        self.assertEqual(self.host.get("sep_base").actions, [])
        self.assertIs(self.host.service("sep"), sep)
        self.assertEqual(self.measure_action.shortcut().toString(), "Q")
        self.assertTrue((EXAMPLES / "sep_base" / "licenses" / "LGPL_LICENSE.txt").is_file())

    def test_measure_at_draws_nothing_and_takes_a_search_distance(self):
        api = self.host.service("sep_centroid")
        self.open(self.write_fits(star((80, 100), 40.3, 30.6, 1.5)))
        other = star((60, 60), 20.2, 25.7, 2.0)  # any frame, not only the one shown
        result = api.measure_at(other, 21, 25)
        self.assertTrue(result.ok, result.reason)
        self.assertLess(np.hypot(result.x - 20.2, result.y - 25.7), 0.05)
        self.assertEqual(dict(result.params), api.params())  # the current parameters
        self.assertIsNone(api.last())
        self.assertEqual(self.canvas.overlay("sep_centroid"), [])
        far = api.measure_at(other, 20.2 + 12, 25.7)
        self.assertFalse(far.ok)
        self.assertIn("超过", far.reason)
        self.assertTrue(api.measure_at(other, 20.2 + 12, 25.7, max_offset=15).ok)
        self.assertEqual(api.measure_at(other, 20, 25, max_offset=1e6).params["max_offset"], 100.0)
        self.assertEqual(api.measure_at(other, 20, 25, max_offset=0).params["max_offset"], 1.0)
        self.assertEqual(api.params()["max_offset"], 8.0)  # the saved parameters are unchanged
        refined = api.refine_at(other, 21, 25, r50=2.4)
        self.assertTrue(refined.ok, refined.reason)
        self.assertLess(np.hypot(refined.x - 20.2, refined.y - 25.7), 0.05)
        self.assertIsNone(api.last())
        self.assertEqual(self.canvas.overlay("sep_centroid"), [])

    def write_fits(self, data, name="img.fits"):
        path = self.dir / name
        fits.PrimaryHDU(np.asarray(data, np.float32)).writeto(path)
        return path

    def test_atomic_settings_repaired_persistence_and_subscription(self):
        api = self.host.service("sep_centroid")
        defaults = api.params()
        self.assertEqual({s.name for s in api.specs()}, set(defaults))
        events = []
        stop = api.subscribe(events.append)
        with self.assertRaises(ValueError):
            api.set_params({"detect_sigma": 2, "minarea": False})
        with self.assertRaises(ValueError):
            api.set_params({"small_half": 80})
        self.assertEqual(api.params(), defaults)
        self.assertEqual(events, [])
        api.set_params({"detect_sigma": 2, "filter_kernel": False})
        self.assertEqual(events, ["params"])
        stop()
        self.settings.sync()
        def restored():
            saved = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
            other = MainWindow(saved)
            self.addCleanup(other.close)
            host = PluginHost(other, saved)
            host.load([EXAMPLES])
            return host.service("sep_centroid")
        self.assertEqual(restored().params(), api.params())
        key = "plugins/sep_centroid/measurement/v1"
        self.settings.setValue(key, json.dumps({"minarea": 99, "detect_sigma": 900, "filter_kernel": "false"}))
        self.settings.sync()
        with self.assertLogs("astroview_lite.sep_centroid", "WARNING"):
            repaired = restored().params()
        self.assertEqual(repaired, defaults | {"minarea": 99})
        api.reset()
        self.assertEqual(events, ["params"])

    def test_remeasurement_preserves_earlier_circles_and_each_frame_keeps_its_own(self):
        api = self.host.service("sep_centroid")
        data = star((85, 100), 25.3, 23.6, 2, flux=2000) + star((85, 100), 67.2, 59.4, 2, flux=1200)
        path = self.dir / "two.fits"
        fits.writeto(path, data)
        self.open(path)
        for x,y in ((25, 24), (67, 59)):
            self.measure_action.trigger()
            point = self.at(x, y)
            hud = dict(self.canvas.hud_rects()).get("sep_hud")
            if hud is not None and hud.contains(point):
                self.host.get("sep_hud").actions[0].trigger()  # W reveals a star under the panel
            click(self.canvas, point)
        first, second = self.canvas.overlay("sep_centroid")
        original = api.last()
        self.assertTrue(original.ok)
        with self.assertRaises(TypeError):
            original.params["detect_sigma"] = 50
        events = []
        api.subscribe(events.append)
        api.set_params({"detect_sigma": 50})
        self.assertFalse(api.remeasure().ok)
        self.assertEqual(self.canvas.overlay("sep_centroid"), [first])
        self.assertEqual(original.params["detect_sigma"], 3.0)
        api.reset()
        self.assertEqual(api.remeasure().x, original.x)
        self.assertEqual(self.canvas.overlay("sep_centroid"), [first, second])
        self.assertEqual(events, ["params", "result", "params", "result"])
        remeasured = api.last()
        other = self.dir / "other.fits"
        fits.writeto(other, data)
        self.open(other)
        self.assertIsNone(api.last())
        self.assertIsNone(api.remeasure())
        self.assertEqual(events[-1], "cleared")
        self.assertEqual(self.canvas.overlay("sep_centroid"), [])
        self.measure_action.trigger()
        click(self.canvas, self.at(25, 24))
        on_other, = self.canvas.overlay("sep_centroid")
        # Back on the first file: its circles and its last result return (since 1.2.0).
        self.open(path)
        self.assertEqual(self.canvas.overlay("sep_centroid"), [first, second])
        self.assertIs(api.last(), remeasured)
        self.assertEqual(events[-1], "result")
        api.set_params({"detect_sigma": 50})
        self.assertFalse(api.remeasure().ok)  # replaces only this file's last circle
        self.assertEqual(self.canvas.overlay("sep_centroid"), [first])
        api.reset()
        api.remeasure()
        self.clear_action.trigger()  # clears this file only
        self.assertEqual(self.canvas.overlay("sep_centroid"), [])
        self.assertIsNone(api.last())
        self.open(other)
        self.assertEqual(self.canvas.overlay("sep_centroid"), [on_other])
        self.assertTrue(api.last().ok)
        self.open(path)
        self.assertEqual(self.canvas.overlay("sep_centroid"), [])
        self.assertIsNone(api.last())

    def test_press_click_circle(self):
        x, y = 60.3, 25.6  # low in the file: drawn in the lower part of the screen
        path = self.dir / "star.fits"
        fits.PrimaryHDU(star((80, 120), x, y, 2.0)).writeto(path)
        self.open(path)
        self.measure_action.trigger()
        self.assertTrue(self.canvas.is_picking())
        self.assertIn("Q", self.canvas.pick_prompt())
        click(self.canvas, self.at(x - 2, y + 1.5))
        self.assertFalse(self.canvas.is_picking())
        circle, = self.canvas.overlay("sep_centroid")
        self.assertAlmostEqual(circle.x, x + 0.5, delta=0.05)
        self.assertAlmostEqual(circle.y, 80 - y - 0.5, delta=0.05)
        self.assertAlmostEqual(circle.radius, 3 * 1.1774 * 2.0, delta=0.8)
        self.assertEqual(circle.color.name(), "#33dd55")
        self.assertEqual(self.canvas.toast(), "")  # only the circle
        # Empty sky: a message and no circle.
        self.measure_action.trigger()
        click(self.canvas, self.at(15, 60))
        self.assertEqual(self.canvas.toast(), "此处未找到目标")
        self.assertEqual(len(self.canvas.overlay("sep_centroid")), 1)
        # The key again cancels; clearing removes the circles.
        self.measure_action.trigger()
        self.measure_action.trigger()
        self.assertFalse(self.canvas.is_picking())
        self.clear_action.trigger()
        self.assertEqual(self.canvas.overlay("sep_centroid"), [])

    def test_ordinary_images_are_refused(self):
        image = QImage(20, 10, QImage.Format.Format_RGB32)
        image.fill(0xFF000000)
        path = self.dir / "photo.png"
        image.save(str(path))
        self.open(path)
        self.measure_action.trigger()
        self.assertFalse(self.canvas.is_picking())
        self.assertEqual(self.canvas.toast(), "质心测量只适用于 FITS 图像")


class MissingSepTests(unittest.TestCase):
    """The viewer and independent plugins keep working without SEP."""

    def test_dependants_are_not_loaded(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = QSettings(str(Path(tmp.name) / "settings.ini"), QSettings.Format.IniFormat)
        window = MainWindow(settings)
        self.addCleanup(window.close)
        host = PluginHost(window, settings)
        with mock.patch.dict(sys.modules, {"sep": None}), self.assertLogs(LOGGER, "WARNING"):
            host.load([EXAMPLES])
        self.assertEqual(host.get("sep_base").status, "failed")
        self.assertIn("找不到 SEP", host.get("sep_base").error)
        self.assertEqual(host.get("sep_centroid").status, "failed")
        self.assertIn("依赖插件 sep_base 未能加载", host.get("sep_centroid").error)
        self.assertCountEqual(host.loaded(), ["hud_manager", "image_stack", "observatory_sites", "png_export"])


if __name__ == "__main__":
    unittest.main()
