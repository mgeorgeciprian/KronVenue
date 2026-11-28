"""Hall designer and the seat on the door scanner.

Part 1 (this top part): the seat appears on the scanner screen. Online results (`/api/scanner/scan`, `/sync`) carry
`seat` and `seat_info` {id, row, number, type}; the manifest carries a compact ticket -> seat label list so the
scanner shows the seat offline too; general admission stays exactly as it was.
Part 2: the hall designer page, the layout preview, per-seat overrides, capacity and free-trial warnings, texts.
"""
import json
import os
import re
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pricing_support import legacy_prices  # noqa: E402
from qa_support import ApiCase, BUYER, EngineCase, MASTER, STARTS  # noqa: E402
from test_pos import PosCase  # noqa: E402
from kronvenue import ext_hall, ext_seating as es  # noqa: E402,F401  (importing ext_hall registers the hall.* texts)
from kronvenue import i18n, pricing  # noqa: E402
from kronvenue.api import RateLimiter  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "kronvenue" / "web"
STATIC = WEB / "static"
SCAN = WEB / "scan"
SEAT_KEYS = {"id", "row", "number", "type"}


def room(kind="screening_room", **params):
    return es.generate_layout(kind, params)


# =============================================================================== the seat on the door scanner
class ScannerSeatEngine(EngineCase):
    """Screening room A..F x 8 seats: row F is VIP, A1 and A8 are wheelchair spaces. Free seats, so tickets exist at once."""

    def setUp(self):
        super().setUp()
        self.vid = self.venue()
        ev = self.eng.create_event(self.vid, "Film", STARTS, 10, 0)
        self.eng.set_seat_layout(ev["id"], room())
        self.ev = self.eng.publish_event(ev["id"])
        self.n_orders = 0

    def book(self, seats, ev=None):
        ev = ev or self.ev
        self.n_orders += 1
        o = self.eng.reserve(ev["id"], f"seat{self.n_orders}@example.ro", len(seats), f"scan-seat-key-{self.n_orders:04d}",
                             seats=seats)
        self.assertEqual(o["status"], "paid", "free seats are confirmed at once")
        return o

    def scan(self, token, at="2030-06-01T19:00:00Z", dev="d1", ev=None):
        return self.eng.scan((ev or self.ev)["id"], token, dev, at)

    def test_every_scan_answer_for_a_seated_ticket_names_the_place(self):
        o = self.book(["C6"])
        tok = o["tickets"][0]["token"]
        info = {"id": "C6", "row": "C", "number": 6, "type": "standard"}
        first = self.scan(tok)
        self.assertEqual((first["result"], first["seat"], first["seat_info"]), ("accepted", "C6", info))
        again = self.scan(tok, "2030-06-01T19:05:00Z", dev="d2")
        self.assertEqual((again["result"], again["seat"], again["seat_info"]), ("duplicate", "C6", info))
        self.assertEqual(again["first_scanned_at"], first["first_scanned_at"], "the amber screen shows the first scan time")
        resent = self.scan(tok)   # the same scan sent twice: same answer, still with the seat
        self.assertEqual(resent["seat_info"], info)

    def test_vip_and_wheelchair_seats_say_so(self):
        o = self.book(["F4", "A1"])
        got = {}
        for t in o["tickets"]:
            r = self.scan(t["token"])
            got[r["seat"]] = r["seat_info"]["type"]
        self.assertEqual(got, {"F4": "vip", "A1": "wheelchair"})

    def test_a_voided_ticket_still_shows_its_seat_and_a_forged_or_foreign_one_shows_none(self):
        o = self.book(["B2"])
        self.eng.void_order(self.vid, o["id"])
        r = self.scan(o["tickets"][0]["token"])
        self.assertEqual((r["result"], r["seat"], r["seat_info"]["row"], r["seat_info"]["number"]), ("void", "B2", "B", 2))
        forged = self.scan("x" * 43)
        self.assertEqual(set(forged), {"result", "ticket_id", "first_scanned_at"})
        other = self.eng.create_event(self.vid, "Other", STARTS, 10, 0)
        self.eng.set_seat_layout(other["id"], room())
        other = self.eng.publish_event(other["id"])
        good = self.book(["D3"])["tickets"][0]["token"]
        wrong = self.scan(good, ev=other)
        self.assertEqual(wrong["result"], "wrong_event")
        self.assertNotIn("seat", wrong)
        self.assertNotIn("seat_info", wrong)

    def test_sync_results_carry_the_seat_and_general_admission_results_do_not(self):
        o = self.book(["C1", "F8"])
        ga = self.event(self.vid, 20, price=0)
        gt = self.eng.reserve(ga["id"], "ga@example.ro", 1, "ga-scan-key-0001")["tickets"][0]
        out = self.eng.sync_scans(self.ev["id"], "dev-9", [{"token": t["token"], "scanned_at": "2030-06-01T19:00:00Z"}
                                                           for t in o["tickets"]])
        self.assertEqual([(r["result"], r["seat"], r["seat_info"]["type"]) for r in out],
                         [("accepted", "C1", "standard"), ("accepted", "F8", "vip")])
        for r in out:
            self.assertEqual(set(r), {"token", "result", "seat", "seat_info"})
            self.assertEqual(set(r["seat_info"]), SEAT_KEYS)
        plain = self.eng.sync_scans(ga["id"], "dev-9", [{"token": gt["token"], "scanned_at": "2030-06-01T19:00:00Z"}])
        self.assertEqual(set(plain[0]), {"token", "result"})
        forged = self.eng.sync_scans(self.ev["id"], "dev-9", [{"token": "y" * 43, "scanned_at": "2030-06-01T19:00:00Z"}])
        self.assertEqual(set(forged[0]), {"token", "result"})
        ga_scan = self.eng.scan(ga["id"], gt["token"], "dev-9", "2030-06-01T19:01:00Z")
        self.assertEqual(set(ga_scan), {"result", "ticket_id", "first_scanned_at"})

    def test_the_manifest_lists_each_seat_label_and_the_special_seats_only(self):
        o = self.book(["C6", "F4", "A8"])
        m = self.eng.scanner_manifest(self.ev["id"])
        by_seat = {t["seat"]["id"]: t["id"] for t in o["tickets"]}
        self.assertEqual(m["seats"], {by_seat["C6"]: "C6", by_seat["F4"]: "F4", by_seat["A8"]: "A8"})
        self.assertEqual(m["seat_types"], {by_seat["F4"]: "vip", by_seat["A8"]: "wheelchair"},
                         "standard seats are not listed: the payload stays small")
        dump = json.dumps(m)
        for secret in ("@example.ro", "seat1@", "buyer_email", "buyer_name", "buyer_phone"):
            self.assertNotIn(secret, dump, "the manifest holds seat labels only, never buyer data")

    def test_a_standard_only_room_has_no_seat_types_and_a_general_admission_event_has_no_seat_keys(self):
        v = self.venue()
        ev = self.eng.create_event(v, "Plain room", STARTS, 10, 0)
        self.eng.set_seat_layout(ev["id"], room("straight", rows=2, seats_first_row=4, vip_rows=0, wheelchair=0))
        ev = self.eng.publish_event(ev["id"])
        o = self.eng.reserve(ev["id"], "p@example.ro", 1, "plain-room-key-1", seats=["A2"])
        m = self.eng.scanner_manifest(ev["id"])
        self.assertEqual(m["seats"], {o["tickets"][0]["id"]: "A2"})
        self.assertNotIn("seat_types", m)
        ga = self.event(self.vid, 20, price=0)
        self.eng.reserve(ga["id"], "ga@example.ro", 1, "ga-manifest-key-1")
        gm = self.eng.scanner_manifest(ga["id"])
        self.assertNotIn("seats", gm)
        self.assertNotIn("seat_types", gm)

    def test_the_manifest_of_a_1500_seat_hall_stays_compact(self):
        v = self.venue(capacity=5000)
        for _ in range(2):      # use up the free-trial slots: a room of more than 100 seats cannot be a trial event
            self.event(v, 10)
        big = self.eng.create_event(v, "Arena", STARTS, 10, 0)
        lay = room("straight", rows=30, seats_first_row=50, aisles=2, vip_rows=3, wheelchair=4)
        self.assertEqual(len(lay["seats"]), 1500)
        self.eng.set_seat_layout(big["id"], lay)
        big = self.eng.publish_event(big["id"])
        self.assertEqual(big["capacity"], 1500)
        ids = [s["id"] for s in lay["seats"]]
        for i in range(0, 1500, 10):
            self.eng.reserve(big["id"], f"arena{i}@example.ro", 10, f"arena-key-{i:05d}", seats=ids[i:i + 10])
        m = self.eng.scanner_manifest(big["id"])
        self.assertEqual((len(m["ticket_ids"]), len(m["seats"])), (1500, 1500))
        self.assertEqual(len(m["seat_types"]), 4 + 3 * 50)
        wire = lambda x: len(json.dumps(x, separators=(",", ":")).encode())   # what json_response sends
        seat_bytes = wire({"seats": m["seats"], "seat_types": m["seat_types"]})
        self.assertLess(seat_bytes / 1500, 60, "about 50 bytes per seat: a ticket id and a short label")
        self.assertLess(wire(m), 180_000, "the whole manifest of a 1,500 seat hall")
        self.assertLess(seat_bytes, wire(m) * 0.6)
        self.assertGreater(seat_bytes, 1500 * 38, "sanity: every ticket really has its label")


