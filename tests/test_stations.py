"""Stations: the bar and merch phones that redeem voucher QR codes. Login with a 6-digit code (stored as a keyed hash),
atomic redemption, the six results, the log, isolation between venues, the static page.

Every result is a separate case in a table; races are run with real threads."""
import os
import re
import sys
import threading
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bundle_support import BundleApiBase  # noqa: E402

from kronvenue import ext_stations, i18n  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BAR = {"label_ro": "Băutură gratuită", "label_en": "Free drink", "qty": 1, "station_kind": "bar"}
OTHER = {"label_ro": "Brățară", "label_en": "Wristband", "qty": 1, "station_kind": "other"}


class StationCase(BundleApiBase):
    def setUp(self):
        super().setUp()
        self.n_orders = 0

    # ------------------------------------------------------------------ helpers
    def other_vid(self):
        return self.req("GET", "/api/venues/me", headers=self.oh).json()["venue_id"]

    def make_station(self, kind="bar", name=None, h=None):
        r = self.req("POST", "/api/stations", headers=h or self.h, body={"name": name or f"Post {kind}", "kind": kind})
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def login(self, st, vid=None, **kw):
        r = self.req("POST", "/api/station/login", body={"venue_id": vid or self.vid, "code": st["code"]}, **kw)
        self.assertEqual(r.status, 200, r.text)
        return r.json()["session"]

    def session(self, kind="bar"):
        return self.login(self.make_station(kind))

    def redeem(self, session, token, **kw):
        r = self.req("POST", "/api/station/redeem", body={"token": token}, headers={"Authorization": f"Bearer {session}"}, **kw)
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def order(self, perks=(BAR, OTHER), qty=1):
        """A paid order with `qty` bundles: each has a T-shirt (merch voucher) and the perks. -> (order id, vouchers)"""
        self.n_orders += 1
        item = self.make_item(sizes=(("M", 50), ("S", 50)), price_bani=2000)
        b = self.make_bundle(item, perks=list(perks))
        o = self.pay(self.buy(self.std, self.lines_for(b, item, "M", qty), email=f"v{self.n_orders}@example.ro"))
        v = self.req("GET", f"/api/orders/{o['order_id']}/vouchers").json()["vouchers"]
        return o["order_id"], v

    @staticmethod
    def pick(vouchers, kind, station_kind=None):
        return [v for v in vouchers if v["kind"] == kind and (station_kind is None or v["station_kind"] == station_kind)]

    def at(self, year, month, day, hour, minute=0):
        self.clock.t = datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()


