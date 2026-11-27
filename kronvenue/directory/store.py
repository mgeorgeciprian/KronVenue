"""Storage of the directory (SQLite, the same file as the engine; statements portable to PostgreSQL).

Tables (created lazily by `Store`; the module never touches the engine's tables)
  directory_sources      the registry: who we may read, how, how often, and the last result
  directory_events       one row per real-world event (facts only), deduplicated across sources
  directory_event_links  which source reported which event, with the ORIGINAL event URL (attribution); a link that
                         a source stops listing gets `gone_at`; an event with no live link left gets `removed_at`
  directory_venues       venue pages (name, address) built from the events
  directory_http_cache   ETag / Last-Modified per fetched URL (conditional requests)
  directory_articles     guide articles: always created as 'draft'; only an editor publishes one
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from urllib.parse import urlsplit

from .. import db
from .normalize import CATEGORIES, fold, iso_utc, slugify

SCHEMA = """
CREATE TABLE IF NOT EXISTS directory_sources (
  id                   INTEGER PRIMARY KEY AUTOINCREMENT,
  name                 TEXT NOT NULL UNIQUE,
  kind                 TEXT NOT NULL CHECK (kind IN ('institution','venue','restaurant','aggregator')),
  homepage             TEXT NOT NULL,
  events_url           TEXT,
  method               TEXT NOT NULL CHECK (method IN ('jsonld','microdata','ical','rss','adapter')),
  adapter              TEXT,
  enabled              INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
  robots_allowed       INTEGER NOT NULL DEFAULT 0 CHECK (robots_allowed IN (0, 1)),
  terms_note           TEXT,
  verdict              TEXT,
  default_city         TEXT,
  default_category     TEXT,
  venue_name           TEXT,
  venue_address        TEXT,
  crawl_interval_hours INTEGER NOT NULL DEFAULT 24 CHECK (crawl_interval_hours BETWEEN 1 AND 720),
  last_run             TEXT,
  last_status          TEXT,
  created_at           TEXT NOT NULL,
  CHECK (enabled = 0 OR robots_allowed = 1),
  CHECK (enabled = 0 OR events_url IS NOT NULL),
  CHECK (kind <> 'aggregator' OR enabled = 0 OR terms_note LIKE 'AGREEMENT:%')
);

CREATE TABLE IF NOT EXISTS directory_events (
  id            TEXT PRIMARY KEY,
  title         TEXT NOT NULL,
  title_key     TEXT NOT NULL,
  starts_at     TEXT NOT NULL,
  local_date    TEXT NOT NULL,
  all_day       INTEGER NOT NULL DEFAULT 0 CHECK (all_day IN (0, 1)),
  ends_at       TEXT,
  venue_name    TEXT,
  venue_key     TEXT NOT NULL DEFAULT '',
  venue_slug    TEXT,
  address       TEXT,
  city          TEXT NOT NULL,
  category      TEXT NOT NULL,
  price_text    TEXT,
  is_free       INTEGER CHECK (is_free IN (0, 1)),
  origin_source INTEGER REFERENCES directory_sources(id),
  first_seen    TEXT NOT NULL,
  last_seen     TEXT NOT NULL,
  removed_at    TEXT
);
CREATE INDEX IF NOT EXISTS directory_events_date ON directory_events (local_date);
CREATE INDEX IF NOT EXISTS directory_events_venue ON directory_events (venue_slug);

CREATE TABLE IF NOT EXISTS directory_event_links (
  event_id   TEXT NOT NULL REFERENCES directory_events(id) ON DELETE CASCADE,
  source_id  INTEGER NOT NULL REFERENCES directory_sources(id),
  ext_key    TEXT NOT NULL,
  url        TEXT NOT NULL,
  first_seen TEXT NOT NULL,
  last_seen  TEXT NOT NULL,
  gone_at    TEXT,
  PRIMARY KEY (source_id, ext_key)
);
CREATE INDEX IF NOT EXISTS directory_event_links_event ON directory_event_links (event_id);

