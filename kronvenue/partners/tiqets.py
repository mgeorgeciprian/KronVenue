"""Tiqets Distributor API, "Essential API access (for Affiliates)". Built to https://developers.tiqets.dev/ ([DT]).

Request shapes
  GET https://api.tiqets.com/v2/products?city_id=..|lat=..&lng=..&max_distance=..&page=1&page_size=100&lang=en
      &currency=EUR                     [DT basics/openapi/content-api/products/search-and-filter-products]
  GET https://api.tiqets.com/v2/products/{id}?lang=en&currency=EUR          [DT .../get-single-product]
Headers [DT getting-started/performing-your-first-api-call]: Authorization: Token <key>, User-Agent, Accept.
Answer {"success": true, "pagination": {...}, "products": [...]} / {"success": true, "product": {...}}.

Rules kept (docs/PARTNERS.md, Tiqets):
- product_url already carries ?partner=<name> [DT product_url]; a URL without it is refused; TIQETS_CAMPAIGN adds
  the documented tracking parameter tq_campaign [DT ...track-affiliate-sales-live-using-the-reporting-api].
- The product list is refreshed weekly [DT basics/caching]: ttl 7 days. A 404 on a product = remove it
  [DT basics/handling-sale-status-changes]; sale_status "unavailable" is not shown.
- 15 requests / second over all endpoints [DT basics/rate-limits]: we send at most 5.
- Affiliates get no images by default and the rating display rules are not published: neither is kept.
"""
from __future__ import annotations

import re

from .base import BRASOV, Product, Provider, currency, guess_category, host_allowed, query_has, to_minor, with_params
from .http import HttpClient, PartnerError

BASE = "https://api.tiqets.com/v2"
PAGE_SIZE = 100            # page_size max [DT search-and-filter-products]
MAX_DISTANCE = 50          # km (1 to 100): Bran, Râșnov and Sinaia (Peleș) are within 50 km of Brașov
ID_RE = re.compile(r"[0-9]{1,12}")
CAMPAIGN_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
DURATION_RE = re.compile(r"(\d{1,3}):([0-5]\d):([0-5]\d)")


def duration(value) -> int | None:
    """'HH:MM:SS' [DT Product.duration] -> minutes."""
    m = DURATION_RE.fullmatch(str(value or "").strip())
    if not m:
        return None
    minutes = int(m.group(1)) * 60 + int(m.group(2)) + (1 if int(m.group(3)) >= 30 else 0)
    return minutes or None


class Tiqets(Provider):
    name, label, kind = "tiqets", "Tiqets", "api"
    env_key = "TIQETS_API_TOKEN"
    homepage = "https://www.tiqets.com/"
    hosts = ("tiqets.com",)
    ttl = 7 * 86400
    indexable = True
    default_category = "attraction"
    cache_rule = "7 days (Tiqets caching guide: refresh the product list weekly)"

    def __init__(self, env=None, *, transport=None, clock=None, wall=None, sleep=None, base_url: str = ""):
        super().__init__(env)
        kw = {k: v for k, v in (("clock", clock), ("wall", wall), ("sleep", sleep)) if v is not None}
        self.http = HttpClient(self.name, transport=transport, per_second=5.0, **kw)
        self.agent = "KronVenue/1.0" + (f" (+{base_url.rstrip('/')})" if base_url.startswith("https://") else "")

    def headers(self) -> dict:
        key = self.setting(self.env_key)
        if not key:
            raise PartnerError("disabled")
        return {"Authorization": f"Token {key}", "User-Agent": self.agent, "Accept": "application/json"}

    # ------------------------------------------------------------------ the interface
    def search(self, destination=None, lat=None, lon=None, category=None) -> list[Product]:
        params: dict = {}
        city = str(destination or self.setting("TIQETS_CITY_ID")).strip()
        if city:
            if not ID_RE.fullmatch(city):
                raise PartnerError("config")
            params["city_id"] = city
        else:
            la, lo = (lat, lon) if lat is not None and lon is not None else BRASOV
            params.update(lat=f"{float(la):.4f}", lng=f"{float(lo):.4f}", max_distance=MAX_DISTANCE)
        params.update(page=1, page_size=PAGE_SIZE, lang="en", currency="EUR")
        data = self.http.request("GET", f"{BASE}/products", params=params, headers=self.headers())
        if not isinstance(data, dict) or data.get("success") is not True or not isinstance(data.get("products"), list):
            raise PartnerError("bad_response", "/v2/products")
        out = []
        for raw in data["products"]:
            p = self.product(raw)
            if p is not None:
                p = self.finish(p, category)
            if p is not None:
                out.append(p)
        return out

    def detail(self, external_id: str) -> Product | None:
        if not ID_RE.fullmatch(str(external_id or "")):
            return None
        try:
            data = self.http.request("GET", f"{BASE}/products/{external_id}", params={"lang": "en", "currency": "EUR"},
                                     headers=self.headers())
        except PartnerError as e:
            if e.status == 404:
                return None          # gone: deactivate it [DT handling-sale-status-changes]
            raise
        if not isinstance(data, dict):
            return None
        raw = data.get("product") if isinstance(data.get("product"), dict) else data   # the sample shows both
        p = self.product(raw)
        return self.finish(p) if p is not None else None

    def affiliate_url(self, product: Product) -> str | None:
        url = product.product_url
        if not (host_allowed(url, self.hosts) and query_has(url, "partner")):
            return None
        camp = self.setting("TIQETS_CAMPAIGN")
        return with_params(url, {"tq_campaign": camp}) if camp and CAMPAIGN_RE.fullmatch(camp) else url

    # ------------------------------------------------------------------ shapes
    def product(self, raw) -> Product | None:
        if not isinstance(raw, dict):
            return None
        pid, title, url = raw.get("id"), raw.get("title"), raw.get("product_url")
        if isinstance(pid, int) and not isinstance(pid, bool):
            pid = str(pid)
        if not (isinstance(pid, str) and isinstance(title, str) and isinstance(url, str)):
            return None
        if raw.get("sale_status") not in (None, "available"):
            return None
        venue = raw.get("venue") if isinstance(raw.get("venue"), dict) else {}
        place = venue.get("name") if isinstance(venue.get("name"), str) else None
        city = raw.get("city_name") if isinstance(raw.get("city_name"), str) else None
        location = ", ".join(x for x in (place, city) if x) or None
        facts = {"instant_confirmation": True} if raw.get("instant_ticket_delivery") is True else {}
        return Product(provider=self.name, external_id=pid, title=title,
                       category=guess_category(title, self.default_category), product_url=url,
                       price_from=to_minor(raw.get("price")), currency=currency(raw.get("currency")),
                       duration_min=duration(raw.get("duration")), location=location, facts=facts)