class ScannerSeatApi(ApiCase):
    def seated(self, key, **layout):
        h = {"X-Venue-Key": key}
        ev = self.event(key, capacity=10, price=0, publish=False)
        r = self.req("POST", f"/api/events/{ev['id']}/layout", headers=h, body={"kind": "screening_room", **layout})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h).status, 200)
        return ev

    def buy(self, ev, seats, n=[0]):
        n[0] += 1
        body = {"event_id": ev["id"], "email": f"hall{n[0]}@example.ro", "qty": len(seats), "seats": seats,
                "idempotency_key": f"hall-scan-key-{n[0]:04d}", **BUYER}
        r = self.req("POST", "/api/checkout", body=body)
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def login(self, key, ev):
        code = self.req("POST", f"/api/events/{ev['id']}/door-code", headers={"X-Venue-Key": key}).json()["door_code"]
        sess = self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": code}).json()["session"]
        return {"Authorization": "Bearer " + sess}

    def test_scan_sync_and_manifest_over_http(self):
        key = self.venue()
        ev = self.seated(key)
        order = self.buy(ev, ["B7", "F2"])
        toks = {t["seat"]["id"]: t for t in order["tickets"]}
        auth = self.login(key, ev)
        r = self.req("POST", "/api/scanner/scan", headers=auth, body={
            "token": toks["B7"]["token"], "device_id": "p1", "scanned_at": "2030-03-10T12:00:00Z"}).json()
        self.assertEqual((r["result"], r["seat"], r["seat_info"]),
                         ("accepted", "B7", {"id": "B7", "row": "B", "number": 7, "type": "standard"}))
        s = self.req("POST", "/api/scanner/sync", headers=auth, body={"device_id": "p2", "scans": [
            {"token": toks["B7"]["token"], "scanned_at": "2030-03-10T12:01:00Z"},
            {"token": toks["F2"]["token"], "scanned_at": "2030-03-10T12:02:00Z"}]}).json()["results"]
        self.assertEqual([(x["result"], x["seat"], x["seat_info"]["type"]) for x in s],
                         [("duplicate", "B7", "standard"), ("accepted", "F2", "vip")])
        m = self.req("GET", "/api/scanner/manifest", headers=auth).json()
        self.assertEqual(m["seats"], {toks["B7"]["id"]: "B7", toks["F2"]["id"]: "F2"})
        self.assertEqual(m["seat_types"], {toks["F2"]["id"]: "vip"})

    def test_general_admission_answers_are_unchanged_over_http(self):
        key = self.venue()
        ev = self.event(key, price=0)
        order = self.checkout(ev, 1).json()
        tok = order["tickets"][0]["token"]
        auth = self.login(key, ev)
        r = self.req("POST", "/api/scanner/scan", headers=auth, body={
            "token": tok, "device_id": "p1", "scanned_at": "2030-03-10T12:00:00Z"}).json()
        self.assertEqual(set(r), {"result", "ticket_id", "first_scanned_at"})
        s = self.req("POST", "/api/scanner/sync", headers=auth, body={"device_id": "p2", "scans": [
            {"token": tok, "scanned_at": "2030-03-10T12:01:00Z"}]}).json()["results"]
        self.assertEqual(set(s[0]), {"token", "result"})
        m = self.req("GET", "/api/scanner/manifest", headers=auth).json()
        self.assertEqual(set(m), {"event_key_b64", "key_version", "ticket_ids", "event"})

    def test_the_openapi_file_documents_the_new_optional_fields(self):
        spec = self.req("GET", "/api/openapi.json").json()
        sch = spec["components"]["schemas"]
        sync_item = sch["SyncResponse"]["properties"]["results"]["items"]
        for node in (sch["ScanResult"], sync_item):
            self.assertIn("seat", node["properties"])
            self.assertEqual(set(node["properties"]["seat_info"]["properties"]), SEAT_KEYS)
            self.assertNotIn("seat", node["required"], "optional: general admission has no seat")
            self.assertNotIn("seat_info", node["required"])
        for name in ("seats", "seat_types"):
            self.assertEqual(sch["Manifest"]["properties"][name]["type"], "object")
            self.assertNotIn(name, sch["Manifest"]["required"])
        # a real seated answer fits the documented schema, field for field
        from test_apidocs import Schema   # the checker the API docs tests use; `strict` reports undocumented fields
        key = self.venue()
        ev = self.seated(key)
        tok = self.buy(ev, ["D5"])["tickets"][0]["token"]
        auth = self.login(key, ev)
        res = self.req("POST", "/api/scanner/scan", headers=auth, body={
            "token": tok, "device_id": "p1", "scanned_at": "2030-03-10T12:00:00Z"}).json()
        self.assertEqual(Schema(spec).errors(sch["ScanResult"], res, strict=True), [])
        man = self.req("GET", "/api/scanner/manifest", headers=auth).json()
        man["event"] = {k: v for k, v in man["event"].items()}
        self.assertEqual([e for e in Schema(spec).errors(sch["Manifest"], man, strict=True)
                          if ".event." not in e and ".event:" not in e], [])


