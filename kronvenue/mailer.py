"""Delivering the outbox over SMTP.

The app never talks to a mail server: every e-mail (order confirmation, marketing double opt-in, member code) is written
as an .eml file to the outbox folder (KRONVENUE_OUTBOX). This module delivers those files when SMTP is configured, from a
separate process (scripts/send_mail.py, the kronvenue-mail service on the server), so a slow or broken mail provider
never slows a page down and a failed send is retried.

    outbox/<name>.eml          waiting
    outbox/sending/<name>.eml  claimed by the sender (atomic rename: two senders never send the same file)
    outbox/sent/<name>.eml     delivered (kept 30 days, then deleted: they hold buyer data)
    outbox/failed/<name>.eml   refused for good by the server, or still failing after MAX_ATTEMPTS tries

Settings (environment): KRONVENUE_SMTP_HOST (empty = nothing is sent), KRONVENUE_SMTP_PORT (587, or 465 with ssl),
KRONVENUE_SMTP_TLS (starttls | ssl | none; none only for a relay on this machine), KRONVENUE_SMTP_USER,
KRONVENUE_SMTP_PASSWORD, KRONVENUE_MAIL_FROM (a bare address your provider verified, e.g. bilete@your-domain.ro; the
display name is the one the app wrote, such as the venue's), KRONVENUE_MAIL_REPLY_TO (optional). Certificates are
always verified. Logs name files, never addresses.
"""
from __future__ import annotations

import email
import email.policy
import logging
import os
import smtplib
import ssl
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid, parseaddr
from pathlib import Path
from typing import Callable

log = logging.getLogger("kronvenue.mailer")

MAX_ATTEMPTS = 10
BACKOFF_FIRST = 30          # seconds; doubles per attempt
BACKOFF_MAX = 1800
STALE_CLAIM = 600           # a file left in sending/ this long (a crash) goes back to the queue
KEEP_DAYS = 30
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
PLACEHOLDER_DOMAIN = "kronvenue.invalid"


class ConfigError(ValueError):
    """The SMTP settings are present but wrong: nothing can be sent until they are fixed."""


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    tls: str
    user: str
    password: str
    sender: str
    sender_name: str
    reply_to: str
    timeout: float = 30.0


def config_from_env(env) -> SmtpConfig | None:
    """The SMTP settings, or None when KRONVENUE_SMTP_HOST is empty (e-mails then stay in the outbox)."""
    host = (env.get("KRONVENUE_SMTP_HOST") or "").strip()
    if not host:
        return None
    tls = (env.get("KRONVENUE_SMTP_TLS") or "starttls").strip().lower()
    if tls not in ("starttls", "ssl", "none"):
        raise ConfigError("KRONVENUE_SMTP_TLS must be starttls, ssl or none")
    if tls == "none" and host.lower() not in LOCAL_HOSTS:
        raise ConfigError("KRONVENUE_SMTP_TLS=none is allowed only for a relay on this machine (127.0.0.1)")
    raw_port = (env.get("KRONVENUE_SMTP_PORT") or "").strip()
    try:
        port = int(raw_port) if raw_port else (465 if tls == "ssl" else 587)
    except ValueError:
        raise ConfigError("KRONVENUE_SMTP_PORT must be a number") from None
    if not 1 <= port <= 65535:
        raise ConfigError("KRONVENUE_SMTP_PORT must be between 1 and 65535")
    name, addr = parseaddr(env.get("KRONVENUE_MAIL_FROM") or "")
    if not _plain_address(addr) or addr.lower().endswith("." + "invalid"):
        raise ConfigError("set KRONVENUE_MAIL_FROM to the address your provider verified, e.g. bilete@kronvenue.ro")
    user = env.get("KRONVENUE_SMTP_USER") or ""
    password = env.get("KRONVENUE_SMTP_PASSWORD") or ""
    if bool(user) != bool(password):
        raise ConfigError("set both KRONVENUE_SMTP_USER and KRONVENUE_SMTP_PASSWORD, or neither")
    reply = parseaddr(env.get("KRONVENUE_MAIL_REPLY_TO") or "")[1]
    if reply and not _plain_address(reply):
        raise ConfigError("KRONVENUE_MAIL_REPLY_TO is not an e-mail address")
    return SmtpConfig(host=host, port=port, tls=tls, user=user, password=password, sender=addr,
                      sender_name=name or "KronVenue", reply_to=reply)


