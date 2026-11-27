"""Ticketmaster Discovery API v2. Built to https://developer.ticketmaster.com/products-and-docs/apis/discovery-api/v2/
([DOC]) and the Getting Started page ([GS]).

Request shapes
  GET https://app.ticketmaster.com/discovery/v2/events.json?apikey=..&countryCode=RO&geoPoint=<geohash>&radius=50
      &unit=km&size=50&page=0&sort=date,asc&locale=*                  [DOC Event Search > Query parameters]
      (latlong is deprecated in favour of geoPoint; size * page < 1000 [DOC Overview, Deep Paging])
  GET https://app.ticketmaster.com/discovery/v2/events/{id}.json?apikey=..&locale=*     [DOC Get Event Details]
Answer: {"_embedded": {"events": [...]}, "page": {...}}; "_embedded" is absent when nothing matches.

Rules kept (docs/PARTNERS.md, Ticketmaster):
- The key is a query parameter: the HTTP client never logs a query or puts it in an error.
- Do not cache event content "other than for reasonable periods" [Terms of use]: 24 hours, never past the start.
- 5000 calls a day and 5 / second [DOC], 2 / second [FAQ]: we send at most 2 a second. A 429 is retried after
  Rate-Limit-Reset (epoch milliseconds) [GS] or Retry-After.
- Cancelled and postponed events are not shown. No images (Ticketmaster is not an image host [Terms of use]).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from .base import BRASOV, Product, Provider, currency, host_allowed, to_minor
from .http import HttpClient, PartnerError

BASE = "https://app.ticketmaster.com/discovery/v2"
RADIUS_KM = 50
SIZE = 50
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
_B32 = "0123456789bcdefghjkmnpqrstuvwxyz"
SHOWN_STATUS = ("onsale", "offsale", "rescheduled")


def geohash(lat: float, lon: float, precision: int = 9) -> str:
    """The standard geohash (base32, longitude first) the geoPoint parameter takes."""
    lat_r, lon_r = [-90.0, 90.0], [-180.0, 180.0]
    out, bits, ch, even = [], 0, 0, True
    while len(out) < precision:
        rng, val = (lon_r, lon) if even else (lat_r, lat)
        mid = (rng[0] + rng[1]) / 2
        if val >= mid:
            ch, rng[0] = (ch << 1) | 1, mid
        else:
            ch, rng[1] = ch << 1, mid
        even = not even
        bits += 1
        if bits == 5:
            out.append(_B32[ch])
            bits, ch = 0, 0
    return "".join(out)


def _start(dates) -> str | None:
    """dates.start.dateTime (UTC) -> ISO 8601 UTC; None when the time is not set (TBA / TBD)."""
    if not isinstance(dates, dict) or not isinstance(dates.get("start"), dict):
        return None
    raw = dates["start"].get("dateTime")
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Ticketmaster(Provider):
    name, label, kind = "ticketmaster", "Ticketmaster", "api"
    env_key = "TICKETMASTER_API_KEY"
    homepage = "https://www.ticketmaster.com/"
    hosts = ("ticketmaster.com", "ticketmaster.co.uk", "ticketmaster.ie", "ticketmaster.de", "ticketmaster.at",
             "ticketmaster.ch", "ticketmaster.nl", "ticketmaster.be", "ticketmaster.dk", "ticketmaster.no",
             "ticketmaster.se", "ticketmaster.fi", "ticketmaster.pl", "ticketmaster.cz", "ticketmaster.es",
             "ticketmaster.fr", "ticketmaster.it", "ticketmaster.gr", "ticketmaster.com.tr", "ticketmaster.ae",
             "universe.com")
    ttl = 86400
    indexable = True
    default_category = "event"
    cache_rule = "24 h, never past the start (Ticketmaster terms: 'reasonable periods')"

    def __init__(self, env=None, *, transport=None, clock=None, wall=None, sleep=None):
        super().__init__(env)
        kw = {k: v for k, v in (("clock", clock), ("wall", wall), ("sleep", sleep)) if v is not None}
        self._wall = wall
        self.http = HttpClient(self.name, transport=transport, per_second=2.0, retry_hint=self._hint, **kw)

    def _hint(self, status: int, headers: dict) -> float | None:
        """Rate-Limit-Reset is an epoch timestamp in milliseconds [GS]."""
        raw = str(headers.get("rate-limit-reset", "")).strip()
        if status != 429 or not raw.isdigit():
            return None
        import time
        now = (self._wall or time.time)()
        return max(0.0, int(raw) / 1000.0 - now)

    def key(self) -> dict:
        k = self.setting(self.env_key)
        if not k:
            raise PartnerError("disabled")
        return {"apikey": k}

    # ------------------------------------------------------------------ the interface
    def search(self, destination=None, lat=None, lon=None, category=None) -> list[Product]:
        if category and category != "event":
            return []
        params = self.key()
        params.update(countryCode="RO", size=SIZE, page=0, sort="date,asc", locale="*")
        if destination:
            params["city"] = str(destination)[:60]
        else:
            la, lo = (lat, lon) if lat is not None and lon is not None else BRASOV
            params.update(geoPoint=geohash(float(la), float(lo)), radius=RADIUS_KM, unit="km")
        data = self.http.request("GET", f"{BASE}/events.json", params=params)
        if not isinstance(data, dict) or not isinstance(data.get("page", {}), dict):
            raise PartnerError("bad_response", "/discovery/v2/events.json")
        emb = data.get("_embedded")
        events = emb.get("events") if isinstance(emb, dict) else []
        if not isinstance(events, list):
            raise PartnerError("bad_response", "/discovery/v2/events.json")
        out = []
        for raw in events:
            p = self.product(raw)
            if p is not None:
                p = self.finish(p, category)
            if p is not None:
                out.append(p)
        return out

    def detail(self, external_id: str) -> Product | None:
        if not ID_RE.fullmatch(str(external_id or "")):
            return None
        params = self.key()
        params["locale"] = "*"
        try:
            data = self.http.request("GET", f"{BASE}/events/{external_id}.json", params=params)
        except PartnerError as e:
            if e.status == 404:
                return None
            raise
        p = self.product(data)
        return self.finish(p) if p is not None else None

    def affiliate_url(self, product: Product) -> str | None:
        # The API's url is used as given; Impact tracking is applied to it once the publisher id is linked [FAQ].
        return product.product_url if host_allowed(product.product_url, self.hosts) else None

    # ------------------------------------------------------------------ shapes
    def product(self, raw) -> Product | None:
        if not isinstance(raw, dict):
            return None
        eid, name, url = raw.get("id"), raw.get("name"), raw.get("url")
        if not (isinstance(eid, str) and isinstance(name, str) and isinstance(url, str)):
            return None
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]     # the documented sample shows http:// links
        dates = raw.get("dates") if isinstance(raw.get("dates"), dict) else {}
        status = (dates.get("status") or {}).get("code") if isinstance(dates.get("status"), dict) else None
        if status is not None and status not in SHOWN_STATUS:
            return None
        starts = _start(dates)
        if starts is None:
            return None
        price, cur = None, None
        ranges = raw.get("priceRanges") if isinstance(raw.get("priceRanges"), list) else []
        mins = [(to_minor(r.get("min")), currency(r.get("currency"))) for r in ranges if isinstance(r, dict)]
        mins = [m for m in mins if m[0] is not None and m[1]]
        if mins:
            price, cur = min(mins)
        venue_name, city = None, None
        emb = raw.get("_embedded") if isinstance(raw.get("_embedded"), dict) else {}
        venues = emb.get("venues") if isinstance(emb.get("venues"), list) else []
        if venues and isinstance(venues[0], dict):
            v = venues[0]
            venue_name = v.get("name") if isinstance(v.get("name"), str) else None
            city = (v.get("city") or {}).get("name") if isinstance(v.get("city"), dict) else None
        facts = {}
        cls = raw.get("classifications") if isinstance(raw.get("classifications"), list) else []
        if cls and isinstance(cls[0], dict) and isinstance(cls[0].get("segment"), dict):
            seg = cls[0]["segment"].get("name")
            if isinstance(seg, str) and seg and seg.lower() != "undefined":
                facts["segment"] = seg
        return Product(provider=self.name, external_id=eid, title=name, category="event", product_url=url,
                       price_from=price, currency=cur, location=", ".join(x for x in (venue_name, city) if x) or None,
                       starts_at=starts, facts=facts)