class ScannerScreen(unittest.TestCase):
    """The browser part is checked by reading it (Node is not installed); the real screen is checked in a browser."""

    def js(self):
        return (SCAN / "scan.js").read_text(encoding="utf-8")

    def table(self, lang):
        src = self.js()
        block = src[src.index("const I18N = {"):src.index("let lang = 'ro'")]
        part = block[block.index(f"  {lang}: {{"):]
        if lang == "ro":
            part = part[:part.index("  en: {")]
        return dict(re.findall(r"\b([a-z_0-9]+): '((?:[^'\\]|\\.)*)'", part))

    def test_scanner_texts_have_the_same_keys_and_placeholders_in_both_languages(self):
        ro, en = self.table("ro"), self.table("en")
        self.assertEqual(set(ro), set(en))
        for k in ("seat_at", "seat_raw", "seat_vip", "seat_wheelchair"):
            self.assertIn(k, ro)
        for k in ro:
            self.assertEqual(set(re.findall(r"\{(\w+)\}", ro[k])), set(re.findall(r"\{(\w+)\}", en[k])), k)
        self.assertEqual(ro["seat_at"], "Rând {row} · Loc {n}")
        self.assertEqual(en["seat_at"], "Row {row} · Seat {n}")
        self.assertIn("scaun cu rotile", ro["seat_wheelchair"])
        self.assertIn("Wheelchair", en["seat_wheelchair"])

    def test_the_script_shows_the_seat_online_and_offline_and_keeps_the_list_in_indexeddb(self):
        js = self.js()
        # online: the answer's seat_info; offline: the list downloaded with the manifest and kept in IndexedDB
        for needle in ("d.seat_info", "res.data.seats", "res.data.seat_types", "metaSet('seats'", "metaSet('seat_types'",
                       "metaGet('seats')", "metaGet('seat_types')", "state.seats[id]", "state.seatTypes[id]",
                       "showResult('accepted', null, true, seat)", "showResult('duplicate', prev.at, true, seat)",
                       "showResult(d.result, d.first_scanned_at, false, seat)", "refreshManifest"):
            self.assertIn(needle, js)
        self.assertNotIn("innerHTML", js, "seat text goes in as text only")
        self.assertNotIn("eval(", js)
        # a ticket without a seat clears the line instead of keeping the last one
        self.assertIn("if (!seat) { box.hidden = true;", js)
        self.assertIn("r === 'forged' || r === 'wrong_event' ? null : seat", js)

    def test_the_result_screen_has_the_seat_line_above_the_status_and_it_is_large(self):
        html = (SCAN / "index.html").read_text(encoding="utf-8")
        self.assertLess(html.index('id="result-seat"'), html.index('id="result-icon"'))
        self.assertLess(html.index('id="result-seat"'), html.index('id="result-title"'))
        self.assertIn('id="result-seat-main"', html)
        self.assertRegex(html, r'id="result-seat"[^>]*\bhidden\b')       # general admission: no seat line
        css = (SCAN / "scan.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.result \.result-seat-main\s*\{[^}]*font-size:\s*clamp\(2\.4rem")
        self.assertIn("border: 3px solid currentColor", css, "the VIP / wheelchair marker has a shape, not only a colour")

    def test_the_shell_files_the_service_worker_caches_still_exist(self):
        sw = (SCAN / "sw.js").read_text(encoding="utf-8")
        for name in re.findall(r"'\./([a-z.]+)'", sw):
            self.assertTrue((SCAN / name).is_file(), name)


# =============================================================================== the hall designer
LIMITS = {"venue_create": (1000, 3600), "checkout": (1000, 600), "layout_preview": (1000, 60)}
CURVED = {"kind": "curved", "rows": 6, "seats_first_row": 8, "extra_per_row": 2, "arc_deg": 70, "aisles": 1,
          "vip_rows": 1, "wheelchair": 2}           # 6 rows: 8 10 12 14 16 18 = 78 seats


class HallCase(ApiCase):
    limits = LIMITS

    def draft(self, key, price=3000, capacity=10):
        return self.event(key, capacity=capacity, price=price, publish=False)

    def lay(self, key, ev, body, lang=None, method="POST"):
        return self.req(method, f"/api/events/{ev['id']}/layout" + (f"?lang={lang}" if lang else ""),
                        headers={"X-Venue-Key": key}, body=body)

    def preview(self, key, body, lang=None, **kw):
        headers = {"X-Venue-Key": key} if key else {}
        return self.req("POST", "/api/layout/preview" + (f"?lang={lang}" if lang else ""), headers=headers, body=body, **kw)

    def saved(self, key, ev, **body):
        r = self.lay(key, ev, {"kind": "screening_room", **body})
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def get_layout(self, key, ev):
        return self.req("GET", f"/api/events/{ev['id']}/layout", headers={"X-Venue-Key": key})


