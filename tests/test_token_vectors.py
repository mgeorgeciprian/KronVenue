"""Generates known token vectors with kronvenue/tokens.py for checking the JavaScript verifier
(kronvenue/web/scan/token.js) later. The test asserts tests/token_vectors.json is up to date.

Regenerate with:  KRONVENUE_UPDATE_VECTORS=1 python -m unittest tests.test_token_vectors
(or run this file directly).
"""
import base64
import json
import os
import unittest
import uuid
from pathlib import Path

from kronvenue import tokens

VECTORS_PATH = Path(__file__).with_name("token_vectors.json")
MASTER = b"test-master-secret-do-not-use-in-prod"
EVENT_ID = "evt-vectors-001"
OTHER_EVENT_ID = "evt-vectors-002"
VERSION = 1
TICKET_IDS = [
    "00000000-0000-4000-8000-000000000001",
    "3f2b8c1e-5a9d-4e7f-b6a0-12c4d5e6f708",
    "ffffffff-ffff-4fff-bfff-ffffffffffff",
]


def _flip(token: str, index: int) -> str:
    repl = "A" if token[index] != "A" else "B"
    return token[:index] + repl + token[index + 1:]


def build_vectors() -> dict:
    key = tokens.event_key(MASTER, EVENT_ID, VERSION)
    other_key = tokens.event_key(MASTER, OTHER_EVENT_ID, VERSION)
    cases = []

    def add(name, token):
        result = tokens.verify(key, token)
        cases.append({"name": name, "token": token, "expected_ticket_id": str(result) if result else None})

    for i, tid in enumerate(TICKET_IDS):
        add(f"valid_{i}", tokens.sign(key, uuid.UUID(tid)))
    good = tokens.sign(key, uuid.UUID(TICKET_IDS[1]))
    add("tampered_ticket_id", _flip(good, 0))
    add("tampered_mac", _flip(good, 30))
    add("wrong_event_key", tokens.sign(other_key, uuid.UUID(TICKET_IDS[0])))
    add("too_short", good[:42])
    add("too_long", good + "A")
    add("empty", "")
    add("bad_chars", "!" * 43)
    return {
        "event_id": EVENT_ID,
        "key_version": VERSION,
        "event_key_b64": base64.b64encode(key).decode(),
        "vectors": cases,
    }


def render(data: dict) -> str:
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


class TokenVectors(unittest.TestCase):
    def test_vectors_file_is_up_to_date(self):
        expected = render(build_vectors())
        if os.environ.get("KRONVENUE_UPDATE_VECTORS") == "1":
            VECTORS_PATH.write_text(expected, encoding="utf-8", newline="\n")
        self.assertTrue(VECTORS_PATH.exists(), "run with KRONVENUE_UPDATE_VECTORS=1 to create it")
        self.assertEqual(VECTORS_PATH.read_text(encoding="utf-8"), expected,
                         "token_vectors.json is stale; regenerate with KRONVENUE_UPDATE_VECTORS=1")

    def test_vectors_sanity(self):
        data = build_vectors()
        by_name = {v["name"]: v for v in data["vectors"]}
        for i, tid in enumerate(TICKET_IDS):
            self.assertEqual(by_name[f"valid_{i}"]["expected_ticket_id"], tid)
            self.assertEqual(len(by_name[f"valid_{i}"]["token"]), 43)
        for name in ("tampered_ticket_id", "tampered_mac", "wrong_event_key", "too_short", "too_long", "empty", "bad_chars"):
            self.assertIsNone(by_name[name]["expected_ticket_id"], name)


if __name__ == "__main__":
    os.environ["KRONVENUE_UPDATE_VECTORS"] = "1"
    unittest.main()
