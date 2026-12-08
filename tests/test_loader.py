import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from astropy.io import fits
import numpy as np

from helpers import application
from astroview_lite.loader import LoadError, format_world, list_images, load, natural_key

application()
from PySide6.QtGui import QColor, QImage  # noqa: E402


def wcs_header(ctype=("RA---TAN", "DEC--TAN"), crval=(150.0, 2.5)):
    return fits.Header({"CTYPE1": ctype[0], "CTYPE2": ctype[1], "CRVAL1": crval[0],
                        "CRVAL2": crval[1], "CRPIX1": 1.0, "CRPIX2": 1.0,
                        "CDELT1": -0.001, "CDELT2": 0.001})


class LoaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, name, hdus):
        path = self.dir / name
        fits.HDUList(hdus).writeto(path)
        return path

    def test_simple_image(self):
        data = np.arange(12, dtype=">f4").reshape(3, 4)
        header = fits.Header({"BUNIT": "ADU", "OBJECT": "M42"})
        frame = load(self.write("a.fits", [fits.PrimaryHDU(data, header)]))
        self.assertEqual((frame.kind, frame.width, frame.height), ("fits", 4, 3))
        self.assertTrue(frame.data.dtype.isnative)
        np.testing.assert_array_equal(frame.data, data)
        self.assertEqual(frame.unit, "ADU")
        self.assertIn("OBJECT  = 'M42 ", frame.header)
        self.assertIsNone(frame.wcs)

    def test_scaled_integers(self):
        hdu = fits.PrimaryHDU(np.array([[0, 1], [2, 3]], dtype=np.int16))
        hdu.header["BSCALE"], hdu.header["BZERO"] = 2.0, 100.0
        path = self.dir / "scaled.fits"
        hdu.writeto(path, output_verify="silentfix")
        with fits.open(path, do_not_scale_image_data=True) as raw:
            raw_values = raw[0].data.copy()
        frame = load(path)
        np.testing.assert_allclose(frame.data, raw_values * 2.0 + 100.0)
        self.assertIn("BSCALE", frame.header)

    def test_extensions_and_hdu_choice(self):
        table = fits.BinTableHDU.from_columns([fits.Column("a", "E", array=np.zeros(3))])
        path = self.write("mef.fits", [fits.PrimaryHDU(), table,
                                       fits.ImageHDU(np.ones((5, 6)), name="SCI"),
                                       fits.ImageHDU(np.zeros((7, 8), dtype=np.int16), name="DQ")])
        frame = load(path)
        self.assertEqual([h.index for h in frame.hdus], [2, 3])
        self.assertEqual((frame.hdu_index, frame.width, frame.height), (2, 6, 5))
        self.assertEqual(load(path, hdu_index=3).hdu.name, "DQ")
        self.assertEqual(load(path, hdu_index=1).hdu_index, 2)  # table falls back to first image

    def test_cube_planes(self):
        cube = np.arange(2 * 3 * 4 * 5, dtype=np.float32).reshape(2, 3, 4, 5)
        path = self.write("cube.fits", [fits.PrimaryHDU(cube)])
        frame = load(path, plane=4)
        self.assertEqual(frame.hdu.planes, 6)
        self.assertEqual(frame.plane, 4)
        np.testing.assert_array_equal(frame.data, cube[1, 1])
        self.assertEqual(load(path, plane=99).plane, 5)

    def test_compressed_hdu_cube_and_gzip(self):
        cube = np.arange(3 * 8 * 9, dtype=np.int32).reshape(3, 8, 9)
        path = self.write("comp.fits", [fits.PrimaryHDU(), fits.CompImageHDU(cube)])
        np.testing.assert_array_equal(load(path, plane=2).data, cube[2])
        gz = self.write("plain.fits.gz", [fits.PrimaryHDU(cube[0])])
        np.testing.assert_array_equal(load(gz).data, cube[0])

    def test_wcs_formatting(self):
        frame = load(self.write("wcs.fits", [fits.PrimaryHDU(np.zeros((4, 4)), wcs_header())]))
        self.assertEqual(format_world(frame.wcs, 0.0, 0.0), "RA 10:00:00.00  Dec +02:30:00.0")
        galactic = load(self.write("gal.fits", [fits.PrimaryHDU(
            np.zeros((4, 4)), wcs_header(("GLON-CAR", "GLAT-CAR"), (10.0, -1.0)))]))
        self.assertEqual(format_world(galactic.wcs, 0.0, 0.0), "GLON  10.00000°  GLAT  -1.00000°")
        self.assertEqual(format_world(None, 0.0, 0.0), "")

    def test_sexagesimal_carry(self):
        frame = load(self.write("edge.fits", [fits.PrimaryHDU(
            np.zeros((2, 2)), wcs_header(crval=(359.9999999999, -0.5)))]))
        self.assertEqual(format_world(frame.wcs, 0.0, 0.0), "RA 00:00:00.00  Dec -00:30:00.0")

    def test_invalid_files(self):
        table = fits.BinTableHDU.from_columns([fits.Column("a", "E", array=np.zeros(3))])
        with self.assertRaises(LoadError):
            load(self.write("table.fits", [fits.PrimaryHDU(), table]))
        junk = self.dir / "junk.fits"
        junk.write_bytes(b"not a fits file at all" * 10)
        with self.assertRaises(LoadError):
            load(junk)
        with self.assertRaises(LoadError):
            load(self.dir / "missing.fits")

    def test_fits_detected_by_content(self):
        path = self.write("frame.dat", [fits.PrimaryHDU(np.ones((2, 3)))])
        self.assertEqual(load(path).kind, "fits")

    def test_raster(self):
        image = QImage(5, 3, QImage.Format.Format_RGB32)
        image.fill(QColor(10, 20, 30))
        path = self.dir / "photo.png"
        self.assertTrue(image.save(str(path)))
        frame = load(path)
        self.assertEqual((frame.kind, frame.width, frame.height, frame.description), ("raster", 5, 3, "PNG"))

    def test_list_images_natural_order(self):
        for name in ("img10.fits", "img2.fits", "IMG1.FIT", "notes.txt", "b.png", "c.fits.gz"):
            (self.dir / name).write_bytes(b"")
        (self.dir / "sub.fits").mkdir()
        names = [p.name for p in list_images(self.dir)]
        self.assertEqual(names, ["b.png", "c.fits.gz", "IMG1.FIT", "img2.fits", "img10.fits"])

    def test_natural_key_handles_any_name(self):
        # "²" (superscript two) passes str.isdigit() but is not a decimal digit.
        names = ["m².fits", "10.fits", "a10b2.fits", "a10b10.fits", "1²2.fits", "a2.fits"]
        ordered = [p.name for p in sorted((Path(n) for n in names), key=natural_key)]
        self.assertEqual(ordered, ["1²2.fits", "10.fits", "a2.fits", "a10b2.fits", "a10b10.fits",
                                   "m².fits"])

    def test_astropy_is_imported_lazily(self):
        # The window must be able to appear before Astropy (most of the start-up time) is loaded.
        code = "import sys, astroview_lite.window; print('astropy' in sys.modules)"
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                   QT_QPA_PLATFORM="offscreen")
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.stdout.strip(), "False", out.stderr)


if __name__ == "__main__":
    unittest.main()