class PreviewEndpoint(HallCase):
    def test_it_needs_the_venue_key_and_json(self):
        self.assertEqual(self.preview(None, {"kind": "straight"}).status, 401)
        self.assertEqual(self.preview("not-a-key", {"kind": "straight"}).status, 401)
        key = self.venue()
        self.assertEqual(self.req("POST", "/api/layout/preview", headers={"X-Venue-Key": key}, raw=b"x=1",
                                  ctype="application/x-www-form-urlencoded").status, 415)
        self.assertEqual(self.req("POST", "/api/layout/preview", headers={"X-Venue-Key": key}, raw=b"[1]",
                                  ctype="application/json").status, 400)
        self.assertEqual(self.req("GET", "/api/layout/preview", headers={"X-Venue-Key": key}).status, 405)

    def test_it_shows_exactly_what_the_generator_makes_and_saves_nothing(self):
        key = self.venue()
        ev = self.draft(key)
        for kind in es.KINDS:
            with self.subTest(kind=kind):
                r = self.preview(key, {"kind": kind})
                self.assertEqual(r.status, 200, r.text)
                j, expected = r.json(), es.generate_layout(kind)
                self.assertEqual(j["seats"], expected["seats"], "the very seats of the generator, in the same order")
                self.assertEqual(j["layout"]["params"], expected["params"])
                self.assertEqual(j["layout"]["bounds"], expected["bounds"])
                self.assertEqual((j["layout"]["front"], j["layout"]["rows"]), (expected["front"], expected["rows"]))
                self.assertEqual(j["seat_count"], len(expected["seats"]))
                self.assertEqual(j["counts"]["blocked"], 0)
                self.assertNotIn("overrides", j["layout"])
        self.assertEqual(self.get_layout(key, ev).status, 404, "a preview is not a layout")
        self.assertEqual(self.engine.seat_layout(ev["id"]), None)
        self.assertEqual(self.engine.get_event(ev["id"])["capacity"], 10)

    def test_a_preview_does_not_touch_a_saved_layout(self):
        key = self.venue()
        ev = self.draft(key)
        before = self.saved(key, ev)["layout"]
        self.preview(key, {"kind": "fan", "rows": 3, "overrides": {"A2": "blocked"}})
        self.assertEqual(self.get_layout(key, ev).json(), before)

    def test_it_has_the_same_limits_and_messages_as_saving(self):
        key = self.venue()
        ev = self.draft(key)
        bad = [{"kind": "ballroom"}, {}, {"kind": "straight", "rows": 41}, {"kind": "straight", "rows": "8"},
               {"kind": "straight", "rows": 0}, {"kind": "straight", "stage": 1}, {"kind": "curved", "arc_deg": 5},
               {"kind": "straight", "rows": 3, "vip_rows": 4}, {"kind": "straight", "seats_first_row": 3, "wheelchair": 4},
               {"kind": "straight", "seats_first_row": 3, "aisles": 3},
               {"kind": "straight", "rows": 40, "seats_first_row": 60, "extra_per_row": 0},      # over MAX_SEATS
               {"kind": "straight", "rows": 3, "seats_first_row": 2, "extra_per_row": -1},
               {"kind": "straight", "overrides": [1]}, {"kind": "straight", "overrides": {"A1": "royal"}},
               {"kind": "straight", "overrides": {"a1": "vip"}}, {"kind": "straight", "stage_label": 5},
               {"kind": "straight", "stage_label": "x" * (es.MAX_STAGE_LABEL + 1)},
               {"kind": "straight", "stage_label": "bell\x07"}]
        for body in bad:
            for lang in ("ro", "en"):
                with self.subTest(body=body, lang=lang):
                    p, s = self.preview(key, body, lang=lang), self.lay(key, ev, body, lang=lang)
                    self.assertEqual(p.status, 400, p.text)
                    self.assertEqual(s.status, 400, s.text)
                    self.assertEqual(p.json(), s.json(), "the same words as the real layout")
        # the largest allowed room previews, one seat more does not
        top = {"kind": "straight", "rows": es.MAX_SEATS // 75, "seats_first_row": 75, "aisles": 0}
        r = self.preview(key, top)
        self.assertEqual((r.status, r.json()["seat_count"]), (200, es.MAX_SEATS))
        self.assertEqual(self.preview(key, {**top, "seats_first_row": 76}).status, 400)

    def test_it_is_rate_limited_per_venue_key(self):
        self.app.rl["layout_preview"] = RateLimiter(3, 60)
        a, b = self.venue(), self.venue()
        self.assertEqual([self.preview(a, {"kind": "straight"}).status for _ in range(3)], [200, 200, 200])
        r = self.preview(a, {"kind": "straight"}, lang="en")
        self.assertEqual(r.status, 429)
        self.assertEqual(r.json()["error"], "rate_limited")
        self.assertGreaterEqual(int(r.headers["retry-after"]), 1)
        self.assertEqual(self.preview(b, {"kind": "straight"}).status, 200, "another venue is not slowed down")
        self.assertEqual(self.preview(None, {"kind": "straight"}).status, 401, "no key: refused before anything")

    def test_the_default_limit_allows_a_slider_drag_and_stops_a_loop(self):
        app = self.app.__class__(self.engine, env={"KRONVENUE_ENV": "test"}, provider=self.provider, outbox_dir=self.outbox,
                                 base_url="http://test.local", limits={"venue_create": (1000, 3600)})
        limiter = app.rl["layout_preview"]
        self.assertEqual((limiter.limit, limiter.window), (240, 60))
        self.assertGreaterEqual(limiter.limit / limiter.window, 4, "a drag of a slider is about four previews a second")

    def test_a_huge_body_is_refused(self):
        key = self.venue()
        big = {"kind": "straight", "overrides": {f"A{i}": "vip" for i in range(1, 3000)}}
        r = self.req("POST", "/api/layout/preview", headers={"X-Venue-Key": key}, raw=json.dumps(big).encode(),
                     ctype="application/json")
        self.assertIn(r.status, (400, 413))

    def test_hand_edits_in_a_preview(self):
        key = self.venue()
        r = self.preview(key, {"kind": "screening_room", "overrides": {"B3": "vip", "C4": "blocked", "A1": "standard", "B3x": "vip"}})
        self.assertEqual(r.status, 400)    # not a seat id
        r = self.preview(key, {"kind": "screening_room", "overrides": {"B3": "vip", "C4": "blocked", "A1": "standard",
                                                                       "A2": "standard", "Z99": "vip"}})
        j = r.json()
        by = {s["id"]: s for s in j["seats"]}
        self.assertEqual((by["B3"]["type"], by["B3"]["base"]), ("vip", "standard"))
        self.assertEqual((by["C4"]["type"], by["C4"]["base"]), ("blocked", "standard"))
        self.assertEqual((by["A1"]["type"], by["A1"]["base"]), ("standard", "wheelchair"))
        self.assertNotIn("base", by["A2"], "A2 is a standard seat already: that edit changes nothing")
        self.assertEqual(j["dropped_overrides"], ["Z99"], "a preview tolerates an edit for a seat that is gone")
        self.assertEqual(j["layout"]["overrides"], {"A1": "standard", "B3": "vip", "C4": "blocked"})
        self.assertEqual(len(j["seats"]), 48, "a removed seat stays in the preview so it can be clicked back")
        self.assertEqual(j["seat_count"], 47)
        self.assertEqual(j["counts"], {"standard": 37, "vip": 9, "wheelchair": 1, "blocked": 1})
        # every row and section label of a removed seat is still drawn; the bounds follow the live seats
        self.assertEqual(j["layout"]["rows"], list("ABCDEF"))

    @legacy_prices()   # a small and a big flat fee (there is none today, the preview still follows the seat count)
    def test_the_flat_fee_follows_the_seat_count(self):
        key = self.venue()
        small = self.preview(key, {"kind": "straight", "rows": 10, "seats_first_row": 15, "aisles": 0}).json()
        big = self.preview(key, {"kind": "straight", "rows": 2, "seats_first_row": 75, "extra_per_row": 1, "aisles": 0}).json()
        self.assertEqual((small["seat_count"], big["seat_count"]), (150, 151))
        self.assertEqual((small["flat_fee_bani"], big["flat_fee_bani"]), (pricing.flat_fee(150), pricing.flat_fee(151)))
        self.assertNotEqual(small["flat_fee_bani"], big["flat_fee_bani"])

    def test_every_seat_of_a_row_blocked_removes_the_row_label_but_never_the_last_seat(self):
        key = self.venue()
        lay = es.generate_layout("straight", {"rows": 2, "seats_first_row": 3, "aisles": 0, "vip_rows": 0, "wheelchair": 0})
        row_a = {s["id"]: "blocked" for s in lay["seats"] if s["row"] == "A"}
        j = self.preview(key, {"kind": "straight", "rows": 2, "seats_first_row": 3, "aisles": 0, "vip_rows": 0,
                               "wheelchair": 0, "overrides": row_a}).json()
        self.assertEqual(j["seat_count"], 3)
        every = {s["id"]: "blocked" for s in lay["seats"]}
        r = self.preview(key, {"kind": "straight", "rows": 2, "seats_first_row": 3, "aisles": 0, "vip_rows": 0,
                               "wheelchair": 0, "overrides": every}, lang="en")
        self.assertEqual((r.status, r.json()["message"]), (400, i18n.tr("en", "seat.v_no_seats")))


class Overrides(HallCase):
    def test_hand_edited_seats_survive_saving_reading_and_the_buyer_map(self):
        key = self.venue()
        ev = self.draft(key)
        edits = {"B3": "vip", "C4": "blocked", "A1": "standard", "F2": "wheelchair"}
        r = self.lay(key, ev, {"kind": "screening_room", "vip_surcharge_bani": 1500, "wheelchair_bani": 1000, "overrides": edits})
        self.assertEqual(r.status, 200, r.text)
        out = r.json()
        self.assertEqual((out["event"]["capacity"], out["layout"]["seat_count"]), (47, 47))
        got = self.get_layout(key, ev).json()
        self.assertEqual(got["layout"]["overrides"], {"A1": "standard", "B3": "vip", "C4": "blocked", "F2": "wheelchair"})
        seats = {s["id"]: s for s in got["seats"]}
        self.assertNotIn("C4", seats)
        self.assertEqual((seats["B3"]["type"], seats["B3"]["price_bani"]), ("vip", 4500))
        self.assertEqual((seats["A1"]["type"], seats["A1"]["price_bani"]), ("standard", 3000))
        self.assertEqual((seats["F2"]["type"], seats["F2"]["price_bani"]), ("wheelchair", 1000))
        self.assertEqual(seats["A8"]["type"], "wheelchair", "a seat nobody edited keeps what the generator gave it")
        self.assertEqual(got["counts"]["available"], 47)
        b = got["layout"]["bounds"]
        self.assertEqual((b["min_x"], b["max_x"]), (min(s["x"] for s in seats.values()), max(s["x"] for s in seats.values())))
        # the designer can rebuild the same room from what the layout says about itself
        again = self.preview(key, {"kind": got["kind"], **{k: v for k, v in got["layout"]["params"].items() if k != "arc_deg"},
                                   "overrides": got["layout"]["overrides"]}).json()
        live = [{k: s[k] for k in ("id", "type", "x", "y", "rot")} for s in again["seats"] if s["type"] != "blocked"]
        self.assertEqual(live, [{k: s[k] for k in ("id", "type", "x", "y", "rot")} for s in got["seats"]])
        # publish: the buyer's map shows the same room, and the removed seat cannot be bought
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": key}).status, 200)
        pub = self.req("GET", f"/api/public/events/{ev['id']}/seats").json()
        self.assertEqual({s["id"] for s in pub["seats"]}, set(seats))
        self.assertEqual(pub["layout"]["overrides"], got["layout"]["overrides"])
        buy = {"event_id": ev["id"], "email": "b@example.ro", "qty": 1, "seats": ["C4"], "idempotency_key": "removed-seat-key-1", **BUYER}
        r = self.req("POST", "/api/checkout", body=buy)
        self.assertEqual(r.status, 400, "a removed seat does not exist")
        self.assertEqual(self.req("POST", "/api/checkout", body={**buy, "seats": ["B3"], "idempotency_key": "vip-seat-key-0001"}).status, 200)
        q = self.req("GET", f"/api/public/events/{ev['id']}/quote?seats=B3,A1").json()
        self.assertEqual({s["id"]: s["price_bani"] for s in q["seats"]}, {"A1": 3000, "B3": 4500})

    def test_edits_that_change_nothing_are_not_kept_and_a_plain_layout_looks_as_before(self):
        key = self.venue()
        ev = self.draft(key)
        self.saved(key, ev)
        plain = self.get_layout(key, ev).json()
        self.assertNotIn("overrides", plain["layout"])
        self.assertNotIn("front_label", plain["layout"])
        self.assertEqual(set(plain["layout"]), {"front", "sections", "rows", "bounds", "params"})
        self.saved(key, ev, overrides={"A2": "standard", "F1": "vip"})       # both are what the generator gives already
        self.assertNotIn("overrides", self.get_layout(key, ev).json()["layout"])
        self.saved(key, ev, overrides={"A2": "vip"})
        self.assertEqual(self.get_layout(key, ev).json()["layout"]["overrides"], {"A2": "vip"})
        self.saved(key, ev)                                                  # saving again without edits clears them
        self.assertNotIn("overrides", self.get_layout(key, ev).json()["layout"])
        self.saved(key, ev, overrides={})
        self.assertNotIn("overrides", self.get_layout(key, ev).json()["layout"])

    def test_bad_edits_are_refused_in_both_languages_and_change_nothing(self):
        key = self.venue()
        ev = self.draft(key)
        self.saved(key, ev, overrides={"A2": "vip"})
        before = self.get_layout(key, ev).json()
        cases = [({"Z99": "vip"}, "seat.v_override_seat"), ({"A1": "royal"}, "seat.v_override_type"),
                 ({"A1": 1}, "seat.v_override_type"), ({"A1": None}, "seat.v_override_type"),
                 ({"a1": "vip"}, "seat.v_override_seat"), ({"AAA1": "vip"}, "seat.v_override_seat"),
                 ({"A1;": "vip"}, "seat.v_override_seat"), ([["A1", "vip"]], "seat.v_overrides"),
                 ("A1", "seat.v_overrides"), (5, "seat.v_overrides"),
                 ({f"A{i}": "vip" for i in range(1, es.MAX_SEATS + 2)}, "seat.v_overrides")]
        for edits, key_ in cases:
            for lang in ("ro", "en"):
                with self.subTest(edits=str(edits)[:40], lang=lang):
                    r = self.lay(key, ev, {"kind": "screening_room", "overrides": edits}, lang=lang)
                    self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), r.text)
                    head = i18n.tr(lang, key_).split("{")[0]
                    self.assertTrue(r.json()["message"].startswith(head), r.json()["message"])
                    self.assertNotIn("{", r.json()["message"])
        self.assertEqual(self.get_layout(key, ev).json(), before, "a refused request leaves the saved layout alone")

    def test_a_hall_cannot_lose_every_seat(self):
        key = self.venue()
        ev = self.draft(key)
        lay = es.generate_layout("screening_room")
        r = self.lay(key, ev, {"kind": "screening_room", "overrides": {s["id"]: "blocked" for s in lay["seats"]}}, lang="en")
        self.assertEqual((r.status, r.json()["message"]), (400, i18n.tr("en", "seat.v_no_seats")))
        one = {s["id"]: "blocked" for s in lay["seats"][1:]}
        self.assertEqual(self.lay(key, ev, {"kind": "screening_room", "overrides": one}).json()["layout"]["seat_count"], 1)

    def test_edits_are_for_draft_events_only_and_the_published_hall_does_not_move(self):
        key = self.venue()
        ev = self.draft(key)
        self.saved(key, ev, overrides={"B3": "blocked"})
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": key}).status, 200)
        before = self.get_layout(key, ev).json()
        r = self.lay(key, ev, {"kind": "screening_room", "overrides": {"B3": "vip"}}, lang="en")
        self.assertEqual((r.status, r.json()["error"], r.json()["message"]), (409, "not_active", i18n.tr("en", "seat.e_draft_only")))
        self.assertEqual(self.lay(key, ev, None, method="DELETE").status, 409)
        self.assertEqual(self.get_layout(key, ev).json(), before)

    def test_another_venue_cannot_read_or_change_the_hall(self):
        key, other = self.venue(), self.venue()
        ev = self.draft(key)
        self.saved(key, ev, overrides={"B3": "blocked"})
        before = self.get_layout(key, ev).json()
        body = {"kind": "straight", "overrides": {"A1": "vip"}, "stage_label": "mine now"}
        self.assertEqual(self.lay(other, ev, body).status, 404)
        self.assertEqual(self.lay(other, ev, None, method="DELETE").status, 404)
        self.assertEqual(self.get_layout(other, ev).status, 404)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": other}, body={"paid": True}).status, 404)
        self.assertEqual(self.get_layout(key, ev).json(), before)
        self.assertEqual(self.engine.get_event(ev["id"])["status"], "draft")
        halls = self.req("GET", "/api/venues/me/halls", headers={"X-Venue-Key": other}).json()
        self.assertEqual(halls, {"halls": []}, "another venue's halls are not listed")
        mine = self.req("GET", "/api/venues/me/halls", headers={"X-Venue-Key": key}).json()
        self.assertEqual(mine, {"halls": [{"event_id": ev["id"], "seat_count": 47, "kind": "screening_room"}]})
        self.assertEqual(self.req("GET", "/api/venues/me/halls").status, 401)

    def test_the_generator_and_apply_overrides_are_pure(self):
        lay = es.generate_layout("curved", {"rows": 3, "seats_first_row": 5})
        copy_ = json.loads(json.dumps(lay))
        out, dropped = es.apply_overrides(lay, {"A1": "vip", "B2": "blocked", "Z9": "vip"}, lenient=True)
        self.assertEqual(lay, copy_, "the generated layout is not changed in place")
        self.assertEqual(dropped, ["Z9"])
        self.assertEqual([s["id"] for s in out["seats"]], [s["id"] for s in lay["seats"] if s["id"] != "B2"])
        self.assertEqual(out["overrides"], {"A1": "vip", "B2": "blocked"})
        with self.assertRaises(es.LayoutError) as cm:
            es.apply_overrides(lay, {"Z9": "vip"})
        self.assertEqual((cm.exception.key, cm.exception.params), ("seat.v_override_seat", {"seat": "Z9"}))
        same, _ = es.apply_overrides(lay, None)
        self.assertEqual(same["seats"], lay["seats"])
        self.assertNotIn("overrides", same)
        self.assertEqual(es.generate_layout("curved", {"rows": 3, "seats_first_row": 5}), lay)


