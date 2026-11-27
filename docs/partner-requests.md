# Partner requests: ticket sellers and travel-experience APIs

Drafts only. Nothing here has been sent. Fill in the [bracketed] parts, then send each message through the
company's official contact or partner form on its own website. Contacts marked "found in search" were seen only in
search results: check them on the company's website before using them.

## Part 1. Romanian ticket sellers

What we want from each: a written answer on whether they offer an API or distribution programme so that KronVenue
can (a) list their events (with a link to buy from them), or (b) sell their tickets as an authorised reseller, and
on what terms (commission, settlement, refunds, data protection, contract).

### 1. iaBilet

They appear to have an API for organisers ("iaBilet API 1.2"), with keys and permissions. It is not confirmed to be
an official page, and it looks like it covers an organiser's own data, not a public catalogue.

> **Subiect:** Parteneriat de distribuție / acces API pentru evenimente din Brașov
>
> Bună ziua,
>
> Suntem [NUME FIRMĂ], [CUI], și dezvoltăm KronVenue, o platformă de bilete și un ghid de evenimente pentru Brașov
> (localuri mici, teatre, cluburi, concerte).
>
> Am dori să colaborăm în una din formele de mai jos și vă rugăm să ne spuneți ce este posibil:
> 1. Afișarea evenimentelor de pe iaBilet din Brașov în ghidul nostru, cu link de cumpărare către iaBilet
>    (program de afiliere sau feed de evenimente).
> 2. Vânzarea biletelor ca revânzător autorizat, prin API, cu decontare către iaBilet.
>
> Vă rugăm să ne spuneți:
> - dacă aveți un API sau un feed public pentru parteneri și unde găsim documentația;
> - condițiile comerciale (comision, decontare, rambursări, anulări);
> - cerințele contractuale și de protecție a datelor (GDPR, rolurile de operator / persoană împuternicită);
> - dacă un organizator care vinde prin iaBilet ne poate da acces la propriile evenimente prin cheia lui API.
>
> Vă mulțumim,
> [NUME], [FUNCȚIE], [TELEFON], [EMAIL]

### 2. Piletilevi group (bilet.ro, Entertix, Myticket)

Opera Brașov sells online through bilet.ro. No public API documentation was found. The group is based in Estonia,
so an English version is included. Contact found in search: info@piletilevi.ee (verify first).

> **Subiect:** Cerere parteneriat de distribuție bilete (Brașov) – bilet.ro / Entertix / Myticket
>
> Bună ziua,
>
> Suntem [NUME FIRMĂ], [CUI], și dezvoltăm KronVenue, o platformă de bilete și un ghid de evenimente pentru Brașov.
> Multe evenimente din oraș, inclusiv cele ale Operei Brașov, se vând prin platformele dumneavoastră.
>
> Am dori să aflăm dacă oferiți un program de distribuție, de afiliere sau un API pentru parteneri, prin care să
> putem afișa evenimentele dumneavoastră din Brașov (cu link de cumpărare către dumneavoastră) sau să vindem bilete
> ca revânzător autorizat.
>
> Vă rugăm să ne transmiteți condițiile (comision, decontare, rambursări), documentația tehnică și pașii pentru
> un contract de parteneriat.
>
> Vă mulțumim,
> [NUME], [FUNCȚIE], [TELEFON], [EMAIL]

> **Subject:** Distribution partnership request (Brașov, Romania) – bilet.ro / Entertix / Myticket
>
> Hello,
>
> We are [COMPANY NAME], a Romanian company building KronVenue, a ticketing platform and events guide for Brașov.
> Many events in the city, including Opera Brașov, sell through your platforms. Do you offer a distribution,
> affiliate or reseller programme, or a partner API, that would let us list your Brașov events with a link to buy
> from you, or sell tickets as an authorised reseller? Please share the commercial terms (commission, settlement,
> refunds), the technical documentation and the steps to sign a partnership.
>
> Kind regards,
> [NAME], [ROLE], [PHONE], [EMAIL]

### 3. Eventim.ro (EVENTIM.RO SRL)

Eventim offers partner and affiliate routes elsewhere (affiliate programme through AWIN in Germany; API keys come
through the partner contact). Nothing Romania-specific was found.

