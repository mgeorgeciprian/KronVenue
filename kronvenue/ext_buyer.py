"""Buyer details extension: the venue-only attendee list.

Loaded by `kronvenue.api.App` (see `App.EXTENSIONS`).

  GET /api/events/{id}/attendees   X-Venue-Key of the venue that owns the event
      -> {"event_id", "attendees": [{"name", "email", "phone", "qty", "status"}], "more": bool}
      query: status=paid|pending|refund_due|refunded, limit (1-1000, default 500), offset

PERSONAL DATA (GDPR): names, email addresses and phone numbers of buyers. This is the only place that returns them.
They are never in a public answer, the dashboard, an order view, a ticket page or an email; an event of another venue
is 'not found' (identical to an unknown id); the call is rate limited per venue; order ids are not included (an order
id opens the tickets). Door (POS) sales have no buyer and are left out. Nothing here logs the data.
"""
from __future__ import annotations

import re

from .api import ApiError, RateLimiter, json_response

try:
    from .ext_pos import BUYER_DOMAIN
except ImportError:  # pragma: no cover - the point-of-sale module is optional
    BUYER_DOMAIN = "pos.kronvenue.invalid"

PAGE_DEFAULT, PAGE_MAX = 500, 1000
CALLS = (30, 600)   # per venue: 30 calls in 10 minutes is plenty for a person, too slow for a scraper


class Buyers:
    def __init__(self, app):
        self.app = app
        app.rl.setdefault("attendees", RateLimiter(*CALLS))

    def _number(self, req, name: str, default: int) -> int:
        raw = req.query.get(name)
        if raw is None:
            return default
        if not re.fullmatch(r"[0-9]{1,9}", raw):
            raise ApiError(400, "bad_input", "api.bad_input")
        return int(raw)

    def attendees(self, req, event_id):
        app = self.app
        vid = app.venue_id(req)                       # 401 without a key or with a wrong one (rate limited by IP)
        app.rl["attendees"].check(vid)
        app.rl["attendees"].add(vid)
        limit = self._number(req, "limit", PAGE_DEFAULT)
        if not 1 <= limit <= PAGE_MAX:
            raise ApiError(400, "bad_input", "api.bad_input")
        res = app.engine.list_attendees(vid, event_id, status=req.query.get("status") or None, limit=limit,
                                        offset=self._number(req, "offset", 0), skip_email_suffix="@" + BUYER_DOMAIN)
        resp = json_response(res)
        resp.set("Cache-Control", "no-store")
        resp.set("X-Robots-Tag", "noindex, nofollow")
        return resp


def routes(app):
    b = Buyers(app)
    return [("GET", r"/api/events/([A-Za-z0-9-]{1,64})/attendees", b.attendees)]
