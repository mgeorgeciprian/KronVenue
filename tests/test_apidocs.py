"""Contract tests for the developer documentation (kronvenue/ext_apidocs.py).

What is machine-checked here:
  1. /api/openapi.json is a valid-looking OpenAPI 3.1 document, every $ref resolves, every documented path+method
     exists in the app, every built-in route is documented or excluded below WITH a reason, and the limits and
     numbers in it match real behaviour (boundary probes) and pricing.py.
  2. The quick-start curl blocks printed on /developers are executed exactly as printed (a small POSIX-shell subset
     run by `Shell`) against the in-process WSGI app; every answer has the documented status and fields and validates
     against the OpenAPI response schema. The Python example is executed too (urlopen is routed into the app).
  3. Romanian/English parity, no raw key names, no dead strings.
  4. Escaping (XSS) and CSP-safe markup.
  5. No real secret is ever printed.
When a route or a field changes in api.py/engine.py without the docs, one of these fails and says what to update.
"""
import contextlib
import hashlib
import hmac
import html
import inspect
import io
import json
import os
import re
import shlex
import sys
import time
import unittest
import urllib.error
import uuid
from collections import Counter
from datetime import datetime, timezone
from html.parser import HTMLParser
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qa_support  # noqa: E402
from pricing_support import legacy_prices  # noqa: E402
from qa_support import BUYER, MASTER, SECRET, STARTS, call  # noqa: E402
from kronvenue import api, buyer, engine, ext_apidocs, ext_seating, i18n, pages, payments, pricing  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402

# --------------------------------------------------------------------------- what is NOT in the OpenAPI file, and why
# Key: (method, regex pattern string exactly as in App._routes). Every built-in route must be documented in the
# OpenAPI file or listed here with a reason. Nothing under /api/ is excluded: the whole REST surface is documented.

# Extension modules whose /api/ routes are NOT the ticketing API (module -> reason). Routes of ext_seating must be
# documented; a module that is in neither place fails test_every_extension_api_route_is_documented_or_classified.
DOCUMENTED_EXTENSIONS = {"kronvenue.ext_seating", "kronvenue.ext_wallet"}
OTHER_EXTENSIONS = {
    "kronvenue.ext_pos": "point-of-sale module: its own API for venue staff devices, not the ticketing API",
    "kronvenue.ext_sites": "white-label venue sites: its own API for site settings, not the ticketing API",
    "kronvenue.ext_apidocs": "this documentation (the OpenAPI file does not describe itself)",
    "kronvenue.ext_buyer": "venue-only attendee list: personal data (names, emails, phones), not part of the public "
                           "integrator contract; tested in tests/test_buyer.py",
    "kronvenue.ext_hall": "the hall designer of the venue panel: a layout preview and the list of the venue's halls, for "
                          "the browser page /hall/ (saving a layout uses the documented layout routes); tested in "
                          "tests/test_hall.py",
    "kronvenue.ext_stations": "bar and merch stations that redeem voucher QR codes: a device login for venue staff, like the "
                              "POS, not the ticketing API; tested in tests/test_stations.py",
    "kronvenue.ext_consent": "marketing consent: the venue-only audience of buyers who opted in (personal data) and its "
                             "settings; its checkout wrapper is the documented createCheckout (the optional `marketing_*` "
                             "fields are in CheckoutRequest); tested in tests/test_consent.py",
    "kronvenue.ext_admin": "admin API, documented in docs/ADMIN-API.md (the platform owner's superuser tokens, not venue "
                           "keys; it also wraps the three venue routes that create a venue or complete its onboarding, "
                           "to queue the CRM webhooks); tested in tests/test_admin.py",
    "kronvenue.ext_stripe": "the venue's Stripe sign-up for card payouts, used by the onboarding wizard (/start); only on "
                            "a server with Stripe keys, documented in docs/STRIPE.md; tested in tests/test_stripe.py",
    "kronvenue.ext_legal": "the venue's acceptance of its contract, recorded by the onboarding wizard (/start), and the "
                           "legal pages; not part of the ticketing API; tested in tests/test_legal.py",
    "kronvenue.ext_refunds": "refunds and event cancellation from the venue Dashboard: buyer names (personal data) and "
                             "money moves the venue confirms in the page, not part of the integrator contract; the "
                             "docs say so in 'Not available yet'; documented in docs/STRIPE.md; tested in "
                             "tests/test_refunds.py",
    "kronvenue.ext_payissues": "closing a second payment (refund it or mark it settled) from the Dashboard; venue-only "
                               "money moves confirmed in the page; tested in tests/test_payissues.py",
    "kronvenue.ext_eventedit": "changing an event from the Dashboard (PATCH /api/events/ID, venue key); the docs mention "
                               "it next to the event's life cycle; tested in tests/test_eventedit.py",
    "kronvenue.ext_export": "the venue's monthly CSV export for its accountant, downloaded from the Dashboard; a file "
                            "for people, not part of the integrator contract; tested in tests/test_export.py",
}
# Modules whose buyer-facing routes are documented (ext_apidocs.EXT_OPS) and whose other /api/ routes are venue tools.
# Every route of these modules under a BUYER_PREFIXES path must be in the OpenAPI file; the rest is allowed for the reason.
PARTLY_DOCUMENTED = {
    "kronvenue.ext_posters": "the venue's image management (upload, order, alternative text, delete) is the dashboard's own "
                             "API, with the venue key; the public image list is documented; tested in tests/test_posters.py",
    "kronvenue.ext_bundles": "the venue's settings API (/api/merch/*, /api/bundles/*, the pack overview, the age limit of an "
                             "event under /api/age/events) is for the /settings and dashboard pages; the buyer's catalogue, "
                             "quote, checkout lines and vouchers are documented; tested in tests/test_bundles.py",
    "kronvenue.ext_prices": "the venue's price-card editor, template, preview grid, holiday list, event format and the "
                            "venue-only price preview of an event (/api/events/{id}/price-preview needs the venue key, it "
                            "is not public) are for the /prices page; the buyer's categories and quote are documented; "
                            "tested in tests/test_prices.py",
    "kronvenue.ext_members": "the venue's loyalty programme and member list (personal data, import and export) are for the "
                             "/members page; the buyer's two-step member check is documented; tested in "
                             "tests/test_members.py",
}
BUYER_PREFIXES = ("/api/public/", "/api/orders/", "/api/checkout")

EXCLUDED = {
    ("GET", "/"): "HTML landing page",
    ("GET", "/start"): "HTML onboarding wizard (the browser app of the product, not the integrator API)",
    ("GET", "/dashboard"): "HTML venue dashboard",
    ("GET", "/e/([A-Za-z0-9-]{1,64})"): "HTML public event page and checkout form",
    ("GET", "/e/([A-Za-z0-9-]{1,64})/door-code"): "HTML page that calls the documented door-code endpoint",
    ("GET", "/t/([A-Za-z0-9-]{1,64})"): "HTML ticket page (documented in prose as the buyer link)",
    ("GET", "/healthz"): "operational probe for load balancers, not part of the integrator contract",
    ("GET", "/robots.txt"): "crawler policy",
    ("GET", "/scan"): "redirect to the door scanner web app",
    ("GET", "/scan/(.*)"): "static files of the installable door scanner web app",
    ("GET", r"/static/i18n\.js"): "static browser script",
    ("GET", "/static/(.+)"): "static files of the HTML pages",
}


def _sample(path: str) -> str:
    return re.sub(r"\{\w+\}", "abc-123", path)


# --------------------------------------------------------------------------- a small JSON-schema checker
# Supports the subset ext_apidocs uses: $ref, type (string or list), enum, required, properties, items, minimum,
# maximum, minLength, maxLength, maxItems, pattern, format (date-time, uuid, email). `strict` also reports fields the
# schema does not list, which is how an undocumented new response field is caught.

