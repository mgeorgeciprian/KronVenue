"""One sync run (scripts/partners_sync.py): every enabled provider once, or the named ones.

API providers: one search for Brașov (Viator by destination id, Tiqets by city id or 50 km around Brașov,
Ticketmaster 50 km around Brașov); every product is stored with expires_at from the provider's cache rule, and
after a complete run the products the provider no longer returns stop being shown. A failure of one provider is
reported and the others still run. Link providers: their stored links are rebuilt with the current affiliate id
(a changed GETYOURGUIDE_PARTNER_ID / CIVITATIS_AID reaches every link). --dry-run calls the APIs and writes nothing.
"""
from __future__ import annotations

from .base import BRASOV, Product
from .http import PartnerError


def _sample(p: Product) -> dict:
    return {"id": p.external_id, "title": p.title, "category": p.category, "price_from": p.price_from,
            "currency": p.currency, "duration_min": p.duration_min}


def fetch(provider) -> list[Product]:
    if provider.name == "viator":
        return provider.search(destination=provider.setting("VIATOR_DESTINATION_ID") or None)
    if provider.name == "tiqets" and provider.setting("TIQETS_CITY_ID"):
        return provider.search(destination=provider.setting("TIQETS_CITY_ID"))
    return provider.search(lat=BRASOV[0], lon=BRASOV[1])


def run(store, providers: dict, *, only=None, dry_run: bool = False) -> list[dict]:
    names = [n for n in providers if not only or n in only]
    reports = []
    for name in names:
        prov = providers[name]
        rep = {"provider": name, "status": "", "found": 0, "new": 0, "updated": 0, "expired": 0}
        if not prov.enabled:
            rep["status"] = "disabled"
            rep["detail"] = f"{prov.env_key} is not set"
            reports.append(rep)
            continue
        if prov.kind == "links":
            rebuilt = 0
            for row in store.all(name):
                url = prov.affiliate_url(Product(provider=name, external_id=row["external_id"], title=row["title"],
                                                 category=row["category"], product_url=row["product_url"]))
                if url and url != row["affiliate_url"]:
                    rebuilt += 1
                    if not dry_run:
                        store.set_affiliate_url(row["id"], url)
            rep.update(status="dry_run" if dry_run else "ok", found=len(store.all(name)), updated=rebuilt)
            reports.append(rep)
            continue
        started = store.now_iso()
        try:
            products = fetch(prov)
        except PartnerError as e:
            rep["status"] = e.code
            reports.append(rep)
            continue
        rep["found"] = len(products)
        if dry_run:
            rep["status"] = "dry_run"
            rep["sample"] = [_sample(p) for p in products[:10]]
            reports.append(rep)
            continue
        seen = []
        for p in products:
            outcome, _pid = store.upsert(p, ttl=prov.ttl)
            rep[outcome] += 1
            seen.append(p.external_id)
        rep["expired"] = store.expire_missing(name, seen, started)
        rep["status"] = "ok"
        reports.append(rep)
    if not dry_run:
        store.prune()
    return reports
