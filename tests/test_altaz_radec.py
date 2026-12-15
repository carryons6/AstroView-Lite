"""The altaz_radec example plugin: pointing from alt-az headers, the ICRS conversion, the WCS it derives,
and its use by moving_target and multi_target."""
import dataclasses
from datetime import datetime, timedelta
import importlib.util
import math
import os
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
from PySide6.QtCore import QPointF, QSettings, Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402

from astroview_lite.canvas import OverlayCircle, OverlayText  # noqa: E402

try:
    import sep
except ImportError:  # the core viewer does not need it
    sep = None

EXAMPLES = Path(__file__).resolve().parents[1] / "plugin-examples"
if not (EXAMPLES / "altaz_radec").exists():
    raise unittest.SkipTest("Optional plugin examples are not present in this checkout")


def _load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_for_altaz_test", EXAMPLES / name / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # as the plugin host does; dataclasses look the module up
    spec.loader.exec_module(module)
    return module


mt = _load("moving_target")
az = _load("altaz_radec")
SITES = _load("observatory_sites").ObservatorySites()
DAY = 86400.0
BASE = datetime(2026, 12, 8, 6, 46, 24, 661000)
BASE_SECONDS = (BASE - datetime(1858, 11, 17)).total_seconds()
YAOAN = {"NAXIS1": 640, "NAXIS2": 512, "AZIMUTH": 134.86404, "ELEVATIO": 34.61818,
         "DATE-OBS": "2026-12-08T06:46:24.661", "DATE-MOD": "MIDDLE", "EXPTIME": 0.008, "TIMESYS": "UTC",
         "ANGRESX": 1.94, "ANGRESY": 1.94, "FILTER": "J", "TELESCOP": "YaoAn-01",
         "LONGITUD": 101.18167, "LATITUDE": 25.52694, "ALTITUDE": 2015.0}


def yaoan(**geometry):
    """Settings changing the 40CM多波段望远镜's geometry."""
    return {"profiles": {"yaoan-40cm": geometry}}


def cards(**changes):
    values = {**YAOAN, **changes}
    return mt.Cards({key: value for key, value in values.items() if value is not None})


def pointing(settings=None, **changes):
    return az.read_pointing(cards(**changes), az.check_settings(settings or {}), sites=SITES,
                            frame_time=mt.auto_time)


def altaz_of(p, ra, dec):
    """Observed azimuth and elevation of ICRS (ra, dec) from p's site, at p's time, through p's atmosphere."""
    import astropy.units as u
    from astropy.coordinates import AltAz, EarthLocation, SkyCoord
    from astropy.time import Time
    with az.offline_iers():
        when = Time(p.t / DAY, format="mjd", scale=p.scale)
        location = EarthLocation.from_geodetic(p.site.lon * u.deg, p.site.lat * u.deg, p.site.height * u.m)
        options = {}
        if p.atmosphere is not None:
            a = p.atmosphere
            options = dict(pressure=a.pressure * u.hPa, temperature=a.temperature * u.deg_C,
                           relative_humidity=a.humidity, obswl=a.wavelength * u.micron)
        seen = SkyCoord(ra * u.deg, dec * u.deg).transform_to(AltAz(obstime=when, location=location, **options))
        return float(seen.az.deg), float(seen.alt.deg)


