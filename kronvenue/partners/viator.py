"""Viator Partner API v2, Basic Access (affiliate). Built to https://docs.viator.com/partner-api/technical/ ([D]).

Request shapes
  POST {base}/products/search[?campaign-value=...]   [D "POST /products/search", ProductSearchRequest]
       {"filtering": {"destination": "<id>"}, "sorting": {"sort": "TRAVELER_RATING", "order": "DESCENDING"},
        "pagination": {"start": 1, "count": 50}, "currency": "EUR"}
  GET  {base}/products/{product-code}                 [D "GET /products/{product-code}"]
  GET  {base}/destinations                            [D "GET /destinations"] (only for --find-destination)
Headers [D Authentication, API versioning strategy, Localization]: exp-api-key, Accept: application/json;version=2.0,
Accept-Language (no Romanian among the affiliate values: "en").

Rules kept (docs/PARTNERS.md, Viator):
- productUrl is used exactly as returned ("You must use the full URL and not modify it in any way", [D
  ProductSummary.productUrl]); a campaign goes in the request parameter campaign-value, which Viator appends.
  A productUrl without pid and mcid (the tracking parameters, [AT]) is refused.
- Search and product responses "can be cached for up to 1 hour" [TG]: ttl 3600.
- Ratings, review text and images are not kept; the content must not be indexed (VPP 3.2): indexable = False.
- Rate limits per endpoint in a 10 s window [D Rate limiting]: RateLimit-Remaining 0 pauses until RateLimit-Reset;
  429 / 503 honour Retry-After (the client).
"""
from __future__ import annotations

import re

from .base import Product, Provider, currency, guess_category, host_allowed, query_has, to_minor
from .http import HttpClient, PartnerError

BASE = "https://api.viator.com/partner"
SANDBOX = "https://api.sandbox.viator.com/partner"
CAMPAIGN_RE = re.compile(r"[A-Za-z0-9-]{1,100}")
DEST_RE = re.compile(r"[0-9]{1,10}")
CODE_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
PAGE = 50                 # pagination.count: 1 to 50 [D ProductSearchRequest.pagination]
CURRENCY = "EUR"          # no RON among the accepted currencies [D ProductSearchRequest.currency]


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def duration(d) -> tuple[int | None, int | None]:
    """[D ProductSummary.duration]: fixedDurationInMinutes, or variableDurationFromMinutes / ...ToMinutes."""
    if not isinstance(d, dict):
        return None, None
    fixed = _int(d.get("fixedDurationInMinutes"))
    if fixed:
        return fixed, None
    lo, hi = _int(d.get("variableDurationFromMinutes")), _int(d.get("variableDurationToMinutes"))
    return (lo, hi) if lo else (None, None)


