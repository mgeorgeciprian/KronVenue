"""One list of upcoming Brașov events for the pages and the articles: KronVenue's own public events (buyable here,
always first) and the directory's external events (facts + a link to the organiser). An external event that is the
same as a KronVenue event (same day, close time, similar title and venue) is not shown twice.

Only documented Engine methods are used (list_public_events, get_venue).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .. import pages
from ..engine import EngineError
from . import tz
from .normalize import area_match, category_for, fold, iso_utc, slugify, title_key
from .store import same_event

KV_SOURCE = "KronVenue"


def _parse(iso: str) -> datetime:
    dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Catalog:
    def __init__(self, engine, store):
        self.engine, self.store = engine, store

    # ------------------------------------------------------------------ KronVenue's own events
    def kv_items(self, start: datetime, end: datetime | None) -> list[dict]:
        out, venues = [], {}
        for ev in self.engine.list_public_events():
            if ev.get("visibility") != "public" or ev.get("status") != "published":
                continue
            try:
                starts = _parse(ev["starts_at"])
            except (KeyError, ValueError):
                continue
            if starts < start or (end is not None and starts >= end):
                continue
            vid = ev.get("venue_id")
            if vid not in venues:
                try:
                    venues[vid] = self.engine.get_venue(vid)
                except EngineError:
                    venues[vid] = None
            v = venues[vid]
            if not v or not area_match(" ".join(x for x in (v.get("city") or "", v.get("address") or "") if x)):
                continue  # the directory is Brașov only
            name = v.get("name") or ""
            free = not ev.get("price_bani")
            out.append({
                "kind": "kv", "id": ev["id"], "title": ev["title"], "title_key": title_key(ev["title"]),
                "starts_at": iso_utc(starts), "all_day": 0, "local_date": tz.local_date(starts).isoformat(),
                "venue": name or None, "venue_key": fold(name)[:80], "venue_slug": slugify(name) if name else None,
                "address": v.get("address"), "city": v.get("city") or "Brașov",
                "category": category_for(None, ev["title"], None), "is_free": free,
                "price_bani": ev.get("price_bani") or 0, "remaining": ev.get("remaining", 0),
                "url": f"/e/{ev['id']}", "source": KV_SOURCE, "sources": [KV_SOURCE], "source_homepage": None,
                "published_at": ev.get("published_at"),
            })
        return out

    # ------------------------------------------------------------------ directory events
    def ext_items(self, start: datetime, end: datetime | None, venue_slug: str | None = None) -> list[dict]:
        out = []
        for r in self.store.events_between(iso_utc(start), iso_utc(end) if end else None, venue_slug=venue_slug):
            best = r["links"][0]
            out.append({
                "kind": "ext", "id": r["id"], "title": r["title"], "title_key": r["title_key"],
                "starts_at": r["starts_at"], "all_day": r["all_day"], "local_date": r["local_date"],
                "venue": r["venue_name"], "venue_key": r["venue_key"], "venue_slug": r["venue_slug"],
                "address": r["address"], "city": r["city"], "category": r["category"],
                "is_free": None if r["is_free"] is None else bool(r["is_free"]), "price_text": r["price_text"],
                "url": r["url"], "source": best["source_name"], "sources": r["sources"],
                "source_homepage": best["source_homepage"],
            })
        return out

    def items(self, start: datetime, end: datetime | None, *, venue_slug: str | None = None) -> list[dict]:
        kv = self.kv_items(start, end)
        if venue_slug:
            kv = [x for x in kv if x["venue_slug"] == venue_slug]
        ext = [x for x in self.ext_items(start, end, venue_slug)
               if not any(same_event(k, x) for k in kv if k["local_date"] == x["local_date"])]
        return kv + ext


def week_bounds(now: datetime) -> dict[str, tuple[datetime, datetime]]:
    """The time windows of the filters, in Bucharest days: today, this weekend (Friday to Sunday; the coming one from
    Monday to Thursday), this week (today to Sunday), all (60 days)."""
    today = tz.local_date(now)
    tomorrow = tz.day_start_utc(today + timedelta(days=1))
    wd = today.weekday()  # Monday 0
    friday = today + timedelta(days=(4 - wd) if wd <= 4 else -(wd - 4))
    monday_after = friday + timedelta(days=3)
    sunday_end = tz.day_start_utc(today + timedelta(days=7 - wd))
    return {
        "today": (now, tomorrow),
        "weekend": (max(now, tz.day_start_utc(friday)), tz.day_start_utc(monday_after)),
        "week": (now, sunday_end),
        "all": (now, now + timedelta(days=60)),
    }


def when_text(item: dict, lang: str) -> str:
    """'Vin 27 noiembrie, 19:00' (Bucharest time); the date alone for an all-day entry."""
    loc = tz.to_local(_parse(item["starts_at"]))
    months = pages.MONTHS.get(lang, pages.MONTHS["ro"])
    day = pages.tr(lang, f"ui.wd_{loc.weekday()}")
    base = f"{day} {loc.day} {months[loc.month - 1]} {loc.year}"
    return base if item.get("all_day") else f"{base}, {loc:%H:%M}"