CREATE TABLE IF NOT EXISTS directory_venues (
  slug       TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  address    TEXT,
  city       TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS directory_http_cache (
  url           TEXT PRIMARY KEY,
  etag          TEXT,
  last_modified TEXT,
  checked_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS directory_articles (
  id           TEXT PRIMARY KEY,
  slug         TEXT NOT NULL UNIQUE,
  template     TEXT NOT NULL,
  period_key   TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published','rejected')),
  title_ro     TEXT NOT NULL,
  title_en     TEXT NOT NULL,
  intro_ro     TEXT NOT NULL,
  intro_en     TEXT NOT NULL,
  summary_ro   TEXT,
  summary_en   TEXT,
  intro_source TEXT NOT NULL DEFAULT 'template' CHECK (intro_source IN ('template','ai')),
  items_json   TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL,
  approved_by  TEXT,
  published_at TEXT,
  UNIQUE (template, period_key),
  CHECK (status <> 'published' OR (published_at IS NOT NULL AND approved_by IS NOT NULL))
);
"""

KIND_PRIORITY = {"venue": 0, "institution": 0, "restaurant": 0, "aggregator": 1}


def _ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def _contained(a: str, b: str) -> bool:
    """Every word of the shorter key appears in the longer one (and the shorter one is not trivially short)."""
    ta, tb = a.split(), b.split()
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return bool(short) and len("".join(short)) >= 5 and set(short) <= set(long_)


def title_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    return max(_ratio(a, b), 0.9 if _contained(a, b) else 0.0)


def venue_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 1.0  # one source does not name the venue: the title and the time decide
    if a == b:
        return 1.0
    return max(_ratio(a, b), 0.9 if _contained(a, b) else 0.0)


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def same_event(row: dict, rec: dict) -> bool:
    """Fuzzy match of a stored event and a new record: same Bucharest day, starts within 3 hours (unless one is an
    all-day entry), similar title, compatible venue."""
    if row["local_date"] != rec["local_date"]:
        return False
    gap = None
    if not row["all_day"] and not rec["all_day"]:
        gap = abs(_dt(row["starts_at"]) - _dt(rec["starts_at"]))
        if gap > timedelta(hours=3):
            return False
    t = title_similarity(row["title_key"], rec["title_key"])
    v = venue_similarity(row["venue_key"], rec["venue_key"])
    if t >= 0.85 and v >= 0.5:
        return True
    return t >= 0.6 and v >= 0.8 and gap is not None and gap <= timedelta(minutes=15)


class Store:
    def __init__(self, db_path: str, clock=time.time):
        self.db_path, self.clock = db_path, clock
        self._ready = False
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ plumbing
    def now_iso(self) -> str:
        return iso_utc(datetime.fromtimestamp(self.clock(), tz=timezone.utc))

    def _connect(self) -> sqlite3.Connection:
        if not self._ready:
            with self._lock:
                if not self._ready:
                    conn = db.connect(self.db_path)
                    try:
                        conn.executescript(SCHEMA)
                    finally:
                        conn.close()
                    self._ready = True
        return db.connect(self.db_path)

    @contextlib.contextmanager
    def read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    # ------------------------------------------------------------------ sources
    SOURCE_FIELDS = ("name", "kind", "homepage", "events_url", "method", "adapter", "enabled", "robots_allowed",
                     "terms_note", "verdict", "default_city", "default_category", "venue_name", "venue_address",
                     "crawl_interval_hours")

    def seed(self, sources) -> int:
        """Insert the sources that are not registered yet (by name). Existing rows are never overwritten: an editor's
        change (disabled after a takedown request, for example) survives every deploy."""
        added = 0
        with self.tx() as c:
            for s in sources:
                if c.execute("SELECT 1 FROM directory_sources WHERE name = ?", (s["name"],)).fetchone():
                    continue
                vals = [s.get(k) for k in self.SOURCE_FIELDS]
                vals[self.SOURCE_FIELDS.index("enabled")] = 1 if s.get("enabled") else 0
                vals[self.SOURCE_FIELDS.index("robots_allowed")] = 1 if s.get("robots_allowed") else 0
                vals[self.SOURCE_FIELDS.index("crawl_interval_hours")] = int(s.get("crawl_interval_hours") or 24)
                c.execute("INSERT INTO directory_sources (" + ", ".join(self.SOURCE_FIELDS) + ", created_at) VALUES ("
                          + ", ".join("?" for _ in self.SOURCE_FIELDS) + ", ?)", (*vals, self.now_iso()))
                added += 1
        return added

    def sources(self) -> list[dict]:
        with self.read() as c:
            return [dict(r) for r in c.execute("SELECT * FROM directory_sources ORDER BY kind, name")]

    def source(self, name_or_id) -> dict | None:
        with self.read() as c:
            if isinstance(name_or_id, int):
                r = c.execute("SELECT * FROM directory_sources WHERE id = ?", (name_or_id,)).fetchone()
            else:
                r = c.execute("SELECT * FROM directory_sources WHERE name = ?", (str(name_or_id),)).fetchone()
            return dict(r) if r else None

    def due(self, now: datetime) -> list[dict]:
        out = []
        for s in self.sources():
            if not s["enabled"] or not s["robots_allowed"] or not s["events_url"]:
                continue
            if s["last_run"]:
                last = _dt(s["last_run"])
                if now - last < timedelta(hours=s["crawl_interval_hours"]) - timedelta(minutes=5):
                    continue
            out.append(s)
        return out

    def finish_run(self, source_id: int, status: str, *, disable: bool = False, robots_allowed: bool | None = None) -> None:
        with self.tx() as c:
            c.execute("UPDATE directory_sources SET last_run = ?, last_status = ? WHERE id = ?",
                      (self.now_iso(), status[:300], source_id))
            if disable:
                c.execute("UPDATE directory_sources SET enabled = 0 WHERE id = ?", (source_id,))
            if robots_allowed is False:
                c.execute("UPDATE directory_sources SET enabled = 0, robots_allowed = 0 WHERE id = ?", (source_id,))

    def set_enabled(self, name: str, enabled: bool) -> bool:
        with self.tx() as c:
            return c.execute("UPDATE directory_sources SET enabled = ? WHERE name = ?",
                             (1 if enabled else 0, name)).rowcount == 1

    def takedown(self, name: str) -> int:
        """A site asked us to stop: the source is disabled and everything only it reported is deleted (its links and
        the events no other source reports). Returns the number of deleted events."""
        with self.tx() as c:
            row = c.execute("SELECT id, homepage FROM directory_sources WHERE name = ?", (name,)).fetchone()
            if row is None:
                return 0
            sid, host = row["id"], (urlsplit(row["homepage"]).hostname or "").lower()
            c.execute("UPDATE directory_sources SET enabled = 0, last_status = ? WHERE id = ?", ("takedown", sid))
            ids = [r[0] for r in c.execute("SELECT DISTINCT event_id FROM directory_event_links WHERE source_id = ?", (sid,))]
            c.execute("DELETE FROM directory_event_links WHERE source_id = ?", (sid,))
            gone = 0
            for eid in ids:
                if not c.execute("SELECT 1 FROM directory_event_links WHERE event_id = ?", (eid,)).fetchone():
                    gone += c.execute("DELETE FROM directory_events WHERE id = ?", (eid,)).rowcount
                else:
                    c.execute("UPDATE directory_events SET origin_source = NULL WHERE id = ? AND origin_source = ?", (eid, sid))
            if host:
                c.execute("DELETE FROM directory_http_cache WHERE url LIKE ? OR url LIKE ?",
                          (f"http://{host}/%", f"https://{host}/%"))
            return gone

    # ------------------------------------------------------------------ HTTP cache (the Fetcher's `cache`)
    def get(self, url: str):
        with self.read() as c:
            r = c.execute("SELECT etag, last_modified FROM directory_http_cache WHERE url = ?", (url,)).fetchone()
            return (r["etag"], r["last_modified"]) if r else None

    def put(self, url: str, etag, last_modified) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO directory_http_cache (url, etag, last_modified, checked_at) VALUES (?, ?, ?, ?) "
                      "ON CONFLICT (url) DO UPDATE SET etag = excluded.etag, last_modified = excluded.last_modified, "
                      "checked_at = excluded.checked_at", (url, etag, last_modified, self.now_iso()))

    def forget(self, url: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM directory_http_cache WHERE url = ?", (url,))

    # ------------------------------------------------------------------ events
    def upsert_event(self, source: dict, rec: dict, seen_at: str) -> tuple[str, str]:
        """Store one normalised record from `source`. Returns (outcome, event id); outcome is 'seen' (the same
        source already reported it), 'merged' (another source reported the same event) or 'new'."""
        with self.tx() as c:
            link = c.execute("SELECT * FROM directory_event_links WHERE source_id = ? AND ext_key = ?",
                             (source["id"], rec["ext_key"])).fetchone()
            if link is not None:
                eid = link["event_id"]
                c.execute("UPDATE directory_event_links SET last_seen = ?, url = ?, gone_at = NULL "
                          "WHERE source_id = ? AND ext_key = ?", (seen_at, rec["url"], source["id"], rec["ext_key"]))
                self._refresh(c, eid, source, rec, seen_at)
                return "seen", eid
            # Another source's report of the same event (never one of this source's own: a theatre that lists two
            # shows of the same play on one day lists two events). The closest in time wins.
            match, best = None, None
            for row in c.execute("SELECT * FROM directory_events e WHERE local_date = ? AND NOT EXISTS (SELECT 1 FROM "
                                 "directory_event_links l WHERE l.event_id = e.id AND l.source_id = ?)",
                                 (rec["local_date"], source["id"])):
                row = dict(row)
                if same_event(row, rec):
                    gap = abs((_dt(row["starts_at"]) - _dt(rec["starts_at"])).total_seconds())
                    score = (gap, -title_similarity(row["title_key"], rec["title_key"]))
                    if best is None or score < best:
                        match, best = row, score
            if match is not None:
                eid = match["id"]
                outcome = "seen" if match["origin_source"] == source["id"] else "merged"
                self._refresh(c, eid, source, rec, seen_at)
            else:
                eid, outcome = str(uuid.uuid4()), "new"
                c.execute(
                    "INSERT INTO directory_events (id, title, title_key, starts_at, local_date, all_day, ends_at, "
                    "venue_name, venue_key, venue_slug, address, city, category, price_text, is_free, origin_source, "
                    "first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (eid, rec["title"], rec["title_key"], rec["starts_at"], rec["local_date"], rec["all_day"],
                     rec["ends_at"], rec["venue_name"], rec["venue_key"],
                     slugify(rec["venue_name"]) if rec["venue_name"] else None, rec["address"], rec["city"],
                     rec["category"] if rec["category"] in CATEGORIES else "altele", rec["price_text"], rec["is_free"],
                     source["id"], seen_at, seen_at))
            c.execute("INSERT INTO directory_event_links (event_id, source_id, ext_key, url, first_seen, last_seen) "
                      "VALUES (?, ?, ?, ?, ?, ?)", (eid, source["id"], rec["ext_key"], rec["url"], seen_at, seen_at))
            if rec["venue_name"]:
                self._venue(c, rec, seen_at)
            return outcome, eid

    def _refresh(self, c, eid: str, source: dict, rec: dict, seen_at: str) -> None:
        """Seen again: alive. The source that first reported the event may correct its time and title; any source may
        fill a fact that is still missing (address, end, price)."""
        row = dict(c.execute("SELECT * FROM directory_events WHERE id = ?", (eid,)).fetchone())
        sets = {"last_seen": seen_at, "removed_at": None}
        if row["origin_source"] == source["id"]:
            for k in ("title", "title_key", "starts_at", "local_date", "all_day", "category"):
                if rec.get(k) is not None and rec[k] != row[k]:
                    sets[k] = rec[k]
        for k in ("ends_at", "address", "price_text", "is_free", "venue_name"):
            if row[k] is None and rec.get(k) is not None:
                sets[k] = rec[k]
        if "venue_name" in sets:
            sets["venue_key"], sets["venue_slug"] = rec["venue_key"], slugify(rec["venue_name"])
        c.execute("UPDATE directory_events SET " + ", ".join(f"{k} = ?" for k in sets) + " WHERE id = ?",
                  (*sets.values(), eid))

    def _venue(self, c, rec: dict, seen_at: str) -> None:
        slug = slugify(rec["venue_name"])
        c.execute("INSERT INTO directory_venues (slug, name, address, city, updated_at) VALUES (?, ?, ?, ?, ?) "
                  "ON CONFLICT (slug) DO UPDATE SET address = COALESCE(directory_venues.address, excluded.address), "
                  "updated_at = excluded.updated_at", (slug, rec["venue_name"], rec["address"], rec["city"], seen_at))

    def touch_source(self, source_id: int, seen_at: str) -> int:
        """A 304 Not Modified: everything the source listed last time is still listed."""
        with self.tx() as c:
            n = c.execute("UPDATE directory_event_links SET last_seen = ? WHERE source_id = ? AND gone_at IS NULL",
                          (seen_at, source_id)).rowcount
            c.execute("UPDATE directory_events SET last_seen = ? WHERE id IN (SELECT event_id FROM directory_event_links "
                      "WHERE source_id = ? AND gone_at IS NULL)", (seen_at, source_id))
            return n

    def sweep(self, source_id: int, run_started: str, now: str) -> int:
        """After a COMPLETE run of a source: its upcoming events it no longer lists lose their link, and an upcoming
        event with no live link left is marked removed. Past events are history, not removals."""
        with self.tx() as c:
            c.execute("UPDATE directory_event_links SET gone_at = ? WHERE source_id = ? AND gone_at IS NULL AND last_seen < ? "
                      "AND event_id IN (SELECT id FROM directory_events WHERE starts_at > ?)",
                      (now, source_id, run_started, now))
            return c.execute(
                "UPDATE directory_events SET removed_at = ? WHERE removed_at IS NULL AND starts_at > ? AND NOT EXISTS "
                "(SELECT 1 FROM directory_event_links l WHERE l.event_id = directory_events.id AND l.gone_at IS NULL)",
                (now, now)).rowcount

    def events_between(self, start_iso: str, end_iso: str | None = None, *, venue_slug: str | None = None,
                       limit: int = 400) -> list[dict]:
        """Live (not removed) events starting in [start, end), each with its best link and every source name."""
        sql = "SELECT * FROM directory_events WHERE removed_at IS NULL AND starts_at >= ?"
        params: list = [start_iso]
        if end_iso:
            sql += " AND starts_at < ?"
            params.append(end_iso)
        if venue_slug:
            sql += " AND venue_slug = ?"
            params.append(venue_slug)
        sql += " ORDER BY starts_at, title LIMIT ?"
        params.append(int(limit))
        with self.read() as c:
            rows = [dict(r) for r in c.execute(sql, params)]
            for r in rows:
                links = [dict(x) for x in c.execute(
                    "SELECT l.url, l.gone_at, s.name AS source_name, s.kind AS source_kind, s.homepage AS source_homepage "
                    "FROM directory_event_links l JOIN directory_sources s ON s.id = l.source_id WHERE l.event_id = ?",
                    (r["id"],))]
                links.sort(key=lambda x: (x["gone_at"] is not None, KIND_PRIORITY.get(x["source_kind"], 2), x["source_name"]))
                r["links"] = links
                r["url"] = links[0]["url"] if links else None
                r["sources"] = sorted({x["source_name"] for x in links if x["gone_at"] is None} or {x["source_name"] for x in links})
        return [r for r in rows if r["url"]]

    def venue(self, slug: str) -> dict | None:
        with self.read() as c:
            r = c.execute("SELECT * FROM directory_venues WHERE slug = ?", (slug,)).fetchone()
            return dict(r) if r else None

    def venues(self) -> list[dict]:
        with self.read() as c:
            return [dict(r) for r in c.execute("SELECT * FROM directory_venues ORDER BY name")]

    # ------------------------------------------------------------------ articles
    def save_draft(self, art: dict) -> tuple[str, str | None]:
        """Create or refresh the draft of (template, period). A published or rejected article is never touched by
        the generator: ('kept', id). Returns ('created' | 'updated' | 'kept', id)."""
        now = self.now_iso()
        with self.tx() as c:
            row = c.execute("SELECT id, status, slug FROM directory_articles WHERE template = ? AND period_key = ?",
                            (art["template"], art["period_key"])).fetchone()
            vals = (art["title_ro"], art["title_en"], art["intro_ro"], art["intro_en"], art.get("summary_ro"),
                    art.get("summary_en"), art.get("intro_source", "template"),
                    json.dumps(art["items"], ensure_ascii=False, separators=(",", ":")))
            if row is not None:
                if row["status"] != "draft":
                    return "kept", row["id"]
                c.execute("UPDATE directory_articles SET title_ro = ?, title_en = ?, intro_ro = ?, intro_en = ?, "
                          "summary_ro = ?, summary_en = ?, intro_source = ?, items_json = ?, updated_at = ? WHERE id = ?",
                          (*vals, now, row["id"]))
                return "updated", row["id"]
            slug = art["slug"]
            n = 2
            while c.execute("SELECT 1 FROM directory_articles WHERE slug = ?", (slug,)).fetchone():
                slug = f"{art['slug']}-{n}"
                n += 1
            aid = str(uuid.uuid4())
            c.execute("INSERT INTO directory_articles (id, slug, template, period_key, status, title_ro, title_en, "
                      "intro_ro, intro_en, summary_ro, summary_en, intro_source, items_json, created_at, updated_at) "
                      "VALUES (?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (aid, slug, art["template"], art["period_key"], *vals, now, now))
            return "created", aid

    @staticmethod
    def _article(row) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        try:
            d["items"] = json.loads(d.pop("items_json"))
        except ValueError:
            d["items"] = []
        return d

    def articles(self, status: str | None = None) -> list[dict]:
        with self.read() as c:
            if status:
                rows = c.execute("SELECT * FROM directory_articles WHERE status = ? ORDER BY created_at DESC", (status,))
            else:
                rows = c.execute("SELECT * FROM directory_articles ORDER BY (status = 'draft') DESC, created_at DESC")
            return [self._article(r) for r in rows]

    def article(self, *, id: str | None = None, slug: str | None = None) -> dict | None:
        with self.read() as c:
            if id is not None:
                return self._article(c.execute("SELECT * FROM directory_articles WHERE id = ?", (id,)).fetchone())
            return self._article(c.execute("SELECT * FROM directory_articles WHERE slug = ?", (slug,)).fetchone())

    def set_article_status(self, article_id: str, status: str, editor: str = "") -> bool:
        """'published' (an editor approved it), 'draft' (unpublished) or 'rejected'."""
        if status not in ("published", "draft", "rejected"):
            raise ValueError(status)
        now = self.now_iso()
        with self.tx() as c:
            if status == "published":
                cur = c.execute("UPDATE directory_articles SET status = 'published', approved_by = ?, "
                                "published_at = COALESCE(published_at, ?), updated_at = ? WHERE id = ? AND status <> 'published'",
                                ((editor or "editor")[:80], now, now, article_id))
            else:
                cur = c.execute("UPDATE directory_articles SET status = ?, updated_at = ? WHERE id = ?",
                                (status, now, article_id))
            return cur.rowcount == 1
