---
title: Contract de prestări servicii cu localul
version: 0.2
status: draft
updated: 2026-11-29
---
**Părțile:** {{company.name}}, cu sediul în {{company.address}}, nr. Reg. Com. {{company.regcom}}, CUI {{company.cui}} („KronVenue”), și localul care își deschide contul pe platformă, cu datele de identificare introduse la înregistrare („Localul”). Contractul se încheie la acceptarea lui în ghidul de pornire, cu versiunea și data păstrate de platformă.

## Art. 1. Obiectul

KronVenue acordă Localului acces la platforma KronVenue: vânzarea online de bilete și pachete, aplicația de scanare la intrare, casa de la intrare (POS), stația de bar, hărțile de locuri, pagina și site-ul Localului, ghidul de evenimente și API-ul. Accesul se face cu cheia API a Localului, pe care Localul o păstrează confidențială.

## Art. 2. Încasarea banilor

1. Plățile online cu cardul se încasează prin Stripe, în contul Stripe Connect al Localului, pe care Localul îl deschide din platformă și pentru care acceptă termenii Stripe. Localul furnizează către Stripe datele de identificare cerute.
2. Banii din bilete aparțin Localului. KronVenue nu îi încasează și nu îi deține.
3. La fiecare plată online, Stripe reține automat pentru KronVenue suma datorată conform Art. 3 (taxa de procesare și comisionul). Localul este de acord cu această reținere.
4. Comisioanele Stripe pentru plățile cu cardul și taxele Stripe Connect sunt suportate de KronVenue.
5. Plata către contul bancar al Localului o face Stripe, după programul de plăți din contul Stripe al Localului.
6. Pentru vânzările făcute la intrare prin casa KronVenue (numerar sau terminalul propriu al Localului), banii nu trec prin Stripe. Comisionul aferent se facturează lunar și se plătește prin transfer bancar în [15] zile de la emiterea facturii.
7. La rambursarea integrală a unei comenzi online, KronVenue returnează în contul Stripe al Localului taxa de procesare și comisionul reținute pentru acea comandă, astfel încât cumpărătorul primește întreaga sumă plătită. Comisionul Stripe al tranzacției inițiale nu se recuperează și rămâne în sarcina KronVenue.
8. Rambursarea se plătește din soldul Stripe al Localului. Dacă soldul nu o acoperă, diferența se recuperează din încasările următoare ale Localului, iar KronVenue poate cere Localului plata ei în [5] zile lucrătoare.

## Art. 3. Tarife

1. Primele 2 evenimente cu plată ale Localului: fără comision, cu cel mult 100 de bilete fiecare.
2. Evenimentele cu intrare liberă: fără nicio taxă și fără limită de bilete.
3. Comision: 2% din prețul fiecărui bilet plătit, cel puțin 0,30 RON pe bilet, fără a depăși prețul biletului. Nu există taxă pe eveniment și nici abonament.
4. Taxa de procesare plătită de cumpărătorii online (2% din valoarea biletelor plus 1,20 RON pe comandă) aparține KronVenue.
5. Planul Brand (opțional: culorile și logoul Localului, domeniu propriu, fără mențiunea KronVenue): 100 RON pe lună [+ TVA], facturat [lunar, în avans].
6. KronVenue poate modifica tarifele cu un preaviz de [30] de zile, comunicat pe e-mail. Biletele deja vândute rămân la tariful vechi.
7. [Sumele de mai sus: cu sau fără TVA, de confirmat cu contabilul.]

## Art. 4. Facturarea

KronVenue emite lunar, prin e-Factura, factura pentru comisioanele și taxele lunii anterioare, cu mențiunea sumelor deja reținute prin Stripe și a celor de plată. [Tratamentul fiscal al sumelor reținute: de confirmat cu contabilul.]

## Art. 5. Obligațiile Localului

1. Organizează evenimentul așa cum l-a descris, cu toate autorizațiile necesare, și răspunde față de cumpărători de desfășurarea lui.
2. Rambursează integral cumpărătorii (biletele și taxa de procesare) la anularea evenimentului, iar la amânare pe cei care cer rambursarea, conform [Termenilor pentru cumpărători](/termeni). Rambursarea se pornește din Panoul platformei și se plătește din contul Stripe al Localului (Art. 2.7 și 2.8).
3. Verifică la intrare vârsta minimă și documentele care justifică prețurile reduse și respectă interdicția vânzării de alcool către minori.
4. Îndeplinește obligațiile fiscale proprii pentru vânzarea biletelor și a produselor, inclusiv cele privind casa de marcat pentru încasările la intrare. [De verificat cu contabilul.]
5. Păstrează confidențiale cheia API și codurile de ușă și anunță imediat orice folosire neautorizată.

