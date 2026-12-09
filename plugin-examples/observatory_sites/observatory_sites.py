"""Observatory locations shared through context.service('observatory_sites')."""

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
)


class ObservatorySites:
    """Read-only catalog shared with dependent plugins."""

    def __init__(self) -> None:
        self._by_name: dict[str, ObservatorySite] = {}
        for site in _SITES:
            for name in (site.id, site.name, *site.aliases):
                key = name.strip().casefold()
                if self._by_name.setdefault(key, site) is not site:
                    raise ValueError(f"观测站名称重复：{name}")

    def get(self, name: str) -> ObservatorySite:
        """Find a site by ID, name or alias. Raise KeyError for unknown names."""
        return self._by_name[name.strip().casefold()]

    def list_sites(self) -> tuple[ObservatorySite, ...]:
        """Return each registered site once."""
        return _SITES


def register(context) -> None:
    context.provide("observatory_sites", ObservatorySites())
