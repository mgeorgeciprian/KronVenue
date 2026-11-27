"""One crawl run: every due, enabled source once (or one named source), one events page each.

A run never overlaps another (RunLock), never exceeds the page budget, and writes nothing in --dry-run. A refusal by
a site (robots.txt, login, paywall, 403/429/503, a challenge page) is recorded and respected: robots.txt refusal
clears `robots_allowed`, an anti-bot or login wall disables the source until a person looks at it.
"""
from __future__ import annotations

import os
import secrets
import time
from datetime import datetime, timedelta, timezone

from . import parsers, tz
from .fetcher import Budget, Fetcher, FetchError
from .normalize import iso_utc, normalise, same_site

DISABLE_ON = ("antibot", "blocked", "needs_login", "paywall", "crawl_delay")
PAST_GRACE = timedelta(hours=6)       # an event that started more than this ago is not stored
FUTURE_LIMIT = timedelta(days=400)    # nor one more than this far ahead (a typo in a year)


class RunLock:
    """A lock file so two crawls (cron overlap, a manual run) never run at once. A lock older than `stale_after`
    seconds is from a crashed run and is replaced."""

    def __init__(self, path: str, stale_after: float = 3 * 3600, clock=time.time):
        self.path, self.stale_after, self.clock = path, stale_after, clock
        self.token = secrets.token_hex(8)
        self.held = False

    def acquire(self) -> bool:
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    with open(self.path, encoding="utf-8") as f:
                        parts = f.read(200).split()
                    started = float(parts[1]) if len(parts) > 1 else os.path.getmtime(self.path)
                except (OSError, ValueError):
                    started = self.clock()
                if self.clock() - started > self.stale_after:
                    try:
                        os.remove(self.path)
                    except OSError:
                        return False
                    continue
                return False
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(f"{self.token} {self.clock():.0f} pid={os.getpid()}\n")
            self.held = True
            return True
        return False

    def release(self) -> None:
        if not self.held:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                mine = f.read(200).split()[:1] == [self.token]
            if mine:
                os.remove(self.path)
        except OSError:
            pass
        self.held = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


class Crawler:
    def __init__(self, store, base_url: str, *, transport=None, limiter=None, max_pages: int = 20, clock=time.time,
                 dry_run: bool = False):
        self.store, self.clock, self.dry_run = store, clock, dry_run
        self.fetcher = Fetcher(base_url, transport=transport, limiter=limiter, budget=Budget(max_pages),
                               cache=None if dry_run else store)

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc)

    def run(self, only: str | None = None) -> list[dict]:
        if only:
            s = self.store.source(only)
            if s is None:
                return [{"source": only, "status": "unknown_source"}]
            if not (s["enabled"] and s["robots_allowed"] and s["events_url"]):
                return [{"source": only, "status": "disabled"}]
            sources = [s]
        else:
            sources = self.store.due(self.now())
        return [self.run_source(s) for s in sources]

    def run_source(self, s: dict) -> dict:
        res = {"source": s["name"], "status": "", "found": 0, "kept": 0, "new": 0, "merged": 0, "removed": 0,
               "skipped": {}}
        started = self.store.now_iso()
        try:
            resp = self.fetcher.fetch(s["events_url"], conditional=not self.dry_run)
        except FetchError as e:
            res["status"] = e.code
            if not self.dry_run and e.code != "budget":  # out of budget: still due, tried next run
                self.store.finish_run(s["id"], e.code, disable=e.code in DISABLE_ON,
                                      robots_allowed=False if e.code == "robots_disallow" else None)
            return res
        if resp.not_modified:
            res["status"] = "not_modified"
            if not self.dry_run:
                self.store.touch_source(s["id"], started)
                self.store.finish_run(s["id"], "ok: not modified")
            return res
        if not same_site(resp.url, s["homepage"]):
            res["status"] = "offsite_redirect"
            if not self.dry_run:
                self.store.finish_run(s["id"], "offsite_redirect")
            return res
        now = self.now()
        today = tz.local_date(now)
        raws = parsers.parse(s["method"], s["adapter"], resp.text(), today)
        res["found"] = len(raws)
        recs = []
        for raw in raws:
            rec, why = normalise(raw, s, resp.url)
            if rec is not None:
                start = datetime.fromisoformat(rec["starts_at"].replace("Z", "+00:00"))
                end = datetime.fromisoformat(rec["ends_at"].replace("Z", "+00:00")) if rec["ends_at"] else None
                if (end or start) < now - PAST_GRACE:
                    rec, why = None, "past"
                elif start > now + FUTURE_LIMIT:
                    rec, why = None, "too_far"
            if rec is None:
                res["skipped"][why] = res["skipped"].get(why, 0) + 1
                continue
            recs.append(rec)
        res["kept"] = len(recs)
        if self.dry_run:
            res["status"] = "dry_run"
            res["sample"] = [{k: r[k] for k in ("title", "starts_at", "venue_name", "category", "url")} for r in recs[:10]]
            return res
        for rec in recs:
            outcome, _eid = self.store.upsert_event(s, rec, started)
            if outcome in ("new", "merged"):
                res[outcome] += 1
        if raws or not self._had_live_links(s["id"]):
            res["removed"] = self.store.sweep(s["id"], started, iso_utc(now))
            res["status"] = "ok"
        else:
            # Nothing parsed from a page that used to list events: the layout probably changed. Removing every event
            # would be wrong, so nothing is swept and a person should look at the adapter.
            res["status"] = "empty_parse"
        self.store.finish_run(s["id"], f"{res['status']}: {res['found']} found, {res['kept']} kept, {res['new']} new, "
                                       f"{res['merged']} merged, {res['removed']} removed")
        return res

    def _had_live_links(self, source_id: int) -> bool:
        with self.store.read() as c:
            return c.execute("SELECT 1 FROM directory_event_links WHERE source_id = ? AND gone_at IS NULL LIMIT 1",
                             (source_id,)).fetchone() is not None
