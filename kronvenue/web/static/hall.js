/* Hall designer: a venue designs the room of a seated event (page /hall/<event id>, kronvenue/ext_hall.py).
   - Shape and numbers (sliders AND number fields) -> POST /api/layout/preview (the server's own generator, nothing saved) ->
     live SVG map. Click or keyboard on a seat cycles standard / VIP / wheelchair / removed; a row or section can be set at once.
   - Save and remove use the layout routes of the API (draft events only). A published event shows its hall read-only with the
     state of every seat. Undo and redo cover the last 30 edits. Confirmations are inside the page (no alert, no confirm).
   - The API key stays in sessionStorage (KV.store). Every text comes from KV.t('hall.*' / 'seat.*') and goes in as text, never
     as markup, so a stage label like <b>x</b> is shown as typed. Needs seatmap.css for the seat shapes (the buyer's own look). */
(function () {
  'use strict';
  var KV = window.KV;
  var root = KV && KV.$('hall');
  if (!root) return;
  var t = KV.t, $ = KV.$, h = KV.h;
  var NS = 'http://www.w3.org/2000/svg';
  var U = 10;                                   /* viewBox units per seat width, as in the buyer's seat picker */
  var CFG = JSON.parse(root.getAttribute('data-config'));
  var EVENT_ID = root.getAttribute('data-event-id');
  var PARAMS = ['rows', 'seats_first_row', 'extra_per_row', 'arc_deg', 'aisles', 'vip_rows', 'wheelchair'];
  var CYCLE = ['standard', 'vip', 'wheelchair', 'blocked'];
  var HISTORY_MAX = 30;

  var ev = null, venue = null;                  /* the event row and the venue, from the dashboard API */
  var readOnly = false, hasLayout = false;
  var D = null;                                 /* the design: kind, params, vip_from, stage, vip and wc (as typed), edits {seat: type} */
  var savedKey = '';                            /* snapshot of the design as last saved */
  var view = null;                              /* what the map shows: {seats, bounds, rows, sections, front, label, fee} */
  var entries = {}, rowsMap = {}, rowOrder = [];/* seat id -> {s, g}; row label -> seats by number */
  var hist = [], histAt = -1;
  var previewSeq = 0, previewTimer = null, retryTimer = null, saving = false, publishing = false;
  var paid = false;                             /* the venue chose "continue as a paid event" for a hall over the free-trial limit */
  var scale = 28, svg = null, fitted = false, lastDims = '', focusId = null, pendingYes = null, pendingBack = null, liveTimer = null;

  /* ---------------------------------------------------------------- small helpers */
  function el(tag, attrs, kids) {
    var n = document.createElementNS(NS, tag);
    Object.keys(attrs || {}).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    [].concat(kids === undefined ? [] : kids).forEach(function (c) {
      n.appendChild(typeof c === 'object' && c !== null ? c : document.createTextNode(String(c)));
    });
    return n;
  }
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function geometry() { return CFG.kinds[D.kind].geometry; }
  function parseMoney(raw) {                    /* the same rule as the wizard's price field: 30, 30,5, 30.50 -> bani */
    var m = /^\s*(\d{1,6})(?:[.,](\d{1,2}))?\s*$/.exec(raw);
    if (!m) return null;
    return parseInt(m[1], 10) * 100 + (m[2] ? parseInt((m[2] + '0').slice(0, 2), 10) : 0);
  }
  function typeName(type) { return type === 'blocked' ? t('hall.type_blocked') : t('seat.type_' + type); }
  function seatName(s) { return t('seat.label', { row: s.row, number: s.number }); }
  function say(text, kind, id) {
    var p = $(id || 'h-save-msg');
    p.textContent = text || '';
    p.className = 'msg' + (kind ? ' ' + kind : '');
  }
  function live(text, soon) {                   /* the polite live region; seat counts are announced after a short pause */
    clearTimeout(liveTimer);
    var go = function () { $('h-live').textContent = ''; setTimeout(function () { $('h-live').textContent = text; }, 30); };
    if (soon) liveTimer = setTimeout(go, 700); else go();
  }
  function fail(text) {
    $('h-loading').hidden = true;
    $('h-err').textContent = text;
  }

  /* ---------------------------------------------------------------- the design (what the controls hold) */
  function defaults(kind) { return Object.assign({}, CFG.kinds[kind].defaults); }
  function newDesign(kind) {
    return { kind: kind, params: defaults(kind), vip_from: 'back', stage: '', vip: '0', wc: '', edits: {} };
  }
  function snap() {
    return JSON.stringify([D.kind, D.params, D.vip_from, D.stage, D.vip.trim(), D.wc.trim(), D.edits]);
  }
  function constrain() {                        /* keep the numbers inside what the server allows (it checks again) */
    var p = D.params, r = CFG.ranges;
    PARAMS.forEach(function (n) { p[n] = clamp(p[n], r[n][0], r[n][1]); });
    p.vip_rows = Math.min(p.vip_rows, p.rows);
    p.wheelchair = Math.min(p.wheelchair, p.seats_first_row);
    p.aisles = Math.min(p.aisles, Math.max(0, p.seats_first_row - 1));
  }
  function writeControls() {
    constrain();
    $('h-kind').value = D.kind;
    var grid = geometry() === 'grid';
    PARAMS.forEach(function (n) {
      var lo = CFG.ranges[n][0], hi = CFG.ranges[n][1];
      if (n === 'vip_rows') hi = Math.min(hi, D.params.rows);
      if (n === 'wheelchair') hi = Math.min(hi, D.params.seats_first_row);
      if (n === 'aisles') hi = Math.min(hi, Math.max(0, D.params.seats_first_row - 1));
      var off = n === 'arc_deg' && grid;
      var rng = $('h-r-' + n), num = $('h-n-' + n);
      rng.min = num.min = String(lo);
      rng.max = num.max = String(hi);
      rng.value = num.value = String(off ? 0 : D.params[n]);
      rng.disabled = num.disabled = off;
      $('h-h-' + n).textContent = off ? t('hall.arc_off') : t('hall.range_hint', { lo: lo, hi: hi });
    });
    $('h-stage').value = D.stage;
    $('h-vipfrom').value = D.vip_from;
    $('h-vip').value = D.vip;
    $('h-wc').value = D.wc;
    renderPrices();
  }

  /* ---------------------------------------------------------------- prices */
  function prices() {
    var std = ev ? ev.price_bani : 0;
    var vip = parseMoney(D.vip), wc = D.wc.trim() === '' ? null : parseMoney(D.wc);
    return { std: std, vip: vip === null ? null : std + vip, vipSur: vip, wc: D.wc.trim() === '' ? std : wc };
  }
  function renderPrices() {
    var p = prices(), vipOk = p.vipSur !== null, wcOk = D.wc.trim() === '' || p.wc !== null;
    $('h-std-price').textContent = t('hall.price_std', { price: KV.money(p.std) });
    $('h-vip-price').textContent = vipOk ? t('hall.vip_price', { price: KV.money(p.vip) }) : '';
    $('h-wc-price').textContent = wcOk ? t('hall.wc_price', { price: KV.money(p.wc) }) : '';
    say(vipOk ? '' : t('hall.js_price_bad'), vipOk ? '' : 'bad', 'h-vip-msg');
    say(wcOk ? '' : t('hall.js_price_bad'), wcOk ? '' : 'bad', 'h-wc-msg');
    $('h-vip').setAttribute('aria-invalid', vipOk ? 'false' : 'true');
    $('h-wc').setAttribute('aria-invalid', wcOk ? 'false' : 'true');
    return vipOk && wcOk;
  }

  /* ---------------------------------------------------------------- history: undo and redo */
  function syncHistory() {
    $('h-undo').disabled = histAt <= 0;
    $('h-redo').disabled = histAt >= hist.length - 1;
  }
  function record() {
    var s = snap();
    if (histAt >= 0 && hist[histAt] === s) { updateDirty(); return; }
    hist = hist.slice(0, histAt + 1);
    hist.push(s);
    if (hist.length > HISTORY_MAX) hist.shift();
    histAt = hist.length - 1;
    syncHistory();
    updateDirty();
  }
  function restore(s) {
    var o = JSON.parse(s);
    D.kind = o[0]; D.params = o[1]; D.vip_from = o[2]; D.stage = o[3]; D.vip = o[4]; D.wc = o[5]; D.edits = o[6];
    writeControls();
    requestPreview(true);
    syncHistory();
    updateDirty();
  }
  function undo() { if (histAt > 0) { histAt--; restore(hist[histAt]); live(t('hall.js_live_undo')); } }
  function redo() { if (histAt < hist.length - 1) { histAt++; restore(hist[histAt]); live(t('hall.js_live_redo')); } }

  /* ---------------------------------------------------------------- the preview (server-side generator, not saved) */
  function body() {
    var b = { kind: D.kind, vip_from: D.vip_from, overrides: D.edits };
    PARAMS.forEach(function (n) { if (!(n === 'arc_deg' && geometry() === 'grid')) b[n] = D.params[n]; });
    if (D.stage.trim()) b.stage_label = D.stage.trim();
    return b;
  }
  function requestPreview(now) {
    clearTimeout(previewTimer);
    clearTimeout(retryTimer);
    $('h-map').setAttribute('aria-busy', 'true');
    previewTimer = setTimeout(doPreview, now ? 0 : 220);
  }
  function doPreview() {
    var mine = ++previewSeq;
    KV.api('/api/layout/preview', { method: 'POST', auth: true, body: body() }).then(function (r) {
      if (mine !== previewSeq) return;          /* a newer request is on its way */
      $('h-map').removeAttribute('aria-busy');
      if (r.status === 401) { KV.store.del(KV.KEY); showLogin(); return; }
      if (r.status === 429) {                   /* too many previews: say so and try again in a moment */
        say(t('hall.js_rate'), 'warn', 'h-status');
        retryTimer = setTimeout(doPreview, 6000);
        return;
      }
      if (!r.ok) { say(KV.errMsg(r), 'bad', 'h-status'); return; }  /* the last good map stays */
      say('', '', 'h-status');
      applyPreview(r.data);
    });
  }
  function applyPreview(d) {
    D.edits = d.layout.overrides || {};         /* the server's canonical edits: the ones that really change something */
    var seats = d.seats.map(function (s) { s.base0 = s.base || s.type; return s; });
    view = { seats: seats, bounds: d.layout.bounds, rows: d.layout.rows, front: d.layout.front, label: d.layout.front_label || '',
             fee: d.flat_fee_bani, sections: d.layout.sections };
    if (d.dropped_overrides && d.dropped_overrides.length) {
      say(t('hall.js_dropped', { n: d.dropped_overrides.length }), 'warn', 'h-status');
    }
    drawMap();
    snapshotAfterPreview();
  }
  function snapshotAfterPreview() {             /* the edits may have been trimmed by the server: keep history in step */
    if (histAt >= 0) hist[histAt] = snap();
    updateDirty();
    renderSummary(true);
  }

  /* ---------------------------------------------------------------- drawing */
  var MARKS = {
    star: 'M2.7 -4 L3.2 -3.1 L4.1 -2.6 L3.2 -2.1 L2.7 -1.2 L2.2 -2.1 L1.3 -2.6 L2.2 -3.1 Z',
    x: 'M-2.4 -2.4 L2.4 2.4 M2.4 -2.4 L-2.4 2.4',
    check: 'M-2.6 0.2 L-0.8 2.3 L2.8 -2.3',
    hand: 'M0 -2.4 V0 L1.5 1',
    wcBody: 'M-0.6 -2 V0.7 H2.2 L3.2 3.1 M-0.6 -0.8 H1.6'
  };
  function wheelchairIcon(cls, tf) {
    return el('g', { 'class': cls, transform: tf || '' }, [
      el('circle', { cx: -0.6, cy: -3.4, r: 0.9, 'class': 'fill' }),
      el('path', { d: MARKS.wcBody }),
      el('path', { d: 'M-2.3 -0.2 A2.9 2.9 0 1 0 1.1 3.6' })
    ]);
  }
  function seatNode(s, withText) {              /* the same shapes as the buyer's picker (seatmap.js) */
    var g = el('g', { 'class': 'sp-seat', transform: 'translate(' + (s.x * U).toFixed(1) + ' ' + (s.y * U).toFixed(1) + ')' });
    g.appendChild(el('g', { transform: s.rot ? 'rotate(' + s.rot + ')' : '' }, [
      el('rect', { 'class': 'hit', x: -5, y: -5, width: 10, height: 10 }),
      el('rect', { 'class': 'ring', x: -4.9, y: -4.9, width: 9.8, height: 9.8, rx: 2.1 }),
      el('rect', { 'class': 'body', x: -4.3, y: -4.3, width: 8.6, height: 8.6, rx: 1.6 }),
      el('path', { 'class': 'mark mark-vip', d: MARKS.star }),
      wheelchairIcon('mark mark-wc', 'scale(0.78)'),
      wheelchairIcon('mark mark-wcs', 'translate(-2.6 -2.6) scale(0.42)'),
      el('path', { 'class': 'mark mark-x', d: MARKS.x }),
      el('g', { 'class': 'mark mark-hold' }, [el('circle', { cx: 0, cy: 0, r: 2.8 }), el('path', { d: MARKS.hand })]),
      el('path', { 'class': 'mark mark-check', d: MARKS.check })
    ]));
    if (withText) g.appendChild(el('text', { 'class': 'num', x: 0, y: 0.3 }, String(s.number)));
    return g;
  }
  function stateOf(s) { return s.status || 'available'; }
  function paint(entry) {
    var s = entry.s, g = entry.g, name = seatName(s);
    if (readOnly) {
      g.setAttribute('class', 'sp-seat readonly ' + stateOf(s) + ' ' + s.type);
      g.setAttribute('aria-label', t('hall.js_seat_state', { seat: name, type: typeName(s.type), state: t('seat.st_' + stateOf(s)) }) +
        ' ' + KV.money(s.price_bani));
      return;
    }
    g.setAttribute('class', 'sp-seat ' + (s.type === 'blocked' ? 'blocked' : 'available ' + s.type));
    g.setAttribute('aria-label', t('hall.js_seat_aria', { seat: name, type: typeName(s.type) }));
  }
  function rowLabelNode(first, last, label) {
    var out = [];
    [[first, -1], [last, 1]].forEach(function (pair) {
      var s = pair[0], dir = pair[1], a = -(s.rot || 0) * Math.PI / 180;
      var x = s.x + dir * 1.15 * Math.cos(a), y = s.y - dir * 1.15 * Math.sin(a);
      out.push(el('text', { 'class': 'rowlabel', x: (x * U).toFixed(1), y: (y * U + 0.3).toFixed(1), 'aria-hidden': 'true' }, label));
    });
    return out;
  }
  function drawMap() {
    var keep = focusId;
    entries = {}; rowsMap = {}; rowOrder = [];
    var xs = view.seats.map(function (s) { return s.x; }), ys = view.seats.map(function (s) { return s.y; });   /* removed seats too: they stay clickable */
    var b = { min_x: Math.min.apply(null, xs), max_x: Math.max.apply(null, xs), min_y: Math.min.apply(null, ys), max_y: Math.max.apply(null, ys) };
    var pad = 2.2, stageBottom = Math.min(b.min_y - 1.7, 0.4), stageY = stageBottom - 1.3;
    var minX = b.min_x - pad, maxX = b.max_x + pad, minY = stageY - 0.8, maxY = b.max_y + 1.6;
    var w = maxX - minX, hgt = maxY - minY;
    svg = el('svg', { role: 'group', 'aria-label': t('hall.map_label'), 'aria-describedby': 'h-map-help', 'class': 'sp-svg', focusable: 'false',
      viewBox: [minX * U, minY * U, w * U, hgt * U].join(' ') });
    svg.setAttribute('data-w', String(w)); svg.setAttribute('data-h', String(hgt));
    var stageW = Math.max(6, Math.min(w * 0.5, 24));
    var text = view.label || t(view.front === 'screen' ? 'seat.front_screen' : 'seat.front_stage');
    var tattrs = { x: 0, y: stageY * U + 7 };
    if (text.length > 12) { tattrs.textLength = String(Math.round(stageW * U - 14)); tattrs.lengthAdjust = 'spacingAndGlyphs'; }
    svg.appendChild(el('g', { 'class': 'sp-stage', 'aria-hidden': 'true' }, [
      el('rect', { x: -stageW * U / 2, y: stageY * U, width: stageW * U, height: 13, rx: 4 }),
      el('text', tattrs, text)                /* a text node: a label like <b>x</b> is shown as typed */
    ]));
    var layer = el('g', { 'class': 'sp-seats' });
    view.seats.forEach(function (s) {
      var g = seatNode(s, true);
      g.setAttribute('role', 'button');
      g.setAttribute('tabindex', '-1');
      g.setAttribute('data-id', s.id);
      layer.appendChild(g);
      entries[s.id] = { s: s, g: g };
      if (!rowsMap[s.row]) { rowsMap[s.row] = []; rowOrder.push(s.row); }
      rowsMap[s.row].push(s);
    });
    rowOrder.forEach(function (r) {
      rowsMap[r].sort(function (a, c) { return a.number - c.number; });
      rowLabelNode(rowsMap[r][0], rowsMap[r][rowsMap[r].length - 1], r).forEach(function (n) { layer.appendChild(n); });
    });
    svg.appendChild(layer);
    Object.keys(entries).forEach(function (id) { paint(entries[id]); });
    var host = $('h-map');
    host.textContent = '';
    host.appendChild(svg);
    var first = (keep && entries[keep]) ? keep : view.seats[0].id;
    setFocusable(first);
    /* the first map, and any map of a different size, is fitted to the box; a redraw of the same room keeps the venue's own zoom */
    var dims = Math.round(w * 10) + 'x' + Math.round(hgt * 10);
    if (!fitted || dims !== lastDims) { fit(); fitted = $('h-scroll').clientWidth > 0; } else applySize();
    lastDims = dims;
    fillTargets();
  }
  function applySize() {
    if (!svg) return;
    svg.setAttribute('width', Math.round(svg.getAttribute('data-w') * scale));
    svg.setAttribute('height', Math.round(svg.getAttribute('data-h') * scale));
    svg.setAttribute('class', 'sp-svg' + (scale < 22 ? ' compact' : ''));
  }
  function fit() {
    if (!svg) return;
    var avail = $('h-scroll').clientWidth - 18;
    scale = clamp(avail > 0 ? avail / svg.getAttribute('data-w') : 28, 22, 40);
    applySize();
  }
  function zoom(f) { scale = clamp(scale * f, 14, 60); applySize(); }

  /* ---------------------------------------------------------------- legend, summary, warnings */
  function counts() {
    var c = { standard: 0, vip: 0, wheelchair: 0, blocked: 0, available: 0, held: 0, sold: 0 };
    if (!view) return c;
    view.seats.forEach(function (s) { c[s.type]++; if (readOnly) c[stateOf(s)]++; });
    return c;
  }
  function seatCount(c) { return c.standard + c.vip + c.wheelchair; }
  function buildLegend(c) {
    var ul = $('h-legend');
    ul.textContent = '';
    var items = readOnly
      ? [['available', 'standard', t('seat.st_available')], ['held', 'standard', t('seat.st_held')], ['sold', 'standard', t('seat.st_sold')]]
      : [];
    ['standard', 'vip', 'wheelchair'].forEach(function (ty) {
      if (readOnly && !c[ty]) return;
      items.push([readOnly ? 'available' : 'available', ty, typeName(ty) + ': ' + c[ty]]);
    });
    if (!readOnly) items.push(['blocked', 'blocked', typeName('blocked') + ': ' + c.blocked]);
    items.forEach(function (it) {
      var icon = el('svg', { 'class': 'sp-sample', viewBox: '-6 -6 12 12', width: 22, height: 22, 'aria-hidden': 'true', focusable: 'false' });
      var g = seatNode({ x: 0, y: 0, rot: 0, number: '' }, false);
      g.setAttribute('class', 'sp-seat ' + (it[0] === 'blocked' ? 'blocked' : it[0] + ' ' + it[1]));
      icon.appendChild(g);
      var li = document.createElement('li');
      li.appendChild(icon);
      li.appendChild(document.createTextNode(' ' + it[2]));
      ul.appendChild(li);
    });
  }
  function note(kind, head, text, extra) {
    var d = h('div', { 'class': 'hall-note ' + kind }, [h('strong', {}, head)]);
    if (text) d.appendChild(h('p', {}, text));
    if (extra) d.appendChild(extra);
    return d;
  }
  function trialIssue(n) {
    /* a free-entry event (price 0) never takes a trial slot, so the trial cap does not apply to it */
    return !!(ev && venue && ev.status === 'draft' && ev.price_bani > 0 && n > CFG.free_max && venue.free_events_left > 0);
  }
  function renderSummary(announce) {
    var c = counts(), n = seatCount(c), p = prices();
    buildLegend(c);
    $('h-total').textContent = t('hall.sum_seats', { n: n });
    var lines = $('h-lines');
    lines.textContent = '';
    if (readOnly) {
      lines.appendChild(h('li', {}, [h('span', {}, t('hall.js_state_h')), h('span', {}, t('hall.js_state_counts', { free: c.available, held: c.held, sold: c.sold }))]));
    }
    var total = 0;
    ['standard', 'vip', 'wheelchair'].forEach(function (ty) {
      var each = ty === 'standard' ? p.std : ty === 'vip' ? p.vip : p.wc;
      if (!c[ty]) return;
      if (readOnly) {                         /* the saved price of this type (every seat of a type costs the same) */
        each = view.seats.filter(function (s) { return s.type === ty; })[0].price_bani;
      }
      if (each !== null) total += each * c[ty];
      lines.appendChild(h('li', {}, [h('span', {}, t('hall.sum_line', { type: typeName(ty), n: c[ty], price: each === null ? '-' : KV.money(each) })),
                                     h('span', {}, each === null ? '-' : KV.money(each * c[ty]))]));
    });
    if (!readOnly && c.blocked) lines.appendChild(h('li', {}, [h('span', {}, t('hall.sum_removed', { n: c.blocked })), h('span', {}, '')]));
    lines.appendChild(h('li', {}, [h('span', {}, t('hall.sum_sum')), h('strong', {}, KV.money(total))]));
    $('h-cap').textContent = venue && venue.capacity ? t('hall.sum_capacity', { n: venue.capacity }) : '';
    renderWarnings(n);
    if (announce) live(t('hall.js_live_counts', { n: n, standard: c.standard, vip: c.vip, wheelchair: c.wheelchair, removed: c.blocked }), true);
  }
  function renderWarnings(n) {
    var box = $('h-warn');
    box.textContent = '';
    var cap = venue && venue.capacity;
    var over = !!(cap && n > cap);
    if (over) box.appendChild(note('bad', t('hall.js_w_venue', { n: n, cap: cap }), ''));
    var trial = trialIssue(n);
    if (!trial) paid = false;
    if (trial && !over) {
      var fee = KV.money(view ? view.fee : 0);
      if (!paid) {
        var yes = h('button', { type: 'button', 'class': 'btn', id: 'h-paid-yes' }, t('hall.js_w_trial_paid'));
        yes.addEventListener('click', function () { paid = true; renderWarnings(n); updatePublish(); $('h-paid-no').focus(); });
        box.appendChild(note('warn', t('hall.js_w_trial_h', { max: CFG.free_max }),
          t('hall.js_w_trial_p', { max: CFG.free_max, n: n, left: venue.free_events_left, fee: fee }), yes));
      } else {
        var no = h('button', { type: 'button', 'class': 'btn small', id: 'h-paid-no' }, t('hall.js_w_trial_unpaid'));
        no.addEventListener('click', function () { paid = false; renderWarnings(n); updatePublish(); $('h-paid-yes').focus(); });
        box.appendChild(note('ok', t('hall.js_w_trial_h', { max: CFG.free_max }), t('hall.js_w_trial_paid_on', { fee: fee }), no));
      }
    }
    $('h-save').disabled = readOnly || saving || over || n < 1;
    updatePublish();
  }

  /* ---------------------------------------------------------------- editing seats */
  function setFocusable(id) {
    if (focusId && entries[focusId]) entries[focusId].g.setAttribute('tabindex', '-1');
    focusId = id;
    if (entries[id]) entries[id].g.setAttribute('tabindex', '0');
  }
  function focusSeat(id) { if (entries[id]) { setFocusable(id); entries[id].g.focus(); } }
  function setType(id, type) {
    var e = entries[id];
    if (!e || e.s.type === type) return false;
    e.s.type = type;
    if (type === e.s.base0) delete D.edits[id]; else D.edits[id] = type;
    paint(e);
    return true;
  }
  function cycle(id) {
    var e = entries[id];
    if (!e || readOnly) return;
    var next = CYCLE[(CYCLE.indexOf(e.s.type) + 1) % CYCLE.length];
    setType(id, next);
    record();
    renderSummary(false);
    live(t('hall.js_live_seat', { seat: seatName(e.s), type: typeName(next) }) + ' ' +
         t('hall.js_live_counts', (function (c) { return { n: seatCount(c), standard: c.standard, vip: c.vip, wheelchair: c.wheelchair, removed: c.blocked }; })(counts())));
  }
  function move(id, key) {
    var s = entries[id].s, list = rowsMap[s.row], i = list.indexOf(s), ri = rowOrder.indexOf(s.row), target = null;
    if (key === 'ArrowLeft') target = list[i - 1];
    else if (key === 'ArrowRight') target = list[i + 1];
    else if (key === 'Home') target = list[0];
    else if (key === 'End') target = list[list.length - 1];
    else if (key === 'ArrowUp' || key === 'ArrowDown') {
      var other = rowsMap[rowOrder[ri + (key === 'ArrowUp' ? -1 : 1)]];
      if (other) target = other.reduce(function (best, c) { return Math.abs(c.x - s.x) < Math.abs(best.x - s.x) ? c : best; });
    }
    return target ? target.id : null;
  }
  function onKey(e) {
    var g = e.target.closest ? e.target.closest('.sp-seat') : null;
    if (!g || !g.getAttribute('data-id')) return;
    var id = g.getAttribute('data-id');
    if (e.key === ' ' || e.key === 'Enter' || e.key === 'Spacebar') { e.preventDefault(); cycle(id); return; }
    if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].indexOf(e.key) < 0) return;
    e.preventDefault();
    var next = move(id, e.key);
    if (next) focusSeat(next);
  }
  function onClick(e) {
    var g = e.target.closest ? e.target.closest('.sp-seat') : null;
    if (!g || !g.getAttribute('data-id')) return;
    var id = g.getAttribute('data-id');
    setFocusable(id);
    cycle(id);
  }
  function fillTargets() {                      /* rows and sections the map has now */
    var sel = $('h-target'), old = sel.value;
    sel.textContent = '';
    rowOrder.forEach(function (r) { sel.appendChild(h('option', { value: 'row:' + r }, t('hall.target_row', { row: r }))); });
    var secs = {};
    view.seats.forEach(function (s) { secs[s.section] = true; });
    Object.keys(secs).sort(function (a, b) { return a - b; }).forEach(function (n) {
      sel.appendChild(h('option', { value: 'sec:' + n }, t('hall.target_section', { n: n })));
    });
    if (old && [].some.call(sel.options, function (o) { return o.value === old; })) sel.value = old;
  }
  function applyBulk() {
    if (readOnly || !view) return;
    var target = $('h-target').value, type = $('h-bulk-type').value, n = 0;
    if (!target) return;
    var kind = target.split(':')[0], key = target.slice(4);
    view.seats.forEach(function (s) {
      var hit = kind === 'row' ? s.row === key : String(s.section) === key;
      if (hit && setType(s.id, type)) n++;
    });
    record();
    renderSummary(false);
    var label = kind === 'row' ? t('hall.target_row', { row: key }) : t('hall.target_section', { n: key });
    live(t('hall.js_live_bulk', { target: label, n: n, type: typeName(type) }));
  }

  /* ---------------------------------------------------------------- in-page confirmation (no alert, no confirm) */
  function ask(text, onYes, back) {
    $('h-confirm-q').textContent = text;
    pendingYes = onYes;
    pendingBack = back || null;
    $('h-confirm').hidden = false;
    $('h-confirm').focus();
  }
  function closeAsk(restore) {
    $('h-confirm').hidden = true;
    pendingYes = null;
    var b = pendingBack;
    pendingBack = null;
    if (restore && b) b.focus();
  }

  /* ---------------------------------------------------------------- save, remove, publish */
  function dirty() { return !hasLayout || savedKey !== snap(); }
  function updateDirty() {
    if (readOnly) return;
    if (!hasLayout) say(t('hall.js_no_layout'), '');
    else if (savedKey === snap()) say(t('hall.clean'), '');
    else say(t('hall.dirty'), 'warn');
    updatePublish();
  }
  function save() {
    if (saving || readOnly) return;
    if (!renderPrices()) { $('h-vip').focus(); return; }
    var p = prices(), b = body();
    b.vip_surcharge_bani = p.vipSur;
    if (D.wc.trim() !== '') b.wheelchair_bani = p.wc;
    saving = true;
    KV.busy($('h-save'), true);
    say(t('hall.js_saving'), '');
    KV.api('/api/events/' + encodeURIComponent(EVENT_ID) + '/layout', { method: 'POST', auth: true, body: b }).then(function (r) {
      saving = false;
      KV.busy($('h-save'), false);
      if (r.status === 401) { KV.store.del(KV.KEY); showLogin(); return; }
      if (!r.ok) { say(t('hall.js_save_fail') + ' ' + KV.errMsg(r), 'bad'); return; }
      hasLayout = true;
      Object.assign(ev, r.data.event || {});
      savedKey = snap();
      var n = r.data.layout.seat_count;
      say(t('hall.js_saved', { n: n }), 'ok');
      KV.toast(t('hall.js_saved', { n: n }), 'ok');
      live(t('hall.js_saved', { n: n }));
      renderSummary(false);
      updatePublish();
    });
  }
  function removeLayout() {
    KV.api('/api/events/' + encodeURIComponent(EVENT_ID) + '/layout', { method: 'DELETE', auth: true }).then(function (r) {
      if (r.status === 401) { KV.store.del(KV.KEY); showLogin(); return; }
      if (!r.ok) { say(KV.errMsg(r), 'bad'); return; }
      hasLayout = false; savedKey = '';
      say(t('hall.js_removed'), 'ok');
      live(t('hall.js_removed'));
      updatePublish();
      $('h-remove').hidden = true;
      $('h-save').focus();
    });
  }
  function updatePublish() {
    var box = $('h-publish');
    var n = view ? seatCount(counts()) : 0;
    var ready = !readOnly && hasLayout && savedKey === snap() && ev && ev.status === 'draft';
    var blocked = ready && trialIssue(n) && !paid;     /* over the free-trial limit: choose a paid event (or a smaller hall) first */
    box.hidden = !ready || blocked;
    $('h-remove').hidden = readOnly || !hasLayout;
    if (!ready || blocked) return;
    var asPaid = paid && trialIssue(n);
    $('h-publish-h').textContent = t('hall.js_publish_h');
    $('h-publish-p').textContent = asPaid ? t('hall.js_w_paid_note', { fee: KV.money(view ? view.fee : 0), n: n }) : t('hall.js_publish_p');
    var btn = $('h-publish-btn');
    btn.textContent = asPaid ? t('hall.js_publish_paid') : t('hall.js_publish');
    btn.disabled = publishing;
  }
  function publish() {
    var n = seatCount(counts()), asPaid = paid && trialIssue(n);
    publishing = true;
    KV.busy($('h-publish-btn'), true);
    say(t('hall.js_publishing'), '');
    KV.api('/api/events/' + encodeURIComponent(EVENT_ID) + '/publish', { method: 'POST', auth: true, body: asPaid ? { paid: true } : undefined })
      .then(function (r) {
        publishing = false;
        KV.busy($('h-publish-btn'), false);
        if (r.status === 401) { KV.store.del(KV.KEY); showLogin(); return; }
        if (!r.ok) { say(t('hall.js_publish_fail') + ' ' + KV.errMsg(r), 'bad'); return; }
        KV.toast(t('hall.js_published'), 'ok');
        start();                                 /* reload the page state: the event is published now, so the hall is read-only */
      });
  }

  /* ---------------------------------------------------------------- loading */
  function showLogin() {
    $('h-loading').hidden = true;
    $('h-main').hidden = true;
    $('h-login').hidden = false;
  }
  function eventLine() {
    var line = $('h-event');
    line.textContent = '';
    line.appendChild(h('strong', {}, ev.title));
    line.appendChild(h('span', { 'class': 'pill ' + ev.status }, t('status.' + ev.status)));
    line.appendChild(h('span', {}, KV.when(ev.starts_at)));
    line.appendChild(h('span', {}, t('hall.js_event_price', { price: KV.money(ev.price_bani) })));
  }
  function fromLayout(lay) {                    /* the design a saved layout was made with */
    var L = lay.layout, p = L.params || {};
    var d = newDesign(lay.kind);
    PARAMS.forEach(function (n) { if (typeof p[n] === 'number') d.params[n] = p[n]; });
    d.vip_from = p.vip_from === 'front' ? 'front' : 'back';
    d.stage = L.front_label || '';
    d.edits = Object.assign({}, L.overrides || {});
    var pr = lay.prices || {}, std = ev.price_bani;
    var sur = pr.vip !== undefined ? pr.vip - std : 0;
    d.vip = bani(sur);
    d.wc = pr.wheelchair !== undefined && pr.wheelchair !== std ? bani(pr.wheelchair) : '';
    return d;
  }
  function bani(n) {                            /* 1550 -> "15,50" (Romanian) or "15.50", the way the venue types it */
    var s = Math.floor(n / 100) + (n % 100 ? (document.documentElement.lang === 'en' ? '.' : ',') + ('0' + (n % 100)).slice(-2) : '');
    return s;
  }
  function start() {
    $('h-err').textContent = '';
    if (!KV.store.get(KV.KEY)) { showLogin(); return; }
    $('h-login').hidden = true;
    KV.api('/api/venues/me/dashboard', { auth: true }).then(function (r) {
      if (r.status === 401) { KV.store.del(KV.KEY); showLogin(); return null; }
      if (!r.ok) { fail(KV.errMsg(r)); return null; }
      var row = r.data.events.filter(function (x) { return x.event.id === EVENT_ID; })[0];
      if (!row) { fail(t('hall.js_not_found')); return null; }
      venue = r.data.venue; ev = row.event;
      return KV.api('/api/events/' + encodeURIComponent(EVENT_ID) + '/layout', { auth: true });
    }).then(function (r) {
      if (!r) return;
      if (r.status === 401) { KV.store.del(KV.KEY); showLogin(); return; }
      var lay = r.ok ? r.data : null;
      hasLayout = !!lay;
      readOnly = ev.status !== 'draft';
      eventLine();
      $('h-loading').hidden = true;
      $('h-main').hidden = false;
      $('h-side').hidden = readOnly;
      $('h-bulk').hidden = readOnly;
      $('h-undo').hidden = $('h-redo').hidden = readOnly;
      $('h-actions').hidden = readOnly;
      $('h-save-msg').hidden = readOnly;
      var ro = $('h-ro');
      ro.hidden = !readOnly;
      if (readOnly) ro.textContent = !lay ? t('hall.js_ro_none') : ev.status === 'cancelled' ? t('hall.js_ro_cancelled') : t('hall.js_ro_published');
      paid = false;
      if (readOnly) {
        $('h-sumcard').hidden = !lay;
        $('h-mapcard').hidden = !lay;
        if (!lay) return;
        view = { seats: lay.seats.map(function (s) { s.base0 = s.type; return s; }), bounds: lay.layout.bounds, rows: lay.layout.rows,
                 front: lay.layout.front, label: lay.layout.front_label || '', fee: 0, sections: lay.layout.sections };
        D = fromLayout(lay);
        drawMap();
        renderSummary(true);
        fit();
        return;
      }
      $('h-sumcard').hidden = false;
      $('h-mapcard').hidden = false;
      D = lay ? fromLayout(lay) : newDesign('straight');
      savedKey = lay ? snap() : '';
      hist = []; histAt = -1;
      writeControls();
      record();
      requestPreview(true);
    });
  }

  /* ---------------------------------------------------------------- wiring */
  PARAMS.forEach(function (n) {
    var rng = $('h-r-' + n), num = $('h-n-' + n);
    function apply(v) {
      if (isNaN(v)) return;
      D.params[n] = v;
      constrain();
      updateRanges(n);
      requestPreview(false);
      updateDirty();
    }
    rng.addEventListener('input', function () { num.value = rng.value; apply(parseInt(rng.value, 10)); });
    rng.addEventListener('change', record);
    num.addEventListener('input', function () { var v = parseInt(num.value, 10); if (!isNaN(v)) { rng.value = String(clamp(v, +num.min, +num.max)); apply(v); } });
    num.addEventListener('change', function () {
      var v = parseInt(num.value, 10);
      if (isNaN(v)) v = D.params[n];
      D.params[n] = v; constrain(); writeControls(); requestPreview(false); record();
    });
  });
  function updateRanges(changed) {              /* vip rows, wheelchair spaces and aisles depend on rows and seats in the first row */
    ['vip_rows', 'wheelchair', 'aisles'].forEach(function (n) {
      var hi = CFG.ranges[n][1];
      if (n === 'vip_rows') hi = Math.min(hi, D.params.rows);
      if (n === 'wheelchair') hi = Math.min(hi, D.params.seats_first_row);
      if (n === 'aisles') hi = Math.min(hi, Math.max(0, D.params.seats_first_row - 1));
      $('h-r-' + n).max = $('h-n-' + n).max = String(hi);
      if (n !== changed) $('h-r-' + n).value = $('h-n-' + n).value = String(D.params[n]);
      $('h-h-' + n).textContent = t('hall.range_hint', { lo: CFG.ranges[n][0], hi: hi });
    });
  }
  $('h-kind').addEventListener('change', function () {
    D.kind = $('h-kind').value;
    D.params = defaults(D.kind);
    writeControls();
    requestPreview(true);
    record();
  });
  $('h-vipfrom').addEventListener('change', function () { D.vip_from = $('h-vipfrom').value; requestPreview(true); record(); });
  $('h-stage').addEventListener('input', function () { D.stage = $('h-stage').value; requestPreview(false); updateDirty(); });
  $('h-stage').addEventListener('change', record);
  ['h-vip', 'h-wc'].forEach(function (id) {
    $(id).addEventListener('input', function () {
      if (id === 'h-vip') D.vip = $(id).value; else D.wc = $(id).value;
      renderPrices();
      renderSummary(false);
      updateDirty();
    });
    $(id).addEventListener('change', record);
  });
  var host = $('h-map');
  host.addEventListener('keydown', onKey);
  host.addEventListener('click', onClick);
  $('h-zoom-in').addEventListener('click', function () { zoom(1.25); });
  $('h-zoom-out').addEventListener('click', function () { zoom(0.8); });
  $('h-zoom-fit').addEventListener('click', fit);
  $('h-undo').addEventListener('click', undo);
  $('h-redo').addEventListener('click', redo);
  $('h-apply').addEventListener('click', applyBulk);
  $('h-reset').addEventListener('click', function () {
    var n = Object.keys(D.edits).length;
    if (!n) { live(t('hall.js_reset_none')); say(t('hall.js_reset_none'), '', 'h-status'); return; }
    ask(t('hall.js_reset_q', { n: n }), function () {
      D.edits = {};
      record();
      requestPreview(true);
      live(t('hall.js_live_reset'));
    }, $('h-reset'));
  });
  $('h-save').addEventListener('click', save);
  $('h-remove').addEventListener('click', function () {
    ask(t('hall.js_remove_q', { n: ev ? ev.capacity : 0 }), removeLayout, $('h-remove'));
  });
  $('h-publish-btn').addEventListener('click', function () {
    var n = seatCount(counts()), asPaid = paid && trialIssue(n);
    if (dirty()) { say(t('hall.js_publish_save_first'), 'warn'); return; }
    ask(asPaid ? t('hall.js_publish_q_paid', { title: ev.title, fee: KV.money(view ? view.fee : 0) }) : t('hall.js_publish_q', { title: ev.title }),
        publish, $('h-publish-btn'));
  });
  $('h-confirm-yes').addEventListener('click', function () { var go = pendingYes; closeAsk(false); if (go) go(); });
  $('h-confirm-no').addEventListener('click', function () { closeAsk(true); });
  $('h-confirm').addEventListener('keydown', function (e) { if (e.key === 'Escape') { e.preventDefault(); closeAsk(true); } });
  root.addEventListener('keydown', function (e) {
    if (readOnly || !(e.ctrlKey || e.metaKey) || !e.target.closest || !e.target.closest('#h-scroll')) return;
    var k = e.key.toLowerCase();
    if (k === 'z' && !e.shiftKey) { e.preventDefault(); undo(); }
    else if (k === 'y' || (k === 'z' && e.shiftKey)) { e.preventDefault(); redo(); }
  });
  start();
})();
