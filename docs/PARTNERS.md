# Partner APIs: tours, day trips, museum and attraction tickets (affiliate)

The Brașov guide shows experiences from travel partners on `/brasov/experiente` (and a short block on
`/brasov/evenimente`). The visitor books and pays **on the partner's site** through our tracked link; KronVenue holds
no stock and takes no money (affiliate model, see `docs/partner-requests.md` for the other models).

Code: `kronvenue/partners/` (adapters, HTTP client, cache, pages, admin), `scripts/partners_sync.py` (cron),
tests `tests/test_partners.py` (offline: fixtures modelled on the documented samples, no network).

**Nothing has been signed up for, and no partner API has ever been called from this code base.** Everything below
was read on the providers' public documentation and affiliate/terms pages on 2026-11-25. Facts marked
**NOT CONFIRMED** could not be read on an official page: check them in the partner account before relying on them.
Commission figures are the provider's own words; the binding rate is the one in your partner account.

## Summary

| Provider | What we use | Free? | Key / id in the environment | Cache rule we apply | Indexable page? |
|---|---|---|---|---|---|
| Viator | Partner API v2, Basic Access | yes, self-serve | `VIATOR_API_KEY`, `VIATOR_DESTINATION_ID` | 1 hour | **no** (see Viator 7) |
| Tiqets | Distributor API, "Essential (Affiliates)" | yes, self-serve after eligibility check | `TIQETS_API_TOKEN` | 7 days | yes |
| Ticketmaster | Discovery API v2 | yes | `TICKETMASTER_API_KEY` | 24 hours, never past the event start | yes |
| GetYourGuide | links only (API needs 100k visits / month) | yes | `GETYOURGUIDE_PARTNER_ID` | manual list, no expiry | yes |
| Civitatis | links only (API on request) | yes | `CIVITATIS_AID` | manual list, no expiry | yes |
| Booking.com, Expedia | not built | contract / approval only | - | - | - |

Every adapter is **off** while its variable is missing (the page simply has no products from it). Keys are read
from the environment only, never logged, never shown on a page. Names are listed, commented out, in `.env.example`.

## Rules the code applies to every provider

- **Facts only** in `partner_products`: title, category, short facts (free cancellation, instant confirmation,
  segment), "from" price + currency (integer minor units), duration, location, start time (events), the provider's
  product URL and the affiliate URL. No descriptions, no reviews, no review text.
- **Ratings are not shown.** No provider's terms clearly allow showing an aggregate rating without its review rules
  (Viator: provider named, all reviews, non-indexable; Tiqets: Tiqets-branded, non-indexable). The column exists;
  `rating` stays empty until a provider is confirmed.
- **No images.** No provider confirmed that hotlinking (or storing) its images is allowed for an affiliate: Tiqets
  says affiliates get no images by default; Viator's licence lets you "display" product content on your site but says
  nothing about hotlinking; Ticketmaster forbids using it as an image host. `image_url` stays empty, and the site's
  CSP (`img-src 'self' data:`) would block third-party images anyway.
- **Expiry.** Each row has `expires_at` from the provider's cache rule; an expired or hidden row is never shown and
  `/go/<id>` answers 404 for it. A product the provider stops listing expires at the next complete sync.
- **Outbound links** go through `/go/<id>`: the destination is read from the database only (never from the request),
  its host must be on the provider's allow-list (so it is not an open redirect), clicks are counted per product and
  Bucharest day (no cookie, no IP, no user agent, nothing personal), links carry `rel="sponsored noopener"`.
- **Disclosure** next to every partner link (commercial communications must be clearly identifiable: Directive
  2000/31/EC art. 6, transposed by Law 365/2002 on e-commerce; the Unfair Commercial Practices Directive; Viator
  requires `rel="sponsored"`; GetYourGuide's terms require disclosing the relationship; our reading, not legal
  advice: have a lawyer confirm the wording): *"Link de afiliere: putem primi un comision, fără cost suplimentar
  pentru tine."* / *"Affiliate link: we may earn a commission at no extra cost to you."*
- **Prices** are shown as "de la / from" with the provider's currency (no conversion) and the time we last checked;
  the final price is the one on the partner's site.
- **Articles** may list partner products as facts (title, provider, duration, our `/go/` link; never a price, which
  would go stale in an approved article), only from indexable providers, and stay drafts until an editor approves.

## Viator (Tripadvisor)

