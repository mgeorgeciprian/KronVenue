"""Members (kronvenue/members.py, ext_members.py): the one-time code by e-mail (expiry, tries, a wrong card/e-mail pair looks the
same, the code and the token are only stored hashed, rate limits), the member price on at most the venue's cap of tickets,
points on paid orders and their reversal on a refund, the automatic tier upgrade, CSV import (checked first, all or nothing)
and a formula-safe export, and IDOR on every route (member data is personal data)."""
import os
import re
import sys
import unittest
from email import message_from_bytes
from email.policy import default as email_policy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_prices import CARD, PriceCase, card  # noqa: E402
from kronvenue import i18n, members  # noqa: E402


class MemberCase(PriceCase):
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600), "auth_fail": (1000, 600)}

    def setUp(self):
        super().setUp()
        self.ev, self.card = self.carded()          # Wednesday 20:00, 3D: adult 4400, student 3300, child 1500
        self.m = self.add("GOLD-0001", "ana@example.ro", "Ana Pop", "gold")

    def add(self, card_number, email, name="", tier=None, key=None):
        body = {"card_number": card_number, "email": email, "name": name}
        if tier:
            body["tier"] = tier
        r = self.req("POST", "/api/members", headers={"X-Venue-Key": key or self.key}, body=body)
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def start(self, card_number="GOLD-0001", email="ana@example.ro", ev=None, ip="10.0.0.9"):
        return self.req("POST", f"/api/public/events/{(ev or self.ev)['id']}/member/start",
                        body={"card_number": card_number, "email": email}, ip=ip)

    def outbox_code(self, cid):
        path = os.path.join(self.outbox, f"member-code-{cid}.eml")
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            msg = message_from_bytes(f.read(), policy=email_policy)
        return re.search(r"\b(\d{6})\b", msg.get_content()).group(1)

    def verify(self, cid, code, ev=None):
        return self.req("POST", f"/api/public/events/{(ev or self.ev)['id']}/member/verify",
                        body={"challenge_id": cid, "code": code})

    def token(self, card_number="GOLD-0001", email="ana@example.ro", ev=None):
        cid = self.start(card_number, email, ev).json()["challenge_id"]
        r = self.verify(cid, self.outbox_code(cid), ev)
        self.assertEqual(r.status, 200, r.text)
        return r.json()["member_token"]