class Schema:
    DATETIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)$")

    def __init__(self, spec):
        self.spec = spec

    def resolve(self, ref: str):
        assert ref.startswith("#/"), ref
        node = self.spec
        for part in ref[2:].split("/"):
            node = node[part.replace("~1", "/").replace("~0", "~")]
        return node

    @staticmethod
    def _is(kind, v) -> bool:
        return {"string": isinstance(v, str), "integer": isinstance(v, int) and not isinstance(v, bool),
                "number": isinstance(v, (int, float)) and not isinstance(v, bool), "boolean": isinstance(v, bool),
                "object": isinstance(v, dict), "array": isinstance(v, list), "null": v is None}[kind]

    def errors(self, schema, value, path="$", strict=False) -> list:
        if "$ref" in schema:
            return self.errors(self.resolve(schema["$ref"]), value, path, strict)
        errs = []
        kinds = schema.get("type")
        if kinds is not None:
            kinds = kinds if isinstance(kinds, list) else [kinds]
            if not any(self._is(k, value) for k in kinds):
                return [f"{path}: expected {kinds}, got {type(value).__name__} {str(value)[:40]!r}"]
        if "enum" in schema and value not in schema["enum"]:
            errs.append(f"{path}: {value!r} not in {schema['enum']}")
        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                errs.append(f"{path}: shorter than {schema['minLength']}")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                errs.append(f"{path}: longer than {schema['maxLength']}")
            if "pattern" in schema and not re.search(schema["pattern"], value):
                errs.append(f"{path}: {value[:40]!r} does not match {schema['pattern']}")
            fmt = schema.get("format")
            if fmt == "date-time" and not self.DATETIME.match(value):
                errs.append(f"{path}: not a date-time: {value!r}")
            if fmt == "uuid":
                try:
                    uuid.UUID(value)
                except ValueError:
                    errs.append(f"{path}: not a uuid: {value!r}")
            if fmt == "email" and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", value):
                errs.append(f"{path}: not an email: {value!r}")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                errs.append(f"{path}: {value} below {schema['minimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                errs.append(f"{path}: {value} above {schema['maximum']}")
        if isinstance(value, dict):
            for name in schema.get("required", []):
                if name not in value:
                    errs.append(f"{path}.{name}: required field missing")
            props = schema.get("properties", {})
            for k, v in value.items():
                if k in props:
                    errs += self.errors(props[k], v, f"{path}.{k}", strict)
                elif strict and props:
                    errs.append(f"{path}.{k}: field is not documented in the schema")
        if isinstance(value, list):
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                errs.append(f"{path}: more than {schema['maxItems']} items")
            if "items" in schema:
                for i, item in enumerate(value):
                    errs += self.errors(schema["items"], item, f"{path}[{i}]", strict)
        return errs


class _Tags(HTMLParser):
    """Collects (tag, attribute names) of every start tag, the way a browser would read the markup."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, [name for name, _v in attrs]))


def injected(markup: str) -> list:
    """Anything a browser would treat as script or an unexpected element: event-handler attributes, inline
    scripts and embedding elements. Escaped text such as '&lt;img onerror=...&gt;' is plain text and not reported."""
    p = _Tags()
    p.feed(markup)
    bad = [f"<{t} {a}>" for t, attrs in p.tags for a in attrs if a.startswith("on")]
    bad += [f"<{t}>" for t, _a in p.tags if t in {"img", "iframe", "object", "embed", "svg", "style", "form", "input",
                                                  "base", "video", "audio", "frame"}]
    bad += [f"<script {attrs}>" for t, attrs in p.tags if t == "script" and "src" not in attrs]
    return bad


def walk(node, path=""):
    """Yield (path, value) for every node of a JSON-like tree."""
    yield path, node
    if isinstance(node, dict):
        for k, v in node.items():
            yield from walk(v, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from walk(v, f"{path}/{i}")


def operations(spec):
    for path, item in spec["paths"].items():
        for method, op in item.items():
            yield path, method.upper(), op


def response_schema(spec, op_id, status):
    for _path, _method, op in operations(spec):
        if op["operationId"] == op_id:
            r = op["responses"][str(status)]
            if "$ref" in r:
                r = Schema(spec).resolve(r["$ref"])
            return r["content"]["application/json"]["schema"]
    raise AssertionError(f"no operation {op_id}")


# --------------------------------------------------------------------------- the page's code blocks, and a shell

PRE = re.compile(r'<pre class="code" tabindex="0"([^>]*)><code>(.*?)</code></pre>', re.S)


def code_blocks(markup: str) -> list:
    out = []
    for attrs, text in PRE.findall(markup):
        out.append({"attrs": {k: html.unescape(v) for k, v in re.findall(r'data-([a-z-]+)="([^"]*)"', attrs)},
                    "text": html.unescape(text) + "\n"})
    return out


class Shell:
    """Runs the documented shell snippets in-process. Supported on purpose: comments, NAME=value, NAME=$(printf ...),
    the openssl HMAC pipeline, $(date -u +...), and curl with -s/-S, -X, -H, -d/--data/--data-binary (also `@-` with a
    <<EOF here-document). Anything else fails the test, which keeps the printed commands inside this subset."""

    DATE = "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    SIG = re.compile(r"""printf '%s' "\$(\w+)" \| openssl dgst -sha256 -hmac "\$(\w+)" \| sed 's/\^\.\* //'""")

    def __init__(self, case, env):
        self.case, self.env = case, dict(env)

    def expand(self, s: str) -> str:
        t = datetime.fromtimestamp(self.case.clock.t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        s = s.replace(self.DATE, t)

        def var(m):
            name = m.group(1) or m.group(2)
            if name not in self.env:
                raise AssertionError(f"shell variable ${name} is used before it is set")
            return str(self.env[name])
        return re.sub(r"\$(?:\{(\w+)\}|(\w+))", var, s)

    @staticmethod
    def logical_lines(text: str):
        lines, i, buf, out = text.split("\n"), 0, "", []
        while i < len(lines):
            ln = lines[i]
            i += 1
            if ln.rstrip().endswith("\\"):
                buf += ln.rstrip()[:-1] + " "
                continue
            cmd, buf = (buf + ln).strip(), ""
            doc = None
            m = re.search(r"<<\s*'?EOF'?\s*$", cmd)
            if m:
                cmd, body = cmd[:m.start()].rstrip(), []
                while i < len(lines) and lines[i].strip() != "EOF":
                    body.append(lines[i])
                    i += 1
                i += 1
                doc = "\n".join(body) + "\n"
            out.append((cmd, doc))
        return out

    def subst(self, inner: str) -> str:
        m = self.SIG.fullmatch(inner)
        if m:
            return hmac.new(self.env[m.group(2)].encode(), self.env[m.group(1)].encode(), hashlib.sha256).hexdigest()
        if inner.startswith("printf ") and "|" not in inner:
            parts = shlex.split(inner)
            fmt, args = parts[1], [self.expand(a) for a in parts[2:]]
            assert set(re.findall(r"%.", fmt)) <= {"%s"}, fmt
            return fmt % tuple(args)
        raise AssertionError(f"unsupported command substitution: {inner}")

    def run(self, text: str) -> list:
        """Run one block; returns [(status, json)] for each curl it contains."""
        results = []
        for cmd, doc in self.logical_lines(text):
            if not cmd or cmd.startswith("#"):
                continue
            m = re.match(r"^([A-Za-z_]\w*)=(.*)$", cmd)
            if m:
                name, val = m.groups()
                if val.startswith("$(") and val.endswith(")"):
                    self.env[name] = self.subst(val[2:-1])
                else:
                    self.env[name] = self.expand("".join(shlex.split(val)))
            elif cmd.startswith("curl "):
                results.append(self.curl(shlex.split(cmd), doc))
            else:
                raise AssertionError(f"the documented block uses a command this test cannot run: {cmd[:60]}")
        return results

    def curl(self, tokens, doc):
        toks, i = [self.expand(t) for t in tokens[1:]], 0
        method, headers, data, url = None, {}, None, None
        while i < len(toks):
            t = toks[i]
            if re.fullmatch(r"-[sS]+", t):
                pass
            elif t == "-X":
                method, i = toks[i + 1], i + 1
            elif t == "-H":
                k, v = toks[i + 1].split(":", 1)
                headers[k.strip()] = v.strip()
                i += 1
            elif t in ("-d", "--data", "--data-binary", "--data-raw"):
                val = toks[i + 1]
                data = self.expand(doc) if val == "@-" else val
                i += 1
            elif t.startswith("http"):
                url = t
            else:
                raise AssertionError(f"curl option not supported by this test: {t}")
            i += 1
        assert url and url.startswith(self.env["BASE"]), url
        parts = urlsplit(url)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        ctype = headers.pop("Content-Type", None)
        r = call(self.case.app, method or ("POST" if data is not None else "GET"), path,
                 raw=data.encode("utf-8") if data is not None else None, headers=headers, ctype=ctype)
        return r.status, r.json()


def shape_problems(example, real, path="$") -> list:
    """Documented example vs the real answer: same fields (both ways) and the same JSON types."""
    if example is None:
        return []
    if isinstance(example, dict):
        if not isinstance(real, dict):
            return [f"{path}: documented as an object"]
        out = [f"{path}.{k}: documented but missing in the real answer" for k in example if k not in real]
        out += [f"{path}.{k}: real field not shown in the documented answer" for k in real if k not in example]
        for k, v in example.items():
            if k in real:
                out += shape_problems(v, real[k], f"{path}.{k}")
        return out
    if isinstance(example, list):
        if not isinstance(real, list) or (example and not real):
            return [f"{path}: documented as a non-empty list"]
        return shape_problems(example[0], real[0], f"{path}[0]") if example else []
    if isinstance(example, float):
        return [] if isinstance(real, (int, float)) and not isinstance(real, bool) else [f"{path}: documented as number"]
    kinds = (bool,) if isinstance(example, bool) else (int,) if isinstance(example, int) else (str,)
    ok = isinstance(real, kinds) and (isinstance(real, bool) == isinstance(example, bool))
    return [] if ok else [f"{path}: documented as {type(example).__name__}, real {type(real).__name__}"]


# --------------------------------------------------------------------------- shared test case

class Docs(qa_support.ApiCase):
    def spec(self) -> dict:
        r = self.req("GET", "/api/openapi.json")
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def page(self, lang="en", app=None) -> str:
        if app is None:
            r = self.req("GET", f"/developers?lang={lang}")
            self.assertEqual(r.status, 200)
            return r.text
        return ext_apidocs.render_page(app, lang)

    def live_app(self):
        """Same database, but not in test mode and without a payment provider."""
        return api.create_app(self.engine, env={}, outbox_dir=self.outbox, base_url="http://test.local",
                              limits=self.limits)

    def webhook(self, body: dict, *, sign=True, lang="en"):
        raw = json.dumps(body).encode()
        headers = {"X-Fake-Signature": self.provider.sign(raw)} if sign else {}
        return self.req("POST", f"/api/webhooks/payments?lang={lang}", raw=raw, headers=headers)

    def paid_order(self, ev, qty=1) -> dict:
        order = self.checkout(ev, qty).json()
        if order["status"] != "paid":
            done = self.req("POST", f"/api/test-payments/{order['order_id']}/complete")
            self.assertEqual(done.status, 200, done.text)
            order = done.json()
        return order


# =========================================================================== 1. the OpenAPI document

class OpenApiDocument(Docs):
    def test_served_as_json_with_the_usual_headers(self):
        r = self.req("GET", "/api/openapi.json")
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("application/json"))
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        self.assertEqual(r.headers["access-control-allow-origin"], "*")  # only this public document
        self.assertEqual(self.req("HEAD", "/api/openapi.json").body, b"")
        self.assertEqual(self.req("POST", "/api/openapi.json").status, 405)
        self.assertEqual(self.req("GET", "/api/openapi.json").body, r.body, "output must be deterministic")

    def test_required_openapi_31_fields(self):
        s = self.spec()
        self.assertRegex(s["openapi"], r"^3\.1\.\d+$")
        self.assertTrue(s["info"]["title"] and s["info"]["version"])
        self.assertEqual(s["servers"][0]["url"], "http://test.local")
        self.assertTrue(s["paths"] and s["components"]["schemas"])
        tags = {t["name"] for t in s["tags"]}
        schemes = set(s["components"]["securitySchemes"])
        seen_ids = set()
        for path, method, op in operations(s):
            where = f"{method} {path}"
            self.assertTrue(path.startswith("/"), where)
            self.assertIn(method, {"GET", "POST", "PUT", "DELETE", "PATCH"}, where)
            self.assertNotIn(op["operationId"], seen_ids, f"duplicate operationId {where}")
            seen_ids.add(op["operationId"])
            self.assertTrue(op["summary"].strip() and op["description"].strip(), where)
            self.assertTrue(op["tags"] and set(op["tags"]) <= tags, where)
            self.assertIn("security", op, f"{where}: public calls must say security: []")
            for req in op["security"]:
                self.assertTrue(set(req) <= schemes, where)
            self.assertTrue(op["responses"], where)
            for code, resp in op["responses"].items():
                self.assertRegex(code, r"^[1-5]\d\d$", where)
                self.assertTrue("$ref" in resp or resp["description"], where)
            body = op.get("requestBody")
            if body:
                self.assertIn("schema", body["content"]["application/json"], where)
            declared = {p["name"] for p in op["parameters"] if "$ref" not in p and p["in"] == "path"}
            declared |= {Schema(s).resolve(p["$ref"])["name"] for p in op["parameters"]
                         if "$ref" in p and Schema(s).resolve(p["$ref"])["in"] == "path"}
            self.assertEqual(set(re.findall(r"\{(\w+)\}", path)), declared, f"{where}: path parameters")
            self.assertTrue(any(c.startswith("2") for c in op["responses"]), where)
        self.assertEqual(seen_ids, {o[0] for o in ext_apidocs.ops(self.app)})

    def test_every_ref_resolves_and_every_schema_is_used(self):
        s = self.spec()
        sch = Schema(s)
        refs = [v["$ref"] for _p, v in walk(s) if isinstance(v, dict) and "$ref" in v]
        self.assertGreater(len(refs), 30)
        for ref in refs:
            sch.resolve(ref)  # KeyError = dangling reference
        used = {r.rsplit("/", 1)[1] for r in refs if r.startswith("#/components/schemas/")}
        for name in s["components"]["schemas"]:
            self.assertIn(name, used, f"schema {name} is defined but never referenced")
        for kind in ("parameters", "responses"):
            for name in s["components"][kind]:
                self.assertIn(f"#/components/{kind}/{name}", refs, f"{kind}/{name} is never referenced")

    def test_every_example_validates_against_its_schema(self):
        s = self.spec()
        sch = Schema(s)
        checked = 0
        for path, node in walk(s):
            if isinstance(node, dict) and "schema" in node and "/content/" in path:
                shown = []
                if "example" in node:
                    shown.append(("example", node["example"]))
                shown += [(f"examples.{k}", v["value"]) for k, v in node.get("examples", {}).items()]
                for label, value in shown:
                    self.assertEqual(sch.errors(node["schema"], value, f"{path}[{label}]", strict=True), [], path)
                    checked += 1
        self.assertGreater(checked, 36)
        for path, method, op in operations(s):  # no operation without a request and a success example
            where = f"{method} {path}"
            if "requestBody" in op:
                self.assertIn("example", op["requestBody"]["content"]["application/json"], where)
            for code, resp in op["responses"].items():
                if code.startswith("2"):
                    media = resp["content"]["application/json"]
                    self.assertTrue("example" in media or "examples" in media, f"{where} {code}")

    def test_every_documented_path_and_method_exists_in_the_app(self):
        s = self.spec()
        builtin = self.app._routes()
        seating = {(m, p) for _id, m, p, _a in ext_apidocs.SEAT_OPS}
        base = {(m, p) for _id, m, p, _a in ext_apidocs.BASE_OPS}
        ext = {(m, p): mod for _id, m, p, _a, mod in ext_apidocs.EXT_OPS}
        self.assertEqual(len(ext_apidocs.ext_ops(self.app)), len(ext_apidocs.EXT_OPS), "the full app serves them all")
        for path, method, _op in operations(s):
            sample = _sample(path)
            hits = [r for r in builtin if r[0] == method and r[1].fullmatch(sample)]
            served = [r for r in self.app.routes if r[0] == method and r[1].fullmatch(sample)]
            self.assertTrue(served, f"{method} {path} is documented but the app does not serve it")
            if (method, path) in base:   # the base API must stay a built-in route (extensions may only wrap it)
                self.assertEqual(len(hits), 1, f"{method} {path} is documented but is not a built-in route")
            elif (method, path) in seating:   # the seating API must be served by ext_seating
                self.assertEqual(hits, [])
                self.assertEqual(served[0][2].__module__, "kronvenue.ext_seating", f"{method} {path}")
            else:                        # a buyer route of another extension: served by the module its row names
                self.assertIn((method, path), ext, f"{method} {path} is in no operation table")
                self.assertEqual(hits, [])
                self.assertEqual(served[0][2].__module__, ext[(method, path)], f"{method} {path}")
            r = self.req(method, sample)
            self.assertNotEqual(r.status, 405, f"{method} {path} answers 405 Method Not Allowed")
            self.assertIn("application/json", r.headers["content-type"], f"{method} {path}")

    def test_every_extension_api_route_is_documented_or_classified(self):
        """Strict for extensions too: every /api/ route of ext_seating is in the OpenAPI file; every other extension
        module is named in OTHER_EXTENSIONS with a reason (a new extension must be classified here)."""
        s = self.spec()
        documented = set()
        for path, method, _op in operations(s):
            first = next(r for r in self.app.routes if r[0] == method and r[1].fullmatch(_sample(path)))
            documented.add((method, first[1].pattern))
        seen_modules, partly_documented = set(), set()
        for method, rx, handler in self.app.routes:
            mod = getattr(handler, "__module__", "")
            if not rx.pattern.startswith("/api/") or mod == "kronvenue.api":
                continue
            seen_modules.add(mod)
            if mod in DOCUMENTED_EXTENSIONS:
                self.assertIn((method, rx.pattern), documented,
                              f"{method} {rx.pattern} ({mod}) is not documented in /api/openapi.json")
            elif mod in PARTLY_DOCUMENTED:
                if (method, rx.pattern) in documented:
                    partly_documented.add(mod)
                else:   # a venue tool; a buyer-facing route of such a module must be documented
                    self.assertFalse(rx.pattern.startswith(BUYER_PREFIXES),
                                     f"{method} {rx.pattern} ({mod}) is a buyer route: document it in ext_apidocs.EXT_OPS")
            else:
                self.assertIn(mod, OTHER_EXTENSIONS, f"{method} {rx.pattern}: extension module {mod} is unclassified: "
                              "document its routes in ext_apidocs.py or add the module to OTHER_EXTENSIONS")
        for mod, why in {**OTHER_EXTENSIONS, **PARTLY_DOCUMENTED}.items():
            self.assertTrue(why.strip(), mod)
        self.assertFalse(set(OTHER_EXTENSIONS) & set(PARTLY_DOCUMENTED))
        self.assertEqual(partly_documented, set(PARTLY_DOCUMENTED), "a partly documented module documents something")
        self.assertIn("kronvenue.ext_seating", seen_modules)
        self.assertTrue(seen_modules - DOCUMENTED_EXTENSIONS <= set(OTHER_EXTENSIONS) | set(PARTLY_DOCUMENTED))

    def test_every_builtin_route_is_documented_or_excluded_with_a_reason(self):
        s = self.spec()
        documented = set()
        for path, method, _op in operations(s):
            for m, rx, _h in self.app._routes():
                if m == method and rx.fullmatch(_sample(path)):
                    documented.add((m, rx.pattern))
        present = {(m, rx.pattern) for m, rx, _h in self.app._routes()}
        for key in sorted(present - documented - set(EXCLUDED)):
            self.fail(f"route {key[0]} {key[1]} is neither documented in /api/openapi.json nor listed in EXCLUDED "
                      f"(tests/test_apidocs.py) with a reason: document it in kronvenue/ext_apidocs.py")
        for key, why in EXCLUDED.items():
            self.assertTrue(why.strip(), key)
            self.assertIn(key, present, f"EXCLUDED lists {key} but the app has no such route any more")
            self.assertNotIn(key, documented, f"{key} is both documented and excluded")
            self.assertFalse(key[1].startswith("/api/"), f"{key}: /api/ routes may not be excluded")

    def test_internal_and_test_only_routes_are_not_leaked(self):
        s = self.spec()
        for path in s["paths"]:
            for banned in ("/static", "/scan", "/e/", "/t/", "/dashboard", "/start", "/healthz", "/robots",
                           "/developers", "/openapi"):
                self.assertFalse(path.startswith(banned), path)
        test_ops = [(p, op) for p, m, op in operations(s) if "test-payments" in p]
        self.assertEqual(len(test_ops), 1)
        path, op = test_ops[0]
        self.assertEqual(op["tags"], ["Test mode"])
        self.assertTrue(op["x-test-mode-only"])
        self.assertIn("test mode", op["description"].lower())
        self.assertIn("404", op["description"])
        text = json.dumps(s)
        for internal in ("api_key_hash", "invite_hash", "access_hash", "TICKET_MASTER_SECRET", "payout_account",
                         "scanner_sessions", "psp_events"):
            self.assertNotIn(internal, text)

    def test_money_is_integer_bani_everywhere(self):
        s = self.spec()
        sch = s["components"]["schemas"]
        self.assertEqual(sch["Bani"]["type"], "integer")
        geometry = {"x", "y", "rot", "min_x", "min_y", "max_x", "max_y"}   # seat drawing coordinates, not money
        for path, node in walk(s):
            if isinstance(node, dict) and node.get("type") == "number":
                self.assertIn(path.rsplit("/", 1)[-1], geometry, f"{path}: a float type would let money be a float")
        for name, schema in sch.items():
            for prop, p in schema.get("properties", {}).items():
                if prop.endswith("_bani"):
                    kinds = p.get("type") or Schema(s).resolve(p["$ref"])["type"]
                    self.assertIn("integer", kinds if isinstance(kinds, list) else [kinds], f"{name}.{prop}")
        self.assertIn("bani", s["info"]["description"])
        self.assertIn("never a float", s["info"]["description"])

    def test_error_format_is_documented_for_every_failure_status(self):
        s = self.spec()
        sch = Schema(s)
        self.assertEqual(s["components"]["schemas"]["Error"]["required"], ["error", "message"])
        for path, method, op in operations(s):
            for code, resp in op["responses"].items():
                if code.startswith("2"):
                    continue
                resp = sch.resolve(resp["$ref"]) if "$ref" in resp else resp
                self.assertEqual(resp["content"]["application/json"]["schema"], {"$ref": "#/components/schemas/Error"},
                                 f"{method} {path} {code}")
        self.assertIn("429", s["paths"]["/api/checkout"]["post"]["responses"])
        self.assertIn("Retry-After", s["components"]["responses"]["RateLimited"]["headers"])

    def test_error_codes_match_the_source(self):
        """Every (status, code) the app can produce is in the docs table and in the Error enum."""
        src = inspect.getsource(api)
        pairs = {(int(st), code) for st, code in re.findall(r'ApiError\(\s*(\d{3}),\s*"([a-z_]+)"', src)}
        pairs |= {(status, code) for code, status in api.CODE_STATUS.items()}   # engine error codes
        pairs |= {(401, "bad_signature"), (400, "bad_payload")}  # payments.PaymentError codes, mapped in api_webhook
        pairs |= {(400, code) for code in buyer.API_CODES}  # kronvenue.validation codes, raised by ValidationApiError
        # ext_seating answers 409 seat_taken with a hand-built JSON body: {"error": "seat_taken", ...}, 409)
        pairs |= {(int(st), code) for code, st in re.findall(r'\{"error": "([a-z_]+)"[^}]*\}, (\d{3})\)',
                                                              inspect.getsource(ext_seating))}
        # the documented buyer routes of other extensions (ext_apidocs.EXT_OPS) add codes; each must be in their source
        from kronvenue import age, ext_bundles, ext_members, ext_prices
        evidence = {
            (400, "age_required"): [(age, r'AgeError\("age_required"'),
                                    (ext_bundles, r'ApiError\(400, e\.code, e\.key')],
            (400, "member_token"): [(ext_prices, r'ApiError\(400, "member_token"')],
            (400, "code_wrong"): [(ext_members, r'f"code_\{res\[.reason.\]\}"'), (ext_members, r'"wrong":')],
            (400, "code_expired"): [(ext_members, r'f"code_\{res\[.reason.\]\}"'), (ext_members, r'"expired":')],
            (400, "code_attempts"): [(ext_members, r'f"code_\{res\[.reason.\]\}"'), (ext_members, r'"attempts":')],
        }
        for pair, proofs in evidence.items():
            for mod, rx in proofs:
                self.assertRegex(inspect.getsource(mod), rx, f"{pair}: no longer in {mod.__name__}")
            pairs.add(pair)
        self.assertEqual({(int(r[1]), r[0]) for r in ext_apidocs.EXT_ERROR_ROWS}, set(evidence))
        documented = {(int(status), code) for code, status, _t, _r in ext_apidocs.error_rows(self.app)}
        self.assertEqual(sorted(pairs - documented), [], "error codes the app can return but the docs table lacks")
        self.assertEqual(sorted(documented - pairs - {(500, "server_error")}), [], "documented but not in the source")
        self.assertEqual(set(self.spec()["components"]["schemas"]["Error"]["properties"]["error"]["enum"]),
                         {code for _s, code in documented})

    def test_real_errors_use_documented_codes(self):
        documented = {(int(status), code) for code, status, _t, _r in ext_apidocs.error_rows(self.app)}
        probes = [
            self.req("POST", "/api/venues", raw=b"{", ctype="application/json"),
            self.req("POST", "/api/venues", raw=b"{}", ctype="text/plain"),
            self.req("POST", "/api/venues", raw=b"{" + b" " * (api.MAX_BODY + 1) + b"}", ctype="application/json"),
            self.req("DELETE", "/api/venues"),
            self.req("GET", "/api/venues/me"),
            self.req("GET", f"/api/orders/{uuid.uuid4()}"),
            self.req("POST", "/api/scanner/login", body={"event_id": "x", "door_code": "000000"}),
            self.req("POST", "/api/webhooks/payments", raw=b"{}"),
            self.req("POST", "/api/venues", body={"owner_email": "nope"}),
        ]
        for r in probes:
            j = r.json()
            self.assertEqual(set(j), {"error", "message"})
            self.assertIn((r.status, j["error"]), documented)

    def test_rate_limits_in_the_document_are_the_apps_own(self):
        s = self.spec()
        for name, row in s["x-rate-limits"].items():
            rl = self.app.rl[name]
            self.assertEqual((row["limit"], row["window_minutes"]), (rl.limit, round(rl.window / 60)), name)
        self.assertIn("429", s["info"]["description"])
        self.assertIn("Retry-After", s["info"]["description"])
        small = api.create_app(self.engine, env={"KRONVENUE_ENV": "test"}, provider=self.provider,
                               limits={"checkout": (7, 600)}, outbox_dir=self.outbox)
        self.assertEqual(ext_apidocs.build_openapi(small)["x-rate-limits"]["checkout"]["limit"], 7)
        self.assertIn("7 per 10 minutes", json.dumps(ext_apidocs.build_openapi(small)))

    def test_pricing_facts_in_the_document_come_from_pricing_py(self):
        facts = self.spec()["x-pricing"]
        self.assertEqual(facts["free_trial"]["events_per_venue"], pricing.FREE_EVENTS)
        self.assertEqual(facts["free_trial"]["max_tickets_per_event"], pricing.FREE_EVENT_MAX_TICKETS)
        self.assertEqual(facts["flat_fee_after_trial"]["small_event_bani"], pricing.FLAT_FEE_SMALL_BANI)
        self.assertEqual(facts["flat_fee_after_trial"]["big_event_bani"], pricing.FLAT_FEE_BIG_BANI)
        self.assertEqual(facts["flat_fee_after_trial"]["big_event_if_capacity_above"], pricing.BIG_EVENT_MIN_CAPACITY)
        self.assertEqual(facts["buyer_fee"]["rate_bps"], pricing.BUYER_FEE_BPS)
        self.assertEqual(facts["buyer_fee"]["fixed_bani_per_order"], pricing.BUYER_FEE_FIXED_BANI)
        bands = facts["commission_bands"]
        self.assertEqual(len(bands), len(pricing.BANDS))
        for row, band in zip(bands, pricing.BANDS):
            self.assertEqual((row["rate_bps"], row["min_bani_per_ticket"]), (band.bps, band.min_bani))
        self.assertEqual([b["from_ticket"] for b in bands][0], 1)
        self.assertIsNone(bands[-1]["to_ticket"])
        self.assertFalse(facts["collected"])

    def test_nothing_is_hard_coded_twice_changing_pricing_changes_the_docs(self):
        fake_bands = (pricing.Band(111, 123, 77), pricing.Band(10**12, 99, 11))
        with mock.patch.multiple(pricing, FREE_EVENTS=7, FREE_EVENT_MAX_TICKETS=4321, FLAT_FEE_SMALL_BANI=31337,
                                 FLAT_FEE_BIG_BANI=42424, BIG_EVENT_MIN_CAPACITY=987, BUYER_FEE_BPS=350,
                                 BUYER_FEE_FIXED_BANI=777, BANDS=fake_bands):
            spec = self.spec()
            ro, en = self.page("ro"), self.page("en")
        text = json.dumps(spec)
        for n in ("4321", "31337", "42424", "987", "777"):
            self.assertIn(n, text)
        self.assertEqual(spec["x-pricing"]["free_trial"]["events_per_venue"], 7)
        self.assertEqual(spec["x-pricing"]["commission_bands"][0]["to_ticket"], 111)
        self.assertEqual(spec["x-pricing"]["buyer_fee"]["rate_bps"], 350)
        for lang, markup, sep in (("ro", ro, ","), ("en", en, ".")):
            for bani, shown in ((31337, f"313{sep}37"), (42424, f"424{sep}24"), (777, f"7{sep}77")):
                self.assertEqual(pages.money(bani, lang), shown + " RON")
                self.assertIn(shown + " RON", markup, f"{lang}: {bani} bani not shown")
            for n in ("4321", "987", f"1{sep}23%", f"3{sep}5%"):  # trial cap, big-event cut-off, band 1 rate, buyer fee
                self.assertIn(n, markup, f"{lang}: {n} not shown")

    def test_free_trial_and_flat_fee_facts_are_true(self):
        key = self.venue(capacity=500)
        h = {"X-Venue-Key": key}
        big = pricing.BIG_EVENT_MIN_CAPACITY
        caps = [big + 50] * pricing.FREE_EVENTS + [big, big + 1]   # trial events asked for more than the trial cap
        made = []
        for cap in caps:
            r = self.req("POST", "/api/events", headers=h, body={"title": "E", "starts_at": STARTS, "capacity": cap,
                                                                  "price_bani": 3000})
            self.assertEqual(r.status, 201, r.text)
            self.assertEqual(r.json()["capacity"], cap, "the cap is applied at publish time, not at creation")
            made.append(self.req("POST", f"/api/events/{r.json()['id']}/publish", headers=h).json())
        trial = made[:pricing.FREE_EVENTS]
        for ev in trial:
            self.assertEqual((ev["tier"], ev["flat_fee_bani"]), ("free_trial", 0))
            self.assertEqual(ev["capacity"], pricing.FREE_EVENT_MAX_TICKETS)
        small, large = made[pricing.FREE_EVENTS:]
        self.assertEqual((small["tier"], small["flat_fee_bani"]), ("standard", pricing.FLAT_FEE_SMALL_BANI))
        self.assertEqual((large["tier"], large["flat_fee_bani"]), ("standard", pricing.FLAT_FEE_BIG_BANI))
        self.assertEqual((small["capacity"], large["capacity"]), (big, big + 1))
        again = self.req("POST", f"/api/events/{made[0]['id']}/publish", headers=h).json()  # publish is repeatable
        self.assertEqual((again["tier"], again["capacity"]), ("free_trial", pricing.FREE_EVENT_MAX_TICKETS))
        venue = self.req("GET", "/api/venues/me", headers=h).json()
        self.assertEqual((venue["free_events_left"], venue["free_events_total"], venue["free_event_max_tickets"]),
                         (0, pricing.FREE_EVENTS, pricing.FREE_EVENT_MAX_TICKETS))

    def test_buyer_fee_and_commission_facts_are_true(self):
        key = self.venue(capacity=500)
        h = {"X-Venue-Key": key}
        for _ in range(pricing.FREE_EVENTS):  # use up the free trial
            self.event(key, capacity=10)
        ev = self.event(key, capacity=50, price=3000)
        detail = self.req("GET", f"/api/public/events/{ev['id']}").json()
        for q in detail["quotes"]:
            z = pricing.quote_order(3000, q["qty"])
            self.assertEqual((q["subtotal_bani"], q["buyer_fee_bani"], q["total_bani"]), (z.subtotal, z.buyer_fee, z.total))
        order = self.checkout(ev, 4).json()
        self.assertEqual(order["total_bani"], pricing.quote_order(3000, 4).total)
        self.req("POST", f"/api/test-payments/{order['order_id']}/complete")
        row = self.req("GET", "/api/venues/me/dashboard", headers=h).json()
        mine = next(r for r in row["events"] if r["event"]["id"] == ev["id"])
        self.assertEqual(mine["commission_bani"], pricing.commission(0, 4, 3000))
        self.assertEqual(mine["buyer_fees_bani"], pricing.quote_order(3000, 4).buyer_fee)
        free = self.event(key, capacity=50, price=0)  # a free event: no fee, no commission
        self.assertEqual(self.checkout(free, 2).json()["buyer_fee_bani"], 0)

    def test_idempotency_rule_is_documented_and_true(self):
        s = self.spec()
        prop = s["components"]["schemas"]["CheckoutRequest"]["properties"]["idempotency_key"]
        self.assertEqual(prop["pattern"], api.IDEM_RE.pattern)
        self.assertEqual((prop["minLength"], prop["maxLength"]), (ext_apidocs.IDEM_MIN, ext_apidocs.IDEM_MAX))
        desc = s["paths"]["/api/checkout"]["post"]["description"]
        for word in ("idempotency_key", "same order", "different email, name, phone or quantity", "400 bad_input"):
            self.assertIn(word, desc.replace("`", ""))
        ev = self.event(self.venue())
        body = {"event_id": ev["id"], "email": "a@example.com", "qty": 2, "idempotency_key": "docs-key-0001", **BUYER}
        first = self.req("POST", "/api/checkout", body=body).json()
        self.assertEqual(self.req("POST", "/api/checkout", body=body).json()["order_id"], first["order_id"])
        for change in ({"email": "b@example.com"}, {"qty": 3}, {"name": "Maria Ionescu"}, {"phone": "0733 123 456"}):
            other = self.req("POST", "/api/checkout", body={**body, **change})
            self.assertEqual((other.status, other.json()["error"]), (400, "bad_input"), change)
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}").json()["remaining"], 48)

    def test_private_event_behaviour_is_documented_and_true(self):
        s = self.spec()
        op = s["paths"]["/api/public/events/{event_id}"]["get"]
        names = {Schema(s).resolve(p["$ref"])["name"] for p in op["parameters"] if "$ref" in p}
        self.assertIn("X-Invite-Token", names)
        self.assertIn("404 not_found", op["description"].replace("`", ""))
        key = self.venue()
        h = {"X-Venue-Key": key}
        made = self.req("POST", "/api/events", headers=h, body={"title": "Secret", "starts_at": STARTS, "capacity": 10,
                                                                 "price_bani": 1000, "visibility": "private"}).json()
        self.assertTrue(made["invite_token"] and made["invite_url"])
        self.req("POST", f"/api/events/{made['id']}/publish", headers=h)
        self.assertEqual(self.req("GET", "/api/public/events").json()["events"], [])
        for hdr in ({}, {"X-Invite-Token": "wrong"}):
            r = self.req("GET", f"/api/public/events/{made['id']}", headers=hdr)
            self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))
        self.assertEqual(self.req("GET", f"/api/public/events/{made['id']}",
                                  headers={"X-Invite-Token": made["invite_token"]}).status, 200)
        r = self.req("POST", "/api/checkout", body={"event_id": made["id"], "email": "a@example.com", "qty": 1,
                                                    "idempotency_key": "private-key-1", "invite_token": made["invite_token"],
                                                    **BUYER})
        self.assertEqual(r.status, 200, r.text)
        self.assertNotIn("invite_token", self.req("GET", f"/api/public/events/{made['id']}",
                                                  headers={"X-Invite-Token": made["invite_token"]}).text)

    def test_webhook_behaviour_matches_the_documentation(self):
        ev = self.event(self.venue(), price=3000)
        order = self.checkout(ev, 1).json()
        oid, total = order["order_id"], order["total_bani"]
        base = {"psp_event_id": "evt-doc-1", "order_id": oid, "psp_ref": "ref-doc-1", "paid": True,
                "amount_bani": total, "currency": "RON"}
        r = self.webhook(base, sign=False)
        self.assertEqual((r.status, r.json()["error"]), (401, "bad_signature"))
        r = self.webhook({**base, "amount_bani": total - 1})
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"))
        r = self.webhook({"nope": 1})
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_payload"))
        r = self.webhook({**base, "order_id": str(uuid.uuid4())})
        self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))
        r = self.webhook({**base, "paid": False, "psp_event_id": "evt-doc-0"})
        self.assertEqual((r.status, r.json()), (200, {"ok": True}))
        self.assertEqual(self.req("GET", f"/api/orders/{oid}").json()["status"], "pending")
        self.assertEqual(self.webhook(base).json(), {"ok": True})
        self.assertEqual(self.webhook(base).json(), {"ok": True})  # replay: same answer, nothing changes
        again = self.webhook({**base, "psp_event_id": "evt-doc-2", "psp_ref": "ref-doc-2"})
        self.assertEqual(again.status, 200)
        got = self.req("GET", f"/api/orders/{oid}").json()
        self.assertEqual((got["status"], len(got["tickets"])), ("paid", 1))

    def test_late_payment_after_expiry_matches_the_documentation(self):
        ev = self.event(self.venue(), capacity=1, price=3000)
        first = self.checkout(ev, 1).json()
        self.clock.t += engine.HOLD_SECONDS + 5
        self.req("GET", "/api/public/events")  # the sweep releases the hold
        self.assertEqual(self.req("GET", f"/api/orders/{first['order_id']}").json()["status"], "expired")
        late = {"psp_event_id": "late-1", "order_id": first["order_id"], "psp_ref": "late-ref-1", "paid": True,
                "amount_bani": first["total_bani"]}
        self.assertEqual(self.webhook(late).status, 200)  # stock still free: tickets are issued
        self.assertEqual(self.req("GET", f"/api/orders/{first['order_id']}").json()["status"], "paid")
        second_event = self.event(self.venue(), capacity=1, price=3000)
        a = self.checkout(second_event, 1).json()
        self.clock.t += engine.HOLD_SECONDS + 5
        self.checkout(second_event, 1)  # someone else takes the only place
        late = {"psp_event_id": "late-2", "order_id": a["order_id"], "psp_ref": "late-ref-2", "paid": True,
                "amount_bani": a["total_bani"]}
        self.assertEqual(self.webhook(late).status, 200)
        got = self.req("GET", f"/api/orders/{a['order_id']}").json()
        self.assertEqual(got["status"], "refund_due")
        self.assertNotIn("tickets", got)

    def test_cors_claim_is_true(self):
        for path in ("/api/public/events", "/api/venues/me", "/api/checkout"):
            for method in ("GET", "POST", "OPTIONS"):
                r = self.req(method, path, headers={"Origin": "https://shop.example.com"})
                self.assertNotIn("access-control-allow-origin", r.headers, f"{method} {path}")
        self.assertEqual(self.req("OPTIONS", "/api/checkout").status, 405)

    def test_documented_gaps_are_still_gaps(self):
        """The page lists what is not available. If one of these appears, the 'Not available yet' list must change."""
        i = r"([A-Za-z0-9-]{1,64})"
        have = {(m, rx.pattern) for m, rx, _h in self.app.routes}
        for method, pattern in [("GET", "/api/orders"), ("GET", "/api/tickets"), ("GET", "/api/events"),
                                ("GET", f"/api/events/{i}"), ("PUT", f"/api/events/{i}"),
                                ("DELETE", f"/api/events/{i}"),
                                ("POST", f"/api/events/{i}/unpublish"), ("POST", f"/api/orders/{i}/refund"),
                                ("POST", "/api/refunds"), ("POST", "/api/webhooks/outbound"),
                                ("DELETE", "/api/venues/me"), ("POST", "/api/venues/me/key")]:
            self.assertNotIn((method, pattern), have, f"{method} {pattern} now exists: update 'Not available yet'")
        html_en = self.page("en")
        self.assertIn("No outbound webhooks", html_en)
        self.assertIn("pagination", html_en)


class BoundaryProbes(Docs):
    """The limits printed in the schemas are the limits the server enforces (one under, exactly at, one over)."""

    def setUp(self):
        super().setUp()
        self.s = self.spec()["components"]["schemas"]
        self.n_emails = 0

    def lim(self, schema, prop, what):
        return self.s[schema]["properties"][prop][what]

    def put_profile(self, key, **over):
        body = {"name": "Club", "address": "Str. 1", "city": "Cluj", "capacity": 5000, "company_tax_id": "RO7770001"}
        body.update(over)
        return self.req("PUT", "/api/venues/me/profile", headers={"X-Venue-Key": key}, body=body).status

    def test_profile_limits(self):
        key = self.req("POST", "/api/venues", body={"owner_email": "probe@example.com"}).json()["api_key"]
        for prop, field in (("name", "name"), ("address", "address"), ("city", "city"),
                            ("company_tax_id", "company_tax_id")):
            n = self.lim("ProfileRequest", prop, "maxLength")
            value = lambda k: ("A" * k) if field == "company_tax_id" else ("x" * k)  # noqa: E731
            self.assertEqual(self.put_profile(key, **{field: value(n)}), 200, f"{prop} at {n}")
            self.assertEqual(self.put_profile(key, **{field: value(n + 1)}), 400, f"{prop} at {n + 1}")
            self.assertEqual(self.put_profile(key, **{field: ""}), 400, f"{prop} empty")
        lo, hi = (self.lim("ProfileRequest", "capacity", w) for w in ("minimum", "maximum"))
        self.assertEqual([self.put_profile(key, capacity=c) for c in (lo - 1, lo, hi, hi + 1)], [400, 200, 200, 400])
        self.assertEqual(self.put_profile(key, capacity=True), 400)
        self.assertEqual(self.put_profile(key, capacity="10"), 400)

    def test_payout_limit(self):
        key = self.req("POST", "/api/venues", body={"owner_email": "probe2@example.com"}).json()["api_key"]
        n = self.lim("PayoutRequest", "account_ref", "maxLength")
        h = {"X-Venue-Key": key}
        self.assertEqual(self.req("POST", "/api/venues/me/payout", headers=h, body={"account_ref": "p" * n}).status, 200)
        self.assertEqual(self.req("POST", "/api/venues/me/payout", headers=h, body={"account_ref": "p" * (n + 1)}).status, 400)

    def test_event_limits(self):
        key = self.venue(capacity=ext_apidocs.CAPACITY_MAX)
        h = {"X-Venue-Key": key}

        def make(**over):
            body = {"title": "T", "starts_at": STARTS, "capacity": 10, "price_bani": 100}
            body.update(over)
            return self.req("POST", "/api/events", headers=h, body=body).status
        lo, hi = (self.lim("CreateEventRequest", "capacity", w) for w in ("minimum", "maximum"))
        self.assertEqual([make(capacity=c) for c in (lo - 1, lo, hi, hi + 1)], [400, 201, 201, 400])
        lo, hi = (self.lim("CreateEventRequest", "price_bani", w) for w in ("minimum", "maximum"))
        self.assertEqual([make(price_bani=p) for p in (lo - 1, lo, hi, hi + 1)], [400, 201, 201, 400])
        n = self.lim("CreateEventRequest", "title", "maxLength")
        self.assertEqual([make(title="t" * k) for k in (n, n + 1)], [201, 400])
        self.assertEqual(make(visibility="secret"), 400)
        self.assertEqual(make(starts_at="2001-01-01T00:00:00Z"), 400)  # must be in the future
        self.assertEqual(self.req("POST", "/api/events", headers=h, body={"title": "no date", "capacity": 5,
                                                                           "price_bani": 1}).status, 400)

    def test_checkout_limits(self):
        key = self.venue(capacity=ext_apidocs.CAPACITY_MAX)
        ev = self.event(key, capacity=ext_apidocs.CAPACITY_MAX, price=3000)

        def co(**over):
            self.n_emails += 1
            body = {"event_id": ev["id"], "email": f"probe{self.n_emails}@example.com", "qty": 1,
                    "idempotency_key": f"probe-key-{self.n_emails:08d}", **BUYER}
            body.update(over)
            return self.req("POST", "/api/checkout", body=body).status
        lo, hi = (self.lim("CheckoutRequest", "qty", w) for w in ("minimum", "maximum"))
        self.assertEqual([co(qty=q) for q in (lo - 1, lo, hi, hi + 1)], [400, 200, 200, 400])
        lo, hi = (self.lim("CheckoutRequest", "idempotency_key", w) for w in ("minLength", "maxLength"))
        self.assertEqual([co(idempotency_key="k" * n) for n in (lo - 1, lo, hi, hi + 1)], [400, 200, 200, 400])
        self.assertEqual(co(idempotency_key="bad key!!"), 400)
        n = self.lim("CheckoutRequest", "email", "maxLength")
        # the longest address the rules allow: 64 before the @, domain parts of at most 63, 254 in all
        long_ok = "a" * 64 + "@" + "b" * 63 + "." + "c" * 63 + "." + "d" * (n - 64 - 1 - 63 - 1 - 63 - 1 - 3) + ".ro"
        self.assertEqual((len(long_ok), co(email=long_ok), co(email="x" + long_ok)), (n, 200, 400))
        self.assertEqual(co(email="a@" + "b" * 64 + ".ro"), 400)   # a domain part of 64 is one too long
        n = self.lim("CheckoutRequest", "invite_token", "maxLength")
        self.assertEqual([co(invite_token="t" * k) for k in (n, n + 1)], [200, 400])

    def test_scanner_limits_and_body_size(self):
        key = self.venue()
        ev = self.event(key)
        code = self.req("POST", f"/api/events/{ev['id']}/door-code", headers={"X-Venue-Key": key}).json()["door_code"]
        self.assertRegex(code, self.s["DoorCode"]["properties"]["door_code"]["pattern"])
        sess = self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": code}).json()["session"]
        auth = {"Authorization": f"Bearer {sess}"}
        n = self.lim("ScanRequest", "token", "maxLength")

        def scan(**over):
            body = {"token": "T" * 43, "device_id": "d", "scanned_at": "2030-03-10T12:00:00Z"}
            body.update(over)
            return self.req("POST", "/api/scanner/scan", headers=auth, body=body).status
        self.assertEqual([scan(token="T" * k) for k in (n, n + 1)], [200, 400])
        n = self.lim("ScanRequest", "device_id", "maxLength")
        self.assertEqual([scan(device_id="d" * k) for k in (n, n + 1)], [200, 400])
        cap = self.lim("SyncRequest", "scans", "maxItems")

        def sync(count, token="T"):
            scans = [{"token": token, "scanned_at": "2030-03-10T12:00:00Z"}] * count
            return self.req("POST", "/api/scanner/sync", headers=auth, body={"device_id": "d", "scans": scans}).status
        self.assertEqual([sync(cap), sync(cap + 1)], [200, 400])  # short tokens: the count limit is what bites
        # with realistic tokens the 64 KiB body limit bites first, which is why the docs say "about N per call"
        real = ext_apidocs.sync_practical_limit()
        self.assertLess(real, cap)
        def compact(count):  # compact JSON, as the documented number assumes (Python's default adds spaces)
            scans = [{"token": f"{i:043d}", "scanned_at": "2030-03-10T12:00:00.000Z"} for i in range(count)]
            raw = json.dumps({"device_id": "d", "scans": scans}, separators=(",", ":")).encode()
            return self.req("POST", "/api/scanner/sync", headers=auth, raw=raw, ctype="application/json")
        ok = compact(real)
        self.assertEqual((ok.status, len(ok.json()["results"])), (200, real), ok.text[:200])
        self.assertEqual(compact(real + 60).status, 413)
        # body size: exactly MAX_BODY bytes is read, one more is refused
        pad = lambda total: b'{"owner_email":"x","p":"' + b"a" * (total - 26) + b'"}'  # noqa: E731
        ok = self.req("POST", "/api/venues", raw=pad(api.MAX_BODY), ctype="application/json")
        self.assertEqual((len(pad(api.MAX_BODY)), ok.status), (api.MAX_BODY, 400))
        self.assertNotEqual(ok.json()["error"], "too_large")
        self.assertEqual(self.req("POST", "/api/venues", raw=pad(api.MAX_BODY + 1), ctype="application/json").status, 413)
        self.assertEqual(self.s["Error"]["properties"]["error"]["enum"].count("too_large"), 1)

    def test_scan_results_and_sessions_match_the_documentation(self):
        key = self.venue()
        ev = self.event(key)
        order = self.paid_order(ev, 1)
        token = order["tickets"][0]["token"]
        h = {"X-Venue-Key": key}
        code = self.req("POST", f"/api/events/{ev['id']}/door-code", headers=h).json()["door_code"]
        sess = self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": code}).json()["session"]
        auth = {"Authorization": f"Bearer {sess}"}
        scan = lambda t, at: self.req("POST", "/api/scanner/scan", headers=auth, body={  # noqa: E731
            "token": t, "device_id": "p1", "scanned_at": at}).json()
        self.assertEqual(scan(token, "2030-03-10T12:00:00Z")["result"], "accepted")
        dup = scan(token, "2030-03-10T12:00:05Z")
        self.assertEqual((dup["result"], dup["first_scanned_at"] is not None), ("duplicate", True))
        self.assertEqual(scan("Z" * 43, "2030-03-10T12:00:06Z")["result"], "forged")
        other = self.event(key)
        other_order = self.paid_order(other, 1)
        self.assertEqual(scan(other_order["tickets"][0]["token"], "2030-03-10T12:00:07Z")["result"], "wrong_event")
        self.assertEqual(set(self.s["ScanResult"]["properties"]["result"]["enum"]),
                         {"accepted", "duplicate", "forged", "wrong_event", "void"})
        # a new door code ends the session, as documented
        self.req("POST", f"/api/events/{ev['id']}/door-code", headers=h)
        self.assertEqual(self.req("GET", "/api/scanner/manifest", headers=auth).status, 401)
        self.assertEqual(engine.SESSION_SECONDS, 16 * 3600)


# =========================================================================== reserved seating

class SeatedCase(Docs):
    """Reserved seating: every answer is validated strictly against the OpenAPI response schema."""

    def setUp(self):
        super().setUp()
        self._spec = None

    @property
    def doc(self):
        if self._spec is None:
            self._spec = self.spec()
        return self._spec

    def documented(self, op_id, resp):
        """The answer has the documented status, content type and (strictly) the documented fields."""
        status = resp.status
        self.assertIn(str(status), next(op for _p, _m, op in operations(self.doc) if op["operationId"] == op_id)["responses"],
                      f"{op_id}: HTTP {status} is not documented: {resp.text[:200]}")
        schema = response_schema(self.doc, op_id, status)
        self.assertEqual(Schema(self.doc).errors(schema, resp.json(), strict=True), [], f"{op_id} {status}")
        return resp.json()

    def seated(self, key, *, publish=False, price=3000, cap=10, vip=1000, **layout):
        h = {"X-Venue-Key": key}
        ev = self.req("POST", "/api/events", headers=h, body={
            "title": "Cinema", "starts_at": STARTS, "capacity": cap, "price_bani": price}).json()
        body = {"kind": "screening_room", "rows": 4, "seats_first_row": 6, "vip_rows": 1, "wheelchair": 2,
                "vip_surcharge_bani": vip}
        body.update(layout)
        r = self.req("POST", f"/api/events/{ev['id']}/layout", headers=h, body=body)
        self.assertEqual(r.status, 200, r.text)
        if publish:
            self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h).status, 200)
        return ev["id"], r.json()

    def seat_checkout(self, event_id, seats, email="buyer@example.com", key=None, lang="en", **extra):
        body = {"event_id": event_id, "email": email, "qty": len(seats), "seats": seats,
                "idempotency_key": key or f"k-{uuid.uuid4()}", **BUYER}
        body.update(extra)
        return self.req("POST", f"/api/checkout?lang={lang}", body=body)


class SeatingDocs(SeatedCase):
    def test_the_openapi_file_describes_the_seating_surface(self):
        s = self.doc
        ids = {op["operationId"] for _p, _m, op in operations(s)}
        for op_id, method, path, _auth in ext_apidocs.SEAT_OPS:
            self.assertIn(op_id, ids)
            self.assertIn(method.lower(), s["paths"][path])
        self.assertIn("Seating", {t["name"] for t in s["tags"]})
        schemas = s["components"]["schemas"]
        self.assertIn("seat_taken", schemas["Error"]["properties"]["error"]["enum"])
        self.assertEqual(schemas["Error"]["properties"]["seats"]["type"], "array")
        req = schemas["LayoutRequest"]["properties"]
        self.assertEqual(req["kind"]["enum"], list(ext_seating.KINDS))
        self.assertEqual(schemas["LayoutRequest"]["required"], ["kind"])
        for name, (lo, hi) in ext_seating.PARAM_RANGES.items():
            self.assertEqual((req[name]["minimum"], req[name]["maximum"]), (lo, hi), name)
        self.assertEqual(req["vip_from"]["enum"], list(ext_seating.VIP_FROM))
        seats = schemas["CheckoutRequest"]["properties"]["seats"]
        self.assertEqual((seats["maxItems"], seats["items"]["pattern"]),
                         (engine.MAX_QTY, engine._SEAT_ID_RE.pattern.replace("A-Z", "A-Za-z")))
        self.assertIn("seats", schemas["CheckoutRequest"]["properties"])
        self.assertNotIn("seats", schemas["CheckoutRequest"]["required"])
        self.assertIn("seat", schemas["Ticket"]["properties"])
        self.assertNotIn("seat", schemas["Ticket"]["required"])
        self.assertIn("seats", schemas["Order"]["properties"])
        self.assertNotIn("seats", schemas["Order"]["required"])
        self.assertNotIn("quotes", schemas["PublicEventDetail"]["required"])
        self.assertIn("seating", schemas["PublicEventDetail"]["properties"])
        self.assertEqual(s["paths"]["/api/checkout"]["post"]["responses"]["409"],
                         {"$ref": "#/components/responses/SeatTaken"})
        self.assertIn("400", s["paths"]["/api/events/{event_id}/publish"]["post"]["responses"])
        desc = s["paths"]["/api/events/{event_id}/publish"]["post"]["description"]
        self.assertIn(f"more than {pricing.FREE_EVENT_MAX_TICKETS} seats", desc)
        self.assertIn("qty", s["paths"]["/api/checkout"]["post"]["description"])
        self.assertIn("RateLimited", json.dumps(s["paths"]["/api/orders/{order_id}/cancel"]))
        self.assertEqual(s["x-rate-limits"]["seat_map"]["limit"], self.app.rl["seat_map"].limit)

    def test_the_page_has_a_seating_section_and_the_seated_quick_start(self):
        for lang in ("ro", "en"):
            m = self.page(lang)
            sec = re.search(r'<section id="seating".*?</section>', m, re.S).group(0)
            for needle in ("/layout", "/seats", "/quote?seats=", "/cancel", "seat_taken", "idempotency_key",
                           "screening_room", "vip_surcharge_bani", "wheelchair_bani"):
                self.assertIn(needle, sec, f"{lang}: {needle}")
            steps =[b["attrs"]["step"] for b in code_blocks(m) if b["attrs"].get("step", "").startswith("seat-")]
            self.assertEqual(steps, ["seat-event", "seat-layout", "seat-publish", "seat-map", "seat-quote",
                                     "seat-checkout", "seat-conflict", "seat-cancel", "seat-checkout-2", "seat-pay",
                                     "seat-order"])
            self.assertLess(m.index('id="checkout-h"'), m.index('id="seating-h"'))
            self.assertLess(m.index('id="seating-h"'), m.index('id="tickets-h"'))
        en = self.page("en")
        self.assertIn(f"more than {pricing.FREE_EVENT_MAX_TICKETS} seats while a free-trial slot is left", en)
        self.assertIn("not used", en)

    def test_seating_numbers_come_from_the_extension_not_from_the_docs(self):
        with mock.patch.object(ext_seating, "MAX_SEATS", 1234), \
                mock.patch.dict(ext_seating.PARAM_RANGES, {"rows": (2, 33)}):
            spec, en, ro = self.spec(), self.page("en"), self.page("ro")
        self.assertEqual(spec["components"]["schemas"]["LayoutRequest"]["properties"]["rows"]["minimum"], 2)
        self.assertEqual(spec["components"]["schemas"]["LayoutRequest"]["properties"]["rows"]["maximum"], 33)
        self.assertIn("1234", spec["paths"]["/api/events/{event_id}/layout"]["post"]["description"])
        self.assertIn("at most 1,234 seats", en)
        self.assertIn("<td>2 to 33</td>", en)
        self.assertIn("cel mult 1.234 de locuri", ro)

    def test_without_the_seating_extension_the_docs_do_not_mention_seats(self):
        with mock.patch.object(api.App, "EXTENSIONS", ("ext_apidocs",)):
            plain = api.create_app(self.engine, env={"KRONVENUE_ENV": "test"}, provider=self.provider,
                                   outbox_dir=self.outbox, base_url="http://test.local", limits=self.limits)
        self.assertFalse(ext_apidocs.seating_on(plain))
        self.assertTrue(ext_apidocs.seating_on(self.app))
        spec = json.loads(call(plain, "GET", "/api/openapi.json").text)
        text = json.dumps(spec).lower()
        for word in ("seat", "layout", "numbered"):
            self.assertNotIn(word, text)
        self.assertEqual({(m, p) for p, m, _o in operations(spec)},
                         {(m, p) for _i, m, p, _a in ext_apidocs.BASE_OPS})
        sch = Schema(spec)
        refs = [v["$ref"] for _p, v in walk(spec) if isinstance(v, dict) and "$ref" in v]
        for ref in refs:
            sch.resolve(ref)
        self.assertEqual(set(self.doc["components"]["schemas"]) - set(spec["components"]["schemas"]),
                         {"OrderSeat", "QuoteSeat", "SeatPrices", "SeatSummary", "SeatLayoutParams", "SeatLayoutInfo",
                          "SeatMapSeat", "SeatMap", "LayoutRequest", "LayoutAttached", "LayoutRemoved", "SeatQuote",
                          "SeatPricing"} | set(ext_apidocs.EXTRA_SCHEMAS))
        self.assertNotIn("seat_taken", spec["components"]["schemas"]["Error"]["properties"]["error"]["enum"])
        self.assertIn("seat_taken", self.doc["components"]["schemas"]["Error"]["properties"]["error"]["enum"])
        self.assertNotIn("seat_map", spec["x-rate-limits"])
        self.assertIn("quotes", spec["components"]["schemas"]["PublicEventDetail"]["required"])
        for lang in ("ro", "en"):
            page = ext_apidocs.render_page(plain, lang)
            self.assertNotIn('id="seating"', page)
            self.assertNotIn("seat_taken", page)
            self.assertNotIn("/layout", page)
            seated = [b for b in code_blocks(self.page(lang))
                      if (b["attrs"].get("step") or b["attrs"].get("answer") or "").startswith("seat-")]
            self.assertEqual(len(seated), 22)   # 11 commands, each with its documented answer
            self.assertEqual(len(code_blocks(page)), len(code_blocks(self.page(lang))) - len(seated))


class SeatingBehaviour(SeatedCase):
    def test_layout_lifecycle(self):
        key = self.venue(capacity=500)
        h = {"X-Venue-Key": key}
        ev = self.req("POST", "/api/events", headers=h, body={"title": "T", "starts_at": STARTS, "capacity": 10,
                                                               "price_bani": 3000}).json()
        base = f"/api/events/{ev['id']}/layout"
        self.assertEqual(self.req("GET", base, headers=h).status, 404)             # general admission: no layout
        self.assertEqual(self.req("GET", base, headers=h).json()["error"], "not_found")
        self.assertEqual(self.req("POST", base, body={"kind": "straight"}).status, 401)
        other = self.venue(capacity=500)
        self.assertEqual(self.req("POST", base, headers={"X-Venue-Key": other}, body={"kind": "straight"}).status, 404)
        for bad in ({}, {"kind": "round"}, {"kind": "straight", "colour": 1}, {"kind": "straight", "rows": "8"},
                    {"kind": "straight", "rows": True}, {"kind": "straight", "vip_from": "middle"},
                    {"kind": "straight", "rows": 40, "seats_first_row": 80}):
            self.assertEqual(self.req("POST", base, headers=h, body=bad).status, 400, bad)
        first = self.documented("createSeatLayout", self.req("POST", base, headers=h, body={"kind": "straight"}))
        self.assertEqual(first["event"]["capacity"], first["layout"]["seat_count"])
        self.assertEqual(first["layout"]["counts"], {"available": first["layout"]["seat_count"], "held": 0, "sold": 0})
        second = self.documented("createSeatLayout", self.req("POST", base, headers=h, body={
            "kind": "amphitheatre", "rows": 3, "seats_first_row": 12, "wheelchair": 2, "vip_surcharge_bani": 500}))
        self.assertEqual(second["layout"]["kind"], "amphitheatre")                    # the second call replaced it
        self.assertEqual(second["event"]["capacity"], second["layout"]["seat_count"])
        self.assertEqual(self.documented("getSeatLayout", self.req("GET", base, headers=h)), second["layout"])
        self.assertEqual({s["type"] for s in second["layout"]["seats"]}, {"standard", "wheelchair"})  # no VIP rows
        self.assertEqual(second["layout"]["prices"], {"standard": 3000, "wheelchair": 3000})
        # publish ends changes: POST and DELETE need a draft, GET works in any state
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h).status, 200)
        r = self.req("POST", base, headers=h, body={"kind": "straight"})
        self.assertEqual((r.status, r.json()["error"]), (409, "not_active"))
        self.documented("createSeatLayout", r)
        r = self.req("DELETE", base, headers=h)
        self.assertEqual((r.status, r.json()["error"]), (409, "not_active"))
        self.assertEqual(self.documented("getSeatLayout", self.req("GET", base, headers=h))["seat_count"],
                         second["layout"]["seat_count"])
        # a draft goes back to general admission
        key2 = self.venue(capacity=500)
        ev2 = self.seated(key2)[0]
        removed = self.documented("deleteSeatLayout", self.req("DELETE", f"/api/events/{ev2}/layout",
                                                              headers={"X-Venue-Key": key2}))
        self.assertEqual(removed["event"]["id"], ev2)
        self.assertEqual(self.req("GET", f"/api/events/{ev2}/layout", headers={"X-Venue-Key": key2}).status, 404)

    def test_layout_cannot_change_once_a_seat_was_held(self):
        key = self.venue(capacity=500)
        ev, _ = self.seated(key, publish=True)
        self.assertEqual(self.seat_checkout(ev, ["B2"]).status, 200)
        h = {"X-Venue-Key": key}
        self.assertEqual(self.req("DELETE", f"/api/events/{ev}/layout", headers=h).json()["error"], "not_active")

    def test_layout_larger_than_the_venue_is_refused(self):
        key = self.venue(capacity=20)
        ev = self.req("POST", "/api/events", headers={"X-Venue-Key": key}, body={
            "title": "T", "starts_at": STARTS, "capacity": 10, "price_bani": 100}).json()
        r = self.req("POST", f"/api/events/{ev['id']}/layout", headers={"X-Venue-Key": key},
                     body={"kind": "straight", "rows": 5, "seats_first_row": 5})  # 25 seats > 20
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"))

    def test_free_trial_rule_for_seated_events(self):
        cap = pricing.FREE_EVENT_MAX_TICKETS
        rows = cap // 10 + 1                                  # more than the trial cap, at 10 seats a row
        key = self.venue(capacity=max(500, rows * 10))
        h = {"X-Venue-Key": key}
        ev, attached = self.seated(key, kind="straight", rows=rows, seats_first_row=10, vip_rows=0, wheelchair=0,
                                   aisles=0)
        self.assertEqual(attached["layout"]["seat_count"], rows * 10)
        self.assertGreater(rows * 10, cap)
        r = self.req("POST", f"/api/events/{ev}/publish", headers=h)
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"))
        self.documented("publishEvent", r)
        venue = self.req("GET", "/api/venues/me", headers=h).json()
        self.assertEqual(venue["free_events_left"], pricing.FREE_EVENTS, "the trial slot must not be used up")
        self.assertEqual(self.req("GET", f"/api/events/{ev}/layout", headers=h).status, 200)  # still a draft
        # a layout that fits the trial cap publishes as a free-trial event
        fits, _ = self.seated(key, kind="straight", rows=cap // 10, seats_first_row=10, vip_rows=0, wheelchair=0,
                              aisles=0, publish=True)
        pub = self.req("GET", f"/api/public/events/{fits}").json()
        self.assertEqual(pub["capacity"], cap)
        # once the trial is used up, the same big room publishes as a standard event
        for _ in range(pricing.FREE_EVENTS - 1):          # `fits` took one slot
            self.event(key)
        self.assertEqual(self.req("GET", "/api/venues/me", headers=h).json()["free_events_left"], 0)
        done = self.req("POST", f"/api/events/{ev}/publish", headers=h)
        self.assertEqual(done.status, 200, done.text)
        self.assertEqual((done.json()["tier"], done.json()["capacity"]), ("standard", rows * 10))
        self.assertEqual(done.json()["flat_fee_bani"], pricing.flat_fee(rows * 10))

    def test_detail_map_quote_and_checkout_match_the_documentation(self):
        key = self.venue(capacity=500)
        ev, attached = self.seated(key, publish=True)
        detail = self.documented("getPublicEvent", self.req("GET", f"/api/public/events/{ev}"))
        self.assertNotIn("quotes", detail)
        self.assertEqual(detail["seating"]["seat_count"], attached["layout"]["seat_count"])
        self.assertEqual(detail["seating"]["seats_url"], f"/api/public/events/{ev}/seats")
        self.assertEqual(detail["seating"]["prices"], attached["layout"]["prices"])
        seat_map = self.documented("getSeatMap", self.req("GET", f"/api/public/events/{ev}/seats"))
        self.assertEqual(seat_map["hold_seconds"], engine.HOLD_SECONDS)
        by_id = {s["id"]: s for s in seat_map["seats"]}
        self.assertEqual({k for s in seat_map["seats"] for k in s},
                         {"id", "row", "number", "section", "type", "price_bani", "x", "y", "rot", "status"})
        # a quote: fee on the true sum of two different prices
        q = self.documented("quoteSeats", self.req("GET", f"/api/public/events/{ev}/quote?seats=B2,D3"))
        want = pricing.quote_subtotal(by_id["B2"]["price_bani"] + by_id["D3"]["price_bani"])
        self.assertEqual((q["subtotal_bani"], q["buyer_fee_bani"], q["total_bani"]), (want.subtotal, want.buyer_fee, want.total))
        self.assertNotEqual(by_id["B2"]["price_bani"], by_id["D3"]["price_bani"])
        for bad in ("", "?seats=", "?seats=ZZ99", "?seats=B2,B2", "?seats=" + ",".join(f"A{i}" for i in range(1, 12))):
            url = f"/api/public/events/{ev}/quote" + (bad if bad.startswith("?") else "")
            r = self.req("GET", url)
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), bad)
        # checkout
        r = self.seat_checkout(ev, ["B2", "D3"], key="seat-order-0001")
        order = self.documented("createCheckout", r)
        self.assertEqual([s["id"] for s in order["seats"]], ["B2", "D3"])
        self.assertEqual((order["subtotal_bani"], order["total_bani"], order["qty"]), (want.subtotal, want.total, 2))
        self.assertEqual(self.req("GET", f"/api/public/events/{ev}/seats").json()["counts"]["held"], 2)
        again = self.seat_checkout(ev, ["D3", "B2"], key="seat-order-0001")           # same key, same seats, any order
        self.assertEqual(again.json()["order_id"], order["order_id"])
        other = self.seat_checkout(ev, ["B3"], key="seat-order-0001")                 # same key, other seats
        self.assertEqual((other.status, other.json()["error"]), (400, "bad_input"))
        taken = self.seat_checkout(ev, ["A3", "B2", "D3"], email="late@example.com")
        self.assertEqual((taken.status, taken.json()["error"], taken.json()["seats"]), (409, "seat_taken", ["B2", "D3"]))
        self.documented("createCheckout", taken)
        self.assertEqual(self.req("GET", f"/api/public/events/{ev}/seats").json()["counts"]["held"], 2, "nothing held")
        for body, why in (({"seats": ["B4"], "qty": 2}, "qty must equal the number of seats"),
                          ({"seats": [], "qty": 1}, "an empty list"), ({"seats": "B4", "qty": 1}, "not a list"),
                          ({"seats": ["B4", "B4"], "qty": 2}, "duplicate"), ({"seats": ["NOPE"], "qty": 1}, "unknown")):
            r = self.req("POST", "/api/checkout", body={"event_id": ev, "email": "x@example.com", **BUYER,
                                                        "idempotency_key": f"bad-{why[:5]}-{uuid.uuid4()}", **body})
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), why)
        r = self.req("POST", "/api/checkout", body={"event_id": ev, "email": "x@example.com", "qty": 1,
                                                    "idempotency_key": "no-seats-key-1", **BUYER})
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), "seats are required")

    def test_seats_are_refused_on_general_admission_events(self):
        key = self.venue()
        ev = self.event(key)
        r = self.seat_checkout(ev["id"], ["A1"])
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"))
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/seats").status, 404)
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/quote?seats=A1").status, 400)
        self.assertIn("quotes", self.req("GET", f"/api/public/events/{ev['id']}").json())

    def test_cancel_frees_the_seats_at_once_and_only_for_unpaid_orders(self):
        key = self.venue(capacity=500)
        ev, _ = self.seated(key, publish=True)
        order = self.seat_checkout(ev, ["B2", "D3"]).json()
        done = self.documented("cancelOrder", self.req("POST", f"/api/orders/{order['order_id']}/cancel"))
        self.assertEqual((done["status"], done["seats"]), ("expired", []))
        self.assertEqual(self.req("GET", f"/api/public/events/{ev}/seats").json()["counts"],
                         {"available": 24, "held": 0, "sold": 0})
        self.assertEqual(self.req("POST", f"/api/orders/{order['order_id']}/cancel").status, 200)   # harmless twice
        self.assertEqual(self.seat_checkout(ev, ["B2", "D3"], email="next@example.com").status, 200)  # seats are free
        paid = self.paid_order_seated(ev, ["A2"])
        r = self.req("POST", f"/api/orders/{paid['order_id']}/cancel")
        self.assertEqual((r.status, r.json()["error"]), (409, "not_active"))
        self.documented("cancelOrder", r)
        r = self.req("POST", f"/api/orders/{uuid.uuid4()}/cancel")
        self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))
        # it works for general-admission events too
        ga = self.event(key, capacity=5)
        o = self.checkout(ga, 5).json()
        self.assertEqual(self.checkout(ga, 1).json()["error"], "sold_out")
        self.assertEqual(self.req("POST", f"/api/orders/{o['order_id']}/cancel").json()["status"], "expired")
        self.assertEqual(self.checkout(ga, 5).status, 200)

    def paid_order_seated(self, ev, seats):
        o = self.seat_checkout(ev, seats, email=f"p{uuid.uuid4().hex[:6]}@example.com").json()
        done = self.req("POST", f"/api/test-payments/{o['order_id']}/complete")
        self.assertEqual(done.status, 200, done.text)
        return done.json()

    def test_paid_orders_and_tickets_carry_their_seats(self):
        key = self.venue(capacity=500)
        ev, _ = self.seated(key, publish=True)
        o = self.seat_checkout(ev, ["B2", "D3"]).json()
        plain = self.documented("completeTestPayment", self.req("POST", f"/api/test-payments/{o['order_id']}/complete"))
        self.assertNotIn("seats", plain)                       # documented: the shortcut answers without seat data
        self.assertTrue(all("seat" not in t for t in plain["tickets"]))
        full = self.documented("getOrder", self.req("GET", f"/api/orders/{o['order_id']}"))
        self.assertEqual([s["id"] for s in full["seats"]], ["B2", "D3"])
        self.assertEqual([t["seat"]["id"] for t in full["tickets"]], ["B2", "D3"])
        for t, seat in zip(full["tickets"], full["seats"]):
            self.assertEqual(t["seat"], seat)
        self.assertEqual(self.req("GET", f"/api/public/events/{ev}/seats").json()["counts"]["sold"], 2)
        # a seated ticket scans like any other
        code = self.req("POST", f"/api/events/{ev}/door-code", headers={"X-Venue-Key": key}).json()["door_code"]
        sess = self.req("POST", "/api/scanner/login", body={"event_id": ev, "door_code": code}).json()["session"]
        r = self.req("POST", "/api/scanner/scan", headers={"Authorization": f"Bearer {sess}"}, body={
            "token": full["tickets"][0]["token"], "device_id": "p1", "scanned_at": "2030-03-10T12:00:00Z"})
        self.assertEqual(r.json()["result"], "accepted")
        # a general-admission order has neither field
        ga = self.paid_order(self.event(key, price=3000))
        self.assertNotIn("seats", ga)
        self.assertTrue(all("seat" not in t for t in ga["tickets"]))

    def test_holds_run_out_and_a_late_payment_cannot_take_seats_back(self):
        key = self.venue(capacity=500)
        ev, _ = self.seated(key, publish=True)
        first = self.seat_checkout(ev, ["B2"]).json()
        self.clock.t += engine.HOLD_SECONDS + 5
        seat_map = self.req("GET", f"/api/public/events/{ev}/seats").json()
        self.assertEqual(seat_map["counts"], {"available": 24, "held": 0, "sold": 0})  # a stale hold shows as free
        self.assertEqual(self.seat_checkout(ev, ["B2"], email="second@example.com").status, 200)
        late = {"psp_event_id": "seat-late-1", "order_id": first["order_id"], "psp_ref": "seat-ref-1", "paid": True,
                "amount_bani": first["total_bani"]}
        self.assertEqual(self.webhook(late).status, 200)
        got = self.req("GET", f"/api/orders/{first['order_id']}").json()
        self.assertEqual(got["status"], "refund_due")
        self.assertNotIn("tickets", got)

    def test_private_seated_events_need_the_invite_for_every_seat_call(self):
        key = self.venue(capacity=500)
        h = {"X-Venue-Key": key}
        ev = self.req("POST", "/api/events", headers=h, body={"title": "P", "starts_at": STARTS, "capacity": 10,
                                                               "price_bani": 1000, "visibility": "private"}).json()
        self.req("POST", f"/api/events/{ev['id']}/layout", headers=h, body={"kind": "straight"})
        self.req("POST", f"/api/events/{ev['id']}/publish", headers=h)
        for path in ("seats", "quote?seats=A1"):
            plain = self.req("GET", f"/api/public/events/{ev['id']}/{path}")
            self.assertEqual((plain.status, plain.json()["error"]), (404, "not_found"), path)
            ok = self.req("GET", f"/api/public/events/{ev['id']}/{path}", headers={"X-Invite-Token": ev["invite_token"]})
            self.assertEqual(ok.status, 200, path)
        r = self.req("GET", f"/api/public/events/{ev['id']}/seats", headers={"X-Invite-Token": ev["invite_token"]})
        self.assertNotIn(ev["invite_token"], r.text)

    def test_commission_uses_the_price_of_each_seat(self):
        key = self.venue(capacity=500)
        for _ in range(pricing.FREE_EVENTS):
            self.event(key, capacity=10)                         # use up the free trial
        ev, _ = self.seated(key, publish=True)
        self.paid_order_seated(ev, ["B2", "D3"])                 # 30.00 and 40.00 RON
        row = next(r for r in self.req("GET", "/api/venues/me/dashboard", headers={"X-Venue-Key": key}).json()["events"]
                   if r["event"]["id"] == ev)
        self.assertEqual(row["commission_bani"], pricing.commission_for_prices(0, [3000, 4000]))
        self.assertEqual(row["gross_bani"], 7000)
        self.assertNotEqual(row["commission_bani"], pricing.commission(0, 2, 3000))


class SeatingBoundaries(SeatedCase):
    """The limits printed in the seating schemas are the limits the server enforces."""

    def setUp(self):
        super().setUp()
        self.key = self.venue(capacity=ext_apidocs.CAPACITY_MAX)
        self.h = {"X-Venue-Key": self.key}

    def event_id(self, price=3000):
        return self.req("POST", "/api/events", headers=self.h, body={
            "title": "T", "starts_at": STARTS, "capacity": 10, "price_bani": price}).json()["id"]

    def layout(self, ev, **body):
        body.setdefault("kind", "straight")
        return self.req("POST", f"/api/events/{ev}/layout", headers=self.h, body=body).status

    def test_every_layout_parameter_range(self):
        props = self.doc["components"]["schemas"]["LayoutRequest"]["properties"]
        ev = self.event_id()
        setup = {  # a valid companion for each probe (parameters depend on each other)
            "rows": {}, "seats_first_row": {"aisles": 0}, "extra_per_row": {"rows": 2}, "arc_deg": {"kind": "curved"},
            "aisles": {}, "vip_rows": {"rows": ext_seating.MAX_ROWS}, "wheelchair": {"seats_first_row": 30}}
        for name, extra in setup.items():
            lo, hi = props[name]["minimum"], props[name]["maximum"]
            self.assertEqual([self.layout(ev, **{**extra, name: v}) for v in (lo - 1, lo, hi, hi + 1)],
                             [400, 200, 200, 400], f"{name} {lo}..{hi}")
        self.assertEqual(self.layout(ev, vip_from="middle"), 400)
        self.assertEqual([self.layout(ev, kind=k) for k in props["kind"]["enum"]], [200] * len(props["kind"]["enum"]))
        self.assertEqual([self.layout(ev, vip_from=v) for v in props["vip_from"]["enum"]], [200, 200])

    def test_prices_and_total_seats(self):
        props = self.doc["components"]["schemas"]["LayoutRequest"]["properties"]
        free = self.event_id(price=0)
        for name in ("vip_surcharge_bani", "wheelchair_bani"):
            lo, hi = props[name]["minimum"], props[name]["maximum"]
            self.assertEqual([self.layout(free, **{name: v}) for v in (lo - 1, lo, hi, hi + 1)], [400, 200, 200, 400], name)
        ev = self.event_id()
        n = ext_seating.MAX_SEATS
        per, rows = 75, n // 75
        self.assertEqual((rows * per, self.layout(ev, rows=rows, seats_first_row=per, aisles=0)), (n, 200))
        self.assertEqual(self.layout(ev, rows=rows, seats_first_row=per + 1, aisles=0), 400)

    def test_seats_in_checkout_and_quote(self):
        ev, _ = self.seated(self.key, publish=True, rows=4, seats_first_row=6)
        seats = self.doc["components"]["schemas"]["CheckoutRequest"]["properties"]["seats"]
        ids = [f"{r}{n}" for r in "ABCD" for n in range(1, 7)]           # all 24 seat ids of the room
        n = 0

        def co(seat_ids, lang="en"):
            nonlocal n
            n += 1
            return self.seat_checkout(ev, seat_ids, email=f"u{n}@example.com", lang=lang)
        top = seats["maxItems"]
        self.assertEqual([co(ids[:top]).status, co(ids[top:top * 2 + 1]).status], [200, 400])  # 10 ok, 11 not
        pattern = re.compile(seats["items"]["pattern"])
        self.assertTrue(all(pattern.match(s) for s in ("E7", "e7", "AA12", "B100")))
        self.assertFalse(any(pattern.match(s) for s in ("7E", "E", "E1234", "EEE1", "E 7", "")))
        for bad in ("E1234", "EEE1", "7E", "E 7"):                      # not the documented shape: refused as a list
            r = co([bad])
            self.assertEqual((r.status, r.json()["message"]), (400, i18n.EN["seat.e_list"]), bad)
        unknown = co(["ZZ99"])                                            # the right shape, but not in this room
        self.assertEqual((unknown.status, unknown.json()["message"]), (400, i18n.EN["seat.e_unknown"]))
        self.assertEqual(co(["d6"]).status, 200)                          # letters in any case, as documented
        top_q = self.doc["components"]["parameters"]["Seats"]["description"]
        self.assertIn(str(engine.MAX_QTY), top_q)
        fine = self.req("GET", f"/api/public/events/{ev}/quote?seats=" + ",".join(ids[:engine.MAX_QTY]))
        self.assertEqual(fine.status, 200)
        over = self.req("GET", f"/api/public/events/{ev}/quote?seats=" + ",".join(ids[:engine.MAX_QTY + 1]))
        self.assertEqual(over.status, 400)

    def test_the_seat_rate_limit_in_the_document_is_real(self):
        ev, _ = self.seated(self.key, publish=True)
        rl = self.app.rl["seat_map"]
        self.assertEqual(self.spec()["x-rate-limits"]["seat_map"], {"limit": rl.limit, "window_minutes": 1, "scope": "ip"})
        small = api.create_app(self.engine, env={"KRONVENUE_ENV": "test"}, provider=self.provider,
                               outbox_dir=self.outbox, limits=self.limits)
        small.rl["seat_map"] = api.RateLimiter(3, 60)
        codes = [call(small, "GET", f"/api/public/events/{ev}/seats").status for _ in range(5)]
        self.assertEqual(codes, [200, 200, 200, 429, 429])
        self.assertIn("seat_map", ext_apidocs.rate_limit_names(small))
        self.assertIn("3 per minute", json.dumps(ext_apidocs.build_openapi(small)))


class KnownLimits(Docs):
    """Every item of the page's 'Known limits' list is true today (and marked as not available / a limit)."""

    def test_the_list_is_marked_and_uses_the_live_numbers(self):
        for lang, na, lim in (("en", "Not available yet", "Limit today"), ("ro", "Încă indisponibil", "Limită acum")):
            m = self.page(lang)
            sec = re.search(r'<section id="gaps".*?</section>', m, re.S).group(0)
            self.assertEqual(sec.count(f'<span class="badge bad">{na}</span>'), 5, lang)
            self.assertEqual(sec.count(f'<span class="badge">{lim}</span>'), 3, lang)
            self.assertEqual(sec.count("<li>"), 8)
            n, mins = self.app.rl["checkout"].limit, round(self.app.rl["checkout"].window / 60)
            self.assertIn(f"{n} ", sec)
            self.assertIn(str(mins), sec)
            self.assertIn(str(ext_apidocs.sync_practical_limit()), sec)
            self.assertIn(str(api.MAX_BODY // 1024), sec)
        en = self.page("en")
        for needle in ("No outbound webhooks", "pagination", "can be replaced but not limited", "per IP address", "body limit",
                       "Nothing here is a promise or a date"):
            self.assertIn(needle, en)
        self.assertIn('id="gaps-h">Known limits<', en)
        self.assertIn('id="gaps-h">Limite cunoscute<', self.page("ro"))

    def test_the_limits_are_real(self):
        key = self.venue()
        for i in range(3):
            self.event(key, f"E{i}")
        # no pagination, one filter: every upcoming public event comes back whatever the query says
        listed = self.req("GET", "/api/public/events?page=1&limit=1&offset=1&per_page=1").json()["events"]
        self.assertEqual(len(listed), 3)
        self.assertEqual(len(self.req("GET", "/api/public/events?city=Cluj-Napoca").json()["events"]), 3)
        # a key can be replaced (the old one stops at once), but it has no scope and no limit of its own
        new = self.req("POST", "/api/venues/me/api-key", headers={"X-Venue-Key": key}, body={"confirm": True})
        self.assertEqual(new.status, 200, new.text)
        self.assertEqual(self.req("GET", "/api/venues/me", headers={"X-Venue-Key": key}).status, 401)
        self.assertEqual(self.req("GET", "/api/venues/me/dashboard",
                                  headers={"X-Venue-Key": new.json()["api_key"]}).status, 200, "the new key does everything")
        key = new.json()["api_key"]
        # per-IP checkout limit: every caller behind one address shares it
        small = api.create_app(self.engine, env={"KRONVENUE_ENV": "test"}, provider=self.provider,
                               outbox_dir=self.outbox, limits={"checkout": (3, 600), "venue_create": (1000, 3600)})
        ev = self.event(key, "Shared")
        statuses = []
        for shop in range(5):
            body = {"event_id": ev["id"], "email": f"shop{shop}@example.com", "qty": 1,
                    "idempotency_key": f"shared-ip-key-{shop}", **BUYER}
            statuses.append(call(small, "POST", "/api/checkout", body=body, ip="198.51.100.7").status)
        self.assertEqual(statuses, [200, 200, 200, 429, 429])
        other = call(small, "POST", "/api/checkout", ip="198.51.100.8", body={
            "event_id": ev["id"], "email": "elsewhere@example.com", "qty": 1, "idempotency_key": "other-ip-key-1", **BUYER})
        self.assertEqual(other.status, 200)


# =========================================================================== 2. the quick start really works

class QuickStart(Docs):
    def run_flow(self, lang="en"):
        markup = self.page(lang)
        blocks = code_blocks(markup)
        steps = [b for b in blocks if "step" in b["attrs"]]
        answers = {b["attrs"]["answer"]: b for b in blocks if "answer" in b["attrs"]}
        spec = self.spec()
        shell = Shell(self, {"KRONVENUE_FAKE_WEBHOOK_SECRET": SECRET})
        results = {}
        for b in steps:
            a = b["attrs"]
            self.clock.t += 5  # time passes between commands, as it does for a person (scan stamps differ)
            out = shell.run(b["text"])
            if not a.get("op"):
                self.assertEqual(out, [], a["step"])
                continue
            self.assertEqual(len(out), 1, f"step {a['step']} must contain exactly one curl command")
            status, data = out[0]
            self.assertEqual(status, int(a["status"]), f"{a['step']}: documented HTTP {a['status']}, got {status} {data}")
            documented = json.loads(answers[a["step"]]["text"])
            self.assertEqual(shape_problems(documented, data), [], f"{a['step']}: answer differs from the page")
            schema = response_schema(spec, a["op"], status)
            self.assertEqual(Schema(spec).errors(schema, data, strict=True), [], f"{a['step']}: not as in OpenAPI")
            self.assertEqual(Schema(spec).errors(schema, documented, strict=True), [], f"{a['step']}: page example")
            for pair in filter(None, a["capture"].split(";")):
                var, path = pair.split("=", 1)
                node = data
                for part in path.split("."):
                    node = node[int(part)] if part.isdigit() else node[part]
                shell.env[var] = node
            results[a["step"]] = data
        self.assertEqual(set(answers), {b["attrs"]["step"] for b in steps if b["attrs"].get("op")})
        return shell, results, markup

    def test_documented_curl_flow_runs_and_every_answer_matches(self):
        shell, results, markup = self.run_flow("en")
        self.assertEqual([results[k]["result"] for k in ("scan", "scan-again")], ["accepted", "duplicate"])
        order = results["get-order"]
        self.assertEqual((order["status"], len(order["tickets"])), ("paid", 1))
        self.assertEqual(results["publish-event"]["tier"], "free_trial")
        self.assertEqual(results["read-event"]["quotes"][0]["total_bani"], results["checkout"]["total_bani"])
        self.assertEqual(results["checkout"]["total_bani"], pricing.quote_order(3000, 1).total)
        n_steps = sum(1 for b in code_blocks(markup)
                      if b["attrs"].get("op") and not b["attrs"]["step"].startswith("seat-"))
        self.assertIn(f"{n_steps} calls take you", markup)

    def test_flow_is_repeatable_the_checkout_retry_is_safe(self):
        shell, results, _markup = self.run_flow("en")
        block = next(b for b in code_blocks(self.page("en")) if b["attrs"].get("step") == "checkout")
        status, data = shell.run(block["text"])[0]
        self.assertEqual((status, data["order_id"]), (200, results["checkout"]["order_id"]))  # same key: same order
        self.assertEqual(data["status"], "paid")

    def test_romanian_and_english_code_blocks_are_identical(self):
        def runnable(lang):  # the examples and commands; blocks showing translated error messages differ on purpose
            return [(b["attrs"], b["text"]) for b in code_blocks(self.page(lang)) if b["attrs"]]
        ro, en = runnable("ro"), runnable("en")
        self.assertEqual(ro, en)
        self.assertGreater(len(en), 25)
        all_ro, all_en = code_blocks(self.page("ro")), code_blocks(self.page("en"))
        self.assertEqual(len(all_ro), len(all_en))

    def test_documented_flow_works_from_the_romanian_page_too(self):
        self.run_flow("ro")

    def test_python_example_runs_against_the_app(self):
        self.clock.t = time.time()  # the example uses the real clock for the event date
        block = next(b for b in code_blocks(self.page("en")) if b["attrs"].get("example") == "python")
        code = block["text"]
        compile(code, "<example>", "exec")
        self.assertNotIn("import requests", code)
        imported = set(re.findall(r"^(?:import|from) (\w+)", code, re.M))
        self.assertLessEqual(imported, set(sys.stdlib_module_names), "the example must use the standard library only")
        base = self.app.base_url
        tests = self

        class Resp:
            def __init__(self, r):
                self.status, self._b = r.status, r.body

            def read(self):
                return self._b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            self.assertTrue(req.full_url.startswith(base))
            hdrs = dict(req.header_items())
            ctype = hdrs.pop("Content-type", None)
            r = call(tests.app, req.get_method(), req.full_url[len(base):], raw=req.data, headers=hdrs, ctype=ctype)
            if r.status >= 400:
                raise urllib.error.HTTPError(req.full_url, r.status, "error", {}, io.BytesIO(r.body))
            return Resp(r)

        out = io.StringIO()
        env = {"KRONVENUE_URL": base + "/", "KRONVENUE_FAKE_WEBHOOK_SECRET": SECRET}
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", fake_urlopen), \
                contextlib.redirect_stdout(out):
            exec(compile(code, "<docs python example>", "exec"), {"__name__": "__main__"})
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith("order "), lines)
        self.assertIn(" pending ", lines[0])
        self.assertEqual(lines[-2:], ["scan 1 accepted", "scan 2 duplicate"])
        self.assertEqual(len(next(l for l in lines if l.startswith("ticket token")).split()[-1]), 43)

    def test_shell_runner_rejects_commands_outside_the_subset(self):
        shell = Shell(self, {"BASE": "http://test.local"})
        for bad in ("rm -rf /", "curl --insecure http://test.local/x", "echo hi", "curl -sS http://elsewhere.test/x"):
            with self.assertRaises(AssertionError):
                shell.run(bad)
        with self.assertRaises(AssertionError):
            shell.run('curl -sS "$BASE/api/orders/$NOPE"')


# =========================================================================== 3. language, strings, structure

class PageStrings(Docs):
    def used_keys(self, lang, app=None):
        used, real = set(), i18n.tr

        def spy(l, key, **kw):
            used.add(key)
            return real(l, key, **kw)
        with mock.patch.object(i18n, "tr", spy):
            self.page(lang, app)
        return {k for k in used if k.startswith("docs.")}

    def test_key_parity_between_romanian_and_english(self):
        ro = {k for k in i18n.RO if k.startswith("docs.")}
        en = {k for k in i18n.EN if k.startswith("docs.")}
        self.assertEqual(ro, en)
        self.assertGreater(len(ro), 200)
        ph = re.compile(r"\{(\w+)\}")
        for k in ro:
            self.assertTrue(i18n.RO[k].strip() and i18n.EN[k].strip(), k)
            self.assertEqual(sorted(ph.findall(i18n.RO[k])), sorted(ph.findall(i18n.EN[k])), f"placeholders in {k}")
            self.assertEqual(i18n.RO[k].count("`"), i18n.EN[k].count("`"), f"code spans in {k}")
            self.assertEqual(i18n.RO[k].count("`") % 2, 0, f"unbalanced backticks in {k}")
            self.assertNotRegex(i18n.RO[k] + i18n.EN[k], r"\{[^}\w]|[^\w{]\}", f"stray braces in {k}")
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})

    def test_texts_are_really_translated(self):
        keys = [k for k in i18n.RO if k.startswith("docs.")]
        for k in keys:  # identical in both languages is fine only for names and numbers, never for sentences
            if i18n.RO[k] == i18n.EN[k]:
                self.assertLess(len(i18n.RO[k].split()), 4, f"{k} looks untranslated: {i18n.RO[k]!r}")
        diacritics = "[\u0103\u00e2\u00ee\u0219\u021b]"  # a-breve, a-circumflex, i-circumflex, s and t comma-below
        self.assertRegex(" ".join(i18n.RO[k] for k in keys), diacritics)
        self.assertNotRegex(" ".join(i18n.EN[k] for k in keys), diacritics)
        for k in keys:  # comma-below (U+0219, U+021B), never the cedilla forms (U+015F, U+0163)
            self.assertNotRegex(i18n.RO[k], "[\u015f\u0163\u015e\u0162]", f"{k}: cedilla instead of comma-below")

    def test_the_long_docs_texts_are_not_sent_to_every_page(self):
        script = self.req("GET", "/static/i18n.js").text
        self.assertNotIn("docs.", script)             # the page is rendered on the server (i18n.script_js filters them)
        self.assertIn("common.copy", script)          # the copy button of docs.js still finds its text

    def test_every_key_is_used_and_every_used_key_exists(self):
        every = {k for k in i18n.RO if k.startswith("docs.")}
        for lang in ("ro", "en"):
            used = self.used_keys(lang) | self.used_keys(lang, self.live_app())
            with legacy_prices():   # flat fees and several bands: the texts the current prices do not need
                used |= self.used_keys(lang)
            self.assertEqual(sorted(used - every), [], f"{lang}: keys used but not registered")
            self.assertEqual(sorted(every - used), [], f"{lang}: dead strings, never rendered")

    def test_no_raw_keys_no_placeholders_no_untranslated_markers(self):
        for lang in ("ro", "en"):
            for app in (None, self.live_app()):
                markup = self.page(lang, app)
                self.assertIn(f'<html lang="{lang}">', markup)
                shown = re.sub(r"<script\b[^>]*>.*?</script>", "", markup, flags=re.S)
                for k in i18n.RO:
                    self.assertNotIn(k, shown, f"raw key {k} visible ({lang})")
                prose = re.sub(r"<(code|pre)\b.*?</\1>", "", shown, flags=re.S)
                self.assertIsNone(re.search(r"\{\w+\}", prose), f"unformatted placeholder ({lang})")
                self.assertNotIn("`", prose, f"unconverted backtick ({lang})")
                text = html.unescape(re.sub(r"<[^>]+>", " ", prose))
                self.assertNotIn("None", text)
                self.assertNotIn("{", text)

    def test_language_selection_matches_the_other_pages(self):
        self.assertIn('<html lang="ro">', self.req("GET", "/developers").text)
        self.assertIn('<html lang="en">', self.req("GET", "/developers", headers={"Accept-Language": "en-GB"}).text)
        self.assertIn('<html lang="ro">', self.req("GET", "/developers", headers={"Accept-Language": "en",
                                                                                  "Cookie": "kv_lang=ro"}).text)
        r = self.req("GET", "/developers?lang=en", headers={"Cookie": "kv_lang=ro"})
        self.assertIn('<html lang="en">', r.text)
        self.assertTrue(any("kv_lang=en" in c for c in r.cookies))
        ro, en = self.page("ro"), self.page("en")
        self.assertIn("Pornire rapidă", ro)
        self.assertNotIn("Quick start", ro)
        self.assertIn("Quick start", en)
        self.assertNotIn("Pornire rapidă", en)
        self.assertIn('href="?lang=en"', ro)  # the header's language switch works on this page like on the others
        self.assertIn('href="?lang=ro"', en)

    def test_both_languages_have_the_same_structure(self):
        ro, en = self.page("ro"), self.page("en")
        tags = lambda m: Counter(re.findall(r"<([a-z0-9]+)[\s>]", m))  # noqa: E731
        self.assertEqual(tags(ro), tags(en))
        ids = lambda m: re.findall(r'\sid="([^"]+)"', m)  # noqa: E731
        self.assertEqual(ids(ro), ids(en))
        for sid in ext_apidocs.SECTIONS:
            self.assertIn(f'<h2 id="{sid}-h">', en)
            self.assertIn(f'<h2 id="{sid}-h">', ro)

    def test_accessibility_basics(self):
        for lang in ("ro", "en"):
            m = self.page(lang)
            self.assertEqual(len(re.findall(r"<h1[\s>]", m)), 1)
            levels = [int(x) for x in re.findall(r"<h([1-6])[\s>]", m)]
            for prev, cur in zip(levels, levels[1:]):
                self.assertLessEqual(cur, prev + 1, f"heading level jumps from h{prev} to h{cur}")
            ids = re.findall(r'\sid="([^"]+)"', m)
            self.assertEqual(len(ids), len(set(ids)), "duplicate ids")
            for target in re.findall(r'href="#([^"]+)"', m):
                self.assertIn(target, ids, f"dead anchor #{target}")
            for ref in re.findall(r'aria-labelledby="([^"]+)"', m):
                self.assertIn(ref, ids)
            self.assertEqual(len(re.findall(r"<table", m)), len(re.findall(r"<caption", m)))
            self.assertEqual(len(re.findall(r"<th[\s>]", m)), len(re.findall(r'<th scope="(?:col|row)"', m)))
            for region in re.findall(r'<div class="tablewrap"([^>]*)>', m):
                self.assertIn('tabindex="0"', region)
                self.assertIn("aria-label=", region)
            self.assertEqual(len(re.findall(r"<pre", m)), len(re.findall(r'<pre class="code" tabindex="0"', m)))
            self.assertIn('class="skip"', m)
            self.assertIn('<main id="main"', m)
            self.assertIn('name="viewport"', m)
            self.assertNotIn("noindex", m, "public documentation should be indexable")
            self.assertNotRegex(m, r"<a [^>]*></a>")
            self.assertNotIn("<img", m)

    def test_markup_is_csp_safe(self):
        r = self.req("GET", "/developers?lang=en")
        csp = r.headers["content-security-policy"]
        self.assertIn("default-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        m = r.text
        self.assertEqual(injected(m), [])
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", m), "inline script")
        self.assertNotIn(" style=", m)
        self.assertIsNone(re.search(r"\son[a-z]+=", m), "inline event handler")
        self.assertNotIn("javascript:", m.lower())
        for tag, attr in re.findall(r"<(script|link|img|iframe)\b[^>]*?\b(?:src|href)=\"([^\"]+)\"", m):
            self.assertTrue(attr.startswith(("/", "#", "?")), f"external resource in <{tag}>: {attr}")
        for url in re.findall(r'<(?:script|link)[^>]+(?:src|href)="(/[^"#?]*)"', m):
            self.assertEqual(self.req("GET", url).status, 200, url)
        self.assertIn('href="/developers/docs.css"', m)
        self.assertIn('src="/developers/docs.js"', m)

    def test_css_and_js_are_served_from_this_site(self):
        css, js = self.req("GET", "/developers/docs.css"), self.req("GET", "/developers/docs.js")
        self.assertTrue(css.headers["content-type"].startswith("text/css"))
        self.assertTrue(js.headers["content-type"].startswith("text/javascript"))
        for r in (css, js):
            self.assertIn("default-src 'self'", r.headers["content-security-policy"])
        self.assertNotRegex(css.text, r"@import|url\(|expression\(|javascript:")
        for bad in ("eval(", "innerHTML", "document.write", "new Function", "XMLHttpRequest", "fetch(", "http://", "https://"):
            self.assertNotIn(bad, js.text)
        self.assertIn("KV.copy", js.text)
        self.assertEqual(self.req("GET", "/developers/").status, 301)
        self.assertEqual(self.req("GET", "/developers/").headers["location"], "/developers")
        self.assertEqual(self.req("HEAD", "/developers").body, b"")
        self.assertEqual(self.req("POST", "/developers").status, 405)

    def test_dark_mode_and_mobile_rules_exist(self):
        css = self.req("GET", "/developers/docs.css").text
        self.assertIn("overflow-x: auto", css)  # wide code and tables scroll instead of widening the page
        self.assertIn("var(--line)", css)       # colours come from app.css variables, which switch with dark mode
        self.assertNotRegex(css, r"#[0-9a-fA-F]{3,6}\b", "use the theme variables, not fixed colours")
        self.assertIn("@media (min-width: 640px)", css)


class PageContent(Docs):
    def section(self, markup, sid):
        m = re.search(rf'<section id="{sid}".*?</section>', markup, re.S)
        self.assertTrue(m, sid)
        return m.group(0)

    def test_pricing_tables_show_the_numbers_of_pricing_py(self):
        self.check_pricing_tables()

    def test_pricing_tables_with_flat_fees_and_bands(self):
        with legacy_prices():
            self.check_pricing_tables()

    def check_pricing_tables(self):
        for lang, dec, thou in (("ro", ",", "."), ("en", ".", ",")):
            sec = self.section(self.page(lang), "pricing")
            money = lambda b: pages.money(b, lang)  # noqa: E731
            for bani in (pricing.FLAT_FEE_SMALL_BANI, pricing.FLAT_FEE_BIG_BANI, pricing.BUYER_FEE_FIXED_BANI):
                self.assertIn(money(bani), sec)
            self.assertIn(money(0), sec)
            numbers = [pricing.FREE_EVENTS, pricing.FREE_EVENT_MAX_TICKETS]
            if pricing.has_flat_fee():
                numbers.append(pricing.BIG_EVENT_MIN_CAPACITY)
            else:
                self.assertIn("doar comisionul" if lang == "ro" else "only the commission", sec)
            for n in numbers:
                self.assertRegex(sec, rf"\b{n}\b")
            pct = lambda bps: (f"{bps // 100}" if bps % 100 == 0 else f"{bps / 100:g}").replace(".", dec)  # noqa: E731
            self.assertIn(f"{pct(pricing.BUYER_FEE_BPS)}% + {money(pricing.BUYER_FEE_FIXED_BANI)}", sec)
            lo = 1
            rows = re.findall(r"<tr><th scope=\"row\">(.*?)</th><td>(.*?)</td><td>(.*?)</td></tr>", sec)
            band_rows = [r for r in rows if "%" in r[1] and "+" not in r[2] and money(0) not in r[1]]
            self.assertEqual(len(band_rows), len(pricing.BANDS), lang)
            fmt = lambda n: f"{n:,}".replace(",", thou)  # noqa: E731
            for (head, rate, minimum), band in zip(band_rows, pricing.BANDS):
                self.assertIn(f"{pct(band.bps)}%", rate)
                self.assertEqual(minimum, money(band.min_bani))
                if len(pricing.BANDS) == 1:
                    self.assertEqual(head, "Orice bilet plătit" if lang == "ro" else "Every paid ticket")
                elif band.up_to < 10**9:
                    self.assertIn(f"{fmt(lo)} - {fmt(band.up_to)}", head)
                else:
                    self.assertIn(fmt(lo - 1), head)
                lo = band.up_to + 1
            q1, q4 = pricing.quote_order(3000, 1), pricing.quote_order(3000, 4)
            for bani in (q1.total, q1.buyer_fee, q4.total, q4.buyer_fee, pricing.commission(0, 1, 3000),
                         pricing.commission(300, 1, 3000)):
                self.assertIn(money(bani), sec)
            self.assertEqual(sec.count("<table"), 3, "venue table, bands table, buyer table")

    def test_buyer_and_venue_tables_are_plain_tables(self):
        sec = self.section(self.page("en"), "pricing")
        self.assertIn("What the venue pays", sec)
        self.assertIn("What the buyer pays", sec)
        self.assertEqual(sec.count("<caption"), 3)
        self.assertNotIn("<script", sec)

    def test_endpoint_reference_lists_every_operation(self):
        spec = self.spec()
        for lang in ("ro", "en"):
            sec = self.section(self.page(lang), "reference")
            for path, method, op in operations(spec):
                self.assertIn(f'>{method}</span>', sec)
                self.assertIn(f"<code>{html.escape(path)}</code>", sec)
                self.assertIn(html.escape(i18n.tr(lang, f"docs.op_{op['operationId']}")), sec)
        for _p, _m, op in operations(spec):
            self.assertEqual(op["summary"], i18n.EN[f"docs.op_{op['operationId']}"])
        self.assertEqual(self.section(self.page("en"), "reference").count("<tr><td>"), len(ext_apidocs.ops(self.app)))

    def test_error_table_lists_every_code(self):
        sec = self.section(self.page("en"), "errors")
        for code, status, _t, _r in ext_apidocs.error_rows(self.app):
            self.assertIn(f"<code>{code}</code>", sec)
            self.assertIn(f"<td>{status}</td>", sec)
        self.assertIn('"error": "not_found"', html.unescape(sec))

    def test_sections_cover_the_requested_topics(self):
        m = self.page("en")
        for needle in ("Quick start", "Authentication", "Pricing for integrators", "Payment webhooks", "Errors",
                       "Sandbox and test mode", "Security notes", "Python example", "X-Venue-Key", "X-Fake-Signature",
                       "idempotency_key", "psp_event_id", "HMAC-SHA256", "X-Invite-Token", "urllib", "curl",
                       "Retry-After", "/api/openapi.json", "bani"):
            self.assertIn(needle, m, needle)
        sec = self.section(m, "security")
        for needle in ("X-Venue-Key", "CORS", "bearer secrets", "Never put it in a web page"):
            self.assertIn(needle, sec)
        self.assertNotIn("Try it", m)  # no console: the task asked for documentation only

    def test_live_mode_note_differs_from_test_mode(self):
        test, live = self.page("en"), self.page("en", self.live_app())
        self.assertIn("This server is in test mode", test)
        self.assertNotIn("This server is in test mode", live)
        self.assertIn("This server is not in test mode", live)


# =========================================================================== 4. escaping

class Escaping(Docs):
    def test_operator_configured_values_are_escaped(self):
        evil = 'http://x.test/"><script>alert(1)</script><img src=x onerror=alert(2)>'
        app = api.create_app(self.engine, env={"KRONVENUE_ENV": "test"}, provider=self.provider, base_url=evil,
                             outbox_dir=self.outbox)
        for lang in ("ro", "en"):
            r = call(app, "GET", f"/developers?lang={lang}")
            self.assertEqual(r.status, 200)
            self.assertNotIn("<script>alert", r.text)
            self.assertNotIn("<img src=x", r.text)
            self.assertNotIn('"><script', r.text)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", r.text)
            self.assertEqual(injected(r.text), [])
        spec = call(app, "GET", "/api/openapi.json")
        self.assertEqual(json.loads(spec.text)["servers"][0]["url"], evil.rstrip("/"))  # JSON string, not markup
        self.assertTrue(spec.headers["content-type"].startswith("application/json"))
        self.assertEqual(spec.headers["x-content-type-options"], "nosniff")

    def test_query_headers_and_cookies_are_never_reflected(self):
        payload = '"><script>alert(1)</script>'
        r = self.req("GET", f"/developers?lang={payload}&x={payload}&invite={payload}",
                     headers={"Accept-Language": payload, "Cookie": f"kv_lang={payload}", "Referer": payload,
                              "Host": payload, "X-Forwarded-Host": payload})
        self.assertEqual(r.status, 200)
        self.assertNotIn("alert(1)", r.text)
        self.assertIn('<html lang="ro">', r.text)
        self.assertEqual(r.cookies, [])

    def test_texts_from_the_strings_table_are_escaped_and_code_spans_cannot_inject(self):
        payload = "<img src=x onerror=alert(1)> & `<b>bold</b>` \"q\" 'q'"
        saved = {l: dict(t) for l, t in (("ro", i18n.RO), ("en", i18n.EN))}
        try:
            for table in (i18n.RO, i18n.EN):
                for key in ("docs.lead", "docs.h1", "docs.s_quick", "docs.qs1_p", "docs.er_bad_input",
                            "docs.op_createVenue", "docs.pr_trial_v", "docs.mode_test"):
                    table[key] = payload
            for lang in ("ro", "en"):
                m = self.page(lang)
                self.assertNotIn("<img src=x", m)
                self.assertNotIn("<b>bold</b>", m)
                self.assertIn("&lt;img src=x onerror=alert(1)&gt;", m)
                self.assertIn("<code>&lt;b&gt;bold&lt;/b&gt;</code>", m)
                self.assertIn("&amp;", m)
                self.assertEqual(injected(m), [])
                self.assertIn('content="&lt;img src=x onerror=alert(1)&gt;', m)  # the meta description is escaped too
        finally:
            i18n.RO.clear()
            i18n.RO.update(saved["ro"])
            i18n.EN.clear()
            i18n.EN.update(saved["en"])

    def test_code_blocks_only_contain_escaped_text(self):
        m = self.page("en")
        raw_blocks = re.findall(r'<pre class="code"[^>]*><code>(.*?)</code></pre>', m, re.S)
        self.assertGreater(len(raw_blocks), 25)
        for raw in raw_blocks:
            self.assertNotIn("<", raw, "markup inside a code block must be escaped")
            self.assertNotRegex(raw, r"&(?!(?:lt|gt|amp|quot|#x27);)", "a bare ampersand")
        # the here-documents and JSON quotes appear only in escaped form
        self.assertTrue(any("&lt;&lt;EOF" in raw for raw in raw_blocks))
        self.assertTrue(any("&quot;owner_email&quot;" in raw for raw in raw_blocks))

    def test_data_attributes_cannot_break_out(self):
        for b in code_blocks(self.page("en")):
            for k, v in b["attrs"].items():
                self.assertRegex(v, r"^[A-Za-z0-9_=;.\-]*$", f"data-{k}")


# =========================================================================== 5. secrets

class NoSecrets(Docs):
    def test_nothing_secret_is_ever_printed(self):
        key = self.venue()
        h = {"X-Venue-Key": key}
        priv = self.req("POST", "/api/events", headers=h, body={"title": "Hidden", "starts_at": STARTS, "capacity": 10,
                                                               "price_bani": 1000, "visibility": "private"}).json()
        self.req("POST", f"/api/events/{priv['id']}/publish", headers=h)
        ev = self.event(key, "Public concert")
        order = self.paid_order(ev, 2)
        door = self.req("POST", f"/api/events/{ev['id']}/door-code", headers=h).json()["door_code"]
        sess = self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": door}).json()["session"]
        manifest = self.req("GET", "/api/scanner/manifest", headers={"Authorization": f"Bearer {sess}"}).json()
        secrets_ = {"api key": key, "invite token": priv["invite_token"], "session": sess, "webhook secret": SECRET,
                    "master secret": MASTER.decode(), "event key": manifest["event_key_b64"],
                    "order id": order["order_id"], "event id": ev["id"], "private event id": priv["id"],
                    "venue email": "qa-owner1@example.ro", "buyer email": "buyer@example.ro",
                    "private title": "Hidden"}
        secrets_.update({f"ticket token {i}": t["token"] for i, t in enumerate(order["tickets"])})
        env = {"TICKET_MASTER_SECRET": "zz-master-secret-for-this-test", "KRONVENUE_FAKE_WEBHOOK_SECRET": "zz-hook-secret-xx"}
        secrets_.update({k: v for k, v in env.items()})
        with mock.patch.dict(os.environ, env):
            for url in ("/developers?lang=ro", "/developers?lang=en", "/api/openapi.json", "/developers/docs.css",
                        "/developers/docs.js"):
                text = self.req("GET", url).text
                for what, value in secrets_.items():
                    self.assertNotIn(value, text, f"{what} appears in {url}")
        for url in ("/developers?lang=en", "/api/openapi.json"):
            text = self.req("GET", url).text
            self.assertNotIn("Public concert", text)
            for real in re.findall(r"kv_[A-Za-z0-9_-]{20,}", text):
                self.assertEqual(real, ext_apidocs.Examples.KEY)  # the only key-shaped string is the fake one

    def test_the_example_values_are_fakes_that_cannot_open_anything(self):
        ex = ext_apidocs.Examples
        self.assertIsNone(self.engine.authenticate_venue(ex.KEY))
        self.assertIsNone(self.engine.scanner_session(ex.SESSION))
        self.assertEqual(len(ex.KEY), 3 + 43)
        self.assertEqual(len(ex.TOKEN), 43)
        for oid in (ex.ORDER_ID, ex.EVENT_ID):
            self.assertEqual(self.req("GET", f"/api/orders/{oid}").status, 404)
            self.assertEqual(self.req("GET", f"/api/public/events/{oid}").status, 404)
        ev = self.event(self.venue())
        key = engine.tokens.event_key(MASTER, ev["id"], 1)
        self.assertIsNone(engine.tokens.verify(key, ex.TOKEN))
        self.assertRegex(ex.KEY, r"EXAMPLE")
        self.assertRegex(ex.SESSION, r"EXAMPLE")
        self.assertTrue(ex.ORDER_ID.startswith("00000000-0000-4000-8000-"))
        self.assertEqual(self.req("POST", "/api/webhooks/payments", raw=b"{}", headers={"X-Fake-Signature": "0" * 64}).status, 401)

    def test_the_module_never_reads_the_environment_files_or_the_database(self):
        """The page and the spec are built from code and constants only, so no secret can leak into them. Checked on
        the syntax tree: the Python example printed on the page legitimately mentions os.environ in a string."""
        import ast
        tree = ast.parse(inspect.getsource(ext_apidocs))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported |= {f"{node.module or ''}.{a.name}".strip(".") for a in node.names}
            elif isinstance(node, ast.Call):
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", "")
                self.assertNotIn(name, {"open", "getenv", "execute", "connect", "read_text", "read_bytes", "environ"})
            elif isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, {"environ", "_conn", "authenticate_venue", "get_venue", "get_order"})
        self.assertEqual(imported, {"__future__.annotations", "json", "re", "datetime.timedelta", "api", "buyer", "engine",
                                    "i18n", "pages", "pricing", "ext_seating"})
        src = inspect.getsource(ext_apidocs)
        for needle in ("TICKET_MASTER_SECRET", "kronvenue-dev.secret", "api_key_hash"):
            self.assertNotIn(needle, src)


