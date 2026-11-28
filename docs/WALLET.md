# Add to Wallet, calendar and "save ticket"

Module: `kronvenue/ext_wallet.py`. Tests: `tests/test_wallet.py`. Style: `kronvenue/web/static/wallet.css`.

**Nothing in this module has been tested against real Apple or Google services.** The tests check the structure of
what is produced and that the signatures verify with the `openssl` command line, using throwaway certificates made
inside the test. Whether Apple Wallet accepts a pass and whether Google Wallet accepts the save link can only be known
once the real accounts exist. See "What is not verified" at the end.

## What a buyer gets

On the ticket page (`/t/<order>`), under each valid ticket:

| Button | Needs | Route |
|---|---|---|
| Add to Apple Wallet | Apple credentials (below) | `GET /t/<order>/wallet/apple/<ticket>.pkpass` |
| Add to Google Wallet | Google credentials (below) | `GET /t/<order>/wallet/google/<ticket>` (302 to `https://pay.google.com/gp/v/save/<JWT>`) |
| Add to calendar | nothing | `GET /t/<order>/calendar.ics` (one entry per order, 2 hours alarm) |

A wallet button appears **only when that provider is fully configured and openssl is found**, so production never
shows a dead button. Without credentials the two wallet routes answer `501` ("Wallet is not configured on this
server", Romanian and English). The calendar button and a plain "Save ticket" hint (screenshot the QR code) are always
there and need no account.

The order id is the bearer secret, as on the ticket page. The ticket must belong to the order and the order must be
paid; a refunded, voided, unpaid, unknown or foreign ticket is a plain `404`. The links are text only (no Apple or
Google logos or artwork).

## Wallet setup

You need two things from outside the code. Both cost an account and some waiting; neither is created for you.

### Apple Wallet

1. **Apple Developer Program membership** (paid, yearly; developer.apple.com).
2. In *Certificates, Identifiers & Profiles*: register a **Pass Type ID** (for example `pass.ro.example.kronvenue`),
   then create a **Pass Type ID certificate** for it from a certificate signing request, and download the `.cer`.
   Note your 10 character **Team ID** (Membership page).
3. Download Apple's **WWDR intermediate certificate** (the current "Worldwide Developer Relations" one, from Apple's
   certificate authority page). It must match the generation that signed your certificate.
4. Make three PEM files, kept outside the repository and readable only by the user that runs the server. Typical
   openssl commands (check them against the files you really have; OpenSSL 3 may need `-legacy` for an old `.p12`):

   ```
   openssl x509 -inform der -in pass.cer -out cert.pem                 # the Pass Type ID certificate
   openssl x509 -inform der -in AppleWWDRCAG4.cer -out wwdr.pem        # the WWDR intermediate
   openssl pkcs12 -in pass.p12 -nocerts -out key.pem                   # the private key (from a Keychain export)
   ```

   If the key is encrypted, put its passphrase in `KRONVENUE_APPLE_PASS_KEY_PASSWORD`.
5. Set the environment (paths, not contents):

   | Variable | Value |
   |---|---|
   | `KRONVENUE_APPLE_PASS_CERT` | path of `cert.pem` |
   | `KRONVENUE_APPLE_PASS_KEY` | path of `key.pem` |
   | `KRONVENUE_APPLE_WWDR` | path of `wwdr.pem` |
   | `KRONVENUE_APPLE_PASS_TYPE_ID` | the Pass Type ID |
   | `KRONVENUE_APPLE_TEAM_ID` | the 10 character Team ID |
   | `KRONVENUE_APPLE_PASS_KEY_PASSWORD` | optional, only for an encrypted key |

### Google Wallet

1. A **Google Wallet issuer account** (Google Pay & Wallet Console, "Google Wallet API"). Note the **issuer ID**.
   New issuers start in demo mode: only the test users you list can save passes until Google approves production access.
2. In a Google Cloud project: enable the **Google Wallet API**, create a **service account** and download its **JSON
   key**. In the Wallet console, give that service account access to the issuer account.
