"""KronVenueBot: the only code in KronVenue that requests other people's web pages.

Rules (each one is tested in tests/test_directory.py):
- It says who it is: `KronVenueBot/1.0 (+<base_url>/bot)`; /bot explains the bot and how to opt out.
- robots.txt is read before the first request to a host and checked before EVERY request, redirects included.
  Both urllib.robotparser and a small RFC 9309 matcher (wildcards `*` and `$`, longest match) must allow the URL.
  robots.txt answering 401 / 403 / 5xx or not reachable = everything disallowed; another 4xx = no rules.
  A Crawl-delay above the default is honoured.
- At most one request per 10 seconds per host (robots.txt included), a small page budget per run.
- Timeouts, a body cap (2 MiB, also after gzip), only text formats we parse; ETag / If-Modified-Since.
- Never runs JavaScript, never sends cookies or credentials, never logs in, never follows a link to a login page,
  never retries a refusal: 401 / 402 / 403 / 429 / 503 or a challenge page (captcha, "checking your browser") stops
  the source; nobody works around an anti-bot measure or a paywall.
- Never connects to a private, loopback or link-local address (a source URL cannot be used to probe the server's
  own network).
"""
from __future__ import annotations

import ipaddress
import re
import socket
import time
import urllib.error
import urllib.request
import urllib.robotparser
import zlib
from dataclasses import dataclass, field
from email.message import Message
from urllib.parse import urlsplit, urlunsplit

from .normalize import clean_url

BOT_TOKEN = "KronVenueBot"
BOT_VERSION = "1.0"
MIN_INTERVAL = 10.0              # seconds between two requests to the same host
MAX_CRAWL_DELAY = 120.0          # a larger Crawl-delay is honoured as "do not crawl this run"
TIMEOUT = 15.0                   # per socket operation; the whole download also has a deadline
DEADLINE = 40.0
MAX_BYTES = 2 * 1024 * 1024
ROBOTS_MAX_BYTES = 512 * 1024
MAX_REDIRECTS = 3
DEFAULT_BUDGET = 20              # pages per run (robots.txt not counted)

ACCEPT = ("text/html,application/xhtml+xml,application/ld+json,text/calendar,application/rss+xml,"
          "application/atom+xml,application/xml;q=0.9,text/xml;q=0.9,text/plain;q=0.5")
PARSEABLE = ("text/html", "application/xhtml+xml", "application/ld+json", "application/json", "text/calendar",
             "application/rss+xml", "application/atom+xml", "application/xml", "text/xml", "text/plain")
# Markers of a challenge page (not of an ordinary page that merely loads a reCAPTCHA widget or a CDN script).
CHALLENGE_MARKERS = ("<title>just a moment...</title>", "cf_chl_opt", "cf-browser-verification",
                     "attention required! | cloudflare", "checking your browser before accessing", "sgcaptcha",
                     "_incapsula_resource", "ddos-guard", "<title>access denied</title>", "are you a robot?")
LOGIN_HINTS = re.compile(r"/(?:login|log-in|signin|sign-in|autentificare|cont/intra|wp-login\.php|account/login)\b", re.I)


def user_agent(base_url: str) -> str:
    return f"{BOT_TOKEN}/{BOT_VERSION} (+{base_url.rstrip('/')}/bot)"


class FetchError(Exception):
    """A refusal or a failure. `code` is stable: robots_disallow, needs_login, paywall, blocked, antibot,
    too_large, unsupported_type, http_<status>, network, bad_url, private_address, budget, crawl_delay,
    too_many_redirects."""

    def __init__(self, code: str, url: str = "", detail: str = ""):
        super().__init__(f"{code}: {url} {detail}".strip())
        self.code, self.url, self.detail = code, url, detail

    @property
    def stops_source(self) -> bool:
        """A refusal by the site: the source is not tried again this run (and, for anti-bot, disabled)."""
        return self.code in ("robots_disallow", "needs_login", "paywall", "blocked", "antibot", "crawl_delay")


