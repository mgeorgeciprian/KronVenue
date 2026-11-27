// KronVenue door scanner. Plain ES module, no framework.
// Privacy rule: never log or display tokens, door codes or session ids. All UI text uses textContent.
import { importEventKey, verifyToken, TOKEN_LEN } from './token.js';

const JSQR_URL = 'https://cdnjs.cloudflare.com/ajax/libs/jsQR/1.4.0/jsQR.min.js';
const SESSION_KEY = 'kv_scan_session'; // sessionStorage only
const TOKEN_RE = /^[A-Za-z0-9_-]{43}$/;

// ---------- i18n (Romanian first) ----------
const I18N = {
  ro: {
    skip: 'Sari la conținut', logout: 'Ieși', login_title: 'Autentificare staff', event_id: 'ID eveniment',
    door_code: 'Cod ușă (6 cifre)', login: 'Intră', admitted: 'Admiși', torch: 'Lanternă', manual: 'Cod manual',
    manual_label: 'Cod bilet (43 de caractere)', check: 'Verifică', tap_continue: 'Atinge pentru a continua',
    accepted: 'ACCEPTAT', duplicate: 'DEJA SCANAT', forged: 'INVALID', wrong_event: 'ALT EVENIMENT', void: 'ANULAT',
    duplicate_at: 'la {t}', offline_tag: '(offline)',
    online: 'Online', offline: 'Offline', offline_n: 'Offline, {n} scanări așteaptă sincronizarea',
    online_n: 'Online, se sincronizează {n} scanări…', conflict_n: 'Conflict: {n} scanări deja folosite în altă parte. Atinge pentru a închide.',
    err_login: 'Cod sau eveniment invalid.', err_rate: 'Prea multe încercări. Așteaptă puțin.', err_net: 'Fără conexiune la server.',
    err_fields: 'Completează ID-ul evenimentului și codul de 6 cifre.', err_manifest: 'Nu s-a putut descărca lista offline.',
    cam_denied: 'Camera nu este disponibilă. Folosește codul manual.', cam_starting: 'Se pornește camera…',
    session_expired: 'Sesiune expirată. Autentifică-te din nou.', lang_btn: 'EN',
    seat_at: 'Rând {row} · Loc {n}', seat_raw: 'Loc {id}', seat_vip: 'VIP', seat_wheelchair: 'Loc pentru scaun cu rotile',
    age_check: 'Verifică vârsta: {n}+', // the same words as kronvenue/age.py (tests/test_age.py keeps them equal)
    id_check: 'Verifică legitimația: {category}', // the same words as kronvenue/price_rules.py (tests/test_prices.py keeps them equal)
  },
  en: {
    skip: 'Skip to content', logout: 'Log out', login_title: 'Staff login', event_id: 'Event ID',
    door_code: 'Door code (6 digits)', login: 'Enter', admitted: 'Admitted', torch: 'Torch', manual: 'Manual code',
    manual_label: 'Ticket code (43 characters)', check: 'Check', tap_continue: 'Tap to continue',
    accepted: 'ACCEPTED', duplicate: 'ALREADY SCANNED', forged: 'INVALID', wrong_event: 'WRONG EVENT', void: 'VOID',
    duplicate_at: 'at {t}', offline_tag: '(offline)',
    online: 'Online', offline: 'Offline', offline_n: 'Offline, {n} scans waiting to sync',
    online_n: 'Online, syncing {n} scans…', conflict_n: 'Conflict: {n} scans were already used elsewhere. Tap to dismiss.',
    err_login: 'Invalid event or code.', err_rate: 'Too many attempts. Wait a moment.', err_net: 'Cannot reach the server.',
    err_fields: 'Enter the event ID and the 6-digit code.', err_manifest: 'Could not download the offline list.',
    cam_denied: 'Camera unavailable. Use the manual code.', cam_starting: 'Starting camera…',
    session_expired: 'Session expired. Please log in again.', lang_btn: 'RO',
    seat_at: 'Row {row} · Seat {n}', seat_raw: 'Seat {id}', seat_vip: 'VIP', seat_wheelchair: 'Wheelchair space',
    age_check: 'Check age: {n}+',
    id_check: 'Check ID: {category}',
  },
};
let lang = 'ro';
try { lang = localStorage.getItem('kv_lang') === 'en' ? 'en' : 'ro'; } catch (e) { /* ignore */ }
const t = (k, vars) => {
  let s = (I18N[lang] && I18N[lang][k]) || I18N.ro[k] || k;
  if (vars) for (const [a, b] of Object.entries(vars)) s = s.replace(`{${a}}`, String(b));
  return s;
};

