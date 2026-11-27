"""Stations (extension): the bar and the merch table where voucher QR codes are redeemed (free drink, T-shirt pickup).

Plugged in by kronvenue.api (`App.EXTENSIONS`). A station is a venue-owned device login, like a POS device: the venue creates
it, sees its 6-digit code ONCE (only a keyed hash is stored), staff open /station/ and type the code, the venue can revoke it
at any time. Sessions expire after 12 hours.

Venue (header X-Venue-Key; another venue's station is 'not found')
  GET/POST   /api/stations                  POST {name, kind: bar | merch | door-merch} -> the code, once
  POST       /api/stations/{id}/code        a new code (the old one and the open sessions end)
  DELETE     /api/stations/{id}             revoke
  GET        /api/stations/{id}/log         the redemption log of one station
Staff (header Authorization: Bearer <session>)
  POST /api/station/login {venue_id, code}  POST /api/station/logout  GET /api/station/me
  POST /api/station/redeem {token} -> {"result": accepted | already_redeemed | forged | wrong_station | void | event_over}
Page: /station/ (web/station/*). ONLINE ONLY: a voucher is redeemed on the server, there is no offline mode and no cache.

Redeeming is ONE conditional UPDATE (`... WHERE status = 'unused'`), so two stations scanning the same code at once cannot
both win. A repeat from the SAME station within REPEAT_SECONDS (a double scan, a retry after a lost answer) answers accepted
again with `repeat: true` and changes nothing. Which station may redeem what: a voucher made for a bar needs a bar station,
a merch voucher a merch or door-merch station, a voucher for 'other' any station. A voucher token of another venue, or a
ticket token, is `forged` (nothing is revealed about it).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import age, api, bundles_core, db, i18n
from .api import ID_RE, ApiError, RateLimiter, Response, json_response
from .bundles_core import STATION_KINDS

log = logging.getLogger("kronvenue")

STATION_DIR = api.WEB_DIR / "station"
SESSION_SECONDS = 12 * 3600
MAX_FAILURES = 5                 # wrong codes per venue per window
FAIL_WINDOW_SECONDS = 600
MAX_STATIONS = 20                # active stations per venue
REPEAT_SECONDS = 10              # the same station scanning the same voucher again within this is a repeat, not a duplicate
EVENT_WINDOW_HOURS = 18          # a voucher is good until this long after the event starts (events have no stored end)
LOG_LIMIT = 100
RESULTS = ("accepted", "already_redeemed", "forged", "wrong_station", "void", "event_over")

_RO = {
    "station.err_login": "Locație sau cod invalid.",
    "station.err_nf_station": "Postul nu există.",
    "station.err_limit": "Ai atins limita de {n} posturi active.",
    "station.v_name": "Numele postului este obligatoriu (maxim {n} de caractere).",
    "station.v_kind": "Tipul trebuie să fie bar, merch sau door-merch.",
    "station.v_token": "Codul QR trimis nu este valid.",
}
_EN = {
    "station.err_login": "Invalid venue or code.",
    "station.err_nf_station": "The station does not exist.",
    "station.err_limit": "You reached the limit of {n} active stations.",
    "station.v_name": "The station name is required (max {n} characters).",
    "station.v_kind": "The kind must be bar, merch or door-merch.",
    "station.v_token": "The QR code that was sent is not valid.",
}
if "station.err_login" not in i18n.RO:      # a reload of this module must not register twice
    i18n.register("station.", _RO, _EN)

SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
  id            TEXT PRIMARY KEY,
  venue_id      TEXT NOT NULL REFERENCES venues(id),
  name          TEXT NOT NULL,
  kind          TEXT NOT NULL CHECK (kind IN ('bar','merch','door-merch')),
  code_hash     TEXT NOT NULL,
  active        INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
  created_at    TEXT NOT NULL,
  last_login_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS stations_code ON stations (venue_id, code_hash) WHERE active = 1;
CREATE INDEX IF NOT EXISTS stations_venue ON stations (venue_id);

CREATE TABLE IF NOT EXISTS station_sessions (
  token_hash TEXT PRIMARY KEY,
  station_id TEXT NOT NULL REFERENCES stations(id),
  venue_id   TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS station_sessions_station ON station_sessions (station_id);

CREATE TABLE IF NOT EXISTS station_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  station_id TEXT NOT NULL REFERENCES stations(id),
  venue_id   TEXT NOT NULL,
  voucher_id TEXT,
  label_ro   TEXT,
  label_en   TEXT,
  result     TEXT NOT NULL,
  at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS station_log_station ON station_log (station_id, id);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the station tables (idempotent). Never call it inside a transaction: executescript commits."""
    conn.executescript(SCHEMA)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _same(a, b) -> bool:
    return a is not None and b is not None and hmac.compare_digest(str(a).encode(), str(b).encode())


