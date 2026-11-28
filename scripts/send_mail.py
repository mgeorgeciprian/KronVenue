"""Deliver the e-mails waiting in the outbox over SMTP (kronvenue/mailer.py explains the folders and the settings).

    python3 scripts/send_mail.py            send what is due once and exit
    python3 scripts/send_mail.py --watch    keep running: look every few seconds (the kronvenue-mail service)
    python3 scripts/send_mail.py --check    connect and log in to the SMTP server, send nothing

Environment: KRONVENUE_OUTBOX (default ./kronvenue-outbox), KRONVENUE_SMTP_HOST, KRONVENUE_SMTP_PORT, KRONVENUE_SMTP_TLS,
KRONVENUE_SMTP_USER, KRONVENUE_SMTP_PASSWORD, KRONVENUE_MAIL_FROM, KRONVENUE_MAIL_REPLY_TO. The password is never printed.

Exit codes: 0 done (or SMTP not configured: the e-mails simply stay in the outbox), 1 the SMTP server could not be
reached or refused the login, 2 bad settings or arguments.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kronvenue import mailer  # noqa: E402

PRUNE_EVERY = 3600


def main(argv: list[str] | None = None, env=None, sleep=time.sleep) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--watch", action="store_true", help="keep running and send as e-mails arrive")
    mode.add_argument("--check", action="store_true", help="test the connection and the login, send nothing")
    ap.add_argument("--interval", type=float, default=5.0, help="seconds between looks in --watch (default 5)")
    args = ap.parse_args(argv)
    env = os.environ if env is None else env
    try:
        cfg = mailer.config_from_env(env)
    except mailer.ConfigError as e:
        print(f"send_mail: bad settings: {e}", file=sys.stderr)
        return 2
    if cfg is None:
        print("send_mail: SMTP is not configured (KRONVENUE_SMTP_HOST is empty); e-mails stay in the outbox")
        return 0
    outbox = Path(env.get("KRONVENUE_OUTBOX") or "kronvenue-outbox")

    if args.check:
        try:
            conn = mailer.open_smtp(cfg)
            conn.quit()
        except Exception as e:  # noqa: BLE001  report any failure in plain words
            print(f"send_mail: cannot use {cfg.host}:{cfg.port} ({type(e).__name__}: {e})", file=sys.stderr)
            return 1
        print(f"send_mail: ok, connected to {cfg.host}:{cfg.port} ({cfg.tls}) as sender {cfg.sender}")
        return 0

    if not args.watch:
        res = mailer.deliver_outbox(outbox, cfg)
        mailer.prune(outbox)
        print(f"send_mail: sent {res.sent}, failed {res.failed}, to retry {res.retry}"
              + (f"; stopped: {res.error}" if res.error else ""))
        return 1 if res.error else 0

    stop = {"now": False}

    def on_term(signum, frame):  # systemd stop: finish the current file, then leave
        stop["now"] = True

    signal.signal(signal.SIGTERM, on_term)
    print(f"send_mail: watching {outbox} every {args.interval:g} s, sending through {cfg.host}:{cfg.port}", flush=True)
    state: dict = {}
    last_prune = 0.0
    pause = args.interval
    while not stop["now"]:
        res = mailer.deliver_outbox(outbox, cfg, state=state)
        if res.sent or res.failed or res.retry:
            print(f"send_mail: sent {res.sent}, failed {res.failed}, to retry {res.retry}", flush=True)
        # a broken connection or login: wait longer (up to 5 minutes) instead of hammering the provider
        pause = min(pause * 2, 300.0) if res.error else args.interval
        if time.time() - last_prune > PRUNE_EVERY:
            mailer.prune(outbox)
            last_prune = time.time()
        sleep(pause)
    return 0


if __name__ == "__main__":
    sys.exit(main())
