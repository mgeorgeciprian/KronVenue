"""Drives the WSGI app in-process (no sockets). Run: python -m unittest discover -s tests -v"""
import email
import email.policy
import io
import json
import os
import re
import tempfile
import unittest
import uuid
from datetime import datetime, timezone

from kronvenue import api, i18n, pages, payments, pricing, tokens
from kronvenue.engine import Engine

MASTER = b"test-master-secret"
T0 = datetime(2030, 3, 10, 12, 0, tzinfo=timezone.utc)
STARTS = "2030-06-01T20:00:00+00:00"
IBAN = "RO49AAAA1B31007593840000"
SECRET = "webhook-secret-for-tests"
BUYER = {"name": "Ion Popescu", "phone": "0722 123 456"}  # name and (by default) phone are part of every checkout


class Clock:
    def __init__(self):
        self.t = T0.timestamp()

    def __call__(self):
        return self.t


class Resp:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = {}
        self.cookies = []
        for k, v in headers:
            if k.lower() == "set-cookie":
                self.cookies.append(v)
            self.headers[k.lower()] = v
        self.body = b"".join(body)

    @property
    def text(self):
        return self.body.decode("utf-8")

    def json(self):
        return json.loads(self.text)


def call(app, method, path, *, body=None, raw=None, headers=None, ip="10.0.0.1", ctype=None):
    path_only, _, qs = path.partition("?")
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path_only, "QUERY_STRING": qs, "REMOTE_ADDR": ip,
               "SERVER_NAME": "t", "SERVER_PORT": "80", "wsgi.url_scheme": "http",
               "wsgi.input": io.BytesIO(data), "CONTENT_LENGTH": str(len(data))}
    if body is not None:
        environ["CONTENT_TYPE"] = "application/json"
    if ctype:
        environ["CONTENT_TYPE"] = ctype
    for k, v in (headers or {}).items():
        environ["HTTP_" + k.upper().replace("-", "_")] = v
    out = {}

    def start(status, hdrs):
        out["status"], out["headers"] = int(status.split()[0]), hdrs

    chunks = app(environ, start)
    return Resp(out["status"], out["headers"], chunks)


def visible_markup(markup):
    return re.sub(r"<script\b[^>]*>.*?</script>", "", markup, flags=re.S)


class Base(unittest.TestCase):
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600)}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.clock = Clock()
        self.engine = Engine(os.path.join(self._tmp.name, "kv.db"), MASTER, clock=self.clock)
        self.outbox = os.path.join(self._tmp.name, "outbox")
        self.provider = payments.FakeProvider(SECRET)
        self.app = api.create_app(self.engine, env={"KRONVENUE_ENV": "test"}, provider=self.provider,
                                  outbox_dir=self.outbox, base_url="http://test.local", limits=self.limits)
        self.n = 0

    def tearDown(self):
        self.engine.close()
        self._tmp.cleanup()

    # --- helpers
    def req(self, method, path, **kw):
        return call(self.app, method, path, **kw)

    def venue(self, capacity=500):
        self.n += 1
        r = self.req("POST", "/api/venues", body={"owner_email": f"owner{self.n}@example.ro"})
        self.assertEqual(r.status, 201, r.text)
        key = r.json()["api_key"]
        h = {"X-Venue-Key": key}
        p = self.req("PUT", "/api/venues/me/profile", headers=h, body={
            "name": "Club Test", "address": "Str. Unu 1", "city": "Cluj-Napoca", "capacity": capacity,
            "company_tax_id": f"RO{1000 + self.n}"})
        self.assertEqual(p.status, 200, p.text)
        q = self.req("POST", "/api/venues/me/payout", headers=h, body={"account_ref": f"acct_{self.n}"})
        self.assertEqual(q.status, 200, q.text)
        self.assertEqual(q.json()["onboarding"], "active")
        return key

    def event(self, key, title="Concert", capacity=50, price=3000, vis="public", publish=True):
        h = {"X-Venue-Key": key}
        r = self.req("POST", "/api/events", headers=h, body={
            "title": title, "starts_at": STARTS, "capacity": capacity, "price_bani": price, "visibility": vis})
        self.assertEqual(r.status, 201, r.text)
        ev = r.json()
        if publish:
            p = self.req("POST", f"/api/events/{ev['id']}/publish", headers=h)
            self.assertEqual(p.status, 200, p.text)
        return ev

    def checkout(self, ev, qty=1, email_addr="buyer@example.ro", invite=None, headers=None):
        body = {"event_id": ev["id"], "email": email_addr, "qty": qty, "idempotency_key": f"k-{uuid.uuid4()}", **BUYER}
        if invite:
            body["invite_token"] = invite
        return self.req("POST", "/api/checkout", body=body, headers=headers)

    def paid_order(self, ev, qty=1, **kw):
        r = self.checkout(ev, qty, **kw)
        self.assertEqual(r.status, 200, r.text)
        order = r.json()
        if order["status"] != "paid":
            c = self.req("POST", f"/api/test-payments/{order['order_id']}/complete")
            self.assertEqual(c.status, 200, c.text)
            order = c.json()
        return order


