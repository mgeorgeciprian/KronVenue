"""Every money rule of KronVenue in one place.

All amounts are integer bani (1 RON = 100 bani). No floats touch money.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

# --- Free trial -------------------------------------------------------------
FREE_EVENTS = 2
FREE_EVENT_MAX_TICKETS = 100

# --- Flat fee per published event after the trial ---------------------------
# EUR 10 for a small event, EUR 20 for a big one, converted at 5 RON per EUR.
# "Big" means the event sells more than BIG_EVENT_MIN_CAPACITY tickets.
# Both numbers are product decisions: change them here and the tests show the effect.
EUR_TO_BANI = 500
FLAT_FEE_SMALL_BANI = 10 * EUR_TO_BANI  # 5,000 bani = 50 RON
FLAT_FEE_BIG_BANI = 20 * EUR_TO_BANI    # 10,000 bani = 100 RON
BIG_EVENT_MIN_CAPACITY = 150

# --- Buyer processing fee ---------------------------------------------------
# 2% of the ticket subtotal plus 1.20 RON per order. The fixed part is per order,
# so a 4-ticket order costs less per ticket than 4 single orders.
BUYER_FEE_BPS = 200
BUYER_FEE_FIXED_BANI = 120


@dataclass(frozen=True)
class Band:
    up_to: int      # last ticket number of the month this band covers
    bps: int        # commission in basis points (300 = 3.00%)
    min_bani: int   # minimum commission per ticket


# Commission bands by the venue's tickets sold in one calendar month.
# Each band applies only to the tickets inside it, so there are no cliffs.
BANDS = (
    Band(300, 300, 40),
    Band(1000, 250, 35),
    Band(3000, 200, 30),
    Band(10**12, 150, 25),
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


def flat_fee(event_capacity: int) -> int:
    """Flat fee charged when an event is published after the free trial."""
    return FLAT_FEE_BIG_BANI if event_capacity > BIG_EVENT_MIN_CAPACITY else FLAT_FEE_SMALL_BANI


def month_statement(tickets: int, event_capacities: Iterable[int], price_bani: int) -> tuple[int, int]:
    """A venue's bill for one month as (flat fees, commission). Trial events excluded by the caller."""
    flat = sum(flat_fee(c) for c in event_capacities)
    return flat, commission(0, tickets, price_bani)
