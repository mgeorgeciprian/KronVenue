/* KronVenue POS. Strings come from /static/i18n.js (window.KV_I18N) through common.js (window.KV).
   Every dynamic value is put in as a text node (KV.h / textContent): markup is never built from strings, there are
   no inline handlers and no eval.
   The staff session lives in sessionStorage only; the venue id (not a secret) is remembered in localStorage. */
(function () {
  'use strict';
  var KV = window.KV;
  if (!KV) return;
  var t = KV.t, $ = KV.$, h = KV.h;

  var SESSION_KEY = 'kv_pos_session';
  var VENUE_KEY = 'kv_pos_venue';
  var ID_RE = /^[A-Za-z0-9-]{1,64}$/;
  var CODE_RE = /^[0-9]{6}$/;
  var MAX_TICKETS = 50;
  var MAX_ITEMS = 99;
  var SCREENS = ['login', 'sale', 'pay', 'receipt', 'shift'];

  var state = {
    catalog: null,
    tab: 'ticket',
    cart: { ticket: {}, item: {} },
    saleKey: null,     // idempotency key of the sale being paid: kept only across a network failure
    busy: false,
    member: null,      // {token, tier_name, points, value}: a member checked by code for this sale
    memberPending: null, usePoints: false,
    quote: null, quoteKey: '', quoting: false
  };

  // ------------------------------------------------------------------ helpers
  function remember(value) {
    try { if (value) localStorage.setItem(VENUE_KEY, value); } catch (e) { /* storage blocked */ }
  }
  function remembered() {
    try { return localStorage.getItem(VENUE_KEY) || ''; } catch (e) { return ''; }
  }

  function api(path, opts) {
    opts = opts || {};
    var headers = { 'Accept': 'application/json' };
    if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
    var token = KV.store.get(SESSION_KEY);
    if (token && !opts.anon) headers['Authorization'] = 'Bearer ' + token;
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

  function show(name) {
    SCREENS.forEach(function (n) { $('screen-' + n).hidden = n !== name; });
    var inside = name !== 'login';
    $('btn-logout').hidden = !inside;
    $('btn-shift').hidden = !inside;
    if (!inside) $('who').textContent = '';
    window.scrollTo(0, 0);
  }

  function pct(bps) {
    var s = String(bps / 100);
    return (KV.lang === 'ro' ? s.replace('.', ',') : s) + '%';
  }

  function timeOf(iso) {
    try {
      return new Date(iso).toLocaleTimeString(KV.lang === 'ro' ? 'ro-RO' : 'en-GB',
        { timeZone: 'Europe/Bucharest', hour: '2-digit', minute: '2-digit' });
    } catch (e) { return ''; }
  }

  function priceText(bani) { return bani === 0 ? t('common.free') : KV.money(bani); }

  // ------------------------------------------------------------------ session
  function endSession(message) {
    KV.store.del(SESSION_KEY);
    state.catalog = null;
    state.cart = { ticket: {}, item: {} };
    state.saleKey = null;
    state.busy = false;
    $('login-error').textContent = message || '';
    show('login');
  }

  function start() {
    return loadCatalog().then(function (ok) {
      if (ok) { show('sale'); return; }
      if (!$('screen-login').hidden) $('login-error').textContent = $('sale-error').textContent;
    });
  }

  function loadCatalog() {
    return api('/api/pos/catalog').then(function (r) {
      if (r.status === 401) { endSession(t('pos.session_gone')); return false; }
      if (!r.ok) { $('sale-error').textContent = KV.errMsg(r); return false; }
      state.catalog = r.data;
      $('who').textContent = [r.data.venue.name, r.data.device.name].filter(Boolean).join(' - ');
      trimCart();
      renderGrid();
      renderCart();
      return true;
    });
  }

  // ------------------------------------------------------------------ cart
  function ticketMax(ev) { return Math.min(MAX_TICKETS, ev.remaining); }
  function itemMax(it) { return it.stock === null ? MAX_ITEMS : Math.min(MAX_ITEMS, it.stock); }

  /* Ticket categories (price cards): a ticket key is the event id, or 'event id|category' when the event has categories. */
  function catLabel(c) { return c['label_' + KV.lang] || c.label_ro; }
  function eventCats(e) { return e.categories && e.categories.length ? e.categories : null; }
  function inCartFor(e) {          /* tickets of this event already in the cart, over all its categories */
    return Object.keys(state.cart.ticket).reduce(function (n, k) { return n + (k.split('|')[0] === e.id ? state.cart.ticket[k] : 0); }, 0);
  }
  function keyMax(e, key) { return Math.max(0, ticketMax(e) - inCartFor(e) + (state.cart.ticket[key] || 0)); }

  /* Fresh stock numbers may be lower than what is in the cart: keep the cart inside them. */
  function trimCart() {
    var c = state.catalog;
    var ev = {}, it = {};
    c.events.forEach(function (e) { ev[e.id] = e; });
    c.items.forEach(function (i) { it[i.id] = i; });
    Object.keys(state.cart.ticket).forEach(function (id) {
      var e = ev[id.split('|')[0]], cat = id.split('|')[1];
      var known = e && (cat ? (eventCats(e) || []).some(function (x) { return x.key === cat; }) : !eventCats(e));
      var q = known ? Math.min(state.cart.ticket[id], keyMax(e, id)) : 0;
      if (q > 0) state.cart.ticket[id] = q; else delete state.cart.ticket[id];
    });
    Object.keys(state.cart.item).forEach(function (id) {
      var q = it[id] ? Math.min(state.cart.item[id], itemMax(it[id])) : 0;
      if (q > 0) state.cart.item[id] = q; else delete state.cart.item[id];
    });
  }

  function cartLines() {
    var out = [], c = state.catalog;
    if (!c) return out;
    c.events.forEach(function (e) {
      var cats = eventCats(e);
      if (cats) {
        cats.forEach(function (cat) {
          var key = e.id + '|' + cat.key, n = state.cart.ticket[key];
          if (n) out.push({ kind: 'ticket', id: key, name: e.title + ' · ' + catLabel(cat), unit: cat.price_bani, qty: n,
                            max: keyMax(e, key), idcheck: cat.id_check ? catLabel(cat) : '' });
        });
        return;
      }
      var q = state.cart.ticket[e.id];
      if (q) out.push({ kind: 'ticket', id: e.id, name: e.title, unit: e.price_bani, qty: q, max: ticketMax(e) });
    });
    c.items.forEach(function (i) {
      var q = state.cart.item[i.id];
      if (q) out.push({ kind: 'item', id: i.id, name: i.name, unit: i.price_bani, qty: q, max: itemMax(i), age: i.age_check || 0 });
    });
    return out;
  }

  function cartTotal() {
    return cartLines().reduce(function (sum, l) { return sum + l.unit * l.qty; }, 0);
  }

  function change(kind, id, delta, max) {
    var bag = state.cart[kind];
    var q = Math.max(0, Math.min(max, (bag[id] || 0) + delta));
    if (q > 0) bag[id] = q; else delete bag[id];
    state.saleKey = null; // a changed cart is a new sale
    $('sale-error').textContent = '';
    renderGrid();
    renderCart();
  }

  function forgetMember() {
    state.member = null; state.memberPending = null; state.usePoints = false; state.quote = null; state.quoteKey = '';
  }

  function clearCart() {
    state.cart = { ticket: {}, item: {} };
    state.saleKey = null;
    forgetMember();
    $('sale-error').textContent = '';
    renderGrid();
    renderCart();
  }

  // ------------------------------------------------------------------ catalog grid
  function tile(o) {
    var attrs = { type: 'button', 'class': 'tile' + (o.count ? ' picked' : '') };
    if (o.disabled) attrs.disabled = '';
    var kids = [h('span', { 'class': 'tile-name' }, o.name), h('span', { 'class': 'tile-price' }, priceText(o.price))];
    if (o.sub) kids.push(h('span', { 'class': 'tile-sub' }, o.sub));
    if (o.count) kids.push(h('span', { 'class': 'tile-count', 'aria-hidden': 'true' }, String(o.count)));
    var b = h('button', attrs, kids);
    b.addEventListener('click', o.onTap);
    return b;
  }

  function renderGrid() {
    var grid = $('grid');
    var c = state.catalog;
    grid.textContent = '';
    ['ticket', 'merch', 'concession'].forEach(function (name) {
      $('tab-' + name).setAttribute('aria-selected', state.tab === name ? 'true' : 'false');
    });
    if (!c) return;
    if (state.tab === 'ticket') {
      if (!c.events.length) { grid.appendChild(h('p', { 'class': 'muted' }, t('pos.none_tickets'))); return; }
      c.events.forEach(function (e) {
        var when = e.remaining <= 0 ? t('pos.sold_out') : t('pos.when_at', { time: timeOf(e.starts_at) }) + ' - ' + t('pos.left_n', { n: e.remaining });
        if (eventCats(e)) {            /* price card: one tile per ticket category (Adult, Student, ...) */
          eventCats(e).forEach(function (cat) {
            var key = e.id + '|' + cat.key, n = state.cart.ticket[key] || 0;
            grid.appendChild(tile({
              name: e.title + ' · ' + catLabel(cat), price: cat.price_bani, count: n, disabled: keyMax(e, key) - n <= 0,
              sub: (cat.id_check ? t('price.id_badge') + ' - ' : '') + when,
              onTap: function () { change('ticket', key, 1, keyMax(e, key)); }
            }));
          });
          return;
        }
        var inCart = state.cart.ticket[e.id] || 0;
        var left = ticketMax(e) - inCart;
        grid.appendChild(tile({
          name: e.title, price: e.price_bani, count: inCart, disabled: left <= 0,
          sub: e.remaining <= 0 ? t('pos.sold_out')
            : t('pos.when_at', { time: timeOf(e.starts_at) }) + ' - ' + t('pos.left_n', { n: e.remaining }),
          onTap: function () { change('ticket', e.id, 1, ticketMax(e)); }
        }));
      });
      return;
    }
    var shown = c.items.filter(function (i) { return i.category === state.tab; });
    if (!shown.length) { grid.appendChild(h('p', { 'class': 'muted' }, t('pos.none_items'))); return; }
    shown.forEach(function (i) {
      var inCart = state.cart.item[i.id] || 0;
      var left = itemMax(i) - inCart;
      grid.appendChild(tile({
        name: i.name, price: i.price_bani, count: inCart, disabled: left <= 0,
        sub: i.stock === null ? '' : (i.stock <= 0 ? t('pos.sold_out') : t('pos.stock_n', { n: i.stock })),
        onTap: function () { change('item', i.id, 1, itemMax(i)); }
      }));
    });
  }

  // ------------------------------------------------------------------ cart view
  function renderCart() {
    var list = $('cart-lines');
    var lines = cartLines();
    list.textContent = '';
    $('cart-empty').hidden = lines.length > 0;
    lines.forEach(function (l) {
      var minus = h('button', { type: 'button', 'class': 'btn', 'aria-label': t('pos.qty_less', { name: l.name }) }, '−');
      var plus = h('button', { type: 'button', 'class': 'btn', 'aria-label': t('pos.qty_more', { name: l.name }) }, '+');
      if (l.qty >= l.max) plus.setAttribute('disabled', '');
      minus.addEventListener('click', function () { change(l.kind, l.id, -1, l.max); });
      plus.addEventListener('click', function () { change(l.kind, l.id, 1, l.max); });
      list.appendChild(h('li', { 'class': 'cart-line' }, [
        h('span', { 'class': 'name' }, l.name),
        h('span', { 'class': 'sum' }, KV.money(l.unit * l.qty)),
        h('span', { 'class': 'qtybox' }, [minus, h('span', { 'class': 'qty' }, String(l.qty)), plus])
      ]));
    });
    $('cart-total').textContent = KV.money(cartTotal());
    var age = $('cart-age');   /* an item marked "contains alcohol (18+)" is in the cart: the till shows the same banner as a station */
    if (age) {
      var need = lines.reduce(function (n, l) { return Math.max(n, l.age || 0); }, 0);
      age.hidden = !need;
      age.textContent = need ? t('age.banner', { n: need }) : '';
    }
    var idc = $('cart-idcheck');  /* a discounted category that needs proof (student, pupil, pensioner): "Check ID: Student" */
    if (idc) {
      var who = lines.map(function (l) { return l.idcheck || ''; }).filter(function (x, i, a) { return x && a.indexOf(x) === i; });
      idc.hidden = !who.length;
      idc.textContent = who.length ? t('price.id_check', { category: who.join(', ') }) : '';
    }
    $('btn-charge').disabled = lines.length === 0;
    $('btn-clear').disabled = lines.length === 0;
  }

  // ------------------------------------------------------------------ member at the till (price cards only)
  function cartBody() {
    var body = { tickets: [], items: [] };
    cartLines().forEach(function (l) {
      if (l.kind === 'ticket') {
        var parts = l.id.split('|');
        body.tickets.push(parts[1] ? { event_id: parts[0], qty: l.qty, category: parts[1] } : { event_id: l.id, qty: l.qty });
      }
      else body.items.push({ item_id: l.id, qty: l.qty });
    });
    return body;
  }
  function catTickets() { return cartLines().some(function (l) { return l.kind === 'ticket' && l.id.indexOf('|') > 0; }); }
  function memberSay(text) { $('pay-member-msg').textContent = text || ''; }
  function memField(id, label, attrs) {          /* {box, input}: the inputs are kept, not looked up again by id */
    var a = { id: id, name: id }; Object.keys(attrs).forEach(function (k) { a[k] = attrs[k]; });
    var input = h('input', a);
    return { box: h('div', {}, [h('label', { 'for': id }, label), input]), input: input };
  }
  function drawMember() {
    var box = $('pay-member'), body = $('pay-member-body'), info = state.catalog && state.catalog.members;
    box.hidden = !info || !catTickets();
    body.textContent = '';
    if (box.hidden) return;
    $('pay-member-h').textContent = t('pos.mem_h', { name: info.name });
    var mem = state.member;
    if (mem) {
      body.appendChild(h('p', { 'class': 'on' }, t('pos.mem_on', { tier: mem.tier_name, n: mem.points })));
      var worth = Math.floor(mem.points * mem.value / 100);
      if (info.points && worth > 0) {
        var cb = h('input', { type: 'checkbox', id: 'pm-points' });
        cb.checked = state.usePoints;
        cb.addEventListener('change', function () { state.usePoints = cb.checked; requote(); });
        body.appendChild(h('div', { 'class': 'tick' }, [cb, h('label', { 'for': 'pm-points' }, t('pos.mem_points', { value: KV.money(worth) }))]));
      }
      var off = h('button', { type: 'button', 'class': 'btn small' }, t('pos.mem_off'));
      off.addEventListener('click', function () { forgetMember(); memberSay(''); drawMember(); requote(); });
      body.appendChild(h('div', { 'class': 'row' }, [off]));
      return;
    }
    if (!state.memberPending) {
      body.appendChild(h('p', { 'class': 'muted' }, t('pos.mem_q')));
      var card = memField('pm-card', t('pos.mem_card'), { type: 'text', autocomplete: 'off', maxlength: '40', spellcheck: 'false', autocapitalize: 'characters' });
      var mail = memField('pm-email', t('pos.mem_email'), { type: 'email', autocomplete: 'off', maxlength: '254', inputmode: 'email' });
      body.appendChild(card.box);
      body.appendChild(mail.box);
      var send = h('button', { type: 'button', 'class': 'btn' }, t('pos.mem_send'));
      send.addEventListener('click', function () {
        send.disabled = true;
        api('/api/pos/member/start', { method: 'POST', body: { card_number: card.input.value, email: mail.input.value } }).then(function (r) {
          send.disabled = false;
          if (r.status === 401) { endSession(t('pos.session_gone')); return; }
          if (!r.ok) { memberSay(KV.errMsg(r)); return; }
          state.memberPending = r.data.challenge_id;
          memberSay(t('pos.mem_sent', { email: r.data.sent_to }));
          drawMember();
          var code = document.getElementById('pm-code');
          if (code) code.focus();
        });
      });
      body.appendChild(h('div', { 'class': 'row' }, [send]));
      return;
    }
    var code = memField('pm-code', t('pos.mem_code'), { type: 'text', inputmode: 'numeric', autocomplete: 'off', maxlength: '6', pattern: '[0-9]{6}' });
    body.appendChild(code.box);
    var check = h('button', { type: 'button', 'class': 'btn primary' }, t('pos.mem_verify'));
    var again = h('button', { type: 'button', 'class': 'btn' }, t('pos.mem_again'));
    check.addEventListener('click', function () {
      check.disabled = true;
      api('/api/pos/member/verify', { method: 'POST', body: { challenge_id: state.memberPending, code: code.input.value.trim() } }).then(function (r) {
        check.disabled = false;
        if (r.status === 401) { endSession(t('pos.session_gone')); return; }
        if (!r.ok) {
          memberSay(KV.errMsg(r));
          if (r.data && (r.data.error === 'code_expired' || r.data.error === 'code_attempts')) { state.memberPending = null; drawMember(); }
          return;
        }
        state.memberPending = null;
        state.member = { token: r.data.member_token, tier_name: r.data.tier_name, points: r.data.points || 0, value: r.data.points_value_bani || 0 };
        state.usePoints = false;
        memberSay(''); drawMember(); requote();
      });
    });
    again.addEventListener('click', function () { state.memberPending = null; memberSay(''); drawMember(); });
    body.appendChild(h('div', { 'class': 'row' }, [check, again]));
  }
  /* With a member the server prices the sale (member price, points): the total shown is the one the sale must match. */
  function requote() {
    var list = $('pay-lines');
    list.textContent = '';
    list.hidden = true;
    if (!state.member) {
      state.quote = null; state.quoteKey = '';
      $('pay-total').textContent = KV.money(cartTotal());
      setPayBusy(false);
      return;
    }
    var body = cartBody();
    body.member_token = state.member.token;
    if (state.usePoints) body.use_points = true;
    var key = JSON.stringify(body);
    state.quoteKey = key; state.quote = null; state.quoting = true;
    $('pay-total').textContent = '-';
    memberSay(t('pos.mem_quoting'));
    setPayBusy(false);                 /* the methods wait for the price; "back" stays usable */
    api('/api/pos/quote', { method: 'POST', body: body }).then(function (r) {
      if (key !== state.quoteKey) return;
      state.quoting = false;
      if (r.status === 401) { endSession(t('pos.session_gone')); return; }
      if (!r.ok) {
        memberSay(KV.errMsg(r));
        if (r.data && r.data.error === 'member_token') { forgetMember(); drawMember(); requote(); return; }
        $('pay-total').textContent = KV.money(cartTotal());
        setPayBusy(false);
        return;
      }
      memberSay('');
      state.quote = r.data;
      $('pay-total').textContent = KV.money(r.data.total_bani);
      var member = 0; r.data.lines.forEach(function (l) { member += l.member; });
      if (member) list.appendChild(h('li', {}, t('pos.mem_line_member', { n: member })));
      if (r.data.points && r.data.points.used) list.appendChild(h('li', {}, t('pos.mem_line_points', { n: r.data.points.used, value: KV.money(r.data.points.bani) })));
      if (cartLines().some(function (l) { return l.kind === 'ticket' && l.id.indexOf('|') < 0; })) list.appendChild(h('li', {}, t('pos.mem_cats_only')));
      list.hidden = !list.children.length;
      setPayBusy(false);
    });
  }

  // ------------------------------------------------------------------ payment
  function openPay() {
    if (!cartLines().length) return;
    var m = state.catalog.methods;
    var notes = [];
    $('pay-total').textContent = KV.money(cartTotal());
    $('pay-error').textContent = '';
    $('pay-status').textContent = '';
    $('pay-card').disabled = !m.card;
    $('pay-cash').disabled = !m.cash;
    /* "Admit now" only when the cart has tickets */
    $('pay-admit-wrap').hidden = !cartLines().some(function (l) { return l.kind === 'ticket'; });
    if (!m.card) notes.push(t('pos.pay_no_card'));
    if (!m.cash) notes.push(t('pos.pay_cash_off'));
    if (m.card_kind === 'terminal') notes.push(t('pos.pay_terminal_note'));
    else if (m.card && m.test_mode) notes.push(t('pos.pay_test_note'));
    $('pay-note').textContent = notes.join(' ');
    if (!catTickets()) forgetMember();
    memberSay('');
    drawMember();
    show('pay');
    requote();
  }

  function setPayBusy(on) {
    var m = state.catalog ? state.catalog.methods : { card: false, cash: false };
    var block = on || state.quoting || (!!state.member && !state.quote);   /* a member sale waits for its price */
    $('pay-card').disabled = block || !m.card;
    $('pay-cash').disabled = block || !m.cash;
    $('pay-back').disabled = on;
  }

  function submit(method) {
    if (state.busy) return;
    var lines = cartLines();
    if (!lines.length) return;
    state.busy = true;
    setPayBusy(true);
    $('pay-error').textContent = '';
    $('pay-status').textContent = t('pos.pay_working');
    if (!state.saleKey) state.saleKey = KV.randomId();
    var body = cartBody();
    body.idempotency_key = state.saleKey;
    body.method = method;
    body.admit = !$('pay-admit-wrap').hidden && $('pay-admit').checked;
    if (state.member) {
      body.member_token = state.member.token;
      if (state.usePoints) body.use_points = true;
      if (state.quote) body.expected_total_bani = state.quote.total_bani;   // the amount on the screen is the one taken
    }
    api('/api/pos/sales', { method: 'POST', body: body }).then(function (r) {
      state.busy = false;
      setPayBusy(false);
      $('pay-status').textContent = '';
      if (r.ok) {
        state.saleKey = null;
        state.cart = { ticket: {}, item: {} };
        forgetMember();
        showReceipt(r.data);
        loadCatalog();
        return;
      }
      if (r.status === 401) { endSession(t('pos.session_gone')); return; }
      // Only a network failure keeps the key (the sale may have gone through: the retry then returns it).
      if (r.status !== 0) state.saleKey = null;
      $('pay-error').textContent = KV.errMsg(r);
      if (r.data && r.data.error === 'member_token') { forgetMember(); drawMember(); }
      if (r.data && (r.data.error === 'total_changed' || r.data.error === 'member_token')) requote();
      loadCatalog();
    });
  }

  // ------------------------------------------------------------------ receipt
  /* Draws the QR with DOM nodes (no markup string): one path made of the dark modules. */
  function drawQr(box, text) {
    try {
      if (typeof window.qrcode !== 'function') return false;
      var q = window.qrcode(0, 'M');
      q.addData(text);
      q.make();
      var n = q.getModuleCount(), margin = 4, size = n + 2 * margin, d = [];
      for (var r = 0; r < n; r++) {
        for (var c = 0; c < n; c++) {
          if (q.isDark(r, c)) d.push('M' + (c + margin) + ' ' + (r + margin) + 'h1v1h-1z');
        }
      }
      var ns = 'http://www.w3.org/2000/svg';
      var svg = document.createElementNS(ns, 'svg');
      svg.setAttribute('viewBox', '0 0 ' + size + ' ' + size);
      svg.setAttribute('shape-rendering', 'crispEdges');
      svg.setAttribute('aria-hidden', 'true');
      var bg = document.createElementNS(ns, 'rect');
      bg.setAttribute('width', String(size));
      bg.setAttribute('height', String(size));
      bg.setAttribute('fill', '#ffffff');
      var path = document.createElementNS(ns, 'path');
      path.setAttribute('d', d.join(''));
      path.setAttribute('fill', '#000000');
      svg.appendChild(bg);
      svg.appendChild(path);
      box.appendChild(svg);
      return true;
    } catch (e) { return false; }
  }

  function metaRow(label, value) {
    return h('div', {}, [h('dt', {}, label), h('dd', {}, value)]);
  }

  function showReceipt(data) {
    var rc = data.receipt;
    var meta = $('receipt-meta'), lines = $('receipt-lines');
    meta.textContent = '';
    lines.textContent = '';
    meta.appendChild(metaRow(t('pos.receipt_no'), rc.number));
    meta.appendChild(metaRow(t('pos.receipt_when'), KV.when(rc.issued_at)));
    if (rc.venue && rc.venue.name) meta.appendChild(metaRow(rc.venue.name, [rc.venue.city, rc.venue.company_tax_id].filter(Boolean).join(' - ')));
    meta.appendChild(metaRow(t('pos.receipt_method'), rc.card_terminal ? t('pos.method_terminal') : t('pos.method_' + rc.method)));
    $('receipt-refunded').hidden = rc.status !== 'refunded';
    rc.lines.forEach(function (l) {
      var name = l.type === 'ticket' ? l.title + (l.ticket_category ? ' · ' + (l['category_' + KV.lang] || l.category_ro) : '') : l.name;
      lines.appendChild(h('li', {}, [
        h('span', {}, name + ' × ' + l.qty),
        h('span', { 'class': 'sum' }, KV.money(l.total_bani + (l.points_bani || 0)))   /* before the points, shown below */
      ]));
    });
    if (rc.points) {
      lines.appendChild(h('li', {}, [h('span', {}, t('pos.receipt_points') + ' (' + rc.points.used + ')'),
        h('span', { 'class': 'sum' }, '\u2212' + KV.money(rc.points.bani))]));
    }
    $('receipt-total').textContent = KV.money(rc.total_bani);
    var vat = $('receipt-vat-list');
    vat.textContent = '';
    $('receipt-vat').hidden = !rc.vat.length;
    rc.vat.forEach(function (g) {
      vat.appendChild(h('li', {}, pct(g.vat_rate_bps) + ': ' + KV.money(g.vat_bani)));
    });
    var tickets = $('ticket-list');
    tickets.textContent = '';
    $('receipt-tickets').hidden = !rc.tickets.length;
    rc.tickets.forEach(function (tk, idx) {
      var n = idx + 1;
      var qr = h('div', { 'class': 'qr', role: 'img', 'aria-label': t('pos.receipt_qr', { n: n }) });
      var kids = [h('h3', {}, t('pos.receipt_ticket', { n: n }) + ' - ' + tk.title +
        (tk.category ? ' · ' + (tk.category['label_' + KV.lang] || tk.category.label_ro) : ''))];
      if (drawQr(qr, tk.token)) kids.push(qr);
      else kids.push(h('p', {}, t('pos.receipt_noqr')));
      if (tk.void) kids.push(h('p', { 'class': 'refunded-badge' }, t('pos.receipt_void')));
      else if (tk.admitted) kids.push(h('p', { 'class': 'admitted-badge' }, t('pos.receipt_admitted')));
      kids.push(h('code', { 'class': 'code' }, tk.token));
      tickets.appendChild(h('li', { 'class': 'ticket' + (tk.void ? ' void' : '') }, kids));
    });
    show('receipt');
    $('receipt-h').focus();
  }

  function openSale(id) {
    api('/api/pos/sales/' + encodeURIComponent(id)).then(function (r) {
      if (r.status === 401) { endSession(t('pos.session_gone')); return; }
      if (!r.ok) { $('shift-error').textContent = KV.errMsg(r); return; }
      showReceipt(r.data);
    });
  }

  // ------------------------------------------------------------------ shift summary
  function stat(label, value) {
    return h('div', { 'class': 'stat' }, [h('strong', {}, String(value)), h('span', { 'class': 'muted' }, label)]);
  }

  function pair(label, count, bani) {
    return h('li', {}, [h('span', {}, label), h('span', { 'class': 'num' }, count + ' - ' + KV.money(bani))]);
  }

  function openShift() {
    $('shift-error').textContent = '';
    api('/api/pos/shift').then(function (r) {
      if (r.status === 401) { endSession(t('pos.session_gone')); return; }
      if (!r.ok) { $('shift-error').textContent = KV.errMsg(r); show('shift'); return; }
      var d = r.data;
      var stats = $('shift-stats'), methods = $('shift-methods'), cats = $('shift-cats'), recent = $('shift-recent');
      [stats, methods, cats, recent].forEach(function (el) { el.textContent = ''; });
      stats.appendChild(stat(t('pos.shift_sales'), d.sales.count));
      stats.appendChild(stat(t('pos.shift_total'), KV.money(d.sales.total_bani)));
      stats.appendChild(stat(t('pos.shift_tickets'), d.tickets_sold));
      stats.appendChild(stat(t('pos.shift_items'), d.items_sold));
      if (d.refunded.count) stats.appendChild(stat(t('pos.shift_refunded'), d.refunded.count + ' - ' + KV.money(d.refunded.total_bani)));
      ['card', 'cash'].forEach(function (m) {
        methods.appendChild(pair(t('pos.method_' + m), d.by_method[m].sales, d.by_method[m].total_bani));
      });
      ['ticket', 'merch', 'concession'].forEach(function (c) {
        cats.appendChild(pair(t('pos.cat_' + c), d.by_category[c].units, d.by_category[c].total_bani));
      });
      $('shift-none').hidden = d.recent.length > 0;
      d.recent.forEach(function (s) {
        var open = h('button', { type: 'button', 'class': 'btn small' }, t('pos.shift_open'));
        open.addEventListener('click', function () { openSale(s.id); });
        var label = '#' + s.number + ' ' + timeOf(s.created_at) + ' ' + t('pos.method_' + s.method) +
          (s.status === 'refunded' ? ' (' + t('pos.receipt_refunded') + ')' : '');
        recent.appendChild(h('li', {}, [h('span', {}, label), h('span', { 'class': 'num' }, KV.money(s.total_bani)), open]));
      });
      show('shift');
    });
  }

  // ------------------------------------------------------------------ wiring
  $('login-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var venue = $('venue-id').value.trim();
    var code = $('device-code').value.trim();
    var err = $('login-error');
    err.textContent = '';
    if (!ID_RE.test(venue) || !CODE_RE.test(code)) {
      err.textContent = t('pos.js_need_both');
      if (!ID_RE.test(venue)) $('venue-box').open = true;
      return;
    }
    api('/api/pos/login', { method: 'POST', body: { venue_id: venue, device_code: code }, anon: true }).then(function (r) {
      if (!r.ok) { err.textContent = KV.errMsg(r); $('device-code').value = ''; return; }
      KV.store.set(SESSION_KEY, r.data.session);
      remember(venue);
      $('device-code').value = '';
      start();
    });
  });

  Array.prototype.forEach.call(document.querySelectorAll('.tab'), function (b) {
    b.addEventListener('click', function () { state.tab = b.getAttribute('data-tab'); renderGrid(); });
  });
  $('btn-charge').addEventListener('click', openPay);
  $('btn-clear').addEventListener('click', clearCart);
  $('pay-back').addEventListener('click', function () { show('sale'); });
  Array.prototype.forEach.call(document.querySelectorAll('.method'), function (b) {
    b.addEventListener('click', function () { submit(b.getAttribute('data-method')); });
  });
  $('btn-new-sale').addEventListener('click', function () { loadCatalog().then(function (ok) { if (ok) show('sale'); }); });
  $('btn-print').addEventListener('click', function () { window.print(); });
  $('btn-shift').addEventListener('click', openShift);
  $('shift-back').addEventListener('click', function () { show('sale'); });
  $('btn-logout').addEventListener('click', function () {
    api('/api/pos/logout', { method: 'POST', body: {} }).then(function () { endSession(''); });
  });

  // ------------------------------------------------------------------ boot
  (function boot() {
    var fromLink = '';
    try { fromLink = new URL(location.href).searchParams.get('venue') || ''; } catch (e) { /* old browser */ }
    var venue = ID_RE.test(fromLink) ? fromLink : remembered();
    if (ID_RE.test(venue)) { $('venue-id').value = venue; remember(venue); } else { $('venue-box').open = true; }
    if (KV.store.get(SESSION_KEY)) start(); else show('login');
  })();
})();