@dataclass
class Response:
    url: str
    status: int
    body: bytes = b""
    headers: dict = field(default_factory=dict)
    not_modified: bool = False

    @property
    def content_type(self) -> str:
        return (self.headers.get("content-type") or "").split(";")[0].strip().lower()

    def text(self) -> str:
        msg = Message()
        msg["content-type"] = self.headers.get("content-type") or "text/plain"
        charset = msg.get_param("charset")
        if not charset:
            m = re.search(rb"""<meta[^>]{0,200}charset=["']?([A-Za-z0-9_-]{2,20})""", self.body[:4096], re.I)
            charset = m.group(1).decode("ascii") if m else "utf-8"
        try:
            return self.body.decode(str(charset), "replace")
        except LookupError:
            return self.body.decode("utf-8", "replace")


# --------------------------------------------------------------------------- the network (replaced in tests)

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - urllib hook
        return None  # the Fetcher follows redirects itself, after a robots.txt check of the new URL


def _public_address(host: str, resolver) -> bool:
    try:
        infos = resolver(host, None)
    except (OSError, UnicodeError):
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        except (ValueError, IndexError, TypeError):
            return False
        if not ip.is_global or ip.is_multicast:
            return False
    return True


class UrllibTransport:
    """transport(url, headers, max_bytes) -> (status, {lowercase header: value}, body). No cookies (no cookie
    processor is installed), redirects are returned, not followed."""

    def __init__(self, timeout: float = TIMEOUT, deadline: float = DEADLINE, resolver=socket.getaddrinfo):
        self.timeout, self.deadline, self.resolver = timeout, deadline, resolver
        self.opener = urllib.request.build_opener(_NoRedirect)
        self.opener.addheaders = []  # no default Python-urllib User-Agent

    def __call__(self, url: str, headers: dict, max_bytes: int):
        host = urlsplit(url).hostname or ""
        if not _public_address(host, self.resolver):
            raise FetchError("private_address", url)
        req = urllib.request.Request(url, headers=headers, method="GET")
        started = time.monotonic()
        try:
            resp = self.opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:  # 3xx (not followed), 4xx, 5xx: status and headers, a little body
            try:
                body = e.read(4096)
            except OSError:
                body = b""
            return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise FetchError("network", url, type(e).__name__) from None
        with resp:
            chunks, size = [], 0
            while True:
                if time.monotonic() - started > self.deadline:
                    raise FetchError("network", url, "deadline")
                try:
                    chunk = resp.read(65536)
                except OSError as e:
                    raise FetchError("network", url, type(e).__name__) from None
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise FetchError("too_large", url)
                chunks.append(chunk)
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, b"".join(chunks)


# --------------------------------------------------------------------------- politeness

class HostLimiter:
    """At most one request per `interval` seconds per host. `clock` and `sleep` are injectable (tests)."""

    def __init__(self, interval: float = MIN_INTERVAL, clock=time.monotonic, sleep=time.sleep):
        self.interval, self.clock, self.sleep = interval, clock, sleep
        self._last: dict[str, float] = {}
        self._delay: dict[str, float] = {}

    def set_delay(self, host: str, seconds: float) -> None:
        self._delay[host] = max(self.interval, float(seconds))

    def wait(self, host: str) -> float:
        """Sleep until `host` may be asked again; returns the seconds slept."""
        gap = self._delay.get(host, self.interval)
        last = self._last.get(host)
        slept = 0.0
        if last is not None:
            due = last + gap - self.clock()
            if due > 0:
                self.sleep(due)
                slept = due
        self._last[host] = self.clock()
        return slept


class Budget:
    def __init__(self, pages: int = DEFAULT_BUDGET):
        self.left = max(0, int(pages))
        self.used = 0

    def take(self, url: str = "") -> None:
        if self.left <= 0:
            raise FetchError("budget", url)
        self.left -= 1
        self.used += 1


# --------------------------------------------------------------------------- robots.txt (RFC 9309)

