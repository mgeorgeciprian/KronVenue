"""Outbound webhooks to the platform owner's CRM: endpoints, the outbox, signing and a guarded delivery.

Events: venue.created, venue.activated (onboarding complete), plan.granted, plan.extended, plan.revoked and
plan.expiring (7 and 1 days before the last day; scripts/notify.py, meant for cron). An event is written to
`webhook_outbox` (one row per subscribed endpoint, deduplicated by `dedupe_key`) in the same transaction as the change
that caused it, and scripts/deliver_webhooks.py sends what is due: retries with exponential backoff, MAX_ATTEMPTS, then
the row is 'dead' (kept for inspection).

Signing: header `KronVenue-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>." + raw body>`. A receiver
recomputes it with the endpoint's secret, compares in constant time and refuses a timestamp more than REPLAY_WINDOW
seconds away from its clock (`verify` below is the reference). The secret is shown once when the endpoint is
registered; it is DERIVED from TICKET_MASTER_SECRET and a random per-endpoint salt, so the database alone never holds
it (rotating the master secret changes every webhook secret: register the endpoints again).

SSRF guard (`check_url`, `resolve_public`, `https_transport`): https only, no user name or password in the URL, no
IP literal or name that is private, loopback, link-local (169.254.169.254, the cloud metadata address), CGNAT,
multicast, reserved or unspecified; the host is resolved at send time, EVERY address must be public, and the connection
goes to the address that was checked (no second lookup, so DNS rebinding cannot swap it). Redirects are never followed.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import re
import secrets
import socket
import ssl
import uuid
from datetime import date, timedelta
from urllib.parse import urlsplit

from .admin_auth import has_table, iso, transaction, write_audit

EVENTS = ("venue.created", "venue.activated", "plan.granted", "plan.extended", "plan.revoked", "plan.expiring")
SIGNATURE_HEADER = "KronVenue-Signature"
REPLAY_WINDOW = 300
MAX_ATTEMPTS = 8
BACKOFF_BASE = 60            # seconds before the 2nd attempt; doubles each time
BACKOFF_CAP = 6 * 3600
LEASE_SECONDS = 120
TIMEOUT = 10
MAX_ENDPOINTS = 10
URL_MAX = 500
EXPIRING_NOTICES = (7, 1)    # days before the last active day
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".intranet", ".lan", ".home.arpa", ".corp")

SCHEMA = """
CREATE TABLE IF NOT EXISTS webhook_endpoints (
  id          TEXT PRIMARY KEY,
  url         TEXT NOT NULL,
  events      TEXT NOT NULL,
  secret_salt TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  disabled_at TEXT
);
CREATE TABLE IF NOT EXISTS webhook_outbox (
  id              TEXT PRIMARY KEY,
  endpoint_id     TEXT NOT NULL REFERENCES webhook_endpoints(id),
  event_id        TEXT NOT NULL,
  event_type      TEXT NOT NULL,
  dedupe_key      TEXT NOT NULL,
  payload         TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'delivered', 'dead')),
  attempts        INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL,
  lease_until     TEXT,
  last_status     INTEGER,
  last_error      TEXT,
  created_at      TEXT NOT NULL,
  delivered_at    TEXT,
  UNIQUE (endpoint_id, dedupe_key)
);
CREATE INDEX IF NOT EXISTS webhook_outbox_due ON webhook_outbox (next_attempt_at) WHERE status = 'pending';
"""


class WebhookError(ValueError):
    """A refused webhook URL or event list (the message is for the operator; the API answers admin.err_url)."""


class ResolveError(WebhookError):
    """The host did not resolve, or resolved to an address that is not public, at send time (retried: DNS changes)."""


def ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)


# --------------------------------------------------------------------------- secrets and signatures

def secret_for(master: bytes, endpoint_id: str, salt: str) -> str:
    mac = hmac.new(bytes(master), f"kronvenue/webhook/v1|{endpoint_id}|{salt}".encode(), hashlib.sha256).hexdigest()
    return "whsec_" + mac


def sign(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode("utf-8"), str(int(timestamp)).encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={int(timestamp)},v1={mac}"


def verify(secret: str, header: str | None, body: bytes, now: float, tolerance: int = REPLAY_WINDOW) -> bool:
    """Reference check for a receiver: a well-formed header, a timestamp within `tolerance` seconds of `now` and a
    matching v1 signature (any of them, so a receiver can accept two during a secret rotation)."""
    if not isinstance(header, str) or len(header) > 1000:
        return False
    ts, sigs = None, []
    for part in header.split(","):
        k, _, v = part.strip().partition("=")
        if k == "t" and v.isdigit():
            ts = int(v)
        elif k == "v1" and re.fullmatch(r"[0-9a-f]{64}", v):
            sigs.append(v)
    if ts is None or not sigs or abs(now - ts) > tolerance:
        return False
    expected = sign(secret, ts, body).split("v1=", 1)[1]
    return any(hmac.compare_digest(expected, s) for s in sigs)


# --------------------------------------------------------------------------- SSRF guard

def ip_is_public(addr) -> bool:
    """True only for a globally routable unicast address (IPv4-mapped, 6to4 and Teredo IPv6 are judged by the IPv4
    address inside them)."""
    if isinstance(addr, str):
        try:
            addr = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            return False
    if addr.version == 6:
        inner = addr.ipv4_mapped or addr.sixtofour or (addr.teredo[1] if addr.teredo else None)
        if inner is not None:
            return ip_is_public(inner)
        if addr.is_site_local:
            return False
    return bool(addr.is_global) and not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast
                                         or addr.is_reserved or addr.is_unspecified)


def check_url(url) -> str:
    """The URL as it will be used, or WebhookError. No network here: names are resolved at send time."""
    if not isinstance(url, str) or not url or len(url) > URL_MAX or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise WebhookError("give an https URL of at most 500 characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise WebhookError("not a valid URL") from None
    if parts.scheme.lower() != "https":
        raise WebhookError("only https URLs are allowed")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise WebhookError("no user name or password in the URL")
    if parts.fragment:
        raise WebhookError("no #fragment in the URL")
    host = (parts.hostname or "").lower()
    if not host:
        raise WebhookError("the URL has no host")
    if port is not None and not 1 <= port <= 65535:
        raise WebhookError("bad port")
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        if not ip_is_public(literal):
            raise WebhookError("the address is not public (private, loopback, link-local, metadata or reserved)")
        return url
    if host.endswith(".") or host == "localhost" or host.endswith(BLOCKED_SUFFIXES):
        raise WebhookError("the host name is local")
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise WebhookError("not a valid host name") from None
    labels = ascii_host.split(".")
    if len(labels) < 2 or not re.fullmatch(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}", labels[-1]):
        raise WebhookError("the host must be a public DNS name (numeric and hex host forms are refused)")
    if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", lab) for lab in labels):
        raise WebhookError("not a valid host name")
    return url


def resolve_public(host: str, port: int, resolver=None) -> str:
    """One address to connect to; every address the name resolves to must be public, else WebhookError."""
    resolver = resolver or socket.getaddrinfo
    try:
        infos = resolver(host, port, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ResolveError("the host name does not resolve") from None
    addrs = []
    for info in infos:
        ip = str(info[4][0]).split("%", 1)[0]
        if ip not in addrs:
            addrs.append(ip)
    if not addrs:
        raise ResolveError("the host name does not resolve")
    for ip in addrs:
        if not ip_is_public(ip):
            raise ResolveError("the host resolves to an address that is not public")
    return addrs[0]


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to an address checked beforehand; the certificate is still verified for the host name (SNI and Host)."""

    def __init__(self, host: str, ip: str, port: int, timeout: float, context: ssl.SSLContext):
        super().__init__(host, port, timeout=timeout, context=context)
        self._pinned_ip = ip

    def connect(self):
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def https_transport(url: str, body: bytes, headers: dict, timeout: float = TIMEOUT, resolver=None) -> int:
    """POST `body` to `url` through the SSRF guard. Returns the HTTP status (a redirect is returned, never followed)."""
    check_url(url)
    parts = urlsplit(url)
    host, port = parts.hostname, parts.port or 443
    ip = resolve_public(host, port, resolver)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    conn = _PinnedHTTPSConnection(host, ip, port, timeout, ssl.create_default_context())
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read(1024)
        return resp.status
    finally:
        conn.close()