Sources: technical docs (OpenAPI 2.0, single ReDoc page) https://docs.viator.com/partner-api/technical/ [D];
https://partnerresources.viator.com/travel-commerce/technical-guide/ [TG];
https://partnerresources.viator.com/travel-commerce/levels-of-access/ [LA];
https://partnerresources.viator.com/travel-commerce/affiliate/attribution/ [AT];
https://partnerresources.viator.com/travel-commerce/affiliate/ [AF]; https://partnerresources.viator.com/ [HOME];
https://partnerresources.viator.com/content-partners/links/create-links/ [CL];
Viator Partner Program terms https://partners.viator.com/static/docs/Viator-Partner-Program-Terms-en_EN.pdf [VPP]
(version date NOT CONFIRMED). Do not use `/partner-api/affiliate/technical/`: it is the legacy v1 API.

1. **Access.** Basic Access is granted at sign-up, free [AF]. It may call `POST /products/search`,
   `POST /search/freetext`, `GET /products/{product-code}`, `GET /products/tags`, `GET /destinations`,
   `POST /attractions/search`, `GET /availability/schedules/{product-code}`, `POST /locations/bulk`,
   `POST /exchange-rates` and a few more [D, Access to endpoints]. `/products/modified-since`, `/products/bulk`,
   `/reviews/product` need Full Access (authorisation by Viator plus certification) [LA].
2. **Base URLs** [D servers]: `https://api.viator.com/partner` (production), `https://api.sandbox.viator.com/partner`
   (sandbox). Whether a Basic key works on the sandbox: NOT CONFIRMED (`VIATOR_SANDBOX=1` switches the URL).
3. **Headers** [D Authentication, API versioning, Localization]: `exp-api-key: <key>`;
   `Accept: application/json;version=2.0` (mandatory, else 400 `INVALID_HEADER_VALUE`); `Accept-Language` required,
   no Romanian among the affiliate values, so we send `en`; `Accept-Encoding: gzip` supported.
4. **Search** `POST /products/search` [D]: body `filtering.destination` (string, required), `sorting.sort`
   (`DEFAULT`, `PRICE`, `TRAVELER_RATING` with `DESCENDING` only, `ITINERARY_DURATION`, `DATE_ADDED`),
   `pagination.start` (1-based) / `count` (1 to 50), `currency` (required; no RON, we use EUR). Response
   `{products[], totalCount}`; per product `productCode`, `title`, `duration.fixedDurationInMinutes` or
   `variableDurationFromMinutes` / `variableDurationToMinutes`, `pricing.summary.fromPrice`, `pricing.currency`,
   `productUrl`, `flags[]` (`FREE_CANCELLATION`, ...), `confirmationType`, `destinations[].ref`. **Do not use search
   to ingest the catalogue** [D]: we read one page of 50 for one destination per run. There is no lat/long search.
5. **Destination id.** From `GET /destinations` (`destinationId`, `name`, `type`, `parentDestinationId`). Brașov is
   probably `23067` (from the public page viator.com/Brasov/d23067-ttd): NOT CONFIRMED by the API. Run
   `python scripts/partners_sync.py --provider viator --find-destination Brasov` once with the key and set
   `VIATOR_DESTINATION_ID`.
6. **Rate limits** [D Rate limiting]: per endpoint, per partner, rolling 10 s window, numbers not published (read
   `RateLimit-Limit` / `RateLimit-Remaining` / `RateLimit-Reset`, on every response). 429 carries `Retry-After`;
   a 429 without headers is the per-IP cap (back off from 10 s); 503 `SERVICE_UNAVAILABLE` with `Retry-After`
   (normally 60). Polling more than the guidelines "may result in your integration being shut off". Our client: at
   most 1 request per second, honours `Retry-After` and `RateLimit-Remaining: 0`.
7. **Display.** Reviews: show all, name the provider, non-indexable, review text never in the page source [TG, D
   Protecting unique content]; Basic Access gets ratings and counts only [LA]. **VPP 3.2 asks that Viator product
   information be non-indexable and displayed unaltered**: so `/brasov/experiente` carries `noindex, follow` while
   it shows a Viator product, Viator products are left out of the `/brasov/evenimente` block and of articles.
   Decision for the owner: keep it so, or get Viator's written OK for indexable listings. Names and logos of Viator
   need prior written consent [VPP 3.7]: we name the provider in plain text only, no logo (NOT CONFIRMED whether
   even that needs consent). `fromPrice` is the lowest per-person retail price, "From $99 per person" [D].
