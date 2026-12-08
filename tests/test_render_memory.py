import gc
from concurrent.futures import CancelledError
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np

from helpers import application
from PySide6.QtGui import QImage

from astroview_lite.canvas import ImageCanvas
from astroview_lite.display import DisplaySettings, build_pyramid, render_frame
from astroview_lite.loader import Frame
from astroview_lite.pipeline import FrameKey, Result, ResultCache
from astroview_lite.stretch import build_lut, render, sample_pixels


def gray_pixels(image):
    rows = np.frombuffer(image.constBits(), dtype=np.uint8).reshape(image.height(), image.bytesPerLine())
    return rows[:, :image.width()]


class PyramidTests(unittest.TestCase):
    def test_exact_box_averages_and_odd_edges_at_every_level(self):
        rng = np.random.default_rng(42)
        for height, width in ((2, 1024), (513, 255), (1, 257), (259, 1), (301, 511)):
            with self.subTest(width=width, height=height):
                source = rng.integers(0, 256, (height, width), dtype=np.uint8)
                source[-1, -1] = 255
                image = QImage(source.data, width, height, width, QImage.Format.Format_Grayscale8).copy()
                expected = source
                levels = build_pyramid(image)
                for level in levels[1:]:
                    h, w = expected.shape
                    # Repeat the final unpaired sample to keep it fully weighted.
                    padded = np.pad(expected, ((0, h % 2), (0, w % 2)), mode="edge")
                    blocks = padded.reshape((h + 1) // 2, 2, (w + 1) // 2, 2)
                    expected = ((blocks.sum(axis=(1, 3)) + 2) // 4).astype(np.uint8)
                    np.testing.assert_array_equal(gray_pixels(level), expected)

    def test_isolated_final_row_column_and_corner_remain_visible(self):
        source = np.zeros((259, 257), np.uint8)
        source[-1, 0] = source[0, -1] = source[-1, -1] = 255
        image = QImage(source.data, 257, 259, 257, QImage.Format.Format_Grayscale8).copy()
        levels = build_pyramid(image)
        reduced = gray_pixels(levels[1])
        self.assertEqual((reduced[-1, 0], reduced[0, -1], reduced[-1, -1]), (128, 128, 255))

    def test_qt_owned_pixels_survive_cache_eviction_and_palette_change(self):
        app = application()
        canvas = ImageCanvas()
        self.addCleanup(canvas.close)
        data = np.random.default_rng(6).integers(0, 256, (300, 401), dtype=np.uint8)
        frame = Frame(Path("visible.fits"), "fits", 401, 300, "uint8", data=data)
        settings = DisplaySettings(limits=(0.0, 255.0))
        cache = ResultCache(max_entries=1)
        key = FrameKey.of(frame.path, None, 0)
        result = Result(frame, render_frame(frame, settings), settings)
        cache.put(key, result)
        canvas.resize(401, 300)
        canvas.show()
        canvas.set_levels(result.rendered.levels)
        canvas.actual_size()
        replacement = Frame(Path("next.fits"), "fits", 1, 1, "uint8", data=data[:1, :1])
        following = Result(replacement, render_frame(replacement, settings), settings)
        cache.put(FrameKey.of(replacement.path, None, 0), following)
        self.assertNotIn(key, cache)
        del result, frame
        gc.collect()
        app.processEvents()
        for inverted in (False, True):
            table = [0xFF000000 | (255 - i if inverted else i) * 0x010101 for i in range(256)]
            canvas.set_color_table(table)
            shot = canvas.grab().toImage().convertToFormat(QImage.Format.Format_Grayscale8)
            expected = 255 - data[::-1] if inverted else data[::-1]
            np.testing.assert_array_equal(gray_pixels(shot), expected)


class SparseAndCancelledTests(unittest.TestCase):
    @patch("astroview_lite.stretch._CHUNK_PIXELS", 31)
    def test_sparse_fallback_scans_strided_plane_with_sample_cap(self):
        data = np.full((83, 91), np.nan, np.float32).T
        self.assertFalse(data.flags.c_contiguous)
        self.assertEqual(sample_pixels(data, size=3).size, 0)
        data[-1, -1] = 80
        np.testing.assert_array_equal(sample_pixels(data, size=3), [80])
        data[4:14, 1] = np.arange(10)
        sample = sample_pixels(data, size=3)
        np.testing.assert_array_equal(sample, [0, 5, 80])

    @patch("astroview_lite.stretch._CHUNK_PIXELS", 31)
    def test_sparse_sampling_interrupts_between_blocks(self):
        counter = iter((False, False, False, True))
        with self.assertRaises(CancelledError):
            sample_pixels(np.full((64, 64), np.nan), size=3, cancelled=lambda: next(counter))

    @patch("astroview_lite.stretch._CHUNK_PIXELS", 8)
    @patch("astroview_lite.stretch._THREADS", 1)
    def test_cancelled_stretch_leaves_later_rows_untouched(self):
        data = np.zeros((4, 8), np.uint16)
        out = np.full(data.shape, 127, dtype=np.uint8)
        counter = iter((False, False, True))
        with self.assertRaises(CancelledError):
            render(data, (0.0, 255.0), build_lut("linear"), out=out, cancelled=lambda: next(counter))
        self.assertTrue(np.all(out[0] == 0))
        self.assertTrue(np.all(out[1:] == 127))

    def test_cancelled_pyramid_and_frame_propagate(self):
        image = QImage(512, 512, QImage.Format.Format_Grayscale8)
        counter = iter((False, True))
        with self.assertRaises(CancelledError):
            build_pyramid(image, cancelled=lambda: next(counter))
        raster = Frame(Path("file.png"), "raster", 512, 512, "PNG", image=image)
        with self.assertRaises(CancelledError):
            render_frame(raster, DisplaySettings(), cancelled=lambda: True)


if __name__ == "__main__":
    unittest.main()