# --------------------------------------------------------------------------- endpoints

def clean_events(value) -> list[str]:
    if value is None:
        return list(EVENTS)
    items = value.split(",") if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)):
        raise WebhookError("events must be a list")
    out = []
    for e in items:
        e = str(e).strip()
        if not e:
            continue
        if e not in EVENTS:
            raise WebhookError(f"unknown event {e!r}")
        if e not in out:
            out.append(e)
    if not out:
        raise WebhookError("give at least one event")
    return out


def add_endpoint(conn, url, events, *, now: float, master: bytes) -> tuple[dict, str]:
    """Register an endpoint. Returns (its row, the signing secret: shown once). Call inside a transaction."""
    url = check_url(url)
    events = clean_events(events)
    active = conn.execute("SELECT COUNT(*) FROM webhook_endpoints WHERE disabled_at IS NULL").fetchone()[0]
    if active >= MAX_ENDPOINTS:
        raise WebhookError(f"at most {MAX_ENDPOINTS} active endpoints")
    row = {"id": str(uuid.uuid4()), "url": url, "events": events, "created_at": iso(now), "disabled_at": None}
    salt = secrets.token_hex(16)
    conn.execute("INSERT INTO webhook_endpoints (id, url, events, secret_salt, created_at) VALUES (?, ?, ?, ?, ?)",
                 (row["id"], url, json.dumps(events), salt, row["created_at"]))
    return row, secret_for(master, row["id"], salt)


