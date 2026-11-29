"""Platform admin API (/api/admin/v1) and the /admin page, for the platform OWNER and the owner's own CRM.

Every API route goes through admin_auth.require_admin (Authorization: Bearer kva_..., scopes, expiry, revocation, IP
allowlist, per-IP limit on failed tokens, per-token request limit) and writes one audit row when it succeeds. Venue API
keys are never accepted here. Errors use the JSON format of the rest of the API: {"error": code, "message": text}
(plus "field" for a refused input). docs/ADMIN-API.md is the reference (curl, a generic description for a CRM,
webhook verification); the routes are not in /api/openapi.json (tests/test_apidocs.py classifies this module).

    GET    /api/admin/v1/me                       any valid token: who am I, which scopes
    GET    /api/admin/v1/venues                   venues:read   q, name, email, cui, city, plan, onboarding, page, per_page
    GET    /api/admin/v1/venues/{id}              venues:read   profile, onboarding, plan, counts, fees due this month
    POST   /api/admin/v1/venues/{id}/plan         plans:write   {plan:'brand', months:N} | {plan:'brand', until:'YYYY-MM-DD'}
                                                                Idempotency-Key header required
    DELETE /api/admin/v1/venues/{id}/plan         plans:write   back to Basic now (optional Idempotency-Key)
    GET    /api/admin/v1/plans/expiring?days=N    venues:read
    GET    /api/admin/v1/usage?month=YYYY-MM      usage:read    per venue: events, tickets, gross, fees, commission, flat fees
    GET    /api/admin/v1/payment-issues           usage:read    second payments on paid orders (status, venue, paging)
    GET    /api/admin/v1/export/invoices.csv      usage:read    ?month=YYYY-MM: per venue, the basis of KronVenue's invoice
    GET    /api/admin/v1/export/orders.csv        usage:read    ?month=YYYY-MM: every sale and refund (kronvenue/accounting.py)
    GET    /api/admin/v1/audit                    audit:read    newest first, paginated
    GET    /api/admin/v1/webhooks                 webhooks:manage
    POST   /api/admin/v1/webhooks                 webhooks:manage  {url, events?} -> the signing secret, once
    DELETE /api/admin/v1/webhooks/{id}            webhooks:manage
    GET    /admin                                 the page (token pasted once, kept in sessionStorage; admin.js)

No buyer personal data is ever returned here: counts and sums only. The owner email of a venue is returned (it is the
CRM's client). The venue events of the webhooks (venue.created, venue.activated) are queued by wrapping the three venue
routes that create a venue or complete its onboarding; nothing changes in what those routes answer.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import unicodedata
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from . import accounting, admin_auth, admin_text, db, i18n, pages, pricing, whitelabel  # noqa: F401  (admin_text: the admin.* texts)
from . import admin_webhooks as wh
from .admin_auth import IDEM_RE, Caller, iso, transaction, write_audit
from .api import ApiError, Response, json_response  # noqa: F401

log = logging.getLogger("kronvenue.admin")
L, esc, tr = pages.L, pages.esc, i18n.tr

P = "/api/admin/v1"
VID = r"([A-Za-z0-9-]{1,64})"
VID_RE = re.compile(r"[A-Za-z0-9-]{1,64}")
HID = r"([0-9a-f-]{36})"
PER_PAGE_DEFAULT, PER_PAGE_MAX, PAGE_MAX = 25, 100, 10_000
UNTIL_MAX_MONTHS = 120
NOTE_MAX = 200
MONTH_RE = re.compile(r"(20[2-9][0-9])-(0[1-9]|1[0-2])")
INT_RE = re.compile(r"[0-9]{1,6}")
COMMON_QUERY = frozenset({"lang"})
PLAN_FILTERS = ("basic", "brand", "active", "expired")
ONBOARDING = ("draft", "profile_done", "payout_linked", "active")
AUDITED = object()      # a handler that wrote its audit row inside its own transaction returns this as `details`


class BadInput(ApiError):
    """400 bad_input with the name of the refused input in "field"."""

    def __init__(self, key: str, field: str, **params):
        super().__init__(400, "bad_input", key, **params)
        self.extra = {"field": field}


def fold(value) -> str:
    """Case- and accent-insensitive form for search ('Brașov' and 'brasov' match)."""
    s = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return "".join(c for c in s if not unicodedata.combining(c))


def cui_key(value) -> str:
    s = re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
    return s[2:] if s.startswith("RO") else s


def month_bounds(year: int, month: int) -> tuple[str, str]:
    """The calendar month in UTC, like the venue dashboard (engine._month_bounds)."""
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    end = datetime(year + (month == 12), 1 if month == 12 else month + 1, 1, tzinfo=timezone.utc)
    return iso(start.timestamp()), iso(end.timestamp())


class Admin:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self.gate = admin_auth.gate(app)
        whitelabel.ensure_schema(app.engine.db_path)
        conn = db.connect(app.engine.db_path)
        try:
            wh.ensure_schema(conn)
        finally:
            conn.close()

    # ------------------------------------------------------------------ plumbing
    def conn(self) -> sqlite3.Connection:
        return self.gate.conn()

    def now(self) -> float:
        return self.engine.clock()

    def today(self) -> date:
        return whitelabel.today(self.now())

    def route(self, scope: str | None, action: str, fn):
        """An admin route: authenticate (scope), run, then audit (unless the handler audited in its transaction)."""
        def handler(req, *groups):
            who = self.gate.require(req, scope)
            resp, target, details = fn(req, who, *groups)
            if details is not AUDITED:
                self.gate.audit(who, action, target, details)
            return resp
        handler.__name__ = handler.__qualname__ = f"admin_{fn.__name__}"
        return handler

    @staticmethod
    def query(req, allowed=()) -> dict:
        for k in req.query:
            if k not in allowed and k not in COMMON_QUERY:
                raise BadInput("admin.err_query", k, name=k[:40])
        return req.query

    @staticmethod
    def int_param(q: dict, name: str, lo: int, hi: int, default: int) -> int:
        raw = q.get(name)
        if raw is None or raw == "":
            return default
        if not INT_RE.fullmatch(raw) or not lo <= int(raw) <= hi:
            raise BadInput("admin.err_query", name, name=name)
        return int(raw)

    def paging(self, q: dict) -> tuple[int, int]:
        return (self.int_param(q, "page", 1, PAGE_MAX, 1),
                self.int_param(q, "per_page", 1, PER_PAGE_MAX, PER_PAGE_DEFAULT))

    @staticmethod
    def page_of(items: list, page: int, per: int) -> dict:
        return {"page": page, "per_page": per, "total": len(items), "has_more": page * per < len(items)}

    def body(self, req, allowed: set) -> dict:
        b = req.json()
        for k in b:
            if k not in allowed:
                raise BadInput("admin.err_unknown_field", str(k)[:40], name=str(k)[:40])
        return b

    def venue_row(self, vid: str) -> sqlite3.Row:
        row = self.conn().execute("SELECT * FROM venues WHERE id = ?", (vid,)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "admin.err_venue")
        return row

    def plan(self, vid: str) -> whitelabel.PlanState:
        return whitelabel.read_plan(self.conn(), vid, self.today())

    def site_slug(self, vid: str) -> str | None:
        if not admin_auth.has_table(self.conn(), "venue_sites"):
            return None
        row = self.conn().execute("SELECT slug FROM venue_sites WHERE venue_id = ?", (vid,)).fetchone()
        return row["slug"] if row else None

    @staticmethod
    def summary(v, plan: whitelabel.PlanState) -> dict:
        return {"venue_id": v["id"], "name": v["name"], "owner_email": v["owner_email"], "city": v["city"],
                "company_tax_id": v["company_tax_id"], "onboarding": v["onboarding"], "created_at": v["created_at"],
                "plan": plan.as_json()}

    def all_venues(self) -> list[tuple[sqlite3.Row, whitelabel.PlanState]]:
        conn, on = self.conn(), self.today()
        rows = conn.execute("SELECT id, owner_email, name, city, company_tax_id, onboarding, created_at FROM venues "
                            "ORDER BY created_at DESC, id").fetchall()
        return [(r, whitelabel.read_plan(conn, r["id"], on)) for r in rows]

    # ------------------------------------------------------------------ /me
    def me(self, req, who: Caller):
        self.query(req)
        out = who.as_json()
        out["legacy_env_token"] = who.source == "env-token"
        out["email"] = None
        if who.admin_id:
            row = self.conn().execute("SELECT email FROM admin_users WHERE id = ?", (who.admin_id,)).fetchone()
            out["email"] = row["email"] if row else None
        out["brand_plan_monthly_bani"] = pricing.BRAND_PLAN_MONTHLY_BANI
        out["max_months"] = whitelabel.MAX_MONTHS
        return json_response(out), None, {}

    # ------------------------------------------------------------------ venues
    def venues(self, req, who: Caller):
        q = self.query(req, {"q", "name", "email", "cui", "city", "plan", "onboarding", "page", "per_page"})
        page, per = self.paging(q)
        for k in ("q", "name", "email", "cui", "city"):
            if len(q.get(k, "")) > 100:
                raise BadInput("admin.err_query", k, name=k)
        plan_f, ob_f = q.get("plan") or None, q.get("onboarding") or None
        if plan_f is not None and plan_f not in PLAN_FILTERS:
            raise BadInput("admin.err_query", "plan", name="plan")
        if ob_f is not None and ob_f not in ONBOARDING:
            raise BadInput("admin.err_query", "onboarding", name="onboarding")
        text = fold(q.get("q", "").strip())
        text_cui = cui_key(q.get("q", ""))
        filters = {k: fold(q.get(k, "").strip()) for k in ("name", "email", "city") if q.get(k, "").strip()}
        cui_f = cui_key(q.get("cui", "")) if q.get("cui", "").strip() else None
        hits = []
        for v, plan in self.all_venues():
            if text and not (text in fold(v["name"]) or text in fold(v["owner_email"]) or text in fold(v["city"])
                             or text == fold(v["id"]) or (text_cui.isdigit() and len(text_cui) >= 2
                                                          and text_cui in cui_key(v["company_tax_id"]))):
                continue
            if "name" in filters and filters["name"] not in fold(v["name"]):
                continue
            if "email" in filters and filters["email"] not in fold(v["owner_email"]):
                continue
            if "city" in filters and filters["city"] not in fold(v["city"]):
                continue
            if cui_f is not None and (not cui_f or cui_f not in cui_key(v["company_tax_id"])):
                continue
            if ob_f is not None and v["onboarding"] != ob_f:
                continue
            if plan_f == "basic" and plan.plan != "basic" or plan_f == "brand" and plan.plan != "brand" \
                    or plan_f == "active" and not plan.active or plan_f == "expired" and not plan.expired:
                continue
            hits.append((v, plan))
        chunk = hits[(page - 1) * per: page * per]
        out = {"venues": [self.summary(v, p) for v, p in chunk], **self.page_of(hits, page, per)}
        used = sorted(k for k in ("q", "name", "email", "cui", "city", "plan", "onboarding") if q.get(k))
        return json_response(out), None, {"filters": used, "results": len(hits), "page": page}

    def venue(self, req, who: Caller, vid: str):
        self.query(req)
        v = self.venue_row(vid)
        conn, now_s = self.conn(), iso(self.now())
        ev = conn.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(status = 'published'), 0) AS published, "
            "COALESCE(SUM(status = 'draft'), 0) AS draft, COALESCE(SUM(status = 'cancelled'), 0) AS cancelled, "
            "COALESCE(SUM(status = 'published' AND starts_at > ?), 0) AS upcoming FROM events WHERE venue_id = ?",
            (now_s, vid)).fetchone()
        sold = conn.execute("SELECT COALESCE(SUM(o.qty), 0) FROM orders o JOIN events e ON e.id = o.event_id "
                            "WHERE e.venue_id = ? AND o.status = 'paid'", (vid,)).fetchone()[0]
        scanned = conn.execute("SELECT COUNT(*) FROM tickets t JOIN events e ON e.id = t.event_id "
                               "WHERE e.venue_id = ? AND t.used_at IS NOT NULL AND t.void = 0", (vid,)).fetchone()[0]
        now = datetime.fromtimestamp(self.now(), tz=timezone.utc)
        month = f"{now.year:04d}-{now.month:02d}"
        usage = self.usage_rows(*month_bounds(now.year, now.month), venue_id=vid).get(vid) or self.empty_usage()
        slug = self.site_slug(vid)
        out = {
            "venue": {"venue_id": v["id"], "name": v["name"], "owner_email": v["owner_email"], "address": v["address"],
                      "city": v["city"], "capacity": v["capacity"], "company_tax_id": v["company_tax_id"],
                      "onboarding": v["onboarding"], "created_at": v["created_at"],
                      "payout_linked": v["payout_account"] is not None,
                      "free_events_used": v["free_events_used"],
                      "free_events_left": max(0, pricing.FREE_EVENTS - v["free_events_used"])},
            "site": {"slug": slug, "url": f"{self.app.base_url}/v/{slug}"} if slug else None,
            "plan": self.plan(vid).as_json(),
            "events": {k: ev[k] for k in ("total", "published", "draft", "cancelled", "upcoming")},
            "tickets": {"sold": sold, "scanned": scanned},
            "this_month": {"month": month, **usage},
        }
        return json_response(out), vid, {}

    # ------------------------------------------------------------------ the Brand plan
    def replay(self, who: Caller, key: str, fp: str) -> Response | None:
        rec = self.gate.idem_get(who, key)
        if rec is None:
            return None
        if rec["fingerprint"] != fp:
            raise ApiError(409, "idempotency_conflict", "admin.err_idem_conflict")
        resp = Response(rec["status"], rec["response"].encode("utf-8"), "application/json; charset=utf-8")
        resp.set("Idempotent-Replayed", "true")
        return resp

    def plan_grant(self, req, who: Caller, vid: str):
        self.query(req)
        key = req.headers.get("idempotency-key", "")
        if not IDEM_RE.fullmatch(key or ""):
            raise BadInput("admin.err_idem_missing", "Idempotency-Key")
        b = self.body(req, {"plan", "months", "until", "note"})
        if b.get("plan") != "brand":
            raise BadInput("admin.err_plan", "plan")
        months, until_raw, note = b.get("months"), b.get("until"), b.get("note")
        if (months is None) == (until_raw is None):
            raise BadInput("admin.err_one_of", "months")
        today = self.today()
        until = None
        if months is not None:
            if isinstance(months, bool) or not isinstance(months, int) or not 1 <= months <= whitelabel.MAX_MONTHS:
                raise BadInput("admin.err_months", "months", max=whitelabel.MAX_MONTHS)
        else:
            latest = whitelabel.add_months(today, UNTIL_MAX_MONTHS)
            until = whitelabel.parse_day(until_raw)
            if until is None or not today <= until <= latest:
                raise BadInput("admin.err_until", "until", max=latest.isoformat())
        if note is not None and (not isinstance(note, str) or len(note) > NOTE_MAX):
            raise BadInput("admin.err_note", "note")
        fp = self.gate.fingerprint("POST", req.path, b)
        again = self.replay(who, key, fp)
        if again is not None:
            return again, vid, {"replayed": True}
        self.venue_row(vid)
        result = {}

        def inside(conn, venue, before, after):
            if until is not None and before.active and before.until and until <= before.until:
                raise ApiError(409, "plan_conflict", "admin.err_shorten", current=before.until.isoformat())
            action = wh.record_plan_change(conn, who, "grant", venue, before, after, now=self.now(), months=months)
            result["body"] = {"venue_id": venue["id"], "action": action, "plan": after.as_json(),
                              "previous": before.as_json(), "months": months,
                              "until": until.isoformat() if until else None}
            self.gate.idem_put(conn, who, key, fp, 200, result["body"])

        try:
            whitelabel.grant(self.engine.db_path, vid, months, on=today, note=note, until=until, inside=inside)
        except sqlite3.IntegrityError:          # the same key raced in from a parallel request: answer as it did
            again = self.replay(who, key, fp)
            if again is None:
                raise
            return again, vid, {"replayed": True}
        except whitelabel.AdminError:
            raise ApiError(404, "not_found", "admin.err_venue") from None
        return json_response(result["body"]), vid, AUDITED

    def plan_revoke(self, req, who: Caller, vid: str):
        self.query(req)
        key = req.headers.get("idempotency-key")
        if key is not None and not IDEM_RE.fullmatch(key):
            raise BadInput("admin.err_idem_missing", "Idempotency-Key")
        fp = self.gate.fingerprint("DELETE", req.path, None)
        if key:
            again = self.replay(who, key, fp)
            if again is not None:
                return again, vid, {"replayed": True}
        self.venue_row(vid)
        result = {}

        def inside(conn, venue, before, after):
            action = wh.record_plan_change(conn, who, "revoke", venue, before, after, now=self.now())
            result["body"] = {"venue_id": venue["id"], "action": action, "plan": after.as_json(),
                              "previous": before.as_json()}
            if key:
                self.gate.idem_put(conn, who, key, fp, 200, result["body"])

        try:
            whitelabel.revoke(self.engine.db_path, vid, on=self.today(), inside=inside)
        except sqlite3.IntegrityError:
            again = self.replay(who, key, fp) if key else None
            if again is None:
                raise
            return again, vid, {"replayed": True}
        except whitelabel.AdminError:
            raise ApiError(404, "not_found", "admin.err_venue") from None
        return json_response(result["body"]), vid, AUDITED

    def expiring(self, req, who: Caller):
        q = self.query(req, {"days"})
        days = self.int_param(q, "days", 1, 365, 30)
        today = self.today()
        last = today + timedelta(days=days)
        rows = []
        for v, plan in self.all_venues():
            if plan.active and plan.until is not None and plan.until <= last:
                rows.append({"venue_id": v["id"], "name": v["name"], "owner_email": v["owner_email"], "city": v["city"],
                             "brand_until": plan.until.isoformat(), "days_left": (plan.until - today).days})
        rows.sort(key=lambda r: (r["brand_until"], r["venue_id"]))
        return json_response({"today": today.isoformat(), "days": days, "venues": rows}), None, \
            {"days": days, "results": len(rows)}

    # ------------------------------------------------------------------ usage
    @staticmethod
    def empty_usage() -> dict:
        return {"events_published": 0, "tickets_sold": 0, "billable_tickets": 0, "gross_bani": 0, "buyer_fees_bani": 0,
                "commission_bani": 0, "flat_fees_bani": 0, "total_due_bani": 0}

    def usage_rows(self, start: str, end: str, venue_id: str | None = None) -> dict:
        """Per venue for [start, end): paid ticket orders by payment time (door sales included), events published in the
        period (their flat fees). total_due = commission + flat fees, what the venue owes (buyer fees are paid by buyers)."""
        conn = self.conn()
        only = " AND e.venue_id = ?" if venue_id else ""
        args = (start, end, venue_id) if venue_id else (start, end)
        out: dict = {}
        for r in conn.execute(
                "SELECT e.venue_id, COALESCE(SUM(o.qty), 0) AS tickets, "
                "COALESCE(SUM(CASE WHEN o.subtotal_bani > 0 AND e.tier <> 'free_trial' THEN o.qty ELSE 0 END), 0) AS billable, "
                "COALESCE(SUM(o.subtotal_bani), 0) AS gross, COALESCE(SUM(o.buyer_fee_bani), 0) AS fees, "
                "COALESCE(SUM(o.commission_bani), 0) AS comm FROM orders o JOIN events e ON e.id = o.event_id "
                f"WHERE o.status = 'paid' AND o.paid_at >= ? AND o.paid_at < ?{only} GROUP BY e.venue_id", args):
            u = out.setdefault(r["venue_id"], self.empty_usage())
            u.update(tickets_sold=r["tickets"], billable_tickets=r["billable"], gross_bani=r["gross"],
                     buyer_fees_bani=r["fees"], commission_bani=r["comm"])
        for r in conn.execute(
                "SELECT e.venue_id, COUNT(*) AS n, COALESCE(SUM(e.flat_fee_bani), 0) AS flat FROM events e "
                f"WHERE e.published_at >= ? AND e.published_at < ?{only} GROUP BY e.venue_id", args):
            u = out.setdefault(r["venue_id"], self.empty_usage())
            u.update(events_published=r["n"], flat_fees_bani=r["flat"])
        for u in out.values():
            u["total_due_bani"] = u["commission_bani"] + u["flat_fees_bani"]
        return out

    def month_param(self, q: dict) -> tuple[int, int]:
        raw = q.get("month")
        if raw:
            m = MONTH_RE.fullmatch(raw)
            if not m:
                raise BadInput("admin.err_query", "month", name="month")
            return int(m.group(1)), int(m.group(2))
        now = datetime.fromtimestamp(self.now(), tz=timezone.utc)
        return now.year, now.month

    def usage(self, req, who: Caller):
        q = self.query(req, {"month", "page", "per_page"})
        page, per = self.paging(q)
        year, month = self.month_param(q)
        start, end = month_bounds(year, month)
        rows = self.usage_rows(start, end)
        names = {}
        if rows:
            marks = ",".join("?" * len(rows))
            names = {r["id"]: r for r in self.conn().execute(
                f"SELECT id, name, city, company_tax_id FROM venues WHERE id IN ({marks})", list(rows))}
        items = []
        for vid, u in rows.items():
            n = names.get(vid)
            items.append({"venue_id": vid, "name": n["name"] if n else None, "city": n["city"] if n else None,
                          "company_tax_id": n["company_tax_id"] if n else None, **u})
        items.sort(key=lambda r: (-r["total_due_bani"], -r["gross_bani"], r["venue_id"]))
        totals = self.empty_usage()
        for r in items:
            for k in totals:
                totals[k] += r[k]
        out = {"month": f"{year:04d}-{month:02d}", "from": start, "to": end, "currency": "RON", "totals": totals,
               "venues": items[(page - 1) * per: page * per], **self.page_of(items, page, per)}
        return json_response(out), None, {"month": out["month"], "venues": len(items)}

    # ------------------------------------------------------------------ the accountant's export
    def export(self, req, who: Caller, kind: str):
        """GET /export/invoices.csv | /export/orders.csv ?month=YYYY-MM (Romanian calendar month; default: this one).
        Amounts and venue identity only, never buyer data (kronvenue/accounting.py)."""
        year, month = self.month_param(self.query(req, {"month"}))
        tag = f"{year:04d}-{month:02d}"
        if kind == "invoices":
            body, name = accounting.invoices_csv(self.conn(), self.engine.order_ref, year, month), f"kronvenue-facturare-{tag}.csv"
        else:
            body, name = accounting.lines_csv(self.conn(), self.engine.order_ref, year, month), f"kronvenue-comenzi-{tag}.csv"
        resp = Response(200, body, "text/csv; charset=utf-8", [("Content-Disposition", f'attachment; filename="{name}"')])
        resp.set("Cache-Control", "no-store")
        return resp, None, {"month": tag, "file": kind}

    def export_invoices(self, req, who: Caller):
        return self.export(req, who, "invoices")

    def export_orders(self, req, who: Caller):
        return self.export(req, who, "orders")

    # ------------------------------------------------------------------ payment issues (second payments on paid orders)
    def payment_issues(self, req, who: Caller):
        """GET /payment-issues?status=open|resolved|all&venue=ID: what the engine recorded (engine.payment_issues), newest
        first, paginated. Ids, the event and venue name, provider references and amounts; never buyer data."""
        q = self.query(req, {"status", "venue", "page", "per_page"})
        page, per = self.paging(q)
        status = q.get("status") or "open"
        if status not in (*self.engine.PAYMENT_ISSUE_STATUSES, "all"):
            raise BadInput("admin.err_query", "status", name="status")
        vid = q.get("venue") or None
        if vid is not None and not VID_RE.fullmatch(vid):
            raise BadInput("admin.err_query", "venue", name="venue")
        got = self.engine.payment_issues(vid, status=None if status == "all" else status, limit=per,
                                         offset=(page - 1) * per)
        out = {"status": status, "open": got["open"], "issues": got["items"], "page": page, "per_page": per,
               "total": got["total"], "has_more": page * per < got["total"]}
        return json_response(out), vid, {"status": status, "page": page}

    # ------------------------------------------------------------------ audit
    def audit_log(self, req, who: Caller):
        q = self.query(req, {"page", "per_page", "action", "source", "target"})
        page, per = self.paging(q)
        where, args = [], []
        if q.get("action"):
            if len(q["action"]) > 80:
                raise BadInput("admin.err_query", "action", name="action")
            where.append("a.action = ?")
            args.append(q["action"])
        if q.get("source"):
            if q["source"] not in admin_auth.SOURCES:
                raise BadInput("admin.err_query", "source", name="source")
            where.append("a.source = ?")
            args.append(q["source"])
        if q.get("target"):
            if len(q["target"]) > 120:
                raise BadInput("admin.err_query", "target", name="target")
            where.append("a.target = ?")
            args.append(q["target"])
        sql_where = (" WHERE " + " AND ".join(where)) if where else ""
        conn = self.conn()
        total = conn.execute(f"SELECT COUNT(*) FROM admin_audit a{sql_where}", args).fetchone()[0]
        rows = conn.execute(
            "SELECT a.id, a.at, a.source, a.action, a.target, a.details, a.admin_id, a.token_id, u.email AS admin_email, "
            "t.name AS token_name FROM admin_audit a LEFT JOIN admin_users u ON u.id = a.admin_id "
            f"LEFT JOIN admin_tokens t ON t.id = a.token_id{sql_where} ORDER BY a.id DESC LIMIT ? OFFSET ?",
            (*args, per, (page - 1) * per)).fetchall()
        entries = []
        for r in rows:
            d = dict(r)
            try:
                d["details"] = json.loads(d["details"] or "{}")
            except ValueError:
                d["details"] = {}
            entries.append(d)
        out = {"entries": entries, "page": page, "per_page": per, "total": total, "has_more": page * per < total}
        return json_response(out), None, {"page": page}

    # ------------------------------------------------------------------ webhooks
    def master(self) -> bytes:
        master = getattr(self.engine, "_master", None)
        if not isinstance(master, (bytes, bytearray)):
            raise RuntimeError("the engine has no master secret")
        return bytes(master)

    def hooks(self, req, who: Caller):
        self.query(req)
        return json_response({"webhooks": wh.list_endpoints(self.conn()), "events": list(wh.EVENTS),
                              "signature_header": wh.SIGNATURE_HEADER}), None, {}

    def hook_add(self, req, who: Caller):
        self.query(req)
        b = self.body(req, {"url", "events"})
        conn = self.conn()
        try:
            wh.check_url(b.get("url"))
        except wh.WebhookError:
            raise BadInput("admin.err_url", "url") from None
        try:
            events = wh.clean_events(b.get("events"))
        except wh.WebhookError:
            raise BadInput("admin.err_events", "events", name=str(b.get("events"))[:60]) from None
        with transaction(conn):
            try:
                row, secret = wh.add_endpoint(conn, b["url"], events, now=self.now(), master=self.master())
            except wh.WebhookError:
                raise ApiError(409, "too_many_webhooks", "admin.err_hooks_max", n=wh.MAX_ENDPOINTS) from None
            host = urlsplit(row["url"]).hostname
            write_audit(conn, who, "webhook.add", row["id"], {"host": host, "events": events}, now=self.now())
        out = {"webhook": row, "secret": secret, "signature_header": wh.SIGNATURE_HEADER,
               "replay_window_seconds": wh.REPLAY_WINDOW}
        return json_response(out, 201), row["id"], AUDITED

    def hook_delete(self, req, who: Caller, hid: str):
        self.query(req)
        conn = self.conn()
        with transaction(conn):
            if not wh.disable_endpoint(conn, hid, now=self.now()):
                raise ApiError(404, "not_found", "admin.err_webhook")
            write_audit(conn, who, "webhook.remove", hid, {}, now=self.now())
        return json_response({"webhook_id": hid, "disabled": True}), hid, AUDITED

    # ------------------------------------------------------------------ venue events for the webhooks
    def wrap_venue_route(self, method: str, path: str, created: bool):
        prev = next((h for m, rx, h in self.app.routes if m == method and rx.fullmatch(path)), None)
        if prev is None:
            return None

        def handler(req, *groups):
            resp = prev(req, *groups)
            if resp.status in (200, 201):
                self.venue_events(resp, created)
            return resp
        handler.__name__ = f"admin_events_{getattr(prev, '__name__', 'route')}"
        return (method, re.escape(path), handler)

    def venue_events(self, resp: Response, created: bool) -> None:
        """Queue venue.created / venue.activated after the venue route succeeded. Never fails that route."""
        try:
            conn = self.conn()
            if not wh.has_endpoints(conn):
                return
            data = json.loads(resp.body.decode("utf-8"))
            vid = data.get("venue_id") if isinstance(data, dict) else None
            if not isinstance(vid, str):
                return
            with transaction(conn):
                info = wh.venue_data(conn, vid)
                if info is None:
                    return
                if created:
                    wh.enqueue(conn, "venue.created", info, f"venue.created:{vid}", now=self.now())
                if info["onboarding"] == "active":
                    wh.enqueue(conn, "venue.activated", info, f"venue.activated:{vid}", now=self.now())
        except Exception as e:  # the outbox must never take a venue route down; scripts/notify.py catches up
            log.error("webhook queue failed: %s", type(e).__name__)

    # ------------------------------------------------------------------ the page
    def page(self, req):
        lang = req.lang
        price = whitelabel.price_text(lang)
        mx = whitelabel.MAX_MONTHS
        plan_opts = "".join(f'<option value="{v}">{L(lang, k)}</option>' for v, k in (
            ("", "admin.plan_any"), ("active", "admin.plan_active"), ("expired", "admin.plan_expired"),
            ("basic", "admin.plan_basic")))
        exp_opts = "".join(f'<option value="{n}"{" selected" if n == 30 else ""}>{L(lang, "admin.exp_opt", n=n)}</option>'
                           for n in (7, 14, 30, 60, 90))
        body = f"""
