/* KronVenue shared browser helpers. Strings come from /static/i18n.js (window.KV_I18N). */
(function () {
  'use strict';
  var lang = document.documentElement.lang === 'en' ? 'en' : 'ro';
  var all = window.KV_I18N || {};
  var dict = all[lang] || {};
  var base = all.ro || {};

  function t(key, params) {
    var s = dict[key];
    if (s === undefined) s = base[key];
    if (s === undefined) s = key;
    if (params) s = s.replace(/\{(\w+)\}/g, function (m, k) { return params[k] !== undefined ? params[k] : m; });
    return s;
  }

  function $(id) { return document.getElementById(id); }

  /* theme is applied first, before anything else runs, to keep a flash of the other theme as short as possible */
  var THEME_KEY = 'kv_theme';
  var rootEl = document.documentElement;
  function savedTheme() {
    try { var v = localStorage.getItem(THEME_KEY); return v === 'light' || v === 'dark' ? v : null; } catch (e) { return null; }
  }
  function saveTheme(v) { try { localStorage.setItem(THEME_KEY, v); } catch (e) { /* storage blocked: the choice lasts for this page only */ } }
  function applyTheme(v) { if (v) rootEl.setAttribute('data-theme', v); else rootEl.removeAttribute('data-theme'); }
  function osDark() { return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches); }
  function effectiveTheme() {
    var a = rootEl.getAttribute('data-theme');
    return a === 'light' || a === 'dark' ? a : (osDark() ? 'dark' : 'light');
  }
  applyTheme(savedTheme());

  function money(bani) {
    var n = Math.abs(Math.round(bani));
    var whole = String(Math.floor(n / 100));
    var frac = ('0' + (n % 100)).slice(-2);
    var sep = lang === 'ro' ? '.' : ',';
    whole = whole.replace(/\B(?=(\d{3})+(?!\d))/g, sep);
    return (bani < 0 ? '-' : '') + whole + (lang === 'ro' ? ',' : '.') + frac + ' RON';
  }

  function when(iso) {
    try {
      return new Date(iso).toLocaleString(lang === 'ro' ? 'ro-RO' : 'en-GB', {
        timeZone: 'Europe/Bucharest', day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit'
      });
    } catch (e) { return String(iso); }
  }

  var KEY = 'kv_api_key';
  var store = {
    get: function (k) { try { return sessionStorage.getItem(k); } catch (e) { return null; } },
    set: function (k, v) { try { sessionStorage.setItem(k, v); } catch (e) { /* storage blocked */ } if (k === KEY) syncVenueNav(); },
    del: function (k) { try { sessionStorage.removeItem(k); } catch (e) { /* storage blocked */ } if (k === KEY) syncVenueNav(); }
  };

  /* api(path, {method, body, auth}) -> {ok, status, data}. Never throws. Server messages arrive in the page language. */
  function api(path, opts) {
    opts = opts || {};
    var headers = { 'Accept': 'application/json' };
    if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
    if (opts.auth) { var k = store.get(KEY); if (k) headers['X-Venue-Key'] = k; }
    return fetch(path, {
      method: opts.method || 'GET', headers: headers, credentials: 'same-origin',
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body)
    }).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        return { ok: res.ok, status: res.status, data: data };
      });
    }).catch(function () {
      return { ok: false, status: 0, data: { error: 'network', message: t('js.err_network') } };
    });
  }

  function errMsg(res) { return (res && res.data && res.data.message) || t('js.err_generic'); }

  /* toasts: short status messages in a polite live region at the bottom of the page (styled by app.css) */
  var toastHost = null;
  function host() {
    if (!toastHost) {
      toastHost = document.createElement('div');
      toastHost.className = 'toasts';
      toastHost.setAttribute('role', 'status');
      toastHost.setAttribute('aria-live', 'polite');
      document.body.appendChild(toastHost);
    }
    return toastHost;
  }
  function toast(text, kind) {
    var el = document.createElement('div');
    el.className = 'toast' + (kind ? ' ' + kind : '');
    el.textContent = text; /* text only, never markup */
    host().appendChild(el);
    setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 2600);
  }
  if (document.querySelector('header.site')) host(); /* exists before the first message, so screen readers announce it */

  function copy(text, btn) {
    var ok = function () { toast(t('common.copied'), 'ok'); };
    var fail = function () { toast(t('js.copy_fail'), 'bad'); };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(ok, fail);
    else fail();
  }

  /* busy buttons: disabled for the click handler plus aria-busy, so the stylesheet shows a spinner and assistive tech hears "busy" */
  function busy(btn, on) {
    if (!btn) return;
    btn.disabled = !!on;
    if (on) btn.setAttribute('aria-busy', 'true'); else btn.removeAttribute('aria-busy');
  }

  /* download(url, headers) -> Promise of the file name: fetches a file (an export) with the caller's headers and saves it
     under the name the server gives (Content-Disposition). A refusal rejects with the server's message. */
  function download(url, headers) {
    return fetch(url, { headers: headers || {}, credentials: 'same-origin', cache: 'no-store' }).then(function (res) {
      if (!res.ok) {
        return res.json().catch(function () { return null; }).then(function (d) {
          throw new Error((d && d.message) || t('js.err_generic'));
        });
      }
      var cd = res.headers.get('Content-Disposition') || '', m = /filename="([^"]+)"/.exec(cd);
      var name = m ? m[1] : 'export.csv';
      return res.blob().then(function (blob) {
        var a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = name;
        document.body.appendChild(a);
        a.click();
        setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
        return name;
      });
    }, function () { throw new Error(t('js.err_network')); });
  }

  function randomId() {
    if (window.crypto && crypto.randomUUID) return 'kv-' + crypto.randomUUID();
    var a = new Uint8Array(16); crypto.getRandomValues(a);
    return 'kv-' + Array.prototype.map.call(a, function (b) { return ('0' + b.toString(16)).slice(-2); }).join('');
  }

  /* DOM builder: h('div', {class:'x'}, [child|text]) - text always goes in as text, never HTML. */
  function h(tag, attrs, kids) {
    var el = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) { el.setAttribute(k, attrs[k]); });
    [].concat(kids === undefined ? [] : kids).forEach(function (c) {
      el.appendChild(typeof c === 'object' && c !== null ? c : document.createTextNode(String(c)));
    });
    return el;
  }

  var toggle = $('lang-toggle');
  if (toggle) toggle.addEventListener('click', function (ev) {
    ev.preventDefault();
    var next = toggle.getAttribute('data-lang');
    try { document.cookie = 'kv_lang=' + next + '; path=/; max-age=31536000; samesite=lax'; } catch (e) { /* cookies blocked */ }
    var u = new URL(location.href);
    u.searchParams.set('lang', next); /* server also sets the cookie; keeps the choice if cookies are blocked */
    location.href = u.toString();
  });

  /* theme switch: <html data-theme="light|dark"> overrides the OS preference. The choice is kept in localStorage (try/catch:
     it can be blocked); without a saved choice the OS preference decides (prefers-color-scheme in app.css). */
  var themeBtn = $('theme-toggle');
  if (themeBtn) {
    var syncTheme = function () { themeBtn.setAttribute('aria-pressed', effectiveTheme() === 'dark' ? 'true' : 'false'); };
    themeBtn.hidden = false; /* hidden in the markup: it does nothing without this script */
    syncTheme();
    themeBtn.addEventListener('click', function () {
      var next = effectiveTheme() === 'dark' ? 'light' : 'dark';
      applyTheme(next);
      saveTheme(next);
      syncTheme();
    });
    if (window.matchMedia) {
      var mq = window.matchMedia('(prefers-color-scheme: dark)');
      if (mq.addEventListener) mq.addEventListener('change', syncTheme);
    }
  }

  /* venue menu (pages.venue_menu): visible only while this tab holds a venue key, and then it replaces the three direct venue
     links so the header fits at 320px. A disclosure: the button's aria-expanded says whether the panel is open; Escape closes it
     (focus back on the button), so does a click or a focus move outside. Without a key the header is the public one. */
  var vmenu = $('venue-menu'), vbtn = $('venue-menu-btn'), vpanel = $('venue-menu-panel'), stationAsked = false;
  var VENUE_DIRECT = 'header.site nav > a[href="/dashboard"], header.site nav > a[href="/settings"], header.site nav > a[href="/scan/"]';
  function menuOpen() { return !!vbtn && vbtn.getAttribute('aria-expanded') === 'true'; }
  function setMenu(open, focusButton) {
    if (!vbtn || !vpanel) return;
    vbtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    vpanel.hidden = !open;
    if (open) stationLink();
    else if (focusButton) vbtn.focus();
  }
  function stationLink() {   /* the station page asks for the venue id: fill it in once, the way the settings page link does */
    var a = vpanel.querySelector('a[href="/station/"]');
    if (stationAsked || !a) return;
    stationAsked = true;
    api('/api/venues/me', { auth: true }).then(function (r) {
      var id = r.ok && r.data ? String(r.data.venue_id || '') : '';
      if (/^[A-Za-z0-9-]{1,64}$/.test(id)) a.setAttribute('href', '/station/?venue=' + encodeURIComponent(id));
    });
  }
  function syncVenueNav() {
    if (!vmenu) return;
    var on = !!store.get(KEY);
    vmenu.hidden = !on;
    Array.prototype.forEach.call(document.querySelectorAll(VENUE_DIRECT), function (a) { a.hidden = on; });
    if (!on) setMenu(false, false);
  }
  if (vmenu && vbtn && vpanel) {
    vbtn.addEventListener('click', function () { setMenu(!menuOpen(), false); });
    document.addEventListener('keydown', function (ev) {
      if ((ev.key === 'Escape' || ev.key === 'Esc') && menuOpen()) {
        ev.preventDefault();
        setMenu(false, vmenu.contains(document.activeElement));
      }
    });
    document.addEventListener('click', function (ev) { if (menuOpen() && !vmenu.contains(ev.target)) setMenu(false, false); });
    vmenu.addEventListener('focusout', function (ev) {
      if (menuOpen() && ev.relatedTarget && !vmenu.contains(ev.relatedTarget)) setMenu(false, false);
    });
    Array.prototype.forEach.call(vpanel.querySelectorAll('a[href]'), function (a) {   /* the page you are on */
      if (a.getAttribute('href') === location.pathname) { a.setAttribute('aria-current', 'page'); vbtn.setAttribute('data-current', 'true'); }
    });
    syncVenueNav();
  }

  window.KV = { lang: lang, t: t, $: $, money: money, when: when, store: store, KEY: KEY, api: api, errMsg: errMsg, copy: copy, randomId: randomId, h: h,
                toast: toast, busy: busy, download: download };
})();