class Otp(MemberCase):
    def test_the_code_flow_gives_the_member_price_on_at_most_the_cap(self):
        r = self.start()
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(set(r.json()), {"challenge_id", "expires_in", "sent_to"})
        self.assertEqual((r.json()["expires_in"], r.json()["sent_to"]), (600, "a***@example.ro"))
        code = self.outbox_code(r.json()["challenge_id"])
        self.assertRegex(code, r"^\d{6}$")
        v = self.verify(r.json()["challenge_id"], code)
        self.assertEqual(v.status, 200, v.text)
        self.assertEqual((v.json()["tier"], v.json()["max_tickets"], v.json()["left"]), ("gold", 2, 2))
        tok = v.json()["member_token"]
        q = self.req("POST", f"/api/public/events/{self.ev['id']}/price-quote",
                     body={"categories": ["child", "adult", "student"], "member_token": tok}).json()
        # gold = 15% off; the cap (2) goes to the tickets where it saves the most: adult (660) and student (495), not child (225)
        self.assertEqual([(t["category"], t["price_bani"], t["member"]) for t in q["tickets"]],
                         [("child", 1500, False), ("adult", 3740, True), ("student", 2805, True)])
        self.assertEqual(q["member"], {"tier": "gold", "applied": 2, "left": 2})
        order = self.pay(self.buy(self.ev, ["adult", "adult", "adult"], member_token=tok))
        self.assertEqual(order["subtotal_bani"], 3740 * 2 + 4400)
        self.assertEqual(sum(1 for i in order["ticket_prices"] if i["member_tier"] == "gold"), 2)
        # the cap is per member and event: a second order gets no member price
        again = self.pay(self.buy(self.ev, ["adult"], member_token=tok, email="ana2@example.ro"))
        self.assertEqual(again["subtotal_bani"], 4400)
        self.assertEqual(self.req("GET", f"/api/members/{self.m['id']}", headers=self.h).json()["points"], 118 + 44)

    def test_the_code_expires_after_ten_minutes(self):
        cid = self.start().json()["challenge_id"]
        code = self.outbox_code(cid)
        self.clock.t += 601
        r = self.verify(cid, code)
        self.assertEqual((r.status, r.json()["error"]), (400, "code_expired"))

    def test_five_wrong_tries_end_the_code(self):
        cid = self.start().json()["challenge_id"]
        code = self.outbox_code(cid)
        wrong = "000000" if code != "000000" else "111111"
        lefts = [self.verify(cid, wrong).json().get("left") for _ in range(4)]
        self.assertEqual(lefts, [4, 3, 2, 1])
        r = self.verify(cid, wrong)
        self.assertEqual((r.status, r.json()["error"]), (400, "code_attempts"))
        r = self.verify(cid, code)
        self.assertEqual((r.status, r.json()["error"]), (400, "code_attempts"), "the right code is too late now")
        self.assertEqual(self.verify(cid, "12ab56").json()["error"], "bad_input")

    def test_a_used_code_cannot_be_used_again(self):
        cid = self.start().json()["challenge_id"]
        code = self.outbox_code(cid)
        self.assertEqual(self.verify(cid, code).status, 200)
        self.assertEqual(self.verify(cid, code).json()["error"], "code_expired")

    def test_a_wrong_card_email_pair_looks_the_same_and_never_verifies(self):
        for card_number, email in (("GOLD-0001", "eve@example.ro"), ("NOPE-0001", "ana@example.ro")):
            r = self.start(card_number, email)
            self.assertEqual(r.status, 200, r.text)
            self.assertEqual(set(r.json()), {"challenge_id", "expires_in", "sent_to"})
            cid = r.json()["challenge_id"]
            self.assertIsNone(self.outbox_code(cid), "no e-mail for a pair that does not match")
            for guess in ("000000", "123456"):
                self.assertEqual(self.verify(cid, guess).json()["error"], "code_wrong")
        self.assertEqual(self.start("x", "ana@example.ro").status, 400)        # a malformed card number is a plain 400

    def test_code_and_token_are_stored_only_as_hashes(self):
        cid = self.start().json()["challenge_id"]
        code = self.outbox_code(cid)
        tok = self.verify(cid, code).json()["member_token"]
        c = self.app._members_ext.conn()
        dump = " ".join(str(v) for r in c.execute("SELECT * FROM member_challenges").fetchall() for v in tuple(r))
        self.assertNotIn(code, dump.replace(cid, ""))
        self.assertNotIn(tok, dump)
        src = open(members.__file__, encoding="utf-8").read()
        self.assertIn("hmac.compare_digest(row[\"code_hash\"]", src, "constant-time compare")

    def test_starts_are_rate_limited_per_card(self):
        codes = [self.start(ip=f"10.1.0.{i}").status for i in range(6)]
        self.assertEqual(codes, [200] * 5 + [429])
        self.assertEqual(self.start("GOLD-0002", "x@example.ro", ip="10.1.0.99").status, 200, "another card is not blocked")

    def test_a_token_works_only_at_its_own_venue(self):
        tok = self.token()
        other = self.venue()
        ev2 = self.new_event(key=other, title="Elsewhere")
        c2 = self.new_card(key=other)
        self.assign(ev2, c2, key=other)
        r = self.buy(ev2, ["adult"], member_token=tok)
        self.assertEqual((r.status, r.json()["error"]), (400, "member_token"))
        r = self.req("POST", f"/api/public/events/{ev2['id']}/price-quote", body={"categories": ["adult"], "member_token": tok})
        self.assertEqual((r.status, r.json()["error"]), (400, "member_token"))
        cid = self.start().json()["challenge_id"]                         # a challenge of venue A, tried on venue B's event
        self.assertEqual(self.verify(cid, self.outbox_code(cid), ev2).json()["error"], "code_wrong")

    def test_a_deactivated_member_gets_no_code_and_loses_the_token(self):
        tok = self.token()
        self.assertEqual(self.req("PATCH", f"/api/members/{self.m['id']}", headers=self.h, body={"active": False}).status, 200)
        r = self.req("POST", f"/api/public/events/{self.ev['id']}/price-quote", body={"categories": ["adult"], "member_token": tok})
        self.assertEqual(r.json()["error"], "member_token")
        cid = self.start().json()["challenge_id"]
        self.assertIsNone(self.outbox_code(cid))

    def test_bundles_never_get_member_prices(self):
        tok = self.token()
        r = self.buy(self.ev, None, member_token=tok, lines=[{"kind": "bundle", "bundle_id": "x", "qty": 1}])
        self.assertEqual((r.status, r.json()["message"]), (400, i18n.RO["price.err_bundle_mix"]))


