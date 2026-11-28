"""Platform admin: superuser tokens, the admin API, the audit log, CRM webhooks, the CLI and the /admin page.

kronvenue/admin_auth.py, kronvenue/ext_admin.py, kronvenue/admin_webhooks.py, kronvenue/admin_cli.py,
scripts/admin.py (the platform-admin commands), scripts/notify.py, scripts/deliver_webhooks.py, docs/ADMIN-API.md.
No network: webhook deliveries go to a fake transport, DNS answers come from a fake resolver.
Only example.com addresses here (a test below checks every admin file for that).
"""
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pricing_support import legacy_prices  # noqa: E402
from qa_support import BUYER, MASTER, SECRET, STARTS, Clock, call  # noqa: E402
from kronvenue import admin_auth, admin_cli, admin_text, admin_webhooks as wh, api, i18n, payments, whitelabel  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import admin  # noqa: E402  (scripts/admin.py)
import deliver_webhooks  # noqa: E402  (scripts/deliver_webhooks.py)
import notify  # noqa: E402  (scripts/notify.py)

ALL = ",".join(admin_auth.SCOPES)
P = "/api/admin/v1"
OWNER = "owner@example.com"


class FakeTransport:
    """Stands in for the network: records each delivery and answers the given statuses (or raises them)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, body, headers):
        self.calls.append((url, body, dict(headers)))
        a = self.answers.pop(0) if self.answers else 200
        if isinstance(a, BaseException):
            raise a
        return a


def resolver_for(*ips):
    def fake(host, port, family=0, type_=0):
        return [(2, 1, 6, "", (ip, port)) for ip in ips]
    return fake


class AdminCase(unittest.TestCase):
    env_extra: dict = {}
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600), "admin_fail": (1000, 600),
              "admin_token": (1000, 60)}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.clock = Clock()
        self.db = os.path.join(self._tmp.name, "kv.db")
        self.engine = Engine(self.db, MASTER, clock=self.clock)
        self.provider = payments.FakeProvider(SECRET)
        self.app = api.create_app(self.engine, env={"KRONVENUE_ENV": "test", **self.env_extra}, provider=self.provider,
                                  outbox_dir=os.path.join(self._tmp.name, "outbox"), base_url="http://test.local",
                                  limits=self.limits)
        self.conn = admin_auth.open_db(self.db, write=True)
        self.n = 0

    def tearDown(self):
        self.conn.close()
        c = getattr(self.app.admin_gate._local, "conn", None)
        if c is not None:
            c.close()
        self.engine.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------------ helpers
    def req(self, method, path, **kw):
        return call(self.app, method, path, **kw)

    def user(self, email=OWNER, role="superuser"):
        row = self.conn.execute("SELECT * FROM admin_users WHERE email = ?", (email,)).fetchone()
        return dict(row) if row else admin_auth.create_user(self.conn, email, role, self.clock.t)

    def token(self, scopes=ALL, email=OWNER, days=30, ips=None, role="superuser", name="CRM"):
        self.user(email, role)
        tok, _row = admin_auth.create_token(self.conn, email=email, name=name, scopes=scopes, expires_days=days, ips=ips,
                                            now=self.clock.t)
        return tok

    @staticmethod
    def h(tok, **extra):
        return {"Authorization": f"Bearer {tok}", **extra}

    def venue(self, name="Club Jazz", city="Brașov", cui=None, capacity=300):
        self.n += 1
        r = self.req("POST", "/api/venues", body={"owner_email": f"venue{self.n}@example.com"})
        self.assertEqual(r.status, 201, r.text)
        key = r.json()["api_key"]
        hv = {"X-Venue-Key": key}
        r = self.req("PUT", "/api/venues/me/profile", headers=hv, body={
            "name": name, "address": "Str. Exemplu 1", "city": city, "capacity": capacity,
            "company_tax_id": cui or f"RO{4100 + self.n}"})
        self.assertEqual(r.status, 200, r.text)
        r = self.req("POST", "/api/venues/me/payout", headers=hv, body={"account_ref": f"acct_{self.n}"})
        self.assertEqual(r.status, 200, r.text)
        return key, r.json()["venue_id"]

    def grant(self, tok, vid, key=None, **body):
        body = {"plan": "brand", **(body or {"months": 1})}
        return self.req("POST", f"{P}/venues/{vid}/plan", headers=self.h(tok, **{"Idempotency-Key": key or f"k-{uuid.uuid4()}"}),
                        body=body)

    def today(self) -> date:
        return whitelabel.today(self.clock.t)

    def set_day(self, y, m, d):
        """Noon in Romania on that day (10:00 UTC is 12:00 or 13:00 there)."""
        self.clock.t = datetime(y, m, d, 10, 0, tzinfo=timezone.utc).timestamp()

    def audit_rows(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM admin_audit ORDER BY id")]

    def outbox(self):
        if not admin_auth.has_table(self.conn, "webhook_outbox"):
            return []
        return [dict(r) for r in self.conn.execute("SELECT * FROM webhook_outbox ORDER BY rowid")]

    def hook(self, tok, events=None):
        body = {"url": "https://crm.example.com/kronvenue/hooks"}
        if events:
            body["events"] = events
        r = self.req("POST", f"{P}/webhooks", headers=self.h(tok), body=body)
        self.assertEqual(r.status, 201, r.text)
        return r.json()


# =============================================================================== tokens

class Tokens(AdminCase):
    def test_a_token_is_shown_once_and_only_its_hash_is_stored(self):
        self.user()
        tok, row = admin_auth.create_token(self.conn, email=OWNER, name="CRM", scopes="venues:read", expires_days=30,
                                           now=self.clock.t)
        self.assertRegex(tok, r"^kva_[A-Za-z0-9_-]{43}$")
        stored = self.conn.execute("SELECT * FROM admin_tokens").fetchall()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["token_hash"], hashlib.sha256(tok.encode()).hexdigest())
        for table in ("admin_tokens", "admin_audit", "admin_users"):
            for r in self.conn.execute(f"SELECT * FROM {table}"):
                self.assertNotIn(tok, json.dumps(dict(r), default=str), table)
        listed = admin_auth.list_tokens(self.conn)
        self.assertNotIn("token_hash", listed[0])
        self.assertNotIn(tok, json.dumps(listed))
        self.assertNotIn(stored[0]["token_hash"], json.dumps(listed))
        self.assertNotIn("token_hash", row)
        r = self.req("GET", f"{P}/me", headers=self.h(tok))
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual((r.json()["email"], r.json()["scopes"], r.json()["source"]), (OWNER, ["venues:read"], "token"))
        two = admin_auth.create_token(self.conn, email=OWNER, name="CRM", scopes="venues:read", expires_days=30,
                                      now=self.clock.t)[0]
        self.assertNotEqual(tok, two)

    def test_scopes(self):
        _key, vid = self.venue()
        tok = self.token("venues:read")
        self.assertEqual(self.req("GET", f"{P}/venues", headers=self.h(tok)).status, 200)
        self.assertEqual(self.req("GET", f"{P}/venues/{vid}", headers=self.h(tok)).status, 200)
        for method, path in (("GET", f"{P}/usage"), ("GET", f"{P}/audit"), ("GET", f"{P}/webhooks"),
                             ("DELETE", f"{P}/venues/{vid}/plan")):
            r = self.req(method, path, headers=self.h(tok))
            self.assertEqual((r.status, r.json()["error"]), (403, "forbidden"), path)
        r = self.grant(tok, vid)
        self.assertEqual(r.status, 403)
        self.assertIn("plans:write", r.json()["message"])
        self.assertFalse(whitelabel.current(self.db, vid, on=self.today())[1].active)
        denied = [a for a in self.audit_rows() if a["action"] == "denied"]
        self.assertEqual(len(denied), 5, "a refused scope is audited too")
        with self.assertRaises(admin_auth.AdminError):
            admin_auth.create_token(self.conn, email=OWNER, name="x", scopes="venues:read,root", expires_days=1,
                                    now=self.clock.t)
        with self.assertRaises(admin_auth.AdminError):
            admin_auth.create_token(self.conn, email=OWNER, name="x", scopes="", expires_days=1, now=self.clock.t)

    def test_support_role_is_read_only(self):
        _key, vid = self.venue()
        self.user("helpdesk@example.com", "support")
        with self.assertRaises(admin_auth.AdminError):
            admin_auth.create_token(self.conn, email="helpdesk@example.com", name="desk", scopes="venues:read,plans:write",
                                    expires_days=5, now=self.clock.t)
        tok = self.token("venues:read,usage:read,audit:read", email="helpdesk@example.com", role="support")
        self.assertEqual(self.req("GET", f"{P}/venues/{vid}", headers=self.h(tok)).status, 200)
        self.assertEqual(self.req("GET", f"{P}/audit", headers=self.h(tok)).status, 200)
        # even a token row edited by hand to carry write scopes cannot write for a support user
        self.conn.execute("UPDATE admin_tokens SET scopes = ? WHERE admin_id = (SELECT id FROM admin_users WHERE role = "
                          "'support')", (json.dumps(list(admin_auth.SCOPES)),))
        self.assertEqual(self.grant(tok, vid).status, 403)
        self.assertEqual(self.req("POST", f"{P}/webhooks", headers=self.h(tok),
                                  body={"url": "https://crm.example.com/x"}).status, 403)
        self.assertFalse(whitelabel.current(self.db, vid, on=self.today())[1].active)

    def test_expiry(self):
        tok = self.token(days=1)
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(tok)).status, 200)
        self.clock.t += 86400 - 5
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(tok)).status, 200)
        self.clock.t += 10
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(tok)).status, 401)
        for bad in (0, 366, True, "30"):
            with self.assertRaises(admin_auth.AdminError, msg=bad):
                admin_auth.create_token(self.conn, email=OWNER, name="CRM", scopes=ALL, expires_days=bad, now=self.clock.t)

    def test_revocation(self):
        tok = self.token()
        tid = self.conn.execute("SELECT id FROM admin_tokens").fetchone()[0]
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(tok)).status, 200)
        admin_auth.revoke_token(self.conn, tid, self.clock.t)
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(tok)).status, 401)
        with self.assertRaises(admin_auth.AdminError):
            admin_auth.revoke_token(self.conn, tid, self.clock.t)

    def test_ip_allowlist(self):
        tok = self.token(ips=["203.0.113.0/24", "2001:db8::/32"])
        for ip, status in (("203.0.113.7", 200), ("::ffff:203.0.113.7", 200), ("2001:db8::5", 200),
                           ("198.51.100.1", 401), ("10.0.0.1", 401), ("unknown", 401)):
            self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(tok), ip=ip).status, status, ip)
        with self.assertRaises(admin_auth.AdminError):
            admin_auth.clean_allowlist(["not-an-ip"])
        self.assertEqual(admin_auth.clean_allowlist(["203.0.113.7", "203.0.113.7/32"]), ["203.0.113.7/32"])

    def test_a_disabled_user_cannot_call_and_loses_its_tokens(self):
        tok = self.token()
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(tok)).status, 200)
        _user, n = admin_auth.disable_user(self.conn, OWNER, self.clock.t)
        self.assertEqual(n, 1)
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(tok)).status, 401)
        with self.assertRaises(admin_auth.AdminError):
            admin_auth.create_token(self.conn, email=OWNER, name="CRM", scopes=ALL, expires_days=1, now=self.clock.t)

    def test_every_refused_token_gets_the_same_answer(self):
        key, _vid = self.venue()
        live = self.token(ips=["203.0.113.0/24"])
        revoked = self.token(name="old")
        admin_auth.revoke_token(self.conn, self.conn.execute("SELECT id FROM admin_tokens WHERE name = 'old'").fetchone()[0],
                                self.clock.t)
        expired = self.token(days=1, name="short")
        self.clock.t += 2 * 86400
        unknown = "kva_" + "A" * 43
        answers = set()
        for headers, ip in (({"Authorization": f"Bearer {unknown}"}, "10.0.0.1"),
                            ({"Authorization": f"Bearer {revoked}"}, "10.0.0.1"),
                            ({"Authorization": f"Bearer {expired}"}, "10.0.0.1"),
                            ({"Authorization": f"Bearer {live}"}, "198.51.100.9"),
                            ({"Authorization": f"Bearer {key}"}, "10.0.0.1"),
                            ({"Authorization": "Bearer x"}, "10.0.0.1"),
                            ({"Authorization": "Bearer " + "y" * 600}, "10.0.0.1"),
                            ({"Authorization": f"Basic {live}"}, "10.0.0.1"),
                            ({}, "10.0.0.1"), ({"X-Venue-Key": key}, "10.0.0.1")):
            r = self.req("GET", f"{P}/venues", headers=headers, ip=ip)
            self.assertEqual(r.status, 401, headers)
            self.assertEqual(r.headers["www-authenticate"], 'Bearer realm="kronvenue-admin"')
            answers.add(r.text)
        self.assertEqual(len(answers), 1, answers)
        self.assertEqual(json.loads(answers.pop())["error"], "unauthorized")
        self.assertEqual(self.audit_rows()[-1]["action"], "token.create", "a refused call writes no audit row")


class RateLimits(AdminCase):
    limits = {**AdminCase.limits, "admin_fail": (3, 600), "admin_token": (5, 60)}

    def test_bad_tokens_are_rate_limited_per_ip(self):
        good = self.token()
        for _ in range(3):
            self.assertEqual(self.req("GET", f"{P}/me", headers=self.h("kva_" + "B" * 43), ip="10.9.9.9").status, 401)
        r = self.req("GET", f"{P}/me", headers=self.h(good), ip="10.9.9.9")
        self.assertEqual(r.status, 429, "even a good token waits once the address is blocked")
        self.assertIn("retry-after", r.headers)
        self.assertEqual(r.json()["error"], "rate_limited")
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(good), ip="10.9.9.10").status, 200)
        for _ in range(5):
            self.req("GET", f"{P}/me", ip="10.9.9.11")          # no token at all: not counted as a failed token
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(good), ip="10.9.9.11").status, 200)

    def test_each_token_has_a_request_limit(self):
        tok, other = self.token(), self.token(name="other")
        statuses = [self.req("GET", f"{P}/me", headers=self.h(tok)).status for _ in range(6)]
        self.assertEqual(statuses, [200] * 5 + [429])
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(other)).status, 200, "per token, not global")


# =============================================================================== routes, page, texts

class Routes(AdminCase):
    CANDIDATES = ("abc-123", "00000000-0000-4000-8000-000000000000")

    def admin_routes(self):
        out = []
        for method, rx, _h in self.app.routes:
            if rx.pattern.startswith(P):
                path = re.sub(r"\(\[[^)]*\]\{[^)]*\}\)", lambda m: next(c for c in self.CANDIDATES if re.fullmatch(m.group(0), c)),
                              rx.pattern)
                path = path.replace("\\", "")
                self.assertTrue(rx.fullmatch(path), path)
                out.append((method, path))
        return out

    def test_every_admin_route_refuses_venue_keys_and_anonymous_calls(self):
        key, vid = self.venue()
        routes = self.admin_routes()
        self.assertGreaterEqual(len(routes), 11)
        before = len(self.audit_rows())
        for method, path in routes:
            body = {"plan": "brand", "months": 36, "url": "https://crm.example.com/x"} if method == "POST" else None
            for headers in ({}, {"X-Venue-Key": key}, {"Authorization": f"Bearer {key}"},
                            {"Authorization": f"Bearer {key}", "X-Venue-Key": key, "Idempotency-Key": "k-12345678"}):
                r = self.req(method, path, headers=headers, body=body)
                self.assertEqual(r.status, 401, (method, path, headers))
                self.assertEqual(set(r.json()), {"error", "message"})
                self.assertEqual(r.json()["error"], "unauthorized")
        self.assertEqual(len(self.audit_rows()), before)
        self.assertFalse(whitelabel.current(self.db, vid, on=self.today())[1].active)

    def test_strict_query_parameters(self):
        tok = self.token()
        for path in (f"{P}/venues?sort=x", f"{P}/venues?plan=gold", f"{P}/venues?page=0", f"{P}/venues?per_page=101",
                     f"{P}/venues?page=-1", f"{P}/usage?month=2030-13", f"{P}/usage?month=30-01",
                     f"{P}/plans/expiring?days=0", f"{P}/plans/expiring?days=366", f"{P}/audit?source=root",
                     f"{P}/me?debug=1", f"{P}/venues?q=" + "x" * 101):
            r = self.req("GET", path, headers=self.h(tok))
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), path)
            self.assertIn("field", r.json())
        self.assertEqual(self.req("GET", f"{P}/venues?lang=en", headers=self.h(tok)).status, 200)

    def test_the_admin_page(self):
        for lang in ("ro", "en"):
            r = self.req("GET", f"/admin?lang={lang}")
            self.assertEqual(r.status, 200)
            self.assertIn("noindex", r.headers["x-robots-tag"])
            self.assertEqual(r.headers["cache-control"], "no-store")
            page = r.text
            self.assertIn('<meta name="robots" content="noindex, nofollow">', page)
            self.assertIn(i18n.tr(lang, "admin.login_h"), page)
            self.assertIn('src="/static/admin.js"', page)
            self.assertIn('href="/static/admin.css"', page)
            for tag in re.findall(r"<script\b[^>]*>", page):
                self.assertIn(" src=", tag, "no inline script")
            self.assertNotRegex(page, r"<script\b[^>]*>\s*[^<\s]", "no inline script body")
            self.assertNotRegex(page, r"\sstyle=", "no style attributes (CSP)")
            self.assertNotRegex(page, r"\son[a-z]+=", "no inline event handlers")
            self.assertNotIn("kva_", page.replace("kva_.", ""), "no token in the page")
            csp = r.headers["content-security-policy"]
            self.assertIn("script-src 'self'", csp)
            self.assertNotIn("unsafe-inline", csp)
        for name in ("admin.js", "admin.css"):
            r = self.req("GET", f"/static/{name}")
            self.assertEqual(r.status, 200, name)
        js = (ROOT / "kronvenue/web/static/admin.js").read_text(encoding="utf-8")
        self.assertIn("sessionStorage", (ROOT / "kronvenue/web/static/common.js").read_text(encoding="utf-8"))
        self.assertIn("KV.store", js)
        self.assertNotIn("localStorage", js, "the token is kept for this tab only")
        self.assertNotIn("innerHTML", js)
        self.assertNotRegex((ROOT / "kronvenue/web/static/admin.css").read_text(encoding="utf-8"), r"#[0-9a-fA-F]{3,6}\b")
        for key in re.findall(r"t\('(admin\.[a-z0-9_]*[a-z0-9])'", js):
            self.assertIn(key, i18n.RO, key)

    def test_texts_exist_in_both_languages_with_the_same_placeholders(self):
        self.assertEqual(set(admin_text.RO), set(admin_text.EN))
        for k, ro in admin_text.RO.items():
            self.assertTrue(k.startswith("admin."), k)
            self.assertEqual(sorted(re.findall(r"\{(\w+)\}", ro)), sorted(re.findall(r"\{(\w+)\}", admin_text.EN[k])), k)
            self.assertEqual(i18n.RO[k], ro)
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})

    def test_errors_are_translated(self):
        tok = self.token()
        _key, vid = self.venue()
        for lang in ("ro", "en"):
            r = self.req("POST", f"{P}/venues/{vid}/plan?lang={lang}", headers=self.h(tok), body={"plan": "brand", "months": 1})
            self.assertEqual(r.json()["message"], i18n.tr(lang, "admin.err_idem_missing"))
            r = self.req("GET", f"{P}/me?lang={lang}")
            self.assertEqual(r.json()["message"], i18n.tr(lang, "admin.err_unauthorized"))


# =============================================================================== venues, usage, audit

class Venues(AdminCase):
    def test_search(self):
        tok = self.token("venues:read")
        _k1, v1 = self.venue("Club Jazz", "Brașov", "RO12345678")
        _k2, v2 = self.venue("Teatrul Mic", "Cluj-Napoca", "87654321")
        _k3, v3 = self.venue("Pub Brasovean", "Sibiu")

        def ids(qs):
            r = self.req("GET", f"{P}/venues{qs}", headers=self.h(tok))
            self.assertEqual(r.status, 200, r.text)
            return {v["venue_id"] for v in r.json()["venues"]}
        self.assertEqual(ids(""), {v1, v2, v3})
        self.assertEqual(ids("?q=brasov"), {v1, v3}, "accents and case are ignored: Brașov, Brasovean")
        self.assertEqual(ids("?city=BRAȘOV"), {v1})
        self.assertEqual(ids("?q=12345678"), {v1})
        self.assertEqual(ids("?cui=RO 8765 4321"), {v2})
        self.assertEqual(ids("?cui=ro12345678"), {v1})
        self.assertEqual(ids("?email=venue2@example.com"), {v2})
        self.assertEqual(ids("?q=VENUE3@EXAMPLE.COM"), {v3})
        self.assertEqual(ids(f"?q={v2}"), {v2})
        self.assertEqual(ids("?name=teatrul"), {v2})
        self.assertEqual(ids("?q=nothing-like-this"), set())
        self.grant(self.token(), v2, months=2)
        self.assertEqual(ids("?plan=active"), {v2})
        self.assertEqual(ids("?plan=basic"), {v1, v3})
        self.assertEqual(ids("?onboarding=active"), {v1, v2, v3})
        r = self.req("GET", f"{P}/venues?per_page=2&page=1", headers=self.h(tok)).json()
        self.assertEqual((len(r["venues"]), r["total"], r["has_more"]), (2, 3, True))
        r = self.req("GET", f"{P}/venues?per_page=2&page=2", headers=self.h(tok)).json()
        self.assertEqual((len(r["venues"]), r["has_more"]), (1, False))
        one = r["venues"][0]
        self.assertEqual(set(one), {"venue_id", "name", "owner_email", "city", "company_tax_id", "onboarding", "created_at",
                                    "plan"})
        audit = [a for a in self.audit_rows() if a["action"] == "venues.search"]
        self.assertTrue(audit)
        for a in audit:
            self.assertNotIn("@", a["details"], "search terms (emails) are never written to the audit log")
            self.assertNotIn("brasov", a["details"].lower())

    @legacy_prices()   # a 50 RON flat fee on the paid event, so the flat-fee figure is tested
    def test_detail_has_counts_and_fees_but_no_buyer_personal_data(self):
        key, vid = self.venue()
        hv = {"X-Venue-Key": key}
        evs = []
        for title in ("Free one", "Free two", "Paid three"):
            r = self.req("POST", "/api/events", headers=hv, body={"title": title, "starts_at": STARTS, "capacity": 50,
                                                                 "price_bani": 3000})
            evs.append(r.json()["id"])
            self.assertEqual(self.req("POST", f"/api/events/{evs[-1]}/publish", headers=hv).status, 200)
        self.req("POST", "/api/events", headers=hv, body={"title": "Draft", "starts_at": STARTS, "capacity": 50,
                                                          "price_bani": 3000})
        r = self.req("POST", "/api/checkout", body={"event_id": evs[2], "email": "buyer@example.com", "qty": 2,
                                                     "idempotency_key": "buy-0000001", **BUYER})
        oid = r.json()["order_id"]
        self.assertEqual(self.req("POST", f"/api/test-payments/{oid}/complete").status, 200)
        tok = self.token("venues:read")
        r = self.req("GET", f"{P}/venues/{vid}", headers=self.h(tok))
        self.assertEqual(r.status, 200, r.text)
        d = r.json()
        self.assertEqual(d["events"], {"total": 4, "published": 3, "draft": 1, "cancelled": 0, "upcoming": 3})
        self.assertEqual(d["tickets"], {"sold": 2, "scanned": 0})
        self.assertEqual(d["venue"]["onboarding"], "active")
        self.assertTrue(d["venue"]["payout_linked"])
        self.assertNotIn("payout_account", json.dumps(d))
        self.assertNotIn("acct_", json.dumps(d))
        dash = self.req("GET", "/api/venues/me/dashboard", headers=hv).json()
        m = d["this_month"]
        self.assertEqual(m["total_due_bani"], dash["month_total_due_bani"], "the same figure the venue sees")
        self.assertEqual(m["billable_tickets"], dash["month_tickets"])
        self.assertEqual((m["tickets_sold"], m["gross_bani"], m["events_published"]), (2, 6000, 3))
        self.assertGreater(m["commission_bani"], 0)
        self.assertEqual(m["flat_fees_bani"], 5000)
        text = r.text
        for personal in ("buyer@example.com", BUYER["name"], "Popescu", "+40722", "0722"):
            self.assertNotIn(personal, text)
        r = self.req("GET", f"{P}/venues/no-such-venue", headers=self.h(tok))
        self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))

    def test_usage_per_month(self):
        key, vid = self.venue()
        hv = {"X-Venue-Key": key}
        ev = self.req("POST", "/api/events", headers=hv, body={"title": "Show", "starts_at": STARTS, "capacity": 50,
                                                               "price_bani": 5000}).json()["id"]
        self.req("POST", f"/api/events/{ev}/publish", headers=hv)
        oid = self.req("POST", "/api/checkout", body={"event_id": ev, "email": "buyer@example.com", "qty": 3,
                                                       "idempotency_key": "buy-0000002", **BUYER}).json()["order_id"]
        self.req("POST", f"/api/test-payments/{oid}/complete")
        _k2, _v2 = self.venue("Quiet")
        tok = self.token("usage:read")
        r = self.req("GET", f"{P}/usage?month=2030-03", headers=self.h(tok))
        self.assertEqual(r.status, 200, r.text)
        u = r.json()
        self.assertEqual(u["month"], "2030-03")
        self.assertEqual([v["venue_id"] for v in u["venues"]], [vid], "only venues with activity")
        row = u["venues"][0]
        self.assertEqual((row["tickets_sold"], row["gross_bani"], row["events_published"]), (3, 15000, 1))
        order = self.engine.get_order(oid)
        self.assertEqual((row["buyer_fees_bani"], row["commission_bani"]), (order["buyer_fee_bani"], order["commission_bani"]))
        self.assertEqual(row["total_due_bani"], row["commission_bani"] + row["flat_fees_bani"])
        self.assertEqual(u["totals"]["gross_bani"], 15000)
        self.assertEqual(self.req("GET", f"{P}/usage", headers=self.h(tok)).json()["month"], "2030-03", "default: this month")
        empty = self.req("GET", f"{P}/usage?month=2030-04", headers=self.h(tok)).json()
        self.assertEqual((empty["venues"], empty["totals"]["total_due_bani"]), ([], 0))
        self.assertNotIn("buyer@example.com", r.text)

    def test_expiring(self):
        tok = self.token()
        _k1, soon = self.venue("Soon")
        _k2, later = self.venue("Later")
        self.grant(tok, soon, until=(self.today() + timedelta(days=5)).isoformat())
        self.grant(tok, later, months=6)
        r = self.req("GET", f"{P}/plans/expiring?days=7", headers=self.h(tok)).json()
        self.assertEqual([(v["venue_id"], v["days_left"]) for v in r["venues"]], [(soon, 5)])
        r = self.req("GET", f"{P}/plans/expiring?days=365", headers=self.h(tok)).json()
        self.assertEqual([v["venue_id"] for v in r["venues"]], [soon, later], "soonest first")
        self.assertEqual(self.req("GET", f"{P}/plans/expiring?days=4", headers=self.h(tok)).json()["venues"], [])


class AuditLog(AdminCase):
    def test_every_successful_call_writes_one_audit_row(self):
        tok = self.token()
        _key, vid = self.venue()
        hid = self.hook(tok)["webhook"]["id"]
        calls = [("GET", f"{P}/me", None, {}, "me"),
                 ("GET", f"{P}/venues", None, {}, "venues.search"),
                 ("GET", f"{P}/venues/{vid}", None, {}, "venues.read"),
                 ("POST", f"{P}/venues/{vid}/plan", {"plan": "brand", "months": 1}, {"Idempotency-Key": "audit-key-1"},
                  "plan.grant"),
                 ("DELETE", f"{P}/venues/{vid}/plan", None, {}, "plan.revoke"),
                 ("GET", f"{P}/plans/expiring", None, {}, "plans.expiring"),
                 ("GET", f"{P}/usage", None, {}, "usage.read"),
                 ("GET", f"{P}/audit", None, {}, "audit.read"),
                 ("GET", f"{P}/webhooks", None, {}, "webhooks.list"),
                 ("DELETE", f"{P}/webhooks/{hid}", None, {}, "webhook.remove")]
        for method, path, body, extra, action in calls:
            n = len(self.audit_rows())
            r = self.req(method, path, headers=self.h(tok, **extra), body=body, ip="203.0.113.50")
            self.assertLess(r.status, 300, (path, r.text))
            rows = self.audit_rows()
            self.assertEqual(len(rows), n + 1, path)
            last = rows[-1]
            self.assertEqual((last["action"], last["source"]), (action, "token"), path)
            self.assertIsNotNone(last["token_id"])
            self.assertIsNotNone(last["admin_id"])
            self.assertRegex(last["ip_hash"], r"^[0-9a-f]{64}$")
            self.assertNotIn("203.0.113.50", json.dumps(last))
        for a in self.audit_rows():
            self.assertNotIn("@", a["details"], a)
            self.assertNotIn("kva_", a["details"], a)
            self.assertNotIn("whsec_", a["details"], a)
        used = self.conn.execute("SELECT last_used_at FROM admin_tokens").fetchone()[0]
        self.assertIsNotNone(used)
        r = self.req("GET", f"{P}/audit?per_page=3&action=plan.grant", headers=self.h(tok)).json()
        self.assertEqual([e["action"] for e in r["entries"]], ["plan.grant"])
        self.assertEqual(r["entries"][0]["target"], vid)
        self.assertEqual(r["entries"][0]["token_name"], "CRM")
        self.assertEqual(r["entries"][0]["details"]["action"], "granted")
        r = self.req("GET", f"{P}/audit?per_page=2&page=1", headers=self.h(tok)).json()
        self.assertEqual((len(r["entries"]), r["has_more"]), (2, True))
        self.assertGreater(r["entries"][0]["id"], r["entries"][1]["id"], "newest first")


class LegacyEnvToken(AdminCase):
    env_extra = {"KRONVENUE_ADMIN_TOKEN": "legacy-directory-editor-token-0001"}

    def test_the_environment_token_is_a_legacy_superuser_and_is_audited(self):
        _key, vid = self.venue()
        h = self.h(self.env_extra["KRONVENUE_ADMIN_TOKEN"])
        r = self.req("GET", f"{P}/me", headers=h)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual((r.json()["source"], r.json()["role"], r.json()["legacy_env_token"]), ("env-token", "superuser", True))
        self.assertEqual(sorted(r.json()["scopes"]), sorted(admin_auth.SCOPES))
        r = self.grant(self.env_extra["KRONVENUE_ADMIN_TOKEN"], vid, months=2)
        self.assertEqual(r.status, 200, r.text)
        rows = self.audit_rows()
        self.assertEqual([(a["source"], a["action"]) for a in rows[-2:]], [("env-token", "me"), ("env-token", "plan.grant")])
        self.assertIsNone(rows[-1]["token_id"])
        for wrong in ("legacy-directory-editor-token-000", "legacy-directory-editor-token-00011", ""):
            self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(wrong)).status, 401, wrong)
        self.assertEqual(self.req("GET", "/admin").status, 200)

    def test_a_short_environment_token_is_never_accepted(self):
        for value in ("short-token", "", "   " * 10):
            self.assertFalse(admin_auth.env_token_ok({"KRONVENUE_ADMIN_TOKEN": value}, value), value)
        self.assertFalse(admin_auth.env_token_ok({}, "anything-at-all-here-0000"))


# =============================================================================== the Brand plan

class Plans(AdminCase):
    def test_grant_is_idempotent(self):
        tok = self.token()
        self.hook(tok)
        _key, vid = self.venue()
        before_out = len(self.outbox())
        r1 = self.grant(tok, vid, key="crm-order-000123", months=2)
        self.assertEqual(r1.status, 200, r1.text)
        self.assertEqual(r1.json()["action"], "granted")
        self.assertEqual(r1.json()["plan"]["brand_until"], "2030-05-09")
        r2 = self.grant(tok, vid, key="crm-order-000123", months=2)
        self.assertEqual((r2.status, r2.text), (200, r1.text))
        self.assertEqual(r2.headers.get("idempotent-replayed"), "true")
        self.assertEqual(whitelabel.current(self.db, vid, on=self.today())[1].until, date(2030, 5, 9), "applied once")
        grants = [a for a in self.audit_rows() if a["action"] == "plan.grant"]
        self.assertEqual([json.loads(a["details"]).get("replayed") for a in grants], [None, True])
        self.assertEqual(len([o for o in self.outbox() if o["event_type"] == "plan.granted"]), 1)
        self.assertEqual(len(self.outbox()), before_out + 1)
        r3 = self.grant(tok, vid, key="crm-order-000123", months=3)
        self.assertEqual((r3.status, r3.json()["error"]), (409, "idempotency_conflict"))
        other = self.token(name="other")
        r4 = self.grant(other, vid, key="crm-order-000123", months=1)
        self.assertEqual((r4.status, r4.json()["action"]), (200, "extended"), "keys are per token")
        for headers in ({}, {"Idempotency-Key": "short"}, {"Idempotency-Key": "bad key with spaces"}):
            r = self.req("POST", f"{P}/venues/{vid}/plan", headers=self.h(tok, **headers), body={"plan": "brand", "months": 1})
            self.assertEqual((r.status, r.json()["field"]), (400, "Idempotency-Key"), headers)

    def test_extension_arithmetic_month_ends_and_leap_years(self):
        tok = self.token(days=365)
        _key, vid = self.venue()

        def until():
            return whitelabel.current(self.db, vid, on=self.today())[1].until

        self.assertEqual(self.grant(tok, vid, months=1).json()["plan"]["brand_until"], "2030-04-09")
        r = self.grant(tok, vid, months=1).json()
        self.assertEqual((r["action"], r["plan"]["brand_until"], r["previous"]["brand_until"]),
                         ("extended", "2030-05-09", "2030-04-09"), "extends from the current end, not from today")
        self.req("DELETE", f"{P}/venues/{vid}/plan", headers=self.h(tok))
        self.set_day(2031, 1, 31)
        tok = self.token(days=365, name="2031")
        self.assertEqual(self.grant(tok, vid, months=1).json()["plan"]["brand_until"], "2031-02-27")
        self.req("DELETE", f"{P}/venues/{vid}/plan", headers=self.h(tok))
        self.set_day(2032, 1, 31)
        tok = self.token(days=365, name="2032")
        self.assertEqual(self.grant(tok, vid, months=1).json()["plan"]["brand_until"], "2032-02-28", "leap year")
        self.req("DELETE", f"{P}/venues/{vid}/plan", headers=self.h(tok))
        self.set_day(2032, 1, 10)
        self.assertEqual(self.grant(tok, vid, until="2032-01-30").json()["plan"]["brand_until"], "2032-01-30")
        r = self.grant(tok, vid, months=1).json()
        self.assertEqual(r["plan"]["brand_until"], "2032-02-28", "from 31 January 2032: 29 February is the first day after")
        self.assertEqual(self.grant(tok, vid, months=1).json()["plan"]["brand_until"], "2032-03-28")
        self.assertEqual(self.grant(tok, vid, months=12).json()["plan"]["brand_until"], "2033-03-28")
        self.assertEqual(until(), date(2033, 3, 28))
        self.assertEqual(self.grant(tok, vid, until="2034-12-31").json()["action"], "extended")
        self.assertEqual(until(), date(2034, 12, 31))
        r = self.grant(tok, vid, until="2034-06-30")
        self.assertEqual((r.status, r.json()["error"]), (409, "plan_conflict"), "until never shortens an active plan")
        self.assertIn("2034-12-31", r.json()["message"])
        self.assertEqual(until(), date(2034, 12, 31))

    def test_a_refused_change_leaves_nothing_behind(self):
        tok = self.token()
        self.hook(tok)
        _key, vid = self.venue()
        self.grant(tok, vid, months=3)
        out, audit = len(self.outbox()), len(self.audit_rows())
        idem = self.conn.execute("SELECT COUNT(*) FROM admin_idempotency").fetchone()[0]
        r = self.grant(tok, vid, key="retry-key-0001", until=self.today().isoformat())
        self.assertEqual(r.status, 409)
        self.assertEqual((len(self.outbox()), len(self.audit_rows())), (out, audit))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM admin_idempotency").fetchone()[0], idem)
        r = self.grant(tok, vid, key="retry-key-0001", months=1)
        self.assertEqual(r.status, 200, "the key of a refused request is still free")

    def test_strict_body(self):
        tok = self.token()
        _key, vid = self.venue()
        too_far = (whitelabel.add_months(self.today(), 120) + timedelta(days=1)).isoformat()
        for body, field in (({"plan": "brand", "months": 1, "extra": 1}, "extra"), ({"plan": "basic", "months": 1}, "plan"),
                            ({"months": 1}, "plan"), ({"plan": "brand"}, "months"),
                            ({"plan": "brand", "months": 1, "until": "2031-01-01"}, "months"),
                            ({"plan": "brand", "months": 0}, "months"), ({"plan": "brand", "months": 37}, "months"),
                            ({"plan": "brand", "months": True}, "months"), ({"plan": "brand", "months": "3"}, "months"),
                            ({"plan": "brand", "months": 1.5}, "months"),
                            ({"plan": "brand", "until": "2030-03-09"}, "until"), ({"plan": "brand", "until": too_far}, "until"),
                            ({"plan": "brand", "until": "2030-02-30"}, "until"), ({"plan": "brand", "until": "tomorrow"}, "until"),
                            ({"plan": "brand", "until": 20301231}, "until"),
                            ({"plan": "brand", "months": 1, "note": "x" * 201}, "note"),
                            ({"plan": "brand", "months": 1, "note": 5}, "note")):
            r = self.req("POST", f"{P}/venues/{vid}/plan", headers=self.h(tok, **{"Idempotency-Key": f"k-{uuid.uuid4()}"}),
                         body=body)
            self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, "bad_input", field), body)
        r = self.req("POST", f"{P}/venues/{vid}/plan", headers=self.h(tok, **{"Idempotency-Key": "k-raw-000001"}),
                     raw=b'{"plan":"brand","months":1}')
        self.assertEqual(r.status, 415)
        r = self.req("POST", f"{P}/venues/{vid}/plan", headers=self.h(tok, **{"Idempotency-Key": "k-raw-000002"}),
                     raw=b"[1]", ctype="application/json")
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_json"))
        self.assertEqual(self.grant(tok, "no-such-venue").status, 404)
        self.assertEqual(self.grant(tok, vid, until=self.today().isoformat()).json()["plan"]["brand_until"],
                         self.today().isoformat(), "today is a valid last day")
        self.assertFalse(whitelabel.current(self.db, vid, on=self.today() + timedelta(days=1))[1].active)

    def test_revoke_falls_back_to_basic(self):
        tok = self.token()
        self.hook(tok)
        key, vid = self.venue()
        self.grant(tok, vid, months=6)
        plan_url = "/api/venues/me/site/plan"
        self.assertTrue(self.req("GET", plan_url, headers={"X-Venue-Key": key}).json()["active"])
        r = self.req("DELETE", f"{P}/venues/{vid}/plan", headers=self.h(tok))
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual((r.json()["action"], r.json()["plan"]["plan"], r.json()["previous"]["active"]), ("revoked", "basic", True))
        self.assertFalse(self.req("GET", plan_url, headers={"X-Venue-Key": key}).json()["active"], "the app sees it at once")
        self.assertEqual(whitelabel.current(self.db, vid, on=self.today())[1], whitelabel.PlanState("basic", None, False))
        r = self.req("DELETE", f"{P}/venues/{vid}/plan", headers=self.h(tok))
        self.assertEqual(r.json()["action"], "unchanged")
        self.assertEqual([o["event_type"] for o in self.outbox() if o["event_type"].startswith("plan.")],
                         ["plan.granted", "plan.revoked"], "an unchanged revoke sends nothing")
        r1 = self.req("DELETE", f"{P}/venues/{vid}/plan", headers=self.h(tok, **{"Idempotency-Key": "cancel-0000001"}))
        r2 = self.req("DELETE", f"{P}/venues/{vid}/plan", headers=self.h(tok, **{"Idempotency-Key": "cancel-0000001"}))
        self.assertEqual((r2.text, r2.headers.get("idempotent-replayed")), (r1.text, "true"))
        self.assertEqual(self.req("DELETE", f"{P}/venues/nope/plan", headers=self.h(tok)).status, 404)


# =============================================================================== webhooks

class Webhooks(AdminCase):
    def test_signing_and_verification(self):
        body = b'{"type":"plan.granted"}'
        now = 1_900_000_000
        header = wh.sign("whsec_test", now, body)
        self.assertRegex(header, r"^t=1900000000,v1=[0-9a-f]{64}$")
        self.assertTrue(wh.verify("whsec_test", header, body, now))
        self.assertTrue(wh.verify("whsec_test", header, body, now + 300))
        self.assertFalse(wh.verify("whsec_test", header, body, now + 301), "replay window")
        self.assertFalse(wh.verify("whsec_test", header, body, now - 301))
        self.assertFalse(wh.verify("whsec_other", header, body, now))
        self.assertFalse(wh.verify("whsec_test", header, body + b" ", now))
        self.assertFalse(wh.verify("whsec_test", header.replace("t=1900000000", "t=1900000001"), body, now))
        self.assertFalse(wh.verify("whsec_test", "v1=" + header.split("v1=")[1], body, now))
        self.assertFalse(wh.verify("whsec_test", None, body, now))
        rotated = header + "," + wh.sign("whsec_new", now, body).split(",")[1]
        self.assertTrue(wh.verify("whsec_new", rotated, body, now), "two signatures during a rotation")
        # the Python example printed in docs/ADMIN-API.md is executed as printed
        doc = (ROOT / "docs" / "ADMIN-API.md").read_text(encoding="utf-8")
        block = next(b for b in re.findall(r"```python\n(.*?)```", doc, re.S) if "def verify_kronvenue" in b)
        scope: dict = {}
        exec(compile(block, "ADMIN-API.md", "exec"), scope)
        fresh = wh.sign("whsec_doc", int(time.time()), body)
        self.assertTrue(scope["verify_kronvenue"]("whsec_doc", fresh, body))
        self.assertFalse(scope["verify_kronvenue"]("whsec_doc", fresh, body + b"x"))
        self.assertFalse(scope["verify_kronvenue"]("whsec_doc", wh.sign("whsec_doc", int(time.time()) - 400, body), body))

    REFUSED = ("http://crm.example.com/hooks", "https://127.0.0.1/hooks", "https://10.1.2.3/hooks",
               "https://169.254.169.254/latest/meta-data", "https://[::1]/hooks", "https://[::ffff:127.0.0.1]/x",
               "https://[fd00:ec2::254]/x", "https://192.168.0.10/x", "https://172.16.5.5/x", "https://100.64.0.1/x",
               "https://0.0.0.0/x", "https://localhost/x", "https://crm.localhost/x", "https://printer.local/x",
               "https://user:pw@crm.example.com/x", "https://crm.example.com@10.0.0.1/x", "https://2130706433/x",
               "https://0x7f000001/x", "https://127.1/x", "ftp://crm.example.com/x", "https://crm.example.com/x#frag",
               "https:///nohost", "https://crm.example.com:99999/x", "https://crm.example.com./x", "javascript:alert(1)",
               "https://crm example.com/x", "https://224.0.0.1/x", "https://[fe80::1]/x", " https://crm.example.com/x")

    def test_ssrf_refusals(self):
        for url in self.REFUSED:
            with self.assertRaises(wh.WebhookError, msg=url):
                wh.check_url(url)
        for url in ("https://crm.example.com/kronvenue/hooks", "https://crm.example.com:8443/h?x=1", "https://8.8.8.8/h",
                    "https://[2001:4860:4860::8888]/h"):
            self.assertEqual(wh.check_url(url), url)
        tok = self.token()
        for url in self.REFUSED[:8]:
            r = self.req("POST", f"{P}/webhooks", headers=self.h(tok), body={"url": url})
            self.assertEqual((r.status, r.json()["field"]), (400, "url"), url)
        r = self.req("POST", f"{P}/webhooks", headers=self.h(tok), body={"url": "https://crm.example.com/h", "events": ["x"]})
        self.assertEqual((r.status, r.json()["field"]), (400, "events"))
        self.assertEqual(wh.list_endpoints(self.conn), [])

    def test_names_are_resolved_and_every_address_must_be_public(self):
        for ips in (("10.0.0.5",), ("127.0.0.1",), ("169.254.169.254",), ("::1",), ("8.8.8.8", "192.168.1.1"),
                    ("::ffff:10.0.0.1",), ("2002:7f00:0001::1",)):
            with self.assertRaises(wh.ResolveError, msg=ips):
                wh.resolve_public("crm.example.com", 443, resolver_for(*ips))
        self.assertEqual(wh.resolve_public("crm.example.com", 443, resolver_for("8.8.8.8", "8.8.4.4")), "8.8.8.8")

        def fails(*a, **k):
            raise OSError("no such host")
        with self.assertRaises(wh.ResolveError):
            wh.resolve_public("crm.example.com", 443, fails)
        # the transport refuses BEFORE any connection is opened, and connects to the address it checked
        with mock.patch("socket.create_connection", side_effect=AssertionError("no connection may be opened")):
            with self.assertRaises(wh.ResolveError):
                wh.https_transport("https://crm.example.com/h", b"{}", {}, resolver=resolver_for("10.0.0.5"))
            with self.assertRaises(wh.WebhookError):
                wh.https_transport("http://crm.example.com/h", b"{}", {}, resolver=resolver_for("8.8.8.8"))
        with mock.patch("socket.create_connection", side_effect=OSError("stop here")) as conn:
            with self.assertRaises(OSError):
                wh.https_transport("https://crm.example.com:8443/h", b"{}", {}, resolver=resolver_for("8.8.8.8"))
        self.assertEqual(conn.call_args[0][0], ("8.8.8.8", 8443), "pinned to the checked address (no second lookup)")

    def test_delivery_is_signed_and_retried_with_backoff_then_dead(self):
        tok = self.token()
        reg = self.hook(tok)
        secret = reg["secret"]
        self.assertRegex(secret, r"^whsec_[0-9a-f]{64}$")
        self.assertNotIn(secret, json.dumps([dict(r) for r in self.conn.execute("SELECT * FROM webhook_endpoints")]),
                         "the secret is derived, never stored")
        _key, vid = self.venue()                     # venue.created + venue.activated
        self.grant(tok, vid, months=1)               # plan.granted
        rows = self.outbox()
        self.assertEqual([r["event_type"] for r in rows], ["venue.created", "venue.activated", "plan.granted"])
        # 1. one delivery that works: signature, headers, body
        ok = FakeTransport(200, 204, 200)
        stats = wh.deliver_due(self.conn, MASTER, now_fn=lambda: self.clock.t, transport=ok)
        self.assertEqual(stats, {"delivered": 3, "retry": 0, "dead": 0})
        url, body, headers = ok.calls[2]
        self.assertEqual(url, "https://crm.example.com/kronvenue/hooks")
        self.assertTrue(wh.verify(secret, headers["KronVenue-Signature"], body, self.clock.t))
        payload = json.loads(body)
        self.assertEqual((payload["type"], headers["KronVenue-Event"], payload["data"]["venue_id"]),
                         ("plan.granted", "plan.granted", vid))
        self.assertEqual(payload["data"]["brand_until"], "2030-04-09")
        self.assertEqual(headers["KronVenue-Event-Id"], payload["id"])
        for text in (body.decode(), json.dumps(headers)):
            self.assertNotIn("kva_", text)
            self.assertNotIn(secret, text)
        self.assertEqual(wh.deliver_due(self.conn, MASTER, now_fn=lambda: self.clock.t, transport=ok)["delivered"], 0)
        # 2. failures: 500, a network error, a redirect (never followed) ... backoff 60, 120, 240 ... then dead
        self.req("DELETE", f"{P}/venues/{vid}/plan", headers=self.h(tok))
        bad = FakeTransport(500, OSError("reset"), 302, 503, 500, 500, 500, 500, 200)
        expected_errors = ["HTTP 500", "OSError", "HTTP 302 (redirect not followed)"]
        for attempt in range(1, wh.MAX_ATTEMPTS + 1):
            stats = wh.deliver_due(self.conn, MASTER, now_fn=lambda: self.clock.t, transport=bad)
            row = self.conn.execute("SELECT * FROM webhook_outbox WHERE event_type = 'plan.revoked'").fetchone()
            self.assertEqual(row["attempts"], attempt)
            if attempt <= 3:
                self.assertEqual(row["last_error"], expected_errors[attempt - 1])
            if attempt < wh.MAX_ATTEMPTS:
                self.assertEqual(stats, {"delivered": 0, "retry": 1, "dead": 0})
                wait = wh.backoff(attempt)
                self.assertEqual(wait, min(wh.BACKOFF_CAP, 60 * 2 ** (attempt - 1)))
                self.assertEqual(row["next_attempt_at"], admin_auth.iso(self.clock.t + wait))
                self.clock.t += wait - 1
                self.assertEqual(wh.deliver_due(self.conn, MASTER, now_fn=lambda: self.clock.t, transport=bad)["retry"], 0,
                                 "not before its time")
                self.clock.t += 1
            else:
                self.assertEqual(stats, {"delivered": 0, "retry": 0, "dead": 1})
                self.assertEqual(row["status"], "dead")
        self.assertEqual(len(bad.calls), wh.MAX_ATTEMPTS)
        self.clock.t += 10 * 86400
        self.assertEqual(wh.deliver_due(self.conn, MASTER, now_fn=lambda: self.clock.t, transport=bad)["delivered"], 0,
                         "a dead delivery is never sent again")
        listed = self.req("GET", f"{P}/webhooks", headers=self.h(self.token(name="later", days=30))).json()["webhooks"][0]
        self.assertEqual((listed["delivered"], listed["dead"], listed["pending"]), (3, 1, 0))

    def test_a_bad_url_is_dead_at_once_and_a_leased_row_is_not_sent_twice(self):
        tok = self.token()
        self.hook(tok)
        _key, vid = self.venue()
        rows = self.outbox()
        self.conn.execute("UPDATE webhook_outbox SET lease_until = ? WHERE id = ?",
                          (admin_auth.iso(self.clock.t + 60), rows[0]["id"]))
        t = FakeTransport()
        wh.deliver_due(self.conn, MASTER, now_fn=lambda: self.clock.t, transport=t)
        self.assertEqual(len(t.calls), 1, "the leased row is skipped while another run holds it")
        self.grant(tok, vid)

        def refused(url, body, headers):
            raise wh.WebhookError("only https URLs are allowed")
        stats = wh.deliver_due(self.conn, MASTER, now_fn=lambda: self.clock.t, transport=refused)
        self.assertEqual(stats["dead"], 1)

        def resolves_badly(url, body, headers):
            raise wh.ResolveError("the host resolves to an address that is not public")
        self.req("DELETE", f"{P}/venues/{vid}/plan", headers=self.h(tok))
        self.assertEqual(wh.deliver_due(self.conn, MASTER, now_fn=lambda: self.clock.t, transport=resolves_badly)["retry"], 1,
                         "DNS can change: retried")

    def test_venue_events_are_queued_once(self):
        tok = self.token()
        self.assertEqual(self.outbox(), [])
        self.venue("Before")                      # no endpoint yet: nothing is queued
        self.assertEqual(self.outbox(), [])
        self.hook(tok, events=["venue.created", "venue.activated"])
        r = self.req("POST", "/api/venues", body={"owner_email": "newvenue@example.com"})
        key = r.json()["api_key"]
        self.assertEqual([o["event_type"] for o in self.outbox()], ["venue.created"])
        hv = {"X-Venue-Key": key}
        profile = {"name": "Club Nou", "address": "Str. 2", "city": "Brașov", "capacity": 80, "company_tax_id": "RO9911"}
        self.req("PUT", "/api/venues/me/profile", headers=hv, body=profile)
        self.assertEqual(len(self.outbox()), 1, "not active yet")
        self.req("POST", "/api/venues/me/payout", headers=hv, body={"account_ref": "acct_new"})
        self.req("PUT", "/api/venues/me/profile", headers=hv, body=profile)
        events = [o["event_type"] for o in self.outbox()]
        self.assertEqual(events, ["venue.created", "venue.activated"], "activated once, however often it is saved")
        data = json.loads(self.outbox()[1]["payload"])["data"]
        self.assertEqual((data["name"], data["onboarding"], data["owner_email"]), ("Club Nou", "active", "newvenue@example.com"))
        _k, vid = self.venue("Later")
        self.grant(tok, vid)
        self.assertNotIn("plan.granted", [o["event_type"] for o in self.outbox()], "not subscribed")
        self.assertEqual(self.req("POST", "/api/venues", body={"owner_email": "bad"}).status, 400, "the routes answer as before")

    def test_notify_sends_the_expiry_notices_7_and_1_days_before(self):
        tok = self.token(days=60)
        self.hook(tok, events=["plan.expiring"])
        _key, vid = self.venue()
        last = self.today() + timedelta(days=9)
        self.grant(tok, vid, until=last.isoformat())

        def run():
            out = io.StringIO()
            self.assertEqual(notify.main(["--db", self.db], out=out, clock=lambda: self.clock.t), 0, out.getvalue())
            return [json.loads(o["payload"])["data"] for o in self.outbox() if o["event_type"] == "plan.expiring"]
        self.assertEqual(run(), [], "9 days left: nothing yet")
        self.clock.t += 2 * 86400
        self.assertEqual([(d["days_left"], d["notice_days"]) for d in run()], [(7, 7)])
        self.assertEqual(len(run()), 1, "once")
        self.clock.t += 3 * 86400
        self.assertEqual(len(run()), 1, "4 days left: still only the 7-day notice")
        self.clock.t += 3 * 86400
        notices = run()
        self.assertEqual([(d["days_left"], d["notice_days"]) for d in notices], [(7, 7), (1, 1)])
        self.assertEqual(notices[1]["brand_until"], last.isoformat())
        self.clock.t += 86400
        self.assertEqual(len(run()), 2, "the last day itself sends nothing more")
        self.grant(tok, vid, months=1)                         # extended: new last day, new notices later
        self.clock.t += 24 * 86400
        self.assertEqual(len(run()), 3)
        out = io.StringIO()
        self.assertEqual(notify.main(["--db", os.path.join(self._tmp.name, "typo.db")], out=out), 1)
        self.assertFalse(os.path.exists(os.path.join(self._tmp.name, "typo.db")))

    def test_the_delivery_script(self):
        tok = self.token()
        self.hook(tok)
        self.venue()
        env = {"TICKET_MASTER_SECRET": MASTER.decode(), "KRONVENUE_DB": self.db}
        fake = FakeTransport(200, 500)
        out = io.StringIO()
        self.assertEqual(deliver_webhooks.main([], out=out, transport=fake, clock=lambda: self.clock.t, env=env), 0)
        self.assertEqual(out.getvalue().strip(), "delivered 1, to retry 1, dead 0")
        out = io.StringIO()
        self.assertEqual(deliver_webhooks.main([], out=out, transport=fake, env={"KRONVENUE_DB": self.db}), 1)
        self.assertIn("TICKET_MASTER_SECRET", out.getvalue())
        self.assertEqual(deliver_webhooks.main(["--limit", "0"], out=io.StringIO(), env=env), 2)

    def test_removing_an_endpoint_drops_its_pending_deliveries(self):
        tok = self.token()
        hid = self.hook(tok)["webhook"]["id"]
        self.venue()
        self.assertEqual(self.req("DELETE", f"{P}/webhooks/{hid}", headers=self.h(tok)).status, 200)
        self.assertEqual({o["status"] for o in self.outbox()}, {"dead"})
        self.assertEqual(self.req("DELETE", f"{P}/webhooks/{hid}", headers=self.h(tok)).status, 404)
        self.assertEqual(self.req("DELETE", f"{P}/webhooks/{uuid.uuid4()}", headers=self.h(tok)).status, 404)
        self.venue("After")
        self.assertEqual({o["status"] for o in self.outbox()}, {"dead"}, "nothing new is queued")

    def test_at_most_ten_endpoints(self):
        tok = self.token()
        for _ in range(wh.MAX_ENDPOINTS):
            self.hook(tok)
        r = self.req("POST", f"{P}/webhooks", headers=self.h(tok), body={"url": "https://crm.example.com/h"})
        self.assertEqual((r.status, r.json()["error"]), (409, "too_many_webhooks"))


# =============================================================================== the command line

class Cli(AdminCase):
    def setUp(self):
        super().setUp()
        self.clock.t = time.time()               # the commands use the real clock

    def run_admin(self, *args):
        out = io.StringIO()
        return admin.main(["--db", self.db, *args], out=out), out.getvalue()

    def count(self, table):
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_nothing_is_written_without_yes(self):
        self.assertEqual(self.run_admin("create-superuser", "--email", OWNER, "--yes")[0], 0)
        tid_before = self.count("admin_tokens")
        _key, vid = self.venue()
        cases = (("create-superuser", "--email", "second@example.com"),
                 ("create-support", "--email", "desk@example.com"),
                 ("create-token", "--email", OWNER, "--name", "CRM", "--scopes", "venues:read", "--expires-days", "30"),
                 ("disable-user", "--email", OWNER))
        for args in cases:
            code, text = self.run_admin(*args)
            self.assertEqual(code, 2, (args, text))
            self.assertIn("Nothing changed", text)
            self.assertIn("--yes", text)
            self.assertNotIn("kva_", text)
        self.assertEqual((self.count("admin_users"), self.count("admin_tokens")), (1, tid_before))
        self.assertIsNone(self.conn.execute("SELECT disabled_at FROM admin_users").fetchone()[0])
        code, text = self.run_admin("create-token", "--email", OWNER, "--name", "CRM", "--scopes", "venues:read",
                                    "--expires-days", "30", "--yes")
        tid = self.conn.execute("SELECT id FROM admin_tokens").fetchone()[0]
        code, text = self.run_admin("revoke-token", tid)
        self.assertEqual(code, 2)
        self.assertIsNone(self.conn.execute("SELECT revoked_at FROM admin_tokens").fetchone()[0])
        code, text = self.run_admin("grant", vid, "--months", "1")
        self.assertEqual(code, 2)
        self.assertFalse(whitelabel.current(self.db, vid, on=self.today())[1].active)

    def test_superuser_and_token_end_to_end(self):
        code, text = self.run_admin("create-superuser", "--email", "Owner@Example.com", "--yes")
        self.assertEqual(code, 0, text)
        self.assertIn(OWNER, text)
        self.assertEqual(self.run_admin("create-superuser", "--email", OWNER, "--yes")[0], 1, "only once")
        code, text = self.run_admin("create-token", "--email", OWNER, "--name", "CRM", "--scopes",
                                    "venues:read,plans:write,usage:read", "--expires-days", "90", "--ip", "203.0.113.0/24",
                                    "--ip", "2001:db8::/32", "--yes")
        self.assertEqual(code, 0, text)
        tokens = re.findall(r"kva_[A-Za-z0-9_-]{43}", text)
        self.assertEqual(len(tokens), 1, "printed exactly once")
        tok = tokens[0]
        self.assertIn("shown ONCE", text)
        self.assertIn("secret store", text)
        self.assertIn("never in a chat, an email", text)
        stored = self.conn.execute("SELECT token_hash, scopes, ip_allowlist, expires_at FROM admin_tokens").fetchone()
        self.assertEqual(stored["token_hash"], hashlib.sha256(tok.encode()).hexdigest())
        self.assertEqual(json.loads(stored["ip_allowlist"]), ["203.0.113.0/24", "2001:db8::/32"])
        for args in (("list-tokens",), ("list-tokens", "--json"), ("list-users",)):
            code, listing = self.run_admin(*args)
            self.assertEqual(code, 0)
            self.assertNotIn(tok, listing)
            self.assertNotIn(stored["token_hash"], listing)
        self.assertIn("[live]", self.run_admin("list-tokens")[1])
        self.assertNotIn("token_hash", self.run_admin("list-tokens", "--json")[1])
        _key, vid = self.venue()
        r = self.grant(tok, vid, months=2, key="cli-flow-000001")
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(tok), ip="203.0.113.9").status, 200)
        self.assertEqual(r.status, 401, "the default test address is not in the allowlist")
        r = self.req("POST", f"{P}/venues/{vid}/plan", ip="203.0.113.9", body={"plan": "brand", "months": 2},
                     headers=self.h(tok, **{"Idempotency-Key": "cli-flow-000002"}))
        self.assertEqual(r.status, 200, r.text)
        tid = self.conn.execute("SELECT id FROM admin_tokens").fetchone()[0]
        code, text = self.run_admin("revoke-token", tid, "--yes")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.req("GET", f"{P}/me", headers=self.h(tok), ip="203.0.113.9").status, 401)
        self.assertIn("[revoked]", self.run_admin("list-tokens")[1])
        self.assertEqual(self.run_admin("revoke-token", tid, "--yes")[0], 1)
        self.run_admin("create-token", "--email", OWNER, "--name", "Page", "--scopes", "venues:read", "--expires-days", "7",
                       "--yes")
        code, text = self.run_admin("disable-user", "--email", OWNER, "--yes")
        self.assertEqual(code, 0, text)
        self.assertIn("1 token(s) revoked", text)
        self.assertIn("DISABLED", self.run_admin("list-users")[1])
        sources = {(a["source"], a["action"]) for a in self.audit_rows()}
        for action in ("user.create.superuser", "token.create", "token.revoke", "user.disable"):
            self.assertIn(("cli", action), sources)

    def test_refusals(self):
        self.run_admin("create-superuser", "--email", OWNER, "--yes")
        self.run_admin("create-support", "--email", "desk@example.com", "--yes")
        base = ("create-token", "--name", "CRM", "--expires-days", "30", "--yes")
        for args in (("create-superuser", "--email", "not-an-email", "--yes"),
                     (*base, "--email", OWNER, "--scopes", "venues:read,everything"),
                     (*base, "--email", OWNER, "--scopes", ","),
                     (*base, "--email", "desk@example.com", "--scopes", "plans:write"),
                     (*base, "--email", "nobody@example.com", "--scopes", "venues:read"),
                     (*base, "--email", OWNER, "--scopes", "venues:read", "--ip", "300.1.1.1"),
                     ("create-token", "--email", OWNER, "--name", "CRM", "--scopes", "venues:read", "--expires-days", "0",
                      "--yes"),
                     ("create-token", "--email", OWNER, "--name", "CRM", "--scopes", "venues:read", "--expires-days", "400"),
                     ("create-token", "--email", OWNER, "--name", "<script>", "--scopes", "venues:read", "--expires-days",
                      "3", "--yes"),
                     ("revoke-token", "no-such-id", "--yes"), ("disable-user", "--email", "nobody@example.com", "--yes"),
                     ("remove-webhook", "no-such-id", "--yes")):
            code, text = self.run_admin(*args)
            self.assertEqual(code, 1, (args, text))
            self.assertIn("Refused", text)
        self.assertEqual(self.count("admin_tokens"), 0)
        out = io.StringIO()
        missing = os.path.join(self._tmp.name, "typo.sqlite")
        self.assertEqual(admin.main(["--db", missing, "create-superuser", "--email", OWNER, "--yes"], out=out), 1)
        self.assertFalse(os.path.exists(missing), "a typo never creates a database")

    def test_operator_grant_and_revoke_are_audited_and_reach_the_crm(self):
        tok = self.token()
        self.hook(tok)
        _key, vid = self.venue()
        code, text = self.run_admin("grant", vid, "--months", "2", "--yes", "--note", "paid by bank transfer")
        self.assertEqual(code, 0, text)
        code, text = self.run_admin("revoke", vid, "--yes")
        self.assertEqual(code, 0, text)
        def cli_plans():
            return [(a["action"], json.loads(a["details"])["action"]) for a in self.audit_rows()
                    if a["source"] == "cli" and a["action"].startswith("plan.")]
        self.assertEqual(cli_plans(), [("plan.grant", "granted"), ("plan.revoke", "revoked")])
        for a in self.audit_rows():
            self.assertNotIn("bank transfer", a["details"], "the note is not copied into the audit log")
        events = [json.loads(o["payload"]) for o in self.outbox() if o["event_type"].startswith("plan.")]
        self.assertEqual([(e["type"], e["data"]["source"]) for e in events], [("plan.granted", "cli"), ("plan.revoked", "cli")])
        code, _ = self.run_admin("grant", "no-such-venue", "--months", "1", "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(len(cli_plans()), 2, "a refused grant is not audited")

    def test_operator_grant_works_on_a_database_without_admin_tables(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "plain.db")
        eng = Engine(path, MASTER)
        vid = eng.create_venue("plain@example.com")["venue_id"]
        eng.close()
        out = io.StringIO()
        self.assertEqual(admin.main(["--db", path, "grant", vid, "--months", "1", "--yes"], out=out), 0, out.getvalue())
        with sqlite3.connect(path) as c:
            self.assertEqual(c.execute("SELECT source, action FROM admin_audit").fetchall(), [("cli", "plan.grant")])
        out = io.StringIO()
        self.assertEqual(admin.main(["--db", path, "grant", vid, "--months", "0", "--yes"], out=out), 1)

    def test_webhook_commands(self):
        url = "https://crm.example.com/kronvenue/hooks"
        with mock.patch.dict(os.environ, {"TICKET_MASTER_SECRET": ""}):
            code, text = self.run_admin("add-webhook", "--url", url, "--yes")
            self.assertEqual(code, 1)
            self.assertIn("TICKET_MASTER_SECRET", text)
        with mock.patch.dict(os.environ, {"TICKET_MASTER_SECRET": MASTER.decode()}):
            self.assertEqual(self.run_admin("add-webhook", "--url", "http://crm.example.com/x", "--yes")[0], 1)
            self.assertEqual(self.run_admin("add-webhook", "--url", "https://10.0.0.1/x", "--yes")[0], 1)
            self.assertEqual(self.run_admin("add-webhook", "--url", url, "--events", "plan.nope", "--yes")[0], 1)
            code, text = self.run_admin("add-webhook", "--url", url, "--events", "plan.granted,plan.expiring")
            self.assertEqual(code, 2)
            self.assertEqual(wh.list_endpoints(self.conn), [])
            code, text = self.run_admin("add-webhook", "--url", url, "--events", "plan.granted,plan.expiring", "--yes")
            self.assertEqual(code, 0, text)
        secret = re.findall(r"whsec_[0-9a-f]{64}", text)
        self.assertEqual(len(secret), 1)
        ep = wh.list_endpoints(self.conn)[0]
        salt = self.conn.execute("SELECT secret_salt FROM webhook_endpoints").fetchone()[0]
        self.assertEqual(secret[0], wh.secret_for(MASTER, ep["id"], salt), "the same secret the deliveries sign with")
        self.assertEqual(ep["events"], ["plan.granted", "plan.expiring"])
        self.assertIn(url, self.run_admin("list-webhooks")[1])
        self.assertNotIn(secret[0], self.run_admin("list-webhooks")[1])
        self.assertEqual(self.run_admin("remove-webhook", ep["id"])[0], 2)
        self.assertEqual(self.run_admin("remove-webhook", ep["id"], "--yes")[0], 0)
        self.assertIn("REMOVED", self.run_admin("list-webhooks")[1])
        self.assertIn(("cli", "webhook.add"), {(a["source"], a["action"]) for a in self.audit_rows()})

    def test_the_script_runs_on_its_own(self):
        import subprocess
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "admin.py"), "--db", self.db, "create-superuser",
                            "--email", OWNER], capture_output=True, text=True, timeout=60, cwd=self._tmp.name, env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "admin.py"), "--db", self.db, "list-users"],
                           capture_output=True, text=True, timeout=60, cwd=self._tmp.name, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("No admin users", r.stdout)


# =============================================================================== documents and hygiene

class Hygiene(unittest.TestCase):
    FILES = ("kronvenue/admin_auth.py", "kronvenue/admin_cli.py", "kronvenue/admin_text.py", "kronvenue/admin_webhooks.py",
             "kronvenue/ext_admin.py", "kronvenue/web/static/admin.js", "kronvenue/web/static/admin.css",
             "scripts/notify.py", "scripts/deliver_webhooks.py", "docs/ADMIN-API.md", "migrations/008_admin.sql",
             "tests/test_admin.py")

    def test_only_example_com_addresses(self):
        for name in self.FILES:
            text = (ROOT / name).read_text(encoding="utf-8")
            for addr in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text):
                self.assertRegex(addr.lower().split("@", 1)[1], r"(^|\.)example\.com$", f"{name}: {addr}")

    def test_the_document_covers_every_route_and_command(self):
        doc = (ROOT / "docs" / "ADMIN-API.md").read_text(encoding="utf-8")
        for path in ("/me", "/venues", "/venues/{id}", "/venues/{id}/plan", "/plans/expiring", "/usage", "/audit",
                     "/webhooks", "/admin"):
            self.assertIn(path, doc)
        for cmd in admin_cli.COMMANDS:
            self.assertIn(cmd, doc, cmd)
        for event in wh.EVENTS:
            self.assertIn(event, doc)
        for scope in admin_auth.SCOPES:
            self.assertIn(scope, doc)
        self.assertIn("create-superuser --email owner@example.com --yes", doc)
        self.assertIn("KRONVENUE_ADMIN_TOKEN", doc)
        self.assertIn("Never paste a token", doc)
        self.assertNotRegex(doc, r"kva_[A-Za-z0-9_-]{43}", "no token-shaped value in the document")


if __name__ == "__main__":
    unittest.main()