class Login(StationCase):
    def test_the_code_is_shown_once_and_only_a_keyed_hash_is_stored(self):
        st = self.make_station("bar", "Bar principal")
        self.assertRegex(st["code"], r"^[0-9]{6}$")
        self.assertEqual((st["kind"], st["name"], st["venue_id"]), ("bar", "Bar principal", self.vid))
        self.assertIn(f"/station/?venue={self.vid}", st["login_url"])
        listed = self.req("GET", "/api/stations", headers=self.h)
        self.assertNotIn(st["code"], listed.text.replace(st["id"], ""), "the list never shows a code")
        self.assertNotIn("code_hash", listed.text)
        self.assertEqual(set(listed.json()["stations"][0]), {"id", "name", "kind", "active", "created_at", "last_login_at", "redeemed"})
        c = self.engine._conn()
        row = c.execute("SELECT * FROM stations WHERE id = ?", (st["id"],)).fetchone()
        self.assertNotIn(st["code"], [str(x) for x in tuple(row)], "the code is not in any column")
        self.assertEqual(len(row["code_hash"]), 64)
        ext = self.app._stations_ext
        self.assertEqual(row["code_hash"], ext.code_hash(self.vid, st["code"]))
        self.assertNotEqual(ext.code_hash(self.vid, st["code"]), ext.code_hash(self.other_vid(), st["code"]), "keyed per venue")
        import hashlib
        self.assertNotEqual(row["code_hash"], hashlib.sha256(st["code"].encode()).hexdigest(), "not a bare hash")

    def test_login_answers(self):
        st = self.make_station("merch", "Masa merch")
        r = self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": st["code"]})
        j = r.json()
        self.assertEqual((r.status, j["station"], j["venue"]["id"]), (200, {"id": st["id"], "name": "Masa merch", "kind": "merch"}, self.vid))
        self.assertGreater(len(j["session"]), 30)
        self.assertGreater(j["expires_at"], "2030-03-10T23:00")
        me = self.req("GET", "/api/station/me", headers={"Authorization": f"Bearer {j['session']}"}).json()
        self.assertEqual((me["station"]["kind"], me["redeemed"], me["venue_id"]), ("merch", 0, self.vid))
        self.assertIsNotNone(self.req("GET", "/api/stations", headers=self.h).json()["stations"][0]["last_login_at"])

    def test_refusals_look_alike(self):
        st = self.make_station()
        wrong = f"{(int(st['code']) + 1) % 10 ** 6:06d}"
        cases = [{"venue_id": self.vid, "code": wrong}, {"venue_id": self.vid, "code": "12345"}, {"venue_id": self.vid, "code": "abcdef"},
                 {"venue_id": self.vid, "code": 123456}, {"venue_id": "nope", "code": st["code"]}, {"venue_id": self.other_vid(), "code": st["code"]},
                 {"venue_id": self.vid}, {"code": st["code"]}, {"venue_id": ["x"], "code": st["code"]}]
        for i, body in enumerate(cases):
            with self.subTest(body=str(body)[:50]):
                r = self.req("POST", "/api/station/login", body=body, ip=f"10.1.0.{i}")
                self.assertEqual((r.status, r.json()["error"]), (403, "forbidden"), r.text)
                self.assertEqual(r.json()["message"], i18n.RO["station.err_login"])

    def test_repeated_wrong_codes_lock_the_venue_for_a_while(self):
        st = self.make_station()
        wrong = f"{(int(st['code']) + 1) % 10 ** 6:06d}"
        for i in range(ext_stations.MAX_FAILURES):
            self.assertEqual(self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": wrong}, ip=f"10.2.0.{i}").status, 403)
        r = self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": st["code"]}, ip="10.2.9.9")
        self.assertEqual((r.status, r.json()["error"]), (429, "rate_limited"), "even the right code waits")
        self.assertIn("retry-after", r.headers)
        self.clock.t += ext_stations.FAIL_WINDOW_SECONDS + 1
        self.assertEqual(self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": st["code"]}, ip="10.2.9.9").status, 200)

    def test_an_open_session_survives_wrong_codes_of_others(self):
        st = self.make_station()
        s = self.login(st)
        for i in range(ext_stations.MAX_FAILURES):
            self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": "000000" if st["code"] != "000000" else "000001"}, ip=f"10.3.0.{i}")
        self.assertEqual(self.req("GET", "/api/station/me", headers={"Authorization": f"Bearer {s}"}).status, 200)

    def test_a_new_code_ends_the_old_one_and_its_sessions(self):
        st = self.make_station()
        s = self.login(st)
        r = self.req("POST", f"/api/stations/{st['id']}/code", headers=self.h, body={})
        new = r.json()["code"]
        self.assertRegex(new, r"^[0-9]{6}$")
        self.assertEqual(self.req("GET", "/api/station/me", headers={"Authorization": f"Bearer {s}"}).status, 401)
        self.assertEqual(self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": st["code"]}, ip="10.4.0.1").status,
                         403 if new != st["code"] else 200)
        self.assertEqual(self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": new}).status, 200)

    def test_revoking_ends_everything(self):
        st = self.make_station()
        s = self.login(st)
        self.assertEqual(self.req("DELETE", f"/api/stations/{st['id']}", headers=self.h).json()["active"], False)
        self.assertEqual(self.req("GET", "/api/station/me", headers={"Authorization": f"Bearer {s}"}).status, 401)
        self.assertEqual(self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": st["code"]}).status, 403)
        self.assertEqual(self.req("POST", f"/api/stations/{st['id']}/code", headers=self.h, body={}).status, 404)
        self.assertEqual(self.req("DELETE", f"/api/stations/{st['id']}", headers=self.h).status, 200, "repeating is harmless")
        self.assertFalse(self.req("GET", "/api/stations", headers=self.h).json()["stations"][0]["active"])

    def test_sessions_expire(self):
        s = self.session()
        self.clock.t += ext_stations.SESSION_SECONDS - 5
        self.assertEqual(self.req("GET", "/api/station/me", headers={"Authorization": f"Bearer {s}"}).status, 200)
        self.clock.t += 10
        self.assertEqual(self.req("GET", "/api/station/me", headers={"Authorization": f"Bearer {s}"}).status, 401)

    def test_logout_ends_the_session(self):
        s = self.session()
        self.assertEqual(self.req("POST", "/api/station/logout", headers={"Authorization": f"Bearer {s}"}, body={}).status, 200)
        self.assertEqual(self.req("GET", "/api/station/me", headers={"Authorization": f"Bearer {s}"}).status, 401)

    def test_staff_endpoints_need_a_session(self):
        for method, path in (("GET", "/api/station/me"), ("POST", "/api/station/redeem"), ("POST", "/api/station/logout")):
            self.assertEqual(self.req(method, path, body={"token": "x"}).status, 401, path)
            self.assertEqual(self.req(method, path, body={"token": "x"}, headers={"Authorization": "Bearer nope"}).status, 401, path)
        key_only = self.req("POST", "/api/station/redeem", body={"token": "x"}, headers=self.h)
        self.assertEqual(key_only.status, 401, "a venue key is not a station session")

    def test_the_limit_of_active_stations(self):
        for i in range(ext_stations.MAX_STATIONS):
            self.make_station("bar", f"Post {i}")
        r = self.req("POST", "/api/stations", headers=self.h, body={"name": "one more", "kind": "bar"})
        self.assertEqual((r.status, r.json()["error"]), (409, "bad_input"))
        self.req("DELETE", f"/api/stations/{self.req('GET', '/api/stations', headers=self.h).json()['stations'][0]['id']}", headers=self.h)
        self.assertEqual(self.req("POST", "/api/stations", headers=self.h, body={"name": "now it fits", "kind": "bar"}).status, 201)

    def test_validation(self):
        for body, field in (({"name": "", "kind": "bar"}, "name"), ({"name": "x" * 61, "kind": "bar"}, "name"), ({"name": 5, "kind": "bar"}, "name"),
                            ({"name": "ok", "kind": "kitchen"}, "kind"), ({"name": "ok"}, "kind")):
            r = self.req("POST", "/api/stations", headers=self.h, body=body)
            self.assertEqual((r.status, r.json()["field"]), (400, field), body)
        for kind in ("bar", "merch", "door-merch"):
            self.assertEqual(self.req("POST", "/api/stations", headers=self.h, body={"name": kind, "kind": kind}).status, 201)

    def test_another_venue_sees_none_of_it(self):
        st = self.make_station()
        for method, path in (("POST", f"/api/stations/{st['id']}/code"), ("DELETE", f"/api/stations/{st['id']}"),
                             ("GET", f"/api/stations/{st['id']}/log")):
            r = self.req(method, path, headers=self.oh, body={})
            self.assertEqual((r.status, r.json()["error"]), (404, "not_found"), path)
        self.assertEqual(self.req("GET", "/api/stations", headers=self.oh).json()["stations"], [])
        self.assertEqual(self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": st["code"]}).status, 200,
                         "untouched: the code still works")


class Redeem(StationCase):
    def test_the_result_for_every_station_and_voucher_kind(self):
        _, v = self.order(qty=2)
        bars, merch, other = self.pick(v, "perk", "bar"), self.pick(v, "merch"), self.pick(v, "perk", "other")
        self.assertEqual((len(bars), len(merch), len(other)), (2, 2, 2))
        sessions = {k: self.session(k) for k in ("bar", "merch", "door-merch")}
        table = [  # (station kind, voucher, expected result)
            ("merch", bars[0], "wrong_station"), ("door-merch", bars[0], "wrong_station"),
            ("bar", merch[0], "wrong_station"),
            ("bar", bars[0], "accepted"),
            ("door-merch", merch[0], "accepted"),            # a door merch table takes merch vouchers
            ("merch", merch[1], "accepted"),
            ("merch", other[0], "accepted"),                  # a perk for 'other' goes to any station
            ("bar", other[1], "accepted"),
            ("bar", bars[0], "already_redeemed"),             # the second time, from the same kind of station, later
        ]
        for kind, voucher, want in table:
            with self.subTest(f"{kind} <- {voucher['kind']}/{voucher['station_kind']}: {want}"):
                self.clock.t += 30                            # outside the repeat window
                j = self.redeem(sessions[kind], voucher["token"])
                self.assertEqual(j["result"], want, j)
                if want == "wrong_station":
                    self.assertNotIn("redeemed_at", j)

    def test_accepted_says_what_was_handed_over(self):
        _, v = self.order()
        s = self.session("bar")
        drink = self.pick(v, "perk", "bar")[0]
        r = self.req("POST", "/api/station/redeem", body={"token": drink["token"]}, headers={"Authorization": f"Bearer {s}", "Accept-Language": "en"})
        j = r.json()
        self.assertEqual((j["result"], j["repeat"], j["voucher"]["label"], j["voucher"]["kind"]), ("accepted", False, "Free drink", "perk"))
        self.assertEqual(j["redeemed_at"], "2030-03-10T12:00:00.000000Z")
        shirt = self.pick(v, "merch")[0]
        ms = self.session("merch")
        r = self.req("POST", "/api/station/redeem?lang=ro", body={"token": shirt["token"]}, headers={"Authorization": f"Bearer {ms}"})
        self.assertEqual(r.json()["voucher"]["label"], "Tricou (Mărime: M)")
        self.assertEqual(r.json()["voucher"]["variant_label"], "M")

    def test_the_same_station_scanning_again_within_seconds_is_a_repeat_not_a_duplicate(self):
        _, v = self.order()
        s = self.session("bar")
        token = self.pick(v, "perk", "bar")[0]["token"]
        first = self.redeem(s, token)
        self.clock.t += ext_stations.REPEAT_SECONDS - 1
        again = self.redeem(s, token)
        self.assertEqual((first["result"], first["repeat"], again["result"], again["repeat"]), ("accepted", False, "accepted", True))
        self.assertEqual(again["redeemed_at"], first["redeemed_at"], "nothing changed")
        self.assertEqual(self.req("GET", "/api/station/me", headers={"Authorization": f"Bearer {s}"}).json()["redeemed"], 1)
        self.clock.t += 5
        late = self.redeem(s, token)
        self.assertEqual(late["result"], "already_redeemed")
        self.assertEqual(late["redeemed_at"], first["redeemed_at"], "with the time of the first redemption")

    def test_another_station_never_gets_the_repeat_courtesy(self):
        _, v = self.order()
        token = self.pick(v, "perk", "bar")[0]["token"]
        self.assertEqual(self.redeem(self.session("bar"), token)["result"], "accepted")
        j = self.redeem(self.session("bar"), token)
        self.assertEqual(j["result"], "already_redeemed")

    def test_forged_in_every_way_and_nothing_is_revealed(self):
        oid, v = self.order()
        s = self.session("bar")
        ticket = self.req("GET", f"/api/orders/{oid}").json()["tickets"][0]["token"]
        real = self.pick(v, "perk", "bar")[0]["token"]
        mid = len(real) // 2
        flipped = real[:mid] + ("A" if real[mid] != "A" else "B") + real[mid + 1:]
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        spelled = real[:-1] + alphabet[alphabet.index(real[-1]) ^ 1]      # same bytes, other padding bits
        # a voucher of ANOTHER venue
        other_event = self._standard_event(self.other_key)
        item = self.make_item(h=self.oh)
        b = self.make_bundle(item, h=self.oh, perks=[BAR])
        o2 = self.pay(self.buy(other_event, self.lines_for(b, item), email="x@example.ro"))
        theirs = self.req("GET", f"/api/orders/{o2['order_id']}/vouchers").json()["vouchers"]
        theirs_bar = self.pick(theirs, "perk", "bar")[0]["token"]
        import base64
        self.assertEqual(base64.urlsafe_b64decode(real + "="), base64.urlsafe_b64decode(spelled + "="), "same bytes underneath")
        for name, token in (("a ticket token", ticket), ("a flipped character", flipped), ("the same bytes spelled another way", spelled),
                            ("another venue's voucher", theirs_bar),
                            ("43 characters of nothing", "A" * 43), ("a random token", uuid.uuid4().hex + "x" * 11),
                            ("too short", "abc"), ("not url-safe", "!" * 43)):
            with self.subTest(name):
                j = self.redeem(s, token)
                self.assertEqual(j, {"result": "forged"}, "no label, no time, no hint of what exists")
        self.assertEqual(self.redeem(s, f"  {real}  ")["result"], "accepted", "spaces around a typed code are ignored")
        # the other venue can still use its own
        self.assertEqual(self.redeem(self.login(self.make_station("bar", h=self.oh), self.other_vid()), theirs_bar)["result"], "accepted")

    def test_bad_requests(self):
        s = self.session()
        for body in ({}, {"token": None}, {"token": 5}, {"token": ""}, {"token": "x" * 129}, {"token": ["a"]}):
            r = self.req("POST", "/api/station/redeem", body=body, headers={"Authorization": f"Bearer {s}"})
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), body)
        r = self.req("POST", "/api/station/redeem", raw=b"not json", headers={"Authorization": f"Bearer {s}"}, ctype="application/json")
        self.assertEqual(r.status, 400)
        self.assertEqual(self.req("GET", "/api/station/redeem", headers={"Authorization": f"Bearer {s}"}).status, 405)

    def test_a_refund_voids_the_vouchers(self):
        oid, v = self.order()
        s = self.session("bar")
        self.engine.void_order(self.vid, oid)
        j = self.redeem(s, self.pick(v, "perk", "bar")[0]["token"])
        self.assertEqual(j["result"], "void")
        self.assertEqual(j["voucher"]["label"], "Băutură gratuită")

    def test_a_redeemed_voucher_stays_redeemed_after_a_refund(self):
        oid, v = self.order()
        s = self.session("bar")
        token = self.pick(v, "perk", "bar")[0]["token"]
        self.redeem(s, token)
        self.engine.void_order(self.vid, oid)
        self.clock.t += 60
        self.assertEqual(self.redeem(s, token)["result"], "already_redeemed")

    def test_event_over(self):
        _, v = self.order()
        token = self.pick(v, "perk", "bar")[0]["token"]
        token2 = self.pick(v, "perk", "other")[0]["token"]
        self.at(2030, 6, 2, 13, 0)                       # 17 hours after the start (20:00 UTC): still good
        s = self.session("bar")
        self.assertEqual(self.redeem(s, token)["result"], "accepted")
        self.at(2030, 6, 2, 14, 30)                      # 18.5 hours after the start
        s = self.session("bar")
        j = self.redeem(s, token2)
        self.assertEqual((j["result"], j["voucher"]["event"]), ("event_over", "Concert"))

    def test_void_beats_event_over_and_a_forged_code_is_logged_without_a_voucher(self):
        oid, v = self.order()
        self.engine.void_order(self.vid, oid)
        self.at(2030, 6, 5, 12)
        s = self.session("bar")
        self.assertEqual(self.redeem(s, self.pick(v, "perk", "bar")[0]["token"])["result"], "void")

    def test_a_voucher_never_opens_the_door_and_a_ticket_never_redeems_a_voucher(self):
        oid, v = self.order()
        code = self.req("POST", f"/api/events/{self.std['id']}/door-code", headers=self.h).json()["door_code"]
        login = self.req("POST", "/api/scanner/login", body={"event_id": self.std["id"], "door_code": code}).json()
        auth = {"Authorization": f"Bearer {login['session']}"}
        for voucher in v:
            r = self.req("POST", "/api/scanner/scan", headers=auth, body={"token": voucher["token"], "device_id": "d1",
                                                                          "scanned_at": "2030-03-10T12:00:00Z"})
            self.assertEqual(r.json()["result"], "forged", "the door scanner does not know vouchers")
        ticket = self.req("GET", f"/api/orders/{oid}").json()["tickets"][0]["token"]
        r = self.req("POST", "/api/scanner/scan", headers=auth, body={"token": ticket, "device_id": "d1", "scanned_at": "2030-03-10T12:00:00Z"})
        self.assertEqual(r.json()["result"], "accepted", "tickets still work")
        self.assertEqual(self.redeem(self.session("bar"), ticket), {"result": "forged"})

    def test_the_voucher_goes_to_the_station_log_and_the_counters(self):
        oid, v = self.order()
        bar, merch = self.make_station("bar", "Bar mare"), self.make_station("merch", "Merch")
        sb, sm = self.login(bar), self.login(merch)
        self.redeem(sb, self.pick(v, "perk", "bar")[0]["token"])
        self.clock.t += 60
        self.redeem(sb, self.pick(v, "perk", "bar")[0]["token"])                  # already_redeemed
        self.redeem(sb, self.pick(v, "merch")[0]["token"])                        # wrong_station
        self.redeem(sb, "A" * 43)                                                  # forged
        self.redeem(sm, self.pick(v, "merch")[0]["token"])
        log = self.req("GET", f"/api/stations/{bar['id']}/log", headers=self.h).json()
        self.assertEqual([e["result"] for e in log["log"]], ["forged", "wrong_station", "already_redeemed", "accepted"], "newest first")
        self.assertEqual([e["label"] for e in log["log"]], [None, "Tricou (Mărime: M)", "Băutură gratuită", "Băutură gratuită"])
        self.assertEqual(log["log"][-1]["at"], "2030-03-10T12:00:00.000000Z")
        self.assertEqual([e["result"] for e in self.req("GET", f"/api/stations/{merch['id']}/log?lang=en", headers=self.h).json()["log"]], ["accepted"])
        counts = {s["name"]: s["redeemed"] for s in self.req("GET", "/api/stations", headers=self.h).json()["stations"]}
        self.assertEqual(counts, {"Bar mare": 1, "Merch": 1})
        ov = self.req("GET", "/api/bundles/overview", headers=self.h).json()["events"][0]["vouchers"]
        self.assertEqual((ov["perk"], ov["merch"]), ({"total": 2, "redeemed": 1}, {"total": 1, "redeemed": 1}))

    def test_two_stations_racing_for_one_voucher_only_one_wins(self):
        _, v = self.order()
        token = self.pick(v, "perk", "bar")[0]["token"]
        sessions = [self.session("bar") for _ in range(12)]
        results, barrier = [], threading.Barrier(12)

        def worker(s):
            barrier.wait()
            try:
                results.append(self.redeem(s, token))
            finally:
                self.app._stations_ext.close()
                self.engine.close()

        threads = [threading.Thread(target=worker, args=(s,)) for s in sessions]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        kinds = sorted(r["result"] + ("+repeat" if r.get("repeat") else "") for r in results)
        self.assertEqual(kinds, ["accepted"] + ["already_redeemed"] * 11)

    def test_one_station_hammering_one_voucher_redeems_it_once(self):
        _, v = self.order()
        token = self.pick(v, "perk", "bar")[0]["token"]
        s = self.session("bar")
        results, barrier = [], threading.Barrier(10)

        def worker():
            barrier.wait()
            try:
                results.append(self.redeem(s, token))
            finally:
                self.app._stations_ext.close()
                self.engine.close()

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([r["repeat"] for r in results].count(False), 1, "exactly one real redemption")
        self.assertEqual({r["result"] for r in results}, {"accepted"})
        self.assertEqual(self.req("GET", "/api/station/me", headers={"Authorization": f"Bearer {s}"}).json()["redeemed"], 1)

    def test_a_session_cannot_hammer_the_server_for_ever(self):
        s = self.session("bar")
        limit = 240
        codes = [self.req("POST", "/api/station/redeem", body={"token": "A" * 43}, headers={"Authorization": f"Bearer {s}"}).status
                 for _ in range(limit + 3)]
        self.assertEqual(codes[:limit], [200] * limit)
        self.assertEqual(set(codes[limit:]), {429})


class StationPage(StationCase):
    def test_the_page_and_its_files(self):
        r = self.req("GET", "/station/")
        self.assertEqual(r.status, 200)
        t = r.text
        self.assertIn('<script src="station.js"></script>', t)
        self.assertEqual(t.count("<script"), 1, "no inline script")
        self.assertNotIn(' style="', t)
        self.assertIn("noindex", t)
        self.assertEqual(self.req("GET", "/station").status, 301)
        self.assertEqual(self.req("GET", "/station").headers["location"], "/station/")
        self.assertEqual(self.req("GET", "/station/index.html").status, 200)
        css = self.req("GET", "/station/station.css")
        self.assertEqual((css.status, css.headers["content-type"]), (200, "text/css; charset=utf-8"))
        js = self.req("GET", "/station/station.js")
        self.assertEqual((js.status, js.headers["content-type"]), (200, "text/javascript; charset=utf-8"))
        for bad in ("/station/../engine.py", "/station/..%2fengine.py", "/station/.hidden", "/station/nope.js", "/station/%2e%2e/api.py"):
            self.assertEqual(self.req("GET", bad).status, 404, bad)
        self.assertEqual(self.req("GET", "/station/sw.js").status, 404, "online only: no service worker, nothing cached")

    def test_the_camera_library_is_pinned_exactly_as_the_door_scanner_does_it(self):
        scan = (ROOT / "kronvenue" / "web" / "scan" / "scan.js").read_text(encoding="utf-8")
        mine = (ROOT / "kronvenue" / "web" / "station" / "station.js").read_text(encoding="utf-8")
        url = re.search(r"JSQR_URL = '([^']+)'", scan).group(1)
        self.assertEqual(re.search(r"JSQR_URL = '([^']+)'", mine).group(1), url)
        self.assertIn("jsQR/1.4.0/jsQR.min.js", url)
        for needle in ("BarcodeDetector", "qr_code", "crossOrigin = 'anonymous'", "facingMode: { ideal: 'environment' }", "inversionAttempts: 'dontInvert'"):
            self.assertIn(needle, mine, needle)
        html = (ROOT / "kronvenue" / "web" / "station" / "index.html").read_text(encoding="utf-8")
        scan_html = (ROOT / "kronvenue" / "web" / "scan" / "index.html").read_text(encoding="utf-8")
        for part in ("script-src 'self' https://cdnjs.cloudflare.com", "connect-src 'self' https://cdnjs.cloudflare.com", "style-src 'self'"):
            self.assertIn(part, html)
            self.assertIn(part, scan_html)
        r = self.req("GET", "/station/")
        self.assertIn("https://cdnjs.cloudflare.com/ajax/libs/jsQR/1.4.0/jsQR.min.js", r.headers["content-security-policy"])
        self.assertIn("camera=(self)", r.headers["permissions-policy"])

    def test_the_script_rules_and_both_languages(self):
        src = (ROOT / "kronvenue" / "web" / "station" / "station.js").read_text(encoding="utf-8")
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "setAttribute('style'",
                    "console.log", "localStorage.setItem('kv_station", "indexedDB"):
            self.assertNotIn(bad, src, bad)
        ro = re.search(r"\n    ro: \{(.*?)\n    \},\n    en: \{", src, re.S).group(1)
        en = re.search(r"\n    en: \{(.*?)\n    \},\n  \};", src, re.S).group(1)
        key = re.compile(r"(?:^\s+|, )([a-z_]+): ['\"]", re.M)
        self.assertEqual(set(key.findall(ro)), set(key.findall(en)), "same keys in Romanian and English")
        self.assertGreater(len(set(key.findall(ro))), 30)
        for word in ("accepted", "already_redeemed", "forged", "wrong_station", "void", "event_over"):
            self.assertIn(f" {word}: '", ro)
            self.assertIn(f" {word}: '", en)
        self.assertRegex(ro, r"doar cu internet")
        self.assertRegex(en, r"online only")
        html = (ROOT / "kronvenue" / "web" / "station" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-i18n="online_only"', html)
        for ident in ("screen-login", "screen-scan", "result", "manual-code", "video", "lang-btn"):
            self.assertIn(f'id="{ident}"', html)
        self.assertIn('role="alertdialog"', html)

    def test_the_stylesheet_has_the_three_result_colours_and_the_scanner_tokens(self):
        css = (ROOT / "kronvenue" / "web" / "station" / "station.css").read_text(encoding="utf-8")
        scan = (ROOT / "kronvenue" / "web" / "scan" / "scan.css").read_text(encoding="utf-8")
        for token in ("--ok: #00835a", "--bad: #c9243b", "--warn: #f2a100", "--accent: #ffb23e", "--on-accent: #2a1a05"):
            self.assertIn(token, css, token)
            self.assertIn(token, scan, token)
        for cls in (".result.accepted", ".result.duplicate", ".result.rejected"):
            self.assertIn(cls, css)
        self.assertIn("prefers-reduced-motion", css)
        self.assertNotIn("@import", css)

    def test_every_station_route_is_classified_for_the_api_docs(self):
        routes = {(m, rx.pattern) for m, rx, h in self.app.routes if getattr(h, "__module__", "") == "kronvenue.ext_stations"}
        self.assertGreaterEqual(len(routes), 10)
        self.assertIn(("POST", "/api/station/redeem"), routes)


if __name__ == "__main__":
    unittest.main()
