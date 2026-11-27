"""The Provider interface and the normalised product every adapter returns.

    provider.search(destination=None, lat=None, lon=None, category=None) -> [Product]
    provider.detail(external_id) -> Product | None
    provider.affiliate_url(product) -> str | None       the link /go/<id> sends the visitor to (None = refuse)

A Product holds FACTS ONLY (docs/PARTNERS.md): title, category, short facts, a "from" price in integer minor units
(cents) with its currency, duration, location, start time (events), the provider's URL and the affiliate URL. No
descriptions, no review text, no images unless the provider's terms allow hotlinking (none does yet).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..directory.normalize import clean_text, clean_url, fold

CATEGORIES = ("tour", "daytrip", "museum", "attraction", "event")
TITLE_MAX = 160
LOCATION_MAX = 120
CURRENCY_RE = re.compile(r"[A-Z]{3}")
# Brașov's centre (Piața Sfatului): the point the lat / lon searches use.
BRASOV = (45.6427, 25.5887)

# folded (no diacritics, lower case) keywords of the category guess
_DAYTRIP_PHRASES = ("day trip", "day tour", "full day", "full-day", "half day", "half-day", "excursie", "excursion",
                    "from brasov", "din brasov", "trip to", "castles tour")
_DAYTRIP_PLACES = ("bran", "rasnov", "peles", "sinaia", "sighisoara", "viscri", "prejmer", "harman", "zarnesti",
                   "libearty", "fagaras", "transfagarasan", "piatra craiului", "biertan")
_MUSEUM = ("museum", "muzeu", "muzeul", "gallery", "galeria", "exhibition", "expozitie")
_TICKET = ("ticket", "tickets", "entry", "admission", "bilet", "bilete", "intrare", "skip the line", "skip-the-line")


def guess_category(title: str, default: str) -> str:
    """tour | daytrip | museum | attraction from the title (the providers' own tag ids are not used: none of them
    is confirmed for these groups). A trip from Brașov to Bran is a day trip even when it includes the tickets."""
    t = f" {fold(title)} "
    words = set(t.split())
    if any(p in t for p in _DAYTRIP_PHRASES):
        return "daytrip"
    if any(w in words for w in _MUSEUM):
        return "museum"
    if any(p in t for p in _TICKET):
        return "attraction"
    if default == "tour" and any(p in words for p in _DAYTRIP_PLACES):
        return "daytrip"
    return default


def to_minor(value) -> int | None:
    """A provider's price (a JSON number or a numeric string) -> integer cents, rounded half up; None if unusable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d < 0 or d > Decimal("1000000"):
        return None
    return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def currency(value) -> str | None:
    v = str(value or "").strip().upper()
    return v if CURRENCY_RE.fullmatch(v) else None


def host_allowed(url: str, hosts) -> bool:
    """https, no credentials, and the host is one of `hosts` or a sub-domain of one (www.viator.com, shop.viator.com)."""
    try:
        p = urlsplit(url)
    except ValueError:
        return False
    if p.scheme != "https" or p.username or p.password or not p.hostname:
        return False
    if p.port not in (None, 443):
        return False
    host = p.hostname.lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in hosts)


def safe_url(value, hosts) -> str | None:
    """A cleaned https URL on an allowed host, or None."""
    u = clean_url(value)
    return u if u and host_allowed(u, hosts) else None


def with_params(url: str, extra: dict) -> str:
    """`url` with the given query parameters set (existing ones kept, the same names replaced)."""
    p = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k not in extra]
    q.extend((k, v) for k, v in extra.items() if v)
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), p.fragment))


def query_has(url: str, *names) -> bool:
    q = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    return all(q.get(n) for n in names)


@dataclass
class Product:
    provider: str
    external_id: str
    title: str
    category: str
    product_url: str
    affiliate_url: str = ""
    price_from: int | None = None          # minor units (cents) of `currency`
    currency: str | None = None
    duration_min: int | None = None
    duration_max: int | None = None
    location: str | None = None
    starts_at: str | None = None           # events only, ISO 8601 UTC
    rating: float | None = None            # only when the provider allows showing it (none does yet)
    rating_count: int | None = None
    image_url: str | None = None           # only when the provider allows hotlinking (none does yet)
    facts: dict = field(default_factory=dict)

    def clean(self) -> "Product | None":
        """Text cleaned and capped; None for a product that cannot be shown (no id, title or link)."""
        self.title = clean_text(self.title, TITLE_MAX)
        self.external_id = clean_text(self.external_id, 80)
        self.location = clean_text(self.location, LOCATION_MAX) or None
        if self.category not in CATEGORIES:
            self.category = "attraction"
        if self.price_from is None or self.currency is None:
            self.price_from, self.currency = None, None
        for k in ("duration_min", "duration_max"):
            v = getattr(self, k)
            if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 60 * 24 * 30:
                setattr(self, k, None)
        if self.duration_min is None:
            self.duration_max = None
        elif self.duration_max is not None and self.duration_max <= self.duration_min:
            self.duration_max = None
        self.facts = {k: v for k, v in (self.facts or {}).items() if k in FACT_KEYS and isinstance(v, (bool, str))}
        if "segment" in self.facts:
            self.facts["segment"] = clean_text(self.facts["segment"], 40)
        if not (self.title and self.external_id and self.product_url and self.affiliate_url):
            return None
        return self


FACT_KEYS = ("free_cancellation", "instant_confirmation", "segment")


class Provider:
    """The interface. Subclasses set the class attributes and implement search / detail / affiliate_url."""
    name = ""                   # stable id: viator, tiqets, ticketmaster, getyourguide, civitatis
    label = ""                  # the name shown to visitors
    kind = "api"                # api | links
    env_key = ""                # the variable that switches it on
    homepage = ""
    hosts: tuple = ()           # the allow-list of /go/ destinations
    ttl: int | None = None      # seconds a fetched product may be shown (None: a manual link, no expiry)
    indexable = True            # False: the provider's terms ask that its content is not indexed
    images_allowed = False
    ratings_allowed = False
    default_category = "attraction"
    cache_rule = ""             # one line for the admin page and --list

    def __init__(self, env=None):
        self.env = env or {}

    def setting(self, name: str) -> str:
        return str(self.env.get(name) or "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self.setting(self.env_key))

    def search(self, destination=None, lat=None, lon=None, category=None) -> list[Product]:
        raise NotImplementedError

    def detail(self, external_id: str) -> Product | None:
        raise NotImplementedError

    def affiliate_url(self, product: Product) -> str | None:
        raise NotImplementedError

    def finish(self, p: Product, category=None) -> Product | None:
        """affiliate URL, cleaning, images and ratings dropped unless allowed, the category filter."""
        p.affiliate_url = self.affiliate_url(p) or ""
        if not self.images_allowed:
            p.image_url = None
        if not self.ratings_allowed:
            p.rating, p.rating_count = None, None
        p = p.clean()
        if p is None or (category and p.category != category):
            return None
        return p
