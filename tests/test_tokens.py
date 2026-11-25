import unittest
import uuid

from kronvenue import tokens


class Tokens(unittest.TestCase):
    master = b"master-secret"

    def test_round_trip(self):
        key = tokens.event_key(self.master, "event-1", 1)
        tid = uuid.uuid4()
        tok = tokens.sign(key, tid)
        self.assertEqual(len(tok), 43)
        self.assertEqual(tokens.verify(key, tok), tid)

    def test_wrong_event_or_rotated_key_is_rejected(self):
        key = tokens.event_key(self.master, "event-1", 1)
        tok = tokens.sign(key, uuid.uuid4())
        self.assertIsNone(tokens.verify(tokens.event_key(self.master, "event-2", 1), tok))
        self.assertIsNone(tokens.verify(tokens.event_key(self.master, "event-1", 2), tok))

    def test_tampering_is_rejected(self):
        key = tokens.event_key(self.master, "event-1", 1)
        tok = tokens.sign(key, uuid.uuid4())
        flipped = tok[:3] + ("B" if tok[3] == "A" else "A") + tok[4:]
        self.assertIsNone(tokens.verify(key, flipped))

    def test_garbage_never_raises(self):
        key = tokens.event_key(self.master, "event-1", 1)
        for bad in ["", "x", "!!!", "A" * 43, "A" * 44, "é" * 43]:
            self.assertIsNone(tokens.verify(key, bad))


if __name__ == "__main__":
    unittest.main()
