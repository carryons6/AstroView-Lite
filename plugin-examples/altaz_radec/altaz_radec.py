"""Alt-az RA/Dec: the celestial position of a target from the alt-azimuth pointing in the FITS header.

Frames from an alt-azimuth telescope record where it pointed (AZIMUTH and
ELEVATIO for the YaoAn-01 cameras) but carry no celestial WCS. The pointing is
taken as the direction of the boresight pixel, the image centre unless set
otherwise. A target's pixel offset from there, turned by the camera's
rotation and times the pixel scale, is an offset in azimuth and elevation on the
tangent plane of the pointing.

Directions, rotation, scale and boresight belong to the telescope (1.1.0). The
telescope is recognised by the header's TELESCOP through the observatory_sites
catalogue. A known telescope uses its own values: the 40CM多波段望远镜 at
姚安测站 (TELESCOP = YaoAn-01), calibrated on field stars (2026-12-06 and -08),
has x increasing along increasing azimuth, y increasing (up on screen: FITS rows
go up) along decreasing elevation, its detector axes turned by +0.342°, and
1.925″ per pixel (the header's ANGRESX says 1.94″). The 40CM多波段望远镜 at
洪河测站 (TELESCOP = HongHe-01, 1.2.0), the same telescope and camera model, has
not been calibrated on stars yet and starts from those values, marked as such.
The header keywords of the pointing and whether its elevation includes
refraction also belong to the telescope (1.2.0). Every other telescope uses a
generic profile, marked uncalibrated: x along increasing azimuth, y along
increasing elevation, no rotation, the header's scale. Each profile can be
changed in the settings. Astropy then turns the
target's azimuth and elevation, seen from the site at mid-exposure, into ICRS
right ascension and declination: the frame of star catalogues and of a
plate-solved WCS. The header's elevation is taken as observed, refraction
included (an option); refraction is removed for the standard-atmosphere
pressure at the site's altitude unless a pressure is given.

Each frame also gets an equivalent TAN WCS (:meth:`AltAzRadec.wcs`, part of the
``altaz_radec`` service). The alt-az and equatorial tangent planes at the
boresight differ by a rotation only; refraction, the one part that is not a
rotation, varies almost linearly across a frame, so the WCS matches the exact
transform to well under 0.1″. moving_target and multi_target use it for frames
without a WCS of their own (moving_target 1.5.0, multi_target 1.2.0).

Earth orientation comes from Astropy's bundled IERS-A table and is never
downloaded, since the viewer may be offline; its predictions are accepted
however old. Beyond the table, its last value of UT1 − UTC is used and the HUD
says so.

Pixel positions are zero-based pixel centres, as in the plugin API.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import logging
import math
from pathlib import Path
import re
import warnings

import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QVBoxLayout, QWidget,
)

LOG = logging.getLogger("astroview_lite.altaz_radec")
TITLE = "地平式赤经赤纬"
VERSION = "1.2.3"
SETTINGS_KEY = "altaz/v3"  # per telescope since 1.1.0; v1 and v2 had one orientation for all: not carried over
PANEL_POS_KEY = "panel_pos"

DAY = 86400.0
ARCSEC = 180 / math.pi * 3600
COLOR = "#4dd0e1"
MARK_RADIUS = 6.0  # px, the ring drawn for a click without a source
NOTIFY_MS = 250  # trackers recompute their sky positions this long after the last settings change

# How a telescope's pixels map onto azimuth and elevation; one profile per calibrated telescope, one for the rest.
GENERIC = "generic"
GENERIC_GEOMETRY = {
    "az_key": "AZIMUTH", "el_key": "ELEVATIO",  # header keywords of the pointing (e.g. OBJCTAZ/OBJCTALT for ASCOM)
    "refraction": True,  # the header's elevation is observed (refraction included): remove it
    "x_az": "increase",  # x increasing (to the right): azimuth increases
    "y_el": "increase",  # y increasing (up on screen, FITS rows): elevation increases
    "rotation": 0.0,  # degrees: pixel offsets are turned by this (anticlockwise on screen) before the above
    "center_auto": True, "center_x": 0.0, "center_y": 0.0,  # boresight in FITS pixels when not the image centre
    "scale_auto": True, "scale": 1.0,  # scale_auto: ANGRESX/ANGRESY; else arcsec per pixel
}
CALIBRATIONS = {
    # 姚安测站 40CM多波段望远镜 (observatory_sites telescope "yaoan-40cm", TELESCOP = YaoAn-01), calibrated on
    # field stars (Desktop\nir\JH: tle_check.py, radec_rates_1208.py): directions and scale 2026-12-06,
    # rotation 2026-12-08 from 35 star windows; 1.925″/px from star crossings (the header says 1.94).
    "yaoan-40cm": {"az_key": "AZIMUTH", "el_key": "ELEVATIO", "refraction": True,
                   "x_az": "increase", "y_el": "decrease", "rotation": 0.342, "center_auto": True,
                   "center_x": 0.0, "center_y": 0.0, "scale_auto": False, "scale": 1.925},
    # 洪河测站 40CM多波段望远镜 (TELESCOP = HongHe-01): the same telescope and camera model as YaoAn-01 (APERTURE 400,
    # FOCALLEN 1594, Leadingoe FPA0640P15F). Only one faint field star (T1 in 2026-12-11 OBJ2) has been measured so
    # far, not enough to change the defaults, so it starts from YaoAn-01's values until more star tracks are available.
    "honghe-40cm": {"az_key": "AZIMUTH", "el_key": "ELEVATIO", "refraction": True,
                    "x_az": "increase", "y_el": "decrease", "rotation": 0.342, "center_auto": True,
                    "center_x": 0.0, "center_y": 0.0, "scale_auto": False, "scale": 1.925},
}
# What the HUD says about a profile's values; only "已标定" ones count as calibrated.
CALIBRATION_STATE = {"yaoan-40cm": "已标定", "honghe-40cm": "沿用姚安同型号的标定值，未单独标定"}
GENERIC_STATE = "通用设置，未标定"
PROFILES = (*CALIBRATIONS, GENERIC)


def profile_defaults(profile: str) -> dict:
    return dict(CALIBRATIONS.get(profile, GENERIC_GEOMETRY))


DEFAULTS = {
    "profiles": {profile: profile_defaults(profile) for profile in PROFILES},
    # The atmosphere, for every telescope whose profile removes refraction.
    "pressure": 0.0,  # hPa; 0: standard atmosphere at the site's altitude
    "temperature": 10.0, "humidity": 50.0,  # °C, percent
    "wavelength": 0.0,  # µm; 0: from FILTER
    "link_sep": True,  # also solve SEP measurements (Q)
    "hud": True,
}
CHOICES = {"x_az": (("decrease", "方位角减小"), ("increase", "方位角增大")),
           "y_el": (("increase", "高度角增大"), ("decrease", "高度角减小"))}
RANGES = {"rotation": (-180.0, 180.0), "center_x": (-1e6, 1e6), "center_y": (-1e6, 1e6), "scale": (1e-3, 3600.0),
          "pressure": (0.0, 1100.0), "temperature": (-60.0, 50.0), "humidity": (0.0, 100.0), "wavelength": (0.0, 25.0)}
GEOMETRY_KEYS = set(DEFAULTS) - {"link_sep", "hud"}  # settings that change the celestial positions

# Header keywords, in the order they are tried.
SITE_KEYS = (("LONGITUD", "LATITUDE", "ALTITUDE"), ("SITELONG", "SITELAT", "SITEELEV"),
             ("LONG-OBS", "LAT-OBS", "ALT-OBS"), ("OBSGEO-L", "OBSGEO-B", "OBSGEO-H"))
SITE_NAME_KEYS = ("TELESCOP", "OBSERVAT", "ORIGIN", "SITENAME")
SCALE_KEYS = (("ANGRESX", "ANGRESY"), ("PIXSCAL1", "PIXSCAL2"), ("SECPIX1", "SECPIX2"), ("PIXSCALE", "PIXSCALE"),
              ("SECPIX", "SECPIX"))
TIME_SCALES = {"UTC": "utc", "UT": "utc", "GMT": "utc", "TAI": "tai", "TT": "tt", "TDT": "tt", "ET": "tt", "TDB": "tdb"}
GPS_TAI = 19.0  # s: TAI = GPS + 19 s
# Effective wavelength (µm) by FILTER, for refraction; others use DEFAULT_WAVELENGTH.
FILTER_WAVELENGTH = {"U": 0.365, "B": 0.445, "V": 0.551, "R": 0.658, "RC": 0.647, "I": 0.806, "IC": 0.786,
                     "G": 0.477, "Z": 0.90, "Y": 1.02, "J": 1.25, "H": 1.65, "K": 2.20, "KS": 2.15}
DEFAULT_WAVELENGTH = 0.55
IERS_PREDICTED, IERS_BEYOND, IERS_BEFORE = 2, -2, -1  # astropy.utils.iers status codes


# ------------------------------------------------------------------ settings

def _checked(key: str, value, default):
    """(valid, value) for one setting."""
    if key in CHOICES:
        return value in {choice for choice, _ in CHOICES[key]}, value
    if isinstance(default, bool):
        return isinstance(value, bool), value
    if isinstance(default, float):
        low, high = RANGES[key]
        ok = (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
              and low <= value <= high)
        return ok, float(value) if ok else value
    ok = isinstance(value, str) and 0 < len(value.strip()) <= 70
    return ok, value.strip().upper() if ok else value


def check_settings(values) -> dict:
    """Valid settings from ``values``; unknown keys are dropped, bad values replaced by defaults.

    ``profiles`` maps a profile (a calibrated telescope's id, or GENERIC) to its
    geometry; keys a profile leaves out keep that profile's defaults.
    """
    result = {key: value for key, value in DEFAULTS.items() if key != "profiles"}
    result["profiles"] = {profile: profile_defaults(profile) for profile in PROFILES}
    if not isinstance(values, dict):
        return result
    for key, value in values.items():
        if key == "profiles":
            for profile, geometry in (value.items() if isinstance(value, dict) else ()):
                if profile not in result["profiles"] or not isinstance(geometry, dict):
                    continue
                for name, item in geometry.items():
                    if name in GENERIC_GEOMETRY:
                        ok, item = _checked(name, item, GENERIC_GEOMETRY[name])
                        if ok:
                            result["profiles"][profile][name] = item
        elif key in DEFAULTS:
            ok, value = _checked(key, value, DEFAULTS[key])
            if ok:
                result[key] = value
    return result


def orientation_text(geometry) -> str:
    """Short, for the HUD: which way azimuth and elevation run along +x and +y, and the rotation."""
    x = "方位减" if geometry["x_az"] == "decrease" else "方位增"
    y = "高度增" if geometry["y_el"] == "increase" else "高度减"
    return f"x→{x} · y→{y} · 旋转 {geometry['rotation']:g}°"


def identify(cards, sites=None) -> tuple[str, str]:
    """(profile, name) of the telescope that took the frame, from TELESCOP and the observatory_sites catalogue.

    A telescope with a calibration of its own gets its profile; any other gets
    GENERIC, named after the catalogue entry or the TELESCOP value when there is one.
    """
    raw = cards.get("TELESCOP")
    name = raw.strip() if isinstance(raw, str) else ""
    telescope = None
    if name and sites is not None:
        try:
            telescope = sites.get_telescope(name)
        except (KeyError, AttributeError):
            telescope = None
    if telescope is None:
        return GENERIC, f"未登记的望远镜（TELESCOP={name}）" if name else "未登记的望远镜（无 TELESCOP）"
    label = telescope.name
    try:
        label = f"{telescope.name}（{sites.site_of(telescope).name}）"
    except Exception:
        LOG.debug("望远镜 %s 没有观测站", telescope.id, exc_info=True)
    return (telescope.id if telescope.id in CALIBRATIONS else GENERIC), label


def profile_label(profile: str, sites=None) -> str:
    """The panel's name for a profile."""
    if profile == GENERIC:
        return "其他望远镜（通用设置，未标定）"
    try:
        telescope = sites.get_telescope(profile)
        site = sites.site_of(telescope).name
    except Exception:
        return profile
    alias = next((a for a in telescope.aliases if a.isascii()), telescope.id)
    return f"{telescope.name}（{site}，TELESCOP={alias}）"


# ------------------------------------------------------------- header values

def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


_SEXAGESIMAL = re.compile(r"([+-]?)\s*(\d+(?:\.\d*)?)(?:[:\s]+(\d+(?:\.\d*)?))?(?:[:\s]+(\d+(?:\.\d*)?))?\s*([NSEW]?)",
                          re.IGNORECASE)


def parse_angle(value) -> float | None:
    """Degrees from a number or a text such as ``"101:10:54"``, ``"-25 31 37"`` or ``"25.5 N"`` (S and W negative)."""
    number = _number(value)
    if number is not None:
        return number
    if not isinstance(value, str):
        return None
    match = _SEXAGESIMAL.fullmatch(value.strip())
    if not match:
        return None
    degrees = float(match[2]) + float(match[3] or 0) / 60 + float(match[4] or 0) / 3600
    negative = match[1] == "-" or match[5].upper() in ("S", "W")
    return -degrees if negative else degrees


@dataclass(frozen=True)
class Site:
    lon: float  # degrees, east positive
    lat: float  # degrees, north positive
    height: float  # metres
    source: str


@dataclass(frozen=True)
class Atmosphere:
    pressure: float  # hPa
    temperature: float  # °C
    humidity: float  # 0..1
    wavelength: float  # µm
    pressure_source: str
    wavelength_source: str


def standard_pressure(height: float) -> float:
    """hPa at ``height`` metres in the ICAO standard atmosphere."""
    return 1013.25 * max(1 - 2.25577e-5 * height, 0.05) ** 5.25588


def read_site(cards, sites=None) -> Site | str:
    """The observatory from the header, else from the observatory_sites catalogue by telescope name."""
    for lon_key, lat_key, height_key in SITE_KEYS:
        lon, lat = parse_angle(cards.get(lon_key)), parse_angle(cards.get(lat_key))
        if lon is None or lat is None:
            continue
        if not -90 <= lat <= 90:
            return f"{lat_key} = {lat:g} 超出 ±90°"
        height = _number(cards.get(height_key))
        return Site(lon, lat, height or 0.0, f"{lon_key}/{lat_key}/{height_key}")
    if sites is not None:
        for key in SITE_NAME_KEYS:
            name = cards.get(key)
            if not isinstance(name, str):
                continue
            try:
                site = sites.get(name)
            except KeyError:
                site = None
                if callable(getattr(sites, "get_telescope", None)) and callable(getattr(sites, "site_of", None)):
                    try:
                        site = sites.site_of(sites.get_telescope(name))
                    except KeyError:
                        site = None
                if site is None:
                    continue
            return Site(site.longitude_deg, site.latitude_deg, site.altitude_m, f"{site.name}（{key}={name.strip()}）")
    return "头信息中没有站址（LONGITUD/LATITUDE），观测站目录中也查不到该望远镜"


def read_scale(cards, geometry) -> tuple[float, float, str] | str:
    """(x, y) arcsec per pixel and where they come from (``geometry``: the telescope's profile)."""
    if not geometry["scale_auto"]:
        return geometry["scale"], geometry["scale"], "设定"
    for x_key, y_key in SCALE_KEYS:
        sx = _number(cards.get(x_key))
        if sx is not None and sx > 0:
            sy = _number(cards.get(y_key))
            return sx, (sy if sy is not None and sy > 0 else sx), x_key if x_key == y_key else f"{x_key}/{y_key}"
    focal, pixel = _number(cards.get("FOCALLEN")), _number(cards.get("XPIXSZ"))
    if focal and pixel and focal > 0 and pixel > 0:  # mm and µm
        scale = 206.264806 * pixel / focal
        sy = _number(cards.get("YPIXSZ"))
        return scale, (206.264806 * sy / focal if sy and sy > 0 else scale), "XPIXSZ/FOCALLEN"
    return "头信息中没有像素比例（ANGRESX/ANGRESY），请在设置中填写"


def time_scale(cards) -> tuple[str, float, str]:
    """(astropy time scale, seconds to add, note) for the header's TIMESYS (UTC when absent)."""
    raw = cards.get("TIMESYS")
    text = raw.strip().upper() if isinstance(raw, str) else ""
    if not text:
        return "utc", 0.0, ""
    if text == "GPS":
        return "tai", GPS_TAI, ""
    if text in TIME_SCALES:
        return TIME_SCALES[text], 0.0, ""
    return "utc", 0.0, f"TIMESYS = {text} 无法识别，按 UTC 计"


def filter_wavelength(cards) -> tuple[float, str]:
    raw = cards.get("FILTER")
    name = raw.strip().upper().rstrip("'").replace("SDSS", "").strip("-_ ") if isinstance(raw, str) else ""
    if name in FILTER_WAVELENGTH:
        return FILTER_WAVELENGTH[name], f"FILTER={raw.strip()}"
    return DEFAULT_WAVELENGTH, "默认"


def read_atmosphere(cards, settings, site: Site, refraction: bool = True) -> Atmosphere | None:
    """The atmosphere refraction is removed through; None when the telescope's elevation has none in it."""
    if not refraction:
        return None
    if settings["pressure"] > 0:
        pressure, pressure_source = settings["pressure"], "设定"
    else:
        pressure, pressure_source = round(standard_pressure(site.height), 1), f"海拔 {site.height:.0f} m 标准大气"
    if settings["wavelength"] > 0:
        wavelength, wavelength_source = settings["wavelength"], "设定"
    else:
        wavelength, wavelength_source = filter_wavelength(cards)
    return Atmosphere(pressure, settings["temperature"], settings["humidity"] / 100, wavelength, pressure_source,
                      wavelength_source)


# ------------------------------------------------------------------ geometry

def to_plane(lon: float, lat: float, lon0: float, lat0: float) -> tuple[float, float]:
    """Gnomonic projection about (lon0, lat0); arcseconds, ξ toward increasing longitude, η toward the pole."""
    a, d, a0, d0 = map(math.radians, (lon, lat, lon0, lat0))
    cos_c = math.sin(d) * math.sin(d0) + math.cos(d) * math.cos(d0) * math.cos(a - a0)
    xi = math.cos(d) * math.sin(a - a0) / cos_c
    eta = (math.sin(d) * math.cos(d0) - math.cos(d) * math.sin(d0) * math.cos(a - a0)) / cos_c
    return xi * ARCSEC, eta * ARCSEC


def from_plane(xi: float, eta: float, lon0: float, lat0: float) -> tuple[float, float]:
    x, y = xi / ARCSEC, eta / ARCSEC
    a0, d0 = math.radians(lon0), math.radians(lat0)
    denominator = math.cos(d0) - y * math.sin(d0)
    a = a0 + math.atan2(x, denominator)
    d = math.atan2(math.sin(d0) + y * math.cos(d0), math.hypot(x, denominator))
    return math.degrees(a) % 360.0, math.degrees(d)


def separation(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Angle between two directions, arcseconds."""
    a1, d1, a2, d2 = map(math.radians, (lon1, lat1, lon2, lat2))
    s = (math.sin((d2 - d1) / 2) ** 2 + math.cos(d1) * math.cos(d2) * math.sin((a2 - a1) / 2) ** 2)
    return 2 * math.asin(min(1.0, math.sqrt(s))) * ARCSEC


@dataclass(frozen=True)
class Pointing:
    """Where the telescope pointed for one frame, and how its pixels map onto azimuth and elevation."""

    az: float  # degrees, from north through east, as the header gives it
    el: float  # degrees
    cx: float  # boresight pixel, zero-based
    cy: float
    sx: float  # arcsec per pixel
    sy: float
    x_sign: int  # +1: x increasing means azimuth increasing
    y_sign: int  # +1: y increasing means elevation increasing
    rotation: float  # degrees
    t: float  # mid-exposure, seconds since MJD 0 in ``scale``
    scale: str  # astropy time scale
    time_source: str
    site: Site
    atmosphere: Atmosphere | None
    width: int
    height: int
    scale_source: str
    notes: tuple[str, ...] = ()
    profile: str = GENERIC  # whose geometry: a calibrated telescope's id, or GENERIC
    telescope: str = ""  # the telescope's name, for the HUD

    @property
    def calibrated(self) -> bool:
        """Whether the telescope's own values were measured (not borrowed, not generic)."""
        return CALIBRATION_STATE.get(self.profile) == "已标定"

    @property
    def state(self) -> str:
        return CALIBRATION_STATE.get(self.profile, GENERIC_STATE)

    def offset(self, x: float, y: float) -> tuple[float, float]:
        """Arcseconds from the boresight along increasing azimuth (great circle) and increasing elevation.

        The pixel offset is first turned by ``rotation`` onto the azimuth and
        elevation axes (x' = cos t dx - sin t dy, y' = sin t dx + cos t dy, as in
        the star calibration), then scaled and given the axes' directions.
        """
        dx, dy = x - self.cx, y - self.cy
        turn = math.radians(self.rotation)
        c, s = math.cos(turn), math.sin(turn)
        return self.x_sign * (c * dx - s * dy) * self.sx, self.y_sign * (s * dx + c * dy) * self.sy

    def horizontal(self, x: float, y: float) -> tuple[float, float]:
        """Azimuth and elevation (degrees, the header's convention) of pixel position (x, y)."""
        return from_plane(*self.offset(x, y), self.az, self.el)


def read_pointing(cards, settings, *, sites=None, frame_time=None) -> Pointing | str:
    """The pointing of a frame from its header (``cards``: moving_target's Cards), or why there is none.

    ``frame_time(cards)`` gives moving_target's FrameTime (mid-exposure).
    """
    if cards is None:
        return "无法读取头信息"
    profile, telescope = identify(cards, sites)
    geometry = settings["profiles"][profile]
    az_key, el_key = geometry["az_key"], geometry["el_key"]
    az, el = _number(cards.get(az_key)), _number(cards.get(el_key))
    if az is None:
        return f"头信息中没有方位角 {az_key}"
    if el is None:
        return f"头信息中没有高度角 {el_key}"
    if not -90 <= el <= 90:
        return f"{el_key} = {el:g} 超出 ±90°"
    width, height = _number(cards.get("NAXIS1")), _number(cards.get("NAXIS2"))
    if not width or not height:
        return "头信息中没有图像尺寸（NAXIS1/NAXIS2）"
    found = frame_time(cards) if frame_time is not None else None
    if found is None or found.t is None:
        return f"没有曝光时刻（{found.note if found is not None else '无法读取'}）"
    if not found.absolute:
        return f"曝光时刻 {found.source} 不是日期时间"
    scale, shift, scale_note = time_scale(cards)
    site = read_site(cards, sites)
    if isinstance(site, str):
        return site
    pixel = read_scale(cards, geometry)
    if isinstance(pixel, str):
        return pixel
    sx, sy, scale_source = pixel
    if geometry["center_auto"]:
        cx, cy = (width - 1) / 2, (height - 1) / 2
    else:
        cx, cy = geometry["center_x"] - 1, geometry["center_y"] - 1
    notes = tuple(note for note in (scale_note, found.note) if note)
    return Pointing(az % 360.0, el, cx, cy, sx, sy, -1 if geometry["x_az"] == "decrease" else 1,
                    1 if geometry["y_el"] == "increase" else -1, geometry["rotation"], found.t + shift, scale,
                    found.source, site, read_atmosphere(cards, settings, site, geometry["refraction"]), int(width),
                    int(height), scale_source, notes, profile, telescope)


# ------------------------------------------------------------- to equatorial

@contextmanager
def offline_iers():
    """Use Astropy's bundled Earth orientation table however old, and never download one."""
    from astropy.utils import iers
    with iers.conf.set_temp("auto_download", False), iers.conf.set_temp("auto_max_age", None), \
            warnings.catch_warnings():
        warnings.simplefilter("ignore")
        yield


def equatorial(pointings, az, el) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """ICRS (ra, dec) in degrees of the horizontal directions (az[i], el[i]), seen from pointings[i]'s site at
    its time and through its atmosphere, and the IERS status of each time (astropy.utils.iers codes)."""
    import astropy.units as u
    from astropy.coordinates import ICRS, AltAz, EarthLocation, SkyCoord
    from astropy.time import Time
    from astropy.utils import iers
    az, el = np.asarray(az, dtype=float), np.asarray(el, dtype=float)
    ra, dec = np.full(az.shape, np.nan), np.full(az.shape, np.nan)
    status = np.zeros(az.shape, dtype=int)
    groups: dict = {}
    for i, pointing in enumerate(pointings):
        groups.setdefault((pointing.site, pointing.atmosphere, pointing.scale), []).append(i)
    with offline_iers():
        table = iers.earth_orientation_table.get()
        for (site, atmosphere, scale), members in groups.items():
            index = np.array(members)
            seconds = np.array([pointings[i].t for i in members])
            days = np.floor(seconds / DAY)
            when = Time(days, (seconds - days * DAY) / DAY, format="mjd", scale=scale).utc
            dut1, codes = table.ut1_utc(when, return_status=True)
            when.delta_ut1_utc = dut1  # beyond the table: its last value, rather than an error
            status[index] = codes
            options = {}
            if atmosphere is not None:
                options = dict(pressure=atmosphere.pressure * u.hPa, temperature=atmosphere.temperature * u.deg_C,
                               relative_humidity=atmosphere.humidity, obswl=atmosphere.wavelength * u.micron)
            location = EarthLocation.from_geodetic(site.lon * u.deg, site.lat * u.deg, site.height * u.m)
            frame = AltAz(obstime=when, location=location, **options)
            coord = SkyCoord(az=az[index] * u.deg, alt=el[index] * u.deg, frame=frame).transform_to(ICRS())
            ra[index], dec[index] = coord.ra.deg, coord.dec.deg
    return ra, dec, status


def refraction(atmosphere: Atmosphere | None, el: float) -> float | None:
    """Arcseconds by which refraction raises a target at observed elevation ``el`` (ERFA's model)."""
    if atmosphere is None or el <= 0:
        return None
    import erfa
    refa, refb = erfa.refco(atmosphere.pressure, atmosphere.temperature, atmosphere.humidity, atmosphere.wavelength)
    # Match ERFA eraAtoiq's horizon clamp (SELMIN = 0.05) so very low elevations do not diverge negative.
    rad = math.radians(el)
    tan_z = math.cos(rad) / max(math.sin(rad), 0.05)
    return math.degrees(refa * tan_z + refb * tan_z ** 3) * 3600


def pointing_wcs(pointings) -> list:
    """An equivalent TAN WCS for each pointing, from one Astropy transform of five points per frame.

    The boresight gives CRVAL; points half a frame away on either side along x and
    along y give the CD matrix by central differences on the tangent plane.
    """
    from astropy.wcs import WCS
    repeated, az, el, spans = [], [], [], []
    for p in pointings:
        hx, hy = max(1.0, (p.width - 1) / 2), max(1.0, (p.height - 1) / 2)
        spans.append((hx, hy))
        for x, y in ((p.cx, p.cy), (p.cx + hx, p.cy), (p.cx - hx, p.cy), (p.cx, p.cy + hy), (p.cx, p.cy - hy)):
            a, e = p.horizontal(x, y)
            repeated.append(p)
            az.append(a)
            el.append(e)
    ra, dec, _ = equatorial(repeated, az, el)
    result = []
    for k, (p, (hx, hy)) in enumerate(zip(pointings, spans)):
        r, d = ra[5 * k:5 * k + 5], dec[5 * k:5 * k + 5]
        if not (np.all(np.isfinite(r)) and np.all(np.isfinite(d))):
            result.append(None)
            continue
        plane = [to_plane(r[i], d[i], r[0], d[0]) for i in range(1, 5)]
        cd = np.array([[plane[0][0] - plane[1][0], plane[2][0] - plane[3][0]],
                       [plane[0][1] - plane[1][1], plane[2][1] - plane[3][1]]]) / (np.array([2 * hx, 2 * hy]) * 3600)
        wcs = WCS(naxis=2)
        wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
        wcs.wcs.crval = [float(r[0]), float(d[0])]
        wcs.wcs.crpix = [p.cx + 1, p.cy + 1]
        wcs.wcs.cd = cd
        wcs.wcs.radesys = "ICRS"
        wcs.wcs.set()
        wcs.pixel_shape = (p.width, p.height)
        wcs.altaz = p  # moving_target reads the target's azimuth and elevation from here
        result.append(wcs)
    return result


def format_ra(degrees: float) -> str:
    centiseconds = round((degrees % 360.0) / 15.0 * 360000) % (24 * 360000)
    h, rest = divmod(centiseconds, 360000)
    m, s = divmod(rest, 6000)
    return f"{h:02d}:{m:02d}:{s // 100:02d}.{s % 100:02d}"


def format_dec(degrees: float) -> str:
    sign = "-" if degrees < 0 else "+"
    deciseconds = round(abs(degrees) * 36000)
    d, rest = divmod(deciseconds, 36000)
    m, s = divmod(rest, 600)
    return f"{sign}{d:02d}:{m:02d}:{s // 10:02d}.{s % 10}"


def iers_note(status: int) -> str:
    if status == IERS_BEYOND:
        return "超出内置 IERS 表，UT1−UTC 取表末值（误差可能达数角秒）"
    if status == IERS_BEFORE:
        return "早于 IERS 表，UT1−UTC 取表首值"
    return ""


@dataclass(frozen=True)
class Solved:
    """One target solved on one frame."""

    path: Path
    hdu: int | None
    plane: int
    x: float  # zero-based pixel position
    y: float
    how: str  # SEP centroid, Q measurement or the click itself
    radius: float
    ra: float
    dec: float
    az: float  # the target's azimuth and elevation, header convention
    el: float
    xi: float  # arcsec from the boresight along azimuth and elevation
    eta: float
    pointing: Pointing
    status: int  # IERS status of the time
    key: tuple  # AltAzRadec.key() when solved
    wcs_offset: float | None = None  # arcsec from the frame's own WCS position, when it has one
    file_stamp: tuple[int, int] | None = None

    def text(self) -> str:
        p = self.pointing
        return (f"{format_ra(self.ra)} {format_dec(self.dec)}  {self.ra:.6f} {self.dec:+.6f}  "
                f"{clock_text(p.t, p.scale)}  x={self.x + 1:.2f} y={self.y + 1:.2f}  {self.path.name}")


def clock_text(t: float, scale: str) -> str:
    from datetime import datetime, timedelta
    moment = datetime(1858, 11, 17) + timedelta(milliseconds=round(t * 1000))
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + f" {scale.upper()}"


# --------------------------------------------------------------- the plugin

class AltAzRadec:
    """D to solve a target, the HUD and settings panel, and the alt-az WCS for the trackers (the service)."""

    def __init__(self, context, centroid, m, sites=None):
        self.context = context
        self.centroid = centroid
        self.m = m  # moving_target's module: headers and exposure times
        self.sites = sites
        self.settings = self._read_settings()
        self._version = 0
        self.headers = m.HeaderCache()
        self.results: dict[tuple, Solved] = {}  # (path, hdu, plane) -> the last target solved there
        self.used = False  # the HUD shows once D or a linked Q measurement was used
        self.panel: SettingsPanel | None = None
        self._centres: dict = {}  # (path, hdu) -> (file version and settings, boresight or error)
        self.labels = callable(getattr(context.overlay(), "add_text", None))  # AstroView Lite 0.3.2
        self.hud = context.hud()
        self.hud.set_title(TITLE)
        self.hud.on_click(self.open_panel)
        use_menu = callable(getattr(context, "add_menu", None))
        extra = {"in_context_menu": False} if use_menu else {}
        self.solve_action = context.add_action("解算赤经赤纬", self.start_solve, shortcut="D", name="solve",
                                               needs_image=True, tip="单击目标，由帧头的地平式指向解算赤经赤纬")
        self.panel_action = context.add_action("赤经赤纬设置…", self.open_panel, shortcut="Shift+D", name="panel",
                                               tip="图像方向、像素比例、站址与大气折射", **extra)
        self.copy_action = context.add_action("复制赤经赤纬", self.copy_result, name="copy", needs_image=True,
                                              tip="复制本帧解算结果：赤经赤纬（六十进制和度）、时刻和像素位置", **extra)
        self.clear_action = context.add_action("清除赤经赤纬标记", self.clear, name="clear", needs_image=True, **extra)
        self.hud_action = context.add_action("赤经赤纬 HUD", self.toggle_hud, name="hud",
                                             tip="在图像上显示解算结果和本帧指向")
        self.hud_action.setCheckable(True)
        self.hud_action.setChecked(False)
        self.menu = None
        if use_menu:
            self.menu = context.add_menu("赤经赤纬", tip="赤经赤纬设置、复制结果与清除标记")
            self.menu.addAction(self.panel_action)
            self.menu.addAction(self.copy_action)
            self.menu.addAction(self.clear_action)
        self._notify = QTimer(interval=NOTIFY_MS, singleShot=True)
        self._notify.timeout.connect(self._notify_trackers)
        context.on_frame_changed(self.refresh)
        tracker = context.service("moving_target")
        if hasattr(tracker, "time_rules_changed"):
            tracker.time_rules_changed.connect(self.refresh)
        unsubscribe = centroid.subscribe_picks(self._on_sep_pick)
        if hasattr(context, "on_disable"):
            context.on_disable(unsubscribe)
            context.on_disable(self._notify.stop)
            context.on_disable(lambda: self.panel.close() if self.panel else None)
            if hasattr(tracker, "time_rules_changed"):
                context.on_disable(lambda: tracker.time_rules_changed.disconnect(self.refresh))
        parent = context.dialog_parent()
        if parent is not None:
            parent.destroyed.connect(unsubscribe)
        self.refresh()

    # ------------------------------------------------------------ settings
    def _read_settings(self) -> dict:
        raw = self.context.setting(SETTINGS_KEY)
        try:
            stored = json.loads(raw) if raw is not None else {}
        except (TypeError, ValueError):
            LOG.warning("赤经赤纬设置损坏，恢复默认值")
            stored = {}
        return check_settings(stored)

    def update_settings(self, changes: dict) -> None:
        """Apply ``changes``; ``changes["profiles"]`` may hold some keys of some profiles."""
        merged = {**self.settings, **{key: value for key, value in changes.items() if key != "profiles"}}
        merged["profiles"] = {profile: dict(geometry) for profile, geometry in self.settings["profiles"].items()}
        for profile, geometry in (changes.get("profiles") or {}).items():
            if profile in merged["profiles"] and isinstance(geometry, dict):
                merged["profiles"][profile].update(geometry)
        updated = check_settings(merged)
        changed = {key for key in updated if updated[key] != self.settings[key]}
        if not changed:
            return
        self.settings = updated
        self.context.set_setting(SETTINGS_KEY, json.dumps(updated))
        if changed & GEOMETRY_KEYS:
            self._version += 1
            self._centres.clear()
            tracker = self.context.service("moving_target")
            if hasattr(tracker, "pointing_rules_changed"):
                tracker.pointing_rules_changed.emit()
            self._notify.start()
        self.refresh()

    def reset(self, profile: str | None = None) -> None:
        """Back to the defaults: one profile's geometry (its calibration), or every setting but the HUD switch."""
        if isinstance(profile, str):
            self.update_settings({"profiles": {profile: profile_defaults(profile)}})
        else:
            self.update_settings(check_settings({"hud": self.settings["hud"]}))

    # ------------------------------------------------------------- service
    def alive(self) -> bool:
        return self.panel_action.isEnabled()  # the viewer disables a plugin's actions when it switches it off

    def _time_rules(self):
        """moving_target's exposure-time settings when they name a keyword; None for its automatic rules."""
        try:
            settings = self.context.service("moving_target").settings
        except (LookupError, AttributeError):
            return None
        if settings.get("time_mode") != "key":
            return None
        return tuple(settings[k] for k in ("time_key", "time_meaning", "time_unit", "exposure_key"))

    def key(self) -> tuple:
        """Changes whenever the celestial position of a pixel may change; trackers cache WCS by it."""
        return self._version, self._time_rules()

    def _frame_time(self, cards):
        rules = self._time_rules()
        if rules is not None:
            found = self.m.key_time(cards, *rules)
            if found.t is not None and found.absolute:
                return found
        return self.m.auto_time(cards)

    def pointing(self, cards) -> Pointing | str:
        """The frame's pointing (header cards from moving_target's HeaderCache), or why there is none."""
        return read_pointing(cards, self.settings, sites=self.sites, frame_time=self._frame_time)

    def wcs(self, cards):
        """An equivalent celestial WCS from the frame's alt-az pointing; None when there is none."""
        return self.wcs_many([cards])[0]

    def wcs_many(self, cards_list) -> list:
        """:meth:`wcs` for many frames at once (one Astropy call)."""
        pointings = [self.pointing(cards) for cards in cards_list]
        good = [i for i, p in enumerate(pointings) if isinstance(p, Pointing)]
        result = [None] * len(pointings)
        if good:
            try:
                for i, wcs in zip(good, pointing_wcs([pointings[i] for i in good])):
                    result[i] = wcs
            except Exception:
                LOG.exception("无法由地平式指向生成 WCS")
        return result

    def notes(self) -> list[str]:
        """``#`` lines for TXT exports that hold positions solved from the pointing (ASCII)."""
        s = self.settings
        pressure = f"{s['pressure']:g} hPa" if s["pressure"] > 0 else "standard atmosphere at the site"
        wavelength = f"{s['wavelength']:g} um" if s["wavelength"] > 0 else "by FILTER"
        lines = [
            f"sky_source altaz: altaz_radec {VERSION}; header pointing at the boresight; altaz -> ICRS with astropy "
            f"at mid-exposure from the header site; refraction removed where the header elevation is observed "
            f"({pressure}, {s['temperature']:g} C, {s['humidity']:g} %, {wavelength}); "
            "Earth orientation from the bundled IERS-A table",
        ]
        for profile in PROFILES:
            g = s["profiles"][profile]
            if profile == GENERIC:
                who = "other telescopes (generic, not calibrated)"
            else:
                try:
                    telescope = self.sites.get_telescope(profile)
                    alias = next(a for a in telescope.aliases if a.isascii())
                except Exception:
                    alias = profile
                state = "calibrated" if CALIBRATION_STATE.get(profile) == "已标定" else "YaoAn-01 values, not calibrated"
                who = f"TELESCOP {alias} ({state})"
            centre = "image centre" if g["center_auto"] else f"FITS pixel ({g['center_x']:g}, {g['center_y']:g})"
            scale = "ANGRESX/ANGRESY" if g["scale_auto"] else f"{g['scale']:g} arcsec/px"
            x = "azimuth decreasing" if g["x_az"] == "decrease" else "azimuth increasing"
            y = "elevation increasing" if g["y_el"] == "increase" else "elevation decreasing"
            refract = "observed (refraction removed)" if g["refraction"] else "refraction-free"
            lines.append(f"{who}: {g['az_key']}/{g['el_key']} {refract}; +x {x}, +y {y}, rotation {g['rotation']:g} deg, "
                         f"scale {scale}, boresight {centre}")
        return lines

    def _notify_trackers(self) -> None:
        try:
            tracker = self.context.service("moving_target")
        except LookupError:
            return
        changed = getattr(tracker, "pointing_changed", None)
        if callable(changed):
            changed()

    # -------------------------------------------------------------- solving
    def solve(self, frame, x: float, y: float, how: str, radius: float = MARK_RADIUS) -> Solved | str:
        """Solve pixel (x, y) of ``frame`` (a FrameView); the result, or why there is none."""
        cards = self.headers.cards(frame.path, frame.hdu)
        pointing = self.pointing(cards)
        if isinstance(pointing, str):
            return pointing
        az, el = pointing.horizontal(x, y)
        try:
            ra, dec, status = equatorial([pointing], [az], [el])
        except Exception as exc:
            LOG.exception("赤经赤纬换算失败")
            return f"换算失败：{exc}"
        if not (math.isfinite(ra[0]) and math.isfinite(dec[0])):
            return "换算失败：结果不是有限数"
        xi, eta = pointing.offset(x, y)
        offset = None
        if frame.wcs is not None:
            sky = self.m.pixel_to_sky(frame.wcs, x, y)
            if sky is not None:
                offset = separation(float(ra[0]), float(dec[0]), *sky)
        return Solved(frame.path, frame.hdu, frame.plane, float(x), float(y), how, float(radius), float(ra[0]),
                      float(dec[0]), az, el, xi, eta, pointing, int(status[0]), self.key(), offset,
                      getattr(frame, "file_stamp", None))

    def start_solve(self) -> None:
        if self.context.is_picking():
            self.context.cancel_pick()
            return
        frame = self.context.frame()
        if frame is None or not frame.is_fits or frame.data is None:
            self.context.toast("赤经赤纬解算只适用于 FITS 图像")
            return
        key = self.solve_action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        cancel = f"再按 {key} 或 Esc 取消" if key else "按 Esc 取消"
        self.used = True
        self._update_hud(frame)
        self.context.pick_point(self.solve_at, f"单击目标解算赤经赤纬（{cancel}）")

    def solve_at(self, x: float, y: float) -> Solved | None:
        """Solve the source nearest pixel (x, y) of the frame shown (its SEP centroid), else the click itself."""
        frame = self.context.frame()
        if frame is None or not frame.is_fits or frame.data is None:
            return None
        result = self.centroid.measure_current(x, y)  # also shows the measurement in the SEP HUD
        if result is not None and result.ok:
            solved = self.solve(frame, result.x, result.y, "SEP 质心", result.radius())
        else:
            solved = self.solve(frame, x, y, "单击位置")
            if not isinstance(solved, str):
                reason = result.reason if result is not None else "无法测量"
                self.context.toast(f"未找到源，按单击位置解算（{reason}）")
        return self._keep(frame, solved, loud=True)

    def _on_sep_pick(self, frame, result) -> None:
        if result is None or not result.ok or not self.settings["link_sep"] or not frame.is_fits:
            return
        solved = self.solve(frame, result.x, result.y, "SEP 测量（Q）", result.radius())
        if not isinstance(solved, str):
            self.used = True
        self._keep(frame, solved, loud=False)

    def _keep(self, frame, solved, *, loud: bool) -> Solved | None:
        if isinstance(solved, str):
            if loud:
                self.context.toast(f"无法解算赤经赤纬：{solved}")
            return None
        self.results[(frame.path, frame.hdu, frame.plane)] = solved
        self.refresh()
        return solved

    def current(self) -> Solved | None:
        """The result on the frame shown, solved again if the settings have changed since."""
        frame = self.context.frame()
        if frame is None:
            return None
        key = (frame.path, frame.hdu, frame.plane)
        solved = self.results.get(key)
        if solved is not None and solved.file_stamp != getattr(frame, "file_stamp", None):
            del self.results[key]  # the old centroid does not belong to these pixels
            return None
        if solved is not None and solved.key != self.key():
            again = self.solve(frame, solved.x, solved.y, solved.how, solved.radius)
            solved = None if isinstance(again, str) else again
            if solved is None:
                self.results.pop(key, None)
            else:
                self.results[key] = solved
        return solved

    def clear(self) -> None:
        frame = self.context.frame()
        if frame is not None and self.results.pop((frame.path, frame.hdu, frame.plane), None) is not None:
            self.refresh()

    def copy_result(self) -> None:
        solved = self.current()
        if solved is None:
            self.context.toast("本帧还没有解算结果，按 D 单击目标")
            return
        QGuiApplication.clipboard().setText(solved.text())
        self.context.toast(f"已复制 {format_ra(solved.ra)} {format_dec(solved.dec)}")

    # ------------------------------------------------------------- display
    def refresh(self) -> None:
        frame = self.context.frame()
        solved = self.current()
        self._draw(frame, solved)
        self._update_hud(frame, solved)
        if self.panel is not None and self.panel.isVisible():
            self.panel.refresh()

    def _draw(self, frame, solved) -> None:
        if frame is None or not frame.is_fits:
            return
        overlay = self.context.overlay()
        overlay.clear()
        if solved is None:
            return
        overlay.add_circle(solved.x, solved.y, solved.radius, COLOR, 1.5)
        if self.labels:
            reach = solved.radius * math.sqrt(0.5)  # FITS rows go up: the label sits up and to the right
            overlay.add_text(solved.x + reach, solved.y + reach, f"{format_ra(solved.ra)} {format_dec(solved.dec)}",
                             COLOR, offset=(3.0, -6.0))

    def centre(self, frame):
        """(ra, dec, status) of the frame's boresight, or the reason there is none."""
        cache = (frame.path, frame.hdu)
        version = (getattr(frame, "file_stamp", None), self.key())
        if cache not in self._centres or self._centres[cache][0] != version:
            pointing = self.pointing(self.headers.cards(frame.path, frame.hdu))
            if isinstance(pointing, str):
                answer = pointing
            else:
                try:
                    ra, dec, status = equatorial([pointing], [pointing.az], [pointing.el])
                    answer = (pointing, float(ra[0]), float(dec[0]), int(status[0]))
                except Exception as exc:
                    LOG.exception("赤经赤纬换算失败")
                    answer = f"换算失败：{exc}"
            self._centres[cache] = version, answer
        return self._centres[cache][1]

    def pointing_rows(self, pointing: Pointing) -> list[tuple[str, str]]:
        sx, sy = pointing.sx, pointing.sy
        scale = f"{sx:.4g}″/px" if sx == sy else f"{sx:.4g} × {sy:.4g}″/px"
        rows = [("望远镜", f"{pointing.telescope} · {pointing.state}"),
                ("指向", f"{pointing.az:.5f}° / {pointing.el:.5f}°"),
                ("方向", orientation_text(self.settings["profiles"][pointing.profile])),
                ("比例", f"{scale} · {pointing.scale_source}"),
                ("站址", f"{pointing.site.lon:.5f}°, {pointing.site.lat:+.5f}°, {pointing.site.height:.0f} m")]
        atmosphere = pointing.atmosphere
        if atmosphere is None:
            rows.append(("折射", "不扣除（帧头高度角按真高度角）"))
        else:
            amount = refraction(atmosphere, pointing.el)
            removed = f"扣除 {amount:.1f}″ · " if amount is not None else ""
            rows.append(("折射", f"{removed}{atmosphere.pressure:.0f} hPa, {atmosphere.temperature:g} °C, "
                                  f"{atmosphere.wavelength:g} µm"))
        rows.extend(("注意", note) for note in pointing.notes)
        return rows

    def hud_rows(self, frame=None, solved=None) -> list[tuple[str, str]]:
        frame = self.context.frame() if frame is None else frame
        if frame is None:
            return [("本帧", "没有图像")]
        if not frame.is_fits:
            return [("本帧", "只适用于 FITS 图像")]
        solved = self.current() if solved is None else solved
        if solved is not None:
            p = solved.pointing
            rows = [("RA", f"{format_ra(solved.ra)}  {solved.ra:.6f}°"),
                    ("Dec", f"{format_dec(solved.dec)}  {solved.dec:+.6f}°"),
                    ("方位 / 高度", f"{solved.az:.5f}° / {solved.el:.5f}°"),
                    ("像素", f"{solved.x + 1:.2f}, {solved.y + 1:.2f} · {solved.how}"),
                    ("离光轴", f"方位 {solved.xi:+.1f}″ · 高度 {solved.eta:+.1f}″"),
                    ("时刻", clock_text(p.t, p.scale).replace("T", " ", 1))]
            if iers_note(solved.status):
                rows.append(("UT1", iers_note(solved.status)))
            if solved.wcs_offset is not None:
                rows.append(("WCS 对比", f"与帧头 WCS 相差 {solved.wcs_offset:.1f}″"))
            return rows + [("", "")] + self.pointing_rows(p)
        key = self.solve_action.shortcut().toString(QKeySequence.SequenceFormat.NativeText) or "“解算赤经赤纬”"
        rows = [("本帧", f"按 {key} 单击目标")]
        centre = self.centre(frame)
        if isinstance(centre, str):
            return rows + [("无法解算", centre)]
        pointing, ra, dec, status = centre
        rows.append(("视场中心", f"{format_ra(ra)} {format_dec(dec)}"))
        if iers_note(status):
            rows.append(("UT1", iers_note(status)))
        return rows + [("", "")] + self.pointing_rows(pointing)

    def _hud_shown(self) -> bool:
        return bool(self.settings["hud"] and self.used)

    def _update_hud(self, frame=None, solved=None) -> None:
        shown = self._hud_shown()
        self.hud_action.setChecked(shown)
        self.hud.set_visible(shown)
        if shown:
            self.hud.set_rows(self.hud_rows(frame, solved))

    def toggle_hud(self) -> None:
        show = not self._hud_shown()
        if show:
            self.used = True
        self.update_settings({"hud": show})
        self.refresh()

    def open_panel(self) -> None:
        if self.panel is None:
            self.panel = SettingsPanel(self, self.context.dialog_parent())
        self.panel._shown_profile = None
        self.panel.refresh()
        self.panel.show()
        self.panel.raise_()
        self.panel.activateWindow()

    def frame_profile(self) -> str | None:
        """The profile (calibrated telescope or GENERIC) of the frame shown; None without a FITS frame."""
        frame = self.context.frame()
        if frame is None or not frame.is_fits:
            return None
        cards = self.headers.cards(frame.path, frame.hdu)
        return identify(cards, self.sites)[0] if cards is not None else None

    def frame_summary(self) -> tuple[str, bool]:
        """A line about the frame shown for the panel, and whether it can be solved."""
        frame = self.context.frame()
        if frame is None or not frame.is_fits:
            return "本帧：没有 FITS 图像", False
        centre = self.centre(frame)
        if isinstance(centre, str):
            return f"本帧无法解算：{centre}", False
        pointing, ra, dec, _ = centre
        return (f"本帧：{pointing.telescope}（{pointing.state}）。"
                f"指向 方位 {pointing.az:.5f}° 高度 {pointing.el:.5f}°，视场中心 {format_ra(ra)} {format_dec(dec)}"
                f"（{clock_text(pointing.t, pointing.scale)}，{pointing.time_source}；站址 {pointing.site.source}；"
                f"比例 {pointing.scale_source}）"), True


# ------------------------------------------------------------------- panel

class SettingsPanel(QDialog):
    """Non-modal settings: per telescope the orientation, boresight and scale; for all the header keywords,
    refraction and the Q link."""

    def __init__(self, plugin: AltAzRadec, parent: QWidget | None = None):
        super().__init__(parent)
        self.plugin = plugin
        self._syncing = False
        self._shown_profile = None  # the profile of the frame shown when the panel last followed it
        self.setWindowTitle(f"{TITLE} · 设置")
        self.setModal(False)
        root = QVBoxLayout(self)

        box = QGroupBox("望远镜（指向关键字、折射、方向、光轴和比例按望远镜分别保存，按帧头 TELESCOP 识别）", self)
        form = QFormLayout(box)
        self.profile_combo = self._combo([(profile, profile_label(profile, plugin.sites)) for profile in PROFILES])
        self.profile_combo.setToolTip("已标定的望远镜用它自己的设置；其他望远镜用通用设置。打开面板或翻到另一台望远镜的图像时，"
                                      "自动选中本帧所用的一项")
        self.profile_note = QLabel(self)
        form.addRow("设置对象", self.profile_combo)
        form.addRow(self.profile_note)
        self.x_combo = self._combo(CHOICES["x_az"])
        self.y_combo = self._combo(CHOICES["y_el"])
        self.rotation_spin = self._spin(*RANGES["rotation"], 3, "°", 0.1)
        self.rotation_spin.setToolTip("探测器轴相对方位、高度轴的旋转：像素偏移先按此角度旋转（屏幕上逆时针为正），"
                                      "再按上面两项换算为方位、高度偏移。\n40CM多波段望远镜的 +0.342° 为 2026-12-08 恒星漂移实测")
        form.addRow("x 增大（向右）", self.x_combo)
        form.addRow("y 增大（向上）", self.y_combo)
        form.addRow("旋转", self.rotation_spin)
        self.center_check = QCheckBox("帧头指向对准图像中心", self)
        self.cx_spin = self._spin(*RANGES["center_x"], 2, "", 1.0)
        self.cy_spin = self._spin(*RANGES["center_y"], 2, "", 1.0)
        for spin in (self.cx_spin, self.cy_spin):
            spin.setToolTip("帧头方位角、高度角所指的像素（FITS 像素号，从 1 起）")
        center = QHBoxLayout()
        center.addWidget(self.center_check)
        center.addWidget(QLabel("X", self))
        center.addWidget(self.cx_spin)
        center.addWidget(QLabel("Y", self))
        center.addWidget(self.cy_spin)
        self.scale_check = QCheckBox("取头信息（ANGRESX/ANGRESY）", self)
        self.scale_check.setToolTip("不勾选时用右侧数值。40CM多波段望远镜的 1.925″/px 为恒星穿越实测，其帧头 ANGRESX 写的是 1.94″/px")
        self.scale_spin = self._spin(*RANGES["scale"], 4, " ″/px", 0.01)
        scale = QHBoxLayout()
        scale.addWidget(self.scale_check)
        scale.addWidget(self.scale_spin)
        self.az_edit = QLineEdit(self)
        self.el_edit = QLineEdit(self)
        for edit, default in ((self.az_edit, GENERIC_GEOMETRY["az_key"]), (self.el_edit, GENERIC_GEOMETRY["el_key"])):
            edit.setPlaceholderText(default)
            edit.setMaxLength(70)
        keys = QHBoxLayout()
        keys.addWidget(QLabel("方位角", self))
        keys.addWidget(self.az_edit)
        keys.addWidget(QLabel("高度角", self))
        keys.addWidget(self.el_edit)
        for edit in (self.az_edit, self.el_edit):
            edit.setToolTip("例如 40CM多波段望远镜为 AZIMUTH/ELEVATIO，ASCOM 软件写的是 OBJCTAZ/OBJCTALT")
        self.refraction_check = QCheckBox("帧头高度角含大气折射（观测高度角），换算时扣除", self)
        self.refraction_check.setToolTip("40CM多波段望远镜的帧头写观测高度角，须勾选；ASCOM 的 OBJCTALT 是不含折射的几何高度角，"
                                         "应取消勾选")
        form.addRow("关键字", keys)
        form.addRow("折射", self.refraction_check)
        form.addRow("光轴", center)
        form.addRow("比例", scale)
        root.addWidget(box)

        box = QGroupBox("大气参数（所有望远镜，用于扣除折射）", self)
        form = QFormLayout(box)
        self.pressure_spin = self._spin(*RANGES["pressure"], 1, " hPa", 1.0)
        self.pressure_spin.setSpecialValueText("按海拔估算")
        self.temperature_spin = self._spin(*RANGES["temperature"], 1, " °C", 1.0)
        self.humidity_spin = self._spin(*RANGES["humidity"], 0, " %", 5.0)
        self.wavelength_spin = self._spin(*RANGES["wavelength"], 3, " µm", 0.05)
        self.wavelength_spin.setSpecialValueText("按 FILTER")
        weather = QHBoxLayout()
        for label, spin in (("气压", self.pressure_spin), ("温度", self.temperature_spin),
                            ("湿度", self.humidity_spin), ("波长", self.wavelength_spin)):
            weather.addWidget(QLabel(label, self))
            weather.addWidget(spin)
        form.addRow(weather)
        root.addWidget(box)

        options = QHBoxLayout()
        self.link_check = QCheckBox("Q 测量时同步解算", self)
        self.hud_check = QCheckBox("在图像上显示 HUD", self)
        options.addWidget(self.link_check)
        options.addWidget(self.hud_check)
        options.addStretch(1)
        root.addLayout(options)

        self.status_label = QLabel(self)
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.status_label)

        buttons = QHBoxLayout()
        self.reset_profile_button = QPushButton("恢复此望远镜默认", self)
        self.reset_profile_button.setToolTip("所选望远镜的关键字、折射、方向、旋转、光轴和比例恢复为它的默认值"
                                             "（姚安：标定值；洪河：沿用姚安的标定值；其他：通用设置）")
        self.reset_button = QPushButton("全部恢复默认", self)
        self.copy_button = QPushButton("复制本帧结果", self)
        self.close_button = QPushButton("关闭", self)
        buttons.addWidget(self.reset_profile_button)
        buttons.addWidget(self.reset_button)
        buttons.addWidget(self.copy_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        root.addLayout(buttons)

        self.profile_combo.currentIndexChanged.connect(self._profile_chosen)
        for combo in (self.x_combo, self.y_combo):
            combo.currentIndexChanged.connect(self._changed)
        for spin in (self.rotation_spin, self.cx_spin, self.cy_spin, self.scale_spin, self.pressure_spin,
                     self.temperature_spin, self.humidity_spin, self.wavelength_spin):
            spin.valueChanged.connect(self._changed)
        for check in (self.center_check, self.scale_check, self.refraction_check, self.link_check, self.hud_check):
            check.toggled.connect(self._changed)
        for edit in (self.az_edit, self.el_edit):
            edit.editingFinished.connect(self._changed)
        self.reset_profile_button.clicked.connect(lambda _=False: plugin.reset(self.profile()))
        self.reset_button.clicked.connect(lambda _=False: plugin.reset())
        self.copy_button.clicked.connect(plugin.copy_result)
        self.close_button.clicked.connect(self.close)
        self._restore_position()

    def _combo(self, choices) -> QComboBox:
        combo = QComboBox(self)
        for key, label in choices:
            combo.addItem(label, key)
        return combo

    def _spin(self, low, high, decimals, suffix, step) -> QDoubleSpinBox:
        spin = QDoubleSpinBox(self)
        spin.setRange(low, high)
        spin.setDecimals(decimals)
        spin.setSuffix(suffix)
        spin.setSingleStep(step)
        spin.setKeyboardTracking(False)
        return spin

    def profile(self) -> str:
        """The profile the direction, rotation, boresight and scale controls edit."""
        return self.profile_combo.currentData()

    def _profile_chosen(self, *_args) -> None:
        if not self._syncing:
            self.refresh()

    def _changed(self, *_args) -> None:
        if self._syncing:
            return
        self.plugin.update_settings({
            "profiles": {self.profile(): {
                "az_key": self.az_edit.text() or GENERIC_GEOMETRY["az_key"],
                "el_key": self.el_edit.text() or GENERIC_GEOMETRY["el_key"],
                "refraction": self.refraction_check.isChecked(),
                "x_az": self.x_combo.currentData(), "y_el": self.y_combo.currentData(),
                "rotation": self.rotation_spin.value(),
                "center_auto": self.center_check.isChecked(), "center_x": self.cx_spin.value(),
                "center_y": self.cy_spin.value(),
                "scale_auto": self.scale_check.isChecked(), "scale": self.scale_spin.value(),
            }},
            "pressure": self.pressure_spin.value(),
            "temperature": self.temperature_spin.value(), "humidity": self.humidity_spin.value(),
            "wavelength": self.wavelength_spin.value(),
            "link_sep": self.link_check.isChecked(), "hud": self.hud_check.isChecked(),
        })

    def refresh(self) -> None:
        s = self.plugin.settings
        self._syncing = True
        try:
            shown = self.plugin.frame_profile()
            if shown is not None and shown != self._shown_profile:  # follow the frame to another telescope
                self._shown_profile = shown
                self.profile_combo.setCurrentIndex(max(0, self.profile_combo.findData(shown)))
            g = s["profiles"][self.profile()]
            if shown is None:
                self.profile_note.setText("本帧没有 FITS 图像")
            elif shown == self.profile():
                self.profile_note.setText("本帧使用这组设置")
            else:
                self.profile_note.setText(f"本帧使用另一组：{profile_label(shown, self.plugin.sites)}")
            self.profile_note.setStyleSheet("color: #888888;" if shown in (None, self.profile()) else "color: #e0a040;")
            for combo, key in ((self.x_combo, "x_az"), (self.y_combo, "y_el")):
                combo.setCurrentIndex(max(0, combo.findData(g[key])))
            for spin, value in ((self.rotation_spin, g["rotation"]), (self.cx_spin, g["center_x"]),
                                (self.cy_spin, g["center_y"]), (self.scale_spin, g["scale"]),
                                (self.pressure_spin, s["pressure"]), (self.temperature_spin, s["temperature"]),
                                (self.humidity_spin, s["humidity"]), (self.wavelength_spin, s["wavelength"])):
                if not spin.hasFocus():
                    spin.setValue(value)
            for check, value in ((self.center_check, g["center_auto"]), (self.scale_check, g["scale_auto"]),
                                 (self.refraction_check, g["refraction"]), (self.link_check, s["link_sep"]),
                                 (self.hud_check, s["hud"])):
                check.setChecked(value)
            for edit, key in ((self.az_edit, "az_key"), (self.el_edit, "el_key")):
                if not edit.hasFocus():
                    edit.setText(g[key])
            for spin in (self.cx_spin, self.cy_spin):
                spin.setEnabled(not g["center_auto"])
            self.scale_spin.setEnabled(not g["scale_auto"])
            text, ok = self.plugin.frame_summary()
            self.status_label.setText(text)
            self.status_label.setStyleSheet("color: #888888;" if ok else "color: #e0a040;")
        finally:
            self._syncing = False

    # -------------------------------------------------- geometry & focus
    def _restore_position(self) -> None:
        raw = self.plugin.context.setting(PANEL_POS_KEY)
        try:
            x, y = (int(v) for v in str(raw).split(","))
        except (TypeError, ValueError):
            return
        if any(s.availableGeometry().contains(x + 20, y + 20) for s in QGuiApplication.screens()):
            self.move(x, y)

    def _save_position(self) -> None:
        if self.isVisible():
            self.plugin.context.set_setting(PANEL_POS_KEY, f"{self.pos().x()},{self.pos().y()}")

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._save_position()

    def closeEvent(self, event) -> None:
        self._save_position()
        super().closeEvent(event)
        parent = self.parentWidget()
        if parent is not None:
            parent.activateWindow()


def register(context):
    needed = ("hud", "on_frame_changed", "files")
    if not all(callable(getattr(context, name, None)) for name in needed):
        raise RuntimeError("需要 AstroView Lite 0.3.0 或更新")
    try:
        m = context.service("moving_target_model")
    except LookupError as exc:
        raise RuntimeError("需要移动目标插件 moving_target 1.5.0 或更新") from exc
    if not callable(getattr(m, "set_world", None)):
        raise RuntimeError("需要移动目标插件 moving_target 1.5.0 或更新")
    try:
        centroid = context.service("sep_centroid")
    except LookupError as exc:
        raise RuntimeError("需要 sep_centroid 1.5.0 或更新") from exc
    if not all(callable(getattr(centroid, name, None)) for name in ("measure_current", "subscribe_picks")):
        raise RuntimeError("需要 sep_centroid 1.5.0 或更新")
    try:
        sites = context.service("observatory_sites")
    except LookupError as exc:
        raise RuntimeError("需要观测站站址插件 observatory_sites 1.2.0 或更新") from exc
    try:
        sites.get_telescope("HongHe-01")
    except (AttributeError, KeyError) as exc:
        raise RuntimeError("需要观测站站址插件 observatory_sites 1.2.0 或更新") from exc
    plugin = AltAzRadec(context, centroid, m, sites)
    context.provide("altaz_radec", plugin)
    return plugin