class PointingTests(unittest.TestCase):
    """Reading the pointing, pixel scale, site and time from headers, and the pixel geometry."""

    def test_defaults_follow_the_yaoan_cameras(self):
        p = pointing()
        self.assertEqual((p.cx, p.cy, p.width, p.height), (319.5, 255.5, 640, 512))
        # The star calibration: 1.925″/px (the header says 1.94), axes turned by +0.342°.
        self.assertEqual((p.az, p.el, p.sx, p.sy, p.scale_source), (134.86404, 34.61818, 1.925, 1.925, "设定"))
        self.assertEqual((p.x_sign, p.y_sign, p.rotation), (1, -1, 0.342))
        self.assertEqual((p.profile, p.telescope, p.calibrated), ("yaoan-40cm", "40CM多波段望远镜（姚安测站）", True))
        header = pointing(yaoan(scale_auto=True))
        self.assertEqual((header.sx, header.sy, header.scale_source), (1.94, 1.94, "ANGRESX/ANGRESY"))
        self.assertAlmostEqual(p.t, BASE_SECONDS, places=3)  # DATE-MOD = MIDDLE: DATE-OBS is mid-exposure
        self.assertIn("DATE-MOD=MIDDLE", p.time_source)
        self.assertEqual((p.scale, p.site.lon, p.site.lat, p.site.height), ("utc", 101.18167, 25.52694, 2015.0))
        self.assertAlmostEqual(p.atmosphere.pressure, 793.5, delta=1.0)  # standard atmosphere at 2015 m
        self.assertEqual((p.atmosphere.wavelength, p.atmosphere.wavelength_source), (1.25, "FILTER=J"))
        np.testing.assert_allclose(p.horizontal(p.cx, p.cy), (p.az, p.el), rtol=0, atol=1e-12)
        # x to the right: azimuth increases; y up the screen (FITS rows go up): elevation decreases.
        plain = pointing(yaoan(rotation=0.0))
        right, up = plain.horizontal(p.cx + 100, p.cy), plain.horizontal(p.cx, p.cy + 100)
        cos_el = math.cos(math.radians(p.el))
        self.assertAlmostEqual((right[0] - p.az) * cos_el * 3600, 192.5, delta=0.01)
        self.assertAlmostEqual((right[1] - p.el) * 3600, 0.0, delta=0.1)
        self.assertAlmostEqual((up[1] - p.el) * 3600, -192.5, delta=1e-3)  # tan projection: 6e-5″ short
        self.assertAlmostEqual(up[0], p.az, places=9)

    def test_matches_the_star_calibration(self):
        """The mapping of Desktop/nir/JH radec_rates_1208.py: x' - xc = c dx - s dy, y' - yc = s dx + c dy, then
        x' along AZ cos EL and y' along -EL at 1.925″/px."""
        p = pointing()
        c, s = math.cos(math.radians(0.342)), math.sin(math.radians(0.342))
        for dx, dy in ((212.6, 87.7), (-300.0, 200.0), (5.0, -240.0)):
            xi, eta = p.offset(p.cx + dx, p.cy + dy)
            self.assertAlmostEqual(xi, 1.925 * (c * dx - s * dy), places=9)
            self.assertAlmostEqual(eta, -1.925 * (s * dx + c * dy), places=9)
        # Their first OBJ21 frame (a field star; tle_1208.py, no rotation): DS9 (533.09, 344.19) at the header
        # pointing (134.86404, 34.61818) is AZ 135.00210, EL 34.57129 (apparent).
        plain = pointing(yaoan(rotation=0.0))
        az_app, el_app = plain.horizontal(533.09 - 1, 344.19 - 1)
        self.assertAlmostEqual(az_app, 135.00210, delta=0.3 / 3600)
        self.assertAlmostEqual(el_app, 34.57129, delta=0.3 / 3600)

    def test_flips_rotation_boresight_and_scale(self):
        flipped = pointing(yaoan(x_az="decrease", y_el="increase", rotation=0.0))
        self.assertLess(flipped.horizontal(flipped.cx + 10, flipped.cy)[0], flipped.az)
        self.assertGreater(flipped.horizontal(flipped.cx, flipped.cy + 10)[1], flipped.el)
        turned = pointing(yaoan(rotation=90.0))
        xi, eta = turned.offset(turned.cx + 100, turned.cy)
        self.assertAlmostEqual(xi, 0.0, places=9)
        self.assertAlmostEqual(eta, -192.5, places=9)  # +x turned anticlockwise is +y: elevation decreasing
        moved = pointing(yaoan(center_auto=False, center_x=100.0, center_y=50.0, scale_auto=False, scale=2.5))
        self.assertEqual((moved.cx, moved.cy, moved.sx, moved.sy, moved.scale_source), (99.0, 49.0, 2.5, 2.5, "设定"))
        np.testing.assert_allclose(moved.horizontal(99.0, 49.0), (moved.az, moved.el), rtol=0, atol=1e-12)
        self.assertIsNone(pointing(yaoan(refraction=False)).atmosphere)
        fixed = pointing({"pressure": 700.0, "wavelength": 0.6})
        self.assertEqual((fixed.atmosphere.pressure, fixed.atmosphere.wavelength), (700.0, 0.6))

    def test_header_variants_and_reasons(self):
        self.assertAlmostEqual(az.parse_angle("101:10:54"), 101.181667, places=6)
        self.assertAlmostEqual(az.parse_angle("-25 31 37"), -25.526944, places=6)
        self.assertEqual((az.parse_angle("25.5 S"), az.parse_angle(12), az.parse_angle("abc")), (-25.5, 12.0, None))
        sexagesimal = pointing(LONGITUD=None, LATITUDE=None, ALTITUDE=None, SITELONG="101:10:54.0",
                               SITELAT="+25:31:36.98", SITEELEV=2015)
        self.assertAlmostEqual(sexagesimal.site.lat, 25.52694, places=5)
        self.assertEqual(sexagesimal.site.source, "SITELONG/SITELAT/SITEELEV")
        catalogue = pointing(LONGITUD=None, LATITUDE=None, ALTITUDE=None)  # TELESCOP = YaoAn-01
        self.assertEqual((catalogue.site.lon, catalogue.site.lat), (101.18167, 25.52694))
        self.assertIn("TELESCOP=YaoAn-01", catalogue.site.source)
        self.assertIn("站址", pointing(LONGITUD=None, LATITUDE=None, TELESCOP="elsewhere"))
        optics = pointing(yaoan(scale_auto=True), ANGRESX=None, ANGRESY=None, FOCALLEN=1594.0, XPIXSZ=15.0)
        self.assertAlmostEqual(optics.sx, 1.941, places=3)
        self.assertEqual(optics.scale_source, "XPIXSZ/FOCALLEN")
        self.assertIn("像素比例", pointing(yaoan(scale_auto=True), ANGRESX=None, ANGRESY=None))
        self.assertEqual(pointing(ANGRESX=None, ANGRESY=None).sx, 1.925)  # the calibrated scale needs no keyword
        self.assertIn("AZIMUTH", pointing(AZIMUTH=None))
        self.assertIn("ELEVATIO", pointing(ELEVATIO=None))
        self.assertIn("超出", pointing(ELEVATIO=95.0))
        self.assertIn("曝光时刻", pointing(**{"DATE-OBS": None}))
        self.assertIn("NAXIS1", pointing(NAXIS1=None))
        self.assertIn("AZ", pointing(yaoan(az_key="az", el_key="ALT")))  # keys are upper-cased
        renamed = pointing(yaoan(az_key="TELAZ", el_key="TELALT"), TELAZ=10.0, TELALT=60.0)
        self.assertEqual((renamed.az, renamed.el), (10.0, 60.0))
        self.assertEqual(pointing(TIMESYS="TT").scale, "tt")
        gps = pointing(TIMESYS="GPS")
        self.assertEqual(gps.scale, "tai")
        self.assertAlmostEqual(gps.t - BASE_SECONDS, 19.0, places=3)
        self.assertIn("TIMESYS", pointing(TIMESYS="LOCAL").notes[0])

    def test_settings_are_checked(self):
        checked = az.check_settings({"profiles": {"yaoan-40cm": {"x_az": "sideways", "rotation": 400.0, "scale": -1,
                                                                 "y_el": "increase", "other": 1, "az_key": " telaz ",
                                                                 "refraction": "yes"},
                                                  "generic": "broken", "unknown": {"rotation": 1.0}},
                                     "az_key": "OBJCTAZ", "refraction": False, "humidity": 70,
                                     "pressure": float("nan"), "other": 1, "x_az": "decrease"})
        own = checked["profiles"]["yaoan-40cm"]
        self.assertEqual((own["x_az"], own["y_el"], own["rotation"], own["scale"]), ("increase", "increase", 0.342, 1.925))
        self.assertEqual((own["az_key"], own["el_key"], own["refraction"]), ("TELAZ", "ELEVATIO", True))
        self.assertEqual(checked["profiles"]["generic"], az.GENERIC_GEOMETRY)
        self.assertEqual(set(checked["profiles"]), {"yaoan-40cm", "honghe-40cm", "generic"})
        self.assertEqual((checked["humidity"], checked["pressure"]), (70.0, 0.0))
        self.assertFalse({"other", "x_az", "az_key", "refraction"} & set(checked))  # per telescope since 1.2.0
        self.assertEqual(az.check_settings("broken"), az.DEFAULTS)
        self.assertEqual(az.orientation_text(az.CALIBRATIONS["yaoan-40cm"]), "x→方位增 · y→高度减 · 旋转 0.342°")
        self.assertEqual(az.orientation_text(az.GENERIC_GEOMETRY), "x→方位增 · y→高度增 · 旋转 0°")

    def test_the_calibration_belongs_to_the_40cm_telescope(self):
        telescope = SITES.get_telescope("YaoAn-01")
        self.assertEqual((telescope.id, telescope.name, SITES.site_of(telescope).name),
                         ("yaoan-40cm", "40CM多波段望远镜", "姚安测站"))
        self.assertIn(telescope, SITES.list_telescopes())
        self.assertIs(SITES.get_telescope(" yaoan-01 "), telescope)
        with self.assertRaises(KeyError):
            SITES.get_telescope("Other-01")
        for name in ("YaoAn-01", " yaoan-01 ", "yaoan-40cm"):
            with self.subTest(name=name):
                self.assertEqual(pointing(TELESCOP=name).profile, "yaoan-40cm")
        with self.assertRaises(KeyError):  # both 40 cm telescopes share the name: it identifies neither
            SITES.get_telescope("40CM多波段望远镜")
        # Any other telescope: the generic profile, x along azimuth up, y along elevation up, header scale.
        other = pointing(TELESCOP="Other-01")
        self.assertEqual((other.profile, other.calibrated, other.telescope),
                         ("generic", False, "未登记的望远镜（TELESCOP=Other-01）"))
        self.assertEqual((other.x_sign, other.y_sign, other.rotation, other.sx, other.scale_source),
                         (1, 1, 0.0, 1.94, "ANGRESX/ANGRESY"))
        self.assertEqual(pointing(TELESCOP=None).telescope, "未登记的望远镜（无 TELESCOP）")
        self.assertEqual(az.read_pointing(cards(), az.check_settings({}), frame_time=mt.auto_time).profile,
                         "generic")  # without the catalogue no telescope is known
        # Each profile changes on its own.
        settings = {"profiles": {"generic": {"rotation": 5.0}}}
        self.assertEqual((pointing(settings).rotation, pointing(settings, TELESCOP="Other-01").rotation), (0.342, 5.0))
        self.assertEqual(az.profile_label("yaoan-40cm", SITES), "40CM多波段望远镜（姚安测站，TELESCOP=YaoAn-01）")
        self.assertEqual(az.profile_label("honghe-40cm", SITES), "40CM多波段望远镜（洪河测站，TELESCOP=HongHe-01）")
        self.assertEqual(pointing().state, "已标定")

    def test_the_honghe_station_and_its_40cm_telescope(self):
        """洪河测站 (TELESCOP = HongHe-01): the header of D:\\40CM MBT\\HONGHE\\20261211\\OBJ1's first frame."""
        honghe = dict(NAXIS1=640, NAXIS2=512, LONGITUD=133.50417, LATITUDE=47.58472, ALTITUDE=59.0, AZIMUTH=146.09457,
                      ELEVATIO=29.69839, ROTATOR=0, ROTAMODE="OFF", **{"DATE-OBS": "2026-12-11T06:57:45.904"},
                      **{"DATE-MOD": "MIDDLE"}, TIMESYS="UTC", EXPTIME=0.008, ORIGIN="HongHe", TELESCOP="HongHe-01",
                      FOCALLEN=1594, APERTURE=400, INSTRUME="Leadingoe", FILTER="J", ANGRESX=1.94, ANGRESY=1.94)
        site = SITES.get("洪河测站")
        self.assertEqual((site.id, site.longitude_deg, site.latitude_deg, site.altitude_m),
                         ("honghe", 133.50417, 47.58472, 59.0))
        for name in ("HongHe", "HongHe-01", "洪河", "honghe"):
            self.assertIs(SITES.get(name), site)
        telescope = SITES.get_telescope("HongHe-01")
        self.assertEqual((telescope.id, telescope.name, telescope.aperture_mm, telescope.focal_length_mm),
                         ("honghe-40cm", "40CM多波段望远镜", 400.0, 1594.0))
        self.assertIs(SITES.site_of(telescope), site)
        self.assertEqual([t.id for t in SITES.list_telescopes()], ["yaoan-40cm", "honghe-40cm"])
        p = az.read_pointing(mt.Cards(honghe), az.check_settings({}), sites=SITES, frame_time=mt.auto_time)
        self.assertEqual((p.profile, p.telescope, p.calibrated, p.state),
                         ("honghe-40cm", "40CM多波段望远镜（洪河测站）", False, "沿用姚安同型号的标定值，未单独标定"))
        self.assertEqual((p.x_sign, p.y_sign, p.rotation, p.sx), (1, -1, 0.342, 1.925))  # YaoAn-01's values
        self.assertEqual((p.site.lon, p.site.lat, p.site.height), (133.50417, 47.58472, 59.0))
        self.assertAlmostEqual(p.atmosphere.pressure, 1006.2, delta=0.5)  # standard atmosphere at 59 m
        # Without site keywords, the catalogue gives the station; the profile is its own.
        bare = {k: v for k, v in honghe.items() if k not in ("LONGITUD", "LATITUDE", "ALTITUDE")}
        q = az.read_pointing(mt.Cards(bare), az.check_settings({}), sites=SITES, frame_time=mt.auto_time)
        self.assertEqual((q.site.lon, q.site.lat, q.site.height), (133.50417, 47.58472, 59.0))
        self.assertIn("洪河测站", q.site.source)
        settings = az.check_settings({"profiles": {"honghe-40cm": {"rotation": 1.5}}})
        own = az.read_pointing(mt.Cards(honghe), settings, sites=SITES, frame_time=mt.auto_time)
        self.assertEqual((own.rotation, pointing(settings).rotation), (1.5, 0.342))
        ra, dec, status = az.equatorial([p], [p.az], [p.el])
        self.assertTrue(math.isfinite(ra[0]) and math.isfinite(dec[0]))
        self.assertEqual(status[0], az.IERS_PREDICTED)

    def test_an_ascom_telescope_through_the_generic_profile(self):
        """Another telescope (Desktop\\nir\\26-11-11\\geo-600, QHY600 behind 5.6 m focal length): no TELESCOP,
        ASCOM keywords, an altitude without refraction. Its own OBJCTRA/OBJCTDEC check the field centre."""
        from astropy.coordinates import SkyCoord
        import astropy.units as u
        ascom = mt.Cards({"NAXIS1": 4800, "NAXIS2": 3211, "TELESCOP": "", "INSTRUME": "QHYCCD-Cameras-Capture",
                          "DATE-OBS": "2026-11-11T15:12:07", "EXPTIME": 2.0, "OBJCTAZ": "126.4788",
                          "OBJCTALT": " 29.1518", "OBJCTRA": "03 49 06", "OBJCTDEC": "-05 56 08",
                          "SITELONG": "93 53 10", "SITELAT": "38 35 19", "FOCALLEN": 5600.0, "XPIXSZ": 7.52})
        self.assertEqual(az.read_pointing(ascom, az.check_settings({}), sites=SITES, frame_time=mt.auto_time),
                         "头信息中没有方位角 AZIMUTH")  # until the generic profile names its keywords
        settings = az.check_settings({"profiles": {"generic": {"az_key": "OBJCTAZ", "el_key": "OBJCTALT",
                                                               "refraction": False}}})
        p = az.read_pointing(ascom, settings, sites=SITES, frame_time=mt.auto_time)
        self.assertEqual((p.profile, p.telescope, p.atmosphere), ("generic", "未登记的望远镜（无 TELESCOP）", None))
        self.assertAlmostEqual(p.sx, 0.277, places=3)  # XPIXSZ / FOCALLEN
        self.assertAlmostEqual(p.site.lon, 93.886111, places=5)
        ra, dec, _ = az.equatorial([p], [p.az], [p.el])
        header = SkyCoord("03 49 06", "-05 56 08", unit=(u.hourangle, u.deg))
        self.assertLess(az.separation(ra[0], dec[0], header.ra.deg, header.dec.deg), 60)  # rounding of the keywords
        self.assertEqual(pointing(settings).az, 134.86404)  # the 40 cm telescope still reads AZIMUTH
        self.assertEqual(az.profile_label("generic", SITES), "其他望远镜（通用设置，未标定）")

    def test_sexagesimal(self):
        self.assertEqual((az.format_ra(316.86064), az.format_dec(-16.311833)), ("21:07:26.55", "-16:18:42.6"))
        self.assertEqual((az.format_ra(359.9999999), az.format_dec(0.0)), ("00:00:00.00", "+00:00:00.0"))
        self.assertEqual((mt.format_ra(316.86064), mt.format_dec(-16.311833)), ("21:07:26.55", "-16:18:42.6"))


