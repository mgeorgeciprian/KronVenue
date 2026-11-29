"""The venue's own monthly export, for its accountant (kronvenue/accounting.py has the rules and the format).

    GET /api/venues/me/export/tickets.csv?month=YYYY-MM   venue key: its ticket sales (online and at the door) paid in
                                                           the month and its refunds made in the month (negative)
    GET /api/venues/me/export/items.csv?month=YYYY-MM     venue key: merch and concessions sold at the door

Romanian calendar month; no month = the current one; a future month is refused. Never buyer data. Rate limited per venue.
The Dashboard card ("Export pentru contabilitate", exportdash.js) downloads them with the venue key in a header.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from datetime import datetime, timezone

from . import accounting, db
from .api import ApiError, RateLimiter, Response
from .directory import tz

MONTH_RE = re.compile(r"(20[2-9][0-9])-(0[1-9]|1[0-2])")
CALLS = (30, 600)        # per venue


class Export:
    def __init__(self, app):
        self.app = app
        self._local = threading.local()
        app.rl.setdefault("venue_export", RateLimiter(*CALLS))

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = db.connect(self.app.engine.db_path)
            self._local.conn = c
        return c

    def month(self, req) -> tuple[int, int]:
        for k in req.query:
            if k not in ("month", "lang"):
                raise ApiError(400, "bad_input", "export.e_month")
        now = tz.to_local(datetime.fromtimestamp(self.app.engine.clock(), tz=timezone.utc))
        raw = req.query.get("month")
        if not raw:
            return now.year, now.month
        m = MONTH_RE.fullmatch(raw)
        if not m or (int(m.group(1)), int(m.group(2))) > (now.year, now.month):
            raise ApiError(400, "bad_input", "export.e_month")
        return int(m.group(1)), int(m.group(2))

    def get(self, req, kind):
        vid = self.app.venue_id(req)
        self.app.rl["venue_export"].check(vid)
        self.app.rl["venue_export"].add(vid)
        year, month = self.month(req)
        tag = f"{year:04d}-{month:02d}"
        if kind == "tickets":
            body = accounting.lines_csv(self.conn(), self.app.engine.order_ref, year, month, venue_id=vid)
            name = f"bilete-{tag}.csv"
        else:
            body = accounting.items_csv(self.conn(), year, month, vid)
            name = f"articole-usa-{tag}.csv"
        resp = Response(200, body, "text/csv; charset=utf-8", [("Content-Disposition", f'attachment; filename="{name}"')])
        resp.set("Cache-Control", "no-store")
        resp.set("X-Robots-Tag", "noindex, nofollow")
        return resp


def routes(app):
    e = Export(app)
    return [("GET", r"/api/venues/me/export/(tickets|items)\.csv", e.get)]
