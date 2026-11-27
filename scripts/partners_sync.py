"""Cron entry point of the partner cache (docs/PARTNERS.md): every enabled provider once, or the named ones.

    python scripts/partners_sync.py                          every provider that has its key / id
    python scripts/partners_sync.py --provider viator        only some (repeat --provider)
    python scripts/partners_sync.py --dry-run                call the APIs, print what would be stored, write nothing
    python scripts/partners_sync.py --list                   providers, on / off, cache rule, and exit
    python scripts/partners_sync.py --provider viator --find-destination Brasov
                                                             print Viator destination ids (one GET /destinations)

Environment: KRONVENUE_DB (default ./kronvenue.sqlite), KRONVENUE_BASE_URL, KRONVENUE_PARTNERS_LOCK (default
kronvenue-partners.lock next to the database), and the provider keys (VIATOR_API_KEY, TIQETS_API_TOKEN,
TICKETMASTER_API_KEY, GETYOURGUIDE_PARTNER_ID, CIVITATIS_AID, ...). Keys are never printed.

Exit codes: 0 done (a provider without its key is reported as `disabled`), 1 a provider failed, 2 bad arguments or
configuration, 3 another run holds the lock (runs never overlap). Nothing is scheduled by this script.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kronvenue.directory.crawler import RunLock  # noqa: E402
from kronvenue.partners import registry, sync  # noqa: E402
from kronvenue.partners.http import PartnerError  # noqa: E402
from kronvenue.partners.store import PartnerStore  # noqa: E402

OK = ("ok", "dry_run", "disabled")


def main(argv=None, *, env=None, transport=None, sleep=None) -> int:
    env = os.environ if env is None else env
    ap = argparse.ArgumentParser(description="Refresh the partner products cache.")
    ap.add_argument("--db", default=env.get("KRONVENUE_DB", "kronvenue.sqlite"))
    ap.add_argument("--provider", action="append", choices=registry.ORDER)
    ap.add_argument("--dry-run", action="store_true", help="call the APIs, but write nothing")
    ap.add_argument("--list", action="store_true", help="print the providers and exit")
    ap.add_argument("--find-destination", metavar="NAME", help="Viator: print destination ids matching NAME")
    ap.add_argument("--lock", default=env.get("KRONVENUE_PARTNERS_LOCK"))
    ap.add_argument("--json", action="store_true")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    db_path = Path(args.db)
    if not db_path.parent.exists():
        print(f"database folder does not exist: {db_path.parent}", file=sys.stderr)
        return 2
    base_url = (env.get("KRONVENUE_BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
    providers = registry.build(env, transport=transport, sleep=sleep, base_url=base_url)
    if args.list:
        for name, p in providers.items():
            state = "ON " if p.enabled else "off"
            print(f"{state} {name:<13} {p.kind:<5} {p.cache_rule}" + ("" if p.enabled else f"  [{p.env_key} not set]"))
        return 0
    if args.find_destination:
        viator = providers["viator"]
        if not viator.enabled:
            print("VIATOR_API_KEY is not set", file=sys.stderr)
            return 2
        try:
            rows = viator.destinations(args.find_destination)
        except PartnerError as e:
            print(f"viator: {e.code}", file=sys.stderr)
            return 1
        for r in rows:
            print(f"{r['destinationId']}  {r['name']}  ({r['type']}, parent {r['parentDestinationId']})")
        if not rows:
            print("no destination matches")
        return 0
    lock = RunLock(args.lock or str(db_path.with_name("kronvenue-partners.lock")))
    if not lock.acquire():
        print("another partner sync is running (lock file present); nothing done", file=sys.stderr)
        return 3
    try:
        reports = sync.run(PartnerStore(str(db_path)), providers, only=args.provider, dry_run=args.dry_run)
    except Exception as e:  # cron: one clear line, no traceback that could carry data
        print(f"partner sync failed: {type(e).__name__}", file=sys.stderr)
        return 1
    finally:
        lock.release()
    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=1))
    else:
        for r in reports:
            print(f"{r['provider']}: {r['status']} (found {r['found']}, new {r['new']}, updated {r['updated']}, "
                  f"expired {r['expired']})" + (f" - {r['detail']}" if r.get("detail") else ""))
            for s in r.get("sample", []):
                print(f"   {s['id']}  {s['category']:<10} {s['title']}")
    return 0 if all(r["status"] in OK for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
