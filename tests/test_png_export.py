"""Full-resolution export, FITS data fidelity and independent drawing selection."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from astropy.io import fits
import numpy as np

from helpers import application, wait_for
from astroview_lite.plugin_api import DisplaySnapshot
from astroview_lite.plugins import PluginHost
from astroview_lite.window import MainWindow

application()
from PySide6.QtCore import QSettings, QTimer, Qt  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[1] / "plugin-examples"
# FITS plane [[0, 1], [2, 3]], range 0-3, linear, inverted, contrast 2, bias 0.5,
# in screen row order (FITS row 1 at the bottom).
EXPECTED = [42, 0, 255, 212]


def setUpModule():
    if not EXAMPLES.exists():
        raise unittest.SkipTest("Optional plugin examples are not present in this checkout")


def pixels(image: QImage) -> list[int]:
    if image.format() != QImage.Format.Format_Grayscale8:
        image = image.convertToFormat(QImage.Format.Format_Grayscale8)
    rows = np.frombuffer(image.constBits(), np.uint8).reshape(image.height(), image.bytesPerLine())
    return rows[:, :image.width()].ravel().tolist()


class PngExportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.settings = QSettings(str(self.dir / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(self.settings)
        self.window.resize(600, 400)
        self.window.show()
        self.host = PluginHost(self.window, self.settings)
        self.host.load([EXAMPLES])
        self.assertIn("png_export", self.host.loaded())
        self.plugin = self.host.get("png_export").module_object
        self.choice = mock.patch.object(self.plugin, "choose_options", return_value=self.plugin.Options())
        self.options = self.choice.start()
        self.addCleanup(self.choice.stop)
        self.action, = self.host.get("png_export").actions
        self.chosen: list[str] = []
        self.out = self.dir / "out" / "export.png"
        self.out.parent.mkdir()

        def dialog(caption, suggested, file_filter):
            self.chosen.append(suggested)
            return str(self.out)

        self.host.save_dialog = dialog

    def tearDown(self):
        self.window.close()
        self._tmp.cleanup()

    def fits_file(self, name, data):
        path = self.dir / name
        fits.PrimaryHDU(np.asarray(data, dtype=np.float32)).writeto(path)
        return path

    def open(self, *paths):
        self.window.open_paths(list(paths))
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def show_reference(self):
        """The acceptance case: locked 0-3, linear, inverted, contrast 2, bias 0.5."""
        w = self.window
        w.stretch_combo.setCurrentIndex(w.stretch_combo.findData("linear"))
        w.act_invert.setChecked(True)
        w.lock_limits((0.0, 3.0))
        path = self.fits_file("ref.fits", [[0, 1], [2, 3]])
        self.open(path)
        w.set_adjust(2.0, 0.5)
        return path

    def test_reference_values_through_the_menu_action(self):
        source = self.show_reference()
        self.assertTrue(self.action.isEnabled())
        self.action.trigger()
        self.assertEqual(Path(self.chosen[0]).name, "ref_display.png")
        self.assertEqual(Path(self.chosen[0]).parent, source.parent)
        image = QImage(str(self.out))
        self.assertEqual(image.format(), QImage.Format.Format_Grayscale8)
        self.assertEqual(pixels(image), EXPECTED)
        self.assertEqual(image.text("Source"), "ref.fits")
        self.assertIn("stretch=linear", image.text("Comment"))
        self.assertIn("limits=0,3 (locked)", image.text("Comment"))
        self.assertIn("invert=yes", image.text("Comment"))
        self.assertIn("已导出", self.window.canvas.toast())
        # The next dialog starts in the folder used last.
        self.action.trigger()
        self.assertEqual(Path(self.chosen[1]).parent, self.out.parent)

    def test_snapshot_describes_the_visible_frame_while_the_next_one_loads(self):
        first = self.show_reference()
        second = self.fits_file("second.fits", [[3, 3], [3, 3]])
        self.window.open_paths([first.parent])  # folder: ref.fits, second.fits
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.frame.path, first)
        self.window.step(1)  # request second.fits; not shown before the event loop runs
        self.action.trigger()
        snapshot = self.window.display_snapshot()
        self.assertEqual(snapshot.path, first)
        self.assertEqual(pixels(QImage(str(self.out))), EXPECTED)
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.display_snapshot().path, second)
        self.assertEqual(pixels(self.window.display_snapshot().image), [0, 0, 0, 0])  # 3 inverted

    def test_snapshot_keeps_the_settings_on_screen_until_rendered(self):
        self.show_reference()
        self.window.stretch_combo.setCurrentIndex(self.window.stretch_combo.findData("sqrt"))
        snapshot = self.window.display_snapshot()  # re-render requested, not shown yet
        self.assertEqual(snapshot.stretch, "linear")
        self.assertEqual(pixels(snapshot.image), EXPECTED)
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertEqual(self.window.display_snapshot().stretch, "sqrt")

    def test_cube_plane_and_hdu_in_name(self):
        path = self.dir / "cube.fits"
        fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(np.zeros((3, 2, 2), np.float32))]).writeto(path)
        self.open(path)
        self.window.step_plane(1)
        self.assertTrue(wait_for(self.window.frameChanged))
        self.action.trigger()
        self.assertEqual(Path(self.chosen[0]).name, "cube_hdu1_p2_display.png")

    def test_ordinary_image_round_trip(self):
        image = QImage(3, 2, QImage.Format.Format_ARGB32)
        for i, colour in enumerate([0xFFFF0000, 0xFF00FF00, 0xFF0000FF, 0x80FFFFFF, 0xFF000000, 0x00000000]):
            image.setPixel(i % 3, i // 3, colour)
        path = self.dir / "photo.png"
        image.save(str(path))
        self.open(path)
        self.window.set_adjust(2.0, 0.3)  # contrast and bias do not apply to ordinary images
        self.action.trigger()
        self.assertEqual(Path(self.chosen[0]).name, "photo_display.png")
        back = QImage(str(self.out)).convertToFormat(QImage.Format.Format_ARGB32)
        self.assertEqual([back.pixel(x, y) for y in range(2) for x in range(3)],
                         [image.pixel(x, y) for y in range(2) for x in range(3)])

    def test_nothing_to_export(self):
        self.assertFalse(self.action.isEnabled())
        self.action.setEnabled(True)  # e.g. triggered just as the image went away
        self.action.trigger()
        self.assertEqual(self.window.canvas.toast(), "没有可导出的图像")
        self.assertFalse(self.out.exists())

    def test_cancelled_dialog_writes_nothing(self):
        self.show_reference()
        self.host.save_dialog = lambda *_: ""
        self.action.trigger()
        self.assertFalse(self.out.exists())

    def test_export_with_a_test_snapshot(self):
        """The save path alone, without the window: suffix added, source never overwritten."""
        gray = np.array([[10, 20, 30], [40, 50, 60]], np.uint8)
        image = QImage(gray.data, 3, 2, 3, QImage.Format.Format_Grayscale8).copy()
        source = self.dir / "src.fits"
        snapshot = DisplaySnapshot(image=image, path=source, kind="fits", hdu=0, plane=0, stretch="log",
                                   interval="zscale", limits=(1.5, 9.0))
        saved = self.plugin.export_snapshot(snapshot, self.dir / "plain")
        self.assertEqual(saved.name, "plain.png")
        self.assertEqual(pixels(QImage(str(saved))), gray.ravel().tolist())
        self.assertIn("limits=1.5,9 (zscale)", QImage(str(saved)).text("Comment"))
        png_source = self.dir / "photo.png"
        png_source.write_bytes(b"original")
        with self.assertRaises(ValueError):
            self.plugin.export_snapshot(DisplaySnapshot(image=image, path=png_source, kind="raster"), png_source)
        self.assertEqual(png_source.read_bytes(), b"original")


    def test_fits_grayscale_uses_bottom_origin_and_display_values(self):
        self.show_reference()
        self.out = self.out.with_suffix(".fit")
        self.options.return_value = self.plugin.Options("fits")
        self.action.trigger()
        self.assertEqual(Path(self.chosen[0]).name, "ref_display.fits")
        with fits.open(self.out, checksum=True) as hdus:
            self.assertEqual(len(hdus), 1)
            self.assertEqual(hdus[0].header["AVTYPE"], "DISPLAY")
            self.assertEqual(hdus[0].header["AVNLAYER"], 0)
            self.assertEqual(hdus[0].verify_checksum(), 1)
            self.assertEqual(hdus[0].data.dtype, np.uint8)
            np.testing.assert_array_equal(hdus[0].data, np.array(EXPECTED).reshape(2, 2)[::-1])

    def test_fits_selected_cube_plane_with_nan_unit_and_sky_coordinates(self):
        from astropy.wcs import WCS
        from PySide6.QtGui import QColor
        path = self.dir / "原图.fits"
        data = np.arange(2 * 27 * 41, dtype=np.float32).reshape(2, 27, 41)
        data[1, 0, 1] = np.nan
        header = fits.Header({"DATE-OBS": "2026-12-01T14:30:09", "BUNIT": "adu", "EXPTIME": 2.5,
                              "CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN", "CTYPE3": "TIME",
                              "CRPIX1": 20., "CRPIX2": 13., "CRVAL1": 10., "CRVAL2": 40.,
                              "CDELT1": -.002, "CDELT2": .002})
        fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(data, header)]).writeto(path)
        self.open(path)
        self.window.step_plane(1)
        self.assertTrue(wait_for(self.window.frameChanged))
        self.host.overlay_add_cross(self.host.get("png_export"), 8, 5, 4, QColor("red"), 2)
        layers = tuple(layer for layer in self.host.export_layers() if layer.kind == "cross")
        self.assertEqual(len(layers), 1)
        self.assertIn("(9.0, 6.0)", layers[0].label)
        self.out = self.out.with_suffix(".FITS")
        self.options.return_value = self.plugin.Options("fits", layers, True)
        self.action.trigger()
        self.assertEqual(Path(self.chosen[0]).name, "原图_hdu1_p2_display.fits")
        np.testing.assert_array_equal(self.window.frame.data, data[1])
        with fits.open(self.out, checksum=True) as hdus:
            self.assertEqual(len(hdus), 2)
            raw, display = hdus[0], hdus["DISPLAY"]
            self.assertEqual(raw.header["AVTYPE"], "SCIENCE")
            self.assertEqual(raw.header["BUNIT"], "adu")
            self.assertNotIn("CTYPE3", raw.header)
            self.assertNotIn("BUNIT", display.header)
            self.assertEqual(display.header["COLORORD"], "RGB")
            self.assertEqual(display.header["AVNLAYER"], 1)
            np.testing.assert_array_equal(raw.data, data[1])
            self.assertEqual(display.data.shape, (3, 27, 41))
            np.testing.assert_array_equal(display.data[:, 5, 8], [255, 0, 0])
            self.assertEqual(len(set(display.data[:, 21, 8])), 1)
            for hdu in hdus:
                self.assertEqual(hdu.verify_checksum(), 1)
                self.assertEqual(hdu.verify_datasum(), 1)
                self.assertEqual(hdu.header["AVHDU"], 1)
                self.assertEqual(hdu.header["AVPLANE"], 2)
                self.assertEqual(hdu.header["DATE-OBS"], header["DATE-OBS"])
                self.assertEqual(hdu.header["EXPTIME"], 2.5)
                sky = WCS(hdu.header).celestial.pixel_to_world_values(8, 5)
                np.testing.assert_allclose(sky, self.window.frame.wcs.pixel_to_world_values(8, 5), atol=1e-10)

    def test_eps_rgb_stride_alpha_and_fits_plane_layout(self):
        import zlib
        image = QImage(3, 2, QImage.Format.Format_ARGB32)
        image.fill(0)
        image.setPixel(0, 0, 0xFFFF0000)
        image.setPixel(1, 0, 0xFF00FF00)
        image.setPixel(2, 0, 0xFF0000FF)
        image.setPixel(2, 1, 0x80FFFFFF)
        expected = np.array([[[255, 0, 0], [0, 255, 0], [0, 0, 255]],
                             [[0, 0, 0], [0, 0, 0], [128, 128, 128]]], dtype=np.uint8)
        snapshot = DisplaySnapshot(image, self.dir / "abc.png", "raster")
        eps = self.plugin.export_snapshot(snapshot, self.dir / "eps-test", fmt="eps")
        contents = eps.read_bytes()
        self.assertTrue(contents.startswith(b"%!PS-Adobe-3.0 EPSF-3.0"))
        self.assertIn(b"%%BoundingBox: 0 0 3 2", contents)
        self.assertIn(b"/ImageMatrix [3 0 0 -2 0 2]", contents)
        encoded = contents.split(b">> image\n")[1].split(b">")[0]
        self.assertEqual(zlib.decompress(bytes.fromhex(encoded.decode("ascii"))), expected.tobytes())
        rgb = self.plugin.export_snapshot(snapshot, self.dir / "rgb.fts")
        np.testing.assert_array_equal(fits.getdata(rgb), expected[::-1].transpose(2, 0, 1))

    def test_real_dialog_layers_selective_and_frozen_during_save(self):
        from PySide6.QtCore import QPointF
        from PySide6.QtGui import QColor
        from astroview_lite.canvas import HudPanel, OverlayCircle, OverlayCross, OverlayLine, OverlayText
        self.open(self.fits_file("sky.fits", np.zeros((300, 501))))
        canvas = self.window.canvas
        canvas.zoom_to(3.0)
        canvas.set_marker(QPointF(80.5, 125.5))
        canvas.set_overlay("auto_detect", [
            OverlayCross(37.5, 42.5, 6, QColor("red")), OverlayCircle(90.5, 92.5, 8, QColor("blue")),
            OverlayLine(((3.5, 150.5), (200.5, 160.5)), QColor("cyan")),
            OverlayText(100, 40, "A", QColor("yellow"))])
        canvas.set_hud("test", HudPanel("探测结果", (("X", "38"),)))
        canvas.set_info_bar(True)
        canvas.set_info_text("frame", "position", "300%")
        canvas.show_toast("test", 2000)
        snap = self.window.display_snapshot()
        self.choice.stop()
        errors = []

        def inspect():
            dialog = application().activeModalWidget()
            try:
                self.assertIsInstance(dialog, self.plugin.ExportDialog)
                self.assertEqual(dialog.options(), self.plugin.Options())
                self.assertFalse(dialog.keep.isVisible())
                dialog.format_box.setCurrentIndex(dialog.format_box.findData("fits"))
                self.assertTrue(dialog.keep.isVisible() and dialog.options().preserve)
                dialog.keep.click()
                self.assertFalse(dialog.options().preserve)
                dialog.format_box.setCurrentIndex(dialog.format_box.findData("png"))
                items = {layer.kind: item for item, layer in dialog.items}
                self.assertTrue({"line", "circle", "text", "cross", "hud", "marker",
                                 "minimap", "info", "toast"}.issubset(items))
                items["cross"].parent().setCheckState(0, Qt.CheckState.Checked)
                self.assertEqual({x.kind for x in dialog.preview.layers}, {"line", "circle", "text", "cross"})
                dialog.select("all")
                self.assertEqual(len(dialog.preview.layers), len(dialog.items))
                dialog.select("marks")
                self.assertEqual({x.kind for x in dialog.preview.layers},
                                 {"line", "circle", "text", "cross", "marker"})
                dialog.select("none")
                items["cross"].setCheckState(0, Qt.CheckState.Checked)
                self.assertEqual([x.kind for x in dialog.preview.layers], ["cross"])
                self.assertEqual(items["cross"].parent().checkState(0), Qt.CheckState.PartiallyChecked)
                canvas.set_overlay("auto_detect", [])
                canvas.set_marker(None)
                canvas.set_hud("test", None)
                canvas.fit()
                dialog.accept()
            except BaseException as exc:
                errors.append(exc)
                if dialog is not None:
                    dialog.reject()

        QTimer.singleShot(0, inspect)
        self.action.trigger()
        if errors:
            raise errors[0]
        self.assertFalse(any(x.kind in ("cross", "minimap", "marker") or x.label == "探测结果"
                             for x in self.host.export_layers()))
        back = QImage(str(self.out))
        self.assertEqual(back.size(), snap.image.size())
        self.assertEqual(back.pixelColor(37, 42), QColor("red"))
        for x, y in [(98, 92), (3, 150), (90, 125), (450, 20), (200, 295)]:
            self.assertEqual(back.pixelColor(x, y), snap.image.pixelColor(x, y))

    def test_failed_export_cleans_temporary_and_protects_existing_files(self):
        source = self.show_reference()
        snap = self.window.display_snapshot()
        with self.assertRaises(ValueError):
            self.plugin.export_snapshot(snap, source)
        with self.assertRaises(ValueError):
            self.plugin.export_snapshot(snap, self.out, fmt="fits")
        out = self.out.with_suffix(".eps")
        out.write_bytes(b"previous file")
        with mock.patch.object(self.plugin, "_write_eps", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.plugin.export_snapshot(snap, out)
        self.assertEqual(out.read_bytes(), b"previous file")
        self.assertEqual(list(out.parent.iterdir()), [out])
        self.options.return_value = None
        self.action.trigger()
        self.assertEqual(self.chosen, [])


if __name__ == "__main__":
    unittest.main()
