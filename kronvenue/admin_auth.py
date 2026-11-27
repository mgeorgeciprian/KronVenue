"""Platform admin identities: admin users, their API tokens, the audit log and idempotency records.

There are NO passwords anywhere. The platform owner logs in to the SERVER (shell access is the root of trust) and
creates a superuser and the tokens they need with scripts/admin.py (`create-superuser`, `create-token`). A token is
'kva_' + 32 random bytes (URL-safe base64); it is printed once and only its SHA-256 is stored. docs/ADMIN-API.md is the
owner's guide.

Tables (created lazily, PostgreSQL in migrations/008_admin.sql):
  admin_users        id, email (unique, lower case), role superuser | support (support = read-only), created_at,
                     disabled_at
  admin_tokens       id, admin_id, name ('CRM'), token_hash, scopes (JSON list), created_at, last_used_at, expires_at,
                     revoked_at, ip_allowlist (JSON list of CIDRs, NULL = any address)
  admin_audit        id, admin_id, token_id, source (token | env-token | cli), action, target, details (JSON, never a
                     secret or personal data), ip_hash (keyed with the master secret, never the raw address), at
  admin_idempotency  scope (who), key (Idempotency-Key header), fingerprint (method, path, body), status, response, at

`require_admin(req, scope)` is the gate every admin route goes through: Bearer token, constant-time comparison,
expiry, revocation, disabled user, IP allowlist, scope (a support user never passes a write scope), a per-IP limit on
failed tokens and a per-token request limit. Every failure that involves a token looks the same (401 unauthorized), so a
caller cannot tell an unknown token from a revoked, expired or IP-blocked one. The caller of require_admin writes the
audit row (`AdminGate.audit`) once the call has succeeded (ext_admin does that for every route).

The editor pages (/admin/articles, /admin/partners, kronvenue/directory/web.py) use the same gate with the scope
`content:write`: their sign-in form checks the pasted token with `require_token`, and their session cookie names the
token, which `lookup_token_id` checks again on every request (a revoked token ends its sessions at once).

Legacy: the environment token KRONVENUE_ADMIN_TOKEN is also accepted here as a superuser with every scope, audited
with source 'env-token'. Replace it with a superuser token.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import admin_text  # noqa: F401  (registers the admin.* texts used by the errors below)
from . import db, validation, whitelabel
from .api import ApiError, RateLimiter

SCOPES = ("venues:read", "plans:write", "usage:read", "audit:read", "webhooks:manage", "content:write")
READ_SCOPES = frozenset({"venues:read", "usage:read", "audit:read"})
ROLES = ("superuser", "support")
SOURCES = ("token", "env-token", "cli")
TOKEN_PREFIX = "kva_"
TOKEN_RE = re.compile(r"kva_[A-Za-z0-9_-]{43}")
MAX_TOKEN_DAYS = 365
MAX_ALLOWLIST = 20
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,59}")
ENV_TOKEN = "KRONVENUE_ADMIN_TOKEN"
ENV_TOKEN_MIN = 20                      # the directory editor's own minimum (kronvenue/directory/web.py)
DETAILS_MAX = 2000
IDEM_RE = re.compile(r"[A-Za-z0-9_.:-]{8,128}")
# name -> (events, window seconds): failed tokens per IP, requests per token
LIMITS = {"admin_fail": (10, 600), "admin_token": (120, 60)}

SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_users (
  id          TEXT PRIMARY KEY,
  email       TEXT NOT NULL UNIQUE,
  role        TEXT NOT NULL CHECK (role IN ('superuser', 'support')),
  created_at  TEXT NOT NULL,
  disabled_at TEXT
);
CREATE TABLE IF NOT EXISTS admin_tokens (
  id           TEXT PRIMARY KEY,
  admin_id     TEXT NOT NULL REFERENCES admin_users(id),
  name         TEXT NOT NULL,
  token_hash   TEXT NOT NULL UNIQUE CHECK (length(token_hash) = 64),
  scopes       TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  last_used_at TEXT,
  expires_at   TEXT NOT NULL,
  revoked_at   TEXT,
  ip_allowlist TEXT
);
CREATE INDEX IF NOT EXISTS admin_tokens_admin ON admin_tokens (admin_id);
CREATE TABLE IF NOT EXISTS admin_audit (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  admin_id TEXT,
  token_id TEXT,
  source   TEXT NOT NULL CHECK (source IN ('token', 'env-token', 'cli')),
  action   TEXT NOT NULL,
  target   TEXT,
  details  TEXT NOT NULL DEFAULT '{}',
  ip_hash  TEXT,
  at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS admin_audit_at ON admin_audit (at);
CREATE TABLE IF NOT EXISTS admin_idempotency (
  scope       TEXT NOT NULL,
  key         TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  status      INTEGER NOT NULL,
  response    TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  PRIMARY KEY (scope, key)
);
"""


