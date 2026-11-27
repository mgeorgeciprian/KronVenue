"""Event extraction from what a source publishes. Every parser returns raw records with the same keys:

  name, startDate | start, endDate | end, venue, address, city, url, offers, isAccessibleForFree, eventStatus,
  types, category_hint, uid

`start` / `end` are (aware UTC datetime, all_day) tuples when the parser already resolved the time; otherwise
`startDate` / `endDate` hold ISO 8601 text that normalize.parse_iso reads. Descriptions and images are never read.

Formats
  json-ld    <script type="application/ld+json"> with schema.org Event (and its subtypes), also inside @graph
  microdata  itemscope / itemtype="https://schema.org/...Event" with itemprop values
  iCalendar  VEVENT: SUMMARY, DTSTART / DTEND (UTC, TZID or floating = Bucharest, VALUE=DATE), LOCATION, URL, UID
  RSS, Atom  items that carry an event date (RSS event module ev:startdate / ev:enddate / ev:location); a post date is
             not an event date, so items without one are skipped
  adapters   plain-HTML events pages of named sources whose robots.txt allows us (see ADAPTERS)
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser

from . import tz
from .normalize import fold

MAX_NODES = 150_000
MAX_EVENTS = 500
VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())


# --------------------------------------------------------------------------- a small tolerant DOM

class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict, parent: "Node | None"):
        self.tag, self.attrs, self.children, self.parent = tag, attrs, [], parent

    @property
    def classes(self) -> list[str]:
        return (self.attrs.get("class") or "").split()

    def iter(self):
        stack = [self]
        while stack:
            n = stack.pop()
            yield n
            stack.extend(reversed([c for c in n.children if isinstance(c, Node)]))

    def find_all(self, tag: str | None = None, cls: str | None = None) -> list["Node"]:
        return [n for n in self.iter() if n is not self and (tag is None or n.tag == tag)
                and (cls is None or cls in n.classes)]

    def find(self, tag: str | None = None, cls: str | None = None) -> "Node | None":
        for n in self.iter():
            if n is not self and (tag is None or n.tag == tag) and (cls is None or cls in n.classes):
                return n
        return None

    def text(self) -> str:
        parts = []
        for n in self.iter():
            for c in n.children:
                if isinstance(c, str):
                    parts.append(c)
        return " ".join(" ".join(parts).split())


class _Builder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root", {}, None)
        self.cur = self.root
        self.count = 0
        self.scripts: list[tuple[dict, str]] = []
        self._script: tuple[dict, list] | None = None
        self._style = False

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs[:40]}
        if tag == "script":
            self._script = (a, [])
            return
        if tag == "style":
            self._style = True
            return
        self.count += 1
        if self.count > MAX_NODES:
            return
        node = Node(tag, a, self.cur)
        self.cur.children.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        if tag in ("script", "style"):
            return
        self.handle_starttag(tag, attrs)
        if tag not in VOID and self.cur.tag == tag:
            self.cur = self.cur.parent or self.root

    def handle_endtag(self, tag):
        if tag == "script":
            if self._script is not None:
                self.scripts.append((self._script[0], "".join(self._script[1])))
            self._script = None
            return
        if tag == "style":
            self._style = False
            return
        n = self.cur
        while n is not None and n is not self.root:
            if n.tag == tag:
                self.cur = n.parent or self.root
                return
            n = n.parent
        # an end tag with no open element: ignored

    def handle_data(self, data):
        if self._script is not None:
            if sum(len(x) for x in self._script[1]) < 2_000_000:
                self._script[1].append(data)
            return
        if self._style:
            return
        if self.count <= MAX_NODES and data.strip():
            self.cur.children.append(data)


def dom(html_text: str) -> _Builder:
    b = _Builder()
    try:
        b.feed(html_text[:4_000_000])
        b.close()
    except (AssertionError, ValueError):  # html.parser on hostile markup: keep what was built
        pass
    return b


# --------------------------------------------------------------------------- schema.org (JSON-LD and microdata)

def _types(node: dict) -> list[str]:
    t = node.get("@type") or node.get("type")
    if isinstance(t, str):
        t = [t]
    return [str(x).rsplit("/", 1)[-1] for x in (t or []) if isinstance(x, str)]


def _is_event(node: dict) -> bool:
    return any(t.endswith("Event") or t == "Festival" for t in _types(node))


def _first(v):
    if isinstance(v, list):
        return next((x for x in v if x not in (None, "")), None)
    return v


def _from_schema(node: dict) -> dict:
    loc = _first(node.get("location"))
    venue = address = city = None
    if isinstance(loc, dict):
        venue = _first(loc.get("name"))
        addr = _first(loc.get("address"))
        if isinstance(addr, dict):
            parts = [_first(addr.get("streetAddress"))]
            city = _first(addr.get("addressLocality"))
            address = ", ".join(str(p) for p in parts + [city] if isinstance(p, str) and p.strip())
        elif isinstance(addr, str):
            address = addr
    elif isinstance(loc, str):
        venue = loc
    url = _first(node.get("url"))
    if not isinstance(url, str) and isinstance(node.get("@id"), str) and node["@id"].startswith("http"):
        url = node["@id"]
    return {
        "name": _first(node.get("name")), "startDate": _first(node.get("startDate")),
        "endDate": _first(node.get("endDate")), "venue": venue, "address": address, "city": city,
        "url": url if isinstance(url, str) else None, "offers": node.get("offers"),
        "isAccessibleForFree": _first(node.get("isAccessibleForFree")),
        "eventStatus": _first(node.get("eventStatus")), "types": _types(node), "uid": None,
    }


def _walk_events(data, out: list, depth: int = 0) -> None:
    if depth > 8 or len(out) >= MAX_EVENTS:
        return
    if isinstance(data, list):
        for x in data[:1000]:
            _walk_events(x, out, depth + 1)
    elif isinstance(data, dict):
        if _is_event(data):
            out.append(_from_schema(data))
        for key, value in data.items():
            if key in ("location", "offers", "performer", "organizer", "image", "description"):
                continue
            if isinstance(value, (list, dict)):
                _walk_events(value, out, depth + 1)


def extract_jsonld(html_text: str, built: _Builder | None = None) -> list[dict]:
    b = built or dom(html_text)
    out: list[dict] = []
    for attrs, body in b.scripts:
        if (attrs.get("type") or "").split(";")[0].strip().lower() != "application/ld+json":
            continue
        try:
            data = json.loads(body.strip(), strict=False)
        except (ValueError, RecursionError):
            continue
        _walk_events(data, out)
    return out


def _microdata_value(n: Node):
    tag, a = n.tag, n.attrs
    if "content" in a:
        return a["content"]
    if tag == "time" and a.get("datetime"):
        return a["datetime"]
    if tag in ("a", "link", "area") and a.get("href"):
        return a["href"]
    if tag in ("img", "audio", "video", "source", "iframe", "embed"):
        return None  # media (images) are never taken
    if tag == "data" and "value" in a:
        return a["value"]
    return n.text()


def _microdata_item(n: Node, depth: int = 0) -> dict:
    item: dict = {"@type": [t.rsplit("/", 1)[-1] for t in (n.attrs.get("itemtype") or "").split()]}
    if depth > 6:
        return item

    def visit(parent: Node):
        for c in parent.children:
            if not isinstance(c, Node):
                continue
            props = (c.attrs.get("itemprop") or "").split()
            if props:
                value = _microdata_item(c, depth + 1) if "itemscope" in c.attrs else _microdata_value(c)
                for p in props:
                    if p in ("description", "image"):
                        continue
                    if p in item:
                        prev = item[p]
                        item[p] = (prev if isinstance(prev, list) else [prev]) + [value]
                    else:
                        item[p] = value
                if "itemscope" in c.attrs:
                    continue  # its own properties belong to the nested item
            elif "itemscope" in c.attrs:
                continue  # an unrelated item nested inside
            visit(c)
    visit(n)
    return item


def extract_microdata(html_text: str, built: _Builder | None = None) -> list[dict]:
    b = built or dom(html_text)
    out = []
    for n in b.root.iter():
        if n is b.root or "itemscope" not in n.attrs:
            continue
        kinds = [t.rsplit("/", 1)[-1] for t in (n.attrs.get("itemtype") or "").split()]
        if not any(k.endswith("Event") or k == "Festival" for k in kinds):
            continue
        item = _microdata_item(n)
        if _is_event(item):
            out.append(_from_schema(item))
            if len(out) >= MAX_EVENTS:
                break
    return out


def extract_schema(html_text: str) -> list[dict]:
    """JSON-LD first, then microdata (a page may use either)."""
    b = dom(html_text)
    found = extract_jsonld(html_text, b) + extract_microdata(html_text, b)
    seen, out = set(), []
    for r in found:
        key = (fold(str(r.get("name") or "")), str(r.get("startDate") or ""))
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


# --------------------------------------------------------------------------- iCalendar (RFC 5545)

_WINDOWS_BUCHAREST = {"gtb standard time", "e. europe standard time", "fle standard time"}


def _ical_unescape(v: str) -> str:
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), v)


def _ical_dt(value: str, params: dict) -> tuple[datetime, bool] | None:
    value = value.strip()
    try:
        if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
            d = date(int(value[0:4]), int(value[4:6]), int(value[6:8]))
            return tz.day_start_utc(d), True
        m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})?(Z?)", value)
        if not m:
            return None
        y, mo, d, hh, mm, ss, z = m.groups()
        naive = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0))
    except ValueError:
        return None
    if z == "Z":
        return naive.replace(tzinfo=timezone.utc), False
    zone = params.get("TZID", "").strip('"').strip()
    if not zone or zone.lower() in ("europe/bucharest", "europe/chisinau") or zone.lower() in _WINDOWS_BUCHAREST:
        return tz.local_to_utc(naive), False   # floating times of a Brașov calendar are Bucharest time
    if zone.upper() in ("UTC", "GMT", "ETC/UTC"):
        return naive.replace(tzinfo=timezone.utc), False
    try:
        from zoneinfo import ZoneInfo
        return naive.replace(tzinfo=ZoneInfo(zone)).astimezone(timezone.utc), False
    except Exception:  # unknown zone (or no tzdata): the time cannot be trusted, skip the event
        return None


def parse_ical(text: str) -> list[dict]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")[:200_000]:
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    out, cur, depth = [], None, 0
    for line in lines:
        if ":" not in line:
            continue
        head, value = line.split(":", 1)
        name, *pp = head.split(";")
        name = name.upper().strip()
        params = {}
        for p in pp:
            if "=" in p:
                k, v = p.split("=", 1)
                params[k.upper().strip()] = v
        if name == "BEGIN":
            if value.strip().upper() == "VEVENT" and cur is None:
                cur, depth = {}, 0
            elif cur is not None:
                depth += 1  # VALARM inside an event
            continue
        if name == "END":
            if cur is not None and depth:
                depth -= 1
            elif cur is not None and value.strip().upper() == "VEVENT":
                rec = _ical_record(cur)
                if rec:
                    out.append(rec)
                    if len(out) >= MAX_EVENTS:
                        break
                cur = None
            continue
        if cur is not None and not depth and name not in cur:
            cur[name] = (value, params)
    return out


def _ical_record(ev: dict) -> dict | None:
    if "DTSTART" not in ev or "SUMMARY" not in ev:
        return None
    start = _ical_dt(*ev["DTSTART"])
    if not start:
        return None
    end = _ical_dt(*ev["DTEND"]) if "DTEND" in ev else None
    if end and start[1] and end[1]:
        end = (end[0] - timedelta(seconds=1), True)  # DTEND of an all-day event is exclusive
    location = _ical_unescape(ev.get("LOCATION", ("", {}))[0])
    venue, _, address = location.partition(",")
    status = ev.get("STATUS", ("", {}))[0]
    cats = _ical_unescape(ev.get("CATEGORIES", ("", {}))[0])
    return {"name": _ical_unescape(ev["SUMMARY"][0]), "start": start, "end": end, "venue": venue.strip() or None,
            "address": address.strip() or None, "city": None, "url": ev.get("URL", ("", {}))[0].strip() or None,
            "offers": None, "isAccessibleForFree": None, "eventStatus": "cancelled" if status.upper() == "CANCELLED" else "",
            "types": [], "category_hint": cats, "uid": ev.get("UID", ("", {}))[0].strip()[:200] or None}


# --------------------------------------------------------------------------- RSS 2.0 / RSS 1.0 / Atom

EV_NS = "http://purl.org/rss/1.0/modules/event/"
ATOM_NS = "{http://www.w3.org/2005/Atom}"


def parse_feed(text: str) -> list[dict]:
    head = text[:4096].lower()
    if "<!doctype" in head or "<!entity" in text.lower():
        return []  # no DTDs or entity declarations (entity expansion attacks)
    try:
        root = ET.fromstring(text.encode("utf-8", "replace")[:4_000_000])
    except ET.ParseError:
        return []
    out = []
    items = [e for e in root.iter() if e.tag in ("item", f"{ATOM_NS}entry", "{http://purl.org/rss/1.0/}item")]
    for it in items[:MAX_EVENTS]:
        start = it.findtext(f"{{{EV_NS}}}startdate")
        if not start:
            continue
        title = it.findtext("title") or it.findtext(f"{ATOM_NS}title") or it.findtext("{http://purl.org/rss/1.0/}title")
        link = it.findtext("link") or it.findtext("{http://purl.org/rss/1.0/}link")
        if not link:
            for le in it.findall(f"{ATOM_NS}link"):
                if le.get("rel", "alternate") == "alternate" and le.get("href"):
                    link = le.get("href")
                    break
        location = it.findtext(f"{{{EV_NS}}}location") or ""
        venue, _, address = location.partition(",")
        out.append({"name": title, "startDate": start.strip(), "endDate": (it.findtext(f"{{{EV_NS}}}enddate") or "").strip() or None,
                    "venue": venue.strip() or None, "address": address.strip() or None, "city": None,
                    "url": (link or "").strip() or None, "offers": None, "isAccessibleForFree": None, "eventStatus": "",
                    "types": [], "category_hint": it.findtext(f"{{{EV_NS}}}type") or "",
                    "uid": (it.findtext("guid") or it.findtext(f"{ATOM_NS}id") or "").strip()[:200] or None})
    return out


# --------------------------------------------------------------------------- human dates in plain HTML

MONTHS = {
    "ianuarie": 1, "ian": 1, "january": 1, "jan": 1, "februarie": 2, "feb": 2, "february": 2, "martie": 3, "mar": 3,
    "march": 3, "aprilie": 4, "apr": 4, "april": 4, "mai": 5, "may": 5, "iunie": 6, "iun": 6, "june": 6, "jun": 6,
    "iulie": 7, "iul": 7, "july": 7, "jul": 7, "august": 8, "aug": 8, "septembrie": 9, "sep": 9, "sept": 9,
    "september": 9, "octombrie": 10, "oct": 10, "october": 10, "noiembrie": 11, "noi": 11, "nov": 11, "november": 11,
    "decembrie": 12, "dec": 12, "december": 12,
}
_MONTH_RX = "|".join(sorted(MONTHS, key=len, reverse=True))
_D_M_Y = re.compile(rf"\b(\d{{1,2}})\s*(?:\.|-)?\s*({_MONTH_RX})\.?\b(?:\s*,?\s*(\d{{4}}))?")
_M_D_Y = re.compile(rf"\b({_MONTH_RX})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:\s*,?\s*(\d{{4}}))?")
_TIME = re.compile(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\s*(am|pm)?\b|\b(1[0-2]|0?[1-9])\s*(am|pm)\b", re.I)


def parse_human_date(text: str, today: date) -> tuple[int, int, int] | None:
    """'25 decembrie 2026', '26 NOV', 'November 28, 2026' -> (year, month, day). A missing year is the next
    occurrence (a date more than 30 days in the past means next year)."""
    f = fold(text)
    m = _D_M_Y.search(f)
    if m:
        day, month, year = int(m.group(1)), MONTHS[m.group(2)], m.group(3)
    else:
        m = _M_D_Y.search(f)
        if not m:
            return None
        month, day, year = MONTHS[m.group(1)], int(m.group(2)), m.group(3)
    try:
        if year:
            d = date(int(year), month, day)
        else:
            d = date(today.year, month, day)
            if d < today - timedelta(days=30):
                d = date(today.year + 1, month, day)
    except ValueError:
        return None
    return d.year, d.month, d.day


def parse_times(text: str) -> list[tuple[int, int]]:
    """Every clock time in `text` ('19:00', '19.30', '10:00 pm', '9 pm'), years and dates excluded."""
    cleaned = re.sub(r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b|\b(19|20)\d{2}\b", " ", text)
    out = []
    for m in _TIME.finditer(cleaned):
        if m.group(1) is not None:
            h, mi, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
        else:
            h, mi, ap = int(m.group(4)), 0, m.group(5).lower()
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
        out.append((h, mi))
    return out


def _local(ymd, hm) -> tuple[datetime, bool]:
    y, mo, d = ymd
    if hm is None:
        return tz.day_start_utc(date(y, mo, d)), True
    return tz.local_to_utc(datetime(y, mo, d, hm[0], hm[1])), False


def _rec(name, start, url, venue=None, address=None, end=None, hint="") -> dict:
    return {"name": name, "start": start, "end": end, "venue": venue, "address": address, "city": None, "url": url,
            "offers": None, "isAccessibleForFree": None, "eventStatus": "", "types": [], "category_hint": hint,
            "uid": None}


def _href(n: Node | None) -> str | None:
    if n is None:
        return None
    a = n if n.tag == "a" else n.find("a")
    return a.attrs.get("href") if a is not None else None


# --------------------------------------------------------------------------- site adapters (plain HTML only)

def adapter_opera(html_text: str, today: date) -> list[dict]:
    """Opera Brașov, /spectacole/calendar-evenimente/ (article.ob-event-card)."""
    out = []
    for card in dom(html_text).root.find_all("article", "ob-event-card")[:MAX_EVENTS]:
        title_n = card.find(cls="ob-event-title")
        if title_n is None:
            continue
        title = title_n.text()
        second = card.find(cls="ob-event-title-second")
        if second is not None and second.text():
            title = f"{title}: {second.text()}"
        day = card.find(cls="ob-event-day")
        month = card.find(cls="ob-event-month-name")
        year = card.find(cls="ob-event-year")
        ymd = parse_human_date(" ".join(x.text() for x in (day, month, year) if x is not None), today)
        if not ymd:
            continue
        time_n = card.find(cls="ob-event-time")
        times = parse_times(time_n.text()) if time_n is not None else []
        cat = card.find(cls="ob-event-category")
        out.append(_rec(title, _local(ymd, times[0] if times else None), _href(card.find("a", "ob-event-button")),
                        hint=cat.text() if cat is not None else ""))
    return out


def adapter_sica(html_text: str, today: date) -> list[dict]:
    """Teatrul Sică Alexandrescu, /program/ (div.event__item--program; dates without a year)."""
    out = []
    for item in dom(html_text).root.find_all("div", "event__item--program")[:MAX_EVENTS]:
        title_n = item.find("h5")
        text_box = item.find(cls="event__item__content__text")
        date_box = None
        for d in item.find_all("div", "date"):
            if "sala" not in d.classes and "buyti" not in d.classes:
                date_box = d
                break
        if title_n is None or date_box is None:
            continue
        ymd = parse_human_date(date_box.text(), today)
        if not ymd:
            continue
        times = parse_times(date_box.text())
        out.append(_rec(title_n.text(), _local(ymd, times[0] if times else None), _href(text_box), hint="teatru"))
    return out


def adapter_reduta(html_text: str, today: date) -> list[dict]:
    """Centrul Cultural Reduta, /categorie/evenimente (div.event-content-box)."""
    out = []
    for box in dom(html_text).root.find_all("div", "event-content-box")[:MAX_EVENTS]:
        title_box = box.find(cls="event-item-title")
        date_n = box.find(cls="event-date")
        if title_box is None or date_n is None:
            continue
        ymd = parse_human_date(date_n.text(), today)
        if not ymd:
            continue
        times = parse_times(date_n.text())
        venue_n = box.find(cls="event-desc")
        out.append(_rec(title_box.text(), _local(ymd, times[0] if times else None), _href(title_box),
                        venue=venue_n.text() if venue_n is not None else None))
    return out


def adapter_kmhe(html_text: str, today: date) -> list[dict]:
    """The events list used by Kruhnen Musik Halle (/events/) and Rockstadt (home page): article.kmhe-row."""
    out = []
    for row in dom(html_text).root.find_all("article", "kmhe-row")[:MAX_EVENTS]:
        sched = row.find(cls="kmhe-schedule")
        head = row.find("h3")
        if sched is None or head is None:
            continue
        ymd = parse_human_date(sched.text(), today)
        if not ymd:
            continue
        times = parse_times(sched.text())
        start = _local(ymd, times[0] if times else None)
        end = None
        if len(times) > 1:
            end = _local(ymd, times[1])
            if end[0] <= start[0]:  # past midnight
                end = (end[0] + timedelta(days=1), False)
        venue = address = None
        parent = head.parent
        if parent is not None:
            for c in parent.children:
                if isinstance(c, Node) and c.tag == "div" and not c.classes:
                    venue, _, address = c.text().partition(",")
                    break
        out.append(_rec(head.text(), start, _href(head), venue=(venue or "").strip() or None,
                        address=(address or "").strip(" ,") or None, end=end))
    return out


ADAPTERS = {"opera": adapter_opera, "sica": adapter_sica, "reduta": adapter_reduta, "kmhe": adapter_kmhe}


def parse(method: str, adapter: str | None, text: str, today: date) -> list[dict]:
    if method in ("jsonld", "microdata"):
        return extract_schema(text)
    if method == "ical":
        return parse_ical(text)
    if method == "rss":
        return parse_feed(text)
    if method == "adapter":
        fn = ADAPTERS.get(adapter or "")
        return fn(text, today) if fn else []
    return []
