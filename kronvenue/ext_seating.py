"""Reserved (numbered) seating for small theatres and cinemas: a KronVenue extension module.

Loaded by `kronvenue.api.App` (see `App.EXTENSIONS`); `routes(app)` returns the extra routes. An event without a
seat layout behaves exactly as before: every route here hands such an event to the original handler.

What lives where
- This file: the layout generator (pure functions, no I/O), the Romanian and English texts (`seat.*`), the HTTP routes.
- engine.py / db.py: storing a layout, selling and releasing seats (atomic, never twice), tickets bound to seats.
- pricing.py: quote_subtotal and commission_for_prices, the same fee formula and bands for seats with different prices.

Routes
  POST   /api/events/{id}/layout        venue key, draft events only: generate and attach a layout (replaces one). Optional
                                        hand edits (`overrides`: seat id -> standard | vip | wheelchair | blocked) and a
                                        stage text (`stage_label`), made by the hall designer (ext_hall.py, which also
                                        previews a layout without saving it)
  GET    /api/events/{id}/layout        venue key: the layout and the status of every seat (any event status)
  DELETE /api/events/{id}/layout        venue key, draft events only: back to general admission
  GET    /api/public/events/{id}/seats  status of every seat, never any buyer data
  GET    /api/public/events/{id}/quote?seats=E7,E8   price of a seat selection, fee on the true sum
  POST   /api/checkout                  same contract as before, plus `seats`: ["E7", "E8"] (qty must equal its length)
  POST   /api/orders/{id}/cancel        the buyer gives up an unpaid order: its seats are free again at once
  GET    /api/orders/{id}, GET /api/public/events/{id}, GET /e/{id}, POST /api/events/{id}/publish
                                        wrapped: same answers for ordinary events, seat details for seated ones. Publish also
                                        takes {"paid": true}: a paid event without a free-trial slot (a hall over the trial limit)
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime

from . import i18n, pages
from .api import ID_RE, IDEM_RE, ApiError, RateLimiter, json_response
from .engine import HOLD_SECONDS, MAX_QTY, EngineError

# =============================================================================== texts
RO = {
    # --- seat types, states, labels
    "seat.type_standard": "Loc standard", "seat.type_vip": "VIP", "seat.type_wheelchair": "Loc pentru scaun cu rotile",
    "seat.label": "Rândul {row}, locul {number}",
    "seat.front_stage": "SCENĂ", "seat.front_screen": "ECRAN",
    "seat.st_available": "liber", "seat.st_held": "ținut de alt cumpărător", "seat.st_sold": "vândut",
    "seat.st_selected": "ales de tine",
    # --- picker (server-rendered part)
    "seat.pick_h": "Alege locurile",
    "seat.pick_help": "Apasă pe un loc liber ca să-l alegi. De la tastatură: săgețile te mută între locuri, "
                      "Spațiu sau Enter alege sau scoate locul.",
    "seat.legend": "Legendă", "seat.map_label": "Harta sălii",
    "seat.selected_h": "Locurile tale", "seat.selected_none": "Nu ai ales niciun loc încă.",
    "seat.noscript": "Alegerea locurilor are nevoie de JavaScript. Activează-l și reîncarcă pagina.",
    "seat.price_from": "de la {price}", "seat.zoom_in": "Mărește harta", "seat.zoom_out": "Micșorează harta",
    "seat.zoom_fit": "Potrivește harta",
    # --- picker (browser messages)
    "seat.js_loading": "Se încarcă harta sălii...",
    "seat.js_load_fail": "Harta sălii nu s-a putut încărca. Reîncarcă pagina.",
    "seat.js_pick": "Alege cel puțin un loc.",
    "seat.js_max": "Poți alege cel mult {n} locuri.",
    "seat.js_taken": "Locul {seat} tocmai a fost luat de altcineva.",
    "seat.js_unavailable": "Locul {seat} nu este disponibil.",
    "seat.js_added": "Locul {seat} ales.", "seat.js_removed": "Locul {seat} scos.",
    "seat.js_remove": "Scoate", "seat.js_remove_seat": "Scoate locul {seat}", "seat.js_change": "Schimbă locurile",
    "seat.js_counts": "{free} locuri libere din {total}",
    "seat.js_held_note": "Locurile sunt ținute pentru tine 10 minute. Finalizează plata.",
    "seat.js_quote_wait": "Se calculează prețul...",
    # price cards (ext_prices): the map shows the card's prices; a seat's difference to a standard seat is shown apart
    "seat.js_diff_vip": "{sign}{amount} pentru locul VIP, inclus", "seat.js_diff_standard": "{sign}{amount} pentru acest loc, inclus",
    "seat.js_diff_wheelchair": "{sign}{amount} pentru locul de scaun cu rotile, inclus",
    "seat.js_cat_price": "{label}: {price}",
    # --- API messages
    "seat.e_taken": "Unul sau mai multe locuri nu mai sunt disponibile: {seats}. Alege altele.",
    "seat.e_unknown": "Un loc ales nu există în această sală.",
    "seat.e_required": "Alege locurile pe hartă: acest eveniment are locuri numerotate.",
    "seat.e_no_map": "Acest eveniment nu are locuri numerotate.",
    "seat.e_qty": "Numărul de bilete trebuie să fie egal cu numărul de locuri alese.",
    "seat.e_list": "Locurile trebuie să fie o listă de 1 până la 10 coduri de loc (de exemplu E7).",
    "seat.e_dup": "Același loc a fost ales de două ori.",
    "seat.e_draft_only": "Sala se poate schimba doar cât timp evenimentul este ciornă.",
    "seat.e_venue_cap": "Sala are mai multe locuri decât capacitatea locației.",
    "seat.e_trial": "Un eveniment din perioada gratuită poate avea cel mult {n} de locuri. Folosește o sală mai mică.",
    "seat.e_invalid": "Sala nu este validă.",
    "seat.e_cancel_paid": "Doar o comandă neplătită poate fi anulată.",
    "seat.nf_layout": "Acest eveniment nu are locuri numerotate.",
    "seat.v_kind": "Tipul sălii trebuie să fie unul dintre: {kinds}.",
    "seat.v_unknown": "Parametru necunoscut: {field}.",
    "seat.v_range": "{field} trebuie să fie un număr întreg între {lo} și {hi}.",
    "seat.v_vip_from": "Poziția rândurilor VIP trebuie să fie back (spate) sau front (față).",
    "seat.v_row_size": "Rândul {row} ar avea {n} locuri, iar un rând poate avea între 1 și {max}.",
    "seat.v_total": "Sala ar avea {n} locuri, iar maximul este {max}.",
    "seat.v_wheelchair": "Locurile pentru scaun cu rotile nu pot fi mai multe decât locurile din primul rând.",
    "seat.v_vip_rows": "Rândurile VIP nu pot fi mai multe decât rândurile sălii.",
    "seat.v_aisles": "Primul rând are prea puține locuri pentru atâtea culoare.",
    "seat.v_seats": "Trimite ?seats= cu 1 până la 10 coduri de loc, separate prin virgulă.",
    "seat.v_overrides": "Locurile modificate de mână se trimit ca obiect (id-ul locului și tipul lui), cu cel mult {max} de locuri.",
    "seat.v_override_seat": "Locul {seat} nu există în sală.",
    "seat.v_override_type": "Tipul locului {seat} trebuie să fie unul dintre: {types}.",
    "seat.v_no_seats": "Sala nu ar mai avea niciun loc: nu poți scoate toate locurile.",
    "seat.v_paid": "paid trebuie să fie true sau false.",
    "seat.v_stage_label": "Eticheta scenei sau a ecranului: text de cel mult {max} de caractere, fără caractere de control.",
    # --- field names used in the messages above
    "seat.f_rows": "Numărul de rânduri", "seat.f_seats_first_row": "Locurile din primul rând",
    "seat.f_extra_per_row": "Locurile adăugate pe rând", "seat.f_arc_deg": "Arcul (grade)",
    "seat.f_aisles": "Numărul de culoare", "seat.f_vip_rows": "Rândurile VIP",
    "seat.f_wheelchair": "Locurile pentru scaun cu rotile", "seat.f_vip_surcharge_bani": "Suplimentul VIP",
    "seat.f_wheelchair_bani": "Prețul locului pentru scaun cu rotile",
    # --- ticket page and email
    "seat.ticket_seat": "Locul tău", "seat.email_seats": "Locuri",
}

EN = {
    "seat.type_standard": "Standard seat", "seat.type_vip": "VIP", "seat.type_wheelchair": "Wheelchair space",
    "seat.label": "Row {row}, seat {number}",
    "seat.front_stage": "STAGE", "seat.front_screen": "SCREEN",
    "seat.st_available": "available", "seat.st_held": "held by another buyer", "seat.st_sold": "sold",
    "seat.st_selected": "chosen by you",
    "seat.pick_h": "Choose your seats",
    "seat.pick_help": "Select a free seat to choose it. With the keyboard: arrow keys move between seats, "
                      "Space or Enter chooses or removes the seat.",
    "seat.legend": "Legend", "seat.map_label": "Seat map",
    "seat.selected_h": "Your seats", "seat.selected_none": "You have not chosen any seat yet.",
    "seat.noscript": "Choosing seats needs JavaScript. Turn it on and reload the page.",
    "seat.price_from": "from {price}", "seat.zoom_in": "Zoom in", "seat.zoom_out": "Zoom out",
    "seat.zoom_fit": "Fit the map",
    "seat.js_loading": "Loading the seat map...",
    "seat.js_load_fail": "The seat map could not be loaded. Reload the page.",
    "seat.js_pick": "Choose at least one seat.",
    "seat.js_max": "You can choose at most {n} seats.",
    "seat.js_taken": "Seat {seat} was just taken by someone else.",
    "seat.js_unavailable": "Seat {seat} is not available.",
    "seat.js_added": "Seat {seat} chosen.", "seat.js_removed": "Seat {seat} removed.",
    "seat.js_remove": "Remove", "seat.js_remove_seat": "Remove seat {seat}", "seat.js_change": "Change seats",
    "seat.js_counts": "{free} of {total} seats free",
    "seat.js_held_note": "Your seats are held for you for 10 minutes. Finish the payment.",
    "seat.js_quote_wait": "Working out the price...",
    "seat.js_diff_vip": "{sign}{amount} for the VIP seat, included", "seat.js_diff_standard": "{sign}{amount} for this seat, included",
    "seat.js_diff_wheelchair": "{sign}{amount} for the wheelchair space, included",
    "seat.js_cat_price": "{label}: {price}",
    "seat.e_taken": "One or more seats are no longer available: {seats}. Choose other seats.",
    "seat.e_unknown": "A chosen seat does not exist in this room.",
    "seat.e_required": "Choose your seats on the map: this event has numbered seats.",
    "seat.e_no_map": "This event has no numbered seats.",
    "seat.e_qty": "The ticket count must equal the number of seats chosen.",
    "seat.e_list": "Seats must be a list of 1 to 10 seat codes (for example E7).",
    "seat.e_dup": "The same seat was chosen twice.",
    "seat.e_draft_only": "The seat layout can only be changed while the event is a draft.",
    "seat.e_venue_cap": "The layout has more seats than the venue capacity.",
    "seat.e_trial": "An event in the free period can have at most {n} seats. Use a smaller layout.",
    "seat.e_invalid": "The seat layout is not valid.",
    "seat.e_cancel_paid": "Only an unpaid order can be cancelled.",
    "seat.nf_layout": "This event has no numbered seats.",
    "seat.v_kind": "The layout kind must be one of: {kinds}.",
    "seat.v_unknown": "Unknown parameter: {field}.",
    "seat.v_range": "{field} must be a whole number between {lo} and {hi}.",
    "seat.v_vip_from": "The position of the VIP rows must be back or front.",
    "seat.v_row_size": "Row {row} would have {n} seats, and a row can have between 1 and {max}.",
    "seat.v_total": "The layout would have {n} seats, and the maximum is {max}.",
    "seat.v_wheelchair": "There cannot be more wheelchair spaces than seats in the first row.",
    "seat.v_vip_rows": "There cannot be more VIP rows than rows.",
    "seat.v_aisles": "The first row has too few seats for that many aisles.",
    "seat.v_seats": "Send ?seats= with 1 to 10 seat codes, separated by commas.",
    "seat.v_overrides": "Hand-edited seats are sent as an object (seat id and its type), with at most {max} seats.",
    "seat.v_override_seat": "Seat {seat} does not exist in the layout.",
    "seat.v_override_type": "The type of seat {seat} must be one of: {types}.",
    "seat.v_no_seats": "The layout would have no seats left: you cannot remove every seat.",
    "seat.v_paid": "paid must be true or false.",
    "seat.v_stage_label": "The stage or screen label: text of at most {max} characters, without control characters.",
    "seat.f_rows": "Number of rows", "seat.f_seats_first_row": "Seats in the first row",
    "seat.f_extra_per_row": "Extra seats per row", "seat.f_arc_deg": "Arc (degrees)",
    "seat.f_aisles": "Number of aisles", "seat.f_vip_rows": "VIP rows",
    "seat.f_wheelchair": "Wheelchair spaces", "seat.f_vip_surcharge_bani": "VIP surcharge",
    "seat.f_wheelchair_bani": "Price of a wheelchair space",
    "seat.ticket_seat": "Your seat", "seat.email_seats": "Seats",
}

i18n.register("seat.", RO, EN)

# =============================================================================== layout generator (pure)
ROW_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"  # 24 letters, no I and O (they look like 1 and 0 on a ticket)
MAX_ROWS = 40
MAX_PER_ROW = 80
MAX_SEATS = 1500
ROW_PITCH = 1.25     # distance between rows, in seat widths
AISLE_WIDTH = 1.0    # extra space an aisle adds between two seats
FIRST_ROW_Y = 2.5    # straight rows: the stage edge is y = 0, row A sits this far from it
MIN_RADIUS = 3.0     # curved rows: the first row is never closer than this to the stage centre

# kind -> geometry and defaults. geometry: "grid" straight rows; "pitch" concentric arcs with evenly spaced seats,
# each row centred; "span" concentric arcs where every row fills the whole arc (a fan: rows get wider).
KINDS = {
    "straight": {"geometry": "grid", "front": "stage",
                 "defaults": {"rows": 8, "seats_first_row": 10, "extra_per_row": 0, "arc_deg": 0, "aisles": 1,
                              "vip_rows": 0, "wheelchair": 0}},
    "curved": {"geometry": "pitch", "front": "stage",
               "defaults": {"rows": 8, "seats_first_row": 10, "extra_per_row": 1, "arc_deg": 60, "aisles": 1,
                            "vip_rows": 0, "wheelchair": 0}},
    "fan": {"geometry": "span", "front": "stage",
            "defaults": {"rows": 8, "seats_first_row": 8, "extra_per_row": 2, "arc_deg": 90, "aisles": 2,
                         "vip_rows": 0, "wheelchair": 0}},
    "amphitheatre": {"geometry": "span", "front": "stage",
                     "defaults": {"rows": 8, "seats_first_row": 12, "extra_per_row": 2, "arc_deg": 160, "aisles": 4,
                                  "vip_rows": 0, "wheelchair": 0}},
    "screening_room": {"geometry": "grid", "front": "screen",
                       "defaults": {"rows": 6, "seats_first_row": 8, "extra_per_row": 0, "arc_deg": 0, "aisles": 1,
                                    "vip_rows": 1, "wheelchair": 2}},
}
PARAM_RANGES = {"rows": (1, MAX_ROWS), "seats_first_row": (1, MAX_PER_ROW), "extra_per_row": (-5, 10),
                "arc_deg": (10, 180), "aisles": (0, 6), "vip_rows": (0, MAX_ROWS), "wheelchair": (0, 20)}
VIP_FROM = ("back", "front")


class LayoutError(ValueError):
    """A layout parameter is wrong. `key` is a `seat.*` text key, `params` its values (a `field` is a parameter name)."""

    def __init__(self, key: str, **params):
        super().__init__(key)
        self.key, self.params = key, params


def row_label(index: int) -> str:
    """Row names: A B C D E F G H J K L M N P Q R S T U V W X Y Z, then AA BB CC ... (no I and O)."""
    n = len(ROW_LETTERS)
    if index < 0 or index >= 2 * n:
        raise ValueError("row index out of range")
    return ROW_LETTERS[index] if index < n else ROW_LETTERS[index - n] * 2


def _int_param(name: str, value) -> int:
    lo, hi = PARAM_RANGES[name]
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise LayoutError("seat.v_range", field=name, lo=lo, hi=hi)
    return value


def normalize_params(kind: str, given: dict | None = None) -> dict:
    """Defaults of the kind plus the caller's values, validated. Raises LayoutError."""
    if not isinstance(kind, str) or kind not in KINDS:
        raise LayoutError("seat.v_kind", kinds=", ".join(KINDS))
    given = dict(given or {})
    vip_from = given.pop("vip_from", "back")
    unknown = sorted(set(given) - set(PARAM_RANGES))
    if unknown:
        raise LayoutError("seat.v_unknown", field=unknown[0])
    if vip_from not in VIP_FROM:
        raise LayoutError("seat.v_vip_from")
    params = dict(KINDS[kind]["defaults"])
    for name, value in given.items():
        params[name] = _int_param(name, value)
    if KINDS[kind]["geometry"] == "grid":
        params["arc_deg"] = 0  # straight rows have no arc
    params["vip_from"] = vip_from
    if params["vip_rows"] > params["rows"]:
        raise LayoutError("seat.v_vip_rows")
    sizes = _row_sizes(params)
    if params["wheelchair"] > sizes[0]:
        raise LayoutError("seat.v_wheelchair")
    if params["aisles"] + 1 > sizes[0]:
        raise LayoutError("seat.v_aisles")
    if sum(sizes) > MAX_SEATS:
        raise LayoutError("seat.v_total", n=sum(sizes), max=MAX_SEATS)
    return params


