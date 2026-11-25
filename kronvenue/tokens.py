"""Signed values for ticket QR codes.

token = base64url( ticket_id[16 bytes] + HMAC-SHA256(event_key, ticket_id)[:16] ), 43 characters.
Each event has its own key, derived from a master secret that never leaves the server.
A scanner phone only receives the key of the event it is working, so a lost phone is cut
off by raising the event's key version.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import uuid

MAC_LEN = 16


def event_key(master: bytes, event_id: str, version: int) -> bytes:
    msg = f"kronvenue/event/{event_id}/{version}".encode()
    return hmac.new(master, msg, hashlib.sha256).digest()


def sign(key: bytes, ticket_id: uuid.UUID) -> str:
    mac = hmac.new(key, ticket_id.bytes, hashlib.sha256).digest()[:MAC_LEN]
    return base64.urlsafe_b64encode(ticket_id.bytes + mac).rstrip(b"=").decode()


def verify(key: bytes, token: str) -> uuid.UUID | None:
    """Return the ticket id if the token is genuine for this event key, else None.

    Never raises on bad input, and compares the signature in constant time.
    """
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (binascii.Error, ValueError):
        return None
    if len(raw) != 16 + MAC_LEN or len(token) != 43:
        return None
    ticket_bytes, mac = raw[:16], raw[16:]
    expected = hmac.new(key, ticket_bytes, hashlib.sha256).digest()[:MAC_LEN]
    if not hmac.compare_digest(mac, expected):
        return None
    return uuid.UUID(bytes=ticket_bytes)
