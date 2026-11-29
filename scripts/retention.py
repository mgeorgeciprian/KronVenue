"""Daily: remove the personal data whose time is up (kronvenue/privacy.py says what and when).

    python scripts/retention.py [--db PATH] [--dry-run]

Without KRONVENUE_RETENTION=on in the environment (or with --dry-run) it only REPORTS what it would remove: agree the
periods with the lawyer and the accountant first (KRONVENUE_KEEP_* in /etc/kronvenue/env), then switch it on. Prints
counts only, never a name or an address. On the server the kronvenue-retention timer runs it every night.
--db defaults to $KRONVENUE_DB, else ./kronvenue.sqlite (must exist).
Exit codes: 0 done, 1 refused (missing database, a bad KRONVENUE_KEEP_* value), 2 bad arguments.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kronvenue import admin_auth, privacy  # noqa: E402


def main(argv=None, out=None, clock=time.time, env=None) -> int:
    out = out or sys.stdout
    env = os.environ if env is None else env
    ap = argparse.ArgumentParser(prog="retention.py", description="Remove the personal data whose time is up.")
    ap.add_argument("--db", default=env.get("KRONVENUE_DB") or "kronvenue.sqlite")
    ap.add_argument("--dry-run", action="store_true", help="only report, even with KRONVENUE_RETENTION=on")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    try:
        periods = privacy.Periods.from_env(env)
    except privacy.PrivacyError as e:
        out.write(f"Refused: {e}\n")
        return 1
    apply = privacy.applying(env) and not args.dry_run
    try:
        conn = admin_auth.open_db(args.db, write=False)
    except admin_auth.AdminError as e:
        out.write(f"Refused: {e}\n")
        return 1
    try:
        report = privacy.retention_run(conn, datetime.fromtimestamp(clock(), tz=timezone.utc), periods, apply)
    finally:
        conn.close()
    verb = "done" if apply else "would be done (report only: set KRONVENUE_RETENTION=on to apply)"
    out.write(f"retention {verb}: {report['orders_anonymised']} order(s) anonymised, {report['scans_deleted']} scan(s), "
              f"{report['consents_deleted']} marketing consent(s), {report['member_codes_deleted']} member code(s) deleted\n")
    out.write("periods: " + ", ".join(f"{k}={v}" for k, v in vars(periods).items()) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