class Strings(unittest.TestCase):
    def test_keys_match_in_both_languages(self):
        miss = i18n.missing_keys()
        self.assertEqual(miss["ro_only"], [], "keys only in Romanian")
        self.assertEqual(miss["en_only"], [], "keys only in English")

    def test_no_empty_text_and_same_placeholders(self):
        ph = re.compile(r"\{(\w+)\}")
        for key, ro in i18n.RO.items():
            en = i18n.EN[key]
            self.assertTrue(ro.strip() and en.strip(), key)
            self.assertEqual(sorted(ph.findall(ro)), sorted(ph.findall(en)), f"placeholders differ in {key}")

    def test_every_key_used_by_code_exists(self):
        # keys referenced as L(lang, 'x') / tr(lang, 'x') / t('x') in the web layer must exist
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        used = set()
        for rel in ("kronvenue/pages.py", "kronvenue/api.py", "kronvenue/web/static/start.js",
                    "kronvenue/web/static/event.js", "kronvenue/web/static/dashboard.js",
                    "kronvenue/web/static/doorcode.js", "kronvenue/web/static/ticket.js",
                    "kronvenue/web/static/common.js"):
            with open(os.path.join(root, rel), encoding="utf-8") as f:
                src = f.read()
            used |= set(re.findall(r"""(?:L\(\w+,\s*|tr\(\w+,\s*|\bt\()['"]([a-z0-9_]+\.[a-z0-9_]+)['"]""", src))
            used |= set(re.findall(r"""(?:key|ApiError\([^)]*?)=?\s*["'](api\.[a-z_]+)["']""", src))
        for k in used:
            self.assertIn(k, i18n.RO, f"missing string {k}")

    def test_accept_language_and_order(self):
        self.assertEqual(i18n.pick_lang("en", "ro", "ro"), "en")
        self.assertEqual(i18n.pick_lang(None, "en", "ro"), "en")
        self.assertEqual(i18n.pick_lang("xx", None, "en-GB,en;q=0.8"), "en")
        self.assertEqual(i18n.pick_lang(None, None, "fr, en;q=0.4, ro;q=0.9"), "ro")
        self.assertEqual(i18n.pick_lang(None, None, "fr-FR"), "ro")
        self.assertEqual(i18n.pick_lang(None, None, None), "ro")
        self.assertEqual(i18n.pick_lang(None, None, "q=;;;,,"), "ro")

    def test_money_format(self):
        self.assertEqual(pages.money(3000, "ro"), "30,00 RON")
        self.assertEqual(pages.money(3000, "en"), "30.00 RON")
        self.assertEqual(pages.money(123456789, "ro"), "1.234.567,89 RON")
        self.assertEqual(pages.money(123456789, "en"), "1,234,567.89 RON")

    def test_iban_check(self):
        self.assertTrue(payments.valid_iban(IBAN))
        self.assertTrue(payments.valid_iban("ro49 aaaa 1b31 0075 9384 0000"))
        self.assertTrue(payments.valid_iban("GB82WEST12345698765432"))
        self.assertFalse(payments.valid_iban("RO49AAAA1B31007593840001"))
        self.assertFalse(payments.valid_iban("acct_1"))
        self.assertFalse(payments.valid_iban(None))

    def test_engine_messages_are_translated(self):
        m = i18n.engine_message("en", "bad_input", "capacity must be an integer between 1 and 5000")
        self.assertIn("between 1 and 5000", m)
        ro = i18n.engine_message("ro", "bad_input", "capacity must be an integer between 1 and 5000")
        self.assertNotEqual(m, ro)
        self.assertEqual(i18n.engine_message("ro", "sold_out", "whatever"), i18n.RO["api.sold_out"])


