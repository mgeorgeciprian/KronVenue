"""The platform-admin commands of scripts/admin.py: admin users, their API tokens, CRM webhooks, and the audit hook
of the operator's grant/revoke. Same rules as the rest of that tool: run ON THE SERVER, nothing is written without
--yes (exit code 2 and a description of what would happen), a refusal prints 'Refused: ...' and exits with 1.

    create-superuser --email EMAIL --yes
    create-support --email EMAIL --yes            a read-only user (venues:read, usage:read, audit:read only)
    create-token --email EMAIL --name NAME --scopes a,b --expires-days N [--ip CIDR ...] --yes
                                                  prints the token ONCE; only its SHA-256 is stored
    list-users | list-tokens [--json]             never prints a token or a hash
    revoke-token ID --yes | disable-user --email EMAIL --yes
    add-webhook --url https://... [--events a,b] --yes      prints the signing secret ONCE (needs TICKET_MASTER_SECRET)
    list-webhooks | remove-webhook ID --yes

Use example.com addresses in examples and tests; the owner types their own address on the server.
"""
from __future__ import annotations

import argparse
import json
import os
import time

from . import admin_auth, admin_webhooks
from .admin_auth import AdminError, Caller, SCOPES

NOT_DONE = "Nothing changed. Run again with --yes to confirm.\n"


def _now() -> float:
    return time.time()


def _day(stamp: str | None) -> str:
    return (stamp or "-")[:10]


def _admin_conn(db_path, *, write: bool):
    return admin_auth.open_db(db_path, write=write)


def _has_admin_tables(conn) -> bool:
    return admin_auth.has_table(conn, "admin_users")


# --------------------------------------------------------------------------- the operator's grant / revoke

def plan_hook(kind: str, months: int | None = None):
    """`inside` callback for the operator's grant and revoke in scripts/admin.py: the audit row (source 'cli') and the
    CRM webhook, in the same transaction as the plan change. Creates the admin tables there if they are missing."""
    def inside(conn, venue, before, after):
        admin_auth.create_tables_in_tx(conn)
        admin_auth.create_tables_in_tx(conn, admin_webhooks.SCHEMA)
        admin_webhooks.record_plan_change(conn, Caller.cli(), kind, venue, before, after, now=_now(), months=months)
    return inside


# --------------------------------------------------------------------------- users

def _create_user(args, out, role: str) -> int:
    email = admin_auth.clean_email(args.email)
    if not args.yes:
        conn = _admin_conn(args.db, write=False)
        try:
            if _has_admin_tables(conn) and conn.execute("SELECT 1 FROM admin_users WHERE email = ?", (email,)).fetchone():
                raise AdminError("an admin with this email already exists")
        finally:
            conn.close()
        out.write(f"Would create the {role} admin {email}. It has no password: it signs in with tokens you create here "
                  f"(create-token).\n" + NOT_DONE)
        return 2
    conn = _admin_conn(args.db, write=True)
    try:
        user = admin_auth.create_user(conn, email, role, _now())
    finally:
        conn.close()
    out.write(f"Created {role} {user['email']} (id {user['id']}). Next: create a token for it with\n"
              f"  python scripts/admin.py create-token --email {user['email']} --name CRM "
              f"--scopes venues:read,plans:write,usage:read --expires-days 90 --yes\n")
    return 0


def cmd_create_superuser(args, out) -> int:
    """create the platform owner's superuser (no password: tokens only)"""
    return _create_user(args, out, "superuser")


def cmd_create_support(args, out) -> int:
    """create a read-only support admin"""
    return _create_user(args, out, "support")


def cmd_list_users(args, out) -> int:
    """the admin users"""
    conn = _admin_conn(args.db, write=False)
    try:
        rows = admin_auth.list_users(conn) if _has_admin_tables(conn) else []
    finally:
        conn.close()
    if not rows:
        out.write("No admin users. Create one with create-superuser --email EMAIL --yes.\n")
        return 0
    for u in rows:
        state = f"DISABLED {_day(u['disabled_at'])}" if u["disabled_at"] else "active"
        out.write(f"{u['id']}  {u['email']}  {u['role']}  {state}  created {_day(u['created_at'])}  "
                  f"live tokens: {u['tokens']}\n")
    return 0


def cmd_disable_user(args, out) -> int:
    """disable an admin and revoke all its tokens"""
    conn = _admin_conn(args.db, write=bool(args.yes))
    try:
        if not args.yes:
            if not _has_admin_tables(conn):
                raise AdminError("no admin with this email")
            user = admin_auth.find_user(conn, args.email)
            out.write(f"Would disable {user['email']} ({user['role']}) and revoke every token it has.\n" + NOT_DONE)
            return 2
        user, n = admin_auth.disable_user(conn, args.email, _now())
    finally:
        conn.close()
    out.write(f"Disabled {user['email']}; {n} token(s) revoked.\n")
    return 0