class ConversionTests(unittest.TestCase):
    """Horizontal to ICRS with Astropy, and the equivalent WCS."""

    def test_inverts_astropy_with_and_without_refraction(self):
        star = (316.87261, -16.32529)  # near the YaoAn OBJ21 field
        for settings in ({}, yaoan(refraction=False)):
            p = pointing(settings)
            seen = altaz_of(p, *star)
            ra, dec, status = az.equatorial([p], [seen[0]], [seen[1]])
            self.assertLess(az.separation(ra[0], dec[0], *star), 1e-3, settings)
            self.assertEqual(status[0], az.IERS_PREDICTED)
        # The header's elevation is observed: removing refraction moves the result by about a minute of arc.
        refracted, plain = pointing(), pointing(yaoan(refraction=False))
        first = az.equatorial([refracted], [refracted.az], [refracted.el])
        second = az.equatorial([plain], [plain.az], [plain.el])
        moved = az.separation(first[0][0], first[1][0], second[0][0], second[1][0])
        self.assertAlmostEqual(moved, az.refraction(refracted.atmosphere, refracted.el), delta=1.0)
        self.assertGreater(moved, 60)
        # Low-elevation refraction stays positive and matches ERFA clamp (never goes negative near the horizon).
        at_5 = az.refraction(refracted.atmosphere, 5.0)
        at_1 = az.refraction(refracted.atmosphere, 1.0)
        at_01 = az.refraction(refracted.atmosphere, 0.1)
        self.assertGreater(at_5, 200.0)
        self.assertGreater(at_1, at_5)
        self.assertGreater(at_01, 400.0)
        self.assertAlmostEqual(at_1, at_01, delta=100.0)

    def test_read_site_falls_back_to_telescope_catalogue(self):
        yaoan_site = SITES.get("yaoan")

        class TelescopeOnlySites:
            def get(self, name):
                raise KeyError(name)

            def get_telescope(self, name):
                if name == "YaoAn-01":
                    return SITES.get_telescope(name)
                raise KeyError(name)

            def site_of(self, telescope):
                return yaoan_site

        bare = mt.Cards({k: v for k, v in YAOAN.items() if k not in ("LONGITUD", "LATITUDE", "ALTITUDE")})
        site = az.read_site(bare, TelescopeOnlySites())
        self.assertIsInstance(site, az.Site)
        self.assertEqual((site.lon, site.lat, site.height), (101.18167, 25.52694, 2015.0))
        self.assertIn("TELESCOP=YaoAn-01", site.source)

    def test_wcs_matches_the_exact_transform_across_the_frame(self):
        for el in (34.61818, 10.0):
            p = dataclasses.replace(pointing(), el=el)
            wcs = az.pointing_wcs([p])[0]
            self.assertIs(wcs.altaz, p)
            self.assertEqual(wcs.pixel_shape, (640, 512))
            xs, ys = np.meshgrid(np.linspace(-0.5, 639.5, 5), np.linspace(-0.5, 511.5, 5))
            xs, ys = xs.ravel(), ys.ravel()
            horizontal = [p.horizontal(x, y) for x, y in zip(xs, ys)]
            ra, dec, _ = az.equatorial([p] * len(xs), [h[0] for h in horizontal], [h[1] for h in horizontal])
            wra, wdec = wcs.pixel_to_world_values(xs, ys)
            worst = max(az.separation(*pair) for pair in zip(ra, dec, wra, wdec))
            self.assertLess(worst, 0.1, el)
            self.assertAlmostEqual(mt.pixel_scale(wcs), 1.925, delta=0.01)  # 10°: refraction stretches 0.3 %
        # Many frames in one call give the same WCS as one at a time.
        later = pointing(**{"DATE-OBS": "2026-12-08T06:46:34.661", "AZIMUTH": 135.0})
        both = az.pointing_wcs([pointing(), later])
        alone = az.pointing_wcs([later])[0]
        np.testing.assert_allclose(both[1].wcs.crval, alone.wcs.crval, rtol=0, atol=1e-10)
        np.testing.assert_allclose(both[1].wcs.cd, alone.wcs.cd, rtol=0, atol=1e-12)

    def test_beyond_the_iers_table(self):
        p = pointing(**{"DATE-OBS": "2031-01-01T00:00:00"})
        ra, dec, status = az.equatorial([p], [p.az], [p.el])
        self.assertTrue(math.isfinite(ra[0]) and math.isfinite(dec[0]))
        self.assertEqual(status[0], az.IERS_BEYOND)
        self.assertIn("UT1", az.iers_note(status[0]))
        self.assertEqual(az.iers_note(az.IERS_PREDICTED), "")


