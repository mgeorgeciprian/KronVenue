// KronVenue station: redeem the QR codes of a bar or a merch table (free drink, T-shirt pickup). Plain script, no framework.
// ONLINE ONLY: every code is checked on the server (POST /api/station/redeem); nothing is cached and nothing is queued.
// Privacy rule: never log or display session ids or codes. All UI text uses textContent.
(function () {
  'use strict';
  var JSQR_URL = 'https://cdnjs.cloudflare.com/ajax/libs/jsQR/1.4.0/jsQR.min.js';
  var SESSION_KEY = 'kv_station_session';   // sessionStorage only
  var TOKEN_RE = /^[A-Za-z0-9_-]{43}$/;

  // ---------- i18n (Romanian first) ----------
  var I18N = {
    ro: {
      skip: 'Sari la conținut', logout: 'Ieși', login_title: 'Autentificare post',
      online_only: 'Funcționează doar cu internet: fiecare cod se verifică pe server.',
      venue_id: 'ID locație', code: 'Cod post (6 cifre)', login: 'Intră', redeemed: 'Validate la acest post',
      torch: 'Lanternă', manual: 'Cod manual', manual_label: 'Cod (43 de caractere)', check: 'Validează',
      tap_continue: 'Atinge pentru a continua',
      accepted: 'ACCEPTAT', already_redeemed: 'DEJA FOLOSIT', forged: 'INVALID', wrong_station: 'ALT POST',
      void: 'ANULAT', event_over: 'EVENIMENT ÎNCHEIAT',
      hint_accepted: 'Dă articolul sau băutura.', hint_already_redeemed: 'Acest cod a fost folosit.', hint_forged: 'Codul nu este de la această locație.',
      hint_wrong_station: 'Se validează la un alt tip de post.', hint_void: 'Comanda a fost rambursată.', hint_event_over: 'Evenimentul s-a încheiat.',
      hint_repeat: 'Repetare: era deja validat chiar acum.', used_at: 'la {t}',
      err_login: 'Locație sau cod invalid.', err_rate: 'Prea multe încercări. Așteaptă puțin.', err_net: 'Fără conexiune la server',
      err_net_more: 'Codurile se validează doar online. Încearcă din nou.',
      err_fields: 'Completează ID-ul locației și codul de 6 cifre.', cam_denied: 'Camera nu este disponibilă. Folosește codul manual.',
      cam_starting: 'Se pornește camera…', session_expired: 'Sesiune expirată sau post revocat. Autentifică-te din nou.', lang_btn: 'EN',
      server_error: 'Eroare de server. Încearcă din nou.', pick: 'Alege',
      // the same words as kronvenue/age.py (tests/test_age.py keeps them equal)
      age_check: 'Verifică vârsta: {n}+', age_hint: 'Cere un act de identitate înainte să predai produsul.',
    },
    en: {
      skip: 'Skip to content', logout: 'Log out', login_title: 'Station login',
      online_only: 'Works online only: every code is checked on the server.',
      venue_id: 'Venue ID', code: 'Station code (6 digits)', login: 'Enter', redeemed: 'Redeemed at this station',
      torch: 'Torch', manual: 'Manual code', manual_label: 'Code (43 characters)', check: 'Check',
      tap_continue: 'Tap to continue',
      accepted: 'ACCEPTED', already_redeemed: 'ALREADY USED', forged: 'INVALID', wrong_station: 'WRONG STATION',
      void: 'VOID', event_over: 'EVENT OVER',
      hint_accepted: 'Hand over the item or the drink.', hint_already_redeemed: 'This code was used before.', hint_forged: 'This code is not from this venue.',
      hint_wrong_station: 'It is redeemed at another kind of station.', hint_void: 'The order was refunded.', hint_event_over: 'The event is over.',
      hint_repeat: 'Repeat: it was validated just now.', used_at: 'at {t}',
      err_login: 'Invalid venue or code.', err_rate: 'Too many attempts. Wait a moment.', err_net: 'Cannot reach the server',
      err_net_more: 'Codes are checked online only. Try again.',
      err_fields: 'Enter the venue ID and the 6-digit code.', cam_denied: 'Camera unavailable. Use the manual code.',
      cam_starting: 'Starting camera…', session_expired: 'Session expired or station revoked. Please log in again.', lang_btn: 'RO',
      server_error: 'Server error. Try again.', pick: 'Choose',
      age_check: 'Check age: {n}+', age_hint: 'Ask for ID before you hand it over.',
    },
  };
  var lang = 'ro';
  try { lang = localStorage.getItem('kv_lang') === 'en' ? 'en' : 'ro'; } catch (e) { /* ignore */ }
  function t(k, vars) {
    var s = (I18N[lang] && I18N[lang][k]) || I18N.ro[k] || k;
    if (vars) Object.keys(vars).forEach(function (a) { s = s.replace('{' + a + '}', String(vars[a])); });
    return s;
  }
  function $(id) { return document.getElementById(id); }
  function applyLang() {
    document.documentElement.lang = lang;
    document.querySelectorAll('[data-i18n]').forEach(function (el) { el.textContent = t(el.dataset.i18n); });
    $('lang-btn').textContent = t('lang_btn');
  }

  // ---------- state ----------
  var state = { session: null, name: '', redeemed: 0 };
  var processing = false, overlayOpen = false, lastToken = null, lastAt = 0;

  function api(path, opts) {
    opts = opts || {};
    var ctl = new AbortController();
    var timer = setTimeout(function () { ctl.abort(); }, 8000);
    var headers = { Accept: 'application/json', 'Accept-Language': lang };
    if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
    if (state.session) headers.Authorization = 'Bearer ' + state.session;
    return fetch(path, { method: opts.method || 'GET', headers: headers, signal: ctl.signal, credentials: 'omit',
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body) })
      .then(function (res) {
        return res.json().catch(function () { return null; }).then(function (data) { return { ok: res.ok, status: res.status, data: data }; });
      })
      .finally(function () { clearTimeout(timer); });
  }

  // ---------- screens ----------
  function showLogin(msg) {
    stopCamera();
    $('screen-scan').hidden = true;
    $('screen-login').hidden = false;
    $('logout-btn').hidden = true;
    $('station-name').textContent = '';
    $('login-error').textContent = msg || '';
    $('code').value = '';
    ($('venue-id').value ? $('code') : $('venue-id')).focus();
  }
  function showScan() {
    $('screen-login').hidden = true;
    $('screen-scan').hidden = false;
    $('logout-btn').hidden = false;
    $('station-name').textContent = state.name;
    $('counter').textContent = String(state.redeemed);
    startCamera();
  }
  function saveSession() {
    try { sessionStorage.setItem(SESSION_KEY, JSON.stringify({ s: state.session, n: state.name })); } catch (e) { /* ignore */ }
  }
  function loadSession() {
    try {
      var raw = sessionStorage.getItem(SESSION_KEY);
      if (!raw) return false;
      var o = JSON.parse(raw);
      if (!o || typeof o.s !== 'string') return false;
      state.session = o.s; state.name = String(o.n || '');
      return true;
    } catch (e) { return false; }
  }

  function onLogin(ev) {
    ev.preventDefault();
    var venue = $('venue-id').value.trim(), code = $('code').value.trim();
    var err = $('login-error');
    err.textContent = '';
    if (!/^[A-Za-z0-9-]{1,64}$/.test(venue) || !/^[0-9]{6}$/.test(code)) { err.textContent = t('err_fields'); return; }
    $('login-btn').disabled = true;
    state.session = null;
    api('/api/station/login', { method: 'POST', body: { venue_id: venue, code: code } }).then(function (r) {
      if (r.status === 429) { err.textContent = t('err_rate'); return; }
      if (!r.ok || !r.data || !r.data.session) { err.textContent = t('err_login'); return; }
      state.session = r.data.session; state.name = (r.data.station && r.data.station.name) || '';
      state.redeemed = 0;
      saveSession();
      showScan();
      refreshCounter();
    }).catch(function () { err.textContent = t('err_net'); }).then(function () { $('login-btn').disabled = false; });
  }
  function refreshCounter() {
    api('/api/station/me').then(function (r) {
      if (r.status === 401) { endSession(t('session_expired')); return; }
      if (r.ok && r.data) { state.redeemed = r.data.redeemed; $('counter').textContent = String(state.redeemed); }
    }).catch(function () { /* the counter is a convenience */ });
  }
  function endSession(msg) {
    state.session = null;
    try { sessionStorage.removeItem(SESSION_KEY); } catch (e) { /* ignore */ }
    hideResult();
    showLogin(msg || '');
  }

  // ---------- the result screen ----------
  var RESULT_STYLE = {
    accepted: ['accepted', '✓'], already_redeemed: ['duplicate', '!'], forged: ['rejected', '✕'],
    wrong_station: ['rejected', '✕'], void: ['rejected', '✕'], event_over: ['rejected', '✕'], network: ['rejected', '!'],
  };
  function clock(iso) {
    try { return new Date(iso).toLocaleTimeString(lang === 'ro' ? 'ro-RO' : 'en-GB', { hour: '2-digit', minute: '2-digit', timeZone: 'Europe/Bucharest' }); }
    catch (e) { return ''; }
  }
  function showResult(kind, data) {
    var st = RESULT_STYLE[kind] || RESULT_STYLE.forged;
    var box = $('result');
    box.className = 'result ' + st[0];
    $('result-icon').textContent = st[1];
    var v = data && data.voucher;
    // an item marked "contains alcohol (18+)": a large "Check age" banner on the accepted AND the already-used screen
    var age = (kind === 'accepted' || kind === 'already_redeemed') && v && v.age_check ? v.age_check : 0;
    $('result-age').hidden = !age;
    $('result-age').textContent = age ? t('age_check', { n: age }) : '';
    if (kind === 'network') {
      $('result-title').textContent = t('err_net');
      $('result-sub').textContent = '';
      $('result-more').textContent = t('err_net_more');
    } else {
      $('result-title').textContent = t(kind);
      $('result-sub').textContent = v ? v.label : '';
      var more = t('hint_' + kind);
      if (kind === 'accepted' && data.repeat) more = t('hint_repeat');
      if (kind === 'already_redeemed' && data.redeemed_at) more = t('hint_already_redeemed') + ' ' + t('used_at', { t: clock(data.redeemed_at) });
      if (age && kind === 'accepted') more = t('age_hint') + ' ' + more;
      $('result-more').textContent = more;
    }
    box.hidden = false;
    overlayOpen = true;
    box.focus();
    try { if (navigator.vibrate) navigator.vibrate(kind === 'accepted' ? 60 : [120, 60, 120]); } catch (e) { /* ignore */ }
  }
  function hideResult() {
    $('result').hidden = true;
    overlayOpen = false;
    lastAt = Date.now();
  }

  function redeem(raw) {
    var token = String(raw || '').trim();
    if (processing || !state.session) return;
    if (!TOKEN_RE.test(token)) { showResult('forged', null); return; }
    var now = Date.now();
    if (token === lastToken && now - lastAt < 2500) return;   // the camera sees the same code again and again
    lastToken = token; lastAt = now;
    processing = true;
    api('/api/station/redeem', { method: 'POST', body: { token: token } }).then(function (r) {
      if (r.status === 401) { endSession(t('session_expired')); return; }
      if (r.status === 429) { showResult('network', null); return; }
      if (!r.ok || !r.data || !r.data.result) { showResult('network', null); return; }
      if (r.data.result === 'accepted' && !r.data.repeat) {
        state.redeemed += 1;
        $('counter').textContent = String(state.redeemed);
      }
      showResult(r.data.result, r.data);
    }).catch(function () { showResult('network', null); }).then(function () { processing = false; });
  }

  // ---------- camera + decoding (BarcodeDetector, else jsQR from cdnjs, pinned exactly as in /scan/scan.js) ----------
  var stream = null, rafId = 0, detector = null, jsqrReady = null, canvas = null, lastTick = 0;

  function loadJsQR() {
    if (window.jsQR) return Promise.resolve();
    if (jsqrReady) return jsqrReady;
    jsqrReady = new Promise(function (resolve, reject) {
      var s = document.createElement('script');
      s.src = JSQR_URL;
      s.crossOrigin = 'anonymous';
      s.onload = function () { return window.jsQR ? resolve() : reject(new Error('jsQR')); };
      s.onerror = function () { jsqrReady = null; reject(new Error('jsQR load')); };
      document.head.appendChild(s);
    });
    return jsqrReady;
  }
  function startCamera() {
    if (stream || $('screen-scan').hidden) return Promise.resolve();
    $('cam-msg').textContent = t('cam_starting');
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) { $('cam-msg').textContent = t('cam_denied'); return Promise.resolve(); }
    return navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'environment' }, width: { ideal: 1280 } }, audio: false })
      .then(function (s) {
        stream = s;
        var v = $('video');
        v.srcObject = stream;
        return v.play();
      })
      .then(function () {
        $('cam-msg').textContent = '';
        var track = stream.getVideoTracks()[0];
        var caps = track && track.getCapabilities ? track.getCapabilities() : {};
        $('torch-btn').hidden = !caps.torch;
        if ('BarcodeDetector' in window) {
          try { detector = new window.BarcodeDetector({ formats: ['qr_code'] }); } catch (e) { detector = null; }
        }
        return detector ? null : loadJsQR().catch(function () { /* manual entry remains */ });
      })
      .then(function () { rafId = requestAnimationFrame(tick); })
      .catch(function () { stream = null; $('cam-msg').textContent = t('cam_denied'); });
  }
  function stopCamera() {
    cancelAnimationFrame(rafId);
    if (stream) stream.getTracks().forEach(function (tr) { tr.stop(); });
    stream = null;
    var v = $('video');
    if (v) v.srcObject = null;
  }
  function tick(ts) {
    rafId = requestAnimationFrame(tick);
    if (ts - lastTick < 150 || processing || overlayOpen) return;
    lastTick = ts;
    var v = $('video');
    if (v.readyState < 2 || !v.videoWidth) return;
    try {
      if (detector) {
        detector.detect(v).then(function (codes) { if (codes && codes.length && !processing && !overlayOpen) redeem(codes[0].rawValue); }).catch(function () { /* frame error */ });
      } else if (window.jsQR) {
        var scale = Math.min(1, 640 / v.videoWidth);
        var w = Math.round(v.videoWidth * scale), hh = Math.round(v.videoHeight * scale);
        canvas = canvas || document.createElement('canvas');
        canvas.width = w; canvas.height = hh;
        var c = canvas.getContext('2d', { willReadFrequently: true });
        c.drawImage(v, 0, 0, w, hh);
        var img = c.getImageData(0, 0, w, hh);
        var r = window.jsQR(img.data, w, hh, { inversionAttempts: 'dontInvert' });
        if (r && r.data) redeem(r.data);
      }
    } catch (e) { /* ignore frame errors */ }
  }

  // ---------- wiring ----------
  function init() {
    applyLang();
    var venue = new URLSearchParams(location.search).get('venue');   // the link the manager shares fills the venue id
    if (venue && /^[A-Za-z0-9-]{1,64}$/.test(venue)) $('venue-id').value = venue;
    $('lang-btn').addEventListener('click', function () {
      lang = lang === 'ro' ? 'en' : 'ro';
      try { localStorage.setItem('kv_lang', lang); } catch (e) { /* ignore */ }
      applyLang();
    });
    $('login-form').addEventListener('submit', onLogin);
    $('logout-btn').addEventListener('click', function () {
      var s = state.session;
      if (s) api('/api/station/logout', { method: 'POST', body: {} }).catch(function () { /* the session ends by itself */ });
      endSession('');
    });
    $('manual-btn').addEventListener('click', function () {
      var p = $('manual-panel');
      p.hidden = !p.hidden;
      $('manual-btn').setAttribute('aria-expanded', String(!p.hidden));
      if (!p.hidden) $('manual-code').focus();
    });
    $('manual-panel').addEventListener('submit', function (e) {
      e.preventDefault();
      var v = $('manual-code').value;
      $('manual-code').value = '';
      lastToken = null;
      redeem(v);
    });
    $('torch-btn').addEventListener('click', function () {
      try {
        var track = stream && stream.getVideoTracks()[0];
        if (!track) return;
        var on = !$('torch-btn').classList.contains('on');
        track.applyConstraints({ advanced: [{ torch: on }] }).then(function () { $('torch-btn').classList.toggle('on', on); }).catch(function () { /* ignore */ });
      } catch (e) { /* ignore */ }
    });
    $('result').addEventListener('click', hideResult);
    document.addEventListener('keydown', function (e) {
      if (overlayOpen && (e.key === 'Escape' || e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); hideResult(); }
    });
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) stopCamera(); else if (state.session) startCamera();
    });
    window.addEventListener('offline', function () { $('status').textContent = t('err_net'); $('status').className = 'status offline'; });
    window.addEventListener('online', function () { $('status').textContent = ''; $('status').className = 'status'; });
    if (loadSession()) {
      api('/api/station/me').then(function (r) {
        if (r.ok && r.data) { state.redeemed = r.data.redeemed; state.name = r.data.station.name; showScan(); } else endSession('');
      }).catch(function () { endSession(t('err_net')); });
    } else {
      showLogin('');
    }
  }
  init();
})();
