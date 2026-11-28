"""The prices many worked examples in these tests were written with: commission bands of 3% / 2.5% / 2% / 1.5%
(minimum 0.40 / 0.35 / 0.30 / 0.25 RON) by tickets sold in the month, and a flat fee of 50 RON per event (100 RON
above 150 seats). KronVenue charged them until 2026-11-27; since then it is 2% per ticket and no fee per event.

Tests about a mechanism (the ticket part of a bundle, seat prices, marginal monthly bands, the flat fee recorded at
publish time) pin these prices with `legacy_prices()`, so they keep testing the mechanism whatever the current prices
are. tests/test_pricing.py checks the current prices."""
from unittest import mock

from kronvenue import pricing

LEGACY_BANDS = (
    pricing.Band(300, 300, 40),
    pricing.Band(1000, 250, 35),
    pricing.Band(3000, 200, 30),
    pricing.Band(10**12, 150, 25),
)
LEGACY_FLAT_FEE_SMALL_BANI = 5_000
LEGACY_FLAT_FEE_BIG_BANI = 10_000


def legacy_prices():
    """A patch (decorator or context manager) that puts the legacy bands and flat fees in place."""
    return mock.patch.multiple(pricing, BANDS=LEGACY_BANDS, FLAT_FEE_SMALL_BANI=LEGACY_FLAT_FEE_SMALL_BANI,
                               FLAT_FEE_BIG_BANI=LEGACY_FLAT_FEE_BIG_BANI)
