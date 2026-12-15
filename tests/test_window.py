from pathlib import Path
import os
import tempfile
import threading
import unittest
from unittest import mock

from astropy.io import fits
import numpy as np

from helpers import application, wait_for, wait_until
from astroview_lite import pipeline as pipeline_module
from astroview_lite import window as window_module
from astroview_lite.window import MainWindow, format_value

application()
from PySide6.QtCore import QPointF, QSettings  # noqa: E402
from PySide6.QtGui import QColor, QImage  # noqa: E402


class WindowTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(settings)
        self.window.resize(900, 700)
        self.window.show()

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def open(self, *paths):
        self.window.open_paths(list(paths))
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def change(self, action):
        action()
        self.assertTrue(wait_for(self.window.frameChanged), "update timed out")

    def fits_file(self, name, data, **header):
        path = self.dir / name
        fits.PrimaryHDU(data, fits.Header(header)).writeto(path)
        return path

    def test_escape_ends_a_plugin_pick_first(self):
        self.open(self.fits_file("pick.fits", np.zeros((4, 6), np.float32)))
        cancelled = []
        self.window.canvas.pickCancelled.connect(lambda: cancelled.append(True))
        self.window._set_pin(QPointF(1.5, 1.5))
        self.window.canvas.begin_pick("单击目标")
        self.window.act_escape.trigger()
        self.assertFalse(self.window.canvas.is_picking())
        self.assertEqual(cancelled, [True])
        self.assertIsNotNone(self.window._pin)  # one Esc, one thing undone
        self.window.act_escape.trigger()
        self.assertIsNone(self.window._pin)
        self.assertEqual(cancelled, [True])

    def test_browse_folder(self):
        for i in (10, 2, 1):
            self.fits_file(f"img{i}.fits", np.full((4, 6), float(i), dtype=np.float32))
        image = QImage(3, 3, QImage.Format.Format_RGB32)
        image.fill(QColor(1, 2, 3))
        image.save(str(self.dir / "zz.png"))
        (self.dir / "readme.txt").write_text("x")

        self.open(self.dir / "img2.fits")
        self.assertEqual([p.name for p in self.window._files], ["img1.fits", "img2.fits", "img10.fits", "zz.png"])
        self.assertEqual(self.window.frame.data[0, 0], 2.0)
        self.change(lambda: self.window.step(1))
        self.assertEqual(self.window.frame.path.name, "img10.fits")
        self.change(lambda: self.window.step(1))
        self.assertEqual(self.window.frame.kind, "raster")
        self.assertFalse(self.window.stretch_combo.isEnabled())
        self.change(lambda: self.window.step(1))  # wraps around
        self.assertEqual(self.window.frame.path.name, "img1.fits")

    def test_fits_orientation_and_readout(self):
        data = np.arange(12, dtype=np.int16).reshape(3, 4)  # data[0] is FITS row y = 1
        self.open(self.fits_file("o.fits", data, BUNIT="ADU"))
        self.window.canvas.hovered.emit(QPointF(0.2, 2.9))  # bottom-left on screen
        # Fields are padded to fixed widths (int16 needs 6 characters) so the text does not jump.
        self.assertEqual(self.window._cursor_label.text(), "X 1   Y 1   值      0 ADU")
        self.window.canvas.hovered.emit(QPointF(3.5, 0.1))  # top-right on screen
        self.assertEqual(self.window._cursor_label.text(), "X 4   Y 3   值     11 ADU")
        top_right = self.window.canvas._levels[0].pixelColor(3, 0).red()
        self.assertEqual(top_right, 255)  # brightest pixel is drawn at the top
        self.window.canvas.hovered.emit(QPointF(4.5, 1.0))
        self.assertEqual(self.window._cursor_label.text(), "")

    def test_stretch_change_rerenders_same_frame(self):
        self.open(self.fits_file("s.fits", np.random.default_rng(0).normal(0, 1, (50, 60))))
        frame = self.window.frame
        before = self.window.canvas._levels[0]
        self.change(lambda: self.window.act_invert.trigger())
        self.assertIs(self.window.frame, frame)
        self.assertNotEqual(self.window.canvas._levels[0], before)
        self.change(lambda: self.window.interval_combo.setCurrentIndex(
            self.window.interval_combo.findData("minmax")))
        self.assertEqual(self.window._limits, (float(frame.data.min()), float(frame.data.max())))

    def test_hdu_and_plane_controls(self):
        cube = np.arange(3 * 4 * 5, dtype=np.float32).reshape(3, 4, 5)
        path = self.dir / "cube.fits"
        fits.HDUList([fits.PrimaryHDU(np.zeros((2, 2))), fits.ImageHDU(cube, name="CUBE")]).writeto(path)
        self.open(path)
        self.assertTrue(self.window._hdu_action.isVisible())
        self.assertFalse(self.window._plane_action.isVisible())
        self.change(lambda: self.window._choose_hdu(1))
        self.assertEqual(self.window.frame.hdu_index, 1)
        self.assertTrue(self.window._plane_action.isVisible())
        self.change(lambda: self.window.plane_spin.setValue(3))
        np.testing.assert_array_equal(self.window.frame.data, cube[2])

    def test_broken_file_shows_message_and_browsing_continues(self):
        (self.dir / "a.fits").write_bytes(b"garbage" * 100)
        self.fits_file("b.fits", np.ones((3, 3)))
        self.open(self.dir / "a.fits")
        self.assertIsNone(self.window.frame)
        self.assertFalse(self.window.canvas.has_image())
        self.assertIn("a.fits", self.window.canvas._message)
        self.change(lambda: self.window.step(1))
        self.assertEqual(self.window.frame.path.name, "b.fits")

    def test_empty_folder(self):
        self.window.open_paths([self.dir])
        self.assertTrue(wait_for(self.window.folderReady), "folder scan timed out")
        self.assertIsNone(self.window.frame)
        self.assertIn("没有可打开的图像", self.window.canvas._message)

    def test_open_empty_folder_while_neighbour_is_loading(self):
        first = self.fits_file("a.fits", np.zeros((4, 5), np.float32))
        neighbour = self.fits_file("b.fits", np.ones((4, 5), np.float32))
        empty = self.dir / "empty"
        empty.mkdir()
        read = threading.Event()
        release = threading.Event()
        load = pipeline_module.load

        def finish_read(path, *args):
            frame = load(path, *args)
            if frame.path == neighbour:
                read.set()
                release.wait(timeout=5)
            return frame

        pipeline = self.window._pipeline
        with mock.patch.object(pipeline_module, "load", finish_read), \
                mock.patch.object(pipeline_module, "render_frame", wraps=pipeline_module.render_frame) as render:
            try:
                self.window.open_paths([first])
                self.assertTrue(wait_until(read.is_set, 4000))
                self.window.open_paths([empty])
                self.assertTrue(wait_until(lambda: self.window._folder_ready and self.window.frame is None))
            finally:
                release.set()
            self.assertTrue(wait_until(lambda: not pipeline.busy))
            self.assertEqual([call.args[0].path for call in render.call_args_list], [first])

        settings = self.window.display_settings()
        self.assertTrue(pipeline.is_ready(first, None, 0, settings))
        self.assertFalse(pipeline.is_ready(neighbour, None, 0, settings))
        self.assertFalse(pipeline._failed)

    def test_follow_resumes_when_writer_finishes_after_timeout(self):
        self.open(self.fits_file("a.fits", np.zeros((3, 5), np.float32)))
        w = self.window
        self.assertTrue(wait_until(lambda: w._folder_ready))
        w.act_follow.trigger()
        late = self.dir / "b.fits"
        late.touch()
        w._refresh_folder(announce=False)
        for _ in range(window_module.FOLLOW_MAX_POLLS - 1):
            w._follow_timer.stop()
            w._check_follow()
        self.assertEqual(w._follow_path, late)
        self.assertEqual(w._follow_polls, window_module.FOLLOW_MAX_POLLS)
        fits.writeto(late, np.ones((3, 5), np.float32), overwrite=True)
        w._refresh_folder(announce=False)  # same filename, not a new directory entry
        self.assertTrue(wait_until(lambda: w.frame is not None and w.frame.path == late, 2500))
        self.assertIsNone(w._follow_path)
        self.assertFalse(w._follow_timer.isActive())
        w._start_follow(late)
        w.act_follow.trigger()
        self.assertIsNone(w._follow_path)
        self.assertFalse(w._follow_timer.isActive())

    def test_follow_enabled_during_initial_scan_only_follows_new_names(self):
        first = self.fits_file("a.fits", np.zeros((3, 5), np.float32))
        existing = self.fits_file("z.fits", np.ones((3, 5), np.float32))
        # A newer modification time must not make an already present image win.
        os.utime(existing, (2_000_000_000, 2_000_000_000))
        entered, release = threading.Event(), threading.Event()
        list_images = window_module.list_images

        def delayed_list(folder):
            entered.set()
            release.wait(timeout=5)
            return list_images(folder)

        with mock.patch.object(window_module, "list_images", delayed_list):
            try:
                self.open(first)
                self.assertTrue(entered.wait(timeout=4))
                self.window.act_follow.trigger()
                new = self.fits_file("b.fits", np.full((3, 5), 2, np.float32))
                os.utime(new, (900_000_000, 900_000_000))  # copied with its original mtime
                self.assertTrue(wait_until(lambda: self.window._rescan_needed, 3000))
            finally:
                release.set()
            self.assertTrue(wait_until(lambda: self.window.frame is not None and self.window.frame.path == new, 3000))
        self.assertEqual(self.window._files, [first, new, existing])

    def test_follow_already_on_when_opening_folder_keeps_requested_frame(self):
        source = self.fits_file("source.fits", np.zeros((3, 5), np.float32))
        self.open(source)
        self.assertTrue(wait_until(lambda: self.window._folder_ready))
        self.window.act_follow.trigger()
        for folder_name in ("readable", "unreadable_at_activation"):
            (self.dir / folder_name).mkdir()
            wanted = self.fits_file(f"{folder_name}/a.fits", np.zeros((3, 5), np.float32))
            old = self.fits_file(f"{folder_name}/b.fits", np.ones((3, 5), np.float32))
            recent = self.fits_file(f"{folder_name}/c.fits", np.ones((3, 5), np.float32))
            os.utime(old, (900_000_000, 900_000_000))
            os.utime(recent, (2_000_000_000, 2_000_000_000))
            with self.subTest(folder=folder_name), mock.patch.object(self.window, "_start_follow") as follow:
                if folder_name == "readable":
                    self.window.open_paths([wanted])
                else:
                    with mock.patch.object(window_module.os, "listdir", side_effect=PermissionError):
                        self.window.open_paths([wanted])
                self.assertTrue(wait_until(lambda: self.window._folder_ready and self.window.frame.path == wanted))
                self.assertEqual(self.window._files, [wanted, old, recent])
                follow.assert_not_called()

    def test_single_file_opens_before_slow_folder_scan_finishes(self):
        first = self.dir / "a.png"
        second = self.dir / "b.png"
        for p in (first, second):
            img = QImage(8, 8, QImage.Format.Format_RGB32)
            img.fill(QColor(20, 40, 60))
            img.save(str(p))

        scan_started = threading.Event()
        release_scan = threading.Event()
        real_list = window_module.list_images

        def slow_list(directory):
            scan_started.set()
            release_scan.wait(timeout=5)
            return real_list(directory)

        with mock.patch.object(window_module, "list_images", slow_list):
            self.window.open_paths([first])
            self.assertTrue(wait_for(self.window.frameChanged), "single file should load while folder scan is blocked")
            self.assertEqual(self.window.frame.path, first.resolve())
            self.assertTrue(scan_started.wait(timeout=5))
            self.assertFalse(self.window._folder_ready)
            release_scan.set()
            self.assertTrue(wait_until(lambda: self.window._folder_ready and len(self.window._files) == 2))
            self.assertEqual([p.name for p in self.window._files], ["a.png", "b.png"])

    def test_switching_folders_discards_late_scan_from_previous_folder(self):
        dir_a = (self.dir / "dir_a").resolve()
        dir_b = (self.dir / "dir_b").resolve()
        dir_a.mkdir()
        dir_b.mkdir()
        a1 = self.fits_file("dir_a/a1.fits", np.ones((4, 4), dtype=np.float32))
        self.fits_file("dir_a/a2.fits", np.ones((4, 4), dtype=np.float32))
        b1 = self.fits_file("dir_b/b1.fits", np.full((4, 4), 2.0, dtype=np.float32))
        self.fits_file("dir_b/b2.fits", np.full((4, 4), 3.0, dtype=np.float32))

        a_scanning = threading.Event()
        release_a = threading.Event()
        real_list = window_module.list_images

        def delayed_list(directory):
            if Path(directory).resolve() == dir_a:
                a_scanning.set()
                release_a.wait(timeout=5)
            return real_list(directory)

        with mock.patch.object(window_module, "list_images", delayed_list):
            self.window.open_paths([dir_a])
            self.assertTrue(a_scanning.wait(timeout=5))
            # Switch to dir_b while dir_a's scan is still running.
            self.window.open_paths([dir_b])
            release_a.set()
            self.assertTrue(wait_until(lambda: self.window._folder_ready and self.window.frame is not None))

        self.assertEqual(self.window._folder, dir_b)
        self.assertEqual([p.name for p in self.window._files], ["b1.fits", "b2.fits"])
        self.assertEqual(self.window.frame.path, b1.resolve())
        self.assertNotIn(a1.resolve(), self.window._files)

    def test_toolbar_interval_reactivate_unlocks_range(self):
        self.open(self.fits_file("u.fits", np.linspace(0, 100, 100, dtype=np.float32).reshape(10, 10)))
        self.change(lambda: self.window.lock_limits((10.0, 20.0)))
        self.assertTrue(self.window.act_lock.isChecked())
        self.assertEqual(self.window._locked_limits, (10.0, 20.0))
        # Re-selecting the already active interval in the toolbar combo unlocks the fixed range.
        self.change(lambda: self.window.interval_combo.activated.emit(self.window.interval_combo.currentIndex()))
        self.assertFalse(self.window.act_lock.isChecked())
        self.assertIsNone(self.window._locked_limits)

    def test_settings_persist(self):
        self.window.stretch_combo.setCurrentIndex(self.window.stretch_combo.findData("asinh"))
        self.window.close()
        restored = MainWindow(QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat))
        self.assertEqual(restored.display_settings().stretch, "asinh")
        restored.close()

    def test_format_value(self):
        self.assertEqual(format_value(np.int16(-3)), "-3")
        self.assertEqual(format_value(np.float32(1234567.0)), "1.23457e+06")
        self.assertEqual(format_value(float("nan")), "NaN")
        self.assertEqual(format_value(float("-inf")), "-Inf")


if __name__ == "__main__":
    unittest.main()
