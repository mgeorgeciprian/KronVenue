"""KronVenue HTTP layer: a small dependency-free WSGI app (standard library only).

    from kronvenue.api import create_app, application

`application(environ, start_response)` is a plain WSGI callable that builds itself from the
environment on first use, so gunicorn / waitress can serve `kronvenue.api:application`.
`create_app(engine, ...)` builds an explicit instance (tests, run_dev.py).

Environment (secrets only from here, never hard-coded):
  TICKET_MASTER_SECRET   required by `application` (ticket signing master secret)
  KRONVENUE_DB           SQLite path (default ./kronvenue.sqlite)
  KRONVENUE_ENV          'test' enables /api/test-payments and the fake payment provider
  KRONVENUE_BASE_URL     absolute site URL used in emails (default http://127.0.0.1:8000)
  KRONVENUE_OUTBOX       folder for saved emails (default ./kronvenue-outbox); the app never sends them itself,
                         scripts/send_mail.py delivers them over SMTP when KRONVENUE_SMTP_HOST is set (mailer.py)
  KRONVENUE_MEDIA_DIR    folder for event images (default ./kronvenue-media), see ext_posters.py
  KRONVENUE_TRUST_PROXY  '1' to take the client IP from the last X-Forwarded-For entry
  KRONVENUE_FAKE_WEBHOOK_SECRET  HMAC secret of the fake provider's webhooks

Nothing here logs tokens, door codes, API keys or query strings.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path
from urllib.parse import parse_qs

from . import buyer, i18n, mailer, pages, payments, pricing, stripe_connect, validation
from .engine import EMAIL_RE, Engine, EngineError  # noqa: F401  (EMAIL_RE: kept importable from here)

log = logging.getLogger("kronvenue")

WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC_DIR = WEB_DIR / "static"
SCAN_DIR = WEB_DIR / "scan"

MAX_BODY = 64 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
IDEM_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,128}$")
DOOR_RE = re.compile(r"^[0-9]{6}$")

SWEEP_SECONDS = 15          # how often a web request may release expired holds (no background job needed)
SCAN_FUTURE_SKEW = 120      # a scan stamped further ahead than this is a wrong phone clock: use server time

# Scripts come only from this site and the two pinned library files, never from the whole CDN host
# (cdnjs hosts many libraries with known CSP-bypass gadgets). jsQR is fetched by the scanner page and its service worker.
JSQR_URL = "https://cdnjs.cloudflare.com/ajax/libs/jsQR/1.4.0/jsQR.min.js"
CSP = ("default-src 'self'; script-src 'self' " + pages.QR_LIB_URL + " " + JSQR_URL + "; style-src 'self'; "
       "img-src 'self' data:; media-src 'self' blob:; connect-src 'self' " + JSQR_URL + "; "
       "manifest-src 'self'; worker-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; "
       "object-src 'none'")

MIME = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json", ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon", ".txt": "text/plain; charset=utf-8",
    ".woff2": "font/woff2",
}

STATUS_TEXT = {200: "OK", 201: "Created", 204: "No Content", 301: "Moved Permanently", 302: "Found", 304: "Not Modified",
               501: "Not Implemented",
               400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
               405: "Method Not Allowed", 409: "Conflict", 410: "Gone", 413: "Payload Too Large",
               415: "Unsupported Media Type", 429: "Too Many Requests", 500: "Internal Server Error",
               503: "Service Unavailable"}

CODE_STATUS = {"not_found": 404, "not_active": 409, "sold_out": 409, "bad_input": 400,
               "forbidden": 403, "expired": 410}


# --------------------------------------------------------------------------- plumbing

class ApiError(Exception):
    """An error the client sees as {"error": code, "message": text-in-chosen-language}."""

    def __init__(self, status: int, code: str, key: str = "", message: str | None = None,
                 headers: list | None = None, **params):
        super().__init__(code)
        self.status, self.code, self.key = status, code, key or f"api.{code}"
        self.raw_message, self.params, self.headers = message, params, headers or []

    def text(self, lang: str) -> str:
        if self.raw_message is not None:
            return self.raw_message
        params = dict(self.params)
        if "field" in params and f"field.{params['field']}" in i18n.RO:
            params["field"] = i18n.tr(lang, f"field.{params['field']}")
        return i18n.tr(lang, self.key, **params)


class Response:
    def __init__(self, status=200, body: bytes = b"", content_type="text/plain; charset=utf-8", headers=None):
        self.status = status
        self.body = body
        self.headers: list[tuple[str, str]] = [("Content-Type", content_type)] + list(headers or [])

    def set(self, name: str, value: str) -> None:
        self.headers = [(k, v) for k, v in self.headers if k.lower() != name.lower()]
        self.headers.append((name, value))

    def has(self, name: str) -> bool:
        return any(k.lower() == name.lower() for k, _ in self.headers)


def json_response(data, status=200, headers=None) -> Response:
    return Response(status, json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                    "application/json; charset=utf-8", headers)


def html_response(markup: str, status=200, headers=None) -> Response:
    return Response(status, markup.encode("utf-8"), "text/html; charset=utf-8", headers)


class RateLimiter:
    """In-memory sliding window per key (an IP). `add` records an event; `check` raises 429 at the limit."""

    def __init__(self, limit: int, window: float, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str) -> deque:
        q = self._hits.get(key)
        if q is None:
            return deque()
        cutoff = self.clock() - self.window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            self._hits.pop(key, None)
        return q

    def retry_after(self, key: str) -> int:
        with self._lock:
            q = self._recent(key)
            if len(q) < self.limit:
                return 0
            return max(1, int(q[0] + self.window - self.clock()) + 1)

    def add(self, key: str) -> None:
        with self._lock:
            if len(self._hits) > 20000:  # keep memory bounded
                for k in list(self._hits):
                    self._recent(k)
            self._recent(key)
            self._hits.setdefault(key, deque()).append(self.clock())

    def check(self, key: str) -> None:
        wait = self.retry_after(key)
        if wait:
            raise ApiError(429, "rate_limited", "api.rate_limited", headers=[("Retry-After", str(wait))])


class Request:
    def __init__(self, environ: dict, app: "App"):
        self.environ, self.app = environ, app
        self.method = environ.get("REQUEST_METHOD", "GET").upper()
        raw = environ.get("PATH_INFO", "/") or "/"
        try:
            self.path = raw.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            self.path = raw
        try:
            qs = parse_qs(environ.get("QUERY_STRING", ""), max_num_fields=20, keep_blank_values=True)
        except ValueError:  # more than 20 parameters: ignore them all instead of crashing outside the error handler
            qs = {}
        self.query = {k: v[0][:512] for k, v in qs.items() if v}
        self.headers = {k[5:].replace("_", "-").lower(): v for k, v in environ.items() if k.startswith("HTTP_")}
        for k in ("CONTENT_TYPE", "CONTENT_LENGTH"):
            if environ.get(k):
                self.headers[k.replace("_", "-").lower()] = environ[k]
        self.cookies = self._cookies(self.headers.get("cookie", ""))
        self.lang_from_query = self.query.get("lang") if self.query.get("lang") in i18n.LANGS else None
        self.lang = i18n.pick_lang(self.query.get("lang"), self.cookies.get("kv_lang"),
                                   self.headers.get("accept-language"))
        self._body: bytes | None = None

    @staticmethod
    def _cookies(header: str) -> dict:
        out = {}
        for part in header[:4096].split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    @property
    def ip(self) -> str:
        if self.app.env.get("KRONVENUE_TRUST_PROXY") == "1":
            xff = self.headers.get("x-forwarded-for", "")
            if xff:
                return xff.split(",")[-1].strip()[:64] or "unknown"
        return str(self.environ.get("REMOTE_ADDR") or "unknown")

    def body(self, limit: int | None = None) -> bytes:
        """The request body. `limit` raises the size cap for one route (e.g. 2 MiB for image uploads); the default stays MAX_BODY."""
        if self._body is None:
            try:
                n = int(self.environ.get("CONTENT_LENGTH") or 0)
            except ValueError:
                raise ApiError(400, "bad_input", "api.bad_input") from None
            if n < 0:
                raise ApiError(400, "bad_input", "api.bad_input")
            if n > (MAX_BODY if limit is None else limit):
                raise ApiError(413, "too_large", "api.too_large")
            self._body = self.environ["wsgi.input"].read(n) if n else b""
        return self._body

    def json(self) -> dict:
        if not self.headers.get("content-type", "").lower().startswith("application/json"):
            raise ApiError(415, "unsupported_media_type", "api.unsupported")
        try:
            data = json.loads(self.body().decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):  # RecursionError: 30,000 nested brackets
            raise ApiError(400, "bad_json", "api.bad_json") from None
        if not isinstance(data, dict):
            raise ApiError(400, "bad_json", "api.bad_json")
        return data


def _safe_file(root: Path, rel: str) -> Path | None:
    """Resolve `rel` under `root` or return None (blocks .., hidden names, drives, NUL, backslashes)."""
    if not rel or "\x00" in rel or "\\" in rel:
        return None
    parts = [p for p in rel.split("/") if p]
    if not parts:
        return None
    for p in parts:
        if p in (".", "..") or p.startswith(".") or ":" in p:
            return None
    try:
        base = root.resolve()
        cand = base.joinpath(*parts).resolve()
        if not cand.is_relative_to(base) or not cand.is_file():
            return None
    except (OSError, ValueError):
        return None
    return cand


# --------------------------------------------------------------------------- the app

class App:
    def __init__(self, engine: Engine, *, env=None, provider=None, outbox_dir=None, base_url=None, limits=None):
        self.engine = engine
        self.env = env if env is not None else os.environ
        self.base_url = (base_url or self.env.get("KRONVENUE_BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
        self.outbox = Path(outbox_dir or self.env.get("KRONVENUE_OUTBOX") or "kronvenue-outbox")
        if provider is None and self.env.get("STRIPE_SECRET_KEY"):
            # real card payments: Stripe Connect direct charges (test keys in pilot, live keys in production)
            provider = stripe_connect.from_env(self.env, engine.db_path, self.base_url, engine.platform_fee_estimate)
        if provider is None and self.env.get("KRONVENUE_ENV") == "test":
            provider = payments.FakeProvider()
        self.provider = provider
        self.webhook_hooks: list = []  # callables (parsed webhook event) run after each verified webhook (ext_stripe)
        lim = {"venue_create": (10, 3600), "login_fail": (10, 600), "auth_fail": (20, 600),
               "invite_fail": (10, 600), "checkout": (60, 600), "key_change": (5, 3600)}
        lim.update(limits or {})
        self.rl = {name: RateLimiter(n, w) for name, (n, w) in lim.items()}
        self._ev_cache: dict[str, dict] = {}
        self._order_lang: dict[str, str] = {}
        self._lock = threading.Lock()
        self._last_sweep: float | None = None
        self.ticket_hooks: list = []  # extensions add callables (lang, order, event) -> dict for the ticket page (ext_wallet)
        self.event_media_hooks: list = []  # callables (req, event view) -> {'top','head','scripts'} for the event page (ext_posters)
        self.card_hooks: list = []  # callables (list of event views) that decorate the cards on the home page (ext_posters)
        self.brand_hook = None  # ext_sites: (event id, lang) -> the venue's branding (active Brand plan) or None, see brand_for
        self.routes = self._routes()
        self._load_extensions()

    # ------------------------------------------------------------------ extensions
    # Each extension is a module `kronvenue.<name>` that defines `routes(app) -> [(method, regex, handler)]`.
    # Handlers have the same signature as the built-in ones: handler(req, *regex_groups) -> Response.
    # Extensions own their own tables (created lazily by the module) and call only documented Engine methods.
    EXTENSIONS = ("ext_seating", "ext_buyer", "ext_pos", "ext_sites", "ext_posters", "ext_apidocs", "ext_wallet", "ext_hall",
                  "ext_bundles", "ext_stations", "ext_directory", "ext_admin", "ext_prices", "ext_members", "ext_stripe",
                  "ext_legal", "ext_refunds", "ext_export", "ext_eventedit", "ext_payissues", "ext_consent")  # ext_consent last: it wraps every checkout handler

    def _load_extensions(self) -> None:
        import importlib
        for name in self.EXTENSIONS:
            try:
                mod = importlib.import_module(f"kronvenue.{name}")
            except ModuleNotFoundError as e:
                if e.name == f"kronvenue.{name}":
                    continue  # not built yet
                raise
            extra = [(m, re.compile(p), h) for m, p, h in mod.routes(self)]
            self.routes = extra + self.routes  # extension routes win over the generic static route

    # ------------------------------------------------------------------ routing
    def _routes(self):
        i = r"([A-Za-z0-9-]{1,64})"
        table = [
            ("GET", r"/", self.page_home),
            ("GET", r"/start", self.page_start),
            ("GET", r"/dashboard", self.page_dashboard),
            ("GET", rf"/e/{i}", self.page_event),
            ("GET", rf"/e/{i}/door-code", self.page_door),
            ("GET", rf"/t/{i}", self.page_ticket),
            ("GET", r"/healthz", self.healthz),
            ("GET", r"/robots.txt", self.robots),
            ("GET", r"/scan", self.scan_redirect),
            ("GET", r"/scan/(.*)", self.scan_file),
            ("GET", r"/static/i18n\.js", self.i18n_js),
            ("GET", r"/static/(.+)", self.static_file),
            # --- REST contract
            ("POST", r"/api/venues", self.api_create_venue),
            ("GET", r"/api/venues/me", self.api_venue_me),
            ("POST", r"/api/venues/me/api-key", self.api_new_key),
            ("PUT", r"/api/venues/me/profile", self.api_profile),
            ("POST", r"/api/venues/me/payout", self.api_payout),
            ("GET", r"/api/venues/me/dashboard", self.api_dashboard),
            ("POST", r"/api/events", self.api_create_event),
            ("POST", rf"/api/events/{i}/publish", self.api_publish),
            ("POST", rf"/api/events/{i}/door-code", self.api_door_code),
            ("GET", r"/api/public/events", self.api_public_events),
            ("GET", rf"/api/public/events/{i}", self.api_public_event),
            ("POST", r"/api/checkout", self.api_checkout),
            ("POST", rf"/api/test-payments/{i}/complete", self.api_test_payment),
            ("POST", r"/api/webhooks/payments", self.api_webhook),
            ("GET", rf"/api/orders/{i}", self.api_order),
            ("POST", r"/api/scanner/login", self.api_scanner_login),
            ("GET", r"/api/scanner/manifest", self.api_scanner_manifest),
            ("POST", r"/api/scanner/scan", self.api_scanner_scan),
            ("POST", r"/api/scanner/sync", self.api_scanner_sync),
        ]
        return [(m, re.compile(p), h) for m, p, h in table]

    def dispatch(self, req: Request) -> Response:
        method = "GET" if req.method == "HEAD" else req.method
        allowed = []
        for m, rx, handler in self.routes:
            hit = rx.fullmatch(req.path)
            if not hit:
                continue
            if m == method:
                return handler(req, *hit.groups())
            allowed.append(m)
        if allowed:
            raise ApiError(405, "method_not_allowed", "api.method", headers=[("Allow", ", ".join(sorted(set(allowed))))])
        if req.path.startswith("/api/"):
            raise ApiError(404, "not_found", "api.nf_route")
        raise ApiError(404, "not_found", "api.not_found")

    def sweep(self) -> None:
        """Release expired checkout holds, at most every SWEEP_SECONDS. `kronvenue.api:application` has no
        background job, so without this abandoned holds would keep tickets locked for ever."""
        now = self.engine.clock()
        last = self._last_sweep
        if last is not None and 0 <= now - last < SWEEP_SECONDS:
            return
        self._last_sweep = now
        try:
            self.engine.expire_holds()
        except Exception as e:  # a failed sweep must never fail the request
            log.error("expire_holds failed: %s", type(e).__name__)

    def __call__(self, environ, start_response):
        req = Request(environ, self)
        if not req.path.startswith(("/static/", "/scan", "/media/")):
            self.sweep()
        try:
            resp = self.dispatch(req)
        except ApiError as e:
            resp = self.error_response(req, e)
        except EngineError as e:
            resp = self.error_response(req, self.from_engine(e))
        except Exception as e:  # never leak details; log type and route only (no query string)
            log.error("unhandled %s on %s %s", type(e).__name__, req.method, req.path, exc_info=False)
            resp = self.error_response(req, ApiError(500, "server_error", "api.server"))
        self.finalize(req, resp)
        body = b"" if req.method == "HEAD" else resp.body
        resp.set("Content-Length", str(len(resp.body)))
        start_response(f"{resp.status} {STATUS_TEXT.get(resp.status, 'Status')}", resp.headers)
        return [body]

    # ------------------------------------------------------------------ responses
    def from_engine(self, e: EngineError, *, hide_forbidden: bool = False) -> ApiError:
        if getattr(e, "validation", None) is not None:  # a value kronvenue.validation refused: specific code and field
            return ValidationApiError(e.validation)
        if e.code == "forbidden" and "too many" in e.message:
            return ApiError(429, "rate_limited", "api.rate_limited", headers=[("Retry-After", "60")])
        if hide_forbidden and e.code == "forbidden":
            return ApiError(404, "not_found", "api.nf_event")
        return _EngineApiError(CODE_STATUS.get(e.code, 400), e.code, e.message)

    def error_response(self, req: Request, err: ApiError) -> Response:
        lang = req.lang
        if req.path.startswith("/api/"):
            body = {"error": err.code, "message": err.text(lang)}
            body.update(getattr(err, "extra", None) or {})  # validation errors add `field` (and `suggestion`)
            return json_response(body, err.status, err.headers)
        status = err.status if err.status in (404, 405, 429, 500) else (404 if err.status in (400, 403, 410) else err.status)
        if err.code == "event_cancelled":     # a cancelled event says so (and that buyers get their money back)
            status = 410
        resp = html_response(pages.error_page(lang, status, None if status in (404, 405, 500) else err.text(lang)), status,
                             err.headers)
        return resp

    def finalize(self, req: Request, resp: Response) -> None:
        if not resp.has("Content-Security-Policy"):  # a handler may set a stricter one (images: default-src 'none'; sandbox)
            resp.set("Content-Security-Policy", CSP)
        resp.set("X-Content-Type-Options", "nosniff")
        resp.set("Referrer-Policy", "no-referrer")
        resp.set("X-Frame-Options", "DENY")
        resp.set("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")
        resp.set("Cross-Origin-Opener-Policy", "same-origin")
        if self.base_url.startswith("https://"):
            resp.set("Strict-Transport-Security", "max-age=31536000")
        if not resp.has("Cache-Control"):
            resp.set("Cache-Control", "no-store")
        if req.lang_from_query:
            secure = "; Secure" if self.base_url.startswith("https://") else ""
            resp.headers.append(("Set-Cookie", f"kv_lang={req.lang_from_query}; Path=/; Max-Age=31536000; SameSite=Lax{secure}"))
        if resp.has("Content-Type") and not resp.has("Vary"):
            resp.headers.append(("Vary", "Accept-Language, Cookie"))

    def page(self, req: Request, markup: str, *, private: bool = False, status: int = 200) -> Response:
        resp = html_response(markup, status)
        if private:
            resp.set("Cache-Control", "no-store")
            resp.set("X-Robots-Tag", "noindex, nofollow")
        return resp

    # ------------------------------------------------------------------ helpers
    def now(self) -> datetime:
        return datetime.fromtimestamp(self.engine.clock(), tz=timezone.utc)

    def test_mode(self) -> bool:
        return self.env.get("KRONVENUE_ENV") == "test"

    def _venue_public(self, venue_id: str, cache: dict) -> dict:
        if venue_id not in cache:
            try:
                v = self.engine.get_venue(venue_id)
                cache[venue_id] = {"name": v.get("name"), "address": v.get("address"), "city": v.get("city")}
            except EngineError:
                cache[venue_id] = {"name": None, "address": None, "city": None}
        return cache[venue_id]

    def event_view(self, ev: dict, *, owner: bool = False, quotes: bool = False, vcache: dict | None = None) -> dict:
        out = {"id": ev["id"], "event_id": ev["id"], "title": ev["title"], "starts_at": ev["starts_at"],
               "price_bani": ev["price_bani"], "currency": ev.get("currency", "RON"), "capacity": ev["capacity"],
               "remaining": ev["remaining"], "visibility": ev["visibility"], "status": ev["status"],
               "venue": self._venue_public(ev["venue_id"], vcache if vcache is not None else {})}
        out["require_phone"] = bool(ev.get("require_phone", True))  # does checkout ask the buyer for a phone number?
        out["min_age"] = ev.get("min_age")  # the event's age limit (16, 18 or null); the door scanner shows "Check age" (kronvenue/age.py)
        if quotes:
            out["quotes"] = []
            for q in range(1, 11):
                z = pricing.quote_order(ev["price_bani"], q)
                out["quotes"].append({"qty": q, "subtotal_bani": z.subtotal, "buyer_fee_bani": z.buyer_fee,
                                      "total_bani": z.total})
        if owner:
            out.update({"sold": ev["sold"], "tier": ev.get("tier"), "flat_fee_bani": ev.get("flat_fee_bani", 0),
                        "published_at": ev.get("published_at")})
        return out

    @staticmethod
    def venue_view(v: dict) -> dict:
        acct = v.get("payout_account") or ""
        used = v.get("free_events_used", 0)
        return {"venue_id": v["id"], "owner_email": v["owner_email"], "name": v.get("name"),
                "address": v.get("address"), "city": v.get("city"), "capacity": v.get("capacity"),
                "company_tax_id": v.get("company_tax_id"), "onboarding": v["onboarding"],
                "payout_linked": bool(acct), "payout_masked": ("..." + acct[-4:]) if acct else None,
                "free_events_used": used, "free_events_left": max(0, pricing.FREE_EVENTS - used),
                "free_events_total": pricing.FREE_EVENTS, "free_event_max_tickets": pricing.FREE_EVENT_MAX_TICKETS}

    def event_for_order(self, event_id: str) -> dict | None:
        """Title/date of an event for ticket pages and emails (the order id is the capability)."""
        with self._lock:
            cached = self._ev_cache.get(event_id)
        if cached:
            return cached
        try:
            try:
                ev = self.engine.get_event(event_id)
            except EngineError as e:
                if e.code != "forbidden":
                    raise
                ev = self.engine.scanner_manifest(event_id)["event"]  # private event: no invite needed here
        except EngineError:
            return None
        return self._remember_event(ev)

    def _remember_event(self, ev: dict) -> dict:
        info = {"id": ev["id"], "title": ev["title"], "starts_at": ev["starts_at"]}
        with self._lock:
            if len(self._ev_cache) > 2000:
                self._ev_cache.clear()
            self._ev_cache[ev["id"]] = info
        return info

    def order_view(self, order: dict, *, payment: dict | None = None, event: dict | None = None) -> dict:
        out = {k: order[k] for k in ("status", "qty", "subtotal_bani", "buyer_fee_bani", "total_bani",
                                     "hold_expires_at", "event_id") if k in order}
        out["order_id"] = out["id"] = order["id"]
        if "tickets" in order:
            out["tickets"] = [{"ticket_id": t["id"], "id": t["id"], "token": t["token"],
                               "used_at": t["used_at"], "void": t["void"]} for t in order["tickets"]]
        if payment is not None:
            out["payment"] = payment
        if event is not None:
            out["event"] = event
        return out

    def save_email(self, order_id: str, lang: str | None = None) -> None:
        """Write the confirmation email to the outbox folder as an .eml file. The app never sends it itself: the mail
        sender (kronvenue/mailer.py, scripts/send_mail.py) delivers the outbox when SMTP is configured."""
        try:
            order = self.engine.get_order(order_id)
            if order["status"] != "paid" or not (order.get("tickets") or order.get("lines")):  # a food pre-order has no ticket
                return
            path = self.outbox / f"order-{order['id']}.eml"
            if mailer.already_handled(self.outbox, path.name):   # queued, being sent, sent or failed: never twice
                return
            lang = lang or self._order_lang.get(order["id"]) or i18n.DEFAULT
            event = self.event_for_order(order["event_id"])
            subject, text, htm = pages.render_email(lang, order, event, self.base_url,
                                                    brand=self.brand_for(order["event_id"], lang))
            msg = EmailMessage()
            msg["From"] = "KronVenue <no-reply@kronvenue.invalid>"
            msg["To"] = order["buyer_email"]
            msg["Subject"] = subject
            msg["Date"] = formatdate(localtime=False)
            msg["Message-ID"] = f"<{uuid.uuid4()}@kronvenue.invalid>"
            msg["X-KronVenue-Outbox"] = "saved-not-sent"
            msg.set_content(text)
            msg.add_alternative(htm, subtype="html")
            self.outbox.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(bytes(msg))
            os.replace(tmp, path)
        except (OSError, EngineError, ValueError) as e:
            log.error("outbox write failed: %s", type(e).__name__)

    # --- auth
    def venue_id(self, req: Request) -> str:
        self.rl["auth_fail"].check(req.ip)
        key = req.headers.get("x-venue-key", "")
        if not key:
            raise ApiError(401, "unauthorized", "api.unauthorized")
        vid = self.engine.authenticate_venue(key)
        if not vid:
            self.rl["auth_fail"].add(req.ip)
            raise ApiError(401, "unauthorized", "api.unauthorized")
        return vid

    def scanner_event(self, req: Request) -> str:
        self.rl["auth_fail"].check(req.ip)
        auth = req.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        eid = self.engine.scanner_session(token) if token else None
        if not eid:
            if token:
                self.rl["auth_fail"].add(req.ip)
            raise ApiError(401, "unauthorized", "api.session")
        return eid

    def owned_event(self, vid: str, event_id: str) -> dict:
        if not ID_RE.match(event_id):
            raise ApiError(404, "not_found", "api.nf_event")
        for row in self.engine.venue_dashboard(vid)["events"]:
            if row["event"]["id"] == event_id:
                return row["event"]
        raise ApiError(404, "not_found", "api.nf_event")

    @staticmethod
    def need_id(value, name="event_id") -> str:
        if not isinstance(value, str) or not ID_RE.match(value):
            raise ApiError(400, "bad_input", "api.v_id")
        return value

    @staticmethod
    def need_email(value) -> str:
        """The owner's email (venue sign-up): the same strict check as the buyer's, the older bad_input answer."""
        try:
            return validation.email(value)
        except validation.ValidationError:
            raise ApiError(400, "bad_input", "api.v_email") from None

    def buyer_details(self, b: dict) -> dict:
        """{'name', 'email', 'phone'} of a checkout body, checked in form order (see kronvenue.buyer). Used by every
        checkout handler (also the seat one). Raises ValidationApiError: 400, a specific `error` code and the `field`."""
        try:
            return buyer.check_checkout(b, block_disposable=self.env.get("KRONVENUE_BLOCK_DISPOSABLE_EMAIL") == "1")
        except validation.ValidationError as e:
            raise ValidationApiError(e) from None

    @staticmethod
    def need_phone(details: dict, ev: dict) -> None:
        """A venue can turn the phone question off per event (`require_phone`); by default checkout needs one."""
        try:
            buyer.need_phone(details, ev)
        except validation.ValidationError as e:
            raise ValidationApiError(e) from None

    # ------------------------------------------------------------------ pages
    def page_home(self, req):
        vcache: dict = {}
        events = [self.event_view(e, vcache=vcache) for e in self.engine.list_public_events()]
        for hook in self.card_hooks:  # e.g. ext_posters: the poster of each card (only the 12 cards the page shows)
            hook(events[:12])
        return self.page(req, pages.landing(req.lang, events))

    def page_start(self, req):
        payout = "stripe" if getattr(self.provider, "name", "") == "stripe" else "iban"
        return self.page(req, pages.start_page(req.lang, payout=payout), private=True)

    def page_dashboard(self, req):
        return self.page(req, pages.dashboard_page(req.lang), private=True)

    def page_door(self, req, event_id):
        return self.page(req, pages.doorcode_page(req.lang, event_id), private=True)

    def _public_event(self, req, event_id: str, invite) -> dict:
        """Engine event for a visitor. Private/draft/unknown all look like 'not found'."""
        if invite is not None and (not isinstance(invite, str) or len(invite) > 128):
            invite = None
        self.rl["invite_fail"].check(req.ip)
        try:
            ev = self.engine.get_event(event_id, invite)
        except EngineError as e:
            if e.code == "forbidden" and "too many" not in e.message:
                self.rl["invite_fail"].add(req.ip)
            raise self.from_engine(e, hide_forbidden=True) from None
        if ev["status"] == "cancelled":
            raise ApiError(410, "event_cancelled", "api.event_cancelled")
        if ev["status"] != "published":
            raise ApiError(404, "not_found", "api.nf_event")
        return ev

    def page_event(self, req, event_id):
        ev = self._public_event(req, event_id, req.query.get("invite"))
        self._remember_event(ev)
        view = self.event_view(ev, quotes=True)
        reason = ""
        if ev["remaining"] <= 0:
            reason = "sold_out"
        elif datetime.fromisoformat(ev["starts_at"]) <= self.now():
            reason = "ended"
        return self.page(req, pages.event_page(req.lang, view, on_sale_reason=reason, test_mode=self.test_mode(),
                                               media=self.event_media(req, view)),
                         private=ev["visibility"] == "private")

    def event_media(self, req, view: dict) -> dict | None:
        """Extra parts of an event page from the extensions (ext_posters): {'top': html, 'head': html, 'scripts': names}."""
        merged: dict = {}
        for hook in self.event_media_hooks:
            try:
                part = hook(req, view) or {}
            except Exception as e:  # a broken extension must never take the event page down
                log.error("event page hook failed: %s", type(e).__name__)
                continue
            for k in ("top", "head", "bundles", "consent"):  # consent: ext_consent's opt-in boxes under the buyer fields
                if part.get(k):
                    merged[k] = merged.get(k, "") + part[k]
            if part.get("scripts"):
                merged["scripts"] = (*merged.get("scripts", ()), *part["scripts"])
        brand = self.brand_for(view["id"], req.lang)  # the venue's logo and colours (ext_sites, Brand plan)
        if brand:
            merged["brand"] = brand
        return merged or None

    def brand_for(self, event_id: str, lang: str) -> dict | None:
        """The venue's branding for the event page, checkout, ticket page, ticket email and Wallet pass of an event, or
        None for the KronVenue look (no ext_sites, no site, or no active Brand plan). Never raises."""
        if self.brand_hook is None:
            return None
        try:
            return self.brand_hook(event_id, lang)
        except Exception as e:  # branding must never take a buyer page, an email or a pass down
            log.error("brand hook failed: %s", type(e).__name__)
            return None

    def page_ticket(self, req, order_id):
        order = self.engine.get_order(order_id)
        event = self.event_for_order(order["event_id"])
        extras = []
        for hook in self.ticket_hooks:  # e.g. ext_wallet: buttons under each ticket
            try:
                extras.append(hook(req.lang, order, event))
            except Exception as e:  # a broken extension must never take the ticket page down
                log.error("ticket page hook failed: %s", type(e).__name__)
        return self.page(req, pages.ticket_page(req.lang, order, event, extras=extras,
                                                brand=self.brand_for(order["event_id"], req.lang)), private=True)

    def healthz(self, req):
        """Uptime probe: 200 when the app and its database answer, 503 otherwise (no detail is given out)."""
        try:
            ok = self.engine.ping()
        except Exception as e:
            log.error("healthz: database check failed: %s", type(e).__name__)
            ok = False
        return json_response({"ok": ok}, 200 if ok else 503)

    def robots(self, req):
        return Response(200, b"User-agent: *\nDisallow: /api/\nDisallow: /t/\nDisallow: /dashboard\nDisallow: /start\n")

    def i18n_js(self, req):
        resp = Response(200, i18n.script_js().encode("utf-8"), MIME[".js"])
        resp.set("Cache-Control", "no-cache")
        return resp

    # ------------------------------------------------------------------ static files
    def _serve(self, req, root: Path, rel: str, *, cache: str) -> Response:
        path = _safe_file(root, rel)
        if path is None:
            raise ApiError(404, "not_found", "api.not_found")
        st = path.stat()
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        ctype = MIME.get(path.suffix.lower(), "application/octet-stream")
        extra = [("ETag", etag), ("Cache-Control", cache)]
        if req.headers.get("if-none-match") == etag:
            r = Response(304, b"", ctype, extra)
            return r
        resp = Response(200, path.read_bytes(), ctype, extra)
        return resp

    def static_file(self, req, rel):
        return self._serve(req, STATIC_DIR, rel, cache="public, max-age=300")

    def scan_redirect(self, req):
        return Response(301, b"", "text/plain; charset=utf-8", [("Location", "/scan/")])

    def scan_file(self, req, rel):
        resp = self._serve(req, SCAN_DIR, rel or "index.html", cache="no-cache")
        if (rel or "") == "sw.js":
            resp.set("Service-Worker-Allowed", "/scan/")
        return resp

    # ------------------------------------------------------------------ REST: venues
    def api_create_venue(self, req):
        self.rl["venue_create"].check(req.ip)
        body = req.json()
        email = self.need_email(body.get("owner_email"))
        self.rl["venue_create"].add(req.ip)
        res = self.engine.create_venue(email)
        return json_response({"venue_id": res["venue_id"], "api_key": res["api_key"]}, 201)

    def api_venue_me(self, req):
        vid = self.venue_id(req)
        return json_response(self.venue_view(self.engine.get_venue(vid)))

    def api_new_key(self, req):
        """POST /api/venues/me/api-key {confirm: true}: a new key for the venue; the one sent stops working at once."""
        vid = self.venue_id(req)
        if req.json().get("confirm") is not True:
            err = ApiError(400, "bad_input", "apikey.v_confirm")
            err.extra = {"field": "confirm"}
            raise err
        self.rl["key_change"].check(vid)
        self.rl["key_change"].add(vid)
        res = self.engine.rotate_venue_key(vid)
        log.info("venue api key replaced from the dashboard: venue=%s", vid)
        resp = json_response(res)
        resp.set("Cache-Control", "no-store")
        return resp

    def api_profile(self, req):
        vid = self.venue_id(req)
        b = req.json()
        v = self.engine.save_profile(vid, b.get("name"), b.get("address"), b.get("city"), b.get("capacity"),
                                     b.get("company_tax_id"))
        return json_response(self.venue_view(v))

    def api_payout(self, req):
        vid = self.venue_id(req)
        ref = req.json().get("account_ref")
        if not isinstance(ref, str) or not ref.strip() or len(ref) > 128:
            raise ApiError(400, "bad_input", "api.v_text", field="account_ref", n=128)
        ref = ref.strip()
        if payments.valid_iban(ref):
            ref = "".join(ref.split()).upper()
        elif not self.test_mode():
            raise ApiError(400, "bad_input", "api.v_iban")
        return json_response(self.venue_view(self.engine.link_payout(vid, ref)))

    def api_dashboard(self, req):
        vid = self.venue_id(req)
        d = self.engine.venue_dashboard(vid)
        vcache: dict = {}
        rows = [{"event": self.event_view(r["event"], owner=True, vcache=vcache), "sold": r["sold"], "held": r["held"],
                 "remaining": r["remaining"], "gross_bani": r["gross_bani"], "buyer_fees_bani": r["buyer_fees_bani"],
                 "commission_bani": r["commission_bani"], "refund_due_orders": r.get("refund_due_orders", 0)}
                for r in d["events"]]
        issues = self.engine.payment_issues(vid, status="open", limit=50)   # second payments on paid orders: refund by hand
        keep = ("id", "created_at", "order_id", "event_id", "event_title", "psp_ref", "amount_bani", "order_total_bani")
        return json_response({"venue": self.venue_view(self.engine.get_venue(vid)), "events": rows,
                              "month_tickets": d["month_tickets"], "month_total_due_bani": d["month_total_due_bani"],
                              "payment_issues": {"open": issues["open"],
                                                 "items": [{k: x[k] for k in keep} for x in issues["items"]]}})

    # ------------------------------------------------------------------ REST: events
    def api_create_event(self, req):
        vid = self.venue_id(req)
        b = req.json()
        vis = b.get("visibility", "public")
        ask_phone = b.get("require_phone", True)
        if not isinstance(ask_phone, bool):
            raise ValidationApiError(validation.ValidationError("bad_input", field="require_phone"),
                                     key="buyer.err_require_phone")
        ev = self.engine.create_event(vid, b.get("title"), b.get("starts_at"), b.get("capacity"),
                                      b.get("price_bani"), vis, require_phone=ask_phone)
        out = self.event_view(ev, owner=True)
        token = ev.get("invite_token")
        if token:  # shown here once; only its hash is stored
            out["invite_token"] = token
            out["invite_url"] = f"{self.base_url}/e/{ev['id']}?invite={token}"
        return json_response(out, 201)

    def api_publish(self, req, event_id):
        vid = self.venue_id(req)
        self.owned_event(vid, event_id)
        return json_response(self.event_view(self.engine.publish_event(event_id), owner=True))

    def api_door_code(self, req, event_id):
        vid = self.venue_id(req)
        self.owned_event(vid, event_id)
        return json_response({"event_id": event_id, "door_code": self.engine.set_door_code(event_id)})

    def api_public_events(self, req):
        city = req.query.get("city")
        if city is not None:
            city = city.strip()[:100] or None
        vcache: dict = {}
        events = [self.event_view(e, vcache=vcache) for e in self.engine.list_public_events(city)]
        return json_response({"events": events})

    def api_public_event(self, req, event_id):
        invite = req.headers.get("x-invite-token") or req.query.get("invite")
        ev = self._public_event(req, event_id, invite)
        self._remember_event(ev)
        return json_response(self.event_view(ev, quotes=True))

    # ------------------------------------------------------------------ REST: checkout and payments
    def api_checkout(self, req):
        self.rl["checkout"].check(req.ip)
        self.rl["checkout"].add(req.ip)
        b = req.json()
        event_id = self.need_id(b.get("event_id"))
        who = self.buyer_details(b)  # name, email, phone: the server is the authority, whatever the browser checked
        qty = b.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, int) or not 1 <= qty <= 10:
            raise ApiError(400, "bad_input", "api.v_qty")
        idem = b.get("idempotency_key")
        if not isinstance(idem, str) or not IDEM_RE.match(idem):
            raise ApiError(400, "bad_input", "api.v_idem")
        invite = b.get("invite_token")
        if invite is not None and (not isinstance(invite, str) or len(invite) > 128):
            raise ApiError(400, "bad_input", "api.v_invite")
        self.rl["invite_fail"].check(req.ip)
        try:
            ev = self.engine.get_event(event_id, invite)  # also validates the invite token
            self.need_phone(who, ev)
            if ev["price_bani"] > 0 and self.provider is None:
                raise ApiError(503, "payments_unavailable", "api.no_payments")  # before holding any stock
            order = self.engine.reserve(event_id, who["email"], qty, idem, invite_token=invite,
                                        buyer_name=who["name"], buyer_phone=who["phone"])
        except EngineError as e:
            if e.code == "forbidden" and "too many" not in e.message:
                self.rl["invite_fail"].add(req.ip)
            raise self.from_engine(e, hide_forbidden=True) from None
        self._remember_event(ev)
        with self._lock:
            if len(self._order_lang) > 5000:
                self._order_lang.clear()
            self._order_lang[order["id"]] = req.lang
        payment = None
        if order["status"] == "paid":
            self.save_email(order["id"], req.lang)
            order = self.engine.get_order(order["id"])
        elif order["status"] == "pending":
            payment = self.start_payment(order)
        return json_response(self.order_view(order, payment=payment, event=self._event_summary(ev)))

    def start_payment(self, order: dict) -> dict:
        """The payment provider's checkout for a pending order (every checkout route calls this). When it cannot start,
        the order is cancelled at once, so its tickets and seats go back on sale, and the buyer gets a 503."""
        if self.provider is None:
            self._cancel_quietly(order["id"])
            raise ApiError(503, "payments_unavailable", "api.no_payments")
        try:
            payment = dict(self.provider.create_checkout(order))
        except stripe_connect.NotReady:
            self._cancel_quietly(order["id"])
            raise ApiError(503, "payments_unavailable", "api.no_payments_venue") from None
        except stripe_connect.StripeError as e:
            log.error("checkout with %s failed: %s %s", self.provider.name, e.status, e.code)
            self._cancel_quietly(order["id"])
            raise ApiError(503, "payments_unavailable", "api.no_payments") from None
        payment["test_mode"] = self.test_mode()
        return payment

    def _cancel_quietly(self, order_id: str) -> None:
        try:
            self.engine.cancel_order(order_id)
        except EngineError:
            pass

    @staticmethod
    def _event_summary(ev: dict) -> dict:
        return {"id": ev["id"], "title": ev["title"], "starts_at": ev["starts_at"]}

    def api_test_payment(self, req, order_id):
        # only the fake provider: with real (even test) Stripe keys an order is paid on Stripe, never by this route
        if not self.test_mode() or not isinstance(self.provider, payments.FakeProvider):
            raise ApiError(404, "not_found", "api.nf_route")
        self.engine.get_order(order_id)  # 404 if unknown
        self.engine.confirm_paid(f"test-{order_id}", order_id, f"test-{order_id}")
        self.save_email(order_id, req.lang)
        return json_response(self.order_view(self.engine.get_order(order_id)))

    def api_webhook(self, req):
        if self.provider is None:
            raise ApiError(404, "not_found", "api.nf_route")
        headers = {k: v for k, v in req.headers.items()}
        try:
            evt = self.provider.parse_webhook(headers, req.body())
        except payments.PaymentError as e:
            status = 401 if e.code == "bad_signature" else 400
            raise ApiError(status, e.code, "api.bad_signature" if e.code == "bad_signature" else "api.bad_payload") from None
        if evt["paid"]:
            self.engine.confirm_paid(evt["psp_event_id"], evt["order_id"], evt["psp_ref"],
                                     amount_bani=evt.get("amount_bani"))
            self.save_email(evt["order_id"])
        for hook in self.webhook_hooks:
            hook(evt)
        return json_response({"ok": True})

    def api_order(self, req, order_id):
        order = self.engine.get_order(order_id)
        return json_response(self.order_view(order, event=self.event_for_order(order["event_id"])))

    # ------------------------------------------------------------------ REST: scanner
    def api_scanner_login(self, req):
        self.rl["login_fail"].check(req.ip)
        b = req.json()
        event_id, code = b.get("event_id"), b.get("door_code")
        if not isinstance(event_id, str) or not ID_RE.match(event_id) or not isinstance(code, str) or not DOOR_RE.match(code):
            self.rl["login_fail"].add(req.ip)
            raise ApiError(403, "forbidden", "api.login_failed")
        try:
            res = self.engine.scanner_login(event_id, code)
        except EngineError as e:
            if "too many" in e.message:
                raise self.from_engine(e) from None
            self.rl["login_fail"].add(req.ip)
            raise ApiError(403, "forbidden", "api.login_failed") from None
        return json_response({"session": res["session"], "event": self.event_view(res["event"])})

    def api_scanner_manifest(self, req):
        eid = self.scanner_event(req)
        m = self.engine.scanner_manifest(eid)
        m["event"] = self.event_view(m["event"])
        return json_response(m)

    def api_scanner_scan(self, req):
        eid = self.scanner_event(req)
        b = req.json()
        for k in ("token", "device_id", "scanned_at"):
            if not isinstance(b.get(k), str) or len(b[k]) > 128:
                raise ApiError(400, "bad_input", "api.v_text", field=k, n=128)
        # First scan wins by the phone's own clock: a phone set years ahead must not out-rank honest scans.
        return json_response(self.engine.scan(eid, b["token"], b["device_id"], b["scanned_at"],
                                              max_future_skew=SCAN_FUTURE_SKEW))

    def api_scanner_sync(self, req):
        eid = self.scanner_event(req)
        b = req.json()
        scans = b.get("scans")
        if not isinstance(scans, list) or len(scans) > 1000:
            raise ApiError(400, "bad_input", "api.e_scans")
        device = b.get("device_id")
        if not isinstance(device, str) or len(device) > 128:
            raise ApiError(400, "bad_input", "api.v_text", field="device_id", n=128)
        return json_response({"results": self.engine.sync_scans(eid, device, scans, max_future_skew=SCAN_FUTURE_SKEW)})


class ValidationApiError(ApiError):
    """400 for a value kronvenue.validation refused. `error` is the specific stable code (email_invalid, phone_too_short,
    date_in_past ...), `message` is in the request's language, `field` names the input to mark, and `suggestion` (an
    email with a likely typo) is a fix the buyer may accept. Nothing is ever corrected on the server."""

    def __init__(self, e: validation.ValidationError, key: str | None = None):
        super().__init__(400, e.code, key or buyer.message_key(e.code))
        self.extra = {"field": e.field}
        if e.suggestion:
            self.extra["suggestion"] = e.suggestion


class _EngineApiError(ApiError):
    """ApiError built from an EngineError: the text is localised from the engine's stable wording."""

    def __init__(self, status: int, code: str, engine_message: str):
        super().__init__(status, code)
        self._engine_message = engine_message

    def text(self, lang: str) -> str:
        return i18n.engine_message(lang, self.code, self._engine_message)


# --------------------------------------------------------------------------- factories

def create_app(engine: Engine, **kw) -> App:
    return App(engine, **kw)


_default_app: App | None = None
_default_lock = threading.Lock()


def create_app_from_env() -> App:
    secret = os.environ.get("TICKET_MASTER_SECRET", "")
    if len(secret) < 16 or secret == "change-me":
        raise RuntimeError("Set TICKET_MASTER_SECRET to 16+ random characters (see .env.example).")
    engine = Engine(os.environ.get("KRONVENUE_DB", "kronvenue.sqlite"), secret.encode("utf-8"))
    return App(engine)


def application(environ, start_response):
    """Plain WSGI entry point (gunicorn kronvenue.api:application)."""
    global _default_app
    if _default_app is None:
        with _default_lock:
            if _default_app is None:
                _default_app = create_app_from_env()
    return _default_app(environ, start_response)