class Rules(MemberCase):
    def test_tier_price_per_category_and_null_means_no_member_price(self):
        prog = self.req("GET", "/api/members/program", headers=self.h).json()
        gold = next(t for t in prog["tiers"] if t["key"] == "gold")
        gold["categories"] = {"student": {"mode": "price", "value": 2000}, "child": None,
                              "adult": {"mode": "price", "value": 9999}}            # dearer than the category: ignored
        r = self.req("PUT", "/api/members/program", headers=self.h, body={"tiers": prog["tiers"], "max_member_tickets": 3})
        self.assertEqual(r.status, 200, r.text)
        tok = self.token()
        q = self.req("POST", f"/api/public/events/{self.ev['id']}/price-quote",
                     body={"categories": ["student", "child", "adult"], "member_token": tok}).json()
        self.assertEqual([t["price_bani"] for t in q["tickets"]], [2000, 1500, 4400])
        self.assertEqual(q["member"]["applied"], 1)

    def test_points_on_paid_orders_and_back_on_a_refund(self):
        tok = self.token()
        o = self.pay(self.buy(self.ev, ["adult"], member_token=tok))           # 3740 bani -> 37 points
        m = self.req("GET", f"/api/members/{self.m['id']}", headers=self.h).json()
        self.assertEqual(m["points"], 37)
        self.assertEqual([h["kind"] for h in m["history"]], ["earn"])
        vid = self.engine.get_event(self.ev["id"])["venue_id"]
        self.engine.void_order(vid, o["id"])
        self.engine.void_order(vid, o["id"])                                   # a second refund changes nothing
        m = self.req("GET", f"/api/members/{self.m['id']}", headers=self.h).json()
        self.assertEqual((m["points"], sorted(h["kind"] for h in m["history"])), (0, ["earn", "reverse"]))
        pending = self.buy(self.ev, ["adult"], member_token=tok, email="p@example.ro").json()
        self.engine.cancel_order(pending["order_id"])                          # never paid: never any points
        self.assertEqual(self.req("GET", f"/api/members/{self.m['id']}", headers=self.h).json()["points"], 0)

    def test_automatic_upgrade_by_points_never_down(self):
        self.req("PUT", "/api/members/program", headers=self.h, body={"upgrade_by": "points", "points_per_ron": 10})
        b = self.add("BRZ-0001", "bob@example.ro", "Bob")                       # the first tier by default
        self.assertEqual(b["tier"], "bronze")
        tok = self.token("BRZ-0001", "bob@example.ro")
        self.pay(self.buy(self.ev, ["adult"], member_token=tok, email="b1@example.ro"))   # 4180 bani (5%) -> 418 points
        self.assertEqual(self.req("GET", f"/api/members/{b['id']}", headers=self.h).json()["tier"], "bronze")
        o = self.pay(self.buy(self.ev, ["adult"], member_token=tok, email="b2@example.ro"))
        m = self.req("GET", f"/api/members/{b['id']}", headers=self.h).json()
        self.assertEqual((m["points"], m["tier"]), (836, "silver"))            # 500 points in 12 months -> silver
        self.engine.void_order(self.engine.get_event(self.ev["id"])["venue_id"], o["id"])
        m = self.req("GET", f"/api/members/{b['id']}", headers=self.h).json()
        self.assertEqual((m["points"], m["tier"]), (418, "silver"), "a refund takes the points back, never the tier")

    def test_programme_is_checked(self):
        for body, field in (({"max_member_tickets": 0}, "max_member_tickets"), ({"points_per_ron": 101}, "points_per_ron"),
                            ({"upgrade_by": "magic"}, "upgrade_by"), ({"tiers": []}, "tiers"),
                            ({"tiers": [{"key": "a"}, {"key": "a"}]}, "tiers[1].key"),
                            ({"tiers": [{"key": "a", "default": {"mode": "percent", "value": 20000}}]}, "tiers[0].default.value"),
                            ({"nope": 1}, "nope")):
            with self.subTest(field=field):
                r = self.req("PUT", "/api/members/program", headers=self.h, body=body)
                self.assertEqual((r.status, r.json().get("field")), (400, field), r.text)
        names = {"tiers": [{"key": "fan", "name_ro": "Fan", "name_en": "Fan"}, {"key": "vip", "name_ro": "VIP"}]}
        r = self.req("PUT", "/api/members/program", headers=self.h, body=names)
        self.assertEqual([t["key"] for t in r.json()["tiers"]], ["fan", "vip"], "names and order are the venue's")
        self.assertEqual(r.json()["tiers"][1]["name_en"], "VIP")


