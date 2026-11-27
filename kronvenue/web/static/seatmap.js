/* Seat picker for events with a seat layout (reserved seating).
   Draws the room as SVG, works with mouse, touch and keyboard, shows available / held / sold / selected seats with
   shapes as well as colours, and hands the chosen seats to event.js through window.KV_SEATS. Loaded before event.js.
   Texts come from /static/i18n.js (keys seat.*). Prices never computed here: the server quotes the chosen seats. */
(function () {
  'use strict';
  var KV = window.KV;
  var root = KV && KV.$('seatpicker');
  var form = KV && KV.$('buy');
  if (!root || !form) return;
  var t = KV.t, $ = KV.$;
  var NS = 'http://www.w3.org/2000/svg';
  var U = 10;                       /* viewBox units per seat width */
  var POLL_MS = 10000;
  var invite = new URLSearchParams(location.search).get('invite');
  var maxSeats = Math.min(10, parseInt(form.dataset.max, 10) || 10);

  var data = null;                  /* last payload from the server */
  var seats = {};                   /* id -> {s: seat, g: element} */
  var rows = {};                    /* row label -> seats sorted by number */
  var rowOrder = [];
  var selected = [];                /* seat ids in the order chosen */
  var listeners = [];
  var quoteVal = null, quoteSeq = 0, quoteTimer = null;
  var scale = 28, svg = null, focusId = null, locked = false, pollTimer = null;

  /* ---------------------------------------------------------------- small helpers */
  function el(tag, attrs, kids) {
    var n = document.createElementNS(NS, tag);
    Object.keys(attrs || {}).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    [].concat(kids === undefined ? [] : kids).forEach(function (c) {
      n.appendChild(typeof c === 'object' && c !== null ? c : document.createTextNode(String(c)));
    });
    return n;
  }
  function withQuery(url, params) {
    var q = Object.keys(params).filter(function (k) { return params[k]; })
      .map(function (k) { return k + '=' + encodeURIComponent(params[k]); }).join('&');
    return q ? url + (url.indexOf('?') < 0 ? '?' : '&') + q : url;
  }
  function status(text, bad) {
    var p = $('sp-status');
    p.textContent = text || '';
    p.className = 'msg' + (bad ? ' bad' : '');
  }
  function seatName(s) { return t('seat.label', { row: s.row, number: s.number }); }
  function typeName(s) { return t('seat.type_' + s.type); }
  function uiState(s) { return selected.indexOf(s.id) >= 0 ? 'selected' : s.status; }

  /* Prices. Without a price card every seat has its one price. With a card (data.pricing, from the server) a seat costs its
     category's price plus the seat's own difference to a standard seat (VIP surcharge, wheelchair space): the map shows the
     server's numbers per category, "from X" where categories differ, and the difference apart, as the checkout charges. */
  function cardFor(type) { var p = data && data.pricing; return (p && p.seat_types && p.seat_types[type]) || null; }
  function catLabel(c) { return (KV.lang === 'en' ? c.label_en : c.label_ro) || c.label_ro || c.key; }
  function diffText(type) {
    var st = cardFor(type);
    if (!st || !st.surcharge_bani) return '';
    return t('seat.js_diff_' + type, { sign: st.surcharge_bani > 0 ? '+' : '-', amount: KV.money(Math.abs(st.surcharge_bani)) });
  }
  function withDiff(text, type) { var d = diffText(type); return d ? text + ' (' + d + ')' : text; }
  function priceText(s) {                          /* one price, or "from X" when the categories cost different amounts */
    var st = cardFor(s.type);
    if (!st) return KV.money(s.price_bani);
    var all = Object.keys(st.prices).map(function (k) { return st.prices[k]; });
    var one = all.every(function (p) { return p === st.from_bani; });
    return withDiff(one ? KV.money(st.from_bani) : t('seat.price_from', { price: KV.money(st.from_bani) }), s.type);
  }
  function categoryPrices(s) {                     /* every category with its price for this seat */
    var st = cardFor(s.type);
    if (!st) return KV.money(s.price_bani);
    return withDiff(data.pricing.categories.map(function (c) {
      return t('seat.js_cat_price', { label: catLabel(c), price: KV.money(st.prices[c.key]) });
    }).join(', '), s.type);
  }
  function describe(s) {
    var parts = [seatName(s)];
    if (s.type !== 'standard') parts.push(typeName(s));
    parts.push(priceText(s));
    parts.push(t('seat.st_' + uiState(s)));
    return parts.join(', ');
  }
  function notify() {
    var q = $('qty');
    if (q) q.value = String(selected.length);
    listeners.forEach(function (fn) { fn(); });
  }

  /* ---------------------------------------------------------------- drawing */
  var MARKS = {
    star: 'M2.7 -4 L3.2 -3.1 L4.1 -2.6 L3.2 -2.1 L2.7 -1.2 L2.2 -2.1 L1.3 -2.6 L2.2 -3.1 Z',   /* a small sparkle inside the top right corner */
    x: 'M-2.4 -2.4 L2.4 2.4 M2.4 -2.4 L-2.4 2.4',
    check: 'M-2.6 0.2 L-0.8 2.3 L2.8 -2.3',
    hand: 'M0 -2.4 V0 L1.5 1',                      /* clock hands */
    wcBody: 'M-0.6 -2 V0.7 H2.2 L3.2 3.1 M-0.6 -0.8 H1.6'
  };
  function wheelchairIcon(cls, tf) {
    return el('g', { 'class': cls, transform: tf || '' }, [
      el('circle', { cx: -0.6, cy: -3.4, r: 0.9, 'class': 'fill' }),
      el('path', { d: MARKS.wcBody }),
      el('path', { d: 'M-2.3 -0.2 A2.9 2.9 0 1 0 1.1 3.6' })
    ]);
  }
  function seatNode(s, withText) {
    var g = el('g', { 'class': 'sp-seat', transform: 'translate(' + (s.x * U).toFixed(1) + ' ' + (s.y * U).toFixed(1) + ')' });
    var body = el('g', { transform: s.rot ? 'rotate(' + s.rot + ')' : '' }, [
      el('rect', { 'class': 'hit', x: -5, y: -5, width: 10, height: 10 }),
      el('rect', { 'class': 'ring', x: -4.9, y: -4.9, width: 9.8, height: 9.8, rx: 2.1 }),
      el('rect', { 'class': 'body', x: -4.3, y: -4.3, width: 8.6, height: 8.6, rx: 1.6 }),
      el('path', { 'class': 'mark mark-vip', d: MARKS.star }),
      wheelchairIcon('mark mark-wc', 'scale(0.78)'),
      wheelchairIcon('mark mark-wcs', 'translate(-2.6 -2.6) scale(0.42)'),
      el('path', { 'class': 'mark mark-x', d: MARKS.x }),
      el('g', { 'class': 'mark mark-hold' }, [el('circle', { cx: 0, cy: 0, r: 2.8 }), el('path', { d: MARKS.hand })]),
      el('path', { 'class': 'mark mark-check', d: MARKS.check })
    ]);
    g.appendChild(body);
    if (withText) g.appendChild(el('text', { 'class': 'num', x: 0, y: 0.3 }, String(s.number)));
    return g;
  }
  function paint(entry) {
    var s = entry.s, st = uiState(s), g = entry.g;
    g.setAttribute('class', 'sp-seat ' + st + ' ' + s.type);
    g.setAttribute('aria-checked', st === 'selected' ? 'true' : 'false');
    g.setAttribute('aria-disabled', (st === 'held' || st === 'sold' || locked) ? 'true' : 'false');
    g.setAttribute('aria-label', describe(s));
    /* the same words as a hover tooltip: an SVG title inside the drawing, which is aria-hidden so it is not read twice */
    if (!entry.tip) {
      var body = g.firstChild;
      entry.tip = el('title', {});
      body.setAttribute('aria-hidden', 'true');
      body.insertBefore(entry.tip, body.firstChild);
    }
    entry.tip.textContent = describe(s);
  }

  function rowLabelNode(first, last, label) {
    var out = [];
    [[first, -1], [last, 1]].forEach(function (pair) {
      var s = pair[0], dir = pair[1], a = -(s.rot || 0) * Math.PI / 180;     /* a = angle of the row tangent at the seat */
      var x = s.x + dir * 1.15 * Math.cos(a), y = s.y - dir * 1.15 * Math.sin(a);
      out.push(el('text', { 'class': 'rowlabel', x: (x * U).toFixed(1), y: (y * U + 0.3).toFixed(1), 'aria-hidden': 'true' }, label));
    });
    return out;
  }

  function build() {
    var b = data.layout.bounds || { min_x: -5, max_x: 5, min_y: 2, max_y: 10 };
    var pad = 2.2;
    var stageBottom = Math.min(b.min_y - 1.7, 0.4), stageY = stageBottom - 1.3;     /* the stage sits just in front of the first row */
    var minX = b.min_x - pad, maxX = b.max_x + pad, minY = stageY - 0.8, maxY = b.max_y + 1.6;
    var w = maxX - minX, hgt = maxY - minY;
    svg = el('svg', { role: 'group', 'aria-label': t('seat.map_label'), 'aria-describedby': 'sp-help', 'class': 'sp-svg', focusable: 'false',
      viewBox: [minX * U, minY * U, w * U, hgt * U].join(' ') });
    svg.dataset.w = w; svg.dataset.h = hgt;
    var stageW = Math.max(6, Math.min(w * 0.5, 24));
    /* the venue's own text (hall designer, `front_label`) replaces STAGE / SCREEN; it goes in as a text node, never as markup */
    var stageText = data.layout.front_label || t(data.layout.front === 'screen' ? 'seat.front_screen' : 'seat.front_stage');
    var stageAttrs = { x: 0, y: stageY * U + 7 };
    if (stageText.length > 12) { stageAttrs.textLength = String(Math.round(stageW * U - 14)); stageAttrs.lengthAdjust = 'spacingAndGlyphs'; }
    svg.appendChild(el('g', { 'class': 'sp-stage', 'aria-hidden': 'true' }, [
      el('rect', { x: -stageW * U / 2, y: stageY * U, width: stageW * U, height: 13, rx: 4 }),
      el('text', stageAttrs, stageText)
    ]));
    var layer = el('g', { 'class': 'sp-seats' });
    data.seats.forEach(function (s) {
      var g = seatNode(s, true);
      g.setAttribute('role', 'checkbox');
      g.setAttribute('tabindex', '-1');
      g.setAttribute('data-id', s.id);
      layer.appendChild(g);
      seats[s.id] = { s: s, g: g };
      if (!rows[s.row]) { rows[s.row] = []; rowOrder.push(s.row); }
      rows[s.row].push(s);
    });
    rowOrder.forEach(function (r) {
      rows[r].sort(function (a, c) { return a.number - c.number; });
      rowLabelNode(rows[r][0], rows[r][rows[r].length - 1], r).forEach(function (n) { layer.appendChild(n); });
    });
    svg.appendChild(layer);
    Object.keys(seats).forEach(function (id) { paint(seats[id]); });
    var host = $('seatmap');
    host.textContent = '';
    host.appendChild(svg);
    var first = data.seats.filter(function (s) { return s.status === 'available'; })[0] || data.seats[0];
    setFocusable(first.id);
    fit();
  }

  function applySize() {
    if (!svg) return;
    svg.setAttribute('width', Math.round(svg.dataset.w * scale));
    svg.setAttribute('height', Math.round(svg.dataset.h * scale));
    svg.setAttribute('class', 'sp-svg' + (scale < 22 ? ' compact' : ''));
  }
  function fit() {
    var avail = $('sp-scroll').clientWidth - 18;
    scale = Math.max(22, Math.min(40, avail > 0 ? avail / svg.dataset.w : 28));
    applySize();
  }
  function zoom(f) { scale = Math.max(14, Math.min(60, scale * f)); applySize(); }

  /* ---------------------------------------------------------------- legend and selected list */
  function buildLegend() {
    var ul = $('sp-legend');
    ul.textContent = '';
    var prices = data.prices || {};
    var items = [
      { s: { type: 'standard', status: 'available' }, text: t('seat.st_available') },
      { s: { type: 'standard', status: 'available', sel: 1 }, text: t('seat.st_selected') },
      { s: { type: 'standard', status: 'held' }, text: t('seat.st_held') },
      { s: { type: 'standard', status: 'sold' }, text: t('seat.st_sold') }
    ];
    ['standard', 'vip', 'wheelchair'].forEach(function (ty) {
      if (prices[ty] === undefined) return;
      if (ty === 'standard' && prices.vip === undefined && prices.wheelchair === undefined && !data.pricing) return;
      items.push({ s: { type: ty, status: 'available' }, text: t('seat.type_' + ty) + ' - ' +
        (cardFor(ty) ? priceText({ type: ty }) : KV.money(prices[ty])) });
    });
    items.forEach(function (it) {
      var cls = it.s.sel ? 'selected' : it.s.status;
      var icon = el('svg', { 'class': 'sp-sample', viewBox: '-6 -6 12 12', width: 22, height: 22, 'aria-hidden': 'true', focusable: 'false' });
      var g = seatNode({ x: 0, y: 0, rot: 0, number: '' }, false);
      g.setAttribute('class', 'sp-seat ' + cls + ' ' + it.s.type);
      icon.appendChild(g);
      var li = document.createElement('li');
      li.appendChild(icon);
      li.appendChild(document.createTextNode(' ' + it.text));
      ul.appendChild(li);
    });
  }

  function renderSelected() {
    var ul = $('sp-selected');
    ul.textContent = '';
    if (!selected.length) {
      var none = document.createElement('li');
      none.className = 'muted';
      none.textContent = t('seat.selected_none');
      ul.appendChild(none);
      return;
    }
    selected.slice().sort(bySeatOrder).forEach(function (id) {
      var s = seats[id].s, li = document.createElement('li');
      var name = document.createElement('span');
      name.textContent = seatName(s) + (s.type !== 'standard' ? ' (' + typeName(s) + ')' : '') + ' - ' + categoryPrices(s);
      li.appendChild(name);
      if (!locked) {
        var btn = document.createElement('button');
        btn.type = 'button'; btn.className = 'btn small';
        btn.textContent = t('seat.js_remove');
        btn.setAttribute('aria-label', t('seat.js_remove_seat', { seat: id }));
        btn.addEventListener('click', function () { toggle(id); focusSeat(id); });
        li.appendChild(document.createTextNode(' '));
        li.appendChild(btn);
      }
      ul.appendChild(li);
    });
  }
  function bySeatOrder(a, b) {
    var sa = seats[a].s, sb = seats[b].s;
    return data.seats.indexOf(sa) - data.seats.indexOf(sb);
  }

  /* ---------------------------------------------------------------- selection */
  function toggle(id) {
    var entry = seats[id];
    if (!entry || locked) return;
    var s = entry.s, at = selected.indexOf(id);
    if (at >= 0) {
      selected.splice(at, 1);
      status(t('seat.js_removed', { seat: id }));
    } else {
      if (s.status !== 'available') { status(t('seat.js_unavailable', { seat: id }), true); return; }
      if (selected.length >= maxSeats) { status(t('seat.js_max', { n: maxSeats }), true); return; }
      selected.push(id);
      status(t('seat.js_added', { seat: id }));
    }
    paint(entry);
    renderSelected();
    scheduleQuote();
    notify();
  }

  function scheduleQuote() {
    quoteVal = null;
    clearTimeout(quoteTimer);
    var mine = ++quoteSeq;
    if (!selected.length) return;
    quoteTimer = setTimeout(function () {
      var ids = selected.slice().sort(bySeatOrder);
      KV.api(withQuery(root.dataset.quoteUrl, { seats: ids.join(','), invite: invite })).then(function (r) {
        if (mine !== quoteSeq) return;                         /* the selection changed meanwhile */
        quoteVal = r.ok ? [r.data.subtotal_bani, r.data.buyer_fee_bani, r.data.total_bani] : null;
        if (!r.ok) status(KV.errMsg(r), true);
        notify();
      });
    }, 150);
  }

  /* ---------------------------------------------------------------- keyboard */
  function setFocusable(id) {
    if (focusId && seats[focusId]) seats[focusId].g.setAttribute('tabindex', '-1');
    focusId = id;
    if (seats[id]) seats[id].g.setAttribute('tabindex', '0');
  }
  function focusSeat(id) {
    if (!seats[id]) return;
    setFocusable(id);
    seats[id].g.focus();
  }
  function move(id, key) {
    var s = seats[id].s, list = rows[s.row], i = list.indexOf(s), ri = rowOrder.indexOf(s.row), target = null;
    if (key === 'ArrowLeft') target = list[i - 1];
    else if (key === 'ArrowRight') target = list[i + 1];
    else if (key === 'Home') target = list[0];
    else if (key === 'End') target = list[list.length - 1];
    else if (key === 'ArrowUp' || key === 'ArrowDown') {
      var other = rows[rowOrder[ri + (key === 'ArrowUp' ? -1 : 1)]];
      if (other) target = other.reduce(function (best, c) { return Math.abs(c.x - s.x) < Math.abs(best.x - s.x) ? c : best; });
    }
    return target ? target.id : null;
  }
  function onKey(ev) {
    var g = ev.target.closest ? ev.target.closest('.sp-seat') : null;
    if (!g || !g.getAttribute('data-id')) return;
    var id = g.getAttribute('data-id');
    if (ev.key === ' ' || ev.key === 'Enter' || ev.key === 'Spacebar') { ev.preventDefault(); toggle(id); return; }
    if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].indexOf(ev.key) < 0) return;
    ev.preventDefault();
    var next = move(id, ev.key);
    if (next) focusSeat(next);
  }
  function onClick(ev) {
    var g = ev.target.closest ? ev.target.closest('.sp-seat') : null;
    if (!g || !g.getAttribute('data-id')) return;
    var id = g.getAttribute('data-id');
    setFocusable(id);
    toggle(id);
  }

  /* ---------------------------------------------------------------- loading and polling */
  function applyData(d, first) {
    data = d;
    if (first) {
      build();
      buildLegend();
      status(t('seat.js_counts', { free: d.counts.available, total: d.seat_count }));
      return;
    }
    var lost = [];
    d.seats.forEach(function (s) {
      var entry = seats[s.id];
      if (!entry) return;
      entry.s = s;
      if (selected.indexOf(s.id) >= 0 && s.status !== 'available' && !locked) lost.push(s.id);
    });
    if (lost.length) {
      selected = selected.filter(function (id) { return lost.indexOf(id) < 0; });
      status(lost.map(function (id) { return t('seat.js_taken', { seat: id }); }).join(' '), true);
      renderSelected();
      scheduleQuote();
    }
    Object.keys(seats).forEach(function (id) { paint(seats[id]); });
    if (lost.length) notify();
  }
  function load() {
    var first = !svg;                                          /* the map is drawn once; later loads only update states */
    return KV.api(withQuery(root.dataset.seatsUrl, { invite: invite })).then(function (r) {
      if (!r.ok || !r.data || !r.data.seats) { if (first) status(t('seat.js_load_fail'), true); return; }
      applyData(r.data, first);
    });
  }
  function poll() {
    clearInterval(pollTimer);
    pollTimer = setInterval(function () { if (!document.hidden && !locked) load(); }, POLL_MS);
  }

  /* ---------------------------------------------------------------- the interface event.js uses */
  window.KV_SEATS = {
    selected: function () { return selected.slice(); },
    quote: function () { return quoteVal; },                   /* [subtotal, fee, total] in bani, or null while unknown */
    /* price cards: what each category costs on this seat ({surcharge_bani, prices: {category: bani}, ...}) or null */
    pricing: function (id) { return seats[id] ? cardFor(seats[id].s.type) : null; },
    onChange: function (fn) { listeners.push(fn); },
    refresh: function () { return load(); },
    focus: function () { if (focusId && seats[focusId]) seats[focusId].g.focus(); },
    /* The order exists: seats are held for it. The map stops changing; offer a way back. */
    lock: function (order) {
      locked = true;
      clearInterval(pollTimer);
      if (data) Object.keys(seats).forEach(function (id) { paint(seats[id]); });
      renderSelected();
      status(t('seat.js_held_note'));
      var id = order && (order.order_id || order.id);
      if (id && !$('sp-change')) {
        var b = document.createElement('button');
        b.type = 'button'; b.id = 'sp-change'; b.className = 'btn small';
        b.textContent = t('seat.js_change');
        b.addEventListener('click', function () {
          b.disabled = true;
          KV.api('/api/orders/' + encodeURIComponent(id) + '/cancel', { method: 'POST' }).then(function () { location.reload(); });
        });
        $('sp-selected').parentNode.appendChild(b);
      }
    }
  };

  var host = $('seatmap');
  host.addEventListener('keydown', onKey);
  host.addEventListener('click', onClick);
  $('sp-zoom-in').addEventListener('click', function () { zoom(1.25); });
  $('sp-zoom-out').addEventListener('click', function () { zoom(0.8); });
  $('sp-zoom-fit').addEventListener('click', function () { if (svg) fit(); });
  document.addEventListener('visibilitychange', function () { if (!document.hidden && data && !locked) load(); });
  load().then(poll);
})();