const $ = (id) => document.getElementById(id);
function applyLang() {
  document.documentElement.lang = lang;
  document.querySelectorAll('[data-i18n]').forEach((el) => { el.textContent = t(el.dataset.i18n); });
  $('lang-btn').textContent = t('lang_btn');
  renderStatus();
}

// ---------- state ----------
// seats / seatTypes: reserved seating only, ticket id -> "E7" and ticket id -> "vip" | "wheelchair" (from the manifest, kept for offline use)
// minAge: the event's age limit (16 or 18, else 0), from the login / the downloaded list, kept for offline use: "Check age: 18+" on every admission
// cats: price cards only, ticket id -> {ro, en, id} (the category and whether the door checks an ID), from the manifest's compact
// `categories` + `ticket_categories` (kept for offline use) and from every online answer
const state = { session: null, eventId: null, eventName: '', total: 0, admitted: 0, conflicts: 0, pending: 0, keyObj: null, seats: {}, seatTypes: {}, minAge: 0, cats: {} };
let db = null;
let deviceId = null;

function getDeviceId() {
  try {
    let d = localStorage.getItem('kv_device_id');
    if (!d) { d = (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2)); localStorage.setItem('kv_device_id', d); }
    return d;
  } catch (e) { return 'dev-' + Math.random().toString(16).slice(2); }
}

// ---------- IndexedDB (one database per event so queues never mix) ----------
function openDb(eventId) {
  const name = 'kv-scan-' + String(eventId).replace(/[^A-Za-z0-9_-]/g, '').slice(0, 64);
  return new Promise((resolve, reject) => {
    const r = indexedDB.open(name, 1);
    r.onupgradeneeded = () => {
      const d = r.result;
      d.createObjectStore('meta');
      d.createObjectStore('used'); // key: ticket id -> {at}
      d.createObjectStore('queue', { keyPath: 'id', autoIncrement: true }); // {token, scanned_at}
    };
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
}
function idb(store, mode, fn) {
  return new Promise((resolve, reject) => {
    const tx = db.transaction(store, mode);
    const req = fn(tx.objectStore(store));
    tx.oncomplete = () => resolve(req ? req.result : undefined);
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}
const metaGet = (k) => idb('meta', 'readonly', (s) => s.get(k));
const metaSet = (k, v) => idb('meta', 'readwrite', (s) => s.put(v, k));
const usedGet = (id) => idb('used', 'readonly', (s) => s.get(id));
const usedPut = (id, v) => idb('used', 'readwrite', (s) => s.put(v, id));
const usedCount = () => idb('used', 'readonly', (s) => s.count());
const queueAll = () => idb('queue', 'readonly', (s) => s.getAll());
const queueAdd = (item) => idb('queue', 'readwrite', (s) => s.add(item));
const queueDel = (id) => idb('queue', 'readwrite', (s) => s.delete(id));
const queueCount = () => idb('queue', 'readonly', (s) => s.count());

// ---------- API ----------
async function api(path, { method = 'GET', body, timeout = 8000 } = {}) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeout);
  try {
    const headers = { Accept: 'application/json' };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (state.session) headers.Authorization = 'Bearer ' + state.session;
    const res = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), signal: ctl.signal, credentials: 'omit' });
    let data = null;
    try { data = await res.json(); } catch (e) { /* non-JSON */ }
    return { ok: res.ok, status: res.status, data };
  } finally { clearTimeout(timer); }
}

// ---------- feedback: beep + vibration ----------
let audioCtx = null;
function unlockAudio() {
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
  } catch (e) { /* no audio */ }
}
function beep(freqs, dur) {
  if (!audioCtx) return;
  try {
    let at = audioCtx.currentTime;
    for (const f of freqs) {
      const o = audioCtx.createOscillator();
      const g = audioCtx.createGain();
      o.type = 'square'; o.frequency.value = f; g.gain.value = 0.12;
      o.connect(g); g.connect(audioCtx.destination);
      o.start(at); o.stop(at + dur);
      at += dur + 0.04;
    }
  } catch (e) { /* ignore */ }
}
function feedback(kind) {
  if (kind === 'accepted') { beep([880], 0.12); vibrate(80); }
  else if (kind === 'duplicate') { beep([520, 520], 0.12); vibrate([120, 70, 120]); }
  else { beep([200], 0.35); vibrate([300, 100, 300]); }
}
function vibrate(p) { try { if (navigator.vibrate) navigator.vibrate(p); } catch (e) { /* ignore */ } }