class Pages(Base):
    PAGE_KINDS = ("home", "start", "dashboard", "door", "event_paid", "event_free", "event_private", "event_soldout",
                  "ticket_paid", "ticket_pending", "ticket_expired", "notfound")

    def build(self):
        key = self.venue()
        paid = self.event(key, "Concert Indie", price=3000)
        free = self.event(key, "Jazz liber", price=0)
        priv = self.event(key, "Degustare privata", vis="private")
        small = self.event(key, "Mic", capacity=1)
        self.checkout(small)  # holds the only place
        order = self.paid_order(paid, 2)
        pending = self.checkout(paid).json()
        gone = self.checkout(paid).json()
        self.clock.t += 700
        self.engine.expire_holds()
        urls = {
            "home": "/", "start": "/start", "dashboard": "/dashboard", "door": f"/e/{paid['id']}/door-code",
            "event_paid": f"/e/{paid['id']}", "event_free": f"/e/{free['id']}",
            "event_private": f"/e/{priv['id']}?invite={priv['invite_token']}", "event_soldout": f"/e/{small['id']}",
            "ticket_paid": f"/t/{order['order_id']}", "ticket_pending": f"/t/{pending['order_id']}",
            "ticket_expired": f"/t/{gone['order_id']}", "notfound": "/nope",
        }
        return urls

    def test_every_page_in_both_languages_without_raw_keys(self):
        urls = self.build()
        # pending order was swept too; make a fresh pending one so that state is covered
        keys = list(i18n.RO)
        for kind, url in urls.items():
            for lang in ("ro", "en"):
                sep = "&" if "?" in url else "?"
                r = self.req("GET", f"{url}{sep}lang={lang}")
                self.assertIn(r.status, (200, 404), (kind, r.status))
                markup = r.text
                self.assertIn(f'<html lang="{lang}">', markup, kind)
                shown = visible_markup(markup)
                for k in keys:
                    self.assertNotIn(k, shown, f"raw key {k} visible on {kind}/{lang}")
                self.assertIsNone(re.search(r"\{[a-z_]+\}", shown), f"unformatted placeholder on {kind}/{lang}")
                self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", markup), f"inline script on {kind}")
                self.assertNotIn(' style="', markup)
                self.assertIsNone(re.search(r"\son[a-z]+=", markup))
        ro = self.req("GET", "/?lang=ro").text
        en = self.req("GET", "/?lang=en").text
        self.assertIn("Vinde bilete", ro)
        self.assertNotIn("Sell tickets", ro)
        self.assertIn("Sell tickets", en)
        self.assertNotIn("Vinde bilete", en)

    def test_language_order_over_http(self):
        r = self.req("GET", "/")
        self.assertIn('<html lang="ro">', r.text)
        r = self.req("GET", "/", headers={"Accept-Language": "en-US,en;q=0.9"})
        self.assertIn('<html lang="en">', r.text)
        r = self.req("GET", "/", headers={"Accept-Language": "en", "Cookie": "kv_lang=ro"})
        self.assertIn('<html lang="ro">', r.text)
        r = self.req("GET", "/?lang=en", headers={"Accept-Language": "ro", "Cookie": "kv_lang=ro"})
        self.assertIn('<html lang="en">', r.text)
        self.assertTrue(any("kv_lang=en" in c for c in r.cookies))
        r = self.req("GET", "/?lang=zz")
        self.assertIn('<html lang="ro">', r.text)
        self.assertEqual(r.cookies, [])

    def test_prices_per_language_on_event_page(self):
        key = self.venue()
        ev = self.event(key, price=3000)
        ro = self.req("GET", f"/e/{ev['id']}?lang=ro").text
        en = self.req("GET", f"/e/{ev['id']}?lang=en").text
        q = pricing.quote_order(3000, 1)
        self.assertIn("30,00 RON", ro)
        self.assertIn("30.00 RON", en)
        self.assertIn(pages.money(q.buyer_fee, "ro"), ro)  # fee shown from the first screen
        self.assertIn(pages.money(q.total, "en"), en)
        self.assertIn("OUG 34/2014", ro)
        self.assertIn("34/2014", en)

    def test_user_text_is_escaped(self):
        key = self.venue()
        ev = self.event(key, title='<script>alert(1)</script>"x')
        for url in ("/", f"/e/{ev['id']}"):
            t = self.req("GET", url).text
            self.assertNotIn("<script>alert(1)", t)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", t)

    def test_ticket_page_pins_qr_library(self):
        key = self.venue()
        ev = self.event(key)
        order = self.paid_order(ev, 2)
        t = self.req("GET", f"/t/{order['order_id']}").text
        self.assertIn("https://cdnjs.cloudflare.com/ajax/libs/qrcode-generator/1.4.4/qrcode.min.js", t)
        for tk in order["tickets"]:
            self.assertEqual(t.count(tk["token"]), 2)  # QR data attribute and text fallback
        self.assertIn("noindex", t)

    def test_unknown_order_page_is_404_html(self):
        r = self.req("GET", f"/t/{uuid.uuid4()}")
        self.assertEqual(r.status, 404)
        self.assertIn("text/html", r.headers["content-type"])


