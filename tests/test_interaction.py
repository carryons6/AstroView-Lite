"""Window-level interaction: read-ahead, pinned read-out, shortcuts, locking, folders."""
from pathlib import Path
import tempfile
import unittest

from astropy.io import fits
import numpy as np

from helpers import application, wait_for, wait_until
from astroview_lite.window import MainWindow

application()
from PySide6.QtCore import QPoint, QPointF, QSettings  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication, QImage  # noqa: E402

IDENTITY = [0xFF000000 | i * 0x010101 for i in range(256)]


class InteractionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name).resolve()  # the window resolves paths too
        self.settings_path = str(self.dir / "settings.ini")
        self.window = self.new_window()

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def new_window(self):
        window = MainWindow(QSettings(self.settings_path, QSettings.Format.IniFormat))
        window.resize(900, 700)
        window.show()
        return window

    def open(self, *paths):
        self.window.open_paths(list(paths))
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def change(self, action):
        action()
        self.assertTrue(wait_for(self.window.frameChanged), "update timed out")

    def fits_file(self, name, data, folder=None, **header):
        path = (folder or self.dir) / name
        fits.PrimaryHDU(data, fits.Header(header)).writeto(path)
        return path

    def ramp_files(self, count, folder=None, shape=(6, 8)):
        return [self.fits_file(f"f{i}.fits", np.full(shape, float(i), dtype=np.float32)
                               + np.arange(shape[1], dtype=np.float32), folder)
                for i in range(1, count + 1)]

    # ------------------------------------------------------------ read-ahead
    def test_next_frame_is_read_ahead_and_shown_without_waiting(self):
        files = self.ramp_files(3)
        self.open(files[0])
        pipeline, settings = self.window._pipeline, self.window.display_settings()
        self.assertTrue(wait_until(lambda: pipeline.is_ready(files[1], None, 0, settings)))
        self.assertTrue(wait_until(lambda: pipeline.is_ready(files[2], None, 0, settings)))  # previous (wraps)
        self.window.step(1)
        self.assertFalse(self.window._busy_timer.isActive(), "a cached frame needs no loading badge")
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.frame.path, files[1])

    def test_status_bar_describes_the_frame_on_screen(self):
        files = self.ramp_files(2)
        self.open(files[0])
        self.window._pipeline.forget()
        self.window.step(1)
        # Requested but not shown yet: status and title still describe what is visible.
        self.assertIn("f1.fits", self.window._file_label.full_text())
        self.assertIn("f1.fits", self.window.windowTitle())
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window._file_label.full_text(), "2 / 2   f2.fits")

    def test_wrapping_around_is_announced(self):
        files = self.ramp_files(2)
        self.open(files[1])
        self.change(lambda: self.window.step(1))
        self.assertEqual(self.window.frame.path, files[0])
        self.assertEqual(self.window.canvas.toast(), "已回到第一张")

    # ------------------------------------------------------- pinned read-out
    def test_pinned_readout_copy_and_release(self):
        first, second = self.ramp_files(2)
        self.open(first)
        self.window._on_canvas_clicked(QPointF(0.4, 5.6))  # bottom-left pixel on screen
        self.assertIsNotNone(self.window._pin)
        self.window.canvas.hovered.emit(QPointF(7.5, 0.5))  # moving the mouse elsewhere
        self.assertTrue(self.window._cursor_label.text().startswith("固定  X 1   Y 1"))
        self.window.copy_readout()
        self.assertEqual(QGuiApplication.clipboard().text(), "f1.fits  X 1  Y 1  值 1")

        # Same-size frames keep the pin, so values can be compared frame by frame.
        self.change(lambda: self.window.step(1))
        self.assertIsNotNone(self.window._pin)
        self.window.copy_readout()
        self.assertEqual(QGuiApplication.clipboard().text(), "f2.fits  X 1  Y 1  值 2")

        self.window._escape()
        self.assertIsNone(self.window._pin)
        self.window.canvas.hovered.emit(QPointF(7.5, 0.5))
        self.assertTrue(self.window._cursor_label.text().startswith("X 8"))  # follows the cursor again

    def test_copy_without_position_says_so(self):
        self.open(self.ramp_files(1)[0])
        self.window.canvas.hovered.emit(None)
        QGuiApplication.clipboard().setText("unchanged")
        self.window.copy_readout()
        self.assertEqual(QGuiApplication.clipboard().text(), "unchanged")
        self.assertEqual(self.window.canvas.toast(), "光标不在图像上")

    # --------------------------------------------------------- display keys
    def test_stretch_and_range_shortcuts(self):
        self.open(self.fits_file("s.fits", np.random.default_rng(0).normal(0, 1, (40, 50))))
        self.change(self.window.act_stretch_next.trigger)
        self.assertEqual(self.window.display_settings().stretch, "sqrt")
        self.assertEqual(self.window.canvas.toast(), "拉伸：平方根")
        self.change(self.window.act_stretch_prev.trigger)
        self.assertEqual(self.window.display_settings().stretch, "linear")
        self.change(self.window.act_interval_prev.trigger)  # wraps to the last range
        self.assertEqual(self.window.display_settings().interval, "95")

    def test_shortcuts_are_disabled_for_ordinary_images(self):
        image = QImage(4, 3, QImage.Format.Format_RGB32)
        image.fill(QColor(9, 9, 9))
        image.save(str(self.dir / "p.png"))
        self.open(self.dir / "p.png")
        for action in (self.window.act_stretch_next, self.window.act_interval_next,
                       self.window.act_lock, self.window.act_invert):
            self.assertFalse(action.isEnabled())

    def test_locked_range_carries_over_and_unlocks(self):
        a = self.fits_file("a.fits", np.linspace(0, 100, 400).reshape(20, 20))
        self.fits_file("b.fits", np.linspace(1000, 5000, 400).reshape(20, 20))
        self.open(a)
        limits = self.window._limits
        self.window.act_lock.trigger()
        self.assertEqual(self.window.display_settings().limits, limits)
        self.change(lambda: self.window.step(1))
        self.assertEqual(self.window._limits, limits)
        self.assertIn("锁定", self.window._limits_button.text())
        self.change(lambda: self.window.interval_combo.setCurrentIndex(
            self.window.interval_combo.findData("minmax")))
        self.assertFalse(self.window.act_lock.isChecked())
        self.assertEqual(self.window._limits, (1000.0, 5000.0))

    def test_manual_range(self):
        self.open(self.fits_file("m.fits", np.arange(100, dtype=np.float32).reshape(10, 10)))
        self.change(lambda: self.window.lock_limits((10, 20)))
        self.assertEqual(self.window._limits, (10.0, 20.0))
        self.assertTrue(self.window.act_lock.isChecked())
        self.assertEqual(self.window.canvas._levels[0].pixelColor(5, 9).red(), 0)  # value 5 < 10

    def test_contrast_and_bias_drag_only_changes_the_colour_table(self):
        self.open(self.fits_file("c.fits", np.random.default_rng(1).normal(0, 1, (30, 30))))
        level = self.window.canvas._levels[0]
        before = bytes(level.constBits())
        self.window._on_adjust_started()
        self.window._on_adjust_moved(0.1, -0.25)  # right and up
        self.window._on_adjust_finished()
        self.assertAlmostEqual(self.window._contrast, 2.0)
        self.assertAlmostEqual(self.window._bias, 0.4)
        self.assertEqual(bytes(level.constBits()), before)  # pixels untouched
        self.assertNotEqual(level.colorTable(), IDENTITY)
        self.assertIn("对比度 2.00", self.window._info_label.text())
        self.assertTrue(self.window.act_reset_adjust.isEnabled())
        self.window.reset_adjust()
        self.assertEqual(level.colorTable(), IDENTITY)
        self.assertFalse(self.window.act_reset_adjust.isEnabled())

    def test_adjustment_applies_to_the_next_frame(self):
        files = self.ramp_files(2)
        self.open(files[0])
        self.window.set_adjust(3.0, 0.5)
        self.change(lambda: self.window.step(1))
        self.assertEqual(self.window.canvas._levels[0].colorTable()[255], 0xFFFFFFFF)
        self.assertNotEqual(self.window.canvas._levels[0].colorTable(), IDENTITY)

    def test_plane_and_hdu_shortcuts(self):
        cube = np.arange(3 * 4 * 5, dtype=np.float32).reshape(3, 4, 5)
        path = self.dir / "cube.fits"
        fits.HDUList([fits.PrimaryHDU(np.zeros((2, 2))), fits.ImageHDU(cube, name="CUBE")]).writeto(path)
        self.open(path)
        self.assertFalse(self.window.act_plane_next.isEnabled())
        self.change(self.window.act_hdu_next.trigger)
        self.assertEqual(self.window.frame.hdu_index, 1)
        self.change(self.window.act_plane_prev.trigger)  # wraps to the last plane
        np.testing.assert_array_equal(self.window.frame.data, cube[2])
        self.assertEqual(self.window.canvas.toast(), "平面 3 / 3")

    # --------------------------------------------------- menus and overlays
    def test_context_menu_offers_copy_and_display_choices(self):
        self.open(self.ramp_files(1)[0])
        centre = QPoint(self.window.canvas.width() // 2, self.window.canvas.height() // 2)
        menu = self.window.context_menu(centre)
        top = [action for action in menu.actions() if not action.isSeparator()]
        texts = [action.text() for action in top]
        for expected in ("复制此处坐标", "文件", "最近打开", "拉伸", "显示范围", "反色", "锁定范围", "视图与调整", "插件…", "快捷键"):
            self.assertIn(expected, texts)
        file_menu = next(a.menu() for a in top if a.text() == "文件")
        self.assertEqual([a.text() for a in file_menu.actions() if not a.isSeparator()],
                         ["打开", "打开文件夹", "复制文件路径", "在资源管理器中显示", "跟随最新文件"])
        view_menu = next(a.menu() for a in top if a.text() == "视图与调整")
        self.assertEqual([a.text() for a in view_menu.actions() if not a.isSeparator()],
                         ["适应窗口", "1:1", "手动设置显示范围…", "重置对比度/亮度", "头信息", "全屏"])
        for action in top:
            if action.menu() is not None:
                self.assertFalse(any(sub.menu() is not None for sub in action.menu().actions()),
                                 f"nested submenu under {action.text()}")
        copy_here = next(a for a in top if a.text() == "复制此处坐标")
        self.assertTrue(copy_here.isEnabled())
        copy_here.trigger()
        self.assertTrue(QGuiApplication.clipboard().text().startswith("f1.fits  X "))
        menu.deleteLater()

    def test_help_overlay_lists_shortcuts(self):
        self.window.toggle_help()
        self.assertTrue(self.window.help_overlay.isVisible())
        text = self.window.help_overlay.text()
        for expected in ("下一张", "Space", "锁定范围", "右键上下 / 左右拖动"):
            self.assertIn(expected, text)
        self.window._escape()
        self.assertFalse(self.window.help_overlay.isVisible())

    def test_zoom_button_and_menu(self):
        self.open(self.fits_file("z.fits", np.zeros((2000, 2000), dtype=np.float32)))
        self.assertTrue(self.window._zoom_button.text().startswith("适应 "))
        self.window._fill_zoom_menu()
        hundred = next(a for a in self.window.zoom_menu.actions() if a.text() == "100%")
        self.assertTrue(hundred.isEnabled())
        hundred.trigger()
        self.assertEqual(self.window._zoom_button.text(), "100%")
        self.window.act_zoom_in.trigger()
        self.assertEqual(self.window._zoom_button.text(), "200%")

    def test_fullscreen_information_bar(self):
        self.open(self.ramp_files(1)[0])
        self.window._set_fullscreen(True)
        try:
            self.assertTrue(self.window.canvas.info_bar_visible())
            self.assertIn("f1.fits", self.window.canvas._info_text[0])
        finally:
            self.window._set_fullscreen(False)
        self.assertFalse(self.window.canvas.info_bar_visible())

    # ---------------------------------------------------------------- recent
    def test_recent_files_menu_and_welcome_links(self):
        path = self.ramp_files(1)[0]
        self.open(path)
        self.assertEqual(self.window.recent_paths()[0], str(path))
        self.window._fill_recent_menu(self.window.recent_menu)
        self.assertTrue(self.window.recent_menu.actions()[0].text().startswith("f1.fits"))
        self.window.close()
        self.window = self.new_window()
        self.assertEqual(self.window.canvas._links[0][2], str(path))
        self.window.canvas.linkActivated.emit(str(path))
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.frame.path, path)

    # --------------------------------------------------------------- folders
    def test_new_files_are_counted_and_followed(self):
        folder = self.dir / "night"
        folder.mkdir()
        self.open(self.ramp_files(1, folder)[0])
        self.fits_file("f2.fits", np.ones((6, 8)), folder)
        self.window._refresh_folder()
        self.assertEqual(len(self.window._files), 2)
        self.assertEqual(self.window.canvas.toast(), "新增 1 个文件，共 2 个")
        self.assertEqual(self.window.frame.path.name, "f1.fits")  # not following: stay

        self.window.act_follow.trigger()
        self.assertIn("跟随最新", self.window._info_label.text())
        partial = folder / "f3.fits"
        partial.write_bytes(b"SIMPLE  =" + b" " * 100)  # still being written
        self.window._refresh_folder()
        self.window._check_follow()
        self.assertEqual(self.window._follow_path, partial)  # waits for a whole FITS file
        partial.unlink()
        self.fits_file("f3.fits", np.full((6, 8), 3.0), folder)
        self.window._refresh_folder()
        self.window._check_follow()  # sees the new size
        self.window._check_follow()  # same size again: complete
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.frame.path.name, "f3.fits")

    def test_reload_shows_neighbour_when_file_was_deleted(self):
        files = self.ramp_files(3)
        self.open(files[1])
        files[1].unlink()
        self.change(self.window.reload)
        self.assertEqual(self.window.frame.path, files[2])
        self.assertEqual(len(self.window._files), 2)

    def test_folder_watcher_notices_new_files(self):
        folder = self.dir / "watched"
        folder.mkdir()
        self.open(self.ramp_files(1, folder)[0])
        self.fits_file("f9.fits", np.ones((6, 8)), folder)
        self.assertTrue(wait_until(lambda: len(self.window._files) == 2, 10_000))


if __name__ == "__main__":
    unittest.main()
