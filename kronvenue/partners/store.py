"""The partner cache and the click counts (SQLite, the app's file; statements portable to PostgreSQL).

  partner_products  one row per product per provider: FACTS ONLY (docs/PARTNERS.md), the affiliate URL, when it was
                    fetched and until when it may be shown (`expires_at` from the provider's cache rule; NULL for a
                    curated link), and `hidden` (an editor's choice that a sync never overwrites)
  partner_clicks    clicks on /go/<id> per product and Bucharest calendar day: a count, nothing else (no IP, no user
                    agent, no cookie, no time of day)
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from .. import db
from ..directory import tz
from ..directory.normalize import iso_utc
from .base import CATEGORIES, Product

SCHEMA = """
CREATE TABLE IF NOT EXISTS partner_products (
  id            TEXT PRIMARY KEY,
  provider      TEXT NOT NULL,
  external_id   TEXT NOT NULL,
  source        TEXT NOT NULL DEFAULT 'api' CHECK (source IN ('api', 'manual')),
  title         TEXT NOT NULL,
  category      TEXT NOT NULL CHECK (category IN ('tour', 'daytrip', 'museum', 'attraction', 'event')),
  facts         TEXT NOT NULL DEFAULT '{}',
  price_from    INTEGER CHECK (price_from IS NULL OR price_from >= 0),
  currency      TEXT,
  rating        REAL,
  rating_count  INTEGER,
  duration_min  INTEGER,
  duration_max  INTEGER,
  location      TEXT,
  starts_at     TEXT,
  product_url   TEXT NOT NULL,
  affiliate_url TEXT NOT NULL,
  image_url     TEXT,
  fetched_at    TEXT NOT NULL,
  expires_at    TEXT,
  hidden        INTEGER NOT NULL DEFAULT 0 CHECK (hidden IN (0, 1)),
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  UNIQUE (provider, external_id),
  CHECK (price_from IS NULL OR currency IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS partner_products_show ON partner_products (hidden, category, expires_at);
CREATE TABLE IF NOT EXISTS partner_clicks (
  product_id TEXT NOT NULL REFERENCES partner_products(id) ON DELETE CASCADE,
  day        TEXT NOT NULL,
  clicks     INTEGER NOT NULL DEFAULT 0 CHECK (clicks >= 0),
  PRIMARY KEY (product_id, day)
);
"""

FIELDS = ("title", "category", "facts", "price_from", "currency", "rating", "rating_count", "duration_min",
          "duration_max", "location", "starts_at", "product_url", "affiliate_url", "image_url")


def _row(r) -> dict:
    d = dict(r)
    try:
        d["facts"] = json.loads(d.get("facts") or "{}")
    except ValueError:
        d["facts"] = {}
    return d


class PartnerStore:
    def __init__(self, db_path: str, clock=time.time):
        self.db_path, self.clock = db_path, clock
        self._ready = False
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ plumbing
    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc)

    def now_iso(self) -> str:
        return iso_utc(self.now())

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

    # ------------------------------------------------------------------ writes
    @staticmethod
    def _values(p: Product) -> tuple:
        return (p.title, p.category if p.category in CATEGORIES else "attraction",
                json.dumps(p.facts or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                p.price_from, p.currency if p.price_from is not None else None, p.rating, p.rating_count,
                p.duration_min, p.duration_max, p.location, p.starts_at, p.product_url, p.affiliate_url, p.image_url)

    def upsert(self, p: Product, *, ttl: int | None, source: str = "api") -> tuple[str, str]:
        """Insert or refresh one product. The editor's `hidden` and our `id` are never changed by a refresh.
        expires_at = now + ttl (and never after an event's start). Returns ('new' | 'updated', id)."""
        now = self.now()
        stamp = iso_utc(now)
        expires = iso_utc(now + timedelta(seconds=ttl)) if ttl else None
        if expires and p.starts_at and p.starts_at < expires:
            expires = p.starts_at
        vals = self._values(p)
        with self.tx() as c:
            row = c.execute("SELECT id FROM partner_products WHERE provider = ? AND external_id = ?",
                            (p.provider, p.external_id)).fetchone()
            if row is not None:
                c.execute("UPDATE partner_products SET " + ", ".join(f"{k} = ?" for k in FIELDS)
                          + ", source = ?, fetched_at = ?, expires_at = ?, updated_at = ? WHERE id = ?",
                          (*vals, source, stamp, expires, stamp, row["id"]))
                return "updated", row["id"]
            pid = str(uuid.uuid4())
            c.execute("INSERT INTO partner_products (id, provider, external_id, source, " + ", ".join(FIELDS)
                      + ", fetched_at, expires_at, hidden, created_at, updated_at) VALUES ("
                      + ", ".join("?" for _ in range(4 + len(FIELDS) + 5)) + ")",
                      (pid, p.provider, p.external_id, source, *vals, stamp, expires, 0, stamp, stamp))
            return "new", pid

    def expire_missing(self, provider: str, seen_external_ids, run_started: str) -> int:
        """After a COMPLETE sync of `provider`: its API products this run did not return stop being shown now."""
        seen = set(seen_external_ids)
        now = self.now_iso()
        with self.tx() as c:
            rows = c.execute("SELECT id, external_id FROM partner_products WHERE provider = ? AND source = 'api' "
                             "AND (expires_at IS NULL OR expires_at > ?) AND fetched_at < ?",
                             (provider, now, run_started)).fetchall()
            gone = [r["id"] for r in rows if r["external_id"] not in seen]
            for pid in gone:
                c.execute("UPDATE partner_products SET expires_at = ?, updated_at = ? WHERE id = ?", (now, now, pid))
            return len(gone)

    def set_hidden(self, product_id: str, hidden: bool) -> bool:
        with self.tx() as c:
            return c.execute("UPDATE partner_products SET hidden = ?, updated_at = ? WHERE id = ?",
                             (1 if hidden else 0, self.now_iso(), product_id)).rowcount == 1

    def set_affiliate_url(self, product_id: str, url: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE partner_products SET affiliate_url = ?, updated_at = ? WHERE id = ?",
                      (url, self.now_iso(), product_id))

    def count_click(self, product_id: str) -> None:
        """One more click today (Bucharest calendar day). Only a count is stored."""
        day = tz.local_date(self.now()).isoformat()
        with self.tx() as c:
            c.execute("INSERT INTO partner_clicks (product_id, day, clicks) VALUES (?, ?, 1) "
                      "ON CONFLICT (product_id, day) DO UPDATE SET clicks = partner_clicks.clicks + 1",
                      (product_id, day))

    def prune(self, *, days: int = 60) -> int:
        """Delete API products expired more than `days` ago that were never clicked (clicked ones keep their title
        for the click report)."""
        cutoff = iso_utc(self.now() - timedelta(days=days))
        with self.tx() as c:
            return c.execute("DELETE FROM partner_products WHERE source = 'api' AND expires_at IS NOT NULL "
                             "AND expires_at < ? AND NOT EXISTS (SELECT 1 FROM partner_clicks k "
                             "WHERE k.product_id = partner_products.id)", (cutoff,)).rowcount

    # ------------------------------------------------------------------ reads
    def get(self, product_id: str) -> dict | None:
        with self.read() as c:
            r = c.execute("SELECT * FROM partner_products WHERE id = ?", (product_id,)).fetchone()
            return _row(r) if r else None

    def visible(self, providers, *, category: str | None = None, limit: int = 200) -> list[dict]:
        """Products that may be shown now: not hidden, not expired, from an enabled provider, events not started."""
        names = [n for n in providers]
        if not names:
            return []
        now = self.now_iso()
        sql = ("SELECT * FROM partner_products WHERE hidden = 0 AND (expires_at IS NULL OR expires_at > ?) "
               "AND (starts_at IS NULL OR starts_at > ?) AND provider IN (" + ",".join("?" for _ in names) + ")")
        args: list = [now, now, *names]
        if category:
            sql += " AND category = ?"
            args.append(category)
        sql += " ORDER BY category, (starts_at IS NULL), starts_at, (price_from IS NULL), created_at, title LIMIT ?"
        args.append(int(limit))
        with self.read() as c:
            return [_row(r) for r in c.execute(sql, args)]

    def is_visible(self, product_id: str, providers) -> dict | None:
        row = self.get(product_id)
        if row is None or row["hidden"] or row["provider"] not in set(providers):
            return None
        now = self.now_iso()
        if (row["expires_at"] and row["expires_at"] <= now) or (row["starts_at"] and row["starts_at"] <= now):
            return None
        return row

    def all(self, provider: str | None = None) -> list[dict]:
        with self.read() as c:
            if provider:
                rows = c.execute("SELECT * FROM partner_products WHERE provider = ? ORDER BY created_at", (provider,))
            else:
                rows = c.execute("SELECT * FROM partner_products ORDER BY provider, category, title")
            return [_row(r) for r in rows]

    def clicks(self, days: int = 30) -> list[dict]:
        """[{day, product_id, title, provider, clicks}] for the last `days` Bucharest days, newest first."""
        first = (tz.local_date(self.now()) - timedelta(days=days - 1)).isoformat()
        with self.read() as c:
            return [dict(r) for r in c.execute(
                "SELECT k.day, k.product_id, k.clicks, p.title, p.provider FROM partner_clicks k "
                "JOIN partner_products p ON p.id = k.product_id WHERE k.day >= ? "
                "ORDER BY k.day DESC, k.clicks DESC, p.title", (first,))]

    def last_fetch(self) -> dict:
        with self.read() as c:
            return {r["provider"]: r["last"] for r in c.execute(
                "SELECT provider, MAX(fetched_at) AS last FROM partner_products WHERE source = 'api' GROUP BY provider")}