class Robots:
    """One host's robots.txt. `allowed(url)` needs BOTH urllib.robotparser and the RFC 9309 matcher below to say yes:
    urllib.robotparser compares plain prefixes, so a `Disallow: /*?replytocom=` line would slip past it alone."""

    def __init__(self, text: str | None, *, disallow_all: bool = False, allow_all: bool = False):
        self.disallow_all, self.allow_all = disallow_all, allow_all
        self.rules: list[tuple[bool, str]] = []
        self.crawl_delay: float | None = None
        self._rp = urllib.robotparser.RobotFileParser()
        if text is not None and not disallow_all and not allow_all:
            lines = text.splitlines()[:5000]
            self._rp.parse(lines)
            self._parse(lines)
        elif allow_all:
            self._rp.allow_all = True
            self._rp.modified()
        else:
            self._rp.disallow_all = True
            self._rp.modified()

    def _parse(self, lines) -> None:
        groups: list[tuple[list[str], list[tuple[bool, str]], list[float]]] = []
        current = None
        for raw in lines:
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (p.strip() for p in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if current is not None and (current[1] or current[2]):
                    current = None
                if current is None:
                    current = ([], [], [])
                    groups.append(current)
                current[0].append(value.lower())
            elif key in ("allow", "disallow") and current is not None:
                if value:
                    current[1].append((key == "allow", value))
            elif key == "crawl-delay" and current is not None:
                try:
                    current[2].append(float(value))
                except ValueError:
                    pass
        token = BOT_TOKEN.lower()
        mine = [g for g in groups if any(a == token or a.split("/")[0] == token for a in g[0])]
        chosen = mine or [g for g in groups if "*" in g[0]]
        for g in chosen:
            self.rules.extend(g[1])
            if g[2]:
                self.crawl_delay = max(g[2])

    @staticmethod
    def _match_len(pattern: str, path: str) -> int:
        """Length of `pattern` if it matches the start of `path` (with * and $), else -1."""
        anchored = pattern.endswith("$")
        body = pattern[:-1] if anchored else pattern
        rx = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
        if re.match(rx + ("$" if anchored else ""), path, re.S):
            return len(pattern)
        return -1

    def _rfc_allowed(self, path: str) -> bool:
        best_len, allowed = -1, True
        for allow, pattern in self.rules:
            n = self._match_len(pattern, path)
            if n > best_len or (n == best_len and n >= 0 and allow):
                if n >= 0:
                    best_len, allowed = n, allow
        return allowed

    def allowed(self, url: str) -> bool:
        if self.disallow_all:
            return False
        if self.allow_all:
            return True
        parts = urlsplit(url)
        path = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
        if path in ("/robots.txt",):
            return True
        return self._rp.can_fetch(BOT_TOKEN, url) and self._rfc_allowed(path)


# --------------------------------------------------------------------------- the fetcher

class Fetcher:
    def __init__(self, base_url: str, *, transport=None, limiter: HostLimiter | None = None,
                 budget: Budget | None = None, cache=None, max_bytes: int = MAX_BYTES):
        self.ua = user_agent(base_url)
        self.transport = transport or UrllibTransport()
        self.limiter = limiter or HostLimiter()
        self.budget = budget or Budget()
        self.cache = cache            # object with get(url) -> (etag, last_modified) | None and put(url, etag, lm)
        self.max_bytes = max_bytes
        self._robots: dict[str, Robots] = {}
        self.requests: list[str] = []  # every URL actually requested, in order (reports and tests)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _origin(url: str) -> str:
        p = urlsplit(url)
        return urlunsplit((p.scheme, p.netloc.lower(), "", "", ""))

    def _headers(self, extra: dict | None = None) -> dict:
        h = {"User-Agent": self.ua, "Accept": ACCEPT, "Accept-Encoding": "gzip", "Accept-Language": "ro,en;q=0.8"}
        h.update(extra or {})
        return h

    def _send(self, url: str, headers: dict, max_bytes: int):
        host = (urlsplit(url).hostname or "").lower()
        self.limiter.wait(host)
        self.requests.append(url)
        return self.transport(url, headers, max_bytes)

    # ------------------------------------------------------------------ robots
    def robots(self, url: str) -> Robots:
        origin = self._origin(url)
        if origin in self._robots:
            return self._robots[origin]
        robots_url = origin + "/robots.txt"
        rob: Robots
        try:
            target = robots_url
            for _ in range(MAX_REDIRECTS + 1):
                status, headers, body = self._send(target, self._headers({"Accept": "text/plain"}), ROBOTS_MAX_BYTES)
                if status in (301, 302, 303, 307, 308):
                    nxt = clean_url(headers.get("location", ""), target)
                    if not nxt or urlsplit(nxt).path != "/robots.txt":
                        rob = Robots(None, disallow_all=True)  # a redirect away from robots.txt: assume "no"
                        break
                    target = nxt
                    continue
                if 200 <= status < 300:
                    body = self._decode_body(body, headers, ROBOTS_MAX_BYTES, target)
                    rob = Robots(body.decode("utf-8", "replace"))
                elif status in (401, 403):
                    rob = Robots(None, disallow_all=True)
                elif 400 <= status < 500:
                    rob = Robots(None, allow_all=True)
                else:  # 5xx: unreachable, assume complete disallow
                    rob = Robots(None, disallow_all=True)
                break
            else:
                rob = Robots(None, disallow_all=True)
        except FetchError as e:
            if e.code == "private_address":
                raise
            rob = Robots(None, disallow_all=True)
        if rob.crawl_delay:
            if rob.crawl_delay > MAX_CRAWL_DELAY:
                rob.disallow_all = True
            else:
                self.limiter.set_delay((urlsplit(url).hostname or "").lower(), rob.crawl_delay)
        self._robots[origin] = rob
        return rob

    def allowed(self, url: str) -> bool:
        return self.robots(url).allowed(url)

    # ------------------------------------------------------------------ pages
    def _decode_body(self, body: bytes, headers: dict, max_bytes: int, url: str) -> bytes:
        enc = (headers.get("content-encoding") or "").strip().lower()
        if enc in ("", "identity"):
            return body
        if enc in ("gzip", "x-gzip"):
            d = zlib.decompressobj(16 + zlib.MAX_WBITS)
            try:
                out = d.decompress(body, max_bytes + 1)
            except zlib.error:
                raise FetchError("network", url, "bad gzip") from None
            if len(out) > max_bytes or d.unconsumed_tail:
                raise FetchError("too_large", url)
            return out
        raise FetchError("unsupported_type", url, f"content-encoding {enc}")

    def fetch(self, url: str, *, conditional: bool = True) -> Response:
        clean = clean_url(url)
        if not clean:
            raise FetchError("bad_url", str(url)[:200])
        url = clean
        for _hop in range(MAX_REDIRECTS + 1):
            if LOGIN_HINTS.search(urlsplit(url).path or ""):
                raise FetchError("needs_login", url)
            if not self.allowed(url):
                raise FetchError("robots_disallow", url)
            self.budget.take(url)
            extra = {}
            cached = self.cache.get(url) if (conditional and self.cache is not None) else None
            if cached:
                etag, lm = cached
                if etag:
                    extra["If-None-Match"] = etag
                if lm:
                    extra["If-Modified-Since"] = lm
            status, headers, body = self._send(url, self._headers(extra), self.max_bytes)
            if status in (301, 302, 303, 307, 308):
                nxt = clean_url(headers.get("location", ""), url)
                if not nxt:
                    raise FetchError("http_%d" % status, url, "bad location")
                url = nxt
                continue
            return self._finish(url, status, headers, body)
        raise FetchError("too_many_redirects", url)

    def _finish(self, url: str, status: int, headers: dict, body: bytes) -> Response:
        if status == 304:
            return Response(url, 304, b"", headers, not_modified=True)
        if status in (401, 407):
            raise FetchError("needs_login", url)
        if status == 402:
            raise FetchError("paywall", url)
        if status in (403, 429, 503):
            raise FetchError("blocked", url, str(status))
        if not 200 <= status < 300:
            raise FetchError("http_%d" % status, url)
        body = self._decode_body(body, headers, self.max_bytes, url)
        resp = Response(url, status, body, headers)
        ctype = resp.content_type
        if ctype and ctype not in PARSEABLE:
            raise FetchError("unsupported_type", url, ctype[:60])
        head = body[:30000].decode("utf-8", "replace").lower()
        if any(m in head for m in CHALLENGE_MARKERS):
            raise FetchError("antibot", url)
        if self.cache is not None and (headers.get("etag") or headers.get("last-modified")):
            self.cache.put(url, (headers.get("etag") or "")[:200] or None, (headers.get("last-modified") or "")[:100] or None)
        return resp