8. **Affiliate links.** "You must use the full URL [productUrl] and not modify it in any way" or no commission [D
   ProductSummary.productUrl]. Tracking parameters `pid` (account), `mcid`, `medium=api`, optional `campaign` [AT];
   add a campaign with the request parameter `campaign-value` (letters, digits, dashes) and Viator appends it
   (`VIATOR_CAMPAIGN`). We store `productUrl` exactly as received and refuse one without `pid` and `mcid`.
   `rel="sponsored"` on all affiliate links [CL]. Cookie 30 days [AT, VPP B-3.1]; the last click wins [VPP B-3.2].
9. **Caching** [TG]: product and search responses "can be cached for up to 1 hour"; destinations and tags weekly
   [D Update frequency]. We set `expires_at` = fetch + 1 hour: **run the sync for Viator every 30 to 60 minutes**
   or its products disappear from the page.
10. **Commission** [HOME]: "8% commission on every completed booking" within 30 days, paid after the experience;
    the binding rate is the one in the partner account [VPP B-3.3]. Payout monthly by bank transfer (US$50 minimum)
    or weekly by PayPal [HOME].
11. **Restrictions** [VPP]: no bidding on Viator trademarks in paid search (3.6), no domains containing "Viator",
    no misleading deals (4.1), no scraping of viator.com (3.2), no public statement about the partnership without
    consent (15). An explicit affiliate-disclosure clause: NOT CONFIRMED (laws apply, 4.1(b)).

**Owner steps:** 1) sign up as an affiliate: https://partners.viator.com/signup?mcid=66150&program=affiliate (no
cost; verify the email). 2) In the partner account: Tools, Affiliate API, "Start your development": copy the API
key into `VIATOR_API_KEY` on the server (never in a chat or a file in the repository). 3) Run
`python scripts/partners_sync.py --provider viator --find-destination Brasov` and set `VIATOR_DESTINATION_ID`.
4) Optional `VIATOR_CAMPAIGN=brasov-guide`. 5) Schedule `scripts/partners_sync.py --provider viator` every 30 to 60
minutes. 6) Decide about the no-index rule (point 7).

## Tiqets

Sources: developer docs https://developers.tiqets.dev/ [DT] (pages named below); blog
https://www.tiqets.com/partner-program/blog/tiqets-partner-api-affiliates/ [BLOG]; affiliate FAQ
https://www.tiqets.com/en/partner-program/affiliate [FAQ]; https://www.tiqets.com/partner-program/blog/affiliate/.

1. **Access.** Affiliates get the Distributor API in "Essential API access (for Affiliates)" mode: Content API
   (products), optional Availability API, Reporting API [DT getting-started/integration-types, basics/openapi/
   content-api]. New keys reach catalogue and availability only; reviews, recommendations, booking and **images
   need a separate request** [DT basics/api-keys, BLOG].
2. **Base URL and headers** [DT getting-started/performing-your-first-api-call]: `https://api.tiqets.com/v2`;
   `Authorization: Token <key>`, a `User-Agent` (your brand), `Accept: application/json`. `lang` (ISO 639-1, default
   `en`) and `currency` (ISO 4217, default `EUR`) are query parameters.