# --------------------------------------------------------------------------- tokens

def cmd_create_token(args, out) -> int:
    """create an API token for an admin (printed once)"""
    if not args.yes:
        conn = _admin_conn(args.db, write=False)
        try:
            if not _has_admin_tables(conn):
                raise AdminError("no admin with this email (create one with create-superuser)")
            user = admin_auth.find_user(conn, args.email)
            if user["disabled_at"]:
                raise AdminError("this admin is disabled")
            scopes = admin_auth.clean_scopes(args.scopes, user["role"])
            if not 1 <= args.expires_days <= admin_auth.MAX_TOKEN_DAYS:
                raise AdminError(f"expires-days must be a whole number from 1 to {admin_auth.MAX_TOKEN_DAYS}")
            allow = admin_auth.clean_allowlist(args.ip)
        finally:
            conn.close()
        out.write(f"Would create a token {args.name!r} for {user['email']}: scopes {', '.join(scopes)}, valid "
                  f"{args.expires_days} day(s), from {', '.join(allow) if allow else 'any address'}.\n" + NOT_DONE)
        return 2
    conn = _admin_conn(args.db, write=True)
    try:
        token, row = admin_auth.create_token(conn, email=args.email, name=args.name, scopes=args.scopes,
                                             expires_days=args.expires_days, ips=args.ip, now=_now())
    finally:
        conn.close()
    allow = ", ".join(row["ip_allowlist"]) if row["ip_allowlist"] else "any address"
    out.write(
        f"Token {row['name']!r} for {row['email']} (id {row['id']})\n"
        f"  scopes:  {', '.join(row['scopes'])}\n"
        f"  expires: {row['expires_at'][:19].replace('T', ' ')} UTC\n"
        f"  from:    {allow}\n\n"
        f"{token}\n\n"
        "WARNING: this token is shown ONCE. Only its SHA-256 is stored, so it can never be shown again.\n"
        "Store it now in the CRM's secret store (an environment variable or a vault of the CRM server), and nowhere else:\n"
        "never in a chat, an email, a ticket, a document or the CRM's notes. Anyone holding it acts as this admin.\n"
        f"If it leaks or is no longer needed: python scripts/admin.py revoke-token {row['id']} --yes\n")
    return 0