def station_accepts(voucher_station_kind: str, station_kind: str) -> bool:
    """Which station may redeem a voucher: bar -> bar; merch -> merch or door-merch; other -> any."""
    if voucher_station_kind == "other":
        return True
    if voucher_station_kind == "bar":
        return station_kind == "bar"
    return station_kind in ("merch", "door-merch")


class _FieldError(ApiError):
    def __init__(self, key: str, field: str, status: int = 400, code: str = "bad_input", **params):
        super().__init__(status, code, key, **params)
        self.extra = {"field": field}


class Stations:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self.core = bundles_core.attach(app.engine)
        conn = db.connect(app.engine.db_path)
        try:
            ensure_schema(conn)
        finally:
            conn.close()
        self._local = threading.local()
        self._login_rl = RateLimiter(MAX_FAILURES, FAIL_WINDOW_SECONDS, clock=app.engine.clock)
        self._redeem_rl = RateLimiter(240, 60, clock=app.engine.clock)     # per session: a scanner, not a script
        self._code_key: bytes | None = None

    # ------------------------------------------------------------------ plumbing
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = db.connect(self.engine.db_path)
            self._local.conn = c
        return c

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    @contextmanager
    def tx(self):
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    def now(self) -> datetime:
        return self.app.now()

    def now_s(self) -> str:
        return _iso(self.now())

    def code_hash(self, venue_id: str, code: str) -> str:
        """Keyed hash of a station code (10^6 codes: a bare hash could be brute-forced from a leaked database). The key
        derives from the master secret, which is not in the database. Same idea as the door code and the POS code."""
        if self._code_key is None:
            master = getattr(self.engine, "_master", None)
            if not isinstance(master, (bytes, bytearray)):
                raise RuntimeError("the engine has no master secret")
            self._code_key = hmac.new(bytes(master), b"kronvenue/station-code/v1", hashlib.sha256).digest()
        return hmac.new(self._code_key, f"{venue_id}/{code}".encode(), hashlib.sha256).hexdigest()

    # ------------------------------------------------------------------ auth
    def venue(self, req) -> str:
        return self.app.venue_id(req)

    def staff(self, req) -> dict:
        self.app.rl["auth_fail"].check(req.ip)
        auth = req.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        sess = self._session(token) if token else None
        if sess is None:
            if token:
                self.app.rl["auth_fail"].add(req.ip)
            raise ApiError(401, "unauthorized", "api.session")
        return sess

    def _session(self, token: str):
        if not token or len(token) > 256:
            return None
        h = _sha256(token)
        row = self.conn().execute(
            "SELECT s.token_hash, s.station_id, s.venue_id, s.expires_at, st.name, st.kind, st.active FROM station_sessions s "
            "JOIN stations st ON st.id = s.station_id WHERE s.token_hash = ?", (h,)).fetchone()
        if row is None or not _same(row["token_hash"], h) or row["expires_at"] <= self.now_s() or not row["active"]:
            return None
        return {"station_id": row["station_id"], "venue_id": row["venue_id"], "name": row["name"], "kind": row["kind"],
                "token_hash": h}

    # ------------------------------------------------------------------ pages
    def station_redirect(self, req):
        return Response(301, b"", "text/plain; charset=utf-8", [("Location", "/station/")])

    def station_file(self, req, rel):
        resp = self.app._serve(req, STATION_DIR, rel or "index.html", cache="no-cache")
        if (rel or "index.html") == "index.html":
            resp.set("X-Robots-Tag", "noindex, nofollow")
        return resp

    # ------------------------------------------------------------------ venue: stations
    @staticmethod
    def station_view(row, redeemed: int = 0) -> dict:
        return {"id": row["id"], "name": row["name"], "kind": row["kind"], "active": bool(row["active"]),
                "created_at": row["created_at"], "last_login_at": row["last_login_at"], "redeemed": redeemed}

    def _row(self, c, station_id: str, vid: str):
        if not isinstance(station_id, str) or not ID_RE.match(station_id):
            raise ApiError(404, "not_found", "station.err_nf_station")
        row = c.execute("SELECT * FROM stations WHERE id = ? AND venue_id = ?", (station_id, vid)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "station.err_nf_station")
        return row

    def api_list(self, req):
        vid = self.venue(req)
        c = self.conn()
        out = []
        for r in c.execute("SELECT * FROM stations WHERE venue_id = ? ORDER BY active DESC, created_at, id", (vid,)):
            n = c.execute("SELECT COUNT(*) FROM vouchers WHERE station_id = ? AND status = 'redeemed'",
                          (r["id"],)).fetchone()[0]
            out.append(self.station_view(r, n))
        return json_response({"stations": out})

    def _new_code(self, vid: str, write):
        """Draw a code, retrying when another active station of this venue already has it. `write(code_hash)` stores it."""
        for _ in range(25):
            code = f"{secrets.randbelow(10 ** 6):06d}"
            try:
                with self.tx() as c:
                    write(c, self.code_hash(vid, code))
                return code
            except sqlite3.IntegrityError:
                continue
        raise ApiError(500, "server_error", "api.server")

    def api_create(self, req):
        vid = self.venue(req)
        b = req.json()
        name = " ".join(str(b.get("name", "")).split()) if isinstance(b.get("name"), str) else ""
        if not name or len(name) > 60:
            raise _FieldError("station.v_name", "name", n=60)
        kind = b.get("kind")
        if kind not in STATION_KINDS:
            raise _FieldError("station.v_kind", "kind")
        station_id = str(uuid.uuid4())

        def write(c, code_hash):
            if c.execute("SELECT COUNT(*) FROM stations WHERE venue_id = ? AND active = 1", (vid,)).fetchone()[0] >= MAX_STATIONS:
                raise ApiError(409, "bad_input", "station.err_limit", n=MAX_STATIONS)
            c.execute("INSERT INTO stations (id, venue_id, name, kind, code_hash, active, created_at) VALUES (?,?,?,?,?,1,?)",
                      (station_id, vid, name, kind, code_hash, self.now_s()))

        code = self._new_code(vid, write)
        return json_response({"id": station_id, "name": name, "kind": kind, "code": code, "venue_id": vid,
                              "login_url": f"{self.app.base_url}/station/?venue={vid}"}, 201)

    def api_new_code(self, req, station_id):
        vid = self.venue(req)

        def write(c, code_hash):
            row = self._row(c, station_id, vid)
            if not row["active"]:
                raise ApiError(404, "not_found", "station.err_nf_station")
            c.execute("UPDATE stations SET code_hash = ? WHERE id = ?", (code_hash, station_id))
            c.execute("DELETE FROM station_sessions WHERE station_id = ?", (station_id,))   # old code, old sessions

        return json_response({"id": station_id, "code": self._new_code(vid, write)})

    def api_revoke(self, req, station_id):
        vid = self.venue(req)
        with self.tx() as c:
            self._row(c, station_id, vid)
            c.execute("UPDATE stations SET active = 0 WHERE id = ?", (station_id,))
            c.execute("DELETE FROM station_sessions WHERE station_id = ?", (station_id,))
        return json_response({"id": station_id, "active": False})

    def api_log(self, req, station_id):
        vid = self.venue(req)
        c = self.conn()
        self._row(c, station_id, vid)
        lang = req.lang
        rows = c.execute("SELECT * FROM station_log WHERE station_id = ? AND venue_id = ? ORDER BY id DESC LIMIT ?",
                         (station_id, vid, LOG_LIMIT)).fetchall()
        return json_response({"station_id": station_id, "log": [
            {"at": r["at"], "result": r["result"], "label": (r[f"label_{lang}"] or r["label_ro"]) if r["label_ro"] else None}
            for r in rows]})

    # ------------------------------------------------------------------ staff
    def api_login(self, req):
        self.app.rl["login_fail"].check(req.ip)
        b = req.json()
        vid, code = b.get("venue_id"), b.get("code")
        if (not isinstance(vid, str) or not ID_RE.match(vid) or not isinstance(code, str)
                or not re.fullmatch(r"[0-9]{6}", code)):
            self.app.rl["login_fail"].add(req.ip)
            raise ApiError(403, "forbidden", "station.err_login")
        self._login_rl.check(vid)       # 429 after repeated wrong codes for this venue (open sessions keep working)
        want = self.code_hash(vid, code)
        row = self.conn().execute("SELECT * FROM stations WHERE venue_id = ? AND code_hash = ? AND active = 1",
                                  (vid, want)).fetchone()
        if row is None or not _same(row["code_hash"], want):
            self._login_rl.add(vid)
            self.app.rl["login_fail"].add(req.ip)
            raise ApiError(403, "forbidden", "station.err_login")
        token = secrets.token_urlsafe(32)
        now = self.now()
        expires = _iso(now + timedelta(seconds=SESSION_SECONDS))
        with self.tx() as c:
            c.execute("DELETE FROM station_sessions WHERE expires_at <= ?", (_iso(now),))
            c.execute("INSERT INTO station_sessions (token_hash, station_id, venue_id, created_at, expires_at) "
                      "VALUES (?,?,?,?,?)", (_sha256(token), row["id"], vid, _iso(now), expires))
            c.execute("UPDATE stations SET last_login_at = ? WHERE id = ?", (_iso(now), row["id"]))
        venue = self.engine.get_venue(vid)
        return json_response({"session": token, "expires_at": expires,
                              "station": {"id": row["id"], "name": row["name"], "kind": row["kind"]},
                              "venue": {"id": vid, "name": venue.get("name")}})

    def api_logout(self, req):
        s = self.staff(req)
        with self.tx() as c:
            c.execute("DELETE FROM station_sessions WHERE token_hash = ?", (s["token_hash"],))
        return json_response({"ok": True})

    def api_me(self, req):
        s = self.staff(req)
        n = self.conn().execute("SELECT COUNT(*) FROM vouchers WHERE station_id = ? AND status = 'redeemed'",
                                (s["station_id"],)).fetchone()[0]
        return json_response({"station": {"id": s["station_id"], "name": s["name"], "kind": s["kind"]},
                              "venue_id": s["venue_id"], "redeemed": n})

    # ------------------------------------------------------------------ redeeming
    def _log(self, c, s: dict, voucher, result: str, now_s: str) -> None:
        c.execute("INSERT INTO station_log (station_id, venue_id, voucher_id, label_ro, label_en, result, at) "
                  "VALUES (?,?,?,?,?,?,?)",
                  (s["station_id"], s["venue_id"], voucher["id"] if voucher is not None else None,
                   voucher["label_ro"] if voucher is not None else None,
                   voucher["label_en"] if voucher is not None else None, result, now_s))

    @staticmethod
    def _voucher_json(v, lang: str) -> dict:
        return {"label": v[f"label_{lang}"] or v["label_ro"], "kind": v["kind"], "variant_label": v["variant_label"],
                "station_kind": v["station_kind"], "event": v["ev_title"],
                "age_check": age.voucher_age(v["age_restricted"])}   # 18 for an item marked "contains alcohol", else null

    def _event_over(self, v, now: datetime) -> bool:
        try:
            start = datetime.fromisoformat(v["ev_starts"].replace("Z", "+00:00"))
        except ValueError:
            return False
        return now > start + timedelta(hours=EVENT_WINDOW_HOURS)

    def api_redeem(self, req):
        s = self.staff(req)
        self._redeem_rl.check(s["token_hash"])
        self._redeem_rl.add(s["token_hash"])
        b = req.json()
        token = b.get("token")
        if not isinstance(token, str) or not token.strip() or len(token) > 128:
            raise ApiError(400, "bad_input", "station.v_token")
        token = token.strip()
        lang = req.lang
        now = self.now()
        now_s = _iso(now)
        with self.tx() as c:
            v = self.core.find_voucher(c, token) if len(token) == 43 else None
            if v is None or v["ev_venue"] != s["venue_id"]:   # unknown, another venue's, a ticket's: all the same answer
                self._log(c, s, None, "forged", now_s)
                return json_response({"result": "forged"})
            info = self._voucher_json(v, lang)
            if v["status"] == "void":
                result = "void"
            elif self._event_over(v, now):
                result = "event_over"
            elif not station_accepts(v["station_kind"], s["kind"]):
                result = "wrong_station"
            else:
                got = c.execute("UPDATE vouchers SET status = 'redeemed', redeemed_at = ?, station_id = ? "
                                "WHERE id = ? AND status = 'unused'", (now_s, s["station_id"], v["id"]))
                if got.rowcount == 1:
                    self._log(c, s, v, "accepted", now_s)
                    return json_response({"result": "accepted", "voucher": info, "redeemed_at": now_s, "repeat": False})
                cur = c.execute("SELECT status, redeemed_at, station_id FROM vouchers WHERE id = ?", (v["id"],)).fetchone()
                if cur["status"] == "redeemed":
                    at = datetime.fromisoformat(cur["redeemed_at"].replace("Z", "+00:00"))
                    if cur["station_id"] == s["station_id"] and abs((now - at).total_seconds()) <= REPEAT_SECONDS:
                        return json_response({"result": "accepted", "voucher": info, "redeemed_at": cur["redeemed_at"],
                                              "repeat": True})
                    result = "already_redeemed"
                    self._log(c, s, v, result, now_s)
                    return json_response({"result": result, "voucher": info, "redeemed_at": cur["redeemed_at"]})
                result = "void"
            self._log(c, s, v, result, now_s)
            return json_response({"result": result, "voucher": info})


def routes(app):
    st = Stations(app)
    app._stations_ext = st
    i = r"([A-Za-z0-9-]{1,64})"
    return [
        ("GET", r"/station", st.station_redirect),
        ("GET", r"/station/(.*)", st.station_file),
        ("GET", r"/api/stations", st.api_list),
        ("POST", r"/api/stations", st.api_create),
        ("POST", rf"/api/stations/{i}/code", st.api_new_code),
        ("DELETE", rf"/api/stations/{i}", st.api_revoke),
        ("GET", rf"/api/stations/{i}/log", st.api_log),
        ("POST", r"/api/station/login", st.api_login),
        ("POST", r"/api/station/logout", st.api_logout),
        ("GET", r"/api/station/me", st.api_me),
        ("POST", r"/api/station/redeem", st.api_redeem),
    ]
