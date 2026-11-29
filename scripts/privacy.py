"""A person's request about their data, received by e-mail (the privacy policy, art. 6): run it on the server.

    python scripts/privacy.py find  EMAIL --ref REF [--out FILE.json] [--db PATH]
    python scripts/privacy.py erase EMAIL --ref REF [--dry-run] [--include-upcoming] [--outbox DIR] [--db PATH]

find   everything held for that address, as JSON (to FILE, or the screen): the copy for an access or portability request.
erase  anonymises the orders of events that are over, deletes the marketing consents and the e-mails still in the
       outbox, anonymises the member cards; prints what it did and the venues to inform (they are the controllers of
       their attendee lists, marketing and members). Orders of events still to come are kept unless --include-upcoming
       (the tickets stay valid by their link, no e-mail reaches the buyer any more); orders whose money is still open
       are always kept. Try it with --dry-run first.
--ref is your reference for the request (its e-mail subject or ticket number); it is recorded with the counts in
privacy_requests, the address never is. Check first that the request really comes from that address (reply to it).
--db defaults to $KRONVENUE_DB, else ./kronvenue.sqlite (must exist); --outbox to $KRONVENUE_OUTBOX.
Exit codes: 0 done, 1 refused, 2 bad arguments.
"""
from __future__ import annotations

import argparse
import json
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
    ap = argparse.ArgumentParser(prog="privacy.py", description="Answer a person's request about their data.")
    ap.add_argument("action", choices=("find", "erase"))
    ap.add_argument("email")
    ap.add_argument("--ref", required=True, help="your reference for the request (recorded; never the address)")
    ap.add_argument("--db", default=env.get("KRONVENUE_DB") or "kronvenue.sqlite")
    ap.add_argument("--out", help="find: write the JSON to this file instead of the screen")
    ap.add_argument("--outbox", default=env.get("KRONVENUE_OUTBOX") or "")
    ap.add_argument("--dry-run", action="store_true", help="erase: only show what would be done")
    ap.add_argument("--include-upcoming", action="store_true", help="erase: also the orders of events still to come")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    try:
        conn = admin_auth.open_db(args.db, write=False)
    except admin_auth.AdminError as e:
        out.write(f"Refused: {e}\n")
        return 1
    now = datetime.fromtimestamp(clock(), tz=timezone.utc)
    try:
        if args.action == "find":
            data = privacy.find(conn, args.email)
            text = json.dumps(data, ensure_ascii=False, indent=2)
            if args.out:                      # personal data: readable by this user only
                fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.chmod(args.out, 0o600)         # also when the file was already there
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(text + "\n")
                out.write(f"written to {args.out} (delete it once it is sent)\n")
            else:
                out.write(text + "\n")
            privacy.record(conn, "export", args.ref, now, privacy.export_summary(data))
            return 0
        report = privacy.erase(conn, args.email, now, include_upcoming=args.include_upcoming, dry_run=args.dry_run,
                               outbox=args.outbox or None)
        if not args.dry_run:
            privacy.record(conn, "erase", args.ref, now, report)
        out.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        if report["owns_venue_accounts"]:
            out.write("This address owns a venue account: that ends with the venue's contract, not here.\n")
        if report["venues_to_inform"]:
            out.write("Tell these venues what was erased (they are the controllers): "
                      + ", ".join(report["venues_to_inform"]) + "\n")
        return 0
    except privacy.PrivacyError as e:
        out.write(f"Refused: {e}\n")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