def _row_sizes(params: dict) -> list[int]:
    sizes = [params["seats_first_row"] + r * params["extra_per_row"] for r in range(params["rows"])]
    for r, n in enumerate(sizes):
        if not 1 <= n <= MAX_PER_ROW:
            raise LayoutError("seat.v_row_size", row=row_label(r), n=n, max=MAX_PER_ROW)
    return sizes


def _section_sizes(n: int, sections: int) -> list[int]:
    """Split a row of n seats into at most `sections` blocks; the odd seats go to the middle blocks."""
    s = min(sections, n)
    base, extra = divmod(n, s)
    sizes = [base] * s
    middle_first = sorted(range(s), key=lambda i: (abs(i - (s - 1) / 2), i))
    for i in middle_first[:extra]:
        sizes[i] += 1
    return sizes


def _row_positions(n: int, sections: int) -> tuple[list[float], list[int], float]:
    """Along-the-row position of each seat (seat widths from the first seat), its section (1-based), row length."""
    pos, secs, at = [], [], 0.0
    for si, size in enumerate(_section_sizes(n, sections), 1):
        for j in range(size):
            if pos:
                at += 1.0 + (AISLE_WIDTH if j == 0 else 0.0)
            pos.append(at)
            secs.append(si)
    return pos, secs, at