def list_endpoints(conn) -> list[dict]:
    if not has_table(conn, "webhook_endpoints"):
        return []
    rows = conn.execute(
        "SELECT e.id, e.url, e.events, e.created_at, e.disabled_at, "
        "(SELECT COUNT(*) FROM webhook_outbox o WHERE o.endpoint_id = e.id AND o.status = 'pending') AS pending, "
        "(SELECT COUNT(*) FROM webhook_outbox o WHERE o.endpoint_id = e.id AND o.status = 'delivered') AS delivered, "
        "(SELECT COUNT(*) FROM webhook_outbox o WHERE o.endpoint_id = e.id AND o.status = 'dead') AS dead "
        "FROM webhook_endpoints e ORDER BY e.created_at, e.id").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["events"] = json.loads(d["events"])
        out.append(d)
    return out


def disable_endpoint(conn, endpoint_id: str, *, now: float) -> bool:
    """Stop an endpoint; what it still had pending becomes dead ('endpoint removed'). Inside a transaction."""
    n = conn.execute("UPDATE webhook_endpoints SET disabled_at = ? WHERE id = ? AND disabled_at IS NULL",
                     (iso(now), str(endpoint_id))).rowcount
    if n:
        conn.execute("UPDATE webhook_outbox SET status = 'dead', last_error = 'endpoint removed' "
                     "WHERE endpoint_id = ? AND status = 'pending'", (str(endpoint_id),))
    return bool(n)


# --------------------------------------------------------------------------- the outbox