class Viator(Provider):
    name, label, kind = "viator", "Viator", "api"
    env_key = "VIATOR_API_KEY"
    homepage = "https://www.viator.com/"
    hosts = ("viator.com",)
    ttl = 3600
    indexable = False
    default_category = "tour"
    cache_rule = "1 h (Viator technical guide: search and product responses up to 1 hour)"

    def __init__(self, env=None, *, transport=None, clock=None, wall=None, sleep=None):
        super().__init__(env)
        kw = {k: v for k, v in (("clock", clock), ("wall", wall), ("sleep", sleep)) if v is not None}
        self.http = HttpClient(self.name, transport=transport, per_second=1.0, after=self._after, **kw)

    @property
    def base(self) -> str:
        return SANDBOX if self.setting("VIATOR_SANDBOX") == "1" else BASE

    def headers(self) -> dict:
        key = self.setting(self.env_key)
        if not key:
            raise PartnerError("disabled")
        return {"exp-api-key": key, "Accept": "application/json;version=2.0", "Accept-Language": "en",
                "User-Agent": "KronVenue/1.0"}

    def _after(self, headers: dict) -> None:
        """RateLimit-Remaining: 0 -> no request before RateLimit-Reset seconds [D Rate limiting]."""
        if str(headers.get("ratelimit-remaining", "")).strip() == "0":
            reset = str(headers.get("ratelimit-reset", "")).strip()
            if reset.isdigit():
                self.http.gate.block(min(float(reset), 60.0))

    def campaign(self) -> dict:
        c = self.setting("VIATOR_CAMPAIGN")
        return {"campaign-value": c} if c and CAMPAIGN_RE.fullmatch(c) else {}

    # ------------------------------------------------------------------ the interface
    def search(self, destination=None, lat=None, lon=None, category=None) -> list[Product]:
        dest = str(destination or self.setting("VIATOR_DESTINATION_ID")).strip()
        if not DEST_RE.fullmatch(dest):
            raise PartnerError("config")    # no lat / lon search exists [D]: a destination id is needed
        body = {"filtering": {"destination": dest},
                "sorting": {"sort": "TRAVELER_RATING", "order": "DESCENDING"},
                "pagination": {"start": 1, "count": PAGE}, "currency": CURRENCY}
        data = self.http.request("POST", f"{self.base}/products/search", params=self.campaign(),
                                 headers=self.headers(), json_body=body)
        if not isinstance(data, dict) or not isinstance(data.get("products", []), list):
            raise PartnerError("bad_response", "/products/search")
        out = []
        for raw in data.get("products") or []:
            p = self.product(raw)
            if p is not None:
                p = self.finish(p, category)
            if p is not None:
                out.append(p)
        return out

    def detail(self, external_id: str) -> Product | None:
        if not CODE_RE.fullmatch(str(external_id or "")):
            return None
        try:
            data = self.http.request("GET", f"{self.base}/products/{external_id}", params=self.campaign(),
                                     headers=self.headers())
        except PartnerError as e:
            if e.status == 404:
                return None
            raise
        if not isinstance(data, dict) or data.get("status") != "ACTIVE":
            return None    # INACTIVE products have a different, shorter shape [D ProductContent.status]
        p = self.product(data)
        return self.finish(p) if p is not None else None

    def affiliate_url(self, product: Product) -> str | None:
        url = product.product_url
        if host_allowed(url, self.hosts) and query_has(url, "pid", "mcid"):
            return url                       # unchanged, as Viator requires
        return None

    # ------------------------------------------------------------------ shapes
    def product(self, raw) -> Product | None:
        """ProductSummary (search) or ProductContent (detail) -> Product. Unknown shapes are skipped."""
        if not isinstance(raw, dict):
            return None
        code, title, url = raw.get("productCode"), raw.get("title"), raw.get("productUrl")
        if not (isinstance(code, str) and isinstance(title, str) and isinstance(url, str)):
            return None
        pricing = raw.get("pricing") if isinstance(raw.get("pricing"), dict) else {}
        summary = pricing.get("summary") if isinstance(pricing.get("summary"), dict) else {}
        dur = raw.get("duration")
        if dur is None and isinstance(raw.get("itinerary"), dict):
            dur = raw["itinerary"].get("duration")         # detail: the duration sits in the itinerary [D]
        lo, hi = duration(dur)
        flags = raw.get("flags") if isinstance(raw.get("flags"), list) else []
        facts = {}
        if "FREE_CANCELLATION" in flags:
            facts["free_cancellation"] = True
        if raw.get("confirmationType") == "INSTANT":
            facts["instant_confirmation"] = True
        return Product(provider=self.name, external_id=code, title=title,
                       category=guess_category(title, self.default_category), product_url=url,
                       price_from=to_minor(summary.get("fromPrice")), currency=currency(pricing.get("currency")),
                       duration_min=lo, duration_max=hi, location="Brașov", facts=facts)

    def destinations(self, name: str) -> list[dict]:
        """GET /destinations, filtered by name (folded): [{destinationId, name, type, parentDestinationId}]. The list
        is the whole world, so the cap is raised for this one call (scripts/partners_sync.py --find-destination)."""
        from ..directory.normalize import fold
        old = self.http.max_bytes
        self.http.max_bytes = 64 * 1024 * 1024
        try:
            data = self.http.request("GET", f"{self.base}/destinations", headers=self.headers())
        finally:
            self.http.max_bytes = old
        rows = data.get("destinations") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise PartnerError("bad_response", "/destinations")
        want = fold(name)
        return [{k: d.get(k) for k in ("destinationId", "name", "type", "parentDestinationId")}
                for d in rows if isinstance(d, dict) and want and want in fold(str(d.get("name") or ""))]