def cmd_list_tokens(args, out) -> int:
    """the tokens (never the token itself or its hash)"""
    conn = _admin_conn(args.db, write=False)
    try:
        rows = admin_auth.list_tokens(conn) if admin_auth.has_table(conn, "admin_tokens") else []
    finally:
        conn.close()
    now = admin_auth.iso(_now())
    for r in rows:
        r["state"] = ("revoked" if r["revoked_at"] else "user disabled" if r["disabled_at"]
                      else "expired" if r["expires_at"] <= now else "live")
    if args.json:
        out.write(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
        return 0
    if not rows:
        out.write("No tokens.\n")
        return 0
    for r in rows:
        allow = ",".join(r["ip_allowlist"]) if r["ip_allowlist"] else "any address"
        out.write(f"{r['id']}  {r['name']}  {r['email']}  [{r['state']}]  scopes {','.join(r['scopes'])}  "
                  f"expires {_day(r['expires_at'])}  last used {_day(r['last_used_at'])}  from {allow}\n")
    return 0


def cmd_revoke_token(args, out) -> int:
    """revoke a token at once (list-tokens shows the ids)"""
    conn = _admin_conn(args.db, write=bool(args.yes))
    try:
        if not args.yes:
            row = conn.execute("SELECT name, revoked_at FROM admin_tokens WHERE id = ?", (args.id,)).fetchone() \
                if admin_auth.has_table(conn, "admin_tokens") else None
            if row is None:
                raise AdminError("no token with this id (list-tokens shows the ids)")
            out.write(f"Would revoke the token {row['name']!r} ({args.id}); every call with it fails from then on.\n"
                      + NOT_DONE)
            return 2
        row = admin_auth.revoke_token(conn, args.id, _now())
    finally:
        conn.close()
    out.write(f"Revoked the token {row['name']!r} ({args.id}).\n")
    return 0


# --------------------------------------------------------------------------- webhooks

def _master() -> bytes:
    secret = os.environ.get("TICKET_MASTER_SECRET", "")
    if len(secret) < 16 or secret == "change-me":
        raise AdminError("set TICKET_MASTER_SECRET exactly as the app has it (the webhook secret is derived from it)")
    return secret.encode("utf-8")


def cmd_add_webhook(args, out) -> int:
    """register an https endpoint of the CRM for webhooks (the signing secret is printed once)"""
    try:
        url = admin_webhooks.check_url(args.url)
        events = admin_webhooks.clean_events(args.events)
    except admin_webhooks.WebhookError as e:
        raise AdminError(str(e)) from None
    master = _master()
    if not args.yes:
        out.write(f"Would send {', '.join(events)} to {url} (signed with HMAC-SHA256).\n" + NOT_DONE)
        return 2
    conn = _admin_conn(args.db, write=True)
    try:
        admin_webhooks.ensure_schema(conn)
        with admin_auth.transaction(conn):
            try:
                row, secret = admin_webhooks.add_endpoint(conn, url, events, now=_now(), master=master)
            except admin_webhooks.WebhookError as e:
                raise AdminError(str(e)) from None
            admin_auth.write_audit(conn, Caller.cli(), "webhook.add", row["id"],
                                   {"events": events, "host": url.split("/")[2].split(":")[0]}, now=_now())
    finally:
        conn.close()
    out.write(f"Webhook {row['id']} -> {url}\n  events: {', '.join(events)}\n\nsigning secret:\n{secret}\n\n"
              "WARNING: shown ONCE. Put it in the CRM's secret store; the CRM checks the KronVenue-Signature header with "
              "it (docs/ADMIN-API.md). Deliveries are sent by scripts/deliver_webhooks.py (cron).\n")
    return 0


def cmd_list_webhooks(args, out) -> int:
    """the CRM webhook endpoints and their delivery counts"""
    conn = _admin_conn(args.db, write=False)
    try:
        rows = admin_webhooks.list_endpoints(conn)
    finally:
        conn.close()
    if not rows:
        out.write("No webhook endpoints.\n")
        return 0
    for r in rows:
        state = f"REMOVED {_day(r['disabled_at'])}" if r["disabled_at"] else "active"
        out.write(f"{r['id']}  {r['url']}  [{state}]  {','.join(r['events'])}  pending {r['pending']}  "
                  f"delivered {r['delivered']}  dead {r['dead']}\n")
    return 0


def cmd_remove_webhook(args, out) -> int:
    """stop sending to an endpoint (its pending deliveries are dropped)"""
    conn = _admin_conn(args.db, write=bool(args.yes))
    try:
        row = conn.execute("SELECT url FROM webhook_endpoints WHERE id = ? AND disabled_at IS NULL", (args.id,)).fetchone() \
            if admin_auth.has_table(conn, "webhook_endpoints") else None
        if row is None:
            raise AdminError("no active webhook with this id (list-webhooks shows the ids)")
        if not args.yes:
            out.write(f"Would stop sending webhooks to {row['url']}.\n" + NOT_DONE)
            return 2
        with admin_auth.transaction(conn):
            admin_webhooks.disable_endpoint(conn, args.id, now=_now())
            admin_auth.write_audit(conn, Caller.cli(), "webhook.remove", args.id, {}, now=_now())
    finally:
        conn.close()
    out.write(f"Removed the webhook {args.id}.\n")
    return 0


# --------------------------------------------------------------------------- arguments

def _yes(p: argparse.ArgumentParser) -> None:
    p.add_argument("--yes", action="store_true", help="confirm: without it nothing is written")


def args_create_user(p) -> None:
    p.add_argument("--email", required=True, help="the admin's email address")
    _yes(p)


def args_create_token(p) -> None:
    p.add_argument("--email", required=True, help="the admin the token belongs to")
    p.add_argument("--name", required=True, help="what uses it, for example CRM")
    p.add_argument("--scopes", required=True, help=f"comma-separated: {','.join(SCOPES)}")
    p.add_argument("--expires-days", type=int, required=True, help=f"1 to {admin_auth.MAX_TOKEN_DAYS} (90 is a good default)")
    p.add_argument("--ip", action="append", default=[], metavar="CIDR",
                   help="allow calls only from this address or range (repeat for more)")
    _yes(p)


def args_json(p) -> None:
    p.add_argument("--json", action="store_true", help="machine-readable output")


def args_id(p) -> None:
    p.add_argument("id")
    _yes(p)


def args_disable_user(p) -> None:
    p.add_argument("--email", required=True)
    _yes(p)


def args_add_webhook(p) -> None:
    p.add_argument("--url", required=True, help="https URL of the CRM endpoint")
    p.add_argument("--events", help=f"comma-separated (default all): {','.join(admin_webhooks.EVENTS)}")
    _yes(p)


COMMANDS = {
    "create-superuser": cmd_create_superuser,
    "create-support": cmd_create_support,
    "list-users": cmd_list_users,
    "disable-user": cmd_disable_user,
    "create-token": cmd_create_token,
    "list-tokens": cmd_list_tokens,
    "revoke-token": cmd_revoke_token,
    "add-webhook": cmd_add_webhook,
    "list-webhooks": cmd_list_webhooks,
    "remove-webhook": cmd_remove_webhook,
}
ARGUMENTS = {
    "create-superuser": args_create_user,
    "create-support": args_create_user,
    "disable-user": args_disable_user,
    "create-token": args_create_token,
    "list-tokens": args_json,
    "revoke-token": args_id,
    "add-webhook": args_add_webhook,
    "remove-webhook": args_id,
}