def enqueue(conn, event_type: str, data: dict, dedupe_key: str, *, now: float, endpoint_ids=None) -> int:
    """Queue one event for every active endpoint that subscribed to it (or only `endpoint_ids`). Call inside the
    transaction of the change. A (endpoint, dedupe_key) pair is queued once, ever. Returns the rows added."""
    if event_type not in EVENTS:
        raise ValueError(event_type)
    if not has_table(conn, "webhook_endpoints"):
        return 0
    endpoints = conn.execute("SELECT id, events FROM webhook_endpoints WHERE disabled_at IS NULL").fetchall()
    event_id = str(uuid.uuid4())
    payload = json.dumps({"id": event_id, "type": event_type, "created_at": iso(now), "data": data},
                         ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    added = 0
    for ep in endpoints:
        if endpoint_ids is not None and ep["id"] not in endpoint_ids:
            continue
        if event_type not in json.loads(ep["events"]):
            continue
        added += conn.execute(
            "INSERT INTO webhook_outbox (id, endpoint_id, event_id, event_type, dedupe_key, payload, next_attempt_at, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (endpoint_id, dedupe_key) DO NOTHING",
            (str(uuid.uuid4()), ep["id"], event_id, event_type, dedupe_key[:200], payload, iso(now), iso(now))).rowcount
    return added


def has_endpoints(conn) -> bool:
    return has_table(conn, "webhook_endpoints") and conn.execute(
        "SELECT 1 FROM webhook_endpoints WHERE disabled_at IS NULL LIMIT 1").fetchone() is not None


def backoff(attempts: int) -> int:
    """Seconds to wait after the `attempts`-th failed attempt: 60, 120, 240 ... capped at 6 hours."""
    return min(BACKOFF_CAP, BACKOFF_BASE * 2 ** max(0, attempts - 1))


def deliver_due(conn, master: bytes, *, now_fn, transport=None, limit: int = 100) -> dict:
    """Send what is due. `transport(url, body, headers) -> status` (default: https_transport through the SSRF guard;
    tests pass a fake). Each row is leased first, so two overlapping runs never send the same row together."""
    transport = transport or https_transport
    stats = {"delivered": 0, "retry": 0, "dead": 0}
    if not has_table(conn, "webhook_outbox"):
        return stats
    due = conn.execute(
        "SELECT o.id FROM webhook_outbox o JOIN webhook_endpoints e ON e.id = o.endpoint_id "
        "WHERE o.status = 'pending' AND e.disabled_at IS NULL AND o.next_attempt_at <= ? "
        "AND (o.lease_until IS NULL OR o.lease_until < ?) ORDER BY o.next_attempt_at, o.created_at, o.rowid LIMIT ?",
        (iso(now_fn()), iso(now_fn()), int(limit))).fetchall()
    for (row_id,) in due:
        now = now_fn()
        with transaction(conn):
            claimed = conn.execute(
                "UPDATE webhook_outbox SET lease_until = ? WHERE id = ? AND status = 'pending' "
                "AND (lease_until IS NULL OR lease_until < ?)", (iso(now + LEASE_SECONDS), row_id, iso(now))).rowcount
        if not claimed:
            continue
        row = conn.execute(
            "SELECT o.*, e.url, e.secret_salt FROM webhook_outbox o JOIN webhook_endpoints e ON e.id = o.endpoint_id "
            "WHERE o.id = ?", (row_id,)).fetchone()
        body = row["payload"].encode("utf-8")
        ts = int(now)
        headers = {"Content-Type": "application/json", "User-Agent": "KronVenue-Webhooks/1",
                   "KronVenue-Event": row["event_type"], "KronVenue-Event-Id": row["event_id"],
                   "KronVenue-Delivery": row["id"],
                   SIGNATURE_HEADER: sign(secret_for(master, row["endpoint_id"], row["secret_salt"]), ts, body)}
        status, error, permanent = None, None, False
        try:
            status = int(transport(row["url"], body, headers))
            if not 200 <= status < 300:
                error = f"HTTP {status}" + (" (redirect not followed)" if 300 <= status < 400 else "")
        except WebhookError as e:          # a bad URL is permanent; a name that resolves badly is retried
            error, permanent = f"refused: {e}"[:200], not isinstance(e, ResolveError)
        except (OSError, http.client.HTTPException, ssl.SSLError) as e:
            error = f"{type(e).__name__}"[:200]
        attempts = row["attempts"] + 1
        done = iso(now_fn())
        with transaction(conn):
            if error is None:
                conn.execute("UPDATE webhook_outbox SET status = 'delivered', attempts = ?, last_status = ?, "
                             "last_error = NULL, delivered_at = ?, lease_until = NULL WHERE id = ?",
                             (attempts, status, done, row_id))
                stats["delivered"] += 1
            elif permanent or attempts >= MAX_ATTEMPTS:
                conn.execute("UPDATE webhook_outbox SET status = 'dead', attempts = ?, last_status = ?, last_error = ?, "
                             "lease_until = NULL WHERE id = ?", (attempts, status, error, row_id))
                stats["dead"] += 1
            else:
                conn.execute("UPDATE webhook_outbox SET attempts = ?, last_status = ?, last_error = ?, "
                             "next_attempt_at = ?, lease_until = NULL WHERE id = ?",
                             (attempts, status, error, iso(now_fn() + backoff(attempts)), row_id))
                stats["retry"] += 1
    return stats


# --------------------------------------------------------------------------- plan changes (API and CLI)

def record_plan_change(conn, who, kind: str, venue: dict, before, after, *, now: float, months: int | None = None) -> str:
    """Inside the transaction of a grant or revoke (whitelabel's `inside` hook): the audit row and the webhook.
    `kind` is 'grant' or 'revoke'. Returns what happened: granted, extended, revoked or unchanged."""
    if kind == "grant":
        action = "extended" if before.active else "granted"
    else:
        action = "revoked" if before.plan == "brand" else "unchanged"
    previous = before.until.isoformat() if before.until else None
    until = after.until.isoformat() if after.until else None
    write_audit(conn, who, f"plan.{kind}", venue["id"],
                {"action": action, "previous_until": previous, "brand_until": until, "months": months}, now=now)
    if action != "unchanged":
        data = {"venue_id": venue["id"], "name": venue.get("name"), "city": venue.get("city"), "plan": after.plan,
                "brand_until": until, "previous_until": previous if before.active else None, "months": months,
                "source": "cli" if who.source == "cli" else "api"}
        enqueue(conn, f"plan.{action}", data, f"plan.{action}:{venue['id']}:{uuid.uuid4()}", now=now)
    return action


# --------------------------------------------------------------------------- events computed by scripts/notify.py

def queue_expiring(conn, today, *, now: float) -> int:
    """plan.expiring for every active Brand plan whose last day is 7 days away (one notice) and 1 day away (another).
    A run that comes late still sends the nearest notice once (dedupe key: venue, last day, notice)."""
    if not has_endpoints(conn) or not has_table(conn, "venue_plans"):
        return 0
    horizon = (today + timedelta(days=max(EXPIRING_NOTICES))).isoformat()
    rows = conn.execute(
        "SELECT p.venue_id, p.brand_until, v.name, v.city FROM venue_plans p JOIN venues v ON v.id = p.venue_id "
        "WHERE p.site_plan = 'brand' AND p.brand_until >= ? AND p.brand_until <= ?", (today.isoformat(), horizon)).fetchall()
    added = 0
    for r in rows:
        try:
            until = date.fromisoformat(r["brand_until"])
        except (TypeError, ValueError):
            continue
        left = (until - today).days
        notice = min(n for n in EXPIRING_NOTICES if left <= n)
        data = {"venue_id": r["venue_id"], "name": r["name"], "city": r["city"], "plan": "brand",
                "brand_until": until.isoformat(), "days_left": left, "notice_days": notice}
        added += enqueue(conn, "plan.expiring", data, f"plan.expiring:{r['venue_id']}:{until.isoformat()}:{notice}", now=now)
    return added


def venue_data(conn, venue_id: str) -> dict | None:
    row = conn.execute("SELECT id, name, city, owner_email, onboarding, created_at FROM venues WHERE id = ?",
                       (str(venue_id),)).fetchone()
    if row is None:
        return None
    return {"venue_id": row["id"], "name": row["name"], "city": row["city"], "owner_email": row["owner_email"],
            "onboarding": row["onboarding"], "created_at": row["created_at"]}


def queue_missed_venue_events(conn, *, now: float) -> int:
    """venue.created / venue.activated that the HTTP layer did not queue (a venue made another way, or a failed queue
    write): only for venues created (or with the payout linked) after the endpoint was registered."""
    if not has_endpoints(conn):
        return 0
    added = 0
    for ep in conn.execute("SELECT id, created_at FROM webhook_endpoints WHERE disabled_at IS NULL").fetchall():
        for v in conn.execute("SELECT id, onboarding, created_at, payout_verified_at FROM venues "
                              "WHERE created_at >= ? OR payout_verified_at >= ?", (ep["created_at"], ep["created_at"])):
            data = venue_data(conn, v["id"])
            if v["created_at"] >= ep["created_at"]:
                added += enqueue(conn, "venue.created", data, f"venue.created:{v['id']}", now=now, endpoint_ids={ep["id"]})
            if v["onboarding"] == "active":
                added += enqueue(conn, "venue.activated", data, f"venue.activated:{v['id']}", now=now,
                                 endpoint_ids={ep["id"]})
    return added