def undeliverable(addr: str) -> bool:
    """An address nothing is ever sent to: a door sale's synthetic buyer, or a buyer whose data was erased (both in the
    reserved .invalid domain)."""
    return not addr or addr.strip().lower().endswith(".invalid")


def _plain_address(addr: str) -> bool:
    return bool(addr) and addr.count("@") == 1 and "\r" not in addr and "\n" not in addr and " " not in addr \
        and "." in addr.split("@")[1]


class BadMessage(ValueError):
    """The file is not a sendable e-mail (no recipient, unreadable): it goes to failed/ at once."""


def finalize(raw: bytes, cfg: SmtpConfig) -> tuple[EmailMessage, list[str]]:
    """The message as it will be sent: the configured sender address (the display name the app chose is kept), a
    Message-ID on the sender's domain, the optional Reply-To, and no outbox marker. Returns it with its recipients."""
    try:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
    except Exception as e:  # noqa: BLE001  any parse problem means the file is not sendable
        raise BadMessage(f"unreadable: {type(e).__name__}") from None
    to = [addr for _, addr in getaddresses(msg.get_all("To", []))]
    if not to or not all(_plain_address(a) for a in to):
        raise BadMessage("no valid recipient")
    display = parseaddr(str(msg.get("From", "")))[0] or cfg.sender_name
    del msg["From"]
    msg["From"] = formataddr((display, cfg.sender))
    if PLACEHOLDER_DOMAIN in str(msg.get("Message-ID", "")) or "Message-ID" not in msg:
        del msg["Message-ID"]
        msg["Message-ID"] = make_msgid(domain=cfg.sender.split("@")[1])
    del msg["X-KronVenue-Outbox"]
    if cfg.reply_to and "Reply-To" not in msg:
        msg["Reply-To"] = cfg.reply_to
    return msg, to


def open_smtp(cfg: SmtpConfig) -> smtplib.SMTP:
    """A logged-in connection. Raises on any failure (connect, TLS, login)."""
    context = ssl.create_default_context()
    if cfg.tls == "ssl":
        conn: smtplib.SMTP = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout, context=context)
    else:
        conn = smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout)
    try:
        if cfg.tls != "ssl":
            conn.ehlo()
            if cfg.tls == "starttls":
                conn.starttls(context=context)   # raises when the server does not offer it: no password in clear text
                conn.ehlo()
        if cfg.user:
            conn.login(cfg.user, cfg.password)
    except BaseException:
        conn.close()                             # a long-running sender must not pile up half-open connections
        raise
    return conn


def _permanent(code: int | None) -> bool:
    return code is not None and 500 <= code < 600


