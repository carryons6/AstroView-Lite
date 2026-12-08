from concurrent.futures import CancelledError
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from astropy.io import fits
import numpy as np

from helpers import application, wait_for, wait_until
from astroview_lite import pipeline as pipeline_module
from astroview_lite.display import DisplaySettings, render_frame
from astroview_lite.loader import LoadError
from astroview_lite.pipeline import FrameKey, FramePipeline, Result, ResultCache

application()
from PySide6.QtGui import QImage  # noqa: E402


class _Fake:
    """Stands in for a Result in cache tests."""

    def __init__(self, nbytes):
        self.nbytes = nbytes


def key(name):
    return FrameKey(Path(name), None, 0, None)


class CacheTests(unittest.TestCase):
    def test_least_recently_used_goes_first_but_pinned_stays(self):
        cache = ResultCache(max_bytes=1000, max_entries=3)
        for name in "abc":
            cache.put(key(name), _Fake(100))
        cache.pinned = key("a")
        cache.get(key("b"))  # b is now the most recent
        cache.put(key("d"), _Fake(100))
        self.assertNotIn(key("c"), cache)  # oldest unpinned entry
        self.assertIn(key("a"), cache)
        self.assertEqual(len(cache), 3)

    def test_byte_limit(self):
        cache = ResultCache(max_bytes=250, max_entries=10)
        cache.put(key("a"), _Fake(100))
        cache.put(key("b"), _Fake(100))
        cache.put(key("c"), _Fake(100))
        self.assertEqual([k.path.name for k in cache._items], ["b", "c"])
        cache.pinned = key("c")
        cache.put(key("huge"), _Fake(1000))  # over the limit on its own: everything else goes
        self.assertEqual(sorted(k.path.name for k in cache._items), ["c", "huge"])

    def test_discard_by_path(self):
        cache = ResultCache()
        cache.put(FrameKey(Path("x"), None, 0, None), _Fake(1))
        cache.put(FrameKey(Path("x"), 1, 2, None), _Fake(1))
        cache.put(key("y"), _Fake(1))
        cache.discard(Path("x"))
        self.assertEqual(len(cache), 1)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.pipeline = FramePipeline()
        self.shown = []
        self.pipeline.shown.connect(lambda payload, result: self.shown.append((payload, result)))
        self.loads = []
        real_load = pipeline_module.load

        def counting_load(*args):
            self.loads.append(Path(args[0]).name)
            return real_load(*args)

        patcher = mock.patch.object(pipeline_module, "load", counting_load)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pipeline.shutdown()
        self._tmp.cleanup()

    def fits_file(self, name, value=1.0):
        path = self.dir / name
        fits.PrimaryHDU(np.random.default_rng(int(value)).normal(value, 1, (20, 30))).writeto(path)
        return path

    def wait_shown(self):
        self.assertTrue(wait_for(self.pipeline.shown), "no answer")
        return self.shown[-1]

    def test_cached_frame_is_answered_without_loading_again(self):
        path = self.fits_file("a.fits")
        settings = DisplaySettings()
        self.assertFalse(self.pipeline.request(path, None, 0, settings, "first"))
        payload, result = self.wait_shown()
        self.assertEqual(payload, "first")
        self.assertEqual(result.frame.path, path)
        self.assertEqual(result.rendered.levels[0].format(), QImage.Format.Format_Indexed8)
        self.assertTrue(self.pipeline.request(path, None, 0, settings, "again"))
        self.assertEqual(len(self.shown), 1, "cached answers still arrive on a later event-loop turn")
        payload, cached = self.wait_shown()
        self.assertEqual(payload, "again")
        self.assertIs(cached, result)
        self.assertEqual(self.loads, ["a.fits"])

    def test_new_settings_rerender_cached_pixels(self):
        path = self.fits_file("a.fits")
        self.pipeline.request(path, None, 0, DisplaySettings())
        first = self.wait_shown()[1]
        self.assertFalse(self.pipeline.request(path, None, 0, DisplaySettings("asinh")))
        second = self.wait_shown()[1]
        self.assertIs(second.frame, first.frame)
        self.assertEqual(second.settings.stretch, "asinh")
        self.assertEqual(self.loads, ["a.fits"])

    def test_settings_changed_while_loading(self):
        path = self.fits_file("a.fits")
        self.pipeline.request(path, None, 0, DisplaySettings(), "old")
        self.pipeline.request(path, None, 0, DisplaySettings(invert=True), "new")
        payload, result = self.wait_shown()
        self.assertEqual(payload, "new")
        self.assertTrue(result.settings.invert)
        self.assertEqual(len(self.shown), 1)
        self.assertEqual(self.loads, ["a.fits"])

    def test_newest_request_wins(self):
        a, b, c = (self.fits_file(n, v) for n, v in (("a.fits", 1), ("b.fits", 2), ("c.fits", 3)))
        for path in (a, b, c):
            self.pipeline.request(path, None, 0, DisplaySettings(), path.name)
        self.assertEqual(self.wait_shown()[0], "c.fits")
        self.assertTrue(wait_until(lambda: not self.pipeline.pending, 2000))
        self.assertEqual([p for p, _ in self.shown], ["c.fits"])

    def test_fixed_limits_override_interval(self):
        path = self.fits_file("a.fits")
        self.pipeline.request(path, None, 0, DisplaySettings(limits=(-5.0, 7.0)))
        self.assertEqual(self.wait_shown()[1].rendered.limits, (-5.0, 7.0))

    def test_read_ahead_fills_the_cache_and_skips_broken_files(self):
        a, b = self.fits_file("a.fits"), self.fits_file("b.fits", 2)
        broken = self.dir / "broken.fits"
        broken.write_bytes(b"nonsense" * 50)
        settings = DisplaySettings()
        self.pipeline.request(a, None, 0, settings)
        self.wait_shown()
        self.pipeline.read_ahead([(broken, None, 0), (b, None, 0)], settings)
        self.assertTrue(wait_until(lambda: self.pipeline.is_ready(b, None, 0, settings)))
        self.pipeline.read_ahead([(broken, None, 0), (b, None, 0)], settings)
        self.assertTrue(wait_until(lambda: not self.pipeline._running and not self.pipeline._ahead, 2000))
        self.assertEqual(self.loads.count("broken.fits"), 1, "a failed read-ahead is not retried")
        # Asking to see it still reports the problem.
        self.pipeline.request(broken, None, 0, settings)
        self.assertIsInstance(self.wait_shown()[1], LoadError)

    def test_rewritten_file_is_read_again(self):
        path = self.fits_file("a.fits")
        self.pipeline.request(path, None, 0, DisplaySettings())
        self.wait_shown()
        path.unlink()
        fits.PrimaryHDU(np.zeros((5, 5))).writeto(path)
        self.assertFalse(self.pipeline.request(path, None, 0, DisplaySettings()))
        self.assertEqual(self.wait_shown()[1].frame.width, 5)

    def test_huge_frames_are_not_read_ahead(self):
        a, b = self.fits_file("a.fits"), self.fits_file("b.fits", 2)
        self.pipeline.request(a, None, 0, DisplaySettings())
        self.wait_shown()
        self.pipeline.cache.max_bytes = self.pipeline.cache.size_of(self.pipeline.cache.pinned)
        self.pipeline.read_ahead([(b, None, 0)], DisplaySettings())
        self.assertEqual(self.pipeline._ahead, [])

    def test_raster_nbytes_deduplicates_shared_qimage_and_counts_converted(self):
        rgb32 = QImage(64, 32, QImage.Format.Format_RGB32)
        rgb32.fill(0xFF112233)
        same_frame = pipeline_module.Frame(self.dir / "same.png", "raster", 64, 32, "PNG", image=rgb32)
        same_rendered = render_frame(same_frame, DisplaySettings())
        same_result = Result(same_frame, same_rendered, DisplaySettings())
        self.assertIs(same_rendered.levels[0], rgb32)
        self.assertEqual(same_result.nbytes, sum(level.sizeInBytes() for level in same_rendered.levels))

        rgb888 = QImage(64, 32, QImage.Format.Format_RGB888)
        rgb888.fill(0x112233)
        conv_frame = pipeline_module.Frame(self.dir / "conv.png", "raster", 64, 32, "PNG", image=rgb888)
        conv_rendered = render_frame(conv_frame, DisplaySettings())
        conv_result = Result(conv_frame, conv_rendered, DisplaySettings())
        self.assertIsNot(conv_rendered.levels[0], rgb888)
        self.assertEqual(
            conv_result.nbytes,
            sum(level.sizeInBytes() for level in conv_rendered.levels) + rgb888.sizeInBytes(),
        )

    def test_canonical_cache_key_hits_auto_explicit_and_clamped_plane(self):
        path = self.dir / "mef_cube.fits"
        cube = np.arange(2 * 8 * 10, dtype=np.float32).reshape(2, 8, 10)
        fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(cube, name="SCI")]).writeto(path)
        settings = DisplaySettings()

        # Auto HDU resolves to HDU 1; explicit HDU 1 must hit the same single cache entry.
        self.assertFalse(self.pipeline.request(path, None, 0, settings, "auto0"))
        _, first = self.wait_shown()
        self.assertEqual(first.frame.hdu_index, 1)
        self.assertEqual(len(self.pipeline.cache), 1)
        self.assertTrue(self.pipeline.request(path, 1, 0, settings, "explicit0"))
        _, hit = self.wait_shown()
        self.assertIs(hit, first)
        self.assertEqual(self.loads.count("mef_cube.fits"), 1)

        # Out-of-bounds plane 5 clamps to plane 1; both explicit plane 1 and out-of-bounds plane 9 hit.
        self.assertFalse(self.pipeline.request(path, None, 5, settings, "clamp5"))
        _, clamped = self.wait_shown()
        self.assertEqual(clamped.frame.plane, 1)
        self.assertEqual(len(self.pipeline.cache), 2)
        self.assertTrue(self.pipeline.request(path, 1, 1, settings, "explicit1"))
        self.assertIs(self.wait_shown()[1], clamped)
        self.assertTrue(self.pipeline.request(path, 1, 9, settings, "clamp9"))
        self.assertIs(self.wait_shown()[1], clamped)
        self.assertEqual(self.loads.count("mef_cube.fits"), 2)

    def test_stale_read_ahead_skips_render_and_never_marks_failed(self):
        a, b = self.fits_file("a.fits", 1), self.fits_file("b.fits", 2)
        settings = DisplaySettings()
        self.pipeline.request(a, None, 0, settings, "a_init")
        self.wait_shown()

        b_in_load = threading.Event()
        release_b = threading.Event()
        rendered_names: list[str] = []
        base_load = pipeline_module.load
        base_render = pipeline_module.render_frame

        def gated_load(path, *args):
            if Path(path).name == "b.fits":
                b_in_load.set()
                release_b.wait(timeout=5)
            return base_load(path, *args)

        def tracking_render(frame, st, **kwargs):
            rendered_names.append(frame.path.name)
            return base_render(frame, st, **kwargs)

        with mock.patch.object(pipeline_module, "load", gated_load), \
                mock.patch.object(pipeline_module, "render_frame", tracking_render):
            self.pipeline.read_ahead([(b, None, 0)], settings)
            self.assertTrue(b_in_load.wait(timeout=5))
            # While b.fits is loading in read-ahead, user changes stretch on a.fits.
            self.pipeline.request(a, None, 0, DisplaySettings("asinh"), "a_asinh")
            release_b.set()
            payload, result = self.wait_shown()

        self.assertEqual(payload, "a_asinh")
        self.assertEqual(result.settings.stretch, "asinh")
        self.assertNotIn("b.fits", rendered_names, "stale read-ahead should skip rendering after load")
        self.assertEqual(self.pipeline._failed, set(), "cancelled read-ahead must not be marked broken")

    def test_read_ahead_reuses_loaded_pixels_when_promoted_to_show(self):
        a, b = self.fits_file("a.fits", 1), self.fits_file("b.fits", 2)
        settings = DisplaySettings("linear")
        self.pipeline.request(a, None, 0, settings, "a")
        self.wait_shown()

        b_in_load = threading.Event()
        release_b = threading.Event()
        rendered_stretches: list[tuple[str, str]] = []
        base_load = pipeline_module.load
        base_render = pipeline_module.render_frame

        def gated_load(path, *args):
            if Path(path).name == "b.fits":
                b_in_load.set()
                release_b.wait(timeout=5)
            return base_load(path, *args)

        def tracking_render(frame, st, **kwargs):
            rendered_stretches.append((frame.path.name, st.stretch))
            return base_render(frame, st, **kwargs)

        with mock.patch.object(pipeline_module, "load", gated_load), \
                mock.patch.object(pipeline_module, "render_frame", tracking_render):
            self.pipeline.read_ahead([(b, None, 0)], settings)
            self.assertTrue(b_in_load.wait(timeout=5))
            # User navigates to b.fits AND switches stretch while b.fits is still loading.
            self.pipeline.request(b, None, 0, DisplaySettings("asinh"), "b_asinh")
            release_b.set()
            payload, result = self.wait_shown()

        self.assertEqual(payload, "b_asinh")
        self.assertEqual(result.frame.path, b)
        self.assertEqual(result.settings.stretch, "asinh")
        self.assertEqual(self.loads.count("b.fits"), 1, "loaded pixels must be reused without re-reading")
        self.assertEqual(rendered_stretches, [("b.fits", "asinh")], "superseded linear render must be skipped")
        self.assertEqual(self.pipeline._failed, set())

    def test_rapid_stretch_switches_cancel_intermediate_and_show_last(self):
        a = self.fits_file("a.fits", 1)
        self.pipeline.request(a, None, 0, DisplaySettings("linear"), "init")
        self.wait_shown()

        sqrt_started = threading.Event()
        cancel_seen = threading.Event()
        base_render = pipeline_module.render_frame

        def slow_cancellable_render(frame, st, *, cancelled=None):
            if st.stretch == "sqrt":
                sqrt_started.set()
                for _ in range(200):
                    if cancelled is not None and cancelled():
                        cancel_seen.set()
                        raise CancelledError
                    threading.Event().wait(0.01)
            return base_render(frame, st, cancelled=cancelled)

        with mock.patch.object(pipeline_module, "render_frame", slow_cancellable_render):
            self.pipeline.request(a, None, 0, DisplaySettings("sqrt"), "sqrt")
            self.assertTrue(sqrt_started.wait(timeout=5))
            self.pipeline.request(a, None, 0, DisplaySettings("log"), "log")
            self.pipeline.request(a, None, 0, DisplaySettings("asinh"), "asinh")
            payload, result = self.wait_shown()

        self.assertTrue(cancel_seen.is_set(), "superseded stretch render should observe cancellation")
        self.assertEqual(payload, "asinh")
        self.assertEqual(result.settings.stretch, "asinh")
        self.assertEqual(self.pipeline._failed, set())

    def test_read_ahead_promoted_in_place_for_same_settings(self):
        a, b = self.fits_file("a.fits", 1), self.fits_file("b.fits", 2)
        settings = DisplaySettings("linear")
        self.pipeline.request(a, None, 0, settings, "a")
        self.wait_shown()

        b_in_load = threading.Event()
        release_b = threading.Event()
        render_count = []
        base_load = pipeline_module.load
        base_render = pipeline_module.render_frame

        def gated_load(path, *args):
            if Path(path).name == "b.fits":
                b_in_load.set()
                release_b.wait(timeout=5)
            return base_load(path, *args)

        def counting_render(frame, st, **kwargs):
            render_count.append(frame.path.name)
            return base_render(frame, st, **kwargs)

        with mock.patch.object(pipeline_module, "load", gated_load), \
                mock.patch.object(pipeline_module, "render_frame", counting_render):
            self.pipeline.read_ahead([(b, None, 0)], settings)
            self.assertTrue(b_in_load.wait(timeout=5))
            # Requesting b.fits with the same settings promotes the running read-ahead.
            self.pipeline.request(b, None, 0, settings, "b_same")
            release_b.set()
            payload, result = self.wait_shown()

        self.assertEqual(payload, "b_same")
        self.assertEqual(result.frame.path, b)
        self.assertEqual(self.loads.count("b.fits"), 1)
        self.assertEqual(render_count.count("b.fits"), 1)
        self.assertEqual(self.pipeline._failed, set())

    def test_idle_warm_up_runs_after_pending_request(self):
        path = self.fits_file("w.fits", 1)
        order: list[str] = []
        base_load = pipeline_module.load

        def track_load(p, *args):
            order.append("load")
            return base_load(p, *args)

        def track_warmup():
            order.append("warmup")

        with mock.patch.object(pipeline_module, "load", track_load), \
                mock.patch.object(pipeline_module, "warm_up", track_warmup):
            self.pipeline.request(path, None, 0, DisplaySettings(), "w")
            self.pipeline.warm_up()
            self.wait_shown()
            self.assertTrue(wait_until(lambda: self.pipeline._warmed_up, 2000))

        self.assertEqual(order, ["load", "warmup"])


if __name__ == "__main__":
    unittest.main()
