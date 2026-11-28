"""Venue side of Stripe Connect (kronvenue/stripe_connect.py): the venue opens Stripe's hosted sign-up from the wizard,
and KronVenue marks its payout as linked once Stripe enables charges on its account.

    POST /api/venues/me/stripe/onboard   venue key -> {"url": Stripe sign-up link}  (creates the account on first use)
    GET  /api/venues/me/stripe           venue key -> {"connected", "charges_enabled", "payouts_enabled",
                                                       "details_submitted", "venue"}  (reads the account from Stripe)

Stripe's `account.updated` webhook does the same as the GET without the venue coming back. Both routes answer 404 when
the server has no Stripe key (the wizard then shows the IBAN field as before).
"""
from __future__ import annotations

import logging

from . import stripe_connect
from .api import ApiError, RateLimiter, json_response
from .engine import EngineError

log = logging.getLogger("kronvenue.stripe")


class StripeRoutes:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self.limit = RateLimiter(10, 600)          # Stripe calls per venue key per 10 minutes

    @property
    def provider(self):
        p = self.app.provider
        return p if isinstance(p, stripe_connect.StripeConnectProvider) else None

    def _need(self, req):
        if self.provider is None:
            raise ApiError(404, "not_found", "api.nf_route")
        vid = self.app.venue_id(req)
        self.limit.check(vid)
        self.limit.add(vid)
        return vid

    def link_if_ready(self, venue_id: str | None, account_id: str, charges_enabled: bool) -> None:
        """Mark the venue's payout as linked when Stripe lets its account take payments."""
        if not venue_id or not charges_enabled:
            return
        ref = f"stripe:{account_id}"
        try:
            venue = self.engine.get_venue(venue_id)
            if venue.get("payout_account") != ref:
                self.engine.link_payout(venue_id, ref)
        except EngineError as e:
            log.error("stripe: could not link the payout of a venue: %s", e.code)

    def onboard(self, req):
        vid = self._need(req)
        venue = self.engine.get_venue(vid)
        base = self.app.base_url
        try:
            account = self.provider.ensure_account(venue)
            url = self.provider.onboarding_link(account, return_url=f"{base}/start?stripe=return",
                                                refresh_url=f"{base}/start?stripe=refresh")
        except stripe_connect.StripeError as e:
            log.error("stripe onboarding failed: %s %s", e.status, e.code)
            raise ApiError(502, "stripe_unavailable", "api.stripe_unavailable") from None
        return json_response({"url": url})

    def status(self, req):
        vid = self._need(req)
        row = self.provider.store.account_for_venue(vid)
        out = {"connected": row is not None, "charges_enabled": False, "payouts_enabled": False,
               "details_submitted": False}
        if row is not None:
            try:
                out.update(self.provider.refresh_account(row["account_id"]))
            except stripe_connect.StripeError as e:
                log.error("stripe status failed: %s %s", e.status, e.code)
                raise ApiError(502, "stripe_unavailable", "api.stripe_unavailable") from None
            self.link_if_ready(vid, row["account_id"], out["charges_enabled"])
        out["venue"] = self.app.venue_view(self.engine.get_venue(vid))
        return json_response(out)

    def on_webhook(self, evt: dict) -> None:
        acct = evt.get("stripe_account")
        if acct:
            self.link_if_ready(acct.get("venue_id"), acct["id"], acct.get("charges_enabled") is True)


def routes(app):
    r = StripeRoutes(app)
    app.webhook_hooks.append(r.on_webhook)
    return [
        ("POST", r"/api/venues/me/stripe/onboard", r.onboard),
        ("GET", r"/api/venues/me/stripe", r.status),
    ]