def generate_layout(kind: str, params: dict | None = None) -> dict:
    """Seat layout for one of KINDS, as plain data. Pure and deterministic: the same input gives the same seats.

    Returns {kind, params (all values in effect), front ('stage' | 'screen'), sections, rows (labels),
    bounds {min_x, min_y, max_x, max_y} (of the seat centres), seats: [...]}.
    Each seat: id ('E7'), row ('E'), number (1.. from the left), section (1.. from the left), type
    ('standard' | 'vip' | 'wheelchair'), x, y (seat widths; the stage or screen is at the top, y grows towards the
    back), rot (degrees, the way the seat faces on curved rows).

    Parameters: rows, seats_first_row, extra_per_row (seats each row has more than the one before), arc_deg (curved
    kinds), aisles (gaps splitting each row into aisles + 1 sections), vip_rows, vip_from ('back' or 'front'),
    wheelchair (spaces taken from the ends of the first row).
    """
    p = normalize_params(kind, params)
    spec = KINDS[kind]
    sizes = _row_sizes(p)
    sections = p["aisles"] + 1
    rows_pos = [_row_positions(n, sections) for n in sizes]
    arc = math.radians(p["arc_deg"])
    radius0 = 0.0
    if spec["geometry"] != "grid":
        # Smallest first-row radius at which no row is too long for the arc, so seats never overlap.
        radius0 = max(MIN_RADIUS, max(length / arc - r * ROW_PITCH for r, (_, _, length) in enumerate(rows_pos)))
    wheelchair_at = set()
    for k in range(p["wheelchair"]):  # alternate between the two ends of the first row
        wheelchair_at.add(k // 2 if k % 2 == 0 else sizes[0] - 1 - k // 2)
    vip_rows = (set(range(p["rows"] - p["vip_rows"], p["rows"])) if p["vip_from"] == "back"
                else set(range(p["vip_rows"])))
    seats = []
    for r, (positions, secs, length) in enumerate(rows_pos):
        label = row_label(r)
        radius = radius0 + r * ROW_PITCH
        for i, (at, sec) in enumerate(zip(positions, secs)):
            rot = 0.0
            if spec["geometry"] == "grid":
                x, y = at - length / 2, FIRST_ROW_Y + r * ROW_PITCH
            else:
                if spec["geometry"] == "pitch":
                    t = (at - length / 2) / radius
                else:  # span: the row fills the whole arc
                    t = ((at / length if length else 0.5) - 0.5) * arc
                x, y, rot = radius * math.sin(t), radius * math.cos(t), -math.degrees(t)
            if r == 0 and i in wheelchair_at:
                stype = "wheelchair"
            elif r in vip_rows:
                stype = "vip"
            else:
                stype = "standard"
            seats.append({"id": f"{label}{i + 1}", "row": label, "number": i + 1, "section": sec, "type": stype,
                          "x": round(x, 2), "y": round(y, 2), "rot": round(rot, 1)})
    xs, ys = [s["x"] for s in seats], [s["y"] for s in seats]
    return {"kind": kind, "params": p, "front": spec["front"], "sections": sections,
            "rows": [row_label(r) for r in range(p["rows"])],
            "bounds": {"min_x": min(xs), "min_y": min(ys), "max_x": max(xs), "max_y": max(ys)}, "seats": seats}


# =============================================================================== hand edits (the hall designer)
# The generator makes the regular room. A venue then changes single seats by hand: a different type, or no seat at all
# (a pillar, a camera platform). Those edits are an `overrides` object {seat id: type} sent with the layout request and kept
# with the layout, so the designer can reopen it. `generate_layout` itself is untouched: same input, same seats.
OVERRIDE_TYPES = ("standard", "vip", "wheelchair", "blocked")   # blocked = the seat is removed from the room
MAX_STAGE_LABEL = 40
_SEAT_ID = re.compile(r"^[A-Z]{1,2}[0-9]{1,3}$")


def check_overrides(overrides) -> dict:
    """The overrides as a plain {seat id: type} dict, or LayoutError. None means no edits."""
    if overrides is None:
        return {}
    if not isinstance(overrides, dict) or len(overrides) > MAX_SEATS:
        raise LayoutError("seat.v_overrides", max=MAX_SEATS)
    for sid, kind in overrides.items():
        if not isinstance(sid, str) or not _SEAT_ID.match(sid):
            raise LayoutError("seat.v_override_seat", seat=str(sid)[:12])
        if not isinstance(kind, str) or kind not in OVERRIDE_TYPES:
            raise LayoutError("seat.v_override_type", seat=sid, types=", ".join(OVERRIDE_TYPES))
    return dict(overrides)


def check_stage_label(value) -> str | None:
    """The text on the stage or screen: plain text, at most MAX_STAGE_LABEL characters (whitespace collapsed)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise LayoutError("seat.v_stage_label", max=MAX_STAGE_LABEL)
    text = " ".join(value.split())
    if len(text) > MAX_STAGE_LABEL or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise LayoutError("seat.v_stage_label", max=MAX_STAGE_LABEL)
    return text or None


def apply_overrides(layout: dict, overrides, *, keep_blocked: bool = False, lenient: bool = False) -> tuple[dict, list]:
    """A copy of `layout` with the hand edits applied, and the ids of edits that name no seat (`lenient`, else an error).

    Blocked seats are removed (the numbers of the others do not change, so a gap shows where the seat was). With
    `keep_blocked` (the designer's preview) they stay in the list with type 'blocked', and a seat whose type was changed
    carries its generated type in `base`. `overrides` of the result holds only the edits that really change something."""
    edits = check_overrides(overrides)
    ids = {s["id"]: s["type"] for s in layout["seats"]}
    unknown = [sid for sid in edits if sid not in ids]
    if unknown and not lenient:
        raise LayoutError("seat.v_override_seat", seat=unknown[0])
    seats, canonical = [], {}
    for s in layout["seats"]:
        kind = edits.get(s["id"], s["type"])
        if kind != s["type"]:
            canonical[s["id"]] = kind
        if kind == "blocked" and not keep_blocked:
            continue
        seat = dict(s)
        if kind != s["type"]:
            seat["type"] = kind
            if keep_blocked:
                seat["base"] = s["type"]
        seats.append(seat)
    live = [s for s in seats if s["type"] != "blocked"]
    if not live:
        raise LayoutError("seat.v_no_seats")
    out = dict(layout)
    out["seats"] = seats
    out["rows"] = [r for r in layout["rows"] if any(s["row"] == r for s in live)]
    xs, ys = [s["x"] for s in live], [s["y"] for s in live]
    out["bounds"] = {"min_x": min(xs), "min_y": min(ys), "max_x": max(xs), "max_y": max(ys)}
    if canonical:
        out["overrides"] = canonical
    return out, unknown


# =============================================================================== HTTP layer
PRICE_KEYS = ("vip_surcharge_bani", "wheelchair_bani")
EDIT_KEYS = ("overrides", "stage_label")
LAYOUT_KEYS = {"kind", "vip_from", *PARAM_RANGES, *PRICE_KEYS, *EDIT_KEYS}


class _SeatApiError(ApiError):
    """ApiError whose text comes from the seat.* table; a `field` parameter is a layout parameter name."""

    def text(self, lang: str) -> str:
        params = dict(self.params)
        field = params.get("field")
        if field and f"seat.f_{field}" in i18n.RO:
            params["field"] = i18n.tr(lang, f"seat.f_{field}")
        return i18n.tr(lang, self.key, **params)


# engine message -> (HTTP status, error code, text key)
_ENGINE_MESSAGES = [
    (re.compile(r"^unknown seat$"), 400, "bad_input", "seat.e_unknown"),
    (re.compile(r"^seats are required for this event$"), 400, "bad_input", "seat.e_required"),
    (re.compile(r"^this event has no seat map$"), 400, "bad_input", "seat.e_no_map"),
    (re.compile(r"^qty must equal the number of seats$"), 400, "bad_input", "seat.e_qty"),
    (re.compile(r"^seats must be a list of"), 400, "bad_input", "seat.e_list"),
    (re.compile(r"^the same seat was chosen twice$"), 400, "bad_input", "seat.e_dup"),
    (re.compile(r"^the seat layout can only be changed while"), 409, "not_active", "seat.e_draft_only"),
    (re.compile(r"^the seat layout has more seats than the venue capacity$"), 400, "bad_input", "seat.e_venue_cap"),
    (re.compile(r"^free trial events allow at most (\d+) seats$"), 400, "bad_input", "seat.e_trial"),
    (re.compile(r"^(?:the seat layout is not valid|a seat layout has|seat .+ is not valid)"), 400, "bad_input",
     "seat.e_invalid"),
    (re.compile(r"^only an unpaid order can be cancelled$"), 409, "not_active", "seat.e_cancel_paid"),
    (re.compile(r"^seat layout not found$"), 404, "not_found", "seat.nf_layout"),
]


def layout_from_body(body: dict, *, preview: bool = False) -> tuple[dict, list]:
    """The layout a request body asks for, and the ids of hand edits that name no seat (only a preview tolerates those).

    The one place where a layout request is checked, so the designer's preview and the real save have the same limits.
    Raises the seat.* _SeatApiError (400). `preview` keeps blocked seats in the list, marked 'blocked' (see apply_overrides)."""
    unknown = sorted(set(body) - LAYOUT_KEYS)
    if unknown:
        raise _SeatApiError(400, "bad_input", "seat.v_unknown", field=unknown[0])
    try:
        base = generate_layout(body.get("kind"), {k: v for k, v in body.items() if k not in ("kind", *PRICE_KEYS, *EDIT_KEYS)})
        layout, dropped = apply_overrides(base, body.get("overrides"), keep_blocked=preview, lenient=preview)
        label = check_stage_label(body.get("stage_label"))
    except LayoutError as e:
        raise _SeatApiError(400, "bad_input", e.key, **e.params) from None
    if label:
        layout["front_label"] = label
    return layout, dropped


def seat_label(lang: str, seat: dict) -> str:
    """'Row E, seat 7' in the given language."""
    return i18n.tr(lang, "seat.label", row=seat["row"], number=seat["number"])


def seat_text(lang: str, seat: dict) -> str:
    """'Row E, seat 7', with '(VIP)' or '(Wheelchair space)' for those seat types (ticket page and email)."""
    base = seat_label(lang, seat)
    if seat.get("type") in ("vip", "wheelchair"):
        return f"{base} ({i18n.tr(lang, 'seat.type_' + seat['type'])})"
    return base


def _peek_json(req) -> dict | None:
    """The request body as a dict if it is JSON, else None. Never raises: the original handler then reports it."""
    try:
        if not req.headers.get("content-type", "").lower().startswith("application/json"):
            return None
        data = json.loads(req.body().decode("utf-8"))
    except (ApiError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


class Seating:
    """The route handlers. One per App."""

    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        # Open pages poll the seat map every few seconds, and a whole cinema foyer can share one IP address.
        app.rl.setdefault("seat_map", RateLimiter(600, 60))

    # ------------------------------------------------------------------ errors
    def failure(self, req, e: EngineError, *, hide_forbidden: bool = False):
        """A Response for 'these seats are taken' (it lists them); otherwise raises the matching ApiError."""
        if e.code == "sold_out" and e.message == "seat is not available":
            seats = list(getattr(e, "seats", ()))
            text = i18n.tr(req.lang, "seat.e_taken", seats=", ".join(seats))
            return json_response({"error": "seat_taken", "message": text, "seats": seats}, 409)
        for rx, status, code, key in _ENGINE_MESSAGES:
            m = rx.search(e.message or "")
            if m:
                raise _SeatApiError(status, code, key, **({"n": m.group(1)} if m.groups() else {})) from None
        raise self.app.from_engine(e, hide_forbidden=hide_forbidden) from None

    # ------------------------------------------------------------------ payloads
    def payload(self, event_id: str) -> dict:
        m = self.engine.seat_map(event_id)
        meta = m["meta"]
        extra = {k: meta[k] for k in ("overrides", "front_label") if meta.get(k)}  # only when the venue edited by hand
        out = {"event_id": event_id, "kind": m["kind"], "seat_count": m["seat_count"], "hold_seconds": HOLD_SECONDS,
               "layout": {"front": meta.get("front", "stage"), "sections": meta.get("sections", 1),
                          "rows": meta.get("rows", []), "bounds": meta.get("bounds"), "params": meta.get("params"),
                          **extra},
               "prices": m["prices"], "counts": m["counts"], "seats": m["seats"]}
        if m.get("pricing"):   # a price card (ext_prices): every category's price per seat type, surcharges apart
            out["pricing"] = m["pricing"]
        return out

    def seating_summary(self, event_id: str) -> dict | None:
        info = self.engine.seat_layout(event_id)
        if info is None:
            return None
        out = {"seat_count": info["seat_count"], "kind": info["kind"], "prices": info["prices"],
               "seats_url": f"/api/public/events/{event_id}/seats", "quote_url": f"/api/public/events/{event_id}/quote"}
        if info.get("pricing"):
            out["pricing"] = info["pricing"]
        return out

    def public_event(self, req, event_id: str) -> dict:
        """The published event for a visitor (private events need the invite), like the built-in public routes."""
        return self.app._public_event(req, event_id, req.headers.get("x-invite-token") or req.query.get("invite"))

    def decorate(self, view: dict, order: dict) -> dict:
        """Add the seats to an order view built by App.order_view."""
        view["seats"] = order.get("seats", [])
        by_id = {t["id"]: t.get("seat") for t in order.get("tickets", [])}
        for t in view.get("tickets", []):
            if by_id.get(t["id"]):
                t["seat"] = by_id[t["id"]]
        return view

    # ------------------------------------------------------------------ venue: attach, read, remove
    def layout_post(self, req, event_id):
        app = self.app
        vid = app.venue_id(req)
        app.owned_event(vid, event_id)
        body = req.json()
        layout, _dropped = layout_from_body(body)
        try:
            ev = self.engine.set_seat_layout(event_id, layout, vip_surcharge_bani=body.get("vip_surcharge_bani", 0),
                                             wheelchair_bani=body.get("wheelchair_bani"))
            return json_response({"event": app.event_view(ev, owner=True), "layout": self.payload(event_id)})
        except EngineError as e:
            return self.failure(req, e)

    def layout_get(self, req, event_id):
        app = self.app
        app.owned_event(app.venue_id(req), event_id)
        try:
            return json_response(self.payload(event_id))
        except EngineError as e:
            return self.failure(req, e)

    def layout_delete(self, req, event_id):
        app = self.app
        app.owned_event(app.venue_id(req), event_id)
        try:
            return json_response({"event": app.event_view(self.engine.remove_seat_layout(event_id), owner=True)})
        except EngineError as e:
            return self.failure(req, e)

    def publish(self, req, event_id):
        """Same as the built-in publish; the free-trial seat limit gets a clear message. `{"paid": true}` (optional body)
        publishes as a paid event without taking a free-trial slot: the way out for a hall over the free-trial limit."""
        body = _peek_json(req) or {}
        paid = body.get("paid", False)
        if not isinstance(paid, bool):
            raise _SeatApiError(400, "bad_input", "seat.v_paid")
        try:
            if not paid:
                return self.app.api_publish(req, event_id)
            app = self.app
            app.owned_event(app.venue_id(req), event_id)
            return json_response(app.event_view(self.engine.publish_event(event_id, paid=True), owner=True))
        except EngineError as e:
            return self.failure(req, e)  # a seat message when it is one of ours, else the usual mapping

    # ------------------------------------------------------------------ public: map and quote
    def seats(self, req, event_id):
        app = self.app
        app.rl["seat_map"].check(req.ip)
        app.rl["seat_map"].add(req.ip)
        ev = self.public_event(req, event_id)
        try:
            return json_response(self.payload(ev["id"]))
        except EngineError as e:
            return self.failure(req, e)

    def quote(self, req, event_id):
        app = self.app
        app.rl["seat_map"].check(req.ip)
        app.rl["seat_map"].add(req.ip)
        ev = self.public_event(req, event_id)
        ids = [s for s in req.query.get("seats", "").split(",") if s]
        if not 1 <= len(ids) <= MAX_QTY:
            raise _SeatApiError(400, "bad_input", "seat.v_seats")
        try:
            return json_response({"event_id": ev["id"], **self.engine.seat_quote(ev["id"], ids)})
        except EngineError as e:
            return self.failure(req, e)

    # ------------------------------------------------------------------ checkout, order, cancel
    def checkout(self, req):
        """POST /api/checkout. Anything that is not a seat checkout goes to the original handler untouched."""
        app = self.app
        body = _peek_json(req)
        if body is None:
            return app.api_checkout(req)
        event_id = body.get("event_id")
        if body.get("seats") is None and not (
                isinstance(event_id, str) and ID_RE.match(event_id) and self.engine.seat_layout(event_id)):
            return app.api_checkout(req)
        return self.seat_checkout(req, body)

    def seat_checkout(self, req, b: dict):
        app = self.app
        app.rl["checkout"].check(req.ip)
        app.rl["checkout"].add(req.ip)
        event_id = app.need_id(b.get("event_id"))
        who = app.buyer_details(b)  # name, email, phone: same rules and same errors as a general-admission checkout
        seats = b.get("seats")
        if seats is None:
            raise _SeatApiError(400, "bad_input", "seat.e_required")
        if not isinstance(seats, list) or not 1 <= len(seats) <= MAX_QTY or not all(
                isinstance(s, str) and len(s) <= 8 for s in seats):
            raise _SeatApiError(400, "bad_input", "seat.e_list")
        qty = b.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, int) or not 1 <= qty <= 10:
            raise ApiError(400, "bad_input", "api.v_qty")
        if qty != len(seats):
            raise _SeatApiError(400, "bad_input", "seat.e_qty")
        idem = b.get("idempotency_key")
        if not isinstance(idem, str) or not IDEM_RE.match(idem):
            raise ApiError(400, "bad_input", "api.v_idem")
        invite = b.get("invite_token")
        if invite is not None and (not isinstance(invite, str) or len(invite) > 128):
            raise ApiError(400, "bad_input", "api.v_invite")
        app.rl["invite_fail"].check(req.ip)
        try:
            ev = self.engine.get_event(event_id, invite)  # also validates the invite token
            app.need_phone(who, ev)
            quote = self.engine.seat_quote(event_id, seats)  # unknown seats are refused before anything is held
            if quote["total_bani"] > 0 and app.provider is None:
                raise ApiError(503, "payments_unavailable", "api.no_payments")
            order = self.engine.reserve(event_id, who["email"], qty, idem, invite_token=invite, seats=seats,
                                        buyer_name=who["name"], buyer_phone=who["phone"])
        except EngineError as e:
            if e.code == "forbidden" and "too many" not in e.message:
                app.rl["invite_fail"].add(req.ip)
            return self.failure(req, e, hide_forbidden=True)
        app._remember_event(ev)
        with app._lock:
            if len(app._order_lang) > 5000:
                app._order_lang.clear()
            app._order_lang[order["id"]] = req.lang
        payment = None
        if order["status"] == "paid":
            app.save_email(order["id"], req.lang)
            order = self.engine.get_order(order["id"])
        elif order["status"] == "pending":
            if app.provider is None:
                raise ApiError(503, "payments_unavailable", "api.no_payments")
            payment = dict(app.provider.create_checkout(order))
            payment["test_mode"] = app.test_mode()
        view = app.order_view(order, payment=payment, event=app._event_summary(ev))
        return json_response(self.decorate(view, order))

    def order(self, req, order_id):
        app = self.app
        order = self.engine.get_order(order_id)
        if not order.get("seats"):
            return app.api_order(req, order_id)  # general admission: exactly the original answer
        view = app.order_view(order, event=app.event_for_order(order["event_id"]))
        return json_response(self.decorate(view, order))

    def cancel(self, req, order_id):
        app = self.app
        app.rl["seat_map"].check(req.ip)
        app.rl["seat_map"].add(req.ip)
        try:
            order = self.engine.cancel_order(order_id)
        except EngineError as e:
            return self.failure(req, e)
        return json_response(self.decorate(app.order_view(order, event=app.event_for_order(order["event_id"])), order))

    # ------------------------------------------------------------------ event page and event JSON
    def page_event(self, req, event_id):
        app = self.app
        summary = self.seating_summary(event_id)
        if summary is None:
            return app.page_event(req, event_id)
        ev = app._public_event(req, event_id, req.query.get("invite"))
        app._remember_event(ev)
        view = app.event_view(ev)
        reason = ""
        if ev["remaining"] <= 0:
            reason = "sold_out"
        elif datetime.fromisoformat(ev["starts_at"]) <= app.now():
            reason = "ended"
        return app.page(req, pages.event_page(req.lang, view, on_sale_reason=reason, test_mode=app.test_mode(),
                                              seating=summary, media=app.event_media(req, view)),
                        private=ev["visibility"] == "private")

    def public_event_json(self, req, event_id):
        app = self.app
        summary = self.seating_summary(event_id)
        if summary is None:
            return app.api_public_event(req, event_id)
        ev = self.public_event(req, event_id)
        app._remember_event(ev)
        view = app.event_view(ev)  # no per-quantity quotes: the price depends on which seats are chosen
        view["seating"] = summary
        return json_response(view)


def routes(app):
    s = Seating(app)
    i = r"([A-Za-z0-9-]{1,64})"
    return [
        ("POST", rf"/api/events/{i}/layout", s.layout_post),
        ("GET", rf"/api/events/{i}/layout", s.layout_get),
        ("DELETE", rf"/api/events/{i}/layout", s.layout_delete),
        ("POST", rf"/api/events/{i}/publish", s.publish),
        ("GET", rf"/api/public/events/{i}/seats", s.seats),
        ("GET", rf"/api/public/events/{i}/quote", s.quote),
        ("GET", rf"/api/public/events/{i}", s.public_event_json),
        ("POST", r"/api/checkout", s.checkout),
        ("GET", rf"/api/orders/{i}", s.order),
        ("POST", rf"/api/orders/{i}/cancel", s.cancel),
        ("GET", rf"/e/{i}", s.page_event),
    ]