def _move(src: Path, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / src.name
    if dest.exists():
        dest = folder / f"{src.stem}-{int(time.time())}{src.suffix}"
    os.replace(src, dest)
    return dest


def recover_stale(outbox: Path, now: float) -> int:
    """Put files a crashed sender left in sending/ back into the queue."""
    sending = outbox / "sending"
    if not sending.is_dir():
        return 0
    n = 0
    for p in sending.glob("*.eml"):
        try:
            if now - p.stat().st_mtime > STALE_CLAIM and not (outbox / p.name).exists():
                os.replace(p, outbox / p.name)
                n += 1
        except OSError:
            continue
    return n


@dataclass
class Result:
    sent: int = 0
    failed: int = 0
    retry: int = 0
    error: str = ""          # a connection-level problem that stopped the run (nothing was lost)


def deliver_outbox(outbox: Path, cfg: SmtpConfig, *, state: dict | None = None, now: Callable[[], float] = time.time,
                   opener: Callable[[SmtpConfig], smtplib.SMTP] = open_smtp, limit: int = 100) -> Result:
    """Send the due .eml files of `outbox` (oldest first, at most `limit`). `state` keeps the retry schedule between
    runs of a long-lived sender: {file name: (attempts, next try)}; a fresh dict forgets it (a restart retries at once)."""
    state = {} if state is None else state
    res = Result()
    if not outbox.is_dir():
        return res
    recover_stale(outbox, now())
    due = []
    for p in sorted(outbox.glob("*.eml"), key=lambda q: (q.stat().st_mtime, q.name)):
        attempts, next_at = state.get(p.name, (0, 0.0))
        if next_at <= now():
            due.append(p)
        if len(due) >= limit:
            break
    if not due:
        return res
    conn = None
    try:
        for p in due:
            claimed = outbox / "sending" / p.name
            try:
                claimed.parent.mkdir(parents=True, exist_ok=True)
                os.replace(p, claimed)          # only one sender wins the rename
                os.utime(claimed)
            except FileNotFoundError:
                continue
            try:
                msg, to = finalize(claimed.read_bytes(), cfg)
            except (BadMessage, OSError) as e:
                _move(claimed, outbox / "failed")
                log.error("mail %s not sendable: %s", p.name, e)
                res.failed += 1
                continue
            try:
                if conn is None:
                    conn = opener(cfg)
                conn.send_message(msg, from_addr=cfg.sender, to_addrs=to)
            except smtplib.SMTPRecipientsRefused as e:
                codes = [c for c, _ in e.recipients.values()]
                if codes and all(_permanent(c) for c in codes):
                    _move(claimed, outbox / "failed")
                    log.error("mail %s refused for good (%s)", p.name, ",".join(map(str, codes)))
                    res.failed += 1
                else:
                    _retry(outbox, claimed, state, now(), res, f"recipient {codes}")
                continue
            except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as e:
                if _permanent(e.smtp_code):
                    _move(claimed, outbox / "failed")
                    log.error("mail %s refused for good (%s)", p.name, e.smtp_code)
                    res.failed += 1
                else:
                    _retry(outbox, claimed, state, now(), res, f"code {e.smtp_code}")
                continue
            except (smtplib.SMTPException, OSError) as e:
                # connection, TLS or login problem: put the file back untouched and stop this run
                os.replace(claimed, p)
                res.error = f"{type(e).__name__}: {getattr(e, 'smtp_code', '') or e}"[:200]
                log.error("SMTP problem, will try again: %s", res.error)
                conn = None
                break
            _move(claimed, outbox / "sent")
            state.pop(p.name, None)
            res.sent += 1
    finally:
        if conn is not None:
            try:
                conn.quit()
            except (smtplib.SMTPException, OSError):
                pass
    return res


def _retry(outbox: Path, claimed: Path, state: dict, now: float, res: Result, why: str) -> None:
    attempts = state.get(claimed.name, (0, 0.0))[0] + 1
    if attempts >= MAX_ATTEMPTS:
        _move(claimed, outbox / "failed")
        state.pop(claimed.name, None)
        log.error("mail %s failed %d times (%s), moved to failed/", claimed.name, attempts, why)
        res.failed += 1
        return
    state[claimed.name] = (attempts, now + min(BACKOFF_FIRST * 2 ** (attempts - 1), BACKOFF_MAX))
    os.replace(claimed, outbox / claimed.name)
    log.warning("mail %s will be retried (%s, attempt %d)", claimed.name, why, attempts)
    res.retry += 1


def prune(outbox: Path, keep_days: int = KEEP_DAYS, now: float | None = None) -> int:
    """Delete delivered and failed files older than `keep_days`: they hold buyers' addresses and ticket links."""
    limit = (time.time() if now is None else now) - keep_days * 86400
    n = 0
    for folder in ("sent", "failed"):
        d = outbox / folder
        if not d.is_dir():
            continue
        for p in d.glob("*.eml"):
            try:
                if p.stat().st_mtime < limit:
                    p.unlink()
                    n += 1
            except OSError:
                continue
    return n


def already_handled(outbox: Path, name: str) -> bool:
    """True when an e-mail of this file name is queued, being sent, sent or failed (so it is not written twice)."""
    return any((outbox / sub / name).exists() for sub in ("", "sending", "sent", "failed"))