3. **Search** `GET /v2/products` [DT .../products/search-and-filter-products]: `city_id` (repeatable), `country_id`,
   `lat` + `lng` (together) with `max_distance` (km, 1 to 100, default 5), `query`, `tag_id`, `min_rating`, `page`,
   `page_size` (max 100), `sort`, `lang`, `currency`. Response `{success, pagination{total,page,page_size},
   products[]}`; per product `id` (string), `title`, `tagline`, `price`, `prediscount_price`, `currency`, `ratings`,
   `images[]` (only with image access), `venue{id,name,address}`, `geolocation{lat,lng}`, `city_name`, `duration`
   ("HH:MM:SS"), `sale_status` (`available` / `unavailable`), `product_url`, `product_checkout_url`. We search by
   `TIQETS_CITY_ID` if set, otherwise around Brașov (45.6427, 25.5887) within 50 km, which covers Bran, Râșnov and
   Sinaia (Peleș). City ids come from `GET /v2/cities` (Brașov's: NOT CONFIRMED). Single product
   `GET /v2/products/{id}` -> `{success, product}`; a 404 means remove the product from the site
   [DT basics/handling-sale-status-changes].
4. **Rate limit** [DT basics/rate-limits]: 15 requests per second over all endpoints; above that 429
   `rate_limit_exceeded`; no rate headers documented. Our client: 5 per second.
5. **Caching** [DT basics/caching]: cache locally; refresh the product list weekly (products without dynamic
   pricing), images at least every 14 days, availability several times a day. We set `expires_at` = fetch + 7 days
   and run daily.
6. **Affiliate links** [DT product fields; DT integration-guides/...pass-pre-selected-fields;
   ...track-affiliate-sales-live-using-the-reporting-api]: `product_url` already carries `?partner=<your name>`;
   tracking parameters `tq_campaign` and `tq_click_id`. We keep `product_url` and add `tq_campaign` when
   `TIQETS_CAMPAIGN` is set; a URL without `partner=` is refused. Cookie 30 days [blog/affiliate].
7. **Display.** Image `credits` must be shown with an image (we show none). Reviews (if enabled) must be branded
   with the Tiqets logo and not indexed [DT basics/terms-of-service 2.3.13]. `marketing_restrictions_detailed`
   restrict paid ads and Google Things To Do, "strictly enforced" [DT how-to-comply-with-marketing-restrictions]: we
   run no ads; do not advertise Tiqets products without reading them. A "from" price or naming Tiqets as a must:
   NOT CONFIRMED.
8. **Commission** [FAQ]: "Gross Transaction Margin Share model": a share of the gross margin, no percentage published
   (the 5-8% seen on Awin / Travelpayouts listings is NOT CONFIRMED by Tiqets). Invoice at the start of each month,
   paid within 30 days.
9. **Disclosure / restrictions**: no affiliate terms on the public site; the binding agreement is probably in the
   Affiliate Portal (login): NOT CONFIRMED. A ban on brand bidding appears only on third-party listings.

**Owner steps:** 1) apply at https://www.tiqets.com/partner-program/sign-up-form/ (eligibility check). 2) In the
Affiliate Portal: Tools, API Access (https://www.tiqets.com/affiliate/tools/api-tokens/), "Create a token" (shown
once; optionally pick a sitebrand) and put it in `TIQETS_API_TOKEN`. 3) Optional: `TIQETS_CITY_ID` (Brașov's id
from `GET /v2/cities?country_id=...`), `TIQETS_CAMPAIGN=brasov-guide`. 4) To show images later: ask Tiqets for
image access AND written confirmation that displaying their image URLs is allowed, then change
`Tiqets.images_allowed` and the CSP. 5) Schedule the sync daily.

## Ticketmaster Discovery API v2

Sources: https://developer.ticketmaster.com/products-and-docs/apis/discovery-api/v2/ [DOC];
https://developer.ticketmaster.com/products-and-docs/apis/getting-started/ [GS];
https://developer.ticketmaster.com/support/faq/ [FAQ]; https://developer.ticketmaster.com/support/terms-of-use/
[TOU, updated 27 June 2023].

1. **Key.** Free: register at https://developer-account.ticketmaster.com/user/register; the default application's
   "Consumer Key" is the API key [GS]. Root `https://app.ticketmaster.com/discovery/v2/`, key in the query parameter
   `apikey` [DOC Authentication].
2. **Search** `GET /discovery/v2/events.json` [DOC Event Search]: `countryCode`, `city`, `geoPoint` (geohash;
   `latlong` is deprecated), `radius`, `unit` (`miles` | `km`), `classificationName`, `startDateTime`, `size`
   (default 20), `page` (from 0), `sort` (`date,asc` ...), `locale` (`*` = all). Deep paging only to the 1000th
   item (`size * page < 1000`). Response `_embedded.events[]` (absent when there are none): `id`, `name`, `url`,
   `dates.start.localDate` / `localTime` / `dateTime`, `dates.status.code` (`onsale`, `offsale`, `canceled`,
   `postponed`, `rescheduled`), `classifications[].segment.name`, `priceRanges[]{type,currency,min,max}`,
   `_embedded.venues[]{name, city.name, country.countryCode, location.latitude/longitude as strings}`;
   `page{size,totalElements,totalPages,number}`. Details: `GET /discovery/v2/events/{id}.json`.
3. **Rate limits**: 5000 calls a day; 5 per second [DOC, GS] but "2 requests per second" [FAQ]: we use 2. 429
   `policies.ratelimit.QuotaViolation`; headers `Rate-Limit`, `Rate-Limit-Available`, `Rate-Limit-Over`,
   `Rate-Limit-Reset` (epoch milliseconds) [GS].
