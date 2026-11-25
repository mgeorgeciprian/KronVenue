"""QA: every new error path must be translated (no generic fallback text, no raw identifiers)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import BUYER, ApiCase  # noqa: E402
from kronvenue import i18n  # noqa: E402


class NewMessages(ApiCase):
    def test_checkout_errors_have_their_own_translations(self):
        ev = self.event(self.venue(), price=0)
        self.checkout(ev, 10, "hog@example.ro", idem="free-key-0001")
        for lang, table in (("ro", i18n.RO), ("en", i18n.EN)):
            r = self.req("POST", f"/api/checkout?lang={lang}", body={
                "event_id": ev["id"], "email": "hog@example.ro", "qty": 1, "idempotency_key": "free-key-0002", **BUYER})
            self.assertEqual(r.status, 400)
            self.assertEqual(r.json()["message"], table["api.e_limit"], lang)
            self.assertNotEqual(table["api.e_limit"], table["api.bad_input"])
            r = self.req("POST", f"/api/checkout?lang={lang}", body={
                "event_id": ev["id"], "email": "someone-else@example.ro", "qty": 2, "idempotency_key": "free-key-0001",
                **BUYER})
            self.assertEqual(r.json()["message"], table["api.e_idem_reuse"], lang)

    def test_amount_mismatch_has_its_own_translation(self):
        import json
        ev = self.event(self.venue())
        oid = self.checkout(ev, 1).json()["order_id"]
        body = json.dumps({"psp_event_id": "e1", "order_id": oid, "psp_ref": "r1", "paid": True, "amount_bani": 5}).encode()
        sig = {"X-Fake-Signature": self.provider.sign(body), "Accept-Language": "en"}
        r = self.req("POST", "/api/webhooks/payments", raw=body, headers=sig)
        self.assertEqual(r.json()["message"], i18n.EN["api.e_amount"])


if __name__ == "__main__":
    unittest.main()