class List(MemberCase):
    def test_add_edit_search_and_duplicates(self):
        self.assertEqual(self.req("POST", "/api/members", headers=self.h,
                                  body={"card_number": "GOLD_0001", "email": "x@example.ro"}).status, 400, "bad format")
        spaced = self.req("POST", "/api/members", headers=self.h, body={"card_number": "slv 0009", "email": "s@example.ro"})
        self.assertEqual(spaced.json()["card_number"], "SLV0009", "spaces go, letters are upper case")
        r = self.req("POST", "/api/members", headers=self.h, body={"card_number": "GOLD-0001", "email": "z@example.ro"})
        self.assertEqual((r.status, r.json()["message"]), (409, i18n.RO["price.mem_err_card_taken"]))
        for body, field in (({"card_number": "AB", "email": "a@example.ro"}, "card_number"),
                            ({"card_number": "ABCD1", "email": "nope"}, "email"),
                            ({"card_number": "ABCD1", "email": "a@example.ro", "tier": "diamond"}, "tier")):
            r = self.req("POST", "/api/members", headers=self.h, body=body)
            self.assertEqual((r.status, r.json()["field"]), (400, field))
        self.add("SLV-0002", "bianca@example.ro", "Bianca", "silver")
        found = self.req("GET", "/api/members?q=bianca", headers=self.h).json()
        self.assertEqual([m["card_number"] for m in found["members"]], ["SLV-0002"])
        self.assertEqual(self.req("GET", "/api/members?tier=gold", headers=self.h).json()["count"], 1)
        r = self.req("PATCH", f"/api/members/{self.m['id']}", headers=self.h, body={"tier": "platinum", "name": "Ana P."})
        self.assertEqual((r.json()["tier"], r.json()["name"], r.json()["tier_name_en"]), ("platinum", "Ana P.", "Platinum"))
        self.assertEqual(self.req("GET", "/api/members?q=%25", headers=self.h).json()["count"], 0, "LIKE wildcards are text")

    def test_csv_import_is_checked_first_and_all_or_nothing(self):
        bad = "card_number,email,name,tier\nNEW-0001,new@example.ro,Nou,silver\nBAD,bad,x,gold\nNEW-0001,dup@example.ro,,\n"
        r = self.req("POST", "/api/members/import", headers=self.h, body={"csv": bad})
        self.assertEqual(r.status, 400)
        errs = r.json()["errors"]
        self.assertEqual([(e["line"], e["field"]) for e in errs], [(3, "card_number"), (4, "card_number")])
        self.assertEqual(self.req("GET", "/api/members", headers=self.h).json()["count"], 1, "nothing was written")
        good = ("﻿card_number;email;name;tier\n"
                "NEW-0001;new@example.ro;Nou;silver\n"
                "GOLD-0001;ana.new@example.ro;Ana;gold\n"
                "NEW-0002;two@example.ro;;\n")
        dry = self.req("POST", "/api/members/import", headers=self.h, body={"csv": good, "dry_run": True}).json()
        self.assertEqual((dry["ok"], dry["would_add"], dry["would_update"], dry["added"]), (True, 2, 1, 0))
        self.assertEqual(self.req("GET", "/api/members", headers=self.h).json()["count"], 1)
        done = self.req("POST", "/api/members/import", headers=self.h, body={"csv": good}).json()
        self.assertEqual((done["added"], done["updated"]), (2, 1))
        rows = {m["card_number"]: m for m in self.req("GET", "/api/members", headers=self.h).json()["members"]}
        self.assertEqual((rows["GOLD-0001"]["email"], rows["NEW-0002"]["tier"]), ("ana.new@example.ro", "bronze"))
        for text in ("", "email\nx@example.ro\n", "card_number,email,evil\nA-001,a@example.ro,1\n"):
            self.assertEqual(self.req("POST", "/api/members/import", headers=self.h, body={"csv": text}).status, 400)

    def test_csv_export_neutralises_formulas(self):
        for card_number, name in (("F-0001", "=HYPERLINK(\"http://evil\")"), ("F-0002", "+cmd|' /C calc'!A0"),
                                  ("F-0003", "@SUM(1)"), ("F-0004", "-2+3")):
            self.add(card_number, f"{card_number.lower()}@example.ro", name)
        r = self.req("GET", "/api/members/export.csv", headers=self.h)
        self.assertEqual(r.status, 200)
        self.assertIn("text/csv", r.headers["content-type"])
        self.assertIn("attachment;", r.headers["content-disposition"])
        self.assertEqual(r.headers["cache-control"], "no-store")
        text = r.body.decode("utf-8-sig")
        self.assertTrue(text.startswith("card_number,email,name,tier,points,active,created_at"))
        for cell in ("'=HYPERLINK", "'+cmd", "'@SUM", "'-2+3"):
            self.assertIn(cell, text)
        self.assertNotRegex(text, r"(^|,)\s*[=+@-][A-Za-z(]", "no cell starts a formula")
        self.assertEqual(members.neutralise("\tx"), "'\tx")
        self.assertEqual(members.neutralise("Ana"), "Ana")

    def test_idor_member_data_is_the_venues_alone(self):
        other = self.venue()
        oh = {"X-Venue-Key": other}
        theirs = self.add("OTH-0001", "o@example.ro", key=other)
        for method, path, body in (("GET", f"/api/members/{self.m['id']}", None),
                                   ("PATCH", f"/api/members/{self.m['id']}", {"tier": "bronze"}),
                                   ("PATCH", f"/api/members/{self.m['id']}", {"active": False})):
            r = self.req(method, path, headers=oh, body=body)
            self.assertEqual(r.status, 404, r.text)
        self.assertEqual(self.req("GET", f"/api/members/{self.m['id']}", headers=self.h).json()["tier"], "gold")
        self.assertEqual([m["id"] for m in self.req("GET", "/api/members", headers=oh).json()["members"]], [theirs["id"]])
        self.assertEqual([m["id"] for m in self.req("GET", "/api/members?q=ana", headers=oh).json()["members"]], [])
        self.assertNotIn("ana@example.ro", self.req("GET", "/api/members/export.csv", headers=oh).body.decode("utf-8"))
        self.req("PUT", "/api/members/program", headers=oh, body={"max_member_tickets": 5})
        self.assertEqual(self.req("GET", "/api/members/program", headers=self.h).json()["max_member_tickets"], 2)
        imp = self.req("POST", "/api/members/import", headers=oh, body={"csv": "card_number,email\nGOLD-0001,evil@example.ro\n"})
        self.assertEqual(imp.json()["added"], 1, "the same card number at another venue is another member")
        self.assertEqual(self.req("GET", f"/api/members/{self.m['id']}", headers=self.h).json()["email"], "ana@example.ro")
        for method, path in (("GET", "/api/members"), ("POST", "/api/members"), ("GET", "/api/members/program"),
                             ("PUT", "/api/members/program"), ("POST", "/api/members/import"),
                             ("GET", "/api/members/export.csv"), ("GET", f"/api/members/{self.m['id']}"),
                             ("PATCH", f"/api/members/{self.m['id']}")):
            with self.subTest(anonymous=path):
                self.assertEqual(self.req(method, path, body={} if method in ("POST", "PUT", "PATCH") else None).status, 401)

    def test_member_box_shows_only_with_an_active_programme(self):
        pub = self.req("GET", f"/api/public/events/{self.ev['id']}/prices?lang=en").json()
        self.assertEqual(pub["members"], {"name": "Club", "max_tickets": 2})
        self.req("PUT", "/api/members/program", headers=self.h, body={"enabled": False})
        self.assertIsNone(self.req("GET", f"/api/public/events/{self.ev['id']}/prices").json()["members"])
        self.assertEqual(self.start().status, 409)

    def test_pages_and_scripts(self):
        for lang in ("ro", "en"):
            page = self.req("GET", f"/members?lang={lang}").text
            self.assertIn("/static/members.js", page)
            self.assertIn(i18n.tr(lang, "price.mem_page_h"), page)
        js = open(os.path.join(os.path.dirname(members.__file__), "web", "static", "members.js"), encoding="utf-8").read()
        self.assertIn("'X-Venue-Key'", js, "the export goes with the key, never in a URL")
        self.assertNotIn("innerHTML", js)


if __name__ == "__main__":
    unittest.main()
