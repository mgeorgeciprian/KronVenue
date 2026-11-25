"""Dev server: python run_dev.py [--reset] [--port 8000]

Creates ./kronvenue-dev.sqlite, seeds a demo venue with 3 demo events (one paid, one free, one
private) and serves http://127.0.0.1:8000 with wsgiref. Test mode: fake payments, emails are
saved to ./kronvenue-outbox/ and never sent. The demo API key is printed once, at seeding time.
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

os.environ.setdefault("KRONVENUE_ENV", "test")

from kronvenue.api import create_app  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402

HERE = Path(__file__).resolve().parent
DB = HERE / "kronvenue-dev.sqlite"
SECRET_FILE = HERE / "kronvenue-dev.secret"
OUTBOX = HERE / "kronvenue-outbox"


def master_secret() -> bytes:
    env = os.environ.get("TICKET_MASTER_SECRET")
    if env:
        return env.encode("utf-8")
    if not SECRET_FILE.exists():  # dev convenience only: a random secret kept next to the dev database
        SECRET_FILE.write_text(secrets.token_hex(32), encoding="utf-8")
    return SECRET_FILE.read_text(encoding="utf-8").strip().encode("utf-8")


def seed(engine: Engine, base_url: str) -> None:
    v = engine.create_venue("demo@kronvenue.example")
    vid = v["venue_id"]
    engine.save_profile(vid, "Club Demo", "Str. Exemplu 1", "Brașov", 300, "RO00000001")
    engine.link_payout(vid, "RO49AAAA1B31007593840000")
    start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(days=14, hours=3)
    demo = [
        ("Concert Indie Live", start, 100, 3000, "public"),
        ("Seară de jazz (intrare liberă)", start + timedelta(days=7), 80, 0, "public"),
        ("Degustare privată", start + timedelta(days=14), 40, 5000, "private"),
    ]
    print("Demo venue created.")
    for title, when, cap, price, vis in demo:
        ev = engine.create_event(vid, title, when.isoformat(), cap, price, vis)
        engine.publish_event(ev["id"])
        if vis == "private":
            print(f"  private event invite link (shown once): {base_url}/e/{ev['id']}?invite={ev['invite_token']}")
        else:
            print(f"  {title}: {base_url}/e/{ev['id']}")
    print("\nDEMO API KEY (shown once, only its hash is stored):")
    print(f"  {v['api_key']}")
    print("Paste it at /dashboard. Use --reset to wipe the dev database and seed again.\n")


class ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class QuietHandler(WSGIRequestHandler):
    """Log method, path (no query string: it may hold an invite token) and status only."""

    def log_message(self, fmt, *args):
        parts = (self.requestline or "").split(" ")
        path = parts[1].split("?")[0] if len(parts) > 1 else ""
        code = args[1] if len(args) > 1 else ""
        sys.stderr.write(f"{parts[0]} {path} {code}\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="delete the dev database and seed again")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    base_url = f"http://127.0.0.1:{args.port}"
    os.environ.setdefault("KRONVENUE_BASE_URL", base_url)
    if args.reset:
        for suffix in ("", "-wal", "-shm"):
            Path(str(DB) + suffix).unlink(missing_ok=True)
    fresh = not DB.exists()
    engine = Engine(str(DB), master_secret())
    if fresh:
        seed(engine, base_url)
    else:
        print("Using existing kronvenue-dev.sqlite (the demo API key was printed when it was created; --reset makes a new one).")
    app = create_app(engine, outbox_dir=OUTBOX, base_url=base_url)

    def sweep() -> None:
        while True:
            time.sleep(30)
            try:
                engine.expire_holds()
            except Exception as e:  # keep the dev server alive
                sys.stderr.write(f"expire_holds failed: {type(e).__name__}\n")

    threading.Thread(target=sweep, daemon=True).start()
    with make_server("127.0.0.1", args.port, app, server_class=ThreadingServer, handler_class=QuietHandler) as httpd:
        print(f"KronVenue dev server on {base_url}  (KRONVENUE_ENV={os.environ['KRONVENUE_ENV']}, Ctrl+C to stop)")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nbye")


if __name__ == "__main__":
    main()