# =========================================================================== the checker itself

class CheckerSelfTest(unittest.TestCase):
    """The validator and the shell runner are test code: make sure they can actually fail."""

    spec = {"components": {"schemas": {"X": {"type": "object", "required": ["a"], "properties": {
        "a": {"type": "integer", "minimum": 1}, "b": {"type": ["string", "null"], "enum": ["p", None]},
        "c": {"$ref": "#/components/schemas/Y"}}}, "Y": {"type": "array", "items": {"type": "string", "maxLength": 2}}}}}

    def check(self, value, strict=False):
        return Schema(self.spec).errors({"$ref": "#/components/schemas/X"}, value, strict=strict)

    def test_validator_catches_problems(self):
        self.assertEqual(self.check({"a": 1, "b": None, "c": ["ab"]}), [])
        self.assertTrue(self.check({}))                       # required
        self.assertTrue(self.check({"a": True}))              # bool is not an integer
        self.assertTrue(self.check({"a": 0}))                 # minimum
        self.assertTrue(self.check({"a": 1, "b": "q"}))       # enum
        self.assertTrue(self.check({"a": 1, "c": ["abc"]}))   # $ref + items + maxLength
        self.assertTrue(self.check({"a": 1, "zzz": 1}, strict=True))
        self.assertEqual(self.check({"a": 1, "zzz": 1}), [])

    def test_shape_problems_both_directions(self):
        self.assertEqual(shape_problems({"a": 1, "b": [{"c": "x"}]}, {"a": 5, "b": [{"c": "y"}, {"c": "z"}]}), [])
        self.assertTrue(shape_problems({"a": 1}, {}))
        self.assertTrue(shape_problems({"a": 1}, {"a": 1, "extra": 2}))
        self.assertTrue(shape_problems({"a": 1}, {"a": "1"}))
        self.assertTrue(shape_problems({"a": True}, {"a": 1}))
        self.assertTrue(shape_problems({"a": [1]}, {"a": []}))
        self.assertEqual(shape_problems({"a": None}, {"a": "anything"}), [])

    def test_logical_lines_and_heredocs(self):
        text = 'curl -sS \\\n  -X POST "$BASE/x" \\\n  --data-binary @- <<EOF\n{"a":"$V"}\nEOF\nA=1\n'
        lines = [ln for ln in Shell.logical_lines(text) if ln[0]]
        self.assertEqual(len(lines), 2)
        self.assertEqual(shlex.split(lines[0][0]), ["curl", "-sS", "-X", "POST", "$BASE/x", "--data-binary", "@-"])
        self.assertEqual(lines[0][1], '{"a":"$V"}\n')
        self.assertEqual(lines[1], ("A=1", None))


if __name__ == "__main__":
    unittest.main()
