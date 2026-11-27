# Prompt pentru agentul din Nova Kronsoft CRM (integrarea KronVenue)

Copiază textul de mai jos într-o sesiune Claude deschisă în folderul `novakronsoft-crm`.
Contractul exact al API-ului KronVenue va fi în `C:\projects\KronVenue\docs\ADMIN-API.md`
(se termină de construit acum; căile pot să se schimbe puțin, de aceea clientul trebuie să fie un strat subțire).

---

Vreau un modul nou de integrare „KronVenue” în CRM, urmând regulile din CLAUDE.md (poveste/ADR, migrare Alembic, teste, revizie de securitate).

**Context.** KronVenue este platforma mea de bilete pentru localuri (baruri, teatre, cinematografe). Localurile din KronVenue sunt clienții mei din CRM. KronVenue are un plan plătit „Brand” (100 RON/lună: culori, logo, domeniu propriu, fără mențiunea KronVenue). KronVenue expune un Admin API: `Authorization: Bearer kva_...`, cu drepturi (scopes) `venues:read`, `plans:write`, `usage:read`, `webhooks:manage`. Rutele, sub `/api/admin/v1`:
- `GET /venues` (căutare după nume, email proprietar, CUI, oraș; paginat) și `GET /venues/{id}` (profil, stare, plan, `brand_until`, evenimente, bilete, taxe pe luna curentă; fără date personale ale cumpărătorilor);
- `POST /venues/{id}/plan` cu `{"plan":"brand","months":N}` sau `{"plan":"brand","until":"YYYY-MM-DD"}`, header `Idempotency-Key` obligatoriu, prelungirea adaugă la data de final existentă; `DELETE /venues/{id}/plan` oprește planul;
- `GET /plans/expiring?days=N`, `GET /usage?month=YYYY-MM`, `GET /audit`.
KronVenue trimite webhook-uri semnate HMAC-SHA256 (header cu timestamp și semnătură, fereastră anti-replay): `venue.created`, `venue.activated`, `plan.granted`, `plan.extended`, `plan.revoked`, `plan.expiring` (cu 7 și cu 1 zi înainte). Citește contractul exact din `C:\projects\KronVenue\docs\ADMIN-API.md` înainte să scrii clientul și verifică-l.

**Ce trebuie construit în CRM:**
1. **Setări de integrare** în tenantul meu (cel care vinde KronVenue): URL-ul de bază KronVenue, tokenul `kva_` și secretul de webhook, păstrate criptat ca celelalte secrete din CRM, niciodată afișate întreg sau scrise în loguri; buton „Testează conexiunea”. Doar HTTPS (excepție doar în dezvoltare), timeout-uri, fără redirecturi, apeluri doar spre URL-ul configurat.
2. **Legarea clientului CRM de un local KronVenue**: caut localul după CUI sau email prin `GET /venues`, aleg manual și confirm; niciodată potrivire automată doar după nume. Un client poate avea mai multe localuri.
3. **Card „KronVenue” pe fișa clientului**: planul curent (basic/brand), până când e activ, folosirea pe luna curentă (evenimente, bilete, taxe); acțiuni „Activează / prelungește Brand N luni” și „Oprește planul”, cu confirmare în pagină, o permisiune nouă dedicată, cheie de idempotență și eveniment de audit la fiecare acțiune.
4. **Facturare**: din modulul de facturare existent emit factura pentru planul Brand (100 RON/lună, TVA conform profilului emitentului). Când factura e marcată plătită, CRM-ul activează sau prelungește automat planul cu numărul de luni facturat, idempotent după id-ul facturii. La stornare NU opri automat planul: creează o sarcină pentru mine și arată avertismentul pe fișa clientului.
5. **Endpoint pentru webhook-urile KronVenue** (de ex. `/api/v1/integrations/kronvenue/webhooks`): verifică semnătura și fereastra de timp, idempotent după id-ul evenimentului, limită de mărime și de rată. `venue.created` creează un lead prin serviciul de lead-uri existent (cu deduplicare); `plan.expiring` creează o sarcină de reînnoire pentru responsabilul clientului; celelalte evenimente apar ca activități pe fișa clientului legat.
6. **Teste**: clientul KronVenue mock-uit complet (nicio cerere reală în teste), semnături webhook valide/false/expirate/repetate, idempotență la plată și la retry, permisiuni și izolare între tenanți, niciun token sau secret în răspunsuri și loguri.
7. **Date personale**: între sisteme circulă doar datele firmei (local, CUI, plan, cifre agregate). Nu cere și nu stoca date ale cumpărătorilor de bilete.

Livrabile: ADR, migrare, serviciu backend și endpoint-uri, cardul din interfață, teste, documentație scurtă de configurare (unde pun tokenul și secretul), fiecare pas verificat înainte de următorul. Nu face commit sau push fără să mă întrebi.
