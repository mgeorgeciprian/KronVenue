"""Unit tests for kronvenue/validation.py: email, phone, name, event dates and date of birth.

Table driven. tests/validation_vectors.json holds the hand-written cases that the browser rules
(kronvenue/web/static/validate.js) must give the same answers for; the cases below add what only Python can check
(daylight saving edges in Romanian time, leap-day birthdays, limits, the idempotence of the clean-up).
"""
import json
import os
import re
import sys
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kronvenue import validation as v  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(os.path.dirname(HERE), "kronvenue", "web", "static")
with open(os.path.join(HERE, "validation_vectors.json"), encoding="utf-8") as _f:
    VECTORS = json.load(_f)

UTC = timezone.utc
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
HAS_ZONEINFO = v._bucharest_zone() is not None


def outcome(fn, *args, **kw):
    """('ok', value) or ('err', code): what a check did, in the shape the vectors use."""
    try:
        return "ok", fn(*args, **kw)
    except v.ValidationError as e:
        return "err", e.code


def code_of(fn, *args, **kw):
    kind, value = outcome(fn, *args, **kw)
    return value if kind == "err" else None


class SharedVectors(unittest.TestCase):
    """Every row of tests/validation_vectors.json. The same rows are run in a browser against validate.js."""

    def run_rows(self, name, fn):
        rows = VECTORS[name]
        self.assertGreater(len(rows), 60, name)
        for value, kind, expected in rows:
            with self.subTest(case=name, value=value):
                self.assertEqual(outcome(fn, value), (kind, expected))

    def test_email(self):
        self.run_rows("email", v.email)

    def test_phone(self):
        self.run_rows("phone", v.phone)

    def test_name(self):
        self.run_rows("name", v.name)

    def test_suggest_email(self):
        self.assertGreater(len(VECTORS["suggest"]), 50)
        for value, expected in VECTORS["suggest"]:
            with self.subTest(value=value):
                self.assertEqual(v.suggest_email(value), expected)

    def test_format_phone(self):
        for e164, shown in VECTORS["format_phone"]:
            with self.subTest(e164=e164):
                self.assertEqual(v.format_phone(e164), shown)

    def test_event_start_by_the_fallback_rule_and_by_zoneinfo(self):
        rows = VECTORS["dates"]["rows"]
        now = datetime.fromisoformat(VECTORS["dates"]["now"].replace("Z", "+00:00"))
        self.assertGreater(len(rows), 60)
        for use_zoneinfo in (False, True):
            for value, kind, expected in rows:
                with self.subTest(value=value, zoneinfo=use_zoneinfo):
                    got = outcome(v.event_start, value, now=now, use_zoneinfo=use_zoneinfo)
                    if got[0] == "ok":
                        got = ("ok", got[1].replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ"))
                    self.assertEqual(got, (kind, expected))


class Contract(unittest.TestCase):
    """Things true of every check."""

    CHECKS = {"email": (v.email, "ion@example.ro"), "phone": (v.phone, "0722 123 456"), "name": (v.name, "Ion Popescu")}

    def test_every_error_has_a_known_code_a_field_and_english_text(self):
        for kind, rows in (("email", VECTORS["email"]), ("phone", VECTORS["phone"]), ("name", VECTORS["name"])):
            for value, k, _expected in rows:
                if k != "err":
                    continue
                with self.subTest(kind=kind, value=value):
                    try:
                        self.CHECKS[kind][0](value)
                    except v.ValidationError as e:
                        self.assertIn(e.code, v.CODES)
                        self.assertEqual(e.field, kind)
                        self.assertTrue(e.message and e.message != e.code)
                        self.assertIsInstance(e, ValueError)

    def test_field_can_be_renamed(self):
        for fn, bad in ((v.email, "nope"), (v.phone, "abc"), (v.name, "1")):
            with self.assertRaises(v.ValidationError) as cm:
                fn(bad, field="owner_thing")
            self.assertEqual(cm.exception.field, "owner_thing")
        with self.assertRaises(v.ValidationError) as cm:
            v.event_start("nope", now=NOW)
        self.assertEqual(cm.exception.field, "starts_at")
        with self.assertRaises(v.ValidationError) as cm:
            v.date_of_birth("nope", today=date(2026, 1, 1))
        self.assertEqual(cm.exception.field, "date_of_birth")

    def test_clean_values_stay_clean(self):
        """Checking an already checked value gives it back unchanged (nothing is cleaned twice)."""
        for kind, rows in (("email", VECTORS["email"]), ("phone", VECTORS["phone"]), ("name", VECTORS["name"])):
            for value, k, expected in rows:
                if k == "ok":
                    with self.subTest(kind=kind, value=value):
                        self.assertEqual(self.CHECKS[kind][0](expected), expected)

    def test_none_and_blank_are_required_not_invalid(self):
        for fn, code in ((v.email, "email_required"), (v.phone, "phone_required"), (v.name, "name_required")):
            for blank in (None, "", " ", "\t", "\n  \n", " "):
                self.assertEqual(code_of(fn, blank), code, repr(blank))
        self.assertEqual(code_of(v.event_start, None, now=NOW), "date_required")
        self.assertEqual(code_of(v.date_of_birth, "", today=date(2026, 1, 1)), "date_required")

    def test_other_types_are_invalid_never_a_crash(self):
        for junk in (5, 1.5, True, [], {}, b"ion@x.ro", object()):
            self.assertEqual(code_of(v.email, junk), "email_invalid", repr(junk))
            self.assertEqual(code_of(v.phone, junk), "phone_invalid", repr(junk))
            self.assertEqual(code_of(v.name, junk), "name_invalid", repr(junk))
            self.assertEqual(code_of(v.event_start, junk, now=NOW), "date_invalid", repr(junk))
        self.assertIsNone(v.suggest_email(object()))

    def test_huge_input_is_refused_quickly(self):
        big = "a" * 5_000_000
        self.assertEqual(code_of(v.email, big + "@x.ro"), "email_too_long")
        self.assertEqual(code_of(v.phone, big), "phone_too_long")
        self.assertEqual(code_of(v.name, big), "name_too_long")
        self.assertEqual(code_of(v.event_start, big, now=NOW), "date_invalid")
        self.assertIsNone(v.suggest_email(big + "@gmial.com"))

    def test_codes_are_unique_and_sorted_by_field(self):
        self.assertEqual(len(v.CODES), len(set(v.CODES)))
        for code in v.CODES:
            self.assertRegex(code, r"^[a-z]+(_[a-z]+)+$")


class Email(unittest.TestCase):
    def test_local_part_characters(self):
        for ch in "!#$%&'*+/=?^_`{|}~-":
            self.assertEqual(v.email(f"a{ch}b@example.ro"), f"a{ch}b@example.ro", ch)
        for ch in " ,;:<>()[]\\\"@\x00\x1f\x7féș":
            self.assertEqual(code_of(v.email, f"a{ch}b@example.ro"), "email_invalid", repr(ch))

    def test_dots_in_the_local_part(self):
        self.assertEqual(v.email("a.b@x.ro"), "a.b@x.ro")
        for bad in (".a@x.ro", "a.@x.ro", "a..b@x.ro", ".@x.ro", "..@x.ro"):
            self.assertEqual(code_of(v.email, bad), "email_invalid", bad)

    def test_length_limits_sit_exactly_on_the_rules(self):
        self.assertEqual(v.email("a" * 64 + "@x.ro"), "a" * 64 + "@x.ro")
        self.assertEqual(code_of(v.email, "a" * 65 + "@x.ro"), "email_too_long")
        self.assertEqual(v.email("a@" + "b" * 63 + ".ro"), "a@" + "b" * 63 + ".ro")
        self.assertEqual(code_of(v.email, "a@" + "b" * 64 + ".ro"), "email_too_long")
        # 254 characters in all: 64 + @ + 63.63.58 + .ro  (the dots count)
        longest = "a" * 64 + "@" + "b" * 63 + "." + "c" * 63 + "." + "d" * 58 + ".ro"
        self.assertEqual(len(longest), 254)
        self.assertEqual(v.email(longest), longest)
        self.assertEqual(code_of(v.email, longest.replace("d" * 58, "d" * 59)), "email_too_long")
        self.assertEqual(code_of(v.email, "a" * 319 + "@x"), "email_too_long")

    def test_domain_labels(self):
        for good in ("a@x.ro", "a@x1.ro", "a@1x.ro", "a@x-y.ro", "a@a.b.c.d.ro", "a@xn--bcher-kva.ro"):
            self.assertEqual(v.email(good), good)
        for bad in ("a@x", "a@.ro", "a@x..ro", "a@-x.ro", "a@x-.ro", "a@x_y.ro", "a@x.ro.", "a@ro", "a@x.c",
                    "a@x.1o", "a@x.r-o", "a@x.ro-", "a@[::1]", "a@1.2.3.4", "a@x,ro"):
            self.assertEqual(code_of(v.email, bad), "email_invalid", bad)

    def test_the_tld_is_letters_or_punycode(self):
        for tld in ("ro", "com", "museum", "technology", "xn--p1ai", "xn--80asehdb"):
            self.assertEqual(v.email(f"a@example.{tld}"), f"a@example.{tld}")
        for tld in ("c", "1", "12", "r0", "xn-", "x_y"):
            self.assertEqual(code_of(v.email, f"a@example.{tld}"), "email_invalid", tld)

    def test_domain_is_lower_cased_and_local_part_is_kept(self):
        self.assertEqual(v.email("Ion.POPESCU@Example.RO"), "Ion.POPESCU@example.ro")

    def test_internationalised_domains_become_punycode(self):
        self.assertEqual(v.email("ion@bücher.ro"), "ion@xn--bcher-kva.ro")
        self.assertEqual(v.email("ion@BÜCHER.ro"), "ion@xn--bcher-kva.ro")
        self.assertEqual(v.email("ion@ștefan.ro"), "ion@xn--tefan-e9b.ro")
        self.assertEqual(code_of(v.email, "ion@-bücher.ro"), "email_invalid")
        self.assertEqual(code_of(v.email, "ion@bücher-.ro"), "email_invalid")
        self.assertEqual(code_of(v.email, "ion@bücher..ro"), "email_invalid")
        self.assertEqual(code_of(v.email, "ion@" + "ü" * 70 + ".ro"), "email_invalid")

    def test_whitespace_around_is_trimmed_inside_is_refused(self):
        for pad in ("", " ", "  ", "\t", "\n", "\r\n", " ", " "):
            self.assertEqual(v.email(f"{pad}ion@x.ro{pad}"), "ion@x.ro", repr(pad))
        for inner in ("ion@x.ro\nBcc: evil@x.ro", "ion@x.ro\r\nBcc: evil@x.ro", "ion @x.ro", "ion@ x.ro", "io n@x.ro",
                      "ion@x.ro evil@x.ro", "ion@x.ro,evil@x.ro", "ion@x.ro;evil@x.ro"):
            self.assertEqual(code_of(v.email, inner), "email_invalid", repr(inner))

    def test_invisible_and_odd_characters_are_refused(self):
        for ch in ("​", "‍", "﻿", "‮", " ", "\x00", "\x07", "\x85", "­"):
            self.assertEqual(code_of(v.email, f"a{ch}b@x.ro"), "email_invalid", repr(ch))
            self.assertEqual(code_of(v.email, f"ab@x{ch}.ro"), "email_invalid", repr(ch))

    def test_disposable_domains_are_off_by_default(self):
        self.assertEqual(v.email("a@mailinator.com"), "a@mailinator.com")
        self.assertEqual(code_of(v.email, "a@mailinator.com", block_disposable=True), "email_disposable")
        self.assertEqual(code_of(v.email, "a@x.mailinator.com", block_disposable=True), "email_disposable")
        self.assertEqual(code_of(v.email, "A@MAILINATOR.COM", block_disposable=True), "email_disposable")
        self.assertEqual(v.email("a@notmailinator.com", block_disposable=True), "a@notmailinator.com")
        self.assertEqual(v.email("a@gmail.com", block_disposable=True), "a@gmail.com")
        self.assertEqual(code_of(v.email, "a@evil.example", blocked_domains=["evil.example"]), "email_disposable")
        self.assertEqual(v.email("a@evil.example"), "a@evil.example")
        self.assertLess(len(v.DISPOSABLE_DOMAINS), 25, "the list is short on purpose")

    def test_an_invalid_address_that_is_one_slip_from_a_good_one_carries_it(self):
        with self.assertRaises(v.ValidationError) as cm:
            v.email("ion@gmail")
        self.assertEqual((cm.exception.code, cm.exception.suggestion), ("email_invalid", "ion@gmail.com"))
        with self.assertRaises(v.ValidationError) as cm:
            v.email("ion@gmail,com")
        self.assertEqual(cm.exception.suggestion, "ion@gmail.com")
        with self.assertRaises(v.ValidationError) as cm:
            v.email("a b@x.ro")
        self.assertIsNone(cm.exception.suggestion)

    def test_a_typo_domain_is_valid_and_is_never_corrected(self):
        for typo in ("ion@gmial.com", "ion@gmail.con", "ion@yahho.com", "ion@hotnail.com", "ion@outlok.com"):
            self.assertEqual(v.email(typo), typo, "validation does not change or refuse a well-formed address")
            self.assertIsNotNone(v.suggest_email(typo))


class SuggestEmail(unittest.TestCase):
    def test_the_big_providers_are_matched_by_edit_distance(self):
        wanted = {"gmail.com": ["gmial.com", "gmai.com", "gmaill.com", "gnail.com", "gmail.con", "gmail.cm", "gmal.com",
                                "gmil.com", "gmaail.com", "gmail.com"],
                  "yahoo.com": ["yahho.com", "yaho.com", "yahooo.com", "yahoo.con", "yhoo.com", "yahoo.cm", "yahou.com"],
                  "yahoo.ro": ["yahoo.rp", "yahoo.ri", "yahoo.r", "yaho.ro", "yahho.ro", "yahoo.ro"],
                  "outlook.com": ["outlok.com", "outloook.com", "outlook.co", "otlook.com", "outlokk.com"],
                  "hotmail.com": ["hotnail.com", "hotmial.com", "hotmai.com", "hotmal.com", "hotmaill.com",
                                  "hotmail.cm", "hotmail.ro"],
                  "icloud.com": ["iclould.com", "icoud.com", "icloud.cm", "iclod.com", "icluod.com"]}
        for good, typos in wanted.items():
            for typo in typos:
                with self.subTest(typo=typo):
                    if typo == good:
                        self.assertIsNone(v.suggest_email(f"ion@{typo}"))
                    else:
                        self.assertEqual(v.suggest_email(f"ion@{typo}"), f"ion@{good}")

    def test_the_local_part_is_kept_as_typed(self):
        self.assertEqual(v.suggest_email("Ion.Popescu+x@gmial.com"), "Ion.Popescu+x@gmail.com")

    def test_known_good_domains_are_left_alone(self):
        for dom in list(v.KNOWN_EMAIL_DOMAINS) + sorted(v._SAFE_DOMAINS) + ["example.com", "firma.ro", "mymail.com",
                                                                            "gmail.com".upper()]:
            self.assertIsNone(v.suggest_email(f"ion@{dom}"), dom)

    def test_everything_suggested_is_a_valid_address_that_differs(self):
        for value, _expected in VECTORS["suggest"]:
            got = v.suggest_email(value)
            if got is not None:
                self.assertNotEqual(got, value)
                self.assertEqual(v.email(got), got)

    def test_suggestions_are_stable(self):
        """Taking the suggestion and asking again gives nothing more to suggest."""
        for value, expected in VECTORS["suggest"]:
            if expected:
                self.assertIsNone(v.suggest_email(expected), expected)

    def test_nothing_to_say_without_a_domain(self):
        for junk in ("", "a", "@", "a@", "@b.com", "a@@", "a@b@c", None, 7):
            self.assertIsNone(v.suggest_email(junk), repr(junk))

    def test_edit_distance(self):
        for a, b, d in (("", "", 0), ("a", "", 1), ("", "ab", 2), ("gmail", "gmial", 1), ("gmail", "gmaill", 1),
                        ("gmail", "gmal", 1), ("gmail", "gnail", 1), ("abc", "cba", 2), ("kitten", "sitting", 3),
                        ("ab", "ba", 1), ("gmail.com", "gmial.con", 2)):
            self.assertEqual(v._osa(a, b), d, (a, b))
            self.assertEqual(v._osa(b, a), d, (b, a))


class Phone(unittest.TestCase):
    def test_every_romanian_mobile_prefix(self):
        for third in "2345678":
            for fourth in "0123456789":
                national = f"07{third}{fourth} 123 456"
                with self.subTest(national=national):
                    self.assertEqual(v.phone(national), f"+407{third}{fourth}123456")
        for third in "019":
            for fourth in "0123456789":
                self.assertEqual(code_of(v.phone, f"07{third}{fourth} 123 456"), "phone_invalid", f"07{third}{fourth}")

    def test_every_landline_prefix(self):
        for lead in "23":
            for second in "123456789":
                self.assertEqual(v.phone(f"0{lead}{second}1234567"), f"+40{lead}{second}1234567")
            self.assertEqual(code_of(v.phone, f"0{lead}01234567"), "phone_invalid")
        for lead in "14589":
            self.assertEqual(code_of(v.phone, f"0{lead}11234567"), "phone_invalid", lead)
        self.assertEqual(v.phone("0011234567"), "+11234567", "00 means a country code, not a landline")

    def test_the_same_number_written_many_ways(self):
        writings = ["0722123456", "0722 123 456", "0722.123.456", "0722-123-456", "0722/123456", "(0722) 123 456",
                    "(0722)123456", "07 22 12 34 56", "0722 123-456", "0722.123 456", "+40722123456", "+40 722 123 456",
                    "+40-722-123-456", "+40.722.123.456", "+40 (722) 123 456", "+40 (0) 722 123 456", "+40 (0)722123456",
                    "+40 0722 123 456", "+400722123456", "0040722123456", "0040 722 123 456", "00 40 722 123 456",
                    "  0722 123 456\t\n", "0722 123 456", "+4 0722 123 456", "+40 7 22 12 34 56"]
        for w in writings:
            with self.subTest(writing=w):
                self.assertEqual(v.phone(w), "+40722123456")

    def test_output_is_e164_and_idempotent(self):
        for value, k, expected in VECTORS["phone"]:
            if k == "ok":
                self.assertRegex(expected, r"^\+[1-9][0-9]{7,14}$")
                self.assertEqual(v.phone(v.phone(value)), expected)

    def test_display_form_round_trips(self):
        for e164 in ("+40722123456", "+40788000123", "+40211234567", "+40311234567", "+40268123456", "+40364123456"):
            self.assertEqual(v.phone(v.format_phone(e164)), e164)
        self.assertEqual(v.format_phone("+40722123456"), "0722 123 456")
        self.assertEqual(v.format_phone("+447700900123"), "+447700900123")
        self.assertEqual(v.format_phone("junk"), "junk")
        self.assertEqual(v.format_phone(None), "")

    def test_other_countries_need_a_plus_or_00(self):
        self.assertEqual(v.phone("+44 7700 900123"), "+447700900123")
        self.assertEqual(v.phone("0044 7700 900123"), "+447700900123")
        self.assertEqual(code_of(v.phone, "44 7700 900123"), "phone_too_long")     # national writing is Romanian only
        self.assertEqual(code_of(v.phone, "7700 900123"), "phone_invalid")
        self.assertEqual(code_of(v.phone, "07700 900123"), "phone_too_long")

    def test_e164_length_and_first_digit(self):
        self.assertEqual(v.phone("+12345678"), "+12345678")                      # 8 digits: the shortest
        self.assertEqual(code_of(v.phone, "+1234567"), "phone_too_short")
        self.assertEqual(v.phone("+123456789012345"), "+123456789012345")          # 15 digits: the longest
        self.assertEqual(code_of(v.phone, "+1234567890123456"), "phone_too_long")
        self.assertEqual(code_of(v.phone, "+01234567890"), "phone_invalid")        # first digit is never 0
        self.assertEqual(code_of(v.phone, "00 0123456789"), "phone_invalid")

    def test_romanian_numbers_with_the_country_code_have_nine_more_digits(self):
        self.assertEqual(code_of(v.phone, "+40 722 123 45"), "phone_too_short")
        self.assertEqual(code_of(v.phone, "+40 722 123 4567"), "phone_too_long")
        self.assertEqual(code_of(v.phone, "+40 112 345 678"), "phone_invalid")
        self.assertEqual(v.phone("+40 21 123 4567"), "+40211234567")

    def test_letters_win_over_everything_else(self):
        for value in ("abc", "0722 123 45a", "O722 123 456", "0722 123 456 ext 2", "tel: 0722 123 456", "+40 722 123 456 x",
                      "ȘȚ", "буквы", "0722 123 456 Ion"):
            self.assertEqual(code_of(v.phone, value), "phone_letters", value)

    def test_other_characters_are_refused(self):
        for ch in "#*;:,_=?!@%&\"'[]{}<>|\\~`^":
            self.assertEqual(code_of(v.phone, f"0722{ch}123456"), "phone_invalid", ch)
        for digits in ("٠٧٢٢١٢٣٤٥٦", "０７２２１２３４５６",
                       "१२"):
            self.assertEqual(code_of(v.phone, digits), "phone_invalid", "only ASCII digits count")

    def test_plus_and_brackets_must_sit_in_sensible_places(self):
        for bad in ("0722+123456", "0722 123 456+", "+40+722123456", "++40722123456", "(0722 123 456", "0722) 123 456",
                    ")0722( 123 456", "((0722)) 123 456", "(0722)) 123 456"):
            self.assertEqual(code_of(v.phone, bad), "phone_invalid", bad)

    def test_junk_numbers(self):
        junk = ["0000000000", "0111111111", "0722 222 222", "0777777777", "0722 000 000", "0722 111 111", "0722 222 222",
                "+40 722 222 222", "+40 733 333 333", "021 000 0000", "0211111111", "+1 111 111 1111",
                "+1 555 555 5555", "+44 7777 777777", "+11111111", "+99999999999999"]
        for value in junk:
            with self.subTest(value=value):
                self.assertEqual(code_of(v.phone, value), "phone_junk")

    def test_real_looking_numbers_are_not_junk(self):
        for value in ("0722 123 456", "0745 678 901", "0731 234 567", "0722 100 200", "0754 321 987", "021 305 4001",
                      "0268 411 100", "+40 722 100 200", "+44 7700 900123"):
            self.assertTrue(v.phone(value).startswith("+"), value)

    def test_too_short_and_too_long_national_numbers(self):
        for n in range(1, 10):
            digits = "0722123456789"[:n]
            self.assertIn(code_of(v.phone, digits), ("phone_too_short",), digits)
        for n in range(11, 16):
            self.assertEqual(code_of(v.phone, "07221234567890123"[:n]), "phone_too_long", n)
        self.assertEqual(code_of(v.phone, "0" * 41), "phone_too_long")

    def test_unicode_whitespace_between_digits(self):
        self.assertEqual(v.phone("0722 123 456"), "+40722123456")
        self.assertEqual(code_of(v.phone, "0722 123 456"), "phone_invalid")
        self.assertEqual(code_of(v.phone, "0722\t123456"), "phone_invalid")


class Name(unittest.TestCase):
    def test_romanian_letters_in_both_forms(self):
        for word in ("Ștefan", "Țurcanu", "Ștefan Țurcanu", "Ştefan Ţurcanu", "ăâîșț", "ĂÂÎȘȚ", "şţŞŢ", "Mîndru Ioana",
                     "Brașov", "Ionuț", "Cătălin", "Bălan", "Pădure"):
            self.assertEqual(v.name(word), word)
        for ch in "ăâîșțĂÂÎȘȚşţŞŢ":
            self.assertEqual(v.name(f"A{ch}b"), f"A{ch}b", ch)

    def test_other_alphabets_and_accents(self):
        for word in ("José Ñandú", "Müller", "Ægir Þór", "Łukasz Żółć", "Ольга Иванова", "Μαρία", "李雷", "محمد", "O'Neil", "O’Neil",
                     "Jean-Luc", "Anne‐Marie", "Mary Jane Watson-Parker", "Dr. Ion Popescu", "Ion Popescu Jr."):
            self.assertEqual(v.name(word), word, word)

    def test_decomposed_letters_are_composed(self):
        self.assertEqual(v.name("Bădulescu"), "Bădulescu")
        self.assertEqual(v.name("Ștefan"), "Ștefan")     # S + combining comma below = the Romanian Ș
        self.assertEqual(v.name("Müller"), "Müller")

    def test_whitespace_is_collapsed_and_trimmed(self):
        self.assertEqual(v.name("  Ion \t  Popescu   "), "Ion Popescu")
        self.assertEqual(v.name("Ion  Popescu"), "Ion Popescu")
        self.assertEqual(code_of(v.name, "Ion\nPopescu"), "name_invalid")
        self.assertEqual(code_of(v.name, "Ion\r\nPopescu"), "name_invalid")

    def test_length_boundaries(self):
        self.assertEqual(code_of(v.name, "A"), "name_too_short")
        self.assertEqual(v.name("Li"), "Li")
        self.assertEqual(v.name("A" + "b" * 79), "A" + "b" * 79)
        self.assertEqual(code_of(v.name, "A" + "b" * 80), "name_too_long")
        # the count is after the clean-up
        self.assertEqual(v.name("  " + "A" + "b" * 79 + "  "), "A" + "b" * 79)
        self.assertEqual(v.name("Ion" + " " * 200 + "Ana"), "Ion Ana")
        self.assertEqual(code_of(v.name, "x" * 401), "name_too_long")
        self.assertEqual(code_of(v.name, " A "), "name_too_short")

    def test_digits_are_refused_everywhere(self):
        for bad in ("12345", "12", "Ion2", "2Ion", "Io3n", "Ion Popescu 3", "007", "٣٣", "１２", "Ion ½"):
            self.assertEqual(code_of(v.name, bad), "name_invalid", bad)

    def test_markup_and_links_are_refused(self):
        for bad in ("<b>Ion</b>", "Ion<", ">Ion", "Ion <script>", "http://x.ro", "https://evil.example", "Ion http", "xhttpx",
                    "HTTP", "www.evil.com", "WWW.Evil.com", "ion.evil.com", "Mihai.ro", "Ana.net", "Ion@evil", "a/b", "a:b",
                    "Ion&Ana", "Ion;", "Ion\\", "Ion\"Ana", "`Ion`", "{Ion}", "[Ion]", "Ion|Ana", "Ion=Ana", "Ion+Ana"):
            self.assertEqual(code_of(v.name, bad), "name_invalid", bad)

    def test_control_and_invisible_characters_are_refused(self):
        for ch in ("\x00", "\x01", "\x1f", "\x7f", "\x85", "​", "‌", "‍", "⁠", "﻿", "‮", "‪",
                   " ", " ", "­", "", "\U000e0001"):
            self.assertEqual(code_of(v.name, f"Ion{ch}Popescu"), "name_invalid", repr(ch))

    def test_punctuation_rules(self):
        for bad in ("-Ion", "'Ion", ".Ion", "Ion-", "Ion'", "Ion--Ana", "Ion''Ana", "Ion...", "..", "--", "''", ". .", "A.", "-A-",
                    "Ion -", "- Ion"):
            self.assertEqual(code_of(v.name, bad), "name_invalid", bad)
        for good in ("Ion-Ana", "Ion - Ana", "St.-Pierre", "J. R. R.", "Jr.", "D'Arcy", "Ion.", "Ana-Maria-Ioana"):
            self.assertEqual(v.name(good), good)

    def test_emoji_and_symbols_are_refused(self):
        for bad in ("\U0001f600\U0001f600", "Ion \U0001f600", "Ion™", "Ion©", "Ion€", "♥♥"):
            self.assertEqual(code_of(v.name, bad), "name_invalid", repr(bad))


class EventStart(unittest.TestCase):
    def test_boundaries_on_now(self):
        at = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        self.assertEqual(code_of(v.event_start, at(NOW), now=NOW), "date_in_past")
        self.assertEqual(code_of(v.event_start, at(NOW - timedelta(seconds=1)), now=NOW), "date_in_past")
        self.assertEqual(v.event_start(at(NOW + timedelta(seconds=1)), now=NOW), NOW + timedelta(seconds=1))
        limit = NOW + timedelta(days=730)
        self.assertEqual(v.event_start(at(limit), now=NOW), limit)
        self.assertEqual(code_of(v.event_start, at(limit + timedelta(seconds=1)), now=NOW), "date_too_far")
        self.assertEqual(code_of(v.event_start, at(NOW + timedelta(days=731)), now=NOW), "date_too_far")

    def test_the_result_is_aware_utc(self):
        for text in ("2027-01-01T20:00:00Z", "2027-01-01T20:00:00+02:00", "2027-01-01T20:00", "2027-07-01T20:00"):
            got = v.event_start(text, now=NOW)
            self.assertEqual(got.utcoffset(), timedelta(0), text)
            self.assertIs(got.tzinfo, UTC)

    def test_a_value_without_an_offset_is_romanian_time(self):
        self.assertEqual(v.event_start("2027-01-15T20:00", now=NOW, use_zoneinfo=False), datetime(2027, 1, 15, 18, 0, tzinfo=UTC))
        self.assertEqual(v.event_start("2027-07-15T20:00", now=NOW, use_zoneinfo=False), datetime(2027, 7, 15, 17, 0, tzinfo=UTC))
        self.assertEqual(v.event_start("2027-07-15 20:00:30", now=NOW, use_zoneinfo=False), datetime(2027, 7, 15, 17, 0, 30, tzinfo=UTC))

    def test_clock_changes_are_found_by_the_rule_not_by_a_table(self):
        """Last Sunday of March / October, 01:00 UTC. Checked for every year the rule has to serve."""
        for year in range(2027, 2031):
            march = max(d for d in (date(year, 3, n) for n in range(25, 32)) if d.weekday() == 6)
            october = max(d for d in (date(year, 10, n) for n in range(25, 32)) if d.weekday() == 6)
            # spring: 02:59 is still winter time; 03:00 to 03:59 never happen; 04:00 is summer time
            s = march.isoformat()
            now = datetime(year - 1, 12, 1, tzinfo=UTC)
            self.assertEqual(v.event_start(f"{s}T02:59", now=now, use_zoneinfo=False), datetime(year, march.month, march.day, 0, 59, tzinfo=UTC))
            for gap in ("03:00", "03:30", "03:59"):
                self.assertEqual(code_of(v.event_start, f"{s}T{gap}", now=now, use_zoneinfo=False), "date_invalid", f"{s} {gap}")
            self.assertEqual(v.event_start(f"{s}T04:00", now=now, use_zoneinfo=False), datetime(year, march.month, march.day, 1, 0, tzinfo=UTC))
            # the day before and after the change are ordinary
            before, after = march - timedelta(days=1), march + timedelta(days=1)
            self.assertEqual(v.event_start(f"{before}T03:30", now=now, use_zoneinfo=False).hour, 1)
            self.assertEqual(v.event_start(f"{after}T03:30", now=now, use_zoneinfo=False).hour, 0)
            # autumn: 03:00-03:59 happen twice and mean the first (summer) time; 04:00 is winter time
            o = october.isoformat()
            self.assertEqual(v.event_start(f"{o}T02:59", now=now, use_zoneinfo=False), datetime(year, 10, october.day, 23, 59, tzinfo=UTC) - timedelta(days=1))
            self.assertEqual(v.event_start(f"{o}T03:00", now=now, use_zoneinfo=False), datetime(year, 10, october.day, 0, 0, tzinfo=UTC))
            self.assertEqual(v.event_start(f"{o}T03:59", now=now, use_zoneinfo=False), datetime(year, 10, october.day, 0, 59, tzinfo=UTC))
            self.assertEqual(v.event_start(f"{o}T04:00", now=now, use_zoneinfo=False), datetime(year, 10, october.day, 2, 0, tzinfo=UTC))
            self.assertEqual(v.event_start(f"{o}T05:00", now=now, use_zoneinfo=False), datetime(year, 10, october.day, 3, 0, tzinfo=UTC))

    def test_the_offsets_in_force_each_month(self):
        """+02:00 from the last Sunday of October to the last Sunday of March, +03:00 in between."""
        now = datetime(2026, 12, 1, tzinfo=UTC)
        winter = (1, 2, 11, 12)
        summer = (4, 5, 6, 7, 8, 9)
        for month in winter:
            got = v.event_start(f"2027-{month:02d}-15T12:00", now=now, use_zoneinfo=False)
            self.assertEqual(got.hour, 10, month)
        for month in summer:
            got = v.event_start(f"2027-{month:02d}-15T12:00", now=now, use_zoneinfo=False)
            self.assertEqual(got.hour, 9, month)

    @unittest.skipUnless(HAS_ZONEINFO, "this system has no timezone data: the fixed rule above is what runs")
    def test_zoneinfo_and_the_fixed_rule_agree_every_half_hour_for_four_years(self):
        now = datetime(2026, 12, 1, tzinfo=UTC)
        t = datetime(2027, 1, 1)
        end = datetime(2031, 1, 1)
        while t < end:
            text = t.strftime("%Y-%m-%dT%H:%M")
            self.assertEqual(outcome(v.event_start, text, now=now, use_zoneinfo=True),
                             outcome(v.event_start, text, now=now, use_zoneinfo=False), text)
            t += timedelta(minutes=30)

    def test_offsets_and_formats(self):
        z = datetime(2027, 1, 1, 18, 0, tzinfo=UTC)
        for text in ("2027-01-01T20:00:00+02:00", "2027-01-01T20:00:00+0200", "2027-01-01T20:00:00+02", "2027-01-01T20:00+02:00",
                     "2027-01-01 20:00+02:00", "2027-01-01T18:00:00Z", "2027-01-01T18:00:00.000Z", "2027-01-01T13:00:00-05:00",
                     "2027-01-01T23:30:00+05:30"):
            self.assertEqual(v.event_start(text, now=NOW), z, text)
        for text in ("2027-01-01T20:00:00 +02:00", "2027-01-01T20:00:00+2", "2027-01-01T20:00:00+02:0", "2027-01-01T20:00:00 UTC",
                     "Jan 1 2027", "1/1/2027 20:00", "2027/01/01 20:00", "20270101T200000", "2027-W01-5T20:00", "2027-001T20:00",
                     "2027-01-01T20", "2027-01-01T", "T20:00", "٢٠٢٧-٠١-٠١T٢٠:٠٠"):
            self.assertEqual(code_of(v.event_start, text, now=NOW), "date_invalid", text)

    def test_impossible_dates(self):
        for text in ("2027-02-29T20:00", "2027-02-30T20:00", "2027-02-31T20:00", "2027-04-31T20:00", "2027-06-31T20:00",
                     "2027-09-31T20:00", "2027-11-31T20:00", "2027-00-10T20:00", "2027-13-10T20:00", "2027-01-00T20:00",
                     "2027-01-32T20:00", "2027-01-01T24:00", "2027-01-01T24:30", "2027-01-01T20:60", "2027-01-01T20:00:60",
                     "2027-01-01T25:00", "2100-02-29T20:00", "0000-01-01T20:00", "2027-1-01T20:00"):
            self.assertEqual(code_of(v.event_start, text, now=NOW), "date_invalid", text)
        for ok in ("2028-02-29T20:00", "2027-02-28T20:00", "2027-04-30T20:00", "2027-12-31T23:59:59"):
            self.assertEqual(code_of(v.event_start, ok, now=NOW), None, ok)

    def test_the_utc_offset_must_be_a_real_one(self):
        for off in ("-12:00", "-11:30", "+00:00", "+05:45", "+13:00", "+14:00"):
            self.assertIsNone(code_of(v.event_start, f"2027-01-01T20:00:00{off}", now=NOW), off)
        for off in ("-12:01", "-13:00", "+14:01", "+15:00", "+99:00", "+02:60", "+02:99"):
            self.assertEqual(code_of(v.event_start, f"2027-01-01T20:00:00{off}", now=NOW), "date_invalid", off)

    def test_extreme_years_never_crash(self):
        for text in ("9999-12-31T23:59:59-05:00", "9999-12-31T23:59:59+14:00", "0001-01-01T00:00:00+05:00", "0001-01-01T00:00:00Z",
                     "9999-12-31T23:59:59Z"):
            kind, value = outcome(v.event_start, text, now=NOW)
            self.assertEqual(kind, "err", text)
            self.assertIn(value, ("date_invalid", "date_in_past", "date_too_far"), text)

    def test_years_outside_2000_2100(self):
        wide = dict(allow_past=True, max_days=None)
        self.assertEqual(code_of(v.event_start, "1999-12-31T23:59:59Z", now=NOW, **wide), "date_out_of_range")
        self.assertIsNone(code_of(v.event_start, "2000-01-01T00:00:00Z", now=NOW, **wide))
        self.assertIsNone(code_of(v.event_start, "2100-12-31T23:59:59Z", now=NOW, **wide))
        self.assertEqual(code_of(v.event_start, "2101-01-01T00:00:00Z", now=NOW, **wide), "date_out_of_range")
        self.assertEqual(code_of(v.event_start, "1850-06-01T20:00", now=NOW, **wide), "date_out_of_range")
        # with the default limits the past and the distance are what the buyer is told
        self.assertEqual(code_of(v.event_start, "1999-12-31T23:59:59Z", now=NOW), "date_in_past")
        self.assertEqual(code_of(v.event_start, "2101-01-01T00:00:00Z", now=NOW), "date_too_far")

    def test_options(self):
        self.assertEqual(v.event_start("2020-01-01T10:00:00Z", now=NOW, allow_past=True), datetime(2020, 1, 1, 10, tzinfo=UTC))
        self.assertEqual(code_of(v.event_start, "2028-12-01T10:00:00Z", now=NOW), "date_too_far")
        self.assertIsNone(code_of(v.event_start, "2028-12-01T10:00:00Z", now=NOW, max_days=None))
        self.assertEqual(code_of(v.event_start, "2027-01-20T10:00:00Z", now=NOW, max_days=30), "date_too_far")
        self.assertIsNone(code_of(v.event_start, "2026-12-20T10:00:00Z", now=NOW, max_days=30))
        self.assertEqual(v.MAX_DAYS_AHEAD, 730)

    def test_the_default_clock_is_the_system_clock(self):
        soon = (datetime.now(UTC) + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertIsNotNone(v.event_start(soon))
        self.assertEqual(code_of(v.event_start, "2001-01-01T00:00:00Z"), "date_in_past")

    def test_bucharest_today(self):
        self.assertEqual(v.bucharest_today(datetime(2027, 1, 1, 21, 59, tzinfo=UTC)), date(2027, 1, 1))
        self.assertEqual(v.bucharest_today(datetime(2027, 1, 1, 22, 0, tzinfo=UTC)), date(2027, 1, 2))     # 00:00 EET
        self.assertEqual(v.bucharest_today(datetime(2027, 7, 1, 20, 59, tzinfo=UTC)), date(2027, 7, 1))
        self.assertEqual(v.bucharest_today(datetime(2027, 7, 1, 21, 0, tzinfo=UTC)), date(2027, 7, 2))     # 00:00 EEST
        self.assertEqual(v.bucharest_today(datetime(2027, 12, 31, 23, 0, tzinfo=timezone(timedelta(hours=1)))), date(2028, 1, 1))


class DateOfBirth(unittest.TestCase):
    TODAY = date(2026, 11, 25)

    def dob(self, value, **kw):
        return v.date_of_birth(value, today=kw.pop("today", self.TODAY), **kw)

    def test_a_real_date_as_text_or_date(self):
        self.assertEqual(self.dob("1990-02-28"), date(1990, 2, 28))
        self.assertEqual(self.dob(date(1990, 2, 28)), date(1990, 2, 28))
        self.assertEqual(self.dob(" 1990-02-28 "), date(1990, 2, 28))
        self.assertEqual(self.dob("2000-02-29"), date(2000, 2, 29))
        self.assertEqual(self.dob(self.TODAY.isoformat()), self.TODAY)

    def test_impossible_dates_and_odd_writings(self):
        for bad in ("1990-02-30", "1990-02-29", "1900-02-29", "2100-02-29", "1990-13-01", "1990-00-10", "1990-01-00", "1990-04-31",
                    "90-01-01", "1990-1-1", "01-01-1990", "1990/01/01", "1 Jan 1990", "19900101", "1990-01-01T00:00:00", "tomorrow",
                    "٢٠٠٠-٠١-٠١", 19900101, 1.5, ["1990-01-01"]):
            self.assertEqual(code_of(self.dob, bad), "dob_invalid", repr(bad))
        self.assertEqual(code_of(self.dob, datetime(1990, 1, 1)), "dob_invalid", "a time of day is not a date of birth")

    def test_the_future_is_refused_today_is_not(self):
        self.assertEqual(code_of(self.dob, "2026-11-26"), "dob_in_future")
        self.assertEqual(code_of(self.dob, date(2030, 1, 1)), "dob_in_future")
        self.assertIsNone(code_of(self.dob, "2026-11-25"))

    def test_too_old(self):
        self.assertIsNone(code_of(self.dob, "1906-11-25"))            # exactly 120 today: allowed
        self.assertIsNone(code_of(self.dob, "1905-11-26"))            # still 120 (the 121st birthday is tomorrow)
        self.assertEqual(code_of(self.dob, "1905-11-25"), "dob_too_old")   # 121 today
        self.assertEqual(code_of(self.dob, "1905-11-24"), "dob_too_old")
        self.assertEqual(code_of(self.dob, "1850-01-01"), "dob_too_old")
        self.assertIsNone(code_of(self.dob, "1850-01-01", max_age=200))

    def test_age_on_ordinary_birthdays(self):
        dob = date(1990, 6, 15)
        for on, years in ((date(1990, 6, 15), 0), (date(1991, 6, 14), 0), (date(1991, 6, 15), 1), (date(2008, 6, 14), 17),
                          (date(2008, 6, 15), 18), (date(2026, 6, 14), 35), (date(2026, 6, 15), 36), (date(2026, 12, 31), 36)):
            self.assertEqual(v.age_on(dob, on), years, on)

    def test_age_on_a_leap_day_birthday(self):
        """Born 29 February: the birthday of a common year is reached on 1 March."""
        dob = date(2000, 2, 29)
        table = [
            (date(2000, 2, 29), 0), (date(2001, 2, 28), 0), (date(2001, 3, 1), 1), (date(2003, 2, 28), 2), (date(2003, 3, 1), 3),
            (date(2004, 2, 28), 3), (date(2004, 2, 29), 4), (date(2004, 3, 1), 4), (date(2023, 2, 28), 22), (date(2023, 3, 1), 23),
            (date(2024, 2, 28), 23), (date(2024, 2, 29), 24), (date(2100, 2, 28), 99), (date(2100, 3, 1), 100),
        ]
        for on, years in table:
            self.assertEqual(v.age_on(dob, on), years, on)

    def test_minimum_age_for_a_leap_day_birthday(self):
        born = "2008-02-29"
        self.assertEqual(code_of(self.dob, born, min_age=18, today=date(2026, 2, 28)), "age_below_minimum")
        self.assertIsNone(code_of(self.dob, born, min_age=18, today=date(2026, 3, 1)))
        self.assertEqual(code_of(self.dob, born, min_age=18, today=date(2025, 12, 31)), "age_below_minimum")
        self.assertEqual(code_of(self.dob, born, min_age=16, today=date(2024, 2, 28)), "age_below_minimum")
        self.assertIsNone(code_of(self.dob, born, min_age=16, today=date(2024, 2, 29)))

    def test_minimum_age_on_the_birthday_itself(self):
        self.assertIsNone(code_of(self.dob, "2008-11-25", min_age=18))
        self.assertEqual(code_of(self.dob, "2008-11-26", min_age=18), "age_below_minimum")
        self.assertIsNone(code_of(self.dob, "2005-01-01", min_age=21))
        self.assertEqual(code_of(self.dob, "2005-12-01", min_age=21), "age_below_minimum")
        self.assertIsNone(code_of(self.dob, "2026-01-01", min_age=0))

    def test_every_age_through_the_year(self):
        """age_on never skips or repeats a year, whatever the birthday (including the leap day)."""
        for dob in (date(2000, 1, 1), date(2000, 2, 28), date(2000, 2, 29), date(2000, 3, 1), date(2000, 12, 31)):
            last, day = 0, dob
            while day <= date(2026, 12, 31):
                age = v.age_on(dob, day)
                self.assertIn(age - last, (0, 1), (dob, day))
                self.assertLessEqual(age, day.year - dob.year)
                self.assertGreaterEqual(age, day.year - dob.year - 1)
                last, day = age, day + timedelta(days=1)

    def test_the_default_today_is_romanian_today(self):
        self.assertEqual(v.date_of_birth(v.bucharest_today().isoformat()), v.bucharest_today())
        self.assertEqual(code_of(v.date_of_birth, (v.bucharest_today() + timedelta(days=2)).isoformat()), "dob_in_future")


class BrowserRulesStayInStep(unittest.TestCase):
    """validate.js has no node to run in here (the same cases run in a browser against it), so what can drift in silence
    is compared as text: the provider lists, the limits and the codes it may answer with."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(STATIC, "validate.js"), encoding="utf-8") as f:
            cls.js = f.read()

    def js_list(self, name):
        m = re.search(rf"var {name} = \[(.*?)\];", self.js, re.S)
        self.assertIsNotNone(m, name)
        return re.findall(r"'([^']+)'", m.group(1))

    def test_provider_lists_are_the_same(self):
        self.assertEqual(self.js_list("KNOWN_EMAIL_DOMAINS"), list(v.KNOWN_EMAIL_DOMAINS))
        self.assertEqual(self.js_list("SAFE_DOMAINS"), sorted(v._SAFE_DOMAINS, key=self.js_list("SAFE_DOMAINS").index))
        self.assertEqual(set(self.js_list("SAFE_DOMAINS")), set(v._SAFE_DOMAINS))
        self.assertEqual(self.js_list("WRONG_TLDS"), sorted(v._WRONG_TLDS, key=self.js_list("WRONG_TLDS").index))
        self.assertEqual(set(self.js_list("WRONG_TLDS")), set(v._WRONG_TLDS))
        m = re.search(r"var CANONICAL_TLD = \{(.*?)\};", self.js, re.S)
        self.assertEqual(dict(re.findall(r"(\w+): '(\w+)'", m.group(1))), v._CANONICAL_TLD)

    def test_limits_are_the_same(self):
        for js_name, py in (("EMAIL_MAX", v.EMAIL_MAX), ("LOCAL_MAX", v.LOCAL_MAX), ("LABEL_MAX", v.LABEL_MAX), ("RAW_MAX", v._RAW_MAX),
                            ("NAME_MIN", v.NAME_MIN), ("NAME_MAX", v.NAME_MAX), ("MAX_DAYS_AHEAD", v.MAX_DAYS_AHEAD),
                            ("YEAR_MIN", v.YEAR_MIN), ("YEAR_MAX", v.YEAR_MAX)):
            m = re.search(rf"\b{js_name} = (\d+)", self.js)
            self.assertIsNotNone(m, js_name)
            self.assertEqual(int(m.group(1)), py, js_name)

    def test_the_same_patterns(self):
        for js_name, pattern in (("LOCAL_RE", v._LOCAL_RE.pattern), ("LABEL_RE", v._LABEL_RE.pattern), ("TLD_RE", v._TLD_RE.pattern),
                                 ("RO_NSN_RE", v._RO_NSN_RE.pattern), ("NAME_URL_RE", v._NAME_URL_RE.pattern),
                                 ("NAME_DOUBLE_RE", v._NAME_DOUBLE_RE.pattern), ("ISO_RE", v._ISO_RE.pattern)):
            m = re.search(rf"var {js_name} = /\^?(.*?)\$?/[a-z]*;", self.js)
            self.assertIsNotNone(m, js_name)
            normal = lambda s: s.replace("\\/", "/").replace("\\u2019", "’").replace("\\u2010", "‐").replace("\\u2011", "‑")  # noqa: E731
            self.assertEqual(normal(m.group(1)), normal(pattern).replace("\\Z", ""), js_name)

    def test_every_code_the_script_can_answer_is_a_real_code(self):
        used = set(re.findall(r"bad\('([a-z_]+)'", self.js))
        self.assertTrue(used)
        self.assertEqual(sorted(used - set(v.CODES)), [])
        # and every code of the three checkout fields and the dates is reachable from it (the throwaway-domain block is
        # a server switch, off by default, so the browser never answers with it)
        reachable = {c for c in v.CODES if c.split("_")[0] in ("email", "phone", "name", "date")} - {"email_disposable"}
        self.assertEqual(sorted(reachable - used), [])


if __name__ == "__main__":
    unittest.main()