// ---------- result overlay ----------
let overlayTimer = null;
let overlayOpen = false;
let lastToken = null;
let lastTokenAt = 0;
function hhmm(iso) {
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '';
  return String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
}
// The seat of a ticket (reserved seating only). `info` is the online answer's seat_info {row, number, type}, `id` the plain
// seat id "E7" (online `seat`, or the manifest label offline). Returns null for general admission: no seat line is shown.
const SEAT_RE = /^([A-Z]{1,2})([0-9]{1,3})$/;
function seatFrom(info, id, type) {
  if (info && typeof info.row === 'string' && Number.isInteger(info.number)) return { row: info.row, n: info.number, type: info.type || type || 'standard' };
  if (typeof id !== 'string' || !id) return null;
  const m = SEAT_RE.exec(id);
  return m ? { row: m[1], n: Number(m[2]), type: type || 'standard' } : { raw: id.slice(0, 12), type: type || 'standard' };
}
function showSeat(seat) {
  const box = $('result-seat');
  if (!box) return; // an older cached index.html without the seat line
  const kind = $('result-seat-kind');
  $('result').setAttribute('aria-describedby', seat ? 'result-seat result-sub' : 'result-sub');
  if (!seat) { box.hidden = true; $('result-seat-main').textContent = ''; kind.textContent = ''; kind.hidden = true; return; }
  $('result-seat-main').textContent = seat.raw ? t('seat_raw', { id: seat.raw }) : t('seat_at', { row: seat.row, n: seat.n });
  const mark = seat.type === 'vip' ? '★ ' + t('seat_vip') : seat.type === 'wheelchair' ? '♿ ' + t('seat_wheelchair') : '';
  kind.textContent = mark;
  kind.hidden = !mark;
  box.hidden = false;
}
const ageOf = (v) => (v === 16 || v === 18 ? v : 0);
// "Check age: 18+" under the word on an admission (accepted, or a ticket that was already scanned), when the event has an age limit
function showAge(age) {
  const box = $('result-age');
  if (!box) return; // an older cached index.html without the banner
  box.hidden = !age;
  box.textContent = age ? t('age_check', { n: age }) : '';
  if (age) { const el = $('result'); el.setAttribute('aria-describedby', 'result-age ' + (el.getAttribute('aria-describedby') || 'result-sub')); }
}
// The ticket category (price cards): {ro, en, id} or null. A category whose discount needs proof gets the large boxed
// "Check ID: Student" banner (the age banner's style); any other category is a plain line ("Adult").
function catFrom(c) {
  if (!c || typeof c !== 'object') return null;
  const ro = String(c.label_ro || c.ro || '').slice(0, 60), en = String(c.label_en || c.en || ro).slice(0, 60);
  return ro ? { ro, en, id: !!(c.id_check === true || c.id === true || c.id === 1) } : null;
}
function showCategory(cat) {
  const line = $('result-cat'), banner = $('result-idcheck');
  if (!line || !banner) return; // an older cached index.html without them
  const label = cat ? (lang === 'en' ? cat.en : cat.ro) : '';
  line.hidden = !cat || cat.id;
  line.textContent = cat && !cat.id ? label : '';
  banner.hidden = !cat || !cat.id;
  banner.textContent = cat && cat.id ? t('id_check', { category: label }) : '';
  if (cat) { const el = $('result'); el.setAttribute('aria-describedby', (cat.id ? 'result-idcheck ' : 'result-cat ') + (el.getAttribute('aria-describedby') || 'result-sub')); }
}
let nextCat = null; // the category of the ticket the next showResult() is about (set just before the call, used once)
function showResult(result, firstScannedAt, offline, seat) {
  const cat = nextCat;
  nextCat = null;
  const known = ['accepted', 'duplicate', 'forged', 'wrong_event', 'void'];
  const r = known.includes(result) ? result : 'forged';
  const cls = r === 'accepted' ? 'accepted' : r === 'duplicate' ? 'duplicate' : 'rejected';
  const el = $('result');
  el.className = 'result ' + cls;
  const age = r === 'accepted' || r === 'duplicate' ? state.minAge : 0;
  const admitted = r === 'accepted' || r === 'duplicate' ? cat || null : null;
  showSeat(r === 'forged' || r === 'wrong_event' ? null : seat);
  showAge(age); // after the seat: it adds itself to the dialog's description
  showCategory(admitted);
  $('result-icon').textContent = r === 'accepted' ? '✓' : r === 'duplicate' ? '!' : '✕';
  $('result-title').textContent = t(r);
  let sub = '';
  if (r === 'duplicate' && firstScannedAt) sub = t('duplicate_at', { t: hhmm(firstScannedAt) });
  if (offline) sub = (sub ? sub + ' ' : '') + t('offline_tag');
  $('result-sub').textContent = sub;
  el.hidden = false;
  overlayOpen = true;
  el.focus();
  feedback(r);
  clearTimeout(overlayTimer);
  overlayTimer = setTimeout(hideResult, r === 'accepted' && !age && !(admitted && admitted.id) ? 1800 : 3500);   // longer with a banner: someone has to read it
}
function hideResult() {
  clearTimeout(overlayTimer);
  if (!overlayOpen) return;
  overlayOpen = false;
  $('result').hidden = true;
  lastTokenAt = Date.now(); // cooldown so the same code is not re-read instantly
  if (!$('screen-scan').hidden && $('manual-panel').hidden) { /* keep camera running */ }
}