class OverridesInTheEngine(EngineCase):
    def test_the_edits_and_the_stage_text_are_stored_with_the_layout_and_survive_a_restart(self):
        vid = self.venue()
        ev = self.eng.create_event(vid, "Film", STARTS, 10, 3000)
        lay, _ = es.apply_overrides(room(), {"B3": "vip", "C4": "blocked"})
        lay["front_label"] = "SALA MARE"
        self.eng.set_seat_layout(ev["id"], lay, vip_surcharge_bani=500)
        info = self.eng.seat_layout(ev["id"])
        self.assertEqual((info["meta"]["overrides"], info["meta"]["front_label"]), ({"B3": "vip", "C4": "blocked"}, "SALA MARE"))
        again = type(self.eng)(os.path.join(self._tmp.name, "kv.db"), MASTER, clock=self.clock)
        try:
            meta = again.seat_layout(ev["id"])["meta"]
            self.assertEqual((meta["overrides"], meta["front_label"]), ({"B3": "vip", "C4": "blocked"}, "SALA MARE"))
            ids = {s["id"] for s in again.seat_map(ev["id"])["seats"]}
            self.assertEqual((len(ids), "C4" in ids), (47, False))
            self.assertEqual(again.get_event(ev["id"])["capacity"], 47)
        finally:
            again.close()
        # a layout without edits stores nothing extra
        self.eng.set_seat_layout(ev["id"], room())
        self.assertNotIn("overrides", self.eng.seat_layout(ev["id"])["meta"])

    def test_publishing_as_a_paid_event_takes_no_free_slot(self):
        vid = self.venue()
        ev = self.eng.create_event(vid, "Film", STARTS, 10, 3000)
        self.eng.set_seat_layout(ev["id"], room("straight", rows=10, seats_first_row=15))        # 150 seats
        self.assertEqual(self.code(lambda: self.eng.publish_event(ev["id"])), "bad_input")
        pub = self.eng.publish_event(ev["id"], paid=True)
        self.assertEqual((pub["tier"], pub["capacity"], pub["flat_fee_bani"], pub["status"]),
                         ("standard", 150, pricing.flat_fee(150), "published"))
        self.assertEqual(self.eng.get_venue(vid)["free_events_used"], 0)
        small = self.eng.create_event(vid, "Small", STARTS, 10, 3000)
        self.assertEqual(self.eng.publish_event(small["id"])["tier"], "free_trial", "the free slots are still there")
        self.assertEqual(self.eng.get_venue(vid)["free_events_used"], 1)


