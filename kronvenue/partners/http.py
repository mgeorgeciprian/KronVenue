"""The HTTP client of the partner adapters (urllib, standard library only).

- https only; redirects are never followed (a key header must never travel to another host).
- A socket timeout per request and a per-provider request rate (minimum interval between two requests).
- Retries (at most `retries`) on 429, 500, 502, 503, 504 and network errors, with exponential backoff; a
  `Retry-After` header (seconds or an HTTP date) wins, and an adapter may read its own reset header (`retry_hint`).
  A wait longer than `max_wait` is not slept: the call fails with `rate_limited` and the next cron run tries again.
- The body is capped (`max_bytes`, also after gzip) and must be JSON (an object or a list).
- Nothing here logs or raises a URL query, a header or a body: errors carry a stable code and the path only, so an
  API key (a header, or Ticketmaster's `apikey` query parameter) can never reach a log line.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
import zlib
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit

log = logging.getLogger("kronvenue.partners")

TIMEOUT = 20.0
MAX_BYTES = 4 * 1024 * 1024
RETRIES = 3
BACKOFF = 2.0           # seconds: 2, 4, 8 ...
MAX_WAIT = 120.0        # never sleep longer than this for one retry
RETRY_STATUS = (429, 500, 502, 503, 504)


class PartnerError(Exception):
    """A failed partner call. `code`: disabled, config, http_<status>, rate_limited, too_large, bad_json,
    bad_response, network, bad_url. `path` is the URL path only (never the query: it may hold a key)."""

    def __init__(self, code: str, path: str = "", status: int | None = None):
        super().__init__(f"{code} {path}".strip())
        self.code, self.path, self.status = code, path, status


def safe_path(url: str) -> str:
    return (urlsplit(url).path or "/")[:200]


def parse_retry_after(value, now: float) -> float | None:
    """Seconds to wait from a Retry-After header: delta-seconds or an HTTP date. None when absent or unreadable."""
    if value is None:
        return None
    v = str(value).strip()
    if not v:
        return None
    if v.isdigit():
        return float(int(v))
    try:
        when = parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - now)


class RateGate:
    """At most one request every `interval` seconds, plus a pause the server asked for (`block`)."""

    def __init__(self, per_second: float, clock=time.monotonic, sleep=time.sleep):
        self.interval = 1.0 / per_second if per_second > 0 else 0.0
        self.clock, self.sleep = clock, sleep
        self._next = 0.0

    def wait(self) -> float:
        now = self.clock()
        slept = 0.0
        if self._next > now:
            slept = self._next - now
            self.sleep(slept)
        self._next = max(self.clock(), self._next) + self.interval
        return slept

    def block(self, seconds: float) -> None:
        self._next = max(self._next, self.clock() + max(0.0, seconds))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - urllib hook
        return None


class UrllibTransport:
    """transport(method, url, headers, body, timeout, max_bytes) -> (status, {lower-case header: value}, bytes).
    No cookies, no redirects followed, the body read in chunks up to `max_bytes`."""

    def __init__(self):
        self.opener = urllib.request.build_opener(_NoRedirect)
        self.opener.addheaders = []

    def __call__(self, method: str, url: str, headers: dict, body: bytes | None, timeout: float, max_bytes: int):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            resp = self.opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            try:
                data = e.read(min(max_bytes, 65536))
            except OSError:
                data = b""
            return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, data
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise PartnerError("network", safe_path(url)) from None
        with resp:
            chunks, size = [], 0
            while True:
                try:
                    chunk = resp.read(65536)
                except OSError:
                    raise PartnerError("network", safe_path(url)) from None
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise PartnerError("too_large", safe_path(url))
                chunks.append(chunk)
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, b"".join(chunks)


class HttpClient:
    """One per provider. `retry_hint(status, headers) -> seconds | None` lets an adapter read its own reset header;
    `after(headers)` lets it react to rate headers on every answer (for example RateLimit-Remaining: 0)."""

    def __init__(self, provider: str, *, transport=None, per_second: float = 1.0, timeout: float = TIMEOUT,
                 max_bytes: int = MAX_BYTES, retries: int = RETRIES, backoff: float = BACKOFF,
                 max_wait: float = MAX_WAIT, clock=time.monotonic, wall=time.time, sleep=time.sleep,
                 retry_hint=None, after=None):
        self.provider = provider
        self.transport = transport or UrllibTransport()
        self.gate = RateGate(per_second, clock=clock, sleep=sleep)
        self.timeout, self.max_bytes, self.retries = timeout, max_bytes, retries
        self.backoff, self.max_wait = backoff, max_wait
        self.wall, self.sleep = wall, sleep
        self.retry_hint, self.after = retry_hint, after
        self.calls = 0          # requests actually sent (reports and tests)

    def _decode(self, body: bytes, headers: dict, path: str) -> bytes:
        enc = (headers.get("content-encoding") or "").strip().lower()
        if enc in ("", "identity"):
            return body
        if enc in ("gzip", "x-gzip"):
            d = zlib.decompressobj(16 + zlib.MAX_WBITS)
            try:
                out = d.decompress(body, self.max_bytes + 1)
            except zlib.error:
                raise PartnerError("bad_response", path) from None
            if len(out) > self.max_bytes or d.unconsumed_tail:
                raise PartnerError("too_large", path)
            return out
        raise PartnerError("bad_response", path)

    def _wait_for(self, attempt: int, status: int | None, headers: dict) -> float:
        hint = parse_retry_after(headers.get("retry-after"), self.wall())
        if hint is None and self.retry_hint is not None and status is not None:
            try:
                hint = self.retry_hint(status, headers)
            except (TypeError, ValueError):
                hint = None
        return hint if hint is not None else self.backoff * (2 ** attempt)

    def request(self, method: str, url: str, *, params: dict | None = None, headers: dict | None = None,
                json_body=None):
        """The decoded JSON (dict or list) of a 2xx answer, or PartnerError."""
        if urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
            raise PartnerError("bad_url", safe_path(url))
        full = url + ("?" + urlencode(params, doseq=True) if params else "")
        path = safe_path(url)
        hdrs = {"Accept-Encoding": "gzip", **(headers or {})}
        body = None
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        attempt = 0
        while True:
            self.gate.wait()
            self.calls += 1
            try:
                status, rh, raw = self.transport(method, full, hdrs, body, self.timeout, self.max_bytes)
            except PartnerError as e:
                if e.code != "network" or attempt >= self.retries:
                    raise
                status, rh, raw = None, {}, b""
            rh = {str(k).lower(): v for k, v in (rh or {}).items()}
            if status is not None and self.after is not None:
                self.after(rh)
            if status is not None and 200 <= status < 300:
                if len(raw) > self.max_bytes:
                    raise PartnerError("too_large", path)
                data = self._decode(raw, rh, path)
                ctype = (rh.get("content-type") or "").split(";")[0].strip().lower()
                if ctype and ctype != "application/json" and not ctype.endswith("+json"):
                    raise PartnerError("bad_json", path, status)
                try:
                    parsed = json.loads(data.decode("utf-8"))
                except (ValueError, UnicodeDecodeError, RecursionError):
                    raise PartnerError("bad_json", path, status) from None
                if not isinstance(parsed, (dict, list)):
                    raise PartnerError("bad_json", path, status)
                return parsed
            if status is not None and status not in RETRY_STATUS:
                raise PartnerError(f"http_{status}", path, status)
            if attempt >= self.retries:
                raise PartnerError("rate_limited" if status == 429 else (f"http_{status}" if status else "network"),
                                   path, status)
            wait = self._wait_for(attempt, status, rh)
            if wait > self.max_wait:
                raise PartnerError("rate_limited" if status == 429 else f"http_{status}", path, status)
            log.warning("%s %s %s: retry %d in %.0f s", self.provider, method, path, attempt + 1, wait)
            self.gate.block(wait)
            attempt += 1
