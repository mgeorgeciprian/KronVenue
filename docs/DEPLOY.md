# Instalarea KronVenue pe un server Hetzner

Ghid pas cu pas pentru un server nou. Durează cam o oră, din care cel mai mult așteptarea DNS-ului.
Kitul din `deploy/` face aproape tot: pachetele, utilizatorul aplicației, HTTPS automat, serviciul, sarcinile
programate, backup-ul zilnic și firewall-ul.

## Ce primești

| Componentă | Ce face |
| --- | --- |
| Caddy | HTTPS automat (Let's Encrypt) pentru `domeniu.ro` și `www`, redirecționare de la HTTP |
| gunicorn + `kronvenue.service` | aplicația, pornită automat și repornită dacă se oprește |
| SQLite în `/var/lib/kronvenue` | baza de date, imaginile (`media/`) și emailurile salvate (`outbox/`) |
| `kronvenue-backup.timer` | backup zilnic la 03:30, păstrat 14 zile în `/var/backups/kronvenue` (doar root îl poate citi), plus copie pe Storage Box când e configurată |
| `kronvenue-mail.service` | trimite prin SMTP emailurile din `outbox/` (bilete, confirmări, coduri), după ce configurezi furnizorul (pasul 8) |
| `kronvenue-webhooks.timer`, `kronvenue-notify.timer` | webhook-urile către CRM (în fiecare minut) și anunțurile zilnice |
| `kronvenue-retention.timer` | în fiecare noapte la 04:15: datele personale cărora le-a trecut termenul (doar un raport până pornești ștergerea, vezi „Datele personale”) |
| ufw | doar porturile 22, 80 și 443 sunt deschise |
| actualizări automate | pachetele de securitate Ubuntu se instalează singure |

Aplicația folosește SQLite (`KRONVENUE_DB`). Migrările PostgreSQL din `migrations/` sunt pentru mai târziu: codul nu
citește încă `DATABASE_URL`. La volumul de la lansare, SQLite cu backup zilnic e suficient.

## Pilot sau producție

- **pilot** (implicit): modul de test. Plățile sunt simulate și oricine poate marca o comandă ca plătită. Emailurile
  pleacă doar dacă ai configurat SMTP (pasul 8); altfel rămân în `/var/lib/kronvenue/outbox`. E pentru demonstrații la
  localuri și pentru testarea scannerului pe telefoane reale (camera merge doar pe HTTPS). **Nu vinde bilete reale în
  modul pilot.**
- **production**: modul real. Evenimentele gratuite merg; plata cu cardul merge după ce pui cheile Stripe (pasul 9),
  altfel răspunde „plăți indisponibile”. Treci aici doar după ce plata de probă a mers și emailurile pleacă (pasul 14).

## Pasul 1. Serverul

1. În [Hetzner Console](https://console.hetzner.com) creează un proiect, apoi un server:
   - imagine **Ubuntu 24.04**;
   - tip **CX33** (4 vCPU, 8 GB RAM) sau, pentru început, CX23;
   - locație în UE: Falkenstein, Nuremberg sau Helsinki;
   - **SSH key**: adaugă cheia ta publică (vezi mai jos). Fără ea, serverul pornește cu parolă.
2. Notează adresa IPv4 a serverului.
3. Dacă îi atașezi și un Firewall din Hetzner Console, permite porturile 22, 80 și 443 (pe server, kitul pornește
   oricum firewall-ul ufw cu aceleași porturi).

Cheia SSH pe Windows, în PowerShell (o singură dată):

```powershell
ssh-keygen -t ed25519
```

```powershell
Get-Content $env:USERPROFILE\.ssh\id_ed25519.pub
```

Copiezi textul afișat în câmpul „SSH key” din Hetzner.

## Pasul 2. Domeniul

La firma de la care ai cumpărat domeniul, în zona DNS, adaugi:

| Tip | Nume | Valoare |
| --- | --- | --- |
| A | `@` (domeniul simplu) | IPv4-ul serverului |
| A | `www` | IPv4-ul serverului |

Verifici, după câteva minute:

```powershell
nslookup kronvenue.ro
```

## Pasul 3. Codul pe server

```powershell
ssh root@IP_SERVER
```

Pe server:

```bash
apt-get -o DPkg::Lock::Timeout=300 update && apt-get -o DPkg::Lock::Timeout=300 install -y git
git clone https://github.com/mgeorgeciprian/KronVenue /srv/kronvenue
```

Pe un server proaspăt pornit, Ubuntu își instalează singur actualizările în primele minute; opțiunea
`DPkg::Lock::Timeout=300` așteaptă până termină, în loc să dea eroare.

## Pasul 4. Instalarea

```bash
bash /srv/kronvenue/deploy/setup.sh --domain kronvenue.ro --mode pilot
```

Scriptul se poate rula din nou oricând: nu schimbă secretul, nu șterge date și nu schimbă modul (pilot sau producție)
decât dacă îi dai `--mode`. Fișierul Caddy editat de tine (de exemplu parola de pilot) rămâne neatins cât timp
domeniul e același. La final arată pașii următori.

Apoi completezi datele firmei în `/etc/kronvenue/env`. Ele apar în subsolul fiecărei pagini și în textele legale. Valorile
cu spații se pun între apostrofuri:

```
KRONVENUE_COMPANY_NAME='Firma Ta SRL'
KRONVENUE_COMPANY_CUI=RO12345678
KRONVENUE_COMPANY_REGCOM=J08/123/2020
KRONVENUE_COMPANY_ADDRESS='Str. Exemplu 1, Brașov'
KRONVENUE_COMPANY_EMAIL=contact@kronvenue.ro
KRONVENUE_COMPANY_PHONE=+40700000000
```

```bash
systemctl restart kronvenue
```

## Pasul 5. Verificarea

- Deschide `https://kronvenue.ro`. Certificatul apare în cel mult câteva minute după ce DNS-ul arată spre server.
- `https://kronvenue.ro/healthz` trebuie să răspundă `{"ok":true}`.
- Pe telefon: creează un local și un eveniment, cumpără un bilet (în pilot, plata e simulată), deschide scannerul și
  scanează biletul cu camera. Apoi pune telefonul în modul avion și scanează din nou: trebuie să meargă și fără internet.

Comenzi utile pe server:

```bash
systemctl status kronvenue           # aplicația
journalctl -u kronvenue -f           # jurnalul aplicației, în timp real
systemctl list-timers 'kronvenue*'   # sarcinile programate și când rulează
```

## Pasul 6. Secretul principal

```bash
cat /etc/kronvenue/env
```

Copiază valoarea `TICKET_MASTER_SECRET` în managerul tău de parole. Toate codurile QR ale biletelor sunt semnate cu
chei derivate din el: dacă îl pierzi sau îl schimbi, biletele deja vândute nu mai trec de scanner. Nu îl trimite pe
chat sau pe email și nu îl pune în repository. Backup-urile nu îl conțin.

## Pasul 7. Backup în alt loc (Storage Box)

Backup-ul zilnic rămâne pe server în `/var/backups/kronvenue`. Ca să supraviețuiască unei probleme cu serverul,
copiază-l pe un Hetzner Storage Box (BX11, 1 TB):

1. Cumpără Storage Box-ul în Hetzner Console și, în setările lui, activează **SSH support** (poate dura câteva minute).
   Numele de utilizator arată ca `u123456`, iar adresa ca `u123456.your-storagebox.de`.
2. Pe server, ca root, o cheie doar pentru backup și instalarea ei pe Storage Box (cere o dată parola Storage
   Box-ului). Cheia rămâne a lui root: aplicația nu o poate citi, deci nici nu poate șterge copiile de pe Storage Box.

```bash
ssh-keygen -t ed25519 -N "" -C kronvenue-backup -f /etc/kronvenue/backup_key
cat /etc/kronvenue/backup_key.pub | ssh -p23 u123456@u123456.your-storagebox.de install-ssh-key
ssh-keyscan -p 23 u123456.your-storagebox.de > /etc/kronvenue/backup_known_hosts
ssh -p23 -i /etc/kronvenue/backup_key u123456@u123456.your-storagebox.de mkdir kronvenue
chmod 600 /etc/kronvenue/backup_key
```

3. În `/etc/kronvenue/env` completezi:

```
KRONVENUE_BACKUP_TARGET=u123456@u123456.your-storagebox.de:kronvenue
```

4. Pornești un backup de probă și citești rezultatul:

```bash
systemctl start kronvenue-backup.service
journalctl -u kronvenue-backup.service -n 20 --no-pager
```

Trebuie să vezi `backup ok` și `off-site copy ok`. Pentru și mai multă siguranță, poți folosi un sub-cont al
Storage Box-ului, doar pentru KronVenue. Instrucțiunile Hetzner pentru chei:
[Storage Box: Add SSH Keys](https://docs.hetzner.com/storage/storage-box/backup-space-ssh-keys/).

## Pasul 8. Emailurile (biletele, confirmările, codurile)

Fără acest pas, emailurile rămân pe server, în `/var/lib/kronvenue/outbox`, iar cumpărătorul își vede biletele doar
pe pagina comenzii. Aplicația nu trimite nimic direct: serviciul `kronvenue-mail` ia emailurile din dosar și le trimite
prin furnizorul tău. Un email care nu pleacă se reîncearcă (de până la 10 ori, tot mai rar), apoi ajunge în
`outbox/failed/`. Emailurile trimise stau 30 de zile în `outbox/sent/`, apoi se șterg.

1. Alege un furnizor cu SMTP și cu date în UE, de exemplu Brevo (servere în Franța) sau Amazon SES în regiunea
   Frankfurt; Postmark merge și el.
2. La furnizor, verifică domeniul: adaugă în DNS înregistrările SPF, DKIM și DMARC pe care ți le dă. Fără ele,
   emailurile ajung în spam.
3. Creează credențialele SMTP. Furnizorul îți dă serverul, portul, utilizatorul și parola (de exemplu, la Brevo
   serverul e `smtp-relay.brevo.com`, portul 587; verifică în contul tău).
4. În `/etc/kronvenue/env` completezi (o parolă cu caractere speciale se pune între apostrofuri: `'...'`):

```
KRONVENUE_SMTP_HOST=smtp-relay.brevo.com
KRONVENUE_SMTP_PORT=587
KRONVENUE_SMTP_TLS=starttls
KRONVENUE_SMTP_USER=utilizatorul-de-la-furnizor
KRONVENUE_SMTP_PASSWORD='parola-de-la-furnizor'
KRONVENUE_MAIL_FROM=bilete@kronvenue.ro
KRONVENUE_MAIL_REPLY_TO=contact@kronvenue.ro
```

5. Verifici legătura, fără să trimiți nimic, apoi pornești serviciul:

```bash
bash /srv/kronvenue/deploy/kv scripts/send_mail.py --check
systemctl restart kronvenue-mail
journalctl -u kronvenue-mail -n 20 --no-pager
```

6. Ia un bilet la un eveniment gratuit cu adresa ta: emailul trebuie să sosească în câteva secunde.

Conexiunea e mereu criptată (STARTTLS pe portul 587 sau SSL pe 465) și certificatul serverului e verificat. Parola nu
apare în jurnale, iar jurnalele numesc fișierele, nu adresele cumpărătorilor.

## Pasul 9. Plățile cu cardul (Stripe)

Banii din bilete ajung direct în contul Stripe al fiecărui local, iar KronVenue își ia automat comisionul și taxa de
procesare la fiecare plată. Taxele Stripe le plătește KronVenue. Detaliile tehnice sunt în `docs/STRIPE.md`.

1. Fă contul Stripe al firmei tale pe [stripe.com](https://stripe.com) și activează **Connect** (platformă care
   încasează pentru alții). La Connect pune numele, logoul și culoarea KronVenue: localurile le văd când își fac contul.
2. Începe în **modul de test** al Stripe. La *Developers → API keys* copiezi cheia secretă `sk_test_...`.
3. La *Developers → Webhooks* adaugi un endpoint:
   - adresa `https://kronvenue.ro/api/webhooks/payments`;
   - evenimente de la **conturile conectate** (Connected accounts);
   - evenimentele `checkout.session.completed`, `checkout.session.async_payment_succeeded` și `account.updated`.

   Copiezi „Signing secret”, care începe cu `whsec_`.
4. În `/etc/kronvenue/env` completezi, apoi repornești aplicația:

```
STRIPE_SECRET_KEY=sk_test_...
STRIPE_WEBHOOK_SECRET=whsec_...
```

```bash
systemctl restart kronvenue
```

5. Proba, în modul pilot:
   - în ghidul de pornire, la pasul 2, apeși „Conectează contul Stripe” și completezi formularul Stripe cu datele de
     test pe care ți le arată Stripe;
   - creezi un eveniment cu plată și cumperi un bilet cu cardul de test `4242 4242 4242 4242` (orice dată viitoare,
     orice cod);
   - trebuie să ajungi pe pagina biletului și să primești emailul; în Stripe vezi plata în contul localului și taxa
     ta („application fee”).
6. Pentru lansare repeți pașii 2–4 în **modul live** al Stripe (`sk_live_...` și un endpoint live, cu secretul lui),
   apoi treci serverul în producție (pasul 14).

De știut: în varianta asta, chargeback-urile (plăți contestate de cumpărători) sunt în răspunderea KronVenue în fața
Stripe. Contractul cu localul trebuie să-ți permită să le recuperezi. Rambursările se fac deocamdată din panoul Stripe.

## Pasul 10. Contul de superuser și CRM-ul

Comenzile din `docs/ADMIN-API.md` se rulează pe server prin `deploy/kv`, care pornește scriptul ca utilizatorul
aplicației, cu setările ei:

```bash
bash /srv/kronvenue/deploy/kv scripts/admin.py create-superuser --email adresa-ta@exemplu.ro --yes
```

Tokenul pentru Nova Kronsoft îl creezi la fel (`create-token`, vezi `docs/ADMIN-API.md`). Tokenul apare o singură
dată: îl pui direct în setările CRM-ului, nu îl trimiți pe chat sau pe email.

**Cheia pierdută a unui local.** Cu cheia, localul își face singur una nouă din Panou („Cheia de acces”). Dacă a
pierdut-o, îți scrie de pe emailul proprietarului. Răspunzi la acel email, ca să știi că e el, apoi:

```bash
sudo bash /srv/kronvenue/deploy/kv scripts/admin.py new-venue-key proprietar@example.com
sudo bash /srv/kronvenue/deploy/kv scripts/admin.py new-venue-key proprietar@example.com --yes
```

Prima comandă doar arată ce s-ar întâmpla. A doua face cheia nouă și o afișează o singură dată. Cheia veche nu mai
merge din acel moment. I-o dai proprietarului pe un canal sigur (la telefon sau în persoană; pe email doar dacă nu
se poate altfel), apoi ștergi ecranul.

## Pasul 11. Monitorizarea

Un serviciu gratuit de tip „uptime monitor” (de exemplu UptimeRobot) care verifică `https://kronvenue.ro/healthz` la
5 minute și îți trimite email dacă nu răspunde. `/healthz` verifică și baza de date: răspunde 503 dacă ea nu merge.

## Pasul 12. Funcții opționale

Sunt instalate, dar oprite până le pornești:

| Funcție | Înainte de pornire | Pornire |
| --- | --- | --- |
| Crawlerul ghidului (în fiecare oră) | `KRONVENUE_BOT_CONTACT` în `/etc/kronvenue/env`; sursele în `docs/DIRECTORY.md` | `systemctl enable --now kronvenue-crawl.timer` |
| Articole (ciorne de aprobat) | crawlerul pornit | `systemctl enable --now kronvenue-articles-weekend.timer kronvenue-articles-month.timer` |
| Viator, la 30 de minute | `VIATOR_API_KEY` și `VIATOR_DESTINATION_ID` (`docs/PARTNERS.md`) | `systemctl enable --now kronvenue-partners-viator.timer` |
| Tiqets, Ticketmaster, GetYourGuide, Civitatis, zilnic | cheile lor (`docs/PARTNERS.md`) | `systemctl enable --now kronvenue-partners-daily.timer` |

După ce schimbi `/etc/kronvenue/env`: `systemctl restart kronvenue`.

## Pasul 13. Actualizarea la cea mai nouă versiune

```bash
bash /srv/kronvenue/deploy/update.sh
```

Face întâi un backup, apoi aduce codul de pe GitHub, repornește aplicația și verifică `/healthz`. Dacă ceva nu merge,
afișează comanda de revenire la versiunea anterioară.

## Pasul 14. Trecerea din pilot în producție

Doar după ce plata de probă cu Stripe a mers (pasul 9) și emailurile pleacă (pasul 8):

1. Decide dacă păstrezi datele din pilot. Comenzile de test rămân în baza de date. Pentru un început curat
   (localurile și evenimentele din pilot se pierd odată cu ea):

```bash
systemctl stop kronvenue
mv /var/lib/kronvenue/kronvenue.sqlite /var/lib/kronvenue/pilot.sqlite
rm -f /var/lib/kronvenue/kronvenue.sqlite-wal /var/lib/kronvenue/kronvenue.sqlite-shm
```

2. `bash /srv/kronvenue/deploy/setup.sh --domain kronvenue.ro --mode production`
3. Verifici o plată reală mică, cu un card propriu, înainte de primul eveniment.

## Textele legale

Termenii (`/termeni`), politica de confidențialitate (`/confidentialitate`) și contractul cu localurile
(`/contract-local`) sunt fișiere în `kronvenue/legal_texts/`. Acum sunt ciornele pentru avocat, iar fiecare pagină arată
„Ciornă în curs de aprobare juridică”. Subsolul fiecărei pagini are datele firmei și linkurile legale, inclusiv ANPC.
La plată, cumpărătorul vede trimiterea la termeni și la confidențialitate. În ghidul de pornire, localul bifează
contractul, iar serverul păstrează versiunea acceptată și data.

După aprobarea avocatului:

1. Pui textul aprobat în fișierul `.ro.md` al documentului și schimbi antetul în `status: approved`, cu
   `version: 1.0` și data. Datele firmei rămân scrise ca `{{company.name}}`, `{{company.cui}}` și așa mai departe:
   se completează singure.
2. Opțional, adaugi traducerea ca `.en.md`. Până atunci, pagina în engleză arată textul românesc, cu o notă.
3. Trimiți schimbarea pe GitHub și rulezi actualizarea (pasul 13).

O versiune nouă a contractului se cere și localurilor existente: Panoul le arată contractul nou, iar până îl acceptă
nu pot publica evenimente noi.

## Datele personale: termene și cereri

Politica de confidențialitate (art. 4) spune cât păstrăm datele. Emailurile salvate se șterg după 30 de zile, iar
backup-urile după 14. Restul îl face `kronvenue-retention.timer`, în fiecare noapte (`kronvenue/privacy.py`):

| Ce | Termen implicit | Setare în `/etc/kronvenue/env` |
| --- | --- | --- |
| numele, emailul și telefonul din comenzi (comanda și sumele rămân, fără ele) | 12 luni de la eveniment | `KRONVENUE_KEEP_BUYER_MONTHS` |
| aceleași date la o comandă neplătită | 30 de zile | `KRONVENUE_KEEP_UNPAID_DAYS` |
| scanările biletelor | 12 luni de la eveniment | `KRONVENUE_KEEP_SCANS_MONTHS` |
| acordul de marketing retras (dovada lui) | 3 ani de la retragere | `KRONVENUE_KEEP_CONSENT_YEARS` |
| acordul pe email neconfirmat | 30 de zile | `KRONVENUE_KEEP_UNCONFIRMED_DAYS` |
| codurile de membru | 30 de zile | `KRONVENUE_KEEP_MEMBER_CODES_DAYS` |

O comandă cu bani încă deschiși (rambursare datorată, rambursare refuzată de bancă și nerezolvată, plată dublă
nerezolvată) nu se atinge. Până pui `KRONVENUE_RETENTION=on`, rularea doar raportează ce ar șterge; vezi raportul cu:

```bash
journalctl -u 'kronvenue-task@retention' -n 20
```

Pornești ștergerea după ce avocatul și contabilul confirmă termenele: schimbi valorile, pui `KRONVENUE_RETENTION=on`.

**Cererea unei persoane** (acces, copie sau ștergere) vine pe emailul firmei. Răspunzi la emailul ei, ca să știi că
adresa e a ei, apoi, pe server:

```bash
sudo bash /srv/kronvenue/deploy/kv scripts/privacy.py find persoana@example.com --ref "cererea 12" --out /var/lib/kronvenue/cerere-12.json
sudo bash /srv/kronvenue/deploy/kv scripts/privacy.py erase persoana@example.com --ref "cererea 12" --dry-run
sudo bash /srv/kronvenue/deploy/kv scripts/privacy.py erase persoana@example.com --ref "cererea 12"
```

- `find`: toate datele persoanei, în JSON, pentru o cerere de acces sau de portabilitate. Fișierul îl poate citi doar
  utilizatorul aplicației. Îl trimiți persoanei, apoi îl ștergi de pe server (`sudo rm /var/lib/kronvenue/cerere-12.json`).
- `erase`: șterge datele de contact din comenzile evenimentelor trecute, acordurile de marketing, emailurile din
  `outbox/` și cardurile de membru. Comenzile pentru evenimente viitoare rămân (cu `--include-upcoming` se șterg și
  ele: biletele rămân valabile prin link, dar persoana nu mai primește emailuri). Comenzile cu bani deschiși rămân.
- La final, scriptul îți spune ce localuri să anunți: ele sunt operatorii pentru lista de participanți, marketing și
  membri. Stripe păstrează separat datele plății, ca operator independent.
- În baza de date rămâne doar urma cererii (`privacy_requests`): data, tipul, referința ta și numerele. Adresa nu.
- Backup-urile vechi mai au datele cel mult 14 zile: așa scrie și în politică.

## Restaurarea dintr-un backup

```bash
systemctl stop kronvenue
ls /var/backups/kronvenue
gunzip -c /var/backups/kronvenue/kronvenue-AAAALLZZ-HHMMSS.sqlite.gz > /var/lib/kronvenue/kronvenue.sqlite
rm -f /var/lib/kronvenue/kronvenue.sqlite-wal /var/lib/kronvenue/kronvenue.sqlite-shm
chown kronvenue:kronvenue /var/lib/kronvenue/kronvenue.sqlite
systemctl start kronvenue
```

Pe un server nou: pașii 1–4, apoi restaurarea, cu **același** `TICKET_MASTER_SECRET` pus în `/etc/kronvenue/env`
înainte de `systemctl start kronvenue`. Imaginile se aduc înapoi din `kronvenue/media/` de pe Storage Box.

## Ce nu face încă kitul

- Plăți prin Netopia sau PayU: plățile sunt gata pentru Stripe (pasul 9); alt procesator înseamnă un alt fișier de
  cod, `kronvenue/payments.py` descrie ce trebuie să facă.
- Rambursări din aplicație: deocamdată se fac din panoul Stripe.
- SMS-uri: așteaptă alegerea furnizorului de SMS.
- Domenii proprii pentru site-urile white-label (`bilete.localul-meu.ro`): Caddy are nevoie de o verificare a
  domeniului din aplicație, care nu e construită (verificarea DNS e încă un stub).
- Biletele în Apple Wallet și Google Wallet: certificatele se pun pe server conform `docs/WALLET.md`.
- PostgreSQL: vezi mai sus.

## Costuri (fără TVA, prețuri de pe hetzner.com la 27 noiembrie 2026)

| Ce | Preț |
| --- | --- |
| Server CX33 | 8,99 EUR pe lună, plus 20% dacă activezi backup-urile Hetzner ale serverului |
| Storage Box BX11 (1 TB) | 3,20 EUR pe lună |

Hetzner a anunțat schimbări de preț în 2026: verifică prețul la comandă.