4. **Romania.** `RO` is a valid `countryCode` (docs' country list), but Romania is not among the Discovery Feed
   countries nor the affiliate markets; expect few or no Brașov events (inference, NOT CONFIRMED). The adapter is
   cheap to keep on: one call a day.
5. **Terms** [TOU]: do not cache Event Content "other than for reasonable periods" (we use 24 hours and never past
   the start), do not use Ticketmaster as an image host, remove content within 24 hours on request, keep a privacy
   policy. The branding guide (design.ticketmaster.com) rules: NOT CONFIRMED; we name "Ticketmaster" in text, no logo.
6. **Affiliate / commission.** The API's `url` is a plain ticketmaster URL; the affiliate programme runs on Impact
   (sign-up https://developer.ticketmaster.com/partners/distribution-partners/affiliate-sign-up); once the Impact
   publisher id is linked in the developer profile, tracking "will be automatically applied" [FAQ]. **Romania is
   not in the affiliate market list**, no rate is published, and no commission is paid on presales or within 24 h
   of an onsale [FAQ]. So: likely no commission for us; the links still carry the disclosure (conservative).

**Owner steps:** 1) register (link above), copy the Consumer Key into `TICKETMASTER_API_KEY`. 2) Optional, only if
Impact accepts a Romanian publisher: join the affiliate programme and link the publisher id. 3) Schedule the sync
daily.

## GetYourGuide (links only)

Sources: https://partner.getyourguide.support/hc/en-us/articles/13981115676061-Deep-links-101;
...-13981115983133-How-does-the-cookie-ID-tracking-work; ...-14585977727645-Payment-101...;
...-13981133907613-API-integration-and-requirements; terms https://www.getyourguide.com/c/partner-terms-and-conditions.
The help centre and terms pages refused our reader; the facts come from the official pages' search snippets:
treat them as NOT CONFIRMED until you read them in the partner account.

- **Deep links without API approval: yes.** Copy any product URL and append `partner_id=<your id>` (Deep links
  101); builder links add it automatically. Other parameters (`cmp=`, `utm_medium=online_publisher`) appear only in
  third-party examples: NOT CONFIRMED, not added.
- Cookie 31 days, first-party, no app tracking. Commission: "base commission of 8%", earned once the activity
  takes place.
- API: needs at least 100,000 monthly visits (or 50,000 app downloads) and your own technical team: not for us yet.
  (The partner API spec on GitHub: header `X-ACCESS-TOKEN`, 130 calls / minute.)
- Disclosure: "Partner must disclose their relationship with GetYourGuide as required by applicable laws".
- Content / image rules ("GYG Platform Content"): NOT CONFIRMED, so we show the owner's own short title only.

How it works here: the owner pastes a product URL on `/admin/partners` with a short title of their own (no copying
of GetYourGuide's texts), a category and, optionally, the "from" price they saw, the duration and the place. The
code keeps only `https://` URLs on a GetYourGuide host, drops the query and fragment, and adds `partner_id`.
**Owner steps:** 1) join at https://partner.getyourguide.com/ 2) copy the partner id into
`GETYOURGUIDE_PARTNER_ID`. 3) Add products on `/admin/partners`; re-check prices now and then (they do not expire).

## Civitatis (links only)

Sources: https://www.civitatis.com/en/affiliates/ (FAQ "How does it work");
https://www.civitatis.com/en/affiliates/affiliate-program-general-conditions/ (updated January 2024);
https://www.civitatis.com/en/affiliates/landing-frequently-asked-questions.

- Link format: append `?aid=<your id>` to any Civitatis URL, e.g. `https://www.civitatis.com/en/new-york/
  new-york-contrasts-tour/?aid=10000`. `cmp=`: NOT CONFIRMED, not added.
- Commission (General conditions 4.1): 8% under EUR 1,000 monthly sales, 9% from EUR 1,000 to 5,000, 10% above;
  free tours EUR 1 per person over 12; vouchers nothing; payout from EUR 50. Cookie 30 days.
- Eligibility: a working travel website (not social networks only). API: "write to us". Materials without changing
  design, colour or size (3.2(iv)); no brand-keyword bidding (3.2(xi)); stop using content and images after
  termination (5). Disclosure: not addressed: NOT CONFIRMED (the law applies).

**Owner steps:** 1) apply at https://www.civitatis.com/en/affiliates/ 2) put the affiliate id in `CIVITATIS_AID`.
3) Add products on `/admin/partners`.

