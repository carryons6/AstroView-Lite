"""Observatory locations, and their telescopes, shared through context.service('observatory_sites')."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ObservatorySite:
    """One site, with east-positive longitude, north-positive latitude and altitude in metres."""

    id: str
    name: str
    longitude_deg: float
    latitude_deg: float
    altitude_m: float
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Telescope:
    """One telescope at a site (1.1.0). ``aliases`` include the TELESCOP values its FITS headers carry.

    Names may repeat between sites (both 40 cm telescopes are 40CM多波段望远镜): look
    telescopes up by ``id`` or an alias, not by name.
    """

    id: str
    name: str
    site_id: str
    aliases: tuple[str, ...] = ()
    aperture_mm: float | None = None
    focal_length_mm: float | None = None


_SITES = (
    # JHGI FITS: LONGITUD, LATITUDE and ALTITUDE for TELESCOP = 'YaoAn-01'.
    ObservatorySite(
        id="yaoan",
        name="姚安测站",
        longitude_deg=101.18167,
        latitude_deg=25.52694,
        altitude_m=2015.0,
        aliases=("YaoAn-01", "姚安", "姚安站"),
    ),
    # D:\40CM MBT\HONGHE\20261211 FITS: LONGITUD, LATITUDE and ALTITUDE for TELESCOP = 'HongHe-01', ORIGIN = 'HongHe'
    # (洪河, Heilongjiang, 1.2.0).
    ObservatorySite(
        id="honghe",
        name="洪河测站",
        longitude_deg=133.50417,
        latitude_deg=47.58472,
        altitude_m=59.0,
        aliases=("HongHe", "HongHe-01", "洪河", "洪河站"),
    ),
)

_TELESCOPES = (
    # JHGI FITS: TELESCOP = 'YaoAn-01', APERTURE = 400, FOCALLEN = 1594 (J and Y filters).
    Telescope(
        id="yaoan-40cm",
        name="40CM多波段望远镜",
        site_id="yaoan",
        aliases=("YaoAn-01",),
        aperture_mm=400.0,
        focal_length_mm=1594.0,
    ),
    # D:\40CM MBT\HONGHE\20261211 FITS: TELESCOP = 'HongHe-01', APERTURE = 400, FOCALLEN = 1594, the same camera
    # model (Leadingoe FPA0640P15F) as YaoAn-01 (1.2.0).
    Telescope(
        id="honghe-40cm",
        name="40CM多波段望远镜",
        site_id="honghe",
        aliases=("HongHe-01",),
        aperture_mm=400.0,
        focal_length_mm=1594.0,
    ),
)


def _key(name: str) -> str:
    return name.strip().casefold()


class ObservatorySites:
    """Read-only catalog shared with dependent plugins."""

    def __init__(self) -> None:
        self._by_name: dict[str, ObservatorySite] = {}
        for site in _SITES:
            for name in (site.id, site.name, *site.aliases):
                if self._by_name.setdefault(_key(name), site) is not site:
                    raise ValueError(f"观测站名称重复：{name}")
        self._telescopes: dict[str, Telescope] = {}
        for telescope in _TELESCOPES:
            if _key(telescope.site_id) not in self._by_name:
                raise ValueError(f"望远镜 {telescope.name} 的观测站 {telescope.site_id} 不在目录中")
            for name in (telescope.id, *telescope.aliases):
                if self._telescopes.setdefault(_key(name), telescope) is not telescope:
                    raise ValueError(f"望远镜名称重复：{name}")

    def get(self, name: str) -> ObservatorySite:
        """Find a site by ID, name or alias. Raise KeyError for unknown names."""
        return self._by_name[_key(name)]

    def list_sites(self) -> tuple[ObservatorySite, ...]:
        """Return each registered site once."""
        return _SITES

    def get_telescope(self, name: str) -> Telescope:
        """Find a telescope by ID or alias such as a header's TELESCOP (1.1.0). KeyError when unknown."""
        return self._telescopes[_key(name)]

    def list_telescopes(self) -> tuple[Telescope, ...]:
        """Return each registered telescope once (1.1.0)."""
        return _TELESCOPES

    def site_of(self, telescope: Telescope) -> ObservatorySite:
        """The site a telescope stands at (1.1.0)."""
        return self.get(telescope.site_id)


def register(context) -> None:
    context.provide("observatory_sites", ObservatorySites())