<div class="adm" id="adm" data-max-months="{mx}">
<h1>{L(lang, 'admin.title')}</h1>
<p class="muted">{L(lang, 'admin.editor_links')} <a href="/admin/articles">{L(lang, 'admin.nav_articles')}</a> ·
  <a href="/admin/partners">{L(lang, 'admin.nav_partners')}</a></p>
<section id="adm-login" class="card" aria-labelledby="adm-login-h">
  <h2 id="adm-login-h">{L(lang, 'admin.login_h')}</h2>
  <p class="muted">{L(lang, 'admin.login_p')}</p>
  <form id="adm-login-form" novalidate>
    <div class="field"><label for="adm-token">{L(lang, 'admin.token_l')}</label>
      <input id="adm-token" type="password" autocomplete="off" spellcheck="false" maxlength="512" required aria-describedby="adm-token-hint">
      <p class="hint" id="adm-token-hint">{L(lang, 'admin.token_hint')}</p>
      <p class="msg" id="adm-token-msg" role="status"></p></div>
    <p class="error" id="adm-login-err" role="alert"></p>
    <button class="btn primary" type="submit">{L(lang, 'admin.login_btn')}</button>
  </form>
</section>
<div id="adm-board" hidden>
  <div class="adm-bar"><p id="adm-who" class="muted"></p><button class="btn small" type="button" id="adm-logout">{L(lang, 'admin.logout')}</button></div>
  <p class="card note" id="adm-legacy" hidden>{L(lang, 'admin.legacy')}</p>
  <section class="card" aria-labelledby="adm-search-h">
    <h2 id="adm-search-h">{L(lang, 'admin.search_h')}</h2>
    <form id="adm-search" role="search" class="adm-search" novalidate>
      <div class="field"><label for="adm-q">{L(lang, 'admin.search_l')}</label>
        <input id="adm-q" type="search" maxlength="100" aria-describedby="adm-q-hint"><p class="hint" id="adm-q-hint">{L(lang, 'admin.search_hint')}</p></div>
      <div class="field"><label for="adm-plan">{L(lang, 'admin.plan_filter')}</label><select id="adm-plan">{plan_opts}</select></div>
      <button class="btn primary" type="submit">{L(lang, 'admin.search_btn')}</button>
    </form>
    <p class="muted" id="adm-count" role="status"></p>
    <ul class="list adm-list" id="adm-results"></ul>
    <div class="actions" id="adm-pager"></div>
  </section>
  <section class="card" id="adm-detail" hidden aria-labelledby="adm-detail-h" tabindex="-1">
    <h2 id="adm-detail-h"></h2>
    <dl class="facts adm-facts" id="adm-facts"></dl>
    <h3>{L(lang, 'admin.plan_h', price=price)}</h3>
    <p class="card note" id="adm-ro" hidden>{L(lang, 'admin.read_only')}</p>
    <form id="adm-plan-form" novalidate>
      <fieldset class="adm-modes"><legend>{L(lang, 'admin.plan_how')}</legend>
        <div class="field check"><input type="radio" name="adm-mode" id="adm-mode-months" value="months" checked><label for="adm-mode-months">{L(lang, 'admin.mode_months')}</label></div>
        <div class="field check"><input type="radio" name="adm-mode" id="adm-mode-until" value="until"><label for="adm-mode-until">{L(lang, 'admin.mode_until')}</label></div>
      </fieldset>
      <div class="field" id="adm-months-f"><label for="adm-months">{L(lang, 'admin.months_l')}</label>
        <input id="adm-months" type="number" inputmode="numeric" min="1" max="{mx}" value="1"><p class="msg" id="adm-months-msg" role="status"></p></div>
      <div class="field" id="adm-until-f" hidden><label for="adm-until">{L(lang, 'admin.until_l')}</label>
        <input id="adm-until" type="date"><p class="msg" id="adm-until-msg" role="status"></p></div>
      <div class="field"><label for="adm-note">{L(lang, 'admin.note_l')}</label>
        <input id="adm-note" type="text" maxlength="{NOTE_MAX}" aria-describedby="adm-note-hint"><p class="hint" id="adm-note-hint">{L(lang, 'admin.note_hint')}</p></div>
      <div class="actions"><button class="btn primary" type="submit" id="adm-grant">{L(lang, 'admin.grant_btn')}</button>
        <button class="btn" type="button" id="adm-revoke">{L(lang, 'admin.revoke_btn')}</button></div>
    </form>
    <div class="card note adm-confirm" id="adm-confirm" hidden tabindex="-1" role="group" aria-labelledby="adm-confirm-text">
      <p id="adm-confirm-text"></p>
      <div class="actions"><button class="btn primary" type="button" id="adm-confirm-yes"></button>
        <button class="btn" type="button" id="adm-confirm-no">{L(lang, 'admin.cancel')}</button></div>
    </div>
    <p class="msg" id="adm-plan-msg" role="status"></p>
  </section>
  <section class="card" aria-labelledby="adm-exp-h">
    <h2 id="adm-exp-h">{L(lang, 'admin.exp_h')}</h2>
    <div class="field"><label for="adm-exp-days">{L(lang, 'admin.exp_days')}</label><select id="adm-exp-days">{exp_opts}</select></div>
    <ul class="list adm-list" id="adm-expiring"></ul>
  </section>
  <section class="card" aria-labelledby="adm-export-h">
    <h2 id="adm-export-h">{L(lang, 'admin.export_h')}</h2>
    <p class="muted">{L(lang, 'admin.export_p')}</p>
    <div class="field"><label for="adm-export-month">{L(lang, 'admin.export_month')}</label>
      <input id="adm-export-month" type="month" aria-describedby="adm-export-msg"></div>
    <div class="actions"><button class="btn" type="button" id="adm-export-invoices">{L(lang, 'admin.export_invoices')}</button>
      <button class="btn" type="button" id="adm-export-orders">{L(lang, 'admin.export_orders')}</button></div>
    <p class="msg" id="adm-export-msg" role="status"></p>
  </section>
  <section class="card" aria-labelledby="adm-audit-h">
    <h2 id="adm-audit-h">{L(lang, 'admin.audit_h')}</h2>
    <p><button class="btn" type="button" id="adm-audit-load">{L(lang, 'admin.audit_load')}</button></p>
    <ul class="list adm-list" id="adm-audit"></ul>
    <div class="actions" id="adm-audit-pager"></div>
  </section>