## Art. 6. Contestații la plată (chargeback)

1. Față de Stripe, KronVenue răspunde de contestațiile la plată și de soldurile negative din contul Stripe al Localului.
2. Localul rambursează KronVenue, în [5] zile lucrătoare de la cerere, suma contestată și taxa de contestare Stripe, când contestația privește un eveniment anulat, nerealizat sau neconform ori o faptă a Localului.
3. Localul trimite în [3] zile lucrătoare documentele cerute pentru apărarea contestației.
4. [De verificat de avocat: dreptul KronVenue de a compensa aceste sume cu sumele datorate Localului și de a suspenda vânzările până la plată.]

## Art. 7. Obligațiile KronVenue

1. Asigură funcționarea platformei cu eforturi rezonabile și anunță din timp întreruperile planificate.
2. Emite bilete semnate criptografic, valabile la o singură scanare.
3. Face copii de siguranță zilnice ale datelor.
4. Oferă suport la {{company.email}} și {{company.phone}}, [în zilele și orele de lucru].

## Art. 8. Date personale

1. Pentru datele cumpărătorilor la evenimentele sale (lista de participanți, acordurile de marketing date Localului), Localul este operator, iar KronVenue este persoană împuternicită, conform Anexei 1.
2. Pentru datele necesare platformei (comanda, emiterea biletului, taxa de procesare, obligațiile legale proprii), KronVenue este operator. [De verificat de avocat: operatori separați sau operațiuni comune.]
3. Localul răspunde exclusiv de temeiul legal al mesajelor comerciale pe care le trimite și de folosirea listelor pe care le exportă din platformă.

## Art. 9. Proprietate intelectuală

Platforma și codul ei rămân ale KronVenue. Localul acordă KronVenue, pe durata contractului, dreptul de a afișa numele, logoul, imaginile și descrierile evenimentelor pe platformă, pe site-ul Localului și în ghidul de evenimente.

## Art. 10. Răspunderea

Răspunderea KronVenue este limitată la [valoarea comisioanelor încasate de la Local în ultimele 12 luni] și nu acoperă prejudiciile indirecte. Niciuna dintre Părți nu răspunde în caz de forță majoră. [De verificat de avocat.]

## Art. 11. Durata și încetarea

1. Contractul se încheie pe durată nedeterminată.
2. Oricare Parte îl poate denunța cu un preaviz de [30] de zile.
3. Contractul poate fi reziliat pentru încălcarea gravă a obligațiilor, după o notificare rămasă fără efect [10] zile.
4. La încetare, evenimentele cu bilete deja vândute se desfășoară sau se rambursează conform Termenilor pentru cumpărători.

## Art. 12. Confidențialitate

Părțile păstrează confidențiale informațiile comerciale primite una de la cealaltă, pe durata contractului și [2] ani după.

## Art. 13. Legea aplicabilă și litigiile

Se aplică legea română. Litigiile se soluționează pe cale amiabilă, iar în lipsă de către instanțele de la sediul KronVenue. Notificările se fac pe e-mail, la adresele din cont.

## Anexa 1. Acordul de prelucrare a datelor (art. 28 GDPR)

1. **Obiectul și durata:** emiterea și verificarea biletelor și gestionarea listelor Localului, pe durata contractului.
2. **Categoriile de date:** numele, e-mailul și telefonul cumpărătorilor, comenzile, biletele și scanările, acordurile de marketing.
3. **Instrucțiunile:** KronVenue prelucrează datele doar pe baza instrucțiunilor documentate ale Localului, date prin setările platformei.
4. **Confidențialitatea și securitatea:** persoanele autorizate sunt obligate la confidențialitate; KronVenue aplică măsurile de securitate din art. 32 GDPR.
5. **Sub-împuterniciții acceptați:** Hetzner Online GmbH (găzduire, Uniunea Europeană), [furnizorul de e-mail], Stripe (pentru datele de plată).
6. **Asistența:** KronVenue ajută Localul să răspundă cererilor persoanelor vizate și îl notifică despre orice încălcare a securității datelor fără întârzieri nejustificate, în cel mult [48] de ore.
7. **Încetarea:** la încetarea contractului, datele se șterg sau se returnează Localului, cu excepția celor pe care legea obligă KronVenue să le păstreze.
8. **Auditul:** Localul are dreptul la informațiile necesare pentru a verifica respectarea acestei anexe.