// ---------- scan handling ----------
let processing = false;
async function handleToken(raw) {
  if (processing || overlayOpen || !state.session) return;
  const token = String(raw || '').trim();
  if (!token) return;
  if (token === lastToken && Date.now() - lastTokenAt < 3000) return;
  processing = true;
  lastToken = token; lastTokenAt = Date.now();
  try {
    if (!TOKEN_RE.test(token) || token.length !== TOKEN_LEN) { showResult('forged', null, false); return; }
    const scannedAt = new Date().toISOString();
    if (navigator.onLine) {
      try {
        const res = await api('/api/scanner/scan', { method: 'POST', body: { token, device_id: deviceId, scanned_at: scannedAt }, timeout: 4000 });
        if (res.status === 401) { expireSession(); return; }
        if (res.ok && res.data && typeof res.data.result === 'string') {
          const d = res.data;
          if ((d.result === 'accepted' || d.result === 'duplicate') && d.ticket_id) {
            const prev = await usedGet(String(d.ticket_id).toLowerCase());
            await usedPut(String(d.ticket_id).toLowerCase(), prev || { at: d.first_scanned_at || scannedAt });
            await refreshCounter();
          }
          const seat = seatFrom(d.seat_info, d.seat, d.seat_info && d.seat_info.type);
          if (seat && d.ticket_id && d.seat) { // a ticket sold after the list was downloaded: remember its seat for offline use
            const tid = String(d.ticket_id).toLowerCase();
            state.seats[tid] = d.seat;
            if (seat.type !== 'standard') state.seatTypes[tid] = seat.type;
          }
          const cat = catFrom(d.category);
          if (cat && d.ticket_id) state.cats[String(d.ticket_id).toLowerCase()] = cat; // and its category
          nextCat = cat;
          showResult(d.result, d.first_scanned_at, false, seat);
          return;
        }
        // 4xx/5xx without a scan answer: fall through to offline verification
      } catch (e) { /* network failure: offline path */ }
    }
    await offlineScan(token, scannedAt);
  } finally {
    processing = false;
  }
}

async function offlineScan(token, scannedAt) {
  if (!state.keyObj) { showResult('forged', null, true); return; }
  const id = await verifyToken(state.keyObj, token);
  if (!id) { showResult('forged', null, true); return; } // cannot tell forged from wrong_event offline
  const seat = seatFrom(null, state.seats[id], state.seatTypes[id]); // from the downloaded list: works with no connection
  const cat = catFrom(state.cats[id]);
  const prev = await usedGet(id);
  if (prev) { nextCat = cat; showResult('duplicate', prev.at, true, seat); return; }
  await usedPut(id, { at: scannedAt });
  await queueAdd({ token, scanned_at: scannedAt });
  await refreshCounter();
  nextCat = cat;
  showResult('accepted', null, true, seat);
  scheduleSync(0);
}

