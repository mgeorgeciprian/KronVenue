/* Ticket categories on the event page (price cards, kronvenue/ext_prices.py): adult, child, pupil, student, pensioner ...
   General admission: a stepper per category replaces the plain quantity stepper. Reserved seating: after choosing seats on
   the map (seatmap.js), a category per seat. A member box asks for the card number and e-mail, then the one-time code.
   The server prices everything again (price quote and checkout); nothing here is trusted. Text only (h() / textContent).
   event.js reads window.KV_PRICES when it needs it: active(), total(), render(), extend(body), sig(), memberFailed(). */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$, h = KV.h;
  var root = $('prices');
  if (!root || !$('buy')) return;
  var seated = root.dataset.seated === '1';
  var invite = new URLSearchParams(location.search).get('invite');
  var q = invite ? '?invite=' + encodeURIComponent(invite) : '';
  var data = null, counts = {}, seatCat = {}, member = null, pending = null, usePoints = false;
  var quote = null, quoteKey = '', timer = null;
  var msg = $('prices-msg');
  var qtyField = (!seated && $('qty')) ? $('qty').closest('.field') : null;
  function plainStepper(show) {       /* the label and the stepper hide; its message line stays (event.js writes "1 to 10 tickets") */
    if (!qtyField) return;
    [qtyField.querySelector('.qty'), $('qty-label')].forEach(function (el) { if (el) el.hidden = !show; });
  }

  function bundlesOn() { var b = window.KV_BUNDLES; return !!(b && b.active()); }
  function seats() { var s = window.KV_SEATS; return s ? s.selected().slice().sort() : []; }
  function def() { return data.categories[0].key; }
  function byKey(k) { return data.categories.filter(function (c) { return c.key === k; })[0]; }
  function keys() {                                  /* one category key per ticket (seats: in the order of seats()) */
    if (!data) return [];
    if (seated) return seats().map(function (id) { return seatCat[id] && byKey(seatCat[id]) ? seatCat[id] : def(); });
    var out = [];
    data.categories.forEach(function (c) { for (var i = 0; i < (counts[c.key] || 0); i++) out.push(c.key); });
    return out;
  }
  function on() { return !!data && data.categories.length > 0 && !bundlesOn(); }
  function say(text, bad) { msg.textContent = text || ''; msg.className = 'msg' + (text && bad ? ' bad' : ''); }
  function notify() { if (window.KV_EVENT) window.KV_EVENT.render(); }

  /* ---- general admission: the plain stepper follows the categories (event.js checks it and redraws) ---- */
  function syncQty() {
    if (seated || !$('qty')) return;
    $('qty').value = String(keys().length);
    $('qty').dispatchEvent(new Event('input'));
  }
  function stepper(c) {
    var n = counts[c.key] || 0, id = 'pc-' + c.key;
    var minus = h('button', { type: 'button', 'class': 'btn', 'aria-label': t('price.js_less', { label: c.label }) }, '−');
    var plus = h('button', { type: 'button', 'class': 'btn', 'aria-label': t('price.js_more', { label: c.label }) }, '+');
    var input = h('input', { id: id, type: 'number', inputmode: 'numeric', min: '0', max: '10', value: String(n),
                             'aria-describedby': id + '-price' });
    function set(v) {
      var others = keys().length - (counts[c.key] || 0);
      v = Math.max(0, Math.min(10 - others, isNaN(v) ? 0 : v));
      counts[c.key] = v; input.value = String(v); syncQty(); ask();
    }
    minus.addEventListener('click', function () { set((counts[c.key] || 0) - 1); });
    plus.addEventListener('click', function () { set((counts[c.key] || 0) + 1); });
    input.addEventListener('change', function () { set(parseInt(input.value, 10)); });
    var head = [h('label', { 'for': id }, c.label)];
    if (c.requires_id_check) head.push(h('span', { 'class': 'badge id-badge' }, t('price.id_badge')));
    return h('li', { 'class': 'cat-row' }, [
      h('div', { 'class': 'cat-name' }, head),
      h('span', { 'class': 'cat-price', id: id + '-price' }, c.price_bani === 0 ? t('common.free') : KV.money(c.price_bani)),
      h('div', { 'class': 'qty', role: 'group', 'aria-label': c.label }, [minus, input, plus])]);
  }

  /* ---- reserved seating: one select per chosen seat ---- */
  function seatRows() {
    var ids = seats(), ul = h('ul', { 'class': 'plain cat-seats' });
    if (!ids.length) { ul.appendChild(h('li', { 'class': 'muted' }, t('seat.selected_none'))); return ul; }
    ids.forEach(function (id) {
      var sid = 'pcs-' + id, sel = h('select', { id: sid });
      /* the seat's own price per category (VIP surcharge included), from the seat map; the card's price otherwise */
      var sp = window.KV_SEATS && window.KV_SEATS.pricing ? window.KV_SEATS.pricing(id) : null;
      data.categories.forEach(function (c) {
        var p = sp && sp.prices && sp.prices[c.key] !== undefined ? sp.prices[c.key] : c.price_bani;
        sel.appendChild(h('option', { value: c.key }, c.label + ' · ' + (p === 0 ? t('common.free') : KV.money(p))));
      });
      sel.value = seatCat[id] && byKey(seatCat[id]) ? seatCat[id] : def();
      sel.addEventListener('change', function () { seatCat[id] = sel.value; ask(); });
      ul.appendChild(h('li', { 'class': 'cat-seat' }, [h('label', { 'for': sid }, t('price.js_seat_cat', { seat: id })), sel]));
    });
    return ul;
  }

  function drawList() {
    var box = $('prices-list');
    box.textContent = '';
    if (!data) return;
    if (bundlesOn()) {        /* a bundle's fixed price wins: the plain stepper comes back, categories rest */
      plainStepper(true);
      box.appendChild(h('p', { 'class': 'hint' }, t('price.js_bundles_note')));
      return;
    }
    plainStepper(false);
    var facts = [data.format, data.band, data.day_rule].filter(Boolean).join(' · ');
    if (facts) box.appendChild(h('p', { 'class': 'muted cat-facts' }, facts));
    if (seated) { box.appendChild(seatRows()); return; }
    var ul = h('ul', { 'class': 'plain cat-rows' });
    data.categories.forEach(function (c) { ul.appendChild(stepper(c)); });
    box.appendChild(ul);
  }

  /* ---- the member box: card number + e-mail -> a code by e-mail -> the member price ---- */
  function field(id, label, attrs) {
    var a = { id: id, name: id }; Object.keys(attrs || {}).forEach(function (k) { a[k] = attrs[k]; });
    return h('div', { 'class': 'field' }, [h('label', { 'for': id }, label), h('input', a)]);
  }
  function drawMember() {
    var box = $('prices-member');
    box.textContent = '';
    if (!data || !data.members || bundlesOn()) return;
    if (member) {
      var off = h('button', { type: 'button', 'class': 'btn small' }, t('price.js_member_off'));
      off.addEventListener('click', function () { member = null; usePoints = false; drawMember(); ask(); });
      var note = h('div', { 'class': 'card note member-on', role: 'status' }, [
        h('p', {}, member.left > 0 ? t('price.js_member_on', { tier: member.tier_name, n: member.left }) : t('price.js_member_none'))]);
      var worth = Math.floor(member.points * member.value / 100);
      if (worth > 0) {                                   /* the venue takes points and they are worth at least 1 ban */
        var cb = h('input', { type: 'checkbox', id: 'mc-points' });
        cb.checked = usePoints;
        cb.addEventListener('change', function () { usePoints = cb.checked; ask(); });
        note.appendChild(h('p', { 'class': 'pc-check' }, [cb, h('label', { 'for': 'mc-points' }, t('price.js_points_use', { n: member.points, value: KV.money(worth) }))]));
      }
      note.appendChild(h('p', {}, [off]));
      box.appendChild(note);
      return;
    }
    var det = h('details', { 'class': 'member-box' }, [h('summary', {}, t('price.js_member_q', { name: data.members.name }))]);
    var form = h('div', { 'class': 'member-form' });
    if (!pending) {
      form.appendChild(field('mc-card', t('price.js_card_l'), { type: 'text', autocomplete: 'off', maxlength: '40', spellcheck: 'false', autocapitalize: 'characters' }));
      form.appendChild(field('mc-email', t('price.js_email_l'), { type: 'email', autocomplete: 'email', maxlength: '254', inputmode: 'email' }));
      var send = h('button', { type: 'button', 'class': 'btn' }, t('price.js_send'));
      send.addEventListener('click', function () {
        KV.busy(send, true);
        KV.api(root.dataset.memberUrl + '/start' + q, { method: 'POST', body: { card_number: $('mc-card').value, email: $('mc-email').value } }).then(function (r) {
          KV.busy(send, false);
          if (!r.ok) { say(KV.errMsg(r), true); return; }
          pending = { id: r.data.challenge_id, to: r.data.sent_to };
          say(t('price.js_sent', { email: r.data.sent_to }));
          drawMember();
          var d = $('prices-member').querySelector('details'); if (d) d.open = true;
          if ($('mc-code')) $('mc-code').focus();
        });
      });
      form.appendChild(h('p', {}, [send]));
    } else {
      form.appendChild(field('mc-code', t('price.js_code_l'), { type: 'text', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: '6', pattern: '[0-9]{6}' }));
      var check = h('button', { type: 'button', 'class': 'btn primary' }, t('price.js_verify'));
      var again = h('button', { type: 'button', 'class': 'btn small' }, t('price.js_again'));
      check.addEventListener('click', function () {
        KV.busy(check, true);
        KV.api(root.dataset.memberUrl + '/verify' + q, { method: 'POST', body: { challenge_id: pending.id, code: $('mc-code').value.trim() } }).then(function (r) {
          KV.busy(check, false);
          if (!r.ok) {
            say(KV.errMsg(r), true);
            if (r.data && (r.data.error === 'code_expired' || r.data.error === 'code_attempts')) { pending = null; drawMember(); }
            return;
          }
          pending = null;
          member = { token: r.data.member_token, tier_name: r.data.tier_name, left: r.data.left,
                     points: r.data.points || 0, value: r.data.points_value_bani || 0 };
          usePoints = false;
          say(''); drawMember(); ask();
        });
      });
      again.addEventListener('click', function () { pending = null; say(''); drawMember(); });
      form.appendChild(h('p', {}, [check, again]));
    }
    det.appendChild(form);
    if (pending) det.open = true;
    box.appendChild(det);
  }

  /* ---- the price: the server's quote, drawn into the "Cât plătești" card ---- */
  var sumCard = document.querySelector('.sum-card'), sumList = null;
  function ensureSum() {
    if (sumList || !sumCard) return sumList;
    sumList = h('ul', { 'class': 'plain price-sum', id: 'price-sum', 'aria-live': 'polite' });
    sumCard.insertBefore(sumList, sumCard.querySelector('dl.sum'));
    return sumList;
  }
  function plainRows(off) {
    var sub = $('sum-sub');
    if (sub && sub.parentNode) sub.parentNode.classList.toggle('pc-off', off);
    if (sumList) sumList.hidden = !off;
  }
  function draw() {
    var list = ensureSum(), btn = $('buy-btn');
    if (!on()) { plainRows(false); return; }
    if (!list) { if (btn && quote) btn.textContent = quote.total_bani === 0 ? t('event.buy_free') : t('event.buy_total', { total: KV.money(quote.total_bani) }); return; }
    plainRows(true);
    list.textContent = '';
    if (!keys().length) { list.appendChild(h('li', { 'class': 'muted' }, seated ? t('seat.selected_none') : t('price.js_none'))); }
    if (!quote) {
      if (keys().length) list.appendChild(h('li', { 'class': 'muted' }, t('price.js_loading')));
      ['sum-fee', 'sum-total'].forEach(function (id) { if ($(id)) $(id).textContent = '-'; });
      if (btn) btn.textContent = keys().length ? t('price.js_loading') : (seated ? t('seat.pick_h') : t('price.js_none'));
      return;
    }
    var groups = {}, order = [];
    quote.tickets.forEach(function (tk) {
      var g = tk.label + (tk.seat ? ' · ' + tk.seat : '') + (tk.member ? ' · ' + t('price.member_badge') : '');
      if (!groups[g]) { groups[g] = { n: 0, sum: 0 }; order.push(g); }
      groups[g].n++; groups[g].sum += tk.price_bani + (tk.points_bani || 0);
    });
    order.forEach(function (g) {
      list.appendChild(h('li', {}, [h('span', {}, t('price.js_line', { n: groups[g].n, label: g })), h('strong', {}, KV.money(groups[g].sum))]));
    });
    var pts = quote.points;
    if (pts && pts.used > 0) {
      list.appendChild(h('li', { 'class': 'pts-line' }, [h('span', {}, t('price.js_points_line', { n: pts.used })), h('strong', {}, '\u2212' + KV.money(pts.bani))]));
    }
    if (pts && usePoints) {                            /* online, a card payment under 2 lei is refused: say why less was used */
      var full = 0; quote.tickets.forEach(function (tk) { full += tk.price_bani + (tk.points_bani || 0); });
      if (pts.bani < Math.min(full, Math.floor(pts.balance * pts.value_bani / 100))) list.appendChild(h('li', { 'class': 'muted' }, t('price.js_points_min')));
    }
    $('sum-fee').textContent = KV.money(quote.buyer_fee_bani);
    $('sum-total').textContent = KV.money(quote.total_bani);
    if (btn) btn.textContent = quote.total_bani === 0 ? t('event.buy_free') : t('event.buy_total', { total: KV.money(quote.total_bani) });
  }
  function ask() {
    if (!on()) { quote = null; quoteKey = ''; draw(); return; }
    var ks = keys();
    var body = { categories: ks };
    if (seated) body.seats = seats();
    if (member) body.member_token = member.token;
    if (member && usePoints) body.use_points = true;
    var key = JSON.stringify(body);
    if (key === quoteKey) { draw(); return; }
    quoteKey = key; quote = null; draw(); notify();
    clearTimeout(timer);
    if (!ks.length) return;
    timer = setTimeout(function () {
      KV.api(root.dataset.quoteUrl + q, { method: 'POST', body: body }).then(function (r) {
        if (key !== quoteKey) return;                      /* the choice changed meanwhile */
        if (!r.ok) {
          say(KV.errMsg(r), true); quoteKey = '';
          if (r.data && r.data.error === 'member_token') { member = null; drawMember(); }
          return;
        }
        say('');
        quote = r.data;
        if (member && r.data.member) member.left = r.data.member.left;
        draw(); notify();
      });
    }, 150);
  }

  function load() {
    say(t('price.js_loading'));
    KV.api(root.dataset.url + q).then(function (r) {
      if (!r.ok || !r.data) { say(KV.errMsg(r), true); return; }
      say('');
      data = r.data;
      if (!data.categories.length) { root.hidden = true; return; }
      if (!seated) { var n0 = parseInt(($('qty') || {}).value, 10); counts[def()] = isNaN(n0) || n0 < 1 ? 1 : Math.min(n0, 10); }
      drawList(); drawMember(); syncQty(); ask();
    });
  }

  if (seated && window.KV_SEATS) window.KV_SEATS.onChange(function () { drawList(); ask(); });
  document.addEventListener('kv:cart', function () { if (data) { drawList(); drawMember(); syncQty(); ask(); notify(); } });

  window.KV_PRICES = {
    active: on,
    total: function () { return quote ? quote.total_bani : null; },
    render: function () { ask(); },
    extend: function (body) { body.categories = keys(); if (member) { body.member_token = member.token; if (usePoints) body.use_points = true; } },
    sig: function () { return JSON.stringify(keys()) + (member ? '|' + member.token + (usePoints ? '|p' : '') : ''); },
    memberFailed: function () { member = null; usePoints = false; drawMember(); ask(); }
  };
  load();
})();
