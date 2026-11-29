"""Payment provider interface (provider-neutral) and the fake provider used in test mode.

Real providers (Netopia, PayU, Stripe...) implement PaymentProvider later. The API layer only
knows this interface. Nothing here talks to the network and no secret is hard-coded.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from abc import ABC, abstractmethod


class PaymentError(Exception):
    """Raised for a bad signature or an unreadable webhook. `code` is a short machine word."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class PaymentProvider(ABC):
    """Contract every payment provider must follow.

    create_checkout(order) -> {"redirect_url": str} or {"instructions": str} (plus optional extras)
        `order` is the engine order dict (order_id, total_bani, ...). Called only for total > 0.
    verify_signature(headers, body) -> bool
        `headers` is a dict with lower-case names, `body` the raw bytes. Must be constant-time.
    parse_webhook(headers, body) -> {"psp_event_id", "order_id", "psp_ref", "paid": bool, "amount_bani": int | None}
        Must call verify_signature first and raise PaymentError("bad_signature") when it fails.
        `amount_bani` is the amount the provider says it collected, in bani (RON). A real provider MUST fill it
        (and reject any other currency with PaymentError("bad_payload")): the engine refuses to mark an order
        paid when it differs from the order total. None means "the provider did not say" and skips the check.
    """

    name = "base"

    @abstractmethod
    def create_checkout(self, order: dict) -> dict: ...

    @abstractmethod
    def verify_signature(self, headers: dict, body: bytes) -> bool: ...

    @abstractmethod
    def parse_webhook(self, headers: dict, body: bytes) -> dict: ...

    def refund(self, order: dict) -> dict:
        """Give the buyer the whole order total back (KronVenue's policy: ticket price AND processing fee; the
        platform's fee goes back to the venue too). `order` is the engine order dict. Returns
        {"refund_ref": str, "status": "succeeded" | "pending"}; raises PaymentError when the provider refuses.
        Must be safe to call again for the same order (one refund at the provider, whatever the retries)."""
        raise PaymentError("not_supported", "this payment provider cannot refund")

    def refund_payment(self, order: dict, psp_ref: str, key: str) -> dict:
        """Give back ONE payment of an order (`psp_ref`): a second payment on an order that was already paid. Same answer
        as `refund`; idempotent per `key`. The order and its tickets are not the provider's business here."""
        raise PaymentError("not_supported", "this payment provider cannot refund")


class FakeProvider(PaymentProvider):
    """Test-mode provider. Webhooks are signed with HMAC-SHA256 in header `x-fake-signature`.

    The secret comes from the constructor or the KRONVENUE_FAKE_WEBHOOK_SECRET environment
    variable. With neither, a random per-process secret is used (webhooks then cannot be forged
    from outside, and in-process tests use `sign`).
    """

    name = "fake"
    HEADER = "x-fake-signature"

    def __init__(self, secret: bytes | str | None = None):
        if secret is None:
            secret = os.environ.get("KRONVENUE_FAKE_WEBHOOK_SECRET") or secrets.token_hex(32)
        self._secret = secret.encode() if isinstance(secret, str) else bytes(secret)

    def create_checkout(self, order: dict) -> dict:
        oid = str(order.get("order_id") or order.get("id"))
        return {
            "provider": self.name,
            "instructions": "Test mode: no real payment. Use the test button to mark this order as paid.",
            "test_complete_path": f"/api/test-payments/{oid}/complete",
        }

    def refund(self, order: dict) -> dict:
        """Test mode: no money moved, so the refund is immediate. The reference is stable, like a real idempotent one."""
        oid = str(order.get("order_id") or order.get("id"))
        return {"refund_ref": f"fake-refund-{oid}", "status": "succeeded"}

    def refund_payment(self, order: dict, psp_ref: str, key: str) -> dict:
        return {"refund_ref": f"fake-refund-{key}", "status": "succeeded"}

    def sign(self, body: bytes) -> str:
        return hmac.new(self._secret, body, hashlib.sha256).hexdigest()

    def verify_signature(self, headers: dict, body: bytes) -> bool:
        given = str((headers or {}).get(self.HEADER, ""))
        return bool(given) and hmac.compare_digest(given.encode(), self.sign(body).encode())

    def parse_webhook(self, headers: dict, body: bytes) -> dict:
        if not self.verify_signature(headers, body):
            raise PaymentError("bad_signature", "invalid webhook signature")
        try:
            data = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise PaymentError("bad_payload", "webhook body is not valid JSON") from None
        if not isinstance(data, dict):
            raise PaymentError("bad_payload", "webhook body must be an object")
        out = {}
        for key in ("psp_event_id", "order_id", "psp_ref"):
            v = data.get(key)
            if not isinstance(v, str) or not v or len(v) > 200:
                raise PaymentError("bad_payload", f"{key} is required")
            out[key] = v
        out["paid"] = data.get("paid") is True
        amount = data.get("amount_bani")
        if amount is not None and (isinstance(amount, bool) or not isinstance(amount, int) or not 0 <= amount <= 2_000_000_000):
            raise PaymentError("bad_payload", "amount_bani must be a non-negative integer")
        currency = data.get("currency")
        if currency is not None and currency != "RON":
            raise PaymentError("bad_payload", "only RON payments are accepted")
        out["amount_bani"] = amount
        return out


# --------------------------------------------------------------------------- payout format

_IBAN_RE = re.compile(r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$")


def valid_iban(value) -> bool:
    """IBAN-like format check: shape plus ISO 13616 mod-97 checksum."""
    if not isinstance(value, str):
        return False
    s = re.sub(r"\s+", "", value).upper()
    if not _IBAN_RE.match(s):
        return False
    rearranged = s[4:] + s[:4]
    digits = "".join(str(int(ch, 36)) for ch in rearranged)
    return int(digits) % 97 == 1