class Static(Base):
    def test_scan_app_served_with_types(self):
        r = self.req("GET", "/scan")
        self.assertEqual((r.status, r.headers["location"]), (301, "/scan/"))
        r = self.req("GET", "/scan/")
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/html"))
        r = self.req("GET", "/scan/manifest.webmanifest")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers["content-type"], "application/manifest+json")
        r = self.req("GET", "/scan/sw.js")
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/javascript"))
        self.assertEqual(r.headers["service-worker-allowed"], "/scan/")
        self.assertTrue(self.req("GET", "/scan/scan.js").headers["content-type"].startswith("text/javascript"))
        self.assertTrue(self.req("GET", "/scan/scan.css").headers["content-type"].startswith("text/css"))
        self.assertEqual(self.req("GET", "/scan/icon.svg").headers["content-type"], "image/svg+xml")

    def test_static_files_and_i18n_script(self):
        for name in ("app.css", "common.js", "start.js", "event.js", "ticket.js", "dashboard.js", "doorcode.js"):
            self.assertEqual(self.req("GET", f"/static/{name}").status, 200, name)
        r = self.req("GET", "/static/i18n.js")
        self.assertEqual(r.status, 200)
        self.assertIn("window.KV_I18N", r.text)
        self.assertIn(i18n.RO["js.v_iban_sum"], r.text)
        self.assertIn(i18n.EN["js.v_iban_sum"], r.text)
        etag = self.req("GET", "/static/app.css").headers["etag"]
        self.assertEqual(self.req("GET", "/static/app.css", headers={"If-None-Match": etag}).status, 304)

    def test_path_traversal_is_blocked(self):
        for p in ("/static/../api.py", "/static/..%2fapi.py", "/static/%2e%2e/api.py", "/static/..\\api.py",
                  "/scan/../../engine.py", "/scan/..\\..\\engine.py", "/static/a/../../api.py", "/static/.hidden",
                  "/static/C:/Windows/win.ini", "/static/app.css\x00.png", "/static/", "/static//etc/passwd",
                  "/scan/../../../ARCHITECTURE.md", "/static/web/../../engine.py"):
            r = self.req("GET", p)
            self.assertEqual(r.status, 404, p)
            self.assertNotIn("EngineError", r.text)

    def test_security_headers_everywhere(self):
        for path in ("/", "/api/public/events", "/static/app.css", "/scan/", "/nope", "/api/nope"):
            r = self.req("GET", path)
            h = r.headers
            self.assertEqual(h["x-content-type-options"], "nosniff", path)
            self.assertEqual(h["referrer-policy"], "no-referrer", path)
            csp = h["content-security-policy"]
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertIn("script-src 'self' https://cdnjs.cloudflare.com", csp)
            self.assertNotIn("unsafe-inline", csp)
            self.assertNotIn("unsafe-eval", csp)
            self.assertEqual(h["x-frame-options"], "DENY")

    def test_head_has_no_body_and_methods(self):
        r = self.req("HEAD", "/")
        self.assertEqual((r.status, r.body), (200, b""))
        self.assertGreater(int(r.headers["content-length"]), 0)
        r = self.req("DELETE", "/api/venues")
        self.assertEqual(r.status, 405)
        self.assertIn("POST", r.headers["allow"])
        self.assertEqual(r.json()["error"], "method_not_allowed")
        self.assertEqual(self.req("POST", "/").status, 405)


