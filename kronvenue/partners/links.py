"""Link-only partners: GetYourGuide and Civitatis. No API (GetYourGuide's needs 100,000 monthly visits; Civitatis'
is on request): the owner pastes a product URL on /admin/partners with a short title of their own, and the code adds
the affiliate parameter.

  GetYourGuide  ?partner_id=<GETYOURGUIDE_PARTNER_ID>   ("Deep links 101", partner.getyourguide.support)
  Civitatis     ?aid=<CIVITATIS_AID>                     (civitatis.com/en/affiliates, "How does it work")

The pasted URL must be https on the provider's own host; its query and fragment are dropped (no one else's
tracking parameters travel along), then the one documented parameter is added. Other parameters (cmp=, utm_*) are
not confirmed on an official page and are not added. A manual product has no expiry; the owner hides it when it is
gone.
"""
from __future__ import annotations

import hashlib
import re
from urllib.parse import urlsplit, urlunsplit

from ..directory.normalize import clean_url
from .base import Product, Provider, host_allowed, with_params

ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")


class LinkProvider(Provider):
    kind = "links"
    ttl = None
    indexable = True
    param = ""
    cache_rule = "manual list (no expiry; hide a product when it is gone)"

    def partner_id(self) -> str:
        v = self.setting(self.env_key)
        return v if ID_RE.fullmatch(v) else ""

    @property
    def enabled(self) -> bool:
        return bool(self.partner_id())

    def clean_product_url(self, value) -> str | None:
        """The pasted URL without query and fragment, https, on an allowed host; None otherwise."""
        u = clean_url(value)
        if not u:
            return None
        p = urlsplit(u)
        if p.scheme == "http":
            p = p._replace(scheme="https")
        u = urlunsplit((p.scheme, p.netloc.lower(), p.path or "/", "", ""))
        if not host_allowed(u, self.hosts) or (p.path or "/") == "/":
            return None
        return u

    def external_id(self, url: str) -> str:
        return hashlib.sha256(urlsplit(url).path.rstrip("/").lower().encode()).hexdigest()[:24]

    def affiliate_url(self, product: Product) -> str | None:
        pid = self.partner_id()
        if not pid or not host_allowed(product.product_url, self.hosts):
            return None
        return with_params(product.product_url, {self.param: pid})

    def search(self, destination=None, lat=None, lon=None, category=None) -> list[Product]:
        return []           # no API: the list is curated on /admin/partners

    def detail(self, external_id: str) -> Product | None:
        return None

    def build(self, url, title, category, *, price_from=None, currency=None, duration_min=None,
              location=None) -> Product | None:
        """A curated product from the admin form, or None (a URL that is not this provider's, no title)."""
        clean = self.clean_product_url(url)
        if clean is None:
            return None
        p = Product(provider=self.name, external_id=self.external_id(clean), title=title or "", category=category,
                    product_url=clean, price_from=price_from, currency=currency, duration_min=duration_min,
                    location=location)
        return self.finish(p)


class GetYourGuide(LinkProvider):
    name, label = "getyourguide", "GetYourGuide"
    env_key = "GETYOURGUIDE_PARTNER_ID"
    homepage = "https://www.getyourguide.com/"
    hosts = ("getyourguide.com", "getyourguide.de", "getyourguide.fr", "getyourguide.es", "getyourguide.it",
             "getyourguide.nl", "getyourguide.co.uk", "getyourguide.ch", "getyourguide.at", "getyourguide.pl",
             "getyourguide.pt", "getyourguide.dk", "getyourguide.se", "getyourguide.no")
    param = "partner_id"

    def external_id(self, url: str) -> str:
        m = re.search(r"-t(\d{2,12})/?$", urlsplit(url).path)       # product pages end in -t<number>/
        return f"t{m.group(1)}" if m else super().external_id(url)


class Civitatis(LinkProvider):
    name, label = "civitatis", "Civitatis"
    env_key = "CIVITATIS_AID"
    homepage = "https://www.civitatis.com/"
    hosts = ("civitatis.com",)
    param = "aid"
