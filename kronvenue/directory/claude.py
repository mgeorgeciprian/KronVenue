"""A tiny client for the Claude Messages API (raw HTTPS with urllib: the app is standard-library only).

Used for ONE optional thing: an original intro and a one-paragraph summary (Romanian and English) for a guide
article, written only from the event list we pass. It is off when ANTHROPIC_API_KEY is not set, and every result is
checked again by kronvenue.directory.articles (numbers, links, length) before it can reach a DRAFT, which an editor
still has to approve. Tests replace `transport`; they never reach the network.

Request shape (Claude API, version 2026-10-21):
  POST https://api.anthropic.com/v1/messages
  headers: x-api-key, anthropic-version: 2026-10-21, content-type: application/json,
           anthropic-beta: server-side-fallback-2026-07-01 (a declined request is retried by the API itself on a
           fallback model it picks, `fallbacks: "default"`)
  body: model claude-opus-5-5 (thinking is always on for it; depth via output_config.effort), max_tokens,
        system, messages, output_config.format = {"type": "json_schema", "schema": ...} (structured JSON output)
The response is read only when stop_reason is "end_turn" (a refusal or a cut-off answer is discarded).
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request

log = logging.getLogger("kronvenue.directory.claude")

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_RESPONSE = 1024 * 1024


def _urllib_transport(url: str, headers: dict, body: bytes, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(MAX_RESPONSE)
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read(4096)
        except OSError:
            return e.code, b""


class ClaudeClient:
    def __init__(self, api_key: str | None = None, *, env=None, model: str = MODEL, transport=None,
                 timeout: float = 120.0):
        env = os.environ if env is None else env
        self.api_key = (api_key if api_key is not None else env.get("ANTHROPIC_API_KEY", "")).strip()
        self.model = model
        self.transport = transport or _urllib_transport
        self.timeout = timeout
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def json_message(self, system: str, user: str, schema: dict, *, effort: str = "low",
                     max_tokens: int = 16000) -> dict | None:
        """One request with a JSON-schema answer. None when off, on any error, a refusal or a cut-off answer."""
        if not self.enabled:
            self.last_error = "no_key"
            return None
        body = {
            "model": self.model, "max_tokens": max_tokens, "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            "fallbacks": "default",
        }
        headers = {"content-type": "application/json", "x-api-key": self.api_key, "anthropic-version": API_VERSION,
                   "anthropic-beta": FALLBACK_BETA}
        try:
            status, raw = self.transport(API_URL, headers, json.dumps(body).encode("utf-8"), self.timeout)
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.last_error = f"network:{type(e).__name__}"
            log.warning("claude request failed: %s", self.last_error)  # never the key, never the prompt
            return None
        if status != 200:
            self.last_error = f"http_{status}"
            log.warning("claude request failed: %s", self.last_error)
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.last_error = "bad_json"
            return None
        if not isinstance(data, dict) or data.get("stop_reason") != "end_turn":
            self.last_error = f"stop_{data.get('stop_reason') if isinstance(data, dict) else 'invalid'}"
            return None
        text = "".join(b.get("text", "") for b in data.get("content") or []
                       if isinstance(b, dict) and b.get("type") == "text")
        try:
            out = json.loads(text)
        except ValueError:
            self.last_error = "bad_output"
            return None
        if not isinstance(out, dict):
            self.last_error = "bad_output"
            return None
        self.last_error = ""
        return out
