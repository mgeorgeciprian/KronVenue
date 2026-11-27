"""The providers, built from the environment. Each one is off while its key or affiliate id is missing."""
from __future__ import annotations

from .links import Civitatis, GetYourGuide
from .ticketmaster import Ticketmaster
from .tiqets import Tiqets
from .viator import Viator

ORDER = ("viator", "tiqets", "ticketmaster", "getyourguide", "civitatis")
CLASSES = {"viator": Viator, "tiqets": Tiqets, "ticketmaster": Ticketmaster, "getyourguide": GetYourGuide,
           "civitatis": Civitatis}
# every variable the partners read (documented, commented out, in .env.example)
ENV_VARS = ("VIATOR_API_KEY", "VIATOR_DESTINATION_ID", "VIATOR_CAMPAIGN", "VIATOR_SANDBOX", "TIQETS_API_TOKEN",
            "TIQETS_CITY_ID", "TIQETS_CAMPAIGN", "TICKETMASTER_API_KEY", "GETYOURGUIDE_PARTNER_ID", "CIVITATIS_AID")


def build(env, *, transport=None, clock=None, wall=None, sleep=None, base_url: str = "") -> dict:
    """name -> provider instance (enabled or not), in display order."""
    out = {}
    for name in ORDER:
        cls = CLASSES[name]
        if cls.kind == "api":
            kw = {"transport": transport, "clock": clock, "wall": wall, "sleep": sleep}
            if name == "tiqets":
                kw["base_url"] = base_url
            out[name] = cls(env, **kw)
        else:
            out[name] = cls(env)
    return out