3. Set the environment:

   | Variable | Value |
   |---|---|
   | `KRONVENUE_GOOGLE_WALLET_ISSUER_ID` | the issuer ID |
   | `KRONVENUE_GOOGLE_WALLET_SA_EMAIL` | the service account email (`...@...iam.gserviceaccount.com`) |
   | `KRONVENUE_GOOGLE_WALLET_KEY_FILE` | path of the downloaded JSON key (a PEM private key without a password also works) |
   | `KRONVENUE_GOOGLE_WALLET_LOGO_URL` | optional: a public `https://` image; without it the pass has no logo |

### Both

* `openssl` must be on the server (`PATH`, or `KRONVENUE_OPENSSL=/path/to/openssl`; on Windows the Git for Windows copy
  is found automatically). It signs the Apple manifest (`smime -sign`) and the Google JWT (`dgst -sha256 -sign`), run
  without a shell, with a timeout, in a private temporary folder that is removed afterwards. A key password reaches
  openssl through an environment variable of that process only. The application's own secrets are not passed on.
* Set `KRONVENUE_BASE_URL` to the public `https://` address: Google's `origins` claim uses it, and iPhones should
  fetch passes over https.
* The server logs, at start-up, which provider is ready or only partly configured (variable names only, no values).
* Passes are signed on every download (about 0.1 s). Downloads are limited per IP and openssl runs at most 4 at once.

## Demo mode (development and tests only)

```
$env:KRONVENUE_WALLET_DEMO = "1"; python run_dev.py       # run_dev sets KRONVENUE_ENV=test
```

With `KRONVENUE_WALLET_DEMO=1` the server makes a throwaway self-signed certificate with openssl, once per process, and
shows both buttons so the flow can be demonstrated. The passes are marked **DEMO** and are **not valid in a real
wallet**. Demo mode is refused (and an error is logged) unless `KRONVENUE_ENV` is exactly `test`. Real credentials,
when complete, win over the demo certificate.

## What goes into a pass

* Apple: `pass.json` (event ticket; QR barcode whose message is the signed ticket token; charcoal background, white
  text, amber labels; relevant date; locations only if the venue has coordinates; venue, date and seat fields),
  `icon.png`, `icon@2x.png`, `logo.png`, `logo@2x.png` (an amber ticket glyph made in pure Python), `manifest.json`
  (SHA-1 of every file) and `signature`. The pass holds no price, no order id and no buyer data.
* Google: a JWT (RS256) with the event ticket class and object defined inline (class `<issuer>.kronvenue-event-<event
  id>`, object `<issuer>.<ticket id>`), QR barcode with the signed ticket token, `seatInfo` for a seated ticket and
  `ticketHolderName` only if the order has a `buyer_name`.
* Calendar: RFC 5545 (CRLF, folded at 75 octets, escaped text, UTC times, end = start + 3 h, alarm 2 h before,
  `LOCATION`, `URL`). The UID is stable per order (a second download updates the entry) and is a hash, not the order id.

## What is not verified

* Apple: that Wallet accepts the pass (field names and values, image sizes, the SHA-256 smime signature chain with the
  current WWDR certificate), and how it looks on a phone. Not tried on a device.
* Google: the whole class and object schema (`EventTicketClass`, `EventTicketObject`, `reviewStatus`, field names,
  allowed values) was written from the public documentation as we know it and must be **re-checked against Google's
  current documentation** once the issuer account exists. The save link must stay below roughly 1800 characters; a
  typical ticket is well under that, a very long title is not checked. If the link is too long, create the class and
  object with the Wallet Objects API and put only their ids in the JWT.
* Neither the Google service account JSON route nor an encrypted PEM key (Google, no password variable) has been tried
  against Google.
* The `.ics` file was checked for format only, not imported into Apple, Google or Outlook calendars.

## Privacy notes

* The `.ics` file contains the link to the ticket page, which is the secret of every ticket in the order. Sharing the
  calendar entry shares the tickets. A pass never contains that link.
* The Google save link carries the ticket's QR token in the URL and Google stores the object, including the buyer's
  name when there is one.
* Nothing secret is logged: failures log the openssl sub-command and exit code, and one scrubbed line of its message.