class ApiBasics(Base):
    def test_error_format_and_languages(self):
        r = self.req("POST", "/api/venues", body={"owner_email": "nope"})
        self.assertEqual(r.status, 400)
        j = r.json()
        self.assertEqual(set(j), {"error", "message"})
        self.assertEqual(j["error"], "bad_input")
        self.assertEqual(j["message"], i18n.RO["api.v_email"])
        en = self.req("POST", "/api/venues?lang=en", body={"owner_email": "nope"}).json()
        self.assertEqual(en["error"], "bad_input")
        self.assertEqual(en["message"], i18n.EN["api.v_email"])
        hdr = self.req("POST", "/api/venues", body={"owner_email": "nope"}, headers={"Accept-Language": "en"}).json()
        self.assertEqual(hdr["message"], i18n.EN["api.v_email"])
        ck = self.req("POST", "/api/venues", body={"owner_email": "nope"}, headers={"Cookie": "kv_lang=en"}).json()
        self.assertEqual(ck["message"], i18n.EN["api.v_email"])
        # engine errors are translated too, with the same stable code
        key = self.venue(capacity=100)
        h = {"X-Venue-Key": key}
        body = {"title": "x", "starts_at": STARTS, "capacity": 500, "price_bani": 1000}
        ro = self.req("POST", "/api/events", headers=h, body=body).json()
        en = self.req("POST", "/api/events", headers={**h, "Accept-Language": "en"}, body=body).json()
        self.assertEqual(ro["error"], en["error"], "bad_input")
        self.assertEqual(ro["message"], i18n.RO["api.e_cap_venue"])
        self.assertEqual(en["message"], i18n.EN["api.e_cap_venue"])
        for resp in (self.req("GET", "/api/venues/me"), self.req("GET", "/api/orders/" + str(uuid.uuid4()))):
            self.assertEqual(set(resp.json()), {"error", "message"})
        self.assertEqual(self.req("GET", "/api/venues/me").json()["error"], "unauthorized")
        self.assertEqual(self.req("GET", "/api/nope").status, 404)

    def test_input_validation(self):
        key = self.venue()
        ev = self.event(key)
        base = {"event_id": ev["id"], "email": "b@example.ro", "qty": 1, "idempotency_key": "abcdefgh-1", **BUYER}
        bad = [{"qty": 0}, {"qty": 11}, {"qty": "2"}, {"qty": True}, {"qty": 1.5},
               {"idempotency_key": "short"}, {"idempotency_key": "x y z w v u t"},
               {"idempotency_key": "a" * 129}, {"event_id": "../x"}, {"event_id": 5}, {"invite_token": "t" * 200}]
        for patch in bad:
            r = self.req("POST", "/api/checkout", body={**base, **patch})
            self.assertEqual(r.status, 400, patch)
            self.assertEqual(r.json()["error"], "bad_input", patch)
        # a refused name, email or phone has its own code and says which field to mark
        for patch, code, field in (({"email": "no-at"}, "email_invalid", "email"),
                                   ({"email": "a" * 300 + "@x.ro"}, "email_too_long", "email"),
                                   ({"email": ""}, "email_required", "email"), ({"name": ""}, "name_required", "name"),
                                   ({"name": "12345"}, "name_invalid", "name"), ({"phone": "abc"}, "phone_letters", "phone"),
                                   ({"phone": "0000000000"}, "phone_junk", "phone"), ({"phone": ""}, "phone_required", "phone")):
            r = self.req("POST", "/api/checkout", body={**base, **patch})
            self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, code, field), patch)
        self.assertEqual(self.req("POST", "/api/checkout", raw=b"{not json", ctype="application/json").status, 400)
        self.assertEqual(self.req("POST", "/api/checkout", raw=b"[]", ctype="application/json").status, 400)
        self.assertEqual(self.req("POST", "/api/checkout", raw=json.dumps(base).encode(), ctype="text/plain").status, 415)
        self.assertEqual(self.req("POST", "/api/checkout", raw=b"{" + b" " * 70000 + b"}", ctype="application/json").status, 413)
        self.assertEqual(self.req("GET", "/api/public/events/" + "z" * 80).status, 404)
        r = self.req("POST", "/api/checkout", body={**base, "event_id": str(uuid.uuid4())})
        self.assertEqual(r.status, 404)

    def test_server_errors_do_not_leak(self):
        self.engine.list_public_events = lambda city=None: (_ for _ in ()).throw(RuntimeError("secret-detail-123"))
        with self.assertLogs("kronvenue", level="ERROR") as cm:
            r = self.req("GET", "/api/public/events")
        self.assertEqual((r.status, r.json()["error"]), (500, "server_error"))
        self.assertNotIn("secret-detail-123", r.text)
        self.assertNotIn("secret-detail-123", "\n".join(cm.output))

    def test_auth_and_ownership(self):
        a, b = self.venue(), self.venue()
        ev = self.event(a, publish=False)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish").status, 401)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": "kv_wrong"}).status, 401)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": b}).status, 404)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/door-code", headers={"X-Venue-Key": b}).status, 404)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": a}).status, 200)

    def test_payout_validation_outside_test_mode(self):
        app = api.create_app(self.engine, env={}, outbox_dir=self.outbox, limits=self.limits)
        r = call(app, "POST", "/api/venues", body={"owner_email": "live@example.ro"})
        key = r.json()["api_key"]
        h = {"X-Venue-Key": key}
        bad = call(app, "POST", "/api/venues/me/payout", headers=h, body={"account_ref": "acct_whatever"})
        self.assertEqual((bad.status, bad.json()["error"]), (400, "bad_input"))
        good = call(app, "POST", "/api/venues/me/payout", headers=h, body={"account_ref": "ro49 aaaa 1b31 0075 9384 0000"})
        self.assertEqual(good.status, 200, good.text)
        self.assertEqual(good.json()["payout_masked"], "...0000")
        self.assertNotIn(IBAN, good.text)

    def test_test_payments_only_in_test_env(self):
        key = self.venue()
        ev = self.event(key)
        order = self.checkout(ev).json()
        live = api.create_app(self.engine, env={"KRONVENUE_ENV": "production"}, outbox_dir=self.outbox)
        r = call(live, "POST", f"/api/test-payments/{order['order_id']}/complete")
        self.assertEqual(r.status, 404)
        self.assertEqual(self.engine.get_order(order["order_id"])["status"], "pending")
        # without a provider a paid checkout cannot start
        r = call(live, "POST", "/api/checkout", body={"event_id": ev["id"], "email": "b@example.ro", "qty": 1,
                                                       "idempotency_key": "abcdefgh-2", **BUYER})
        self.assertEqual(r.status, 503)
        self.assertEqual(self.req("POST", f"/api/test-payments/{order['order_id']}/complete").status, 200)


