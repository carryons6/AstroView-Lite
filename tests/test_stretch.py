import unittest
import warnings

import numpy as np

import helpers  # noqa: F401  (puts src on sys.path)
from astroview_lite.stretch import (
    LUT_SIZE, build_lut, color_table, display_limits, finite_minmax, render, sample_pixels, zscale,
)


def reference(data, limits, lut):
    low, high = limits
    t = np.clip((np.asarray(data, dtype=np.float64) - low) / (high - low), 0, 1)
    t[~np.isfinite(np.asarray(data, dtype=np.float64))] = 0
    return lut[np.floor(t * (LUT_SIZE - 1) + 0.5).astype(int)]


class RenderTests(unittest.TestCase):
    def test_linear_endpoints_and_midpoint(self):
        data = np.array([[0.0, 50.0, 100.0, -10.0, 1e9]], dtype=np.float32)
        out = render(data, (0.0, 100.0), build_lut("linear"))
        self.assertEqual(out.dtype, np.uint8)
        self.assertEqual(out[0, [0, 2, 3, 4]].tolist(), [0, 255, 0, 255])
        self.assertIn(out[0, 1], (127, 128))  # float32 rounding at the exact midpoint

    def test_non_finite_pixels(self):
        data = np.array([[np.nan, np.inf, -np.inf, 5.0]])
        out = render(data, (0.0, 10.0), build_lut("linear"))
        self.assertEqual(out.tolist(), [[0, 255, 0, 128]])
        inverted = render(data, (0.0, 10.0), build_lut("linear", invert=True))
        self.assertEqual(inverted.tolist(), [[255, 0, 255, 127]])

    def test_matches_reference_across_threaded_blocks(self):
        rng = np.random.default_rng(3)
        data = rng.normal(100, 10, (1500, 1100)).astype(np.float32)
        data[::97, ::89] = np.nan
        lut = build_lut("asinh")
        difference = np.abs(render(data, (80.0, 140.0), lut).astype(int)
                            - reference(data, (80.0, 140.0), lut).astype(int))
        # float32 work may round a value on a LUT boundary to the neighbouring level.
        self.assertLessEqual(difference.max(), 1)
        self.assertLess(np.count_nonzero(difference), data.size * 1e-4)

    def test_flipped_view_input(self):
        data = np.arange(12, dtype=np.int16).reshape(3, 4)
        out = render(data[::-1], (0.0, 11.0), build_lut("linear"))
        np.testing.assert_array_equal(out, reference(data, (0.0, 11.0), build_lut("linear"))[::-1])

    def test_narrow_window_on_large_offset_keeps_precision(self):
        data = (1e6 + np.arange(256, dtype=np.float32)).reshape(16, 16)
        out = render(data, (1e6, 1e6 + 255), build_lut("linear"))
        self.assertEqual(out.reshape(-1).tolist(), list(range(256)))

    def test_extreme_float64_range(self):
        data = np.array([[-1e308, 0.0, 1e308]])
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            out = render(data, (-1e308, 1e308), build_lut("linear"))
        self.assertEqual(out.tolist(), [[0, 128, 255]])

    def test_integer_types(self):
        for dtype in (np.uint8, np.int16, np.uint16, np.int32, np.int64):
            data = np.array([[0, 10, 20]], dtype=dtype)
            self.assertEqual(render(data, (0.0, 20.0), build_lut("linear")).tolist(), [[0, 128, 255]])


class LimitTests(unittest.TestCase):
    def test_constant_image_gets_valid_range(self):
        data = np.full((10, 10), 7.0)
        low, high = display_limits(data, sample_pixels(data), "zscale")
        self.assertLess(low, high)
        self.assertTrue(np.all(render(data, (low, high), build_lut("linear")) == 0))

    def test_empty_image(self):
        data = np.full((4, 4), np.nan)
        self.assertEqual(display_limits(data, sample_pixels(data), "99"), (0.0, 1.0))
        self.assertIsNone(finite_minmax(data))

    def test_minmax_is_exact(self):
        data = np.zeros((2000, 1500), dtype=np.float32)
        data[1234, 567] = 42.0
        data[3, 4] = -3.0
        data[5, 6] = np.inf
        self.assertEqual(display_limits(data, sample_pixels(data), "minmax"), (-3.0, 42.0))

    def test_percentile(self):
        data = np.arange(10001, dtype=np.float64).reshape(1, -1)
        low, high = display_limits(data, sample_pixels(data), "99")
        self.assertAlmostEqual(low, 50.0)
        self.assertAlmostEqual(high, 9950.0)

    def test_sparse_finite_pixels_are_found(self):
        data = np.full((1000, 1000), np.nan, dtype=np.float32)
        data[10, 10] = 5.0
        self.assertEqual(sample_pixels(data, size=1000).tolist(), [5.0])

    def test_zscale_matches_astropy(self):
        from astropy.visualization import ZScaleInterval
        rng = np.random.default_rng(1)
        values = rng.normal(1000, 20, 50_000)
        values[:500] = 60_000  # saturated stars must not stretch the range
        rng.shuffle(values)
        np.testing.assert_allclose(zscale(values), ZScaleInterval().get_limits(values), rtol=1e-9)


class LutTests(unittest.TestCase):
    def test_all_stretches_are_monotonic_and_full_range(self):
        sample = np.random.default_rng(2).normal(0.3, 0.1, 10_000)
        for name in ("linear", "sqrt", "log", "asinh", "histeq"):
            lut = build_lut(name, sample=sample, limits=(0.0, 1.0))
            self.assertEqual(lut.shape, (LUT_SIZE,), name)
            self.assertTrue(np.all(np.diff(lut.astype(int)) >= 0), name)
            self.assertEqual((lut[0], lut[-1]), (0, 255), name)


class ColorTableTests(unittest.TestCase):
    def test_default_is_identity(self):
        self.assertEqual(color_table(), [0xFF000000 | i * 0x010101 for i in range(256)])

    def test_contrast_and_bias(self):
        steep = color_table(3.0, 0.5)  # entry i becomes 3 i - 255: exact, no rounding ties
        self.assertEqual(steep[0] & 0xFF, 0)
        self.assertEqual(steep[100] & 0xFF, 45)
        self.assertEqual(steep[120] & 0xFF, 105)
        self.assertEqual(steep[200] & 0xFF, 255)
        brighter = color_table(1.0, 0.3)
        self.assertEqual(brighter[0] & 0xFF, 51)  # 0.2 * 255
        self.assertTrue(all(value >> 24 == 0xFF for value in brighter))  # opaque grey


if __name__ == "__main__":
    unittest.main()
