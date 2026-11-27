"""Send the CRM webhooks that are due (run it from cron on the server, e.g. every minute; nothing schedules it for you).

    python scripts/deliver_webhooks.py [--db PATH] [--limit N]

Reads `webhook_outbox` (kronvenue/admin_webhooks.py) and POSTs each due event, signed with HMAC-SHA256
(header KronVenue-Signature: t=<unix>,v1=<hex>), through the SSRF guard: https only, every resolved address must be
public, the connection goes to the address that was checked, redirects are never followed. A 2xx answer is
'delivered'; anything else is retried after 1, 2, 4, 8 ... minutes (at most 6 hours apart) and after 8 attempts the
row is 'dead' (it stays in the table; `python scripts/admin.py list-webhooks` shows the counts). Each row is leased
before it is sent, so two overlapping runs never send the same row at the same time.

Needs TICKET_MASTER_SECRET exactly as the app has it (each endpoint's signing secret is derived from it).
--db defaults to $KRONVENUE_DB, else ./kronvenue.sqlite (must exist).
Example crontab line of the app's user (the secret stays in the app's environment file, readable by that user only,
never in the crontab itself):
    * * * * *  cd /srv/kronvenue && set -a && . /etc/kronvenue/app.env && set +a && python3 scripts/deliver_webhooks.py
Exit codes: 0 done, 1 refused (missing database or secret), 2 bad arguments.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kronvenue import admin_auth, admin_webhooks  # noqa: E402


def main(argv=None, out=None, transport=None, clock=time.time, env=None) -> int:
    out = out or sys.stdout
    env = os.environ if env is None else env
    ap = argparse.ArgumentParser(prog="deliver_webhooks.py", description="Send the CRM webhooks that are due.")
    ap.add_argument("--db", default=env.get("KRONVENUE_DB") or "kronvenue.sqlite")
    ap.add_argument("--limit", type=int, default=100, help="at most this many deliveries in one run (1 to 1000)")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if not 1 <= args.limit <= 1000:
        out.write("Refused: --limit must be from 1 to 1000\n")
        return 2
    secret = env.get("TICKET_MASTER_SECRET", "")
    if len(secret) < 16 or secret == "change-me":
        out.write("Refused: set TICKET_MASTER_SECRET exactly as the app has it\n")
        return 1
    try:
        conn = admin_auth.open_db(args.db, write=True)
    except admin_auth.AdminError as e:
        out.write(f"Refused: {e}\n")
        return 1
    try:
        admin_webhooks.ensure_schema(conn)
        stats = admin_webhooks.deliver_due(conn, secret.encode("utf-8"), now_fn=clock, transport=transport,
                                           limit=args.limit)
    finally:
        conn.close()
    out.write(f"delivered {stats['delivered']}, to retry {stats['retry']}, dead {stats['dead']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