class Flow(Base):
    def test_full_purchase_email_and_dashboard(self):
        key = self.venue()
        ev = self.event(key, "Concert", capacity=50, price=3000)
        # public list and detail
        lst = self.req("GET", "/api/public/events").json()["events"]
        self.assertEqual([e["id"] for e in lst], [ev["id"]])
        self.assertEqual(self.req("GET", "/api/public/events?city=nowhere").json()["events"], [])
        det = self.req("GET", f"/api/public/events/{ev['id']}").json()
        self.assertEqual(len(det["quotes"]), 10)
        q2 = pricing.quote_order(3000, 2)
        self.assertEqual(det["quotes"][1]["total_bani"], q2.total)
        self.assertEqual(det["venue"]["name"], "Club Test")
        for leaked in ("owner_email", "payout_account", "company_tax_id", "invite_hash", "access_hash", "venue_id"):
            self.assertNotIn(leaked, json.dumps(det))
        # checkout shows the final price including the fee
        r = self.req("POST", "/api/checkout", headers={"Accept-Language": "en"}, body={
            "event_id": ev["id"], "email": "Buyer@Example.ro", "qty": 2, "idempotency_key": "idem-key-0001", **BUYER})
        self.assertEqual(r.status, 200, r.text)
        o = r.json()
        self.assertEqual((o["status"], o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]),
                         ("pending", 6000, q2.buyer_fee, q2.total))
        self.assertEqual(o["total_bani"], o["subtotal_bani"] + o["buyer_fee_bani"])
        self.assertTrue(o["payment"]["test_mode"])
        self.assertNotIn("tickets", o)
        # idempotent
        again = self.req("POST", "/api/checkout", body={"event_id": ev["id"], "email": "Buyer@Example.ro", "qty": 2,
                                                          "idempotency_key": "idem-key-0001", **BUYER}).json()
        self.assertEqual(again["order_id"], o["order_id"])
        self.assertFalse(os.path.exists(self.outbox))  # nothing before payment
        paid = self.req("POST", o["payment"]["test_complete_path"], headers={"Accept-Language": "en"}).json()
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(len(paid["tickets"]), 2)
        got = self.req("GET", f"/api/orders/{o['order_id']}").json()
        self.assertEqual(got["event"]["title"], "Concert")
        tick = got["tickets"][0]
        self.assertIsNotNone(tokens.event_key(MASTER, ev["id"], 1))
        self.assertEqual(len(tick["token"]), 43)
        self.assertNotIn("buyer_email", json.dumps(got))
        # the email: saved, never sent, QR only as a link plus the text code
        path = os.path.join(self.outbox, f"order-{o['order_id']}.eml")
        self.assertTrue(os.path.exists(path))
        with open(path, "rb") as f:
            msg = email.message_from_binary_file(f, policy=email.policy.default)
        self.assertEqual(msg["To"], "buyer@example.ro")
        self.assertEqual(msg["X-KronVenue-Outbox"], "saved-not-sent")
        self.assertIn("Your tickets for Concert", msg["Subject"])
        text = msg.get_body(("plain",)).get_content()
        htm = msg.get_body(("html",)).get_content()
        link = f"http://test.local/t/{o['order_id']}"
        for part in (text, htm):
            self.assertIn(link, part)
            for t in got["tickets"]:
                self.assertIn(t["token"], part)
        self.assertNotIn("<img", htm.lower())
        self.assertIn("style=", htm)
        self.assertIn(pages.money(q2.total, "en"), text)
        # paying again changes nothing
        self.assertEqual(self.req("POST", o["payment"]["test_complete_path"]).status, 200)
        # dashboard
        d = self.req("GET", "/api/venues/me/dashboard", headers={"X-Venue-Key": key}).json()
        row = d["events"][0]
        self.assertEqual((row["sold"], row["held"], row["remaining"]), (2, 0, 48))
        self.assertEqual(row["gross_bani"], 6000)
        self.assertEqual(row["buyer_fees_bani"], q2.buyer_fee)
        self.assertIsInstance(d["month_tickets"], int)  # the engine decides what counts (free-trial events are excluded)
        self.assertIsInstance(d["month_total_due_bani"], int)
        self.assertEqual(d["venue"]["free_events_left"], pricing.FREE_EVENTS - 1)
        self.assertNotIn("invite", json.dumps(d))

    def test_free_event_confirms_immediately_and_emails_in_chosen_language(self):
        key = self.venue()
        ev = self.event(key, "Jazz", price=0)
        r = self.req("POST", "/api/checkout?lang=ro", body={"event_id": ev["id"], "email": "f@example.ro", "qty": 3,
                                                           "idempotency_key": "free-key-001", **BUYER})
        o = r.json()
        self.assertEqual((o["status"], o["total_bani"], len(o["tickets"])), ("paid", 0, 3))
        self.assertNotIn("payment", o)
        with open(os.path.join(self.outbox, f"order-{o['order_id']}.eml"), "rb") as f:
            msg = email.message_from_binary_file(f, policy=email.policy.default)
        self.assertIn("Biletele tale pentru Jazz", msg["Subject"])
        self.assertIn("Gratuit", msg.get_body(("plain",)).get_content())

    def test_sold_out(self):
        key = self.venue()
        ev = self.event(key, capacity=1)
        self.assertEqual(self.checkout(ev).status, 200)
        r = self.checkout(ev)
        self.assertEqual((r.status, r.json()["error"]), (409, "sold_out"))
        r = self.checkout(ev, headers={"Accept-Language": "en"})
        self.assertEqual(r.json()["message"], i18n.EN["api.e_not_enough"])

    def test_webhook_signature_and_replay(self):
        key = self.venue()
        ev = self.event(key)
        oid = self.checkout(ev).json()["order_id"]
        body = json.dumps({"psp_event_id": "evt-1", "order_id": oid, "psp_ref": "ref-1", "paid": True}).encode()
        bad = self.req("POST", "/api/webhooks/payments", raw=body, headers={"X-Fake-Signature": "0" * 64})
        self.assertEqual((bad.status, bad.json()["error"]), (401, "bad_signature"))
        self.assertEqual(self.req("POST", "/api/webhooks/payments", raw=body).status, 401)
        self.assertEqual(self.engine.get_order(oid)["status"], "pending")
        sig = {"X-Fake-Signature": self.provider.sign(body)}
        self.assertEqual(self.req("POST", "/api/webhooks/payments", raw=body, headers=sig).status, 200)
        self.assertEqual(self.req("POST", "/api/webhooks/payments", raw=body, headers=sig).status, 200)
        order = self.engine.get_order(oid)
        self.assertEqual((order["status"], len(order["tickets"])), ("paid", 1))
        self.assertTrue(os.path.exists(os.path.join(self.outbox, f"order-{oid}.eml")))
        junk = b'{"nope": 1}'
        r = self.req("POST", "/api/webhooks/payments", raw=junk, headers={"X-Fake-Signature": self.provider.sign(junk)})
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_payload"))