// ---------- sync with backoff ----------
let syncing = false;
let syncTimer = null;
let backoff = 0;
function scheduleSync(delayMs) {
  clearTimeout(syncTimer);
  syncTimer = setTimeout(syncNow, delayMs);
}
async function syncNow() {
  if (syncing || !state.session || !navigator.onLine) return;
  syncing = true;
  try {
    for (;;) {
      const q = await queueAll();
      if (!q.length) { backoff = 0; break; }
      const batch = q.slice(0, 100);
      const res = await api('/api/scanner/sync', {
        method: 'POST', timeout: 15000,
        body: { device_id: deviceId, scans: batch.map((x) => ({ token: x.token, scanned_at: x.scanned_at })) },
      });
      if (res.status === 401) { expireSession(); return; }
      if (!res.ok) throw new Error('sync ' + res.status);
      const list = Array.isArray(res.data) ? res.data : (res.data && Array.isArray(res.data.results) ? res.data.results : []);
      let conflicts = 0;
      for (const r of list) if (r && r.result && r.result !== 'accepted') conflicts++;
      for (const x of batch) await queueDel(x.id); // server processed the batch; re-sending would be harmless anyway
      if (conflicts) {
        state.conflicts += conflicts;
        await metaSet('conflicts', state.conflicts);
      }
      backoff = 0;
      await refreshCounter();
    }
  } catch (e) {
    backoff = Math.min(backoff ? backoff * 2 : 2000, 60000);
    scheduleSync(backoff + Math.floor(Math.random() * 500));
  } finally {
    syncing = false;
    await refreshCounter();
  }
}

// ---------- counter + status ----------
async function refreshCounter() {
  if (!db) return;
  state.admitted = await usedCount();
  state.pending = await queueCount();
  $('counter').textContent = state.admitted + ' / ' + state.total;
  renderStatus();
}
function renderStatus() {
  const st = $('status');
  const online = navigator.onLine;
  st.className = 'status ' + (online ? 'online' : 'offline');
  if (!online) st.textContent = state.pending ? t('offline_n', { n: state.pending }) : t('offline');
  else st.textContent = state.pending ? t('online_n', { n: state.pending }) : t('online');
  const cb = $('conflict-btn');
  cb.hidden = state.conflicts === 0;
  if (state.conflicts) cb.textContent = t('conflict_n', { n: state.conflicts });
}

// ---------- session / login ----------
function saveSession() {
  try { sessionStorage.setItem(SESSION_KEY, JSON.stringify({ session: state.session, eventId: state.eventId, eventName: state.eventName })); } catch (e) { /* ignore */ }
}
function expireSession() {
  stopCamera();
  state.session = null;
  try { sessionStorage.removeItem(SESSION_KEY); } catch (e) { /* ignore */ }
  showLogin(t('session_expired'));
}
function showLogin(msg) {
  stopCamera();
  $('screen-scan').hidden = true;
  $('screen-login').hidden = false;
  $('logout-btn').hidden = true;
  $('event-name').textContent = '';
  $('login-error').textContent = msg || '';
  hideResult();
  $('event-id').focus();
}
async function loadManifest() {
  const res = await api('/api/scanner/manifest');
  if (res.status === 401) { expireSession(); return false; }
  if (!res.ok || !res.data || !res.data.event_key_b64) return false;
  state.keyObj = await importEventKey(res.data.event_key_b64);
  state.total = Array.isArray(res.data.ticket_ids) ? res.data.ticket_ids.length : 0;
  const plain = (o) => (o && typeof o === 'object' && !Array.isArray(o) ? o : {});
  state.seats = plain(res.data.seats); // reserved seating: ticket id -> "E7" (general admission: absent, so no seat line)
  state.seatTypes = plain(res.data.seat_types); // ticket id -> "vip" | "wheelchair" (standard seats are not listed)
  state.minAge = ageOf(res.data.event && res.data.event.min_age); // the age limit of the event (a change shows after the next download)
  await metaSet('min_age', state.minAge);
  // price cards: categories [[key, label_ro, label_en, id_check 0/1], ...] and ticket id -> index (absent: no categories)
  const defs = Array.isArray(res.data.categories) ? res.data.categories : [];
  const cats = {};
  for (const [tid, i] of Object.entries(plain(res.data.ticket_categories))) {
    const d = defs[i];
    if (Array.isArray(d)) cats[String(tid).toLowerCase()] = { ro: String(d[1] || ''), en: String(d[2] || d[1] || ''), id: d[3] === 1 };
  }
  state.cats = cats;
  await metaSet('cats', state.cats);
  await metaSet('event_key_b64', res.data.event_key_b64);
  await metaSet('total', state.total);
  await metaSet('seats', state.seats);
  await metaSet('seat_types', state.seatTypes);
  return true;
}
// Tickets sold after the first download only get a seat offline once the list is fetched again: do it when the connection returns.
async function refreshManifest() {
  if (!state.session || !db || !navigator.onLine) return;
  try { if (await loadManifest()) await refreshCounter(); } catch (e) { /* the list we have stays in use */ }
}
async function enterScanner() {
  db = await openDb(state.eventId);
  state.conflicts = (await metaGet('conflicts')) || 0;
  state.total = (await metaGet('total')) || 0;
  state.seats = (await metaGet('seats')) || {}; // the last downloaded list, used when the download below fails or we are offline
  state.seatTypes = (await metaGet('seat_types')) || {};
  state.cats = (await metaGet('cats')) || {}; // ticket categories of the last downloaded list (offline use)
  state.minAge = state.minAge || ageOf(await metaGet('min_age')); // the login's answer, else the last downloaded limit (offline use)
  state.keyObj = null;
  let ok = false;
  if (navigator.onLine) { try { ok = await loadManifest(); } catch (e) { ok = false; } }
  if (!state.session) return; // expired while loading
  if (!ok) {
    const kb = await metaGet('event_key_b64');
    if (kb) { try { state.keyObj = await importEventKey(kb); ok = true; } catch (e) { ok = false; } }
  }
  $('screen-login').hidden = true;
  $('screen-scan').hidden = false;
  $('logout-btn').hidden = false;
  $('event-name').textContent = state.eventName;
  $('cam-msg').textContent = ok || !navigator.onLine ? '' : t('err_manifest');
  await refreshCounter();
  startCamera();
  scheduleSync(0);
}