class AdminError(whitelabel.AdminError):
    """A refused operator action (CLI); the message is shown to the operator as it is. A subclass of
    whitelabel.AdminError, so scripts/admin.py reports both the same way ('Refused: ...', exit code 1)."""


# --------------------------------------------------------------------------- small helpers

def iso(ts: float) -> str:
    """The engine's timestamp format (UTC, microseconds): strings compare in time order."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def create_tables_in_tx(conn: sqlite3.Connection, schema: str = SCHEMA) -> None:
    """The same tables, one statement at a time, INSIDE an open transaction (executescript would commit it first)."""
    for stmt in schema.split(";"):
        if stmt.strip():
            conn.execute(stmt)


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def open_db(db_path, *, write: bool) -> sqlite3.Connection:
    """An EXISTING KronVenue database (an operator typo never creates a file). `write` creates the admin tables."""
    path = Path(db_path)
    if not path.is_file():
        raise AdminError(f"database not found: {path}")
    conn = db.connect(str(path))
    try:
        if not has_table(conn, "venues"):
            raise AdminError(f"not a KronVenue database (no venues table): {path}")
        if write:
            ensure_schema(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def clean_email(value) -> str:
    try:
        return validation.email(value, field="email").lower()
    except validation.ValidationError:
        raise AdminError("give a valid email address (use an example.com address in tests and documents)") from None


def clean_scopes(value, role: str) -> list[str]:
    """A list or a comma-separated text of known scopes, at least one; a support user gets read scopes only."""
    items = value.split(",") if isinstance(value, str) else list(value or ())
    scopes = []
    for s in items:
        s = str(s).strip()
        if not s:
            continue
        if s not in SCOPES:
            raise AdminError(f"unknown scope {s!r}; known scopes: {', '.join(SCOPES)}")
        if s not in scopes:
            scopes.append(s)
    if not scopes:
        raise AdminError(f"give at least one scope ({', '.join(SCOPES)})")
    if role != "superuser" and any(s not in READ_SCOPES for s in scopes):
        raise AdminError(f"a {role} user is read-only: scopes {', '.join(sorted(READ_SCOPES))} only")
    return scopes


def clean_allowlist(values) -> list[str] | None:
    """CIDRs ('203.0.113.7', '203.0.113.0/24', '2001:db8::/32') in canonical form; None = any address."""
    if not values:
        return None
    out = []
    for raw in values:
        try:
            net = ipaddress.ip_network(str(raw).strip(), strict=False)
        except ValueError:
            raise AdminError(f"not an IP address or CIDR: {raw!r}") from None
        if str(net) not in out:
            out.append(str(net))
    if len(out) > MAX_ALLOWLIST:
        raise AdminError(f"at most {MAX_ALLOWLIST} addresses or ranges")
    return out


def ip_in(ip: str | None, allowlist: list[str] | None) -> bool:
    if not allowlist:
        return True
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for cidr in allowlist:
        try:
            if addr in ipaddress.ip_network(cidr, strict=False):
                return True
        except (ValueError, TypeError):
            continue
    return False


def safe_details(details: dict | None) -> str:
    """JSON for the audit log. Callers pass ids, counts, dates and plan names only, never a secret or personal data."""
    text = json.dumps(details or {}, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str)
    return text if len(text) <= DETAILS_MAX else json.dumps({"truncated": True})


# --------------------------------------------------------------------------- users and tokens (CLI)

def create_user(conn, email, role: str, now: float) -> dict:
    if role not in ROLES:
        raise AdminError(f"role must be one of {', '.join(ROLES)}")
    email = clean_email(email)
    row = {"id": str(uuid.uuid4()), "email": email, "role": role, "created_at": iso(now), "disabled_at": None}
    try:
        with transaction(conn):
            conn.execute("INSERT INTO admin_users (id, email, role, created_at) VALUES (?, ?, ?, ?)",
                         (row["id"], email, role, row["created_at"]))
            write_audit(conn, Caller.cli(), f"user.create.{role}", row["id"], {"role": role}, now=now)
    except sqlite3.IntegrityError:
        raise AdminError("an admin with this email already exists") from None
    return row


def find_user(conn, email) -> dict:
    email = clean_email(email)
    row = conn.execute("SELECT * FROM admin_users WHERE email = ?", (email,)).fetchone()
    if row is None:
        raise AdminError("no admin with this email (create one with create-superuser)")
    return dict(row)


def list_users(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT u.*, (SELECT COUNT(*) FROM admin_tokens t WHERE t.admin_id = u.id AND t.revoked_at IS NULL) AS tokens "
        "FROM admin_users u ORDER BY u.created_at, u.id").fetchall()
    return [dict(r) for r in rows]


def disable_user(conn, email, now: float) -> tuple[dict, int]:
    """Disable an admin and revoke every token it still has. Returns (user, tokens revoked)."""
    user = find_user(conn, email)
    if user["disabled_at"]:
        raise AdminError("this admin is already disabled")
    stamp = iso(now)
    with transaction(conn):
        conn.execute("UPDATE admin_users SET disabled_at = ? WHERE id = ?", (stamp, user["id"]))
        n = conn.execute("UPDATE admin_tokens SET revoked_at = ? WHERE admin_id = ? AND revoked_at IS NULL",
                         (stamp, user["id"])).rowcount
        write_audit(conn, Caller.cli(), "user.disable", user["id"], {"tokens_revoked": n}, now=now)
    user["disabled_at"] = stamp
    return user, n


def create_token(conn, *, email, name, scopes, expires_days, ips=None, now: float) -> tuple[str, dict]:
    """A new token for an active admin. Returns (the token, shown ONCE; its row without the hash)."""
    user = find_user(conn, email)
    if user["disabled_at"]:
        raise AdminError("this admin is disabled")
    name = " ".join(str(name or "").split())
    if not NAME_RE.fullmatch(name):
        raise AdminError("name: 1 to 60 letters, digits, spaces, dots, dashes or underscores (for example CRM)")
    scope_list = clean_scopes(scopes, user["role"])
    if isinstance(expires_days, bool) or not isinstance(expires_days, int) or not 1 <= expires_days <= MAX_TOKEN_DAYS:
        raise AdminError(f"expires-days must be a whole number from 1 to {MAX_TOKEN_DAYS}")
    allow = clean_allowlist(ips)
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    row = {"id": str(uuid.uuid4()), "admin_id": user["id"], "email": user["email"], "name": name, "scopes": scope_list,
           "created_at": iso(now), "expires_at": iso(now + expires_days * 86400), "ip_allowlist": allow}
    with transaction(conn):
        conn.execute(
            "INSERT INTO admin_tokens (id, admin_id, name, token_hash, scopes, created_at, expires_at, ip_allowlist) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (row["id"], user["id"], name, hash_token(token), json.dumps(scope_list), row["created_at"], row["expires_at"],
             json.dumps(allow) if allow else None))
        write_audit(conn, Caller.cli(), "token.create", row["id"],
                    {"admin_id": user["id"], "scopes": scope_list, "expires_days": expires_days,
                     "ip_ranges": len(allow or ())}, now=now)
    return token, row


def list_tokens(conn) -> list[dict]:
    """Every token WITHOUT its hash (the token itself is never stored)."""
    rows = conn.execute(
        "SELECT t.id, t.name, t.scopes, t.created_at, t.last_used_at, t.expires_at, t.revoked_at, t.ip_allowlist, "
        "u.email, u.role, u.disabled_at FROM admin_tokens t JOIN admin_users u ON u.id = t.admin_id "
        "ORDER BY t.created_at, t.id").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["scopes"] = json.loads(d["scopes"] or "[]")
        d["ip_allowlist"] = json.loads(d["ip_allowlist"]) if d["ip_allowlist"] else None
        out.append(d)
    return out


def revoke_token(conn, token_id, now: float) -> dict:
    token_id = str(token_id or "").strip()
    row = conn.execute("SELECT id, name, revoked_at FROM admin_tokens WHERE id = ?", (token_id,)).fetchone()
    if row is None:
        raise AdminError("no token with this id (list-tokens shows the ids)")
    if row["revoked_at"]:
        raise AdminError("this token is already revoked")
    with transaction(conn):
        conn.execute("UPDATE admin_tokens SET revoked_at = ? WHERE id = ?", (iso(now), token_id))
        write_audit(conn, Caller.cli(), "token.revoke", token_id, {}, now=now)
    return dict(row)


# --------------------------------------------------------------------------- who is calling

@dataclass(frozen=True)
class Caller:
    source: str                         # 'token' | 'env-token' | 'cli'
    role: str                           # 'superuser' | 'support'
    scopes: frozenset
    admin_id: str | None = None
    token_id: str | None = None
    token_name: str | None = None
    ip_hash: str | None = None

    @classmethod
    def cli(cls) -> "Caller":
        return cls("cli", "superuser", frozenset(SCOPES))

    @property
    def key(self) -> str:
        """Who, for rate limits and idempotency records."""
        return f"token:{self.token_id}" if self.token_id else self.source

    def can(self, scope: str) -> bool:
        return scope in self.scopes and (scope in READ_SCOPES or self.role == "superuser")

    def as_json(self) -> dict:
        return {"source": self.source, "role": self.role, "scopes": sorted(self.scopes), "admin_id": self.admin_id,
                "token_id": self.token_id, "token_name": self.token_name}


def write_audit(conn, who: Caller, action: str, target: str | None, details: dict | None, *, now: float) -> None:
    """One audit row (inside the caller's transaction when there is one). Also stamps the token's last use."""
    conn.execute("INSERT INTO admin_audit (admin_id, token_id, source, action, target, details, ip_hash, at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (who.admin_id, who.token_id, who.source, action[:80], (target or None) and str(target)[:120],
                  safe_details(details), who.ip_hash, iso(now)))
    if who.token_id:
        conn.execute("UPDATE admin_tokens SET last_used_at = ? WHERE id = ?", (iso(now), who.token_id))


def lookup_token(conn, token: str, ip: str | None, now: float) -> Caller | None:
    """The caller behind a kva_ token, or None for anything that is not a live token used from an allowed address."""
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return None
    digest = hash_token(token)
    row = conn.execute(
        "SELECT t.id, t.admin_id, t.name, t.token_hash, t.scopes, t.expires_at, t.revoked_at, t.ip_allowlist, "
        "u.role, u.disabled_at FROM admin_tokens t JOIN admin_users u ON u.id = t.admin_id WHERE t.token_hash = ?",
        (digest,)).fetchone()
    if row is None or not hmac.compare_digest(row["token_hash"].encode(), digest.encode()):
        return None
    if row["revoked_at"] or row["disabled_at"] or row["expires_at"] <= iso(now) or row["role"] not in ROLES:
        return None
    allow = json.loads(row["ip_allowlist"]) if row["ip_allowlist"] else None
    if not ip_in(ip, allow):
        return None
    try:
        scopes = frozenset(s for s in json.loads(row["scopes"]) if s in SCOPES)
    except (ValueError, TypeError):
        return None
    return Caller("token", row["role"], scopes, row["admin_id"], row["id"], row["name"])


def lookup_token_id(conn, token_id: str, ip: str | None, now: float) -> Caller | None:
    """The caller behind a token ID (an editor session names its token): the same checks as lookup_token (revoked,
    expired, disabled admin, IP allowlist), without the token itself."""
    if not isinstance(token_id, str) or not re.fullmatch(r"[0-9a-f-]{36}", token_id):
        return None
    row = conn.execute(
        "SELECT t.id, t.admin_id, t.name, t.scopes, t.expires_at, t.revoked_at, t.ip_allowlist, u.role, u.disabled_at "
        "FROM admin_tokens t JOIN admin_users u ON u.id = t.admin_id WHERE t.id = ?", (token_id,)).fetchone()
    if row is None or row["revoked_at"] or row["disabled_at"] or row["expires_at"] <= iso(now) or row["role"] not in ROLES:
        return None
    if not ip_in(ip, json.loads(row["ip_allowlist"]) if row["ip_allowlist"] else None):
        return None
    try:
        scopes = frozenset(s for s in json.loads(row["scopes"]) if s in SCOPES)
    except (ValueError, TypeError):
        return None
    return Caller("token", row["role"], scopes, row["admin_id"], row["id"], row["name"])


def env_token_ok(env, given: str) -> bool:
    """The legacy KRONVENUE_ADMIN_TOKEN (at least 20 characters), compared in constant time."""
    expected = (env.get(ENV_TOKEN) or "").strip() if env is not None else ""
    if len(expected) < ENV_TOKEN_MIN or not isinstance(given, str) or len(given) > 512:
        return False
    return hmac.compare_digest(hashlib.sha256(given.encode("utf-8", "replace")).digest(),
                               hashlib.sha256(expected.encode("utf-8")).digest())


# --------------------------------------------------------------------------- the HTTP gate

class AdminGate:
    """Per-app state of the admin API: rate limiters, the keyed IP hash and a connection per thread."""

    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self._local = threading.local()
        self._ip_key: bytes | None = None
        for name, (n, window) in LIMITS.items():
            app.rl.setdefault(name, RateLimiter(n, window, clock=app.engine.clock))
        conn = db.connect(app.engine.db_path)
        try:
            ensure_schema(conn)
        finally:
            conn.close()

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = db.connect(self.engine.db_path)
            self._local.conn = c
        return c

    def now(self) -> float:
        return self.engine.clock()

    def ip_hash(self, ip: str | None) -> str | None:
        if not ip:
            return None
        if self._ip_key is None:
            master = getattr(self.engine, "_master", None)
            if not isinstance(master, (bytes, bytearray)):
                return None
            self._ip_key = hmac.new(bytes(master), b"kronvenue/admin-ip/v1", hashlib.sha256).digest()
        return hmac.new(self._ip_key, ip.encode("utf-8", "replace"), hashlib.sha256).hexdigest()

    @staticmethod
    def unauthorized() -> ApiError:
        return ApiError(401, "unauthorized", "admin.err_unauthorized",
                        headers=[("WWW-Authenticate", 'Bearer realm="kronvenue-admin"')])

    def authenticate(self, req, token: str | None = None) -> Caller:
        """The caller, or 401. Failed tokens count toward a per-IP limit (429 once it is reached, even for a good one).
        `token` given: that token (an editor's sign-in form) instead of the Authorization header."""
        fails = self.app.rl["admin_fail"]
        fails.check(req.ip)
        if token is None:
            auth = req.headers.get("authorization", "")
            token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        token = token.strip() if isinstance(token, str) else ""
        if not token:
            raise self.unauthorized()
        who = None
        if len(token) <= 512:
            who = lookup_token(self.conn(), token, req.ip, self.now())
            legacy = env_token_ok(self.app.env, token)       # always computed: same work for every bearer
            if who is None and legacy:
                who = Caller("env-token", "superuser", frozenset(SCOPES))
        if who is None:
            fails.add(req.ip)
            raise self.unauthorized()
        return Caller(who.source, who.role, who.scopes, who.admin_id, who.token_id, who.token_name, self.ip_hash(req.ip))

    def require(self, req, scope: str | None, *, token: str | None = None) -> Caller:
        who = self.authenticate(req, token)
        per_token = self.app.rl["admin_token"]
        per_token.check(who.key)
        per_token.add(who.key)
        if scope is not None and not who.can(scope):
            self.audit(who, "denied", None, {"scope": scope, "route": req.path[:120]})
            raise ApiError(403, "forbidden", "admin.err_scope", scope=scope)
        return who

    def require_token(self, req, token: str, scope: str | None) -> Caller:
        """require() for a token pasted into a sign-in form (the editor pages)."""
        return self.require(req, scope, token=token if isinstance(token, str) else "")

    def session_caller(self, req, token_id: str) -> Caller | None:
        """The live caller behind an editor session's token id, with this request's IP hash; None if it is gone."""
        who = lookup_token_id(self.conn(), token_id, req.ip, self.now())
        if who is None:
            return None
        return Caller(who.source, who.role, who.scopes, who.admin_id, who.token_id, who.token_name, self.ip_hash(req.ip))

    def audit(self, who: Caller, action: str, target: str | None, details: dict | None = None) -> None:
        conn = self.conn()
        with transaction(conn):
            write_audit(conn, who, action, target, details, now=self.now())

    # ------------------------------------------------------------------ idempotency
    @staticmethod
    def fingerprint(method: str, path: str, body) -> str:
        raw = json.dumps({"m": method, "p": path, "b": body}, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def idem_get(self, who: Caller, key: str) -> dict | None:
        row = self.conn().execute("SELECT fingerprint, status, response FROM admin_idempotency WHERE scope = ? AND key = ?",
                                  (who.key, key)).fetchone()
        return dict(row) if row else None

    def idem_put(self, conn, who: Caller, key: str, fp: str, status: int, response: dict) -> None:
        """Inside the transaction of the change itself: a second request with the same key fails on the primary key."""
        conn.execute("INSERT INTO admin_idempotency (scope, key, fingerprint, status, response, created_at) "
                     "VALUES (?, ?, ?, ?, ?, ?)",
                     (who.key, key, fp, status, json.dumps(response, ensure_ascii=False, separators=(",", ":")),
                      iso(self.now())))


def gate(app) -> AdminGate:
    g = getattr(app, "admin_gate", None)
    if g is None:
        g = app.admin_gate = AdminGate(app)
    return g


def require_admin(req, scope: str | None) -> Caller:
    """The authenticated admin behind this request with `scope` (None = any valid token), or ApiError 401/403/429."""
    return gate(req.app).require(req, scope)


def prune(conn, now: float, *, idempotency_days: int = 30) -> int:
    """Delete idempotency records older than `idempotency_days` (scripts/notify.py)."""
    if not has_table(conn, "admin_idempotency"):
        return 0
    with transaction(conn):
        return conn.execute("DELETE FROM admin_idempotency WHERE created_at < ?",
                            (iso(now - idempotency_days * 86400),)).rowcount