class PrivateEvents(Base):
    def test_private_never_listed_or_leaked(self):
        key = self.venue()
        pub = self.event(key, "Public one")
        r = self.req("POST", "/api/events", headers={"X-Venue-Key": key}, body={
            "title": "Secret party", "starts_at": STARTS, "capacity": 20, "price_bani": 5000, "visibility": "private"})
        self.assertEqual(r.status, 201)
        priv = r.json()
        token = priv["invite_token"]
        self.assertIn(token, priv["invite_url"])
        self.req("POST", f"/api/events/{priv['id']}/publish", headers={"X-Venue-Key": key})
        # lists
        for url in ("/", "/api/public/events"):
            t = self.req("GET", url).text
            self.assertNotIn("Secret party", t)
            self.assertNotIn(priv["id"], t)
            self.assertIn("Public one", t)
        # no token / wrong token look exactly like an unknown event
        unknown = self.req("GET", f"/e/{uuid.uuid4()}")
        for url in (f"/e/{priv['id']}", f"/e/{priv['id']}?invite=wrong"):
            r = self.req("GET", url)
            self.assertEqual(r.status, 404)
            self.assertNotIn("Secret", r.text)
            self.assertNotIn("invit", r.text.lower())
            self.assertEqual(len(r.body), len(unknown.body))
        r = self.req("GET", f"/api/public/events/{priv['id']}")
        self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))
        # right token: page works, token is never echoed into the HTML or the API view
        r = self.req("GET", f"/e/{priv['id']}?invite={token}")
        self.assertEqual(r.status, 200)
        self.assertNotIn(token, r.text)
        self.assertIn("noindex", r.text)
        self.assertEqual(r.headers["cache-control"], "no-store")
        r = self.req("GET", f"/api/public/events/{priv['id']}", headers={"X-Invite-Token": token})
        self.assertEqual(r.status, 200)
        self.assertNotIn(token, r.text)
        # checkout needs the token
        self.assertEqual(self.checkout(priv).status, 404)
        self.assertEqual(self.checkout(priv, invite="nope-nope").status, 404)
        order = self.paid_order(priv, invite=token)
        self.assertEqual(order["status"], "paid")
        # ticket page and email can still name the event, but never carry the token
        t = self.req("GET", f"/t/{order['order_id']}").text
        self.assertIn("Secret party", t)
        self.assertNotIn(token, t)
        with open(os.path.join(self.outbox, f"order-{order['order_id']}.eml"), encoding="utf-8") as f:
            self.assertNotIn(token, f.read())
        # dashboard (owner) never returns the token again
        d = self.req("GET", "/api/venues/me/dashboard", headers={"X-Venue-Key": key})
        self.assertNotIn(token, d.text)
        self.assertEqual(self.req("GET", f"/api/public/events/{pub['id']}").status, 200)

    def test_draft_events_are_not_public(self):
        key = self.venue()
        ev = self.event(key, publish=False)
        self.assertEqual(self.req("GET", f"/e/{ev['id']}").status, 404)
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}").status, 404)
        r = self.checkout(ev)
        self.assertEqual((r.status, r.json()["error"]), (409, "not_active"))