## Booking.com and Expedia: approval only, not built

- Booking.com Demand API (attractions included): only for a registered "Managed Affiliate Partner" with Partner
  Centre access given by an account manager after a signed contract
  (https://developers.booking.com/demand/docs/getting-started/prerequisites); attractions are "recommended for
  existing Demand API Affiliate Partners" (https://developers.booking.com/demand/docs/attractions/about-attractions).
- Expedia Rapid Activities: "early access preview initiative for selected partners only"
  (https://developers.expediagroup.com/rapid/activities); Rapid applications reviewed case by case; XAP: "we have
  paused all new API applications" (https://developers.expediagroup.com/xap-apis/api/start-guide/getting-started).

## Running it

| Variable | Use |
|---|---|
| `VIATOR_API_KEY`, `VIATOR_DESTINATION_ID`, `VIATOR_CAMPAIGN`, `VIATOR_SANDBOX` | Viator (key, Brașov's destination id, optional campaign, `1` = sandbox URL) |
| `TIQETS_API_TOKEN`, `TIQETS_CITY_ID`, `TIQETS_CAMPAIGN` | Tiqets (token; optional city id, else 50 km around Brașov; optional `tq_campaign`) |
| `TICKETMASTER_API_KEY` | Ticketmaster Discovery |
| `GETYOURGUIDE_PARTNER_ID`, `CIVITATIS_AID` | link builders |
| `KRONVENUE_PARTNERS_LOCK` | lock file of the sync (default `kronvenue-partners.lock` next to the database) |

```text
python scripts/partners_sync.py --list                       providers, on / off, cache rule
python scripts/partners_sync.py                              every enabled provider once
python scripts/partners_sync.py --provider viator            one (repeat --provider for more)
python scripts/partners_sync.py --dry-run                    call the APIs, print, write nothing
python scripts/partners_sync.py --provider viator --find-destination Brasov
```

Exit codes: 0 ok (a provider without its key is reported as `disabled`), 1 a provider failed, 2 bad arguments,
3 another run holds the lock. **Nothing is scheduled** until you switch it on: on a server installed with the kit
(`docs/DEPLOY.md`, step 11) that is `systemctl enable --now kronvenue-partners-viator.timer kronvenue-partners-daily.timer`.
Without the kit, suggested cron (the same environment file as the crawler, see `docs/DIRECTORY.md`):

```cron
# Viator's results may be cached for 1 hour: refresh at :05 and :35
5,35 * * * *  cd /srv/kronvenue && set -a && . /etc/kronvenue/env && set +a && /usr/bin/python3 scripts/partners_sync.py --provider viator >> /var/log/kronvenue/partners.log 2>&1
# Tiqets (weekly rule, daily run), Ticketmaster, and the link builders
20 5 * * *    cd /srv/kronvenue && set -a && . /etc/kronvenue/env && set +a && /usr/bin/python3 scripts/partners_sync.py --provider tiqets --provider ticketmaster --provider getyourguide --provider civitatis >> /var/log/kronvenue/partners.log 2>&1
```

The HTTP client (`kronvenue/partners/http.py`): https only, no redirects followed, 20 s timeouts, at most 3 retries
on 429 / 5xx / network errors with exponential backoff that honours `Retry-After` (and Viator's / Ticketmaster's
reset headers), never waits more than 120 s, a per-provider request rate, a 4 MiB response cap (also after gzip),
JSON checked before use, and no key in any log line or error message.

## Admin

`/admin/partners` (the same sign-in as `/admin/articles`: a `kva_` admin token with the scope `content:write`, see
`docs/ADMIN-API.md`): provider status, every cached product (hide / show; a hidden product stays hidden across
syncs), the form to paste a GetYourGuide or Civitatis URL, and clicks per product and day (last 30 days).

## Known gaps

- Viator's no-index clause (VPP 3.2) keeps `/brasov/experiente` out of search while Viator products are on it.
- No ratings and no images until a provider confirms in writing that we may show them.
- Prices are in the provider's currency (EUR); Viator and Tiqets offer no RON.
- Titles come in English from Viator and Tiqets (no Romanian in Viator's affiliate languages; Tiqets `lang=ro`
  NOT CONFIRMED), so the Romanian page shows English product titles.
- No PostgreSQL migration for `partner_products` / `partner_clicks` yet. Click counts are not filtered for bots.
- Revenue reporting is in each partner's dashboard; we only count clicks.