> **Subiect:** Program de parteneri / afiliere și API – Eventim.ro, evenimente din Brașov
>
> Bună ziua,
>
> Suntem [NUME FIRMĂ], [CUI], și dezvoltăm KronVenue, o platformă de bilete și un ghid de evenimente pentru Brașov.
>
> Am văzut că EVENTIM are în alte țări un program de afiliere și un API pentru parteneri. Vă rugăm să ne spuneți
> dacă Eventim.ro oferă:
> 1. un program de afiliere (link-uri către evenimentele dumneavoastră, cu comision);
> 2. acces API pentru listarea sau vânzarea biletelor ca partener autorizat;
>
> și în ce condiții (comision, decontare, rambursări, contract, protecția datelor).
>
> Vă mulțumim,
> [NUME], [FUNCȚIE], [TELEFON], [EMAIL]

## Part 2. Travel and experience APIs (tours, day trips, museums)

Two models. **Affiliate:** the customer books on the provider's site through your tracked link; you earn a
commission and hold no stock. **Merchant/reseller:** you sell and take payment yourself through their API; needs
approval or contract, and raises tax and possibly travel-agency licensing questions in Romania (ask an accountant
and a lawyer). Commission figures come from search snippets and third-party listings and must be confirmed.

| Provider | What exists | Access | Reported commission |
|---|---|---|---|
| **Viator** (Tripadvisor) | Partner API; affiliate links | Basic access with no approval; full and booking access need approval and certification | about 8% (affiliate) |
| **GetYourGuide** | Partner API spec on GitHub; affiliate programme | Partner approval | 5–10%, sources disagree |
| **Tiqets** (museums, attractions; lists Bran Castle) | Partner API now open to affiliates; Distributor API | Affiliate portal token; API programme for larger partners | about 8%, varies |
| **Expedia Group** | Activity Listings and Details APIs (booking by deeplink to Expedia); Rapid Activities API | Rapid Activities is early access / beta via an account manager | not found |
| **Klook** | Affiliate programme with API among its tools | Official API docs not found; partner contact | about 2–6.5%, unverified |
| **Musement (TUI)** | Partner API v3.4, OAuth2, sandbox | Contract first; request via api-distribution@tui.com (found in search) | not found |
| **Civitatis** | Affiliate links, widgets; API on request | Write to them for API access | up to 10%, 30-day cookie |
| **Booking.com Attractions** | Demand API, attractions endpoints (beta) | Limited to pilot affiliate partners; booking redirects to Booking.com | not found |
| **Headout** | Lists Bran Castle tickets | Affiliate programme not checked | not found |

**For Brașov specifically:** Bran Castle tickets and tours were found on Tiqets, Headout, Booking.com Attractions
and Expedia. Brașov museum tickets were not found on any of these in this search.

**Suggested order:** sign up as an affiliate with Viator and Tiqets first (self-serve, no stock, no fiscal risk),
add GetYourGuide and Civitatis, and ask Expedia, Musement and Booking.com only once there is traffic to show.

## Sources

- iaBilet API page: https://ib-api-doc.pages.dev
- Piletilevi organiser portal: https://korraldaja.piletilevi.ee/en
- Opera Brașov tickets via bilet.ro: https://zilesinopti.ro/2026/02/13/opera-brasov-programul-lunii-martie/
- Eventim partner page (DE): https://www.eventim.de/campaign/en/eventim-partner
- Viator affiliate: https://partnerresources.viator.com/travel-commerce/affiliate/
- GetYourGuide partners FAQ: https://getyourguide.supply/connectivity/partners-faqs
- Tiqets partner API: https://www.tiqets.com/partner-program/blog/tiqets-partner-api-affiliates/
- Expedia Activity Listings API: https://developers.expediagroup.com/xap/products/xap/activity/shopping/listings-api
- Expedia Rapid Activities: https://developers.expediagroup.com/rapid/activities
- Klook affiliate (third-party listing): https://travelpayouts.com/en/offers/klook-affiliate-program
- Musement partner API: https://partner-api.musement.com/reference
- Civitatis affiliates: https://www.civitatis.com/en/affiliates
- Booking.com attractions API: https://developers.booking.com/demand/docs/attractions/about-attractions
- Bran Castle on Tiqets: https://www.tiqets.com/en/bran-castle-tickets-l146578/