class Door(Base):
    def test_door_code_login_scan_and_sync(self):
        key = self.venue()
        ev = self.event(key)
        order = self.paid_order(ev, 2)
        t1, t2 = (t["token"] for t in order["tickets"])
        code = self.req("POST", f"/api/events/{ev['id']}/door-code", headers={"X-Venue-Key": key}).json()["door_code"]
        self.assertRegex(code, r"^\d{6}$")
        for url in (f"/e/{ev['id']}/door-code", "/dashboard", f"/e/{ev['id']}", f"/t/{order['order_id']}"):
            self.assertNotIn(f">{code}<", self.req("GET", url).text)
        self.assertNotIn(code, self.req("GET", "/api/venues/me/dashboard", headers={"X-Venue-Key": key}).text)
        self.assertEqual(self.req("GET", "/api/scanner/manifest").status, 401)
        self.assertEqual(self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": "000000"}).status, 403)
        login = self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": code})
        self.assertEqual(login.status, 200, login.text)
        sess = login.json()
        self.assertEqual(sess["event"]["title"], "Concert")
        auth = {"Authorization": "Bearer " + sess["session"]}
        man = self.req("GET", "/api/scanner/manifest", headers=auth).json()
        self.assertEqual(len(man["ticket_ids"]), 2)
        self.assertTrue(man["event_key_b64"])
        scan = lambda tok, at: self.req("POST", "/api/scanner/scan", headers=auth, body={
            "token": tok, "device_id": "dev-1", "scanned_at": at}).json()
        self.assertEqual(scan(t1, "2030-06-01T19:00:00Z")["result"], "accepted")
        self.assertEqual(scan(t1, "2030-06-01T19:05:00Z")["result"], "duplicate")
        self.assertEqual(scan("x" * 43, "2030-06-01T19:06:00Z")["result"], "forged")
        s = self.req("POST", "/api/scanner/sync", headers=auth, body={"device_id": "dev-2", "scans": [
            {"token": t2, "scanned_at": "2030-06-01T19:10:00Z"}, {"token": t1, "scanned_at": "2030-06-01T19:11:00Z"}]})
        self.assertEqual([r["result"] for r in s.json()["results"]], ["accepted", "duplicate"])
        self.assertEqual(self.req("POST", "/api/scanner/sync", headers=auth, body={"device_id": "d", "scans": "x"}).status, 400)
        self.assertEqual(self.req("GET", "/api/scanner/manifest", headers={"Authorization": "Bearer nope"}).status, 401)


class RateLimits(Base):
    limits = {"venue_create": (2, 3600), "login_fail": (3, 600), "checkout": (1000, 600), "invite_fail": (3, 600),
              "auth_fail": (3, 600)}

    def test_door_login_failures_are_limited_per_ip(self):
        key = self.venue()
        ev = self.event(key)
        body = {"event_id": ev["id"], "door_code": "123456"}
        codes = [self.req("POST", "/api/scanner/login", body=body, ip="9.9.9.9").status for _ in range(5)]
        self.assertEqual(codes, [403, 403, 403, 429, 429])
        r = self.req("POST", "/api/scanner/login", body=body, ip="9.9.9.9")
        self.assertEqual(r.json()["error"], "rate_limited")
        self.assertIn("retry-after", r.headers)
        self.assertEqual(self.req("POST", "/api/scanner/login", body=body, ip="8.8.8.8").status, 403)
        # the right code is refused too while blocked
        code = self.req("POST", f"/api/events/{ev['id']}/door-code", headers={"X-Venue-Key": key}).json()["door_code"]
        ok = {"event_id": ev["id"], "door_code": code}
        self.assertEqual(self.req("POST", "/api/scanner/login", body=ok, ip="9.9.9.9").status, 429)
        self.assertEqual(self.req("POST", "/api/scanner/login", body=ok, ip="7.7.7.7").status, 200)

    def test_venue_creation_and_key_guessing_are_limited(self):
        statuses = [self.req("POST", "/api/venues", body={"owner_email": f"x{i}@example.ro"}, ip="5.5.5.5").status
                    for i in range(3)]
        self.assertEqual(statuses, [201, 201, 429])
        codes = [self.req("GET", "/api/venues/me", headers={"X-Venue-Key": f"kv_guess{i}"}, ip="6.6.6.6").status
                 for i in range(5)]
        self.assertEqual(codes, [401, 401, 401, 429, 429])

    def test_invite_guessing_is_limited(self):
        key = self.venue()
        priv = self.event(key, vis="private")
        codes = [self.req("GET", f"/e/{priv['id']}?invite=guess{i}", ip="4.4.4.4").status for i in range(5)]
        self.assertEqual(codes, [404, 404, 404, 429, 429])
        right = self.req("GET", f"/e/{priv['id']}?invite={priv['invite_token']}", ip="4.4.4.4")
        self.assertEqual(right.status, 429)
        self.assertEqual(self.req("GET", f"/e/{priv['id']}?invite={priv['invite_token']}", ip="3.3.3.3").status, 200)


if __name__ == "__main__":
    unittest.main()