class PaidPublishOverHttp(HallCase):
    def big(self, key):
        ev = self.draft(key)
        r = self.lay(key, ev, {"kind": "straight", "rows": 10, "seats_first_row": 15, "aisles": 0, "vip_rows": 0, "wheelchair": 0})
        self.assertEqual(r.status, 200, r.text)
        return ev

    def test_a_hall_over_the_free_trial_limit_says_why_and_can_continue_as_a_paid_event(self):
        key = self.venue()
        ev = self.big(key)
        h = {"X-Venue-Key": key}
        me = self.req("GET", "/api/venues/me", headers=h).json()
        self.assertEqual((me["free_events_left"], me["free_event_max_tickets"], me["capacity"]), (2, 100, 500))
        r = self.req("POST", f"/api/events/{ev['id']}/publish?lang=en", headers=h)
        self.assertEqual((r.status, r.json()["error"], r.json()["message"]), (400, "bad_input", i18n.tr("en", "seat.e_trial", n=100)))
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h, body={"paid": False}).status, 400)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h, body={"paid": "yes"}).status, 400)
        r = self.req("POST", f"/api/events/{ev['id']}/publish", headers=h, body={"paid": True})
        self.assertEqual(r.status, 200, r.text)
        j = r.json()
        self.assertEqual((j["status"], j["tier"], j["capacity"], j["flat_fee_bani"]), ("published", "standard", 150, pricing.flat_fee(150)))
        self.assertEqual(self.req("GET", "/api/venues/me", headers=h).json()["free_events_left"], 2, "no free event was used up")
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h, body={"paid": True}).json()["tier"], "standard")
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/seats").json()["counts"]["available"], 150)

    def test_the_paid_choice_needs_the_venue_key_and_its_own_event(self):
        key, other = self.venue(), self.venue()
        ev = self.big(key)
        url = f"/api/events/{ev['id']}/publish"
        self.assertEqual(self.req("POST", url, body={"paid": True}).status, 401)
        self.assertEqual(self.req("POST", url, headers={"X-Venue-Key": other}, body={"paid": True}).status, 404)
        self.assertEqual(self.engine.get_event(ev["id"])["status"], "draft")

    def test_capacity_warnings_come_from_the_numbers_the_page_has(self):
        small = self.venue(capacity=30)
        ev = self.draft(small)
        r = self.lay(small, ev, {"kind": "screening_room"}, lang="en")            # 48 seats in a venue of 30
        self.assertEqual((r.status, r.json()["message"]), (400, i18n.tr("en", "seat.e_venue_cap")))
        self.assertEqual(self.engine.seat_layout(ev["id"]), None)
        d = self.req("GET", "/api/venues/me/dashboard", headers={"X-Venue-Key": small}).json()
        v = d["venue"]
        self.assertEqual((v["capacity"], v["free_events_left"], v["free_event_max_tickets"]), (30, 2, 100))
        self.assertEqual(d["events"][0]["event"]["status"], "draft")
        self.assertEqual(d["events"][0]["event"]["price_bani"], 3000)
        # a venue with no free event left can publish any size: the page then shows no free-trial warning
        key = self.venue()
        for _ in range(2):
            self.event(key, price=3000)
        ev2 = self.big(key)
        self.assertEqual(self.req("GET", "/api/venues/me", headers={"X-Venue-Key": key}).json()["free_events_left"], 0)
        self.assertEqual(self.req("POST", f"/api/events/{ev2['id']}/publish", headers={"X-Venue-Key": key}).json()["tier"], "standard")


class DocumentedContract(HallCase):
    """The OpenAPI file describes the layout payload with the hand edits, and real answers fit it field for field."""

    def spec(self):
        return self.req("GET", "/api/openapi.json").json()

    def test_the_schemas_and_the_publish_operation_describe_the_new_fields(self):
        s = self.spec()
        sch = s["components"]["schemas"]
        req = sch["LayoutRequest"]
        self.assertEqual(req["required"], ["kind"], "the new fields are optional")
        self.assertEqual(req["properties"]["overrides"]["type"], "object")
        self.assertEqual(req["properties"]["overrides"]["additionalProperties"]["enum"], list(es.OVERRIDE_TYPES))
        self.assertEqual(req["properties"]["stage_label"]["maxLength"], es.MAX_STAGE_LABEL)
        info = sch["SeatLayoutInfo"]
        self.assertNotIn("overrides", info["required"])
        self.assertNotIn("front_label", info["required"])
        self.assertIn("overrides", info["properties"])
        self.assertIn("front_label", info["properties"])
        pub = s["paths"]["/api/events/{event_id}/publish"]["post"]
        body = pub["requestBody"]
        self.assertFalse(body["required"], "the body is optional: a plain publish is unchanged")
        media = body["content"]["application/json"]
        self.assertEqual(media["example"], {"paid": True})
        self.assertEqual(media["schema"]["properties"]["paid"]["type"], "boolean")
        self.assertIn("as a paid one", pub["description"])
        self.assertIn("without using a free-trial slot", pub["description"])

    def test_real_answers_fit_the_documented_schemas_strictly(self):
        from test_apidocs import Schema
        s = self.spec()
        sch, check = s["components"]["schemas"], Schema(s)
        key = self.venue()
        ev = self.draft(key)
        r = self.lay(key, ev, {"kind": "screening_room", "vip_surcharge_bani": 1500, "stage_label": "SALA MARE",
                               "overrides": {"B3": "vip", "C4": "blocked"}})
        self.assertEqual(check.errors(sch["LayoutAttached"], r.json(), strict=True), [])
        got = self.get_layout(key, ev)
        self.assertIn("overrides", got.json()["layout"])
        self.assertEqual(check.errors(sch["SeatMap"], got.json(), strict=True), [])
        self.assertEqual(check.errors(sch["LayoutRequest"], {"kind": "screening_room", "overrides": {"B3": "vip"},
                                                              "stage_label": "x"}, strict=True), [])
        pub =self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": key}, body={"paid": True})
        self.assertEqual(check.errors(sch["OwnerEvent"], pub.json(), strict=True), [])
        # a plain layout still fits the same schema (no new fields appear)
        ev2 = self.draft(key)
        plain = self.lay(key, ev2, {"kind": "screening_room"})
        self.assertEqual(check.errors(sch["LayoutAttached"], plain.json(), strict=True), [])
        self.assertNotIn("overrides", plain.json()["layout"]["layout"])

    def test_without_the_seating_extension_none_of_it_is_documented(self):
        from unittest import mock
        from kronvenue import api
        with mock.patch.object(api.App, "EXTENSIONS", ("ext_apidocs",)):
            plain = api.create_app(self.engine, env={"KRONVENUE_ENV": "test"}, provider=self.provider,
                                   outbox_dir=self.outbox, base_url="http://test.local", limits=self.limits)
        from qa_support import call
        text = call(plain, "GET", "/api/openapi.json").text
        for word in ("overrides", "stage_label", "front_label", "seat_types", "as a paid one"):
            self.assertNotIn(word, text, word)