def write_altaz_sequence(folder: Path, count=6, *, shape=(120, 160), step=2.0, wcs_frames=()):
    """Frames ``step`` s apart from a telescope following a target that moves on the sky, with pointing jitter.

    The target moves 20″/s east and 10″/s north; the pointing wanders by tens of
    pixels around it, so in pixels the target jumps about while on the sky it
    moves steadily. Returns {path: (x, y, ra, dec)} with the target's true pixel
    position (from the plugin's own transform) and ICRS position. Frames in
    ``wcs_frames`` also carry a TAN WCS of their pointing in the header.
    """
    folder.mkdir(parents=True, exist_ok=True)
    jitter = ((0, 0), (25, -18), (-22, 14), (12, 24), (-16, -26), (20, 9), (-8, 17), (5, -12))
    ra0, dec0 = 316.87261, -16.32529
    settings = az.check_settings({})
    truth = {}
    height, width = shape
    for i in range(count):
        t = step * i
        ra = ra0 + 20 * t / math.cos(math.radians(dec0)) / 3600
        dec = dec0 + 10 * t / 3600
        when = BASE + timedelta(seconds=t)
        header = fits.Header()
        for key, value in YAOAN.items():
            if key not in ("NAXIS1", "NAXIS2"):
                header[key] = value
        header["DATE-OBS"] = when.isoformat(timespec="milliseconds")
        seed = az.read_pointing(mt.Cards({**dict(header), "NAXIS1": width, "NAXIS2": height}), settings,
                                sites=SITES, frame_time=mt.auto_time)
        target_az, target_el = altaz_of(seed, ra, dec)
        jx, jy = jitter[i % len(jitter)]
        # Put the boresight where the target appears about (jx, jy) pixels from the image centre
        # (+x: azimuth up, +y: elevation down).
        header["AZIMUTH"] = round(target_az - jx * 1.925 / 3600 / math.cos(math.radians(target_el)), 6)
        header["ELEVATIO"] = round(target_el + jy * 1.925 / 3600, 6)
        p = az.read_pointing(mt.Cards({**dict(header), "NAXIS1": width, "NAXIS2": height}), settings,
                             sites=SITES, frame_time=mt.auto_time)
        wcs = az.pointing_wcs([p])[0]
        x, y = (float(v) for v in wcs.world_to_pixel_values(ra, dec))
        yy, xx = np.mgrid[:height, :width]
        data = 100 + 6000 / (2 * np.pi * 1.5 ** 2) * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 1.5 ** 2))
        data += np.random.default_rng(20 + i).normal(0, 2.0, shape)
        if i in wcs_frames:
            header.update(wcs.to_header())
        path = folder / f"altaz_{i + 1:02d}.fits"
        fits.PrimaryHDU(data.astype(np.float32), header).writeto(path)
        truth[path] = (x, y, ra, dec)
    return truth


