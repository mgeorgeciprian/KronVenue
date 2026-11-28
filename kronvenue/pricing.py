"""Every money rule of KronVenue in one place.

All amounts are integer bani (1 RON = 100 bani). No floats touch money.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

# --- Free trial -------------------------------------------------------------
# The first FREE_EVENTS paid events of a venue carry no commission and no flat fee, capped at FREE_EVENT_MAX_TICKETS.
# A free-entry event (ticket price 0) costs nothing at all, so it never takes a trial slot and is never capped
# (decided 2026-11-27).
FREE_EVENTS = 2
FREE_EVENT_MAX_TICKETS = 100


def is_free_entry(price_bani: int) -> bool:
    """True for an event whose ticket price is 0: no fee, no commission, no trial slot, no trial cap."""
    return price_bani == 0

# --- Flat fee per published event after the trial ---------------------------
# None since 2026-11-27: after the trial a venue pays only the commission (the closest competitor charges no
# fixed fee either). The mechanism stays: set a small and a big fee here (in bani; "big" = capacity above
# BIG_EVENT_MIN_CAPACITY) and the engine, the dashboard, the home page and the API docs pick them up.
EUR_TO_BANI = 500
FLAT_FEE_SMALL_BANI = 0
FLAT_FEE_BIG_BANI = 0
BIG_EVENT_MIN_CAPACITY = 150


def has_flat_fee() -> bool:
    """True when published events pay a flat fee after the trial (the texts then show it)."""
    return FLAT_FEE_SMALL_BANI > 0 or FLAT_FEE_BIG_BANI > 0

# --- Buyer processing fee ---------------------------------------------------
# 2% of the ticket subtotal plus 1.20 RON per order. The fixed part is per order,
# so a 4-ticket order costs less per ticket than 4 single orders.
BUYER_FEE_BPS = 200
BUYER_FEE_FIXED_BANI = 120

# --- White-label Brand plan (venue colours, logo, custom domain) ---------------
# The only place the price lives. Shown in the site settings (/site) as "per month, plus VAT if applicable" (the
# platform's VAT status is not decided). Billing is not built: an operator turns the plan on with scripts/admin.py.
BRAND_PLAN_MONTHLY_BANI = 100 * 100   # 100 RON per month


@dataclass(frozen=True)
class Band:
    up_to: int      # last ticket number of the month this band covers
    bps: int        # commission in basis points (300 = 3.00%)
    min_bani: int   # minimum commission per ticket


# Commission bands by the venue's tickets sold in one calendar month.
# Each band applies only to the tickets inside it, so there are no cliffs.
# Since 2026-11-27 there is one band: 2% of every paid ticket, at least 0.30 RON, never more than the ticket price.
# More bands (a volume discount) can be added here; the texts switch to the band table on their own.
BANDS = (
    Band(10**12, 200, 30),
)


def _band_for(ticket_number: int) -> Band:
    for band in BANDS:
        if ticket_number <= band.up_to:
            return band
    return BANDS[-1]


def _round_div(n: int, d: int) -> int:
    """Integer division rounding half up (inputs are non-negative)."""
    return (n + d // 2) // d


def commission(sold_this_month: int, qty: int, price_bani: int) -> int:
    """Commission the venue owes for `qty` tickets at `price_bani` each.

    `sold_this_month` is how many paid tickets the venue already sold in the calendar
    month. Free tickets carry no commission and it never exceeds the ticket price.
    """
    if price_bani <= 0 or qty <= 0:
        return 0
    total = 0
    for i in range(1, qty + 1):
        band = _band_for(sold_this_month + i)
        c = max(_round_div(price_bani * band.bps, 10_000), band.min_bani)
        total += min(c, price_bani)
    return total


@dataclass(frozen=True)
class Quote:
    subtotal: int   # tickets at face value, goes to the venue
    buyer_fee: int  # processing fee, kept by the platform
    total: int


def quote_order(price_bani: int, qty: int) -> Quote:
    subtotal = price_bani * qty
    fee = 0
    if subtotal > 0:
        fee = _round_div(subtotal * BUYER_FEE_BPS, 10_000) + BUYER_FEE_FIXED_BANI
    return Quote(subtotal, fee, subtotal + fee)


def quote_subtotal(subtotal: int) -> Quote:
    """Quote for an order whose tickets have different prices (reserved seating): the subtotal is the sum of the
    seat prices. Same fee formula as `quote_order`; for a uniform price, `quote_subtotal(price * qty)` equals
    `quote_order(price, qty)` (tests/test_seating.py proves it)."""
    fee = 0
    if subtotal > 0:
        fee = _round_div(subtotal * BUYER_FEE_BPS, 10_000) + BUYER_FEE_FIXED_BANI
    return Quote(subtotal, fee, subtotal + fee)


def commission_for_prices(sold_this_month: int, prices: Iterable[int]) -> int:
    """Commission for an order whose tickets have different prices, in the order given.

    Same bands, minimums and cap as `commission`: ticket number `sold_this_month + i` falls in its band and a
    ticket never pays more than its own price. Every ticket in the order takes one place in the monthly count,
    a free ticket just owes nothing. For a uniform price this equals `commission(sold, len(prices), price)`.
    """
    total = 0
    for i, price in enumerate(prices, 1):
        if price <= 0:
            continue
        band = _band_for(sold_this_month + i)
        c = max(_round_div(price * band.bps, 10_000), band.min_bani)
        total += min(c, price)
    return total


FAMILY_MIN_SIZE = 1
FAMILY_MAX_SIZE = 10    # a family or group pack is at most one order's worth of tickets


def family_prices(sizes: Iterable[int], base_size: int, base_price: int, per_extra_person: int) -> list[tuple[int, int]]:
    """The price table of a family or group pack from 'base price + price per extra person': `base_price` bani for
    `base_size` people, plus `per_extra_person` bani for every person above `base_size` (and minus it for every person below).
    `sizes` are the pack sizes on offer (distinct, 1 to 10); the result is [(size, price_bani)] in size order. Integer bani
    only. A price that would be below zero is an error, not a silent zero. The venue may still change any row by hand."""
    out = sorted(set(sizes))
    for n in (*out, base_size):
        if isinstance(n, bool) or not isinstance(n, int) or not FAMILY_MIN_SIZE <= n <= FAMILY_MAX_SIZE:
            raise ValueError(f"a pack size must be a whole number from {FAMILY_MIN_SIZE} to {FAMILY_MAX_SIZE}")
    for v in (base_price, per_extra_person):
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("prices are whole bani")
    if base_price < 0 or not out:
        raise ValueError("the base price cannot be negative and at least one size is needed")
    table = [(n, base_price + (n - base_size) * per_extra_person) for n in out]
    if any(price < 0 for _, price in table):
        raise ValueError("a size would cost less than nothing: lower the extra-person price or raise the base price")
    return table


def flat_fee(event_capacity: int) -> int:
    """Flat fee charged when an event is published after the free trial."""
    return FLAT_FEE_BIG_BANI if event_capacity > BIG_EVENT_MIN_CAPACITY else FLAT_FEE_SMALL_BANI


def month_statement(tickets: int, event_capacities: Iterable[int], price_bani: int) -> tuple[int, int]:
    """A venue's bill for one month as (flat fees, commission). Trial events excluded by the caller."""
    flat = sum(flat_fee(c) for c in event_capacities)
    return flat, commission(0, tickets, price_bani)