class StageLabel(HallCase):
    EVIL = ['<img src=x onerror=alert(1)>', '</script><script>alert(1)</script>', '"><svg onload=alert(1)>', "'; alert(1); //"]

    def test_it_is_stored_as_typed_and_shown_only_as_text(self):
        key = self.venue()
        for evil in self.EVIL:
            with self.subTest(label=evil):
                ev = self.draft(key)
                evil = evil[:es.MAX_STAGE_LABEL]
                room_ = {"kind": "curved", "rows": 3, "seats_first_row": 8, "stage_label": evil}
                r = self.lay(key, ev, room_)
                self.assertEqual(r.status, 200, r.text)
                self.assertEqual(self.get_layout(key, ev).json()["layout"]["front_label"], evil)
                self.assertEqual(self.preview(key, room_).json()["layout"]["front_label"], evil)
                self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": key}).status, 200)
                pub = self.req("GET", f"/api/public/events/{ev['id']}/seats").json()
                self.assertEqual(pub["layout"]["front_label"], evil)
                # no server-rendered page carries it: the picker and the designer draw it as a text node
                for url in (f"/e/{ev['id']}", f"/hall/{ev['id']}", "/dashboard", f"/e/{ev['id']}?lang=en"):
                    self.assertNotIn(evil, self.req("GET", url).text, url)
                    self.assertNotIn("alert(1)", self.req("GET", url).text, url)

    def test_the_scripts_put_it_in_as_a_text_node(self):
        for name in ("seatmap.js", "hall.js"):
            js = (STATIC / name).read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", js, name)
            self.assertNotIn("insertAdjacentHTML", js, name)
            self.assertNotIn("document.write", js, name)
            self.assertIn("front_label", js, name)
        seat = (STATIC / "seatmap.js").read_text(encoding="utf-8")
        self.assertIn("el('text', stageAttrs, stageText)", seat)
        self.assertIn("document.createTextNode(String(c))", seat, "el() appends every string as a text node")

    def test_the_text_is_cleaned_and_bounded(self):
        key = self.venue()
        ev = self.draft(key)
        r = self.lay(key, ev, {"kind": "straight", "stage_label": "   MAIN \t  STAGE \n "})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(self.get_layout(key, ev).json()["layout"]["front_label"], "MAIN STAGE")
        self.assertEqual(self.lay(key, ev, {"kind": "straight", "stage_label": "   "}).status, 200)
        self.assertNotIn("front_label", self.get_layout(key, ev).json()["layout"], "empty text means the usual STAGE")
        self.assertEqual(self.lay(key, ev, {"kind": "straight", "stage_label": "x" * es.MAX_STAGE_LABEL}).status, 200)
        for bad in ("x" * (es.MAX_STAGE_LABEL + 1), "a\x00b", "a\x1bb", "a\x7fb", ["x"], {"a": 1}, 5, True):
            r = self.lay(key, ev, {"kind": "straight", "stage_label": bad}, lang="en")
            self.assertEqual(r.status, 400, repr(bad))
            self.assertTrue(r.json()["message"].startswith(i18n.tr("en", "seat.v_stage_label").split("{")[0]), repr(bad))
        self.assertEqual(self.lay(key, ev, {"kind": "straight", "stage_label": None}).status, 200)


