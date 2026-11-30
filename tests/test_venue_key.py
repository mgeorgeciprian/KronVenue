"""Replacing a venue's API key (Engine.rotate_venue_key, POST /api/venues/me/api-key, the Dashboard's Access key box,
scripts/admin.py new-venue-key for a lost key): the old key stops working at once and everywhere, the new one is shown
once and only hashed, the change is recorded (who, when; never a key), it is confirmed and rate limited, and another
venue is never touched."""
import importlib.util
import io
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase  # noqa: E402
from kronvenue import db  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _admin():
    spec = importlib.util.spec_from_file_location("kv_admin_script", os.path.join(ROOT, "scripts", "admin.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


admin_script = _admin()


class KeyCase(ApiCase):
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600), "key_change": (5, 3600)}

    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.vid = self.req("GET", "/api/venues/me", headers={"X-Venue-Key": self.key}).json()["venue_id"]

    def me(self, key):
        return self.req("GET", "/api/venues/me", headers={"X-Venue-Key": key}).status

    def replace(self, key, body=None):
        return self.req("POST", "/api/venues/me/api-key", headers={"X-Venue-Key": key},
                        body={"confirm": True} if body is None else body)

    def changes(self):
        c = db.connect(self.engine.db_path)
        try:
            return [dict(r) for r in c.execute("SELECT * FROM venue_key_changes ORDER BY id")]
        finally:
            c.close()


class FromTheDashboard(KeyCase):
    def test_the_old_key_stops_at_once_and_the_new_one_works(self):
        other = self.venue()
        r = self.replace(self.key)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.headers.get("cache-control"), "no-store")
        d = r.json()
        self.assertEqual(set(d), {"venue_id", "api_key", "changed_at"})
        self.assertEqual(d["venue_id"], self.vid)
        self.assertRegex(d["api_key"], r"^kv_[A-Za-z0-9_-]{43}$")
        self.assertNotEqual(d["api_key"], self.key)
        self.assertEqual(self.me(self.key), 401, "the old key no longer opens anything")
        self.assertEqual(self.me(d["api_key"]), 200)
        self.assertEqual(self.me(other), 200, "another venue's key is untouched")
        self.assertEqual([(x["venue_id"], x["changed_by"]) for x in self.changes()], [(self.vid, "venue")])
        c = db.connect(self.engine.db_path)
        try:
            dump = " ".join(str(v) for r in c.execute("SELECT * FROM venues") for v in tuple(r))
        finally:
            c.close()
        self.assertNotIn(d["api_key"], dump, "only a hash is stored")

    def test_it_must_be_confirmed_and_needs_the_current_key(self):
        self.assertEqual(self.replace("kv_wrong").status, 401)
        self.assertEqual(self.req("POST", "/api/venues/me/api-key", body={"confirm": True}).status, 401)
        for body in ({}, {"confirm": "yes"}, {"confirm": 1}, {"confirm": False}):
            r = self.replace(self.key, body)
            self.assertEqual((r.status, r.json().get("field")), (400, "confirm"), body)
        self.assertEqual(self.me(self.key), 200, "nothing changed")
        self.assertEqual(self.changes(), [])

    def test_at_most_five_new_keys_an_hour(self):
        key = self.key
        for _ in range(5):
            r = self.replace(key)
            self.assertEqual(r.status, 200, r.text)
            key = r.json()["api_key"]
        r = self.replace(key)
        self.assertEqual(r.status, 429)
        self.assertEqual(self.me(key), 200, "a refused change keeps the key")

    def test_the_dashboard_has_the_box_and_the_script_is_text_only(self):
        page = self.req("GET", "/dashboard").text
        for i in ("key-box", "kb-ack", "kb-btn", "kb-new", "kb-val", "kb-copy", "kb-msg"):
            self.assertIn(f'id="{i}"', page)
        self.assertIn('src="/static/keydash.js"', page)
        with open(os.path.join(ROOT, "kronvenue", "web", "static", "keydash.js"), encoding="utf-8") as f:
            js = f.read()
        for bad in ("innerHTML", "confirm(", "eval(", "localStorage"):
            self.assertNotIn(bad, js)
        for i in re.findall(r"\$\('([a-z-]+)'\)", js):
            self.assertIn(f'id="{i}"', page, i)
        self.assertIn("KV.store.set(KV.KEY", js, "this tab goes on with the new key")


class ByTheOperator(KeyCase):
    def cli(self, *argv):
        out = io.StringIO()
        code = admin_script.main(["--db", self.engine.db_path, *argv], out=out)
        return code, out.getvalue()

    def test_a_lost_key_is_replaced_only_when_confirmed(self):
        code, text = self.cli("new-venue-key", self.vid)
        self.assertEqual(code, 2, text)
        self.assertIn("Nothing changed", text)
        self.assertEqual(self.me(self.key), 200)
        code, text = self.cli("new-venue-key", "qa-owner1@example.ro", "--yes")      # by the owner's e-mail too
        self.assertEqual(code, 0, text)
        new = re.search(r"\bkv_[A-Za-z0-9_-]{43}\b", text).group(0)
        self.assertEqual(self.me(self.key), 401)
        self.assertEqual(self.me(new), 200)
        self.assertEqual([x["changed_by"] for x in self.changes()], ["admin"])
        self.assertEqual(self.cli("new-venue-key", "nobody@example.ro", "--yes")[0], 1)


if __name__ == "__main__":
    unittest.main()
