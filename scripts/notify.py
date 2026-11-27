"""Daily job for the CRM webhooks (run it from cron on the server; nothing schedules it for you).

    python scripts/notify.py [--db PATH]

Queues, in the webhook outbox (kronvenue/admin_webhooks.py):
  plan.expiring    for every active Brand plan whose last day is 7 days away, and again 1 day away (a late run still
                   sends the nearest notice once; an extended plan gets new notices for its new last day)
  venue.created / venue.activated that the web app could not queue (catch-up; never older than the endpoint)
and deletes idempotency records older than 30 days. Nothing is SENT here: scripts/deliver_webhooks.py does that.
With no webhook endpoint registered nothing is queued. --db defaults to $KRONVENUE_DB, else ./kronvenue.sqlite (must exist).
Example crontab line (06:05 every day, the server's clock; use the same environment as the app):
    5 6 * * *  cd /srv/kronvenue && KRONVENUE_DB=/srv/kronvenue/kronvenue.sqlite python3 scripts/notify.py
Exit codes: 0 done, 1 refused (missing database), 2 bad arguments.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kronvenue import admin_auth, admin_webhooks, whitelabel  # noqa: E402


def main(argv=None, out=None, clock=time.time) -> int:
    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog="notify.py", description="Queue plan.expiring and missed venue webhooks.")
    ap.add_argument("--db", default=os.environ.get("KRONVENUE_DB") or "kronvenue.sqlite")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    try:
        conn = admin_auth.open_db(args.db, write=True)
    except admin_auth.AdminError as e:
        out.write(f"Refused: {e}\n")
        return 1
    try:
        admin_webhooks.ensure_schema(conn)
        now = clock()
        with admin_auth.transaction(conn):
            expiring = admin_webhooks.queue_expiring(conn, whitelabel.today(now), now=now)
            missed = admin_webhooks.queue_missed_venue_events(conn, now=now)
        pruned = admin_auth.prune(conn, now)
        endpoints = admin_webhooks.has_endpoints(conn)
    finally:
        conn.close()
    if not endpoints:
        out.write("No webhook endpoint is registered: nothing queued.\n")
    out.write(f"queued: {expiring} plan.expiring, {missed} missed venue event(s); "
              f"{pruned} old idempotency record(s) deleted\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