class HallPage(HallCase):
    def page(self, event_id="abc-123", lang=None):
        return self.req("GET", f"/hall/{event_id}" + (f"?lang={lang}" if lang else ""))

    def config(self, html_text):
        import html as htmllib
        raw = re.search(r'data-config="([^"]*)"', html_text).group(1)
        return json.loads(htmllib.unescape(raw))

    def test_the_page_is_a_shell_with_no_event_data_and_is_private(self):
        key = self.venue()
        ev = self.draft(key)
        r = self.page(ev["id"])
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/html"))
        self.assertIn("noindex", r.headers["x-robots-tag"])
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertIn("noindex", r.text)
        self.assertNotIn("Concert", r.text, "the event title is loaded by the script with the venue key, not rendered")
        self.assertNotIn("3000", r.text)
        self.assertIn(f'data-event-id="{ev["id"]}"', r.text)
        self.assertIn("script-src 'self'", r.headers["content-security-policy"])
        self.assertEqual(self.page(ev["id"]).text, self.page(ev["id"]).text)
        for bad in ('"><script>alert(1)</script>', "a b", "x" * 65, "..%2f..", ""):
            r = self.req("GET", "/hall/" + bad)
            self.assertIn(r.status, (404, 301), bad)
            self.assertNotIn("<script>alert(1)", r.text, bad)
        self.assertEqual(self.req("POST", f"/hall/{ev['id']}").status, 405)

    def test_the_page_has_every_control_with_a_label_and_the_right_scripts(self):
        r = self.page(lang="en")
        text = r.text
        cfg = self.config(text)
        self.assertEqual(cfg["ranges"], {k: list(v) for k, v in es.PARAM_RANGES.items()})
        self.assertEqual((cfg["max_seats"], cfg["max_label"], cfg["free_max"]), (es.MAX_SEATS, es.MAX_STAGE_LABEL, pricing.FREE_EVENT_MAX_TICKETS))
        self.assertEqual(set(cfg["kinds"]), set(es.KINDS))
        self.assertEqual(cfg["types"], ["standard", "vip", "wheelchair", "blocked"])
        for p in ("rows", "seats_first_row", "extra_per_row", "arc_deg", "aisles", "vip_rows", "wheelchair"):
            lo, hi = es.PARAM_RANGES[p]
            self.assertRegex(text, rf'<input type="range" id="h-r-{p}" min="{lo}" max="{hi}"')
            self.assertRegex(text, rf'<input type="number" id="h-n-{p}"[^>]*min="{lo}" max="{hi}"')
            self.assertIn(f'<label for="h-n-{p}">', text)
            self.assertIn(f'aria-label="{i18n.tr("en", "hall.f_" + p)} (slider)"', text)
        for kind in es.KINDS:
            self.assertIn(f'<option value="{kind}">{i18n.tr("en", "hall.kind_" + kind)}</option>', text)
        # every field has a name for screen readers: a label, or an aria-label
        labels = set(re.findall(r'<label for="([^"]+)"', text))
        for tag in re.findall(r"<(?:input|select)\b[^>]*>", text):
            ident = re.search(r'\bid="([^"]+)"', tag).group(1)
            self.assertTrue(ident in labels or "aria-label=" in tag, tag)
        self.assertIn('id="h-live" role="status" aria-live="polite"', text)
        self.assertIn('id="h-status" role="status"', text)
        self.assertIn('id="h-err" role="alert"', text)
        self.assertIn('id="h-confirm"', text)
        self.assertNotIn("<script>", text.replace('<script src', ''), "no inline script")
        self.assertNotIn(' style="', text)
        scripts = re.findall(r'<script src="/static/([^"]+)"', text)
        self.assertEqual(scripts, ["i18n.js", "common.js", "hall.js"])
        sheets = re.findall(r'<link rel="stylesheet" href="/static/([^"]+)"', text)
        self.assertEqual(sheets, ["app.css", "seatmap.css", "hall.css"])
        # the tab order is the reading order: shape, then the map, then the summary and the buttons
        order = [text.index(i) for i in ('id="h-kind"', 'id="h-stage"', 'id="h-vip"', 'id="h-map"', 'id="h-target"',
                                         'id="h-sum-h"', 'id="h-save"')]
        self.assertEqual(order, sorted(order))
        self.assertIn('<html lang="en">', text)

    def test_romanian_and_english_pages(self):
        ro, en = self.page(lang="ro").text, self.page(lang="en").text
        self.assertIn("<title>Proiectează sala - KronVenue</title>", ro)
        self.assertIn("<title>Design the hall - KronVenue</title>", en)
        for key in ("hall.f_kind", "hall.map_help", "hall.save", "hall.remove", "hall.apply", "hall.stage_hint"):
            self.assertIn(pages_esc(i18n.tr("ro", key, max=es.MAX_STAGE_LABEL)), ro, key)
            self.assertIn(pages_esc(i18n.tr("en", key, max=es.MAX_STAGE_LABEL)), en, key)
        for text in (ro, en):
            self.assertNotRegex(text, r">\s*hall\.[a-z_]+\s*<", "no raw key shows")
        self.assertEqual(self.req("GET", "/hall/abc-123", headers={"Accept-Language": "en-GB"}).text, en, "the browser's language is used")

    def test_the_dashboard_links_each_draft_to_its_designer(self):
        js = (STATIC / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn("if (e.status === 'draft') actions.appendChild(hallLink(e, 'hall.design', 'hall.design_aria'))", js)
        self.assertIn("'/hall/' + encodeURIComponent(e.id)", js)
        self.assertIn("/api/venues/me/halls", js)
        self.assertIn("row.e.status !== 'draft'", js, "published seated events get View hall")
        table = self.req("GET", "/static/i18n.js").text
        for lang, word in (("ro", "Proiectează sala"), ("en", "Design hall")):
            self.assertIn(word, i18n.tr(lang, "hall.design"))
            self.assertIn(word, table)
        self.assertEqual(i18n.tr("ro", "hall.design"), "Proiectează sala")
        self.assertEqual(i18n.tr("en", "hall.design"), "Design hall")

    def test_the_script_and_style_follow_the_site_rules(self):
        js = (STATIC / "hall.js").read_text(encoding="utf-8")
        for bad in ("alert(", "confirm(", "prompt(", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                    "new Function", "setAttribute('style'", "setAttribute(\"style\"", ".style."):
            self.assertNotIn(bad, js, bad)
        for need in ("/api/layout/preview", "ArrowLeft", "aria-label", "role', 'button'", "h-zoom-in", "h-undo", "HISTORY_MAX",
                     "CYCLE", "'blocked'", "free_events_left", "venue.capacity", "free_max", "closeAsk", "Escape",
                     "parseMoney", "KV.money", "textLength"):
            self.assertIn(need, js, need)
        self.assertNotIn("localStorage", js, "the key lives in sessionStorage only (KV.store)")
        css = (STATIC / "hall.css").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", css), [], "colours come from the design tokens")
        self.assertNotIn("@import", css)
        self.assertNotIn("url(", css)
        self.assertIn("width: 100%", css)
        for name in ("hall.js", "hall.css"):
            r = self.req("GET", f"/static/{name}")
            self.assertEqual(r.status, 200, name)
        self.assertIn("text/javascript", self.req("GET", "/static/hall.js").headers["content-type"])


def pages_esc(s):
    import html as htmllib
    return htmllib.escape(s, quote=True)


class HallTexts(unittest.TestCase):
    def keys(self, table):
        return {k for k in table if k.startswith("hall.")}

    def test_romanian_and_english_have_the_same_keys_and_placeholders(self):
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})
        self.assertEqual(self.keys(i18n.RO), self.keys(i18n.EN))
        self.assertGreater(len(self.keys(i18n.RO)), 100)
        for k in self.keys(i18n.RO):
            self.assertEqual(set(re.findall(r"\{(\w+)\}", i18n.RO[k])), set(re.findall(r"\{(\w+)\}", i18n.EN[k])), k)
            self.assertTrue(i18n.RO[k].strip() and i18n.EN[k].strip(), k)
            if len(re.sub(r"[\W_]+", "", re.sub(r"\{\w+\}", "", i18n.RO[k]))) > 4:    # more than placeholders and punctuation
                self.assertNotEqual(i18n.RO[k], i18n.EN[k], f"{k} is not translated")
            self.assertNotIn("{{", i18n.RO[k] + i18n.EN[k], k)

    def test_every_key_the_code_uses_exists_and_no_key_is_dead(self):
        py = (ROOT / "kronvenue" / "ext_hall.py").read_text(encoding="utf-8")
        src = py.split('i18n.register("hall.", RO, EN)')[1]          # the code, not the tables
        for path in (STATIC / "hall.js", STATIC / "dashboard.js"):
            src += path.read_text(encoding="utf-8")
        used = set(re.findall(r"""['"](hall\.[a-z_]+)['"]""", src))
        used -= {"hall.css", "hall.js", "hall.kind_", "hall.f_"}      # file names and the prefixes of the two key families
        used |= {f"hall.f_{p}" for p in es.PARAM_RANGES} | {f"hall.kind_{k}" for k in es.KINDS}
        defined = self.keys(i18n.RO)
        self.assertEqual(sorted(used - defined), [], "used but not defined")
        self.assertEqual(sorted(defined - used), [], "defined but never used")
        table = i18n.script_js()
        for k in used:
            self.assertIn(f'"{k}"', table, f"{k} does not reach the browser")

    def test_texts_with_numbers_format_in_both_languages(self):
        for lang in ("ro", "en"):
            text = i18n.tr(lang, "hall.js_w_trial_p", max=100, n=140, left=2, fee="50,00 RON")
            for needle in ("100", "140", "2", "50,00 RON"):
                self.assertIn(needle, text, lang)
            self.assertNotIn("{", text)
            self.assertIn("paid" if lang == "en" else "plată", i18n.tr(lang, "hall.js_w_trial_paid").lower())

    def test_the_seat_texts_the_designer_borrows_exist(self):
        for k in ("seat.label", "seat.type_standard", "seat.type_vip", "seat.type_wheelchair", "seat.front_stage",
                  "seat.front_screen", "seat.zoom_in", "seat.zoom_out", "seat.zoom_fit", "seat.st_available", "seat.st_held",
                  "seat.st_sold", "status.draft", "status.published", "status.cancelled", "js.err_network", "js.err_generic"):
            self.assertIn(k, i18n.RO, k)
            self.assertIn(k, i18n.EN, k)


# =============================================================================== the till says why a seated event is refused
class SeatedAtTheDoor(PosCase):
    def test_the_refusal_names_the_event_and_says_why_in_both_languages(self):
        sh, _ = self.staff()
        ev = self.make_event(title="Hamlet", publish=False)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/layout", headers=self.vh,
                                  body={"kind": "screening_room"}).status, 200)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=self.vh).status, 200)
        for lang in ("ro", "en"):
            r = self.sell(sh, tickets=[(ev["id"], 1)], path=f"/api/pos/sales?lang={lang}")
            self.assertEqual((r.status, r.json()["error"]), (409, "not_active"), r.text)
            msg = r.json()["message"]
            self.assertEqual(msg, i18n.tr(lang, "pos.err_event_seated", title="Hamlet"))
            self.assertIn("Hamlet", msg)
            self.assertNotIn("{", msg)
        ro = i18n.tr("ro", "pos.err_event_seated", title="Hamlet")
        en = i18n.tr("en", "pos.err_event_seated", title="Hamlet")
        self.assertIn("locuri numerotate", ro)
        self.assertIn("online", ro)
        self.assertIn("harta sălii", ro)
        self.assertIn("numbered seats", en)
        self.assertIn("online", en)
        self.assertIn("seat map", en)
        self.assertEqual(self.sold(ev["id"]), 0, "nothing was sold or held")
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales"), 0)

    def test_the_text_keeps_its_placeholder_in_both_languages(self):
        self.assertEqual(re.findall(r"\{(\w+)\}", i18n.RO["pos.err_event_seated"]), ["title"])
        self.assertEqual(re.findall(r"\{(\w+)\}", i18n.EN["pos.err_event_seated"]), ["title"])


if __name__ == "__main__":
    unittest.main()
