"""Cron entry point of the Brașov directory crawler: every DUE, enabled source once, one events page each.

    python scripts/crawl.py                     run the due sources
    python scripts/crawl.py --source "Rockstadt" run one source now (if it is enabled), due or not
    python scripts/crawl.py --dry-run           fetch and parse, print what would be stored, write nothing
    python scripts/crawl.py --max-pages 5       page budget of this run (default 20; robots.txt not counted)
    python scripts/crawl.py --list              print the source registry and exit

Environment: KRONVENUE_DB (default ./kronvenue.sqlite), KRONVENUE_BASE_URL (the User-Agent links to <base>/bot),
KRONVENUE_CRAWL_LOCK (default: kronvenue-crawl.lock next to the database).

Exit codes: 0 every source ok (or nothing due), 1 at least one source failed or was refused (see the printed status),
2 bad arguments or configuration, 3 another run holds the lock (runs never overlap).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kronvenue.directory.crawler import Crawler, RunLock  # noqa: E402
from kronvenue.directory.seeds import SOURCES  # noqa: E402
from kronvenue.directory.store import Store  # noqa: E402

OK = ("ok", "not_modified", "dry_run")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run the due directory sources once.")
    ap.add_argument("--db", default=os.environ.get("KRONVENUE_DB", "kronvenue.sqlite"))
    ap.add_argument("--source", help="run only this source (by name)")
    ap.add_argument("--dry-run", action="store_true", help="fetch and parse, but write nothing")
    ap.add_argument("--max-pages", type=int, default=20, help="page budget for this run (1-200)")
    ap.add_argument("--lock", default=os.environ.get("KRONVENUE_CRAWL_LOCK"))
    ap.add_argument("--list", action="store_true", help="print the source registry and exit")
    ap.add_argument("--json", action="store_true", help="print the results as JSON")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if not 1 <= args.max_pages <= 200:
        print("--max-pages must be between 1 and 200", file=sys.stderr)
        return 2
    db_path = Path(args.db)
    if not db_path.parent.exists():
        print(f"database folder does not exist: {db_path.parent}", file=sys.stderr)
        return 2
    store = Store(str(db_path))
    store.seed(SOURCES)
    if args.list:
        for s in store.sources():
            print(f"{'ON ' if s['enabled'] else 'off'} {s['kind']:<11} {s['method']:<9} {s['name']}  "
                  f"[{s['last_status'] or s['verdict'] or ''}]")
        return 0
    lock = RunLock(args.lock or str(db_path.with_name("kronvenue-crawl.lock")))
    if not lock.acquire():
        print("another crawl is running (lock file present); nothing done", file=sys.stderr)
        return 3
    try:
        base_url = (os.environ.get("KRONVENUE_BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
        crawler = Crawler(store, base_url, max_pages=args.max_pages, dry_run=args.dry_run)
        results = crawler.run(only=args.source)
    finally:
        lock.release()
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
    else:
        if not results:
            print("nothing due")
        for r in results:
            print(f"{r['source']}: {r['status']} (found {r.get('found', 0)}, kept {r.get('kept', 0)}, new {r.get('new', 0)}, "
                  f"merged {r.get('merged', 0)}, removed {r.get('removed', 0)})")
            for s in r.get("sample", []):
                print(f"   {s['starts_at']}  {s['title']}  @ {s['venue_name']}  [{s['category']}]  {s['url']}")
    return 0 if all(r["status"] in OK for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
