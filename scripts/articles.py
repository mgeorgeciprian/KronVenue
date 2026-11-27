"""Cron entry point of the guide: build or refresh DRAFT articles for the coming weekend and the target month.

    python scripts/articles.py                         all four templates (weekend, concerts, standup, free)
    python scripts/articles.py --template weekend      only some of them (repeat the option)
    python scripts/articles.py --ai                    also ask Claude for an intro (needs ANTHROPIC_API_KEY)
    python scripts/articles.py --dry-run               show what would be drafted, write nothing

Nothing is published here, ever: an editor approves drafts at /admin/articles or with scripts/directory_admin.py.
A published or rejected article is never overwritten; a template with fewer than 3 events makes no draft.
The weekend draft also lists up to 4 partner products (facts and our /go/ link, from indexable partners that are
switched on; docs/PARTNERS.md), read from the partner cache that scripts/partners_sync.py fills.

Environment: KRONVENUE_DB, KRONVENUE_BASE_URL, TICKET_MASTER_SECRET (only to open the engine; nothing is signed here),
ANTHROPIC_API_KEY (optional, with --ai).
Exit codes: 0 done, 1 an error, 2 bad arguments.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kronvenue.directory.articles import TEMPLATES, build_drafts, now_utc  # noqa: E402
from kronvenue.directory.catalog import Catalog  # noqa: E402
from kronvenue.directory.claude import ClaudeClient  # noqa: E402
from kronvenue.directory.store import Store  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402
from kronvenue.partners import registry  # noqa: E402
from kronvenue.partners.store import PartnerStore  # noqa: E402
from kronvenue.partners.web import article_items  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build draft guide articles from the directory.")
    ap.add_argument("--db", default=os.environ.get("KRONVENUE_DB", "kronvenue.sqlite"))
    ap.add_argument("--template", action="append", choices=TEMPLATES)
    ap.add_argument("--ai", action="store_true", help="ask Claude for the intro (off without ANTHROPIC_API_KEY)")
    ap.add_argument("--dry-run", action="store_true")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if not Path(args.db).exists():
        print(f"database not found: {args.db}", file=sys.stderr)
        return 2
    base_url = (os.environ.get("KRONVENUE_BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
    # The engine is opened only to list public events; the secret signs tickets, which this script never does.
    secret = (os.environ.get("TICKET_MASTER_SECRET") or "articles-read-only").encode("utf-8")
    engine = Engine(args.db, secret)
    try:
        store = Store(args.db)
        client = None
        if args.ai:
            client = ClaudeClient()
            if not client.enabled:
                print("AI intro off: ANTHROPIC_API_KEY is not set; using the template intro")
                client = None
        partner_items = article_items(PartnerStore(args.db), registry.build(os.environ))
        reports = build_drafts(Catalog(engine, store), store, base_url, now_utc(time.time), ai_client=client,
                               templates=tuple(args.template or TEMPLATES), dry_run=args.dry_run,
                               partner_items=partner_items)
    except Exception as e:  # cron: one clear line, no traceback with data in it
        print(f"articles failed: {type(e).__name__}", file=sys.stderr)
        return 1
    finally:
        engine.close()
    for r in reports:
        print(f"{r['template']:<9} {r['period']:<20} {r['status']:<8} {r['items']:>3} events  intro={r['intro']}  "
              f"{r.get('title', '')}")
    print("Drafts only. Review and approve them at /admin/articles (or scripts/directory_admin.py).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