</div>
<p class="error" id="adm-err" role="alert"></p>
</div>
"""
        markup = pages.layout(lang, tr(lang, "admin.title"), body, scripts=("admin.js",), styles=("admin.css",),
                              noindex=True, page="admin")
        return self.app.page(req, markup, private=True)


# --------------------------------------------------------------------------- route table

def routes(app):
    a = Admin(app)
    app.admin = a
    out = [
        ("GET", r"/admin", a.page),
        ("GET", rf"{P}/me", a.route(None, "me", a.me)),
        ("GET", rf"{P}/venues", a.route("venues:read", "venues.search", a.venues)),
        ("GET", rf"{P}/venues/{VID}", a.route("venues:read", "venues.read", a.venue)),
        ("POST", rf"{P}/venues/{VID}/plan", a.route("plans:write", "plan.grant", a.plan_grant)),
        ("DELETE", rf"{P}/venues/{VID}/plan", a.route("plans:write", "plan.revoke", a.plan_revoke)),
        ("GET", rf"{P}/plans/expiring", a.route("venues:read", "plans.expiring", a.expiring)),
        ("GET", rf"{P}/usage", a.route("usage:read", "usage.read", a.usage)),
        ("GET", rf"{P}/payment-issues", a.route("usage:read", "payment_issues.read", a.payment_issues)),
        ("GET", rf"{P}/export/invoices\.csv", a.route("usage:read", "export.invoices", a.export_invoices)),
        ("GET", rf"{P}/export/orders\.csv", a.route("usage:read", "export.orders", a.export_orders)),
        ("GET", rf"{P}/audit", a.route("audit:read", "audit.read", a.audit_log)),
        ("GET", rf"{P}/webhooks", a.route("webhooks:manage", "webhooks.list", a.hooks)),
        ("POST", rf"{P}/webhooks", a.route("webhooks:manage", "webhook.add", a.hook_add)),
        ("DELETE", rf"{P}/webhooks/{HID}", a.route("webhooks:manage", "webhook.remove", a.hook_delete)),
    ]
    for method, path, created in (("POST", "/api/venues", True), ("PUT", "/api/venues/me/profile", False),
                                  ("POST", "/api/venues/me/payout", False)):
        wrapped = a.wrap_venue_route(method, path, created)
        if wrapped is not None:
            out.append(wrapped)
    return out
