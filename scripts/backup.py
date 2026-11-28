"""Consistent backup of the KronVenue SQLite database, safe while the app is running.

    python3 scripts/backup.py --db /var/lib/kronvenue/kronvenue.sqlite --out /var/backups/kronvenue --keep-days 14

Uses SQLite's online backup API (readers and writers keep working), checks the copy with PRAGMA integrity_check,
gzips it to <out>/kronvenue-YYYYMMDD-HHMMSS.sqlite.gz (written under a temporary name, then renamed, mode 0600) and
deletes backups older than --keep-days. Standard library only. Exit codes: 0 ok, 1 the backup failed (nothing is
deleted then), 2 bad arguments.

Restore (docs/DEPLOY.md): stop the service, gunzip the file over the database path, remove the -wal and -shm files,
start the service.
"""
from __future__ import annotations

import argparse
import gzip
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

NAME = re.compile(r"^kronvenue-\d{8}-\d{6}\.sqlite\.gz$")


def backup(db: Path, out: Path, now: float | None = None) -> Path:
    """Copy `db` into a new gzip file in `out` and return its path. Raises on any failure (no partial file is left)."""
    if not db.is_file():
        raise FileNotFoundError(f"database not found: {db}")
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
    final = out / f"kronvenue-{stamp}.sqlite.gz"
    with tempfile.TemporaryDirectory(dir=out, prefix=".backup-") as tmp:
        copy = Path(tmp) / "copy.sqlite"
        src = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=30.0)
        try:
            dst = sqlite3.connect(copy)
            try:
                src.backup(dst)
                ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
                if ok != "ok":
                    raise RuntimeError(f"integrity_check of the copy failed: {ok}")
            finally:
                dst.close()
        finally:
            src.close()
        part = Path(tmp) / (final.name + ".part")
        with open(copy, "rb") as fin, gzip.open(part, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout)
        os.chmod(part, 0o600)
        os.replace(part, final)
    return final


def prune(out: Path, keep_days: int, now: float | None = None) -> list[Path]:
    """Delete backups in `out` older than `keep_days` (by file time). Only names this script writes are touched."""
    limit = (time.time() if now is None else now) - keep_days * 86400
    gone = []
    for p in sorted(out.iterdir()):
        if p.is_file() and NAME.match(p.name) and p.stat().st_mtime < limit:
            p.unlink()
            gone.append(p)
    return gone


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=os.environ.get("KRONVENUE_DB", ""), help="database file (default: $KRONVENUE_DB)")
    ap.add_argument("--out", required=True, help="backup directory")
    ap.add_argument("--keep-days", type=int, default=14, help="delete backups older than this (default 14, at least 1)")
    args = ap.parse_args(argv)
    if not args.db or args.keep_days < 1:
        ap.print_usage(sys.stderr)
        print("backup: --db (or KRONVENUE_DB) and --keep-days >= 1 are required", file=sys.stderr)
        return 2
    try:
        path = backup(Path(args.db), Path(args.out))
    except Exception as e:  # report and keep the old backups
        print(f"backup FAILED: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    gone = prune(Path(args.out), args.keep_days)
    print(f"backup ok: {path} ({path.stat().st_size} bytes); {len(gone)} old backup(s) deleted")
    return 0


if __name__ == "__main__":
    sys.exit(main())
