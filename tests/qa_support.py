"""Shared helpers for the tests/test_qa_*.py files (QA adversarial tests). Not a test module."""
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kronvenue import api, payments  # noqa: E402
from kronvenue.engine import Engine, EngineError  # noqa: E402

MASTER = b"test-master-secret"
T0 = datetime(2030, 3, 10, 12, 0, tzinfo=timezone.utc)
STARTS = "2030-06-01T20:00:00+00:00"
SECRET = "webhook-secret-for-tests"
# What every online checkout must send besides the email since the buyer-details change: name and (by default) phone.
BUYER = {"name": "Ion Popescu", "phone": "0722 123 456"}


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


class EngineCase(unittest.TestCase):
    """Engine on a temp SQLite file with a controllable clock."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.clock = Clock()
        self.eng = Engine(os.path.join(self._tmp.name, "kv.db"), MASTER, clock=self.clock)
        self.n = 0

    def tearDown(self):
        self.eng.close()
        self._tmp.cleanup()

    def venue(self, capacity=500):
        self.n += 1
        vid = self.eng.create_venue(f"owner{self.n}@example.ro")["venue_id"]
        self.eng.save_profile(vid, "Club Test", "Str. Unu 1", "Cluj-Napoca", capacity, f"RO{2000 + self.n}")
        self.eng.link_payout(vid, f"acct_{self.n}")
        return vid

    def event(self, vid, capacity=100, price=5000, visibility="public", publish=True):
        ev = self.eng.create_event(vid, "Concert", STARTS, capacity, price, visibility)
        if publish:
            pub = self.eng.publish_event(ev["id"])
            pub["invite_token"] = ev.get("invite_token")
            return pub
        return ev

    def code(self, fn):
        with self.assertRaises(EngineError) as cm:
            fn()
        return cm.exception.code


class ApiCase(unittest.TestCase):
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

    def req(self, method, path, **kw):
        return call(self.app, method, path, **kw)

    def venue(self, capacity=500):
        self.n += 1
        r = self.req("POST", "/api/venues", body={"owner_email": f"qa-owner{self.n}@example.ro"})
        self.assertEqual(r.status, 201, r.text)
        key = r.json()["api_key"]
        h = {"X-Venue-Key": key}
        p = self.req("PUT", "/api/venues/me/profile", headers=h, body={
            "name": "Club QA", "address": "Str. Unu 1", "city": "Cluj-Napoca", "capacity": capacity,
            "company_tax_id": f"RO{3000 + self.n}"})
        self.assertEqual(p.status, 200, p.text)
        q = self.req("POST", "/api/venues/me/payout", headers=h, body={"account_ref": f"acct_{self.n}"})
        self.assertEqual(q.status, 200, q.text)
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

    def checkout(self, ev, qty=1, email="buyer@example.ro", idem=None, ip="10.0.0.1"):
        body = {"event_id": ev["id"], "email": email, "qty": qty, "idempotency_key": idem or f"k-{uuid.uuid4()}", **BUYER}
        return self.req("POST", "/api/checkout", body=body, ip=ip)
