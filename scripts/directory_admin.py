"""Editor and operator commands for the directory (run on the server; shell access is the authority here).

    python scripts/directory_admin.py list                        articles (drafts first) with their ids
    python scripts/directory_admin.py show ID                     one article as text
    python scripts/directory_admin.py approve ID --editor NAME    publish a draft you have READ and checked
    python scripts/directory_admin.py unpublish ID                back to draft
    python scripts/directory_admin.py reject ID
    python scripts/directory_admin.py sources                     the source registry
    python scripts/directory_admin.py enable NAME | disable NAME  turn a source on or off
    python scripts/directory_admin.py set-terms NAME "AGREEMENT: ..."   record a written agreement (needed for an aggregator)
    python scripts/directory_admin.py takedown NAME --yes         a site asked us to stop: disable it and DELETE its events

Environment: KRONVENUE_DB (default ./kronvenue.sqlite). Exit codes: 0 done, 1 refused or not found, 2 bad arguments.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kronvenue.directory.seeds import SOURCES  # noqa: E402
from kronvenue.directory.store import Store  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Directory editor commands.")
    ap.add_argument("--db", default=os.environ.get("KRONVENUE_DB", "kronvenue.sqlite"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("show", "unpublish", "reject"):
        sub.add_parser(name).add_argument("id")
    p = sub.add_parser("approve")
    p.add_argument("id")
    p.add_argument("--editor", required=True, help="who read and approved it")
    sub.add_parser("sources")
    for name in ("enable", "disable"):
        sub.add_parser(name).add_argument("name")
    p = sub.add_parser("set-terms")
    p.add_argument("name")
    p.add_argument("text")
    p = sub.add_parser("takedown")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true", help="confirm: the source's events are deleted for good")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if not Path(args.db).exists():
        print(f"database not found: {args.db}", file=sys.stderr)
        return 2
    store = Store(args.db)
    store.seed(SOURCES)

    if args.cmd == "list":
        for a in store.articles():
            print(f"{a['id']}  {a['status']:<9} {a['intro_source']:<8} {len(a['items']):>3}  {a['title_ro']}")
        return 0
    if args.cmd == "show":
        a = store.article(id=args.id)
        if a is None:
            print("not found", file=sys.stderr)
            return 1
        print(f"{a['title_ro']}\n{a['title_en']}\nstatus: {a['status']}  intro: {a['intro_source']}  "
              f"slug: /brasov/ghid/{a['slug']}\n\n{a['intro_ro']}\n")
        for it in a["items"]:
            print(f"  {it['starts_at']}  {it['title']}  @ {it.get('venue') or ''}  ({it['source']})  {it['url']}")
        print(f"\n{a.get('summary_ro') or ''}")
        return 0
    if args.cmd in ("approve", "unpublish", "reject"):
        status = {"approve": "published", "unpublish": "draft", "reject": "rejected"}[args.cmd]
        ok = store.set_article_status(args.id, status, getattr(args, "editor", "") or "cli")
        print("done" if ok else "not changed (unknown id, or already in that state)")
        return 0 if ok else 1
    if args.cmd == "sources":
        for s in store.sources():
            print(f"{'ON ' if s['enabled'] else 'off'} robots={'yes' if s['robots_allowed'] else 'no '} {s['method']:<9} "
                  f"{s['name']}\n    {s['verdict'] or ''}\n    last: {s['last_run'] or '-'} {s['last_status'] or ''}")
        return 0
    if args.cmd in ("enable", "disable"):
        try:
            ok = store.set_enabled(args.name, args.cmd == "enable")
        except sqlite3.IntegrityError:
            print("refused: a source can be enabled only when robots.txt allows it and it has an events URL; an "
                  "aggregator also needs a written agreement recorded with set-terms \"AGREEMENT: ...\"", file=sys.stderr)
            return 1
        print("done" if ok else "unknown source")
        return 0 if ok else 1
    if args.cmd == "set-terms":
        with store.tx() as c:
            n = c.execute("UPDATE directory_sources SET terms_note = ? WHERE name = ?", (args.text[:1000], args.name)).rowcount
        print("done" if n else "unknown source")
        return 0 if n else 1
    if args.cmd == "takedown":
        if not args.yes:
            print("This disables the source and permanently deletes the events only it reported. Add --yes to confirm.",
                  file=sys.stderr)
            return 1
        print(f"deleted {store.takedown(args.name)} events; source disabled")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
