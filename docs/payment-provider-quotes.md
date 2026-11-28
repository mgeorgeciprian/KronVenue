# Payment provider quotes: Netopia, PayU Romania, euplatesc.ro (and Stripe as the baseline)

Goal: pick the provider that is cheapest **and** lets KronVenue pay each venue directly while keeping its own fee.
Send the message below through each provider's official contact or sales form (found on their own websites).
Fill in the bracketed parts first. Nothing in this file has been sent.

## Why these four answers matter more than the rate

1. Can venues be paid **directly** (sub-merchants / split payments), with KronVenue's fee split off at payment time?
   Without this, KronVenue would hold venue money and may need a payment-institution licence.
2. The fee on a **30 RON** ticket, including any fixed fee per transaction.
3. **When** the venue is paid after an event, and whether there is a reserve.
4. Who pays **chargebacks** and the dispute fee.

## Message (Romanian) — copy, fill in, send

Subiect: Cerere ofertă procesare plăți pentru platformă de bilete (split payments)

Bună ziua,

Suntem [NUME FIRMĂ], [CUI], și construim KronVenue, o platformă de bilete pentru localuri mici din România (baruri, cluburi, teatre mici), cu lansare în Brașov. Dorim să oferim plata cu cardul online și avem nevoie de o ofertă comercială.

Modelul nostru: cumpărătorul plătește biletul și o taxă de procesare; banii biletului trebuie să ajungă direct la localul organizator, iar platforma își reține un comision. Biletele costă în medie 30 RON; estimăm [NUMĂR] tranzacții pe lună în primele 6 luni.

Vă rugăm să ne răspundeți la:
1. Puteți onboarda localurile ca sub-comercianți (cu verificare KYC la voi) și le puteți deconta direct, cu o parte reținută pentru platformă (split payment / marketplace)? Ce contract și ce licențe presupune asta pentru noi?
2. Comisionul pentru carduri Visa/Mastercard emise în România, în UE și în afara UE; există taxă fixă pe tranzacție? Cât costă o tranzacție de 30 RON?
3. Taxe de setare, lunare, minime lunare, taxe de rambursare și de tranzacție eșuată.
4. În cât timp primesc localurile banii după plată sau după eveniment? Există rezervă (rolling reserve) pentru comercianți noi?
5. Cine suportă chargeback-urile și ce taxă se aplică disputelor?
6. 3D Secure, Apple Pay/Google Pay, plată în RON și EUR.
7. Integrare: API REST, mediu de test (sandbox), webhook-uri semnate, documentație.
8. Termenul de activare și documentele necesare.

Vă mulțumim,
[NUME], [FUNCȚIE], [TELEFON], [EMAIL]

## Short English version (for PayU international contacts or any English form)

We are building a ticketing platform for small venues in Romania. We need card acceptance with split payments: the buyer pays the ticket price plus a processing fee, the ticket money goes directly to the venue (a sub-merchant onboarded with KYC), and the platform keeps a fee. Average ticket is 30 RON; we expect [N] transactions a month. Please quote: (1) sub-merchant / split-payment support and the contract and licensing it requires, (2) rates per card type and any fixed fee, with the cost of a 30 RON transaction, (3) setup, monthly and refund fees, (4) payout timing and reserves, (5) chargeback liability and fees, (6) 3DS and wallets, (7) API, sandbox and signed webhooks, (8) activation time.

## Scorecard

Filled from the providers' public pages on 2026-11-27 (sources below). Nothing has been sent yet: replace each cell
with the provider's written answer when it arrives. "?" = not published.

| | Netopia | PayU Romania | euplatesc.ro | Stripe (baseline) |
|---|---|---|---|---|
| Venues paid directly, platform fee split off | Advertised: "Marketplace: tranzacții divizate în timp real"; terms, fees and licence model not published | A "Marketplace" service is listed; no terms published | **No.** The offer page lists "Marketplace" among business types that "nu pot fi înrolate momentan"; the docs show no split or sub-merchant function | Yes (Connect: direct charges, destination charges, separate charges and transfers) |
| Rate, standard EU card | ? (quote on request) | 0.99% + 0.30 RON | "from 1.2%", fixed fee not published, offer after a call | 1.5% + 1.00 RON |
| Rate, premium / non-EEA card | ? | ? | ? | 2.8% + 1.00 RON / 3.15% + 1.00 RON |
| Cost of a 30 RON ticket (31.80 RON charged) | ? (0.68 RON if the unverified rate below holds) | about 0.62 RON | ? | about 1.48 RON |
| Other fees | ? | 1 RON a month and 25 RON per payout (the page prints each label after its value: confirm) | ? | Connect with platform-handled pricing: 10 RON per active venue a month, plus 0.25% + 1.50 RON per payout |
| Payout speed to venue | ? | ? | ? | ? (check Connect schedule) |
| Reserve on new venues | ? | ? | ? | ? |
| Chargeback fee and who pays | ? | ? | ? | 100 RON, platform liable by default |
| Apple Pay / Google Pay | Yes (own page) | ? | A page exists, details not read | not re-checked |
| Integration | ? (docs at netopia-payments.com/docs) | ? | Form-POST gateway plus web services (`fp_hash`), test merchant id and test cards, IPN via `silenturl`, refunds up to 6 months; no REST API | REST, sandbox, signed webhooks |
| Contract, minimums, activation time | ? | 1 RON activation fee; custom offers above 15,000,000 RON a year | ? | Online sign-up |
| Reported rate (unverified) | 0.99-1.19% + 0.30 RON (third-party sites) | - | - | published on stripe.com |

On a 2-ticket order of 30 RON (62.40 RON charged, buyer fee 2.40 RON) the platform keeps about 1.48 RON of the buyer
fee at PayU's published rate and about 0.46 RON at Stripe's, before Connect's own fees.

Not usable yet: Viva.com has a marketplace product, but its Romanian availability and pricing could not be read;
Revolut Business and BT iPay publish no online rates.

Sources (opened 2026-11-27):
- euplatesc.ro offer page, list of business types that cannot be enrolled: https://www.euplatesc.ro/ofertav2/
- euplatesc.ro commissions ("from 1.2%"): https://www.euplatesc.ro/acasa/comisioane/
- euplatesc.ro integration docs: https://manager.euplatesc.ro/v3/?page=docs
- Netopia home page (Marketplace, Apple Pay / Google Pay): https://netopia-payments.com
- PayU Romania commercial offer: https://romania.payu.com/en/commercial-offer/
- Stripe Romania pricing: https://stripe.com/en-ro/pricing
- Stripe Connect pricing (Romania): https://stripe.com/en-ro/connect/pricing
- Stripe Connect charge types (who holds the funds): https://docs.stripe.com/connect/charges

## Decision rule

Choose the cheapest provider that answers **yes** to direct venue payouts. **euplatesc.ro is out** while its offer page
excludes marketplaces; ask again only if they change that. If neither Netopia nor PayU offers direct payouts on
reasonable terms, build on Stripe Connect and revisit when volume justifies a negotiated rate. With Stripe Connect,
the charge type decides who holds the venue's money: confirm the choice with the lawyer. The payment layer is already
behind `kronvenue/payments.py`, so the choice only changes one file, not the engine.

If a provider is cheaper by more than about 0.5 RON per ticket, lower the buyer fee (now 2% + 1.20 RON) and say so in marketing: "you see exactly what you pay".
If we stay on Stripe, consider raising the fixed part of the buyer fee from 1.20 to 1.50 RON (`BUYER_FEE_FIXED_BANI` in `kronvenue/pricing.py`).