async function onLogin(ev) {
  ev.preventDefault();
  unlockAudio();
  const eventId = $('event-id').value.trim();
  const code = $('door-code').value.trim();
  const err = $('login-error');
  if (!eventId || !/^\d{6}$/.test(code)) { err.textContent = t('err_fields'); return; }
  $('login-btn').disabled = true;
  err.textContent = '';
  try {
    const res = await api('/api/scanner/login', { method: 'POST', body: { event_id: eventId, door_code: code } });
    $('door-code').value = '';
    if (res.status === 429) { err.textContent = t('err_rate'); return; }
    if (!res.ok || !res.data || !res.data.session) { err.textContent = t('err_login'); return; }
    state.session = res.data.session;
    state.eventId = eventId;
    const ev2 = res.data.event || {};
    state.eventName = String(ev2.title || ev2.name || '');
    state.minAge = ageOf(ev2.min_age);
    saveSession();
    await enterScanner();
  } catch (e) {
    err.textContent = t('err_net');
  } finally {
    $('login-btn').disabled = false;
  }
}

// ---------- camera + decoding ----------
let stream = null;
let rafId = 0;
let detector = null;
let jsqrReady = null;
let canvas = null;
let lastTick = 0;

function loadJsQR() {
  if (window.jsQR) return Promise.resolve();
  if (jsqrReady) return jsqrReady;
  jsqrReady = new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = JSQR_URL;
    s.crossOrigin = 'anonymous';
    s.onload = () => (window.jsQR ? resolve() : reject(new Error('jsQR')));
    s.onerror = () => { jsqrReady = null; reject(new Error('jsQR load')); };
    document.head.appendChild(s);
  });
  return jsqrReady;
}