@unittest.skipIf(sep is None, "sep is not installed")
class WindowTests(unittest.TestCase):
    """All example plugins loaded into a window, on a synthetic alt-az sequence."""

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
        self.assertIn("altaz_radec", self.host.loaded(), self.host.get("altaz_radec").error)
        self.plugin = self.host.service("altaz_radec")
        self.tracker = self.host.service("moving_target")
        self.truth = write_altaz_sequence(self.dir / "seq", wcs_frames=(5,))
        self.frames = list(self.truth)

    def tearDown(self):
        for panel in (self.plugin.panel, self.tracker.panel):
            if panel is not None:
                panel.close()
        self.window.close()
        self._tmp.cleanup()

    def open(self, path):
        self.window.open_paths([path])
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def go(self, path):
        self.assertTrue(self.tracker.show(path))
        self.assertTrue(wait_for(self.window.frameChanged), "load timed out")

    def click(self, x, y):
        """A left click on zero-based pixel (x, y) of the frame shown, ending a pick."""
        self.assertTrue(self.canvas.is_picking())
        self.canvas.picked.emit(QPointF(x + 0.5, self.window.frame.height - y - 0.5))

    def test_actions_and_shortcuts(self):
        info = self.host.get("altaz_radec")
        direct = [a for a in info.actions if a.menu() is None]
        self.assertEqual([a.text() for a in direct],
                         ["解算赤经赤纬", "赤经赤纬设置…", "复制赤经赤纬", "清除赤经赤纬标记", "赤经赤纬 HUD"])
        self.assertEqual([a.shortcut().toString() for a in direct], ["D", "Shift+D", "", "", ""])
        submenus = [a for a in info.actions if a.menu() is not None]
        self.assertEqual([a.text() for a in submenus], ["赤经赤纬"])
        self.assertEqual([a.text() for a in submenus[0].menu().actions()],
                         ["赤经赤纬设置…", "复制赤经赤纬", "清除赤经赤纬标记"])
        self.assertEqual(info.warnings, [])

    def test_hud_action_reflects_visibility_and_toggles_before_d(self):
        self.open(self.frames[1])
        self.assertFalse(self.plugin.hud_action.isChecked())
        self.assertIsNone(self.canvas.hud("altaz_radec"))
        # Changing a setting before D was used must not falsely check the HUD toggle.
        self.plugin.update_settings({"temperature": 12.0})
        self.assertFalse(self.plugin.hud_action.isChecked())
        self.assertIsNone(self.canvas.hud("altaz_radec"))
        # First toggle turns HUD on immediately even before D is pressed.
        self.plugin.hud_action.trigger()
        self.assertTrue(self.plugin.hud_action.isChecked())
        self.assertIsNotNone(self.canvas.hud("altaz_radec"))
        # Second toggle hides it again.
        self.plugin.hud_action.trigger()
        self.assertFalse(self.plugin.hud_action.isChecked())
        self.assertIsNone(self.canvas.hud("altaz_radec"))

    def test_rewritten_frame_invalidates_pixels_marks_and_solutions_not_a_render(self):
        path = self.frames[0]
        self.open(path)
        x, y, *_ = self.truth[path]
        self.host.get("sep_centroid").actions[0].trigger()
        self.click(x, y)
        old = self.plugin.current()
        old_centre = self.plugin.centre(self.host.frame_view())
        self.assertIsNotNone(old)
        self.assertTrue(self.canvas.overlay("sep_centroid"))
        multi = self.host.service("multi_target")
        multi.mark(x, y, new=True)
        self.assertIn(path, multi.active.positions)
        calls = []
        self.host.on_frame_changed(self.host.get("altaz_radec"), lambda: calls.append(self.window.frame.path))
        self.window.act_invert.trigger()
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertFalse(calls)
        self.assertIs(self.plugin.current(), old)
        self.go(self.frames[1])
        self.go(path)
        self.assertIs(self.plugin.current(), old)
        stamp = path.stat().st_mtime_ns
        with fits.open(path, mode="update", memmap=False) as hdus:
            hdus[0].header["AZIMUTH"] += 1
            hdus[0].data[:] = 42
        os.utime(path, ns=(stamp + 2_000_000_000,) * 2)
        calls.clear()
        self.window.reload()
        self.assertTrue(wait_for(self.window.frameChanged))
        self.assertTrue(np.all(self.window.frame.data == 42))
        self.assertEqual(calls, [path])
        self.assertIsNone(self.plugin.current())
        self.assertIsNone(self.tracker.centroid.last())
        self.assertNotIn(path, multi.active.positions)
        for plugin in ("altaz_radec", "sep_centroid", "multi_target"):
            self.assertFalse(self.canvas.overlay(plugin))
        self.assertAlmostEqual(self.plugin.centre(self.host.frame_view())[0].az, old_centre[0].az + 1)

    def test_d_solves_the_clicked_target(self):
        self.open(self.frames[1])  # the target 25 px right of and 18 px below the boresight
        x, y, ra, dec = self.truth[self.frames[1]]
        self.assertIsNone(self.canvas.hud("altaz_radec"))  # not until D is used
        self.plugin.solve_action.trigger()
        self.assertIsNotNone(self.canvas.hud("altaz_radec"))
        self.click(x + 1.2, y - 0.8)
        solved = self.plugin.current()
        self.assertEqual(solved.how, "SEP 质心")
        self.assertLess(math.hypot(solved.x - x, solved.y - y), 0.1)
        self.assertLess(az.separation(solved.ra, solved.dec, ra, dec), 0.3)
        rows = dict(self.canvas.hud("altaz_radec").rows)
        self.assertEqual(rows["RA"].split()[0], az.format_ra(solved.ra))
        self.assertEqual(rows["望远镜"], "40CM多波段望远镜（姚安测站） · 已标定")
        self.assertEqual(rows["比例"], "1.925″/px · 设定")
        self.assertEqual(rows["方向"], "x→方位增 · y→高度减 · 旋转 0.342°")
        self.assertEqual(rows["时刻"], "2026-12-08 06:46:26.661 UTC")  # frame 2, 2 s after the first
        self.assertTrue(rows["折射"].startswith("扣除 "))
        shapes = self.canvas.overlay("altaz_radec")
        self.assertEqual(sum(isinstance(s, OverlayCircle) for s in shapes), 1)
        texts = [s.text for s in shapes if isinstance(s, OverlayText)]
        self.assertEqual(texts, [f"{az.format_ra(solved.ra)} {az.format_dec(solved.dec)}"])
        self.plugin.copy_result()
        self.assertTrue(QGuiApplication.clipboard().text().startswith(az.format_ra(solved.ra)))
        # Changing the orientation solves the same pixel again.
        self.plugin.update_settings(yaoan(x_az="decrease"))
        flipped = self.plugin.current()
        self.assertEqual((flipped.x, flipped.y), (solved.x, solved.y))
        self.assertGreater(az.separation(flipped.ra, flipped.dec, solved.ra, solved.dec), 10)
        self.plugin.reset()
        self.assertAlmostEqual(self.plugin.current().ra, solved.ra, places=9)
        # Another frame keeps its own result; the first comes back with its frame.
        self.go(self.frames[2])
        self.assertIsNone(self.plugin.current())
        self.assertIn("视场中心", dict(self.canvas.hud("altaz_radec").rows))
        self.plugin.solve_action.trigger()
        self.click(5, 5)  # empty sky: the click itself
        self.assertEqual(self.plugin.current().how, "单击位置")
        self.go(self.frames[1])
        self.assertEqual(self.plugin.current().ra, solved.ra)
        self.plugin.clear()
        self.assertIsNone(self.plugin.current())
        self.assertEqual(self.canvas.overlay("altaz_radec"), [])

    def test_q_measurements_are_solved_too(self):
        self.open(self.frames[2])
        x, y, ra, dec = self.truth[self.frames[2]]
        q = self.host.get("sep_centroid").actions[0]
        q.trigger()
        self.click(x, y)
        solved = self.plugin.current()
        self.assertEqual(solved.how, "SEP 测量（Q）")
        self.assertLess(az.separation(solved.ra, solved.dec, ra, dec), 0.3)
        self.plugin.update_settings({"link_sep": False})
        self.plugin.clear()
        q.trigger()
        self.click(x, y)
        self.assertIsNone(self.plugin.current())

    def test_frames_with_a_wcs_compare_and_frames_without_pointing_say_why(self):
        self.open(self.frames[5])  # its header has a TAN WCS of the same pointing
        x, y, _, _ = self.truth[self.frames[5]]
        self.plugin.solve_action.trigger()
        self.click(x, y)
        solved = self.plugin.current()
        self.assertLess(solved.wcs_offset, 0.1)
        self.assertIn("WCS 对比", dict(self.canvas.hud("altaz_radec").rows))
        plain = self.dir / "plain"
        plain.mkdir()
        fits.PrimaryHDU(np.zeros((40, 50), np.float32)).writeto(plain / "plain.fits")
        self.open(plain / "plain.fits")
        self.assertIn("AZIMUTH", dict(self.canvas.hud("altaz_radec").rows)["无法解算"])
        self.plugin.solve_action.trigger()
        self.click(10, 10)
        self.assertIsNone(self.plugin.current())
        self.assertIn("AZIMUTH", self.canvas.toast())

    def test_moving_target_records_and_fits_on_the_sky(self):
        self.assertTrue(self.tracker.set_multi(False))
        self.open(self.frames[0])
        for path in self.frames[:2]:
            self.go(path)
            x, y, ra, dec = self.truth[path]
            position = self.tracker.mark(x + 1.0, y - 0.7)
            self.assertEqual(mt.sky_source(position), "altaz")
            self.assertLess(az.separation(position.lon, position.lat, ra, dec), 0.3)
            pointing = self.plugin.pointing(self.plugin.headers.cards(path, 0))
            self.assertEqual((position.az, position.el), pointing.horizontal(position.x, position.y))
        far = self.frames[4]
        # In pixels the pointing jitter throws the prediction off; on the sky it follows the target.
        self.assertGreater(self._miss(far), 10)
        self.tracker.update_settings({"coords": "sky"})
        self.assertLess(self._miss(far), 0.3)
        found, _ = self.tracker.track_all()
        self.assertEqual(found, len(self.frames) - 2)
        for path, (x, y, ra, dec) in self.truth.items():
            position = self.tracker.positions[path]
            self.assertLess(math.hypot(position.x - x, position.y - y), 0.2)
            # The frame with its own WCS keeps it; the others are placed by their pointing.
            self.assertEqual(mt.sky_source(position), "wcs" if path == self.frames[5] else "altaz")
        self.go(self.frames[3])
        self.assertTrue(dict(self.tracker.hud_rows())["赤经赤纬"].startswith(mt.format_ra(
            self.tracker.positions[self.frames[3]].lon)))
        self.tracker.open_panel()
        model = self.tracker.panel.table_model
        self.assertEqual(model.COLUMNS[model.SKY_COLUMN], "赤经 赤纬")
        cell = model.index(0, model.SKY_COLUMN)
        self.assertEqual(cell.data(), mt.sky_cells(self.tracker.positions[self.frames[0]])[0])
        self.assertIn("地平式指向", cell.data(Qt.ItemDataRole.ToolTipRole))
        self.assertIsNotNone(model.index(0, model.FIT_COLUMN).data(Qt.ItemDataRole.CheckStateRole))
        csv = [line.split(",") for line in self.tracker.csv_text().splitlines()]
        columns = csv[0]
        source, azimuth = columns.index("天球坐标来源"), columns.index("方位角_deg")
        self.assertEqual([row[source] for row in csv[1:]], ["地平式指向"] * 5 + ["WCS"])
        self.assertAlmostEqual(float(csv[1][azimuth]), self.tracker.positions[self.frames[0]].az, places=5)
        txt = self.tracker.txt_text()
        self.assertTrue(txt.isascii())
        self.assertIn(f"# sky_source altaz: altaz_radec {az.VERSION}", txt)
        # The alt-az settings change: the positions placed from the pointing follow, the WCS frame does not.
        before = {path: (p.lon, p.lat) for path, p in self.tracker.positions.items()}
        self.plugin.update_settings(yaoan(refraction=False))
        self.plugin._notify_trackers()
        moved = {path for path, p in self.tracker.positions.items() if (p.lon, p.lat) != before[path]}
        self.assertEqual(moved, set(self.frames[:5]))

    def test_sky_tracking_skips_outside_altaz_pointing_and_resumes(self):
        outside = self.frames[3]
        with fits.open(outside, mode="update", memmap=False) as hdul:
            hdul[0].header["AZIMUTH"] += 0.5
        self.tracker.set_multi(False)
        self.open(self.frames[0])
        for path in self.frames[:2]:
            self.go(path)
            self.tracker.mark(*self.truth[path][:2])
        self.tracker.update_settings({"coords": "sky"})
        model = self.host.service("moving_target_model")
        with mock.patch.object(model, "read_plane", wraps=model.read_plane) as read:
            self.assertEqual(self.tracker.track_all(), (3, 3))
        self.assertEqual({call.args[0] for call in read.call_args_list}, set(self.frames[2:]) - {outside})
        self.assertNotIn(outside, self.tracker.positions)
        self.go(outside)
        self.assertEqual(dict(self.tracker.hud_rows())["本帧"], "视场外")
        self.assertIsNone(self.tracker.preview)
        self.assertEqual(mt.sky_source(self.tracker.positions[self.frames[4]]), "altaz")

    def test_panel_edits_the_profile_of_the_frames_telescope(self):
        self.open(self.frames[1])
        x, y, _, _ = self.truth[self.frames[1]]
        self.plugin.solve_action.trigger()
        self.click(x, y)
        solved = self.plugin.current()
        self.plugin.open_panel()
        panel = self.plugin.panel
        self.assertEqual((panel.profile(), panel.profile_note.text()), ("yaoan-40cm", "本帧使用这组设置"))
        self.assertAlmostEqual(panel.rotation_spin.value(), 0.342)
        panel.profile_combo.setCurrentIndex(panel.profile_combo.findData("generic"))
        self.assertEqual((panel.rotation_spin.value(), panel.scale_check.isChecked()), (0.0, True))
        self.assertIn("另一组", panel.profile_note.text())
        panel.rotation_spin.setValue(2.0)
        profiles = self.plugin.settings["profiles"]
        self.assertEqual((profiles["generic"]["rotation"], profiles["yaoan-40cm"]["rotation"]), (2.0, 0.342))
        self.assertEqual(self.plugin.current().ra, solved.ra)  # this frame keeps the 40 cm telescope's values
        panel.reset_profile_button.click()
        self.assertEqual(self.plugin.settings["profiles"]["generic"]["rotation"], 0.0)
        # Clicking 全部恢复默认 resets every profile and atmospheric setting (QPushButton.clicked passes bool).
        self.plugin.update_settings({"temperature": 25.0, "profiles": {"yaoan-40cm": {"rotation": 4.0}}})
        panel.reset_button.click()
        self.assertEqual(self.plugin.settings["temperature"], az.DEFAULTS["temperature"])
        self.assertEqual(self.plugin.settings["profiles"]["yaoan-40cm"]["rotation"], 0.342)
        # Closing and reopening the panel on the same frame snaps back to that frame's profile.
        panel.profile_combo.setCurrentIndex(panel.profile_combo.findData("generic"))
        self.assertEqual(panel.profile(), "generic")
        panel.close()
        self.plugin.open_panel()
        self.assertEqual(panel.profile(), "yaoan-40cm")
        # A frame from another telescope: the generic profile, marked as not calibrated; the panel follows it.
        other = self.dir / "other"
        other.mkdir()
        header = fits.Header({key: value for key, value in YAOAN.items() if key not in ("NAXIS1", "NAXIS2")})
        header["TELESCOP"] = "Other-01"
        fits.PrimaryHDU(np.zeros((60, 80), np.float32), header).writeto(other / "other.fits")
        self.open(other / "other.fits")
        self.assertEqual(panel.profile(), "generic")
        rows = dict(self.canvas.hud("altaz_radec").rows)
        self.assertEqual(rows["望远镜"], "未登记的望远镜（TELESCOP=Other-01） · 通用设置，未标定")
        self.assertEqual(rows["方向"], "x→方位增 · y→高度增 · 旋转 0°")
        self.assertIn("未标定", panel.status_label.text())

    def _miss(self, path):
        wcs = self.tracker.wcs_of(path) if self.tracker.settings["coords"] == "sky" else None
        prediction = mt.predict(self.tracker._solve(), path, wcs)
        x, y = self.truth[path][:2]
        return math.hypot(prediction.x - x, prediction.y - y)

    def test_multi_target_positions_get_sky_coordinates(self):
        multi = self.host.service("multi_target")
        self.assertTrue(multi.on)
        self.open(self.frames[1])
        x, y, ra, dec = self.truth[self.frames[1]]
        position = multi.mark(x, y)
        self.assertEqual(mt.sky_source(position), "altaz")
        self.assertLess(az.separation(position.lon, position.lat, ra, dec), 0.3)
        self.assertIn("赤经赤纬", dict(multi.hud_rows()))
        multi.open_panel()
        model = multi.panel.table_model
        self.assertEqual(model.index(1, model.SKY_COLUMN).data(), mt.sky_cells(position)[0])
        self.assertIn("# sky_source altaz", multi.txt_text())
        before = position.lon
        self.plugin.update_settings(yaoan(rotation=30.0))
        self.plugin._notify_trackers()
        self.assertNotEqual(position.lon, before)
        multi.panel.close()


if __name__ == "__main__":
    unittest.main()