async function startCamera() {
  if (stream || $('screen-scan').hidden) return;
  $('cam-msg').textContent = t('cam_starting');
  try {
    stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'environment' }, width: { ideal: 1280 } }, audio: false });
    const v = $('video');
    v.srcObject = stream;
    await v.play();
    $('cam-msg').textContent = '';
    const track = stream.getVideoTracks()[0];
    const caps = track && track.getCapabilities ? track.getCapabilities() : {};
    $('torch-btn').hidden = !caps.torch;
    if ('BarcodeDetector' in window) {
      try { detector = new window.BarcodeDetector({ formats: ['qr_code'] }); } catch (e) { detector = null; }
    }
    if (!detector) { try { await loadJsQR(); } catch (e) { /* manual entry remains */ } }
    rafId = requestAnimationFrame(tick);
  } catch (e) {
    stream = null;
    $('cam-msg').textContent = t('cam_denied');
  }
}
function stopCamera() {
  cancelAnimationFrame(rafId);
  if (stream) stream.getTracks().forEach((tr) => tr.stop());
  stream = null;
  const v = $('video');
  if (v) v.srcObject = null;
}
async function tick(ts) {
  rafId = requestAnimationFrame(tick);
  if (ts - lastTick < 120 || processing || overlayOpen) return;
  lastTick = ts;
  const v = $('video');
  if (v.readyState < 2 || !v.videoWidth) return;
  try {
    let value = null;
    if (detector) {
      const codes = await detector.detect(v);
      if (codes && codes.length) value = codes[0].rawValue;
    } else if (window.jsQR) {
      const scale = Math.min(1, 640 / v.videoWidth);
      const w = Math.round(v.videoWidth * scale);
      const h = Math.round(v.videoHeight * scale);
      canvas = canvas || document.createElement('canvas');
      canvas.width = w; canvas.height = h;
      const c = canvas.getContext('2d', { willReadFrequently: true });
      c.drawImage(v, 0, 0, w, h);
      const img = c.getImageData(0, 0, w, h);
      const r = window.jsQR(img.data, w, h, { inversionAttempts: 'dontInvert' });
      if (r) value = r.data;
    }
    if (value) handleToken(value);
  } catch (e) { /* ignore frame errors */ }
}

// ---------- wiring ----------
function init() {
  deviceId = getDeviceId();
  applyLang();
  $('lang-btn').addEventListener('click', () => {
    lang = lang === 'ro' ? 'en' : 'ro';
    try { localStorage.setItem('kv_lang', lang); } catch (e) { /* ignore */ }
    applyLang();
  });
  $('login-form').addEventListener('submit', onLogin);
  $('logout-btn').addEventListener('click', () => {
    state.session = null;
    try { sessionStorage.removeItem(SESSION_KEY); } catch (e) { /* ignore */ }
    showLogin('');
  });
  $('manual-btn').addEventListener('click', () => {
    const p = $('manual-panel');
    p.hidden = !p.hidden;
    $('manual-btn').setAttribute('aria-expanded', String(!p.hidden));
    if (!p.hidden) $('manual-code').focus();
  });
  $('manual-panel').addEventListener('submit', (e) => {
    e.preventDefault();
    unlockAudio();
    const v = $('manual-code').value;
    $('manual-code').value = '';
    lastToken = null;
    handleToken(v);
  });
  $('torch-btn').addEventListener('click', async () => {
    try {
      const track = stream && stream.getVideoTracks()[0];
      if (!track) return;
      const on = !$('torch-btn').classList.contains('on');
      await track.applyConstraints({ advanced: [{ torch: on }] });
      $('torch-btn').classList.toggle('on', on);
    } catch (e) { /* ignore */ }
  });
  $('result').addEventListener('click', hideResult);
  document.addEventListener('keydown', (e) => {
    if (overlayOpen && (e.key === 'Escape' || e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); hideResult(); }
  });
  $('conflict-btn').addEventListener('click', async () => {
    state.conflicts = 0;
    if (db) await metaSet('conflicts', 0);
    renderStatus();
  });
  window.addEventListener('online', () => { renderStatus(); backoff = 0; scheduleSync(0); refreshManifest(); });
  setInterval(() => { if (!document.hidden && !processing && !overlayOpen) refreshManifest(); }, 300000);
  window.addEventListener('offline', renderStatus);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stopCamera();
    else if (state.session) startCamera();
  });
  document.addEventListener('pointerdown', unlockAudio, { once: true });

  if ('serviceWorker' in navigator) navigator.serviceWorker.register('sw.js').catch(() => { /* not fatal */ });

  // restore a session after reload (sessionStorage only)
  try {
    const raw = sessionStorage.getItem(SESSION_KEY);
    if (raw) {
      const s = JSON.parse(raw);
      if (s && s.session && s.eventId) {
        state.session = s.session; state.eventId = s.eventId; state.eventName = s.eventName || '';
        enterScanner().catch(() => showLogin(''));
        return;
      }
    }
  } catch (e) { /* fall through to login */ }
  showLogin('');
}
init();
