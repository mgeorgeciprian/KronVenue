/* /prices: the venue's price cards (with a live resolved-price grid), the format and card of each event, and the holiday list.
   The server checks and resolves everything (kronvenue/price_rules.py); this page only edits and shows. Text only (h()). */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$, h = KV.h, lang = KV.lang;
  var TABS = ['cards', 'events', 'holidays'];
  var state = { cards: [], tpl: null, events: [], holidays: [], editing: null };

  /* ---------------------------------------------------------------- money and percent as the venue types them */
  function toUnits(s, neg) {            /* '37,50' -> 3750 ; null when it is not a number with at most 2 decimals */
    s = String(s === undefined || s === null ? '' : s).trim().replace(/\s/g, '').replace(',', '.');
    if (!(neg ? /^[-+]?\d{1,7}(\.\d{1,2})?$/ : /^\d{1,7}(\.\d{1,2})?$/).test(s)) return null;
    var minus = s.charAt(0) === '-'; s = s.replace(/^[-+]/, '');
    var p = s.split('.'), v = parseInt(p[0], 10) * 100 + (p[1] ? parseInt((p[1] + '0').slice(0, 2), 10) : 0);
    return minus ? -v : v;
  }
  function fromUnits(v) {
    if (v === null || v === undefined || v === '') return '';
    var minus = v < 0, a = Math.abs(v), s = Math.floor(a / 100) + (a % 100 ? '.' + ('0' + (a % 100)).slice(-2) : '');
    return (minus ? '-' : '') + (lang === 'ro' ? s.replace('.', ',') : s);
  }
  function money(b) { return b === 0 ? t('common.free') : KV.money(b); }
  function slug(s) {
    var k = String(s || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
    if (!/^[a-z]/.test(k)) k = 'x' + k;
    return k.slice(0, 24);
  }
  function label(o) { return o['label_' + lang] || o.label_ro || o.key; }

  /* ---------------------------------------------------------------- login, tabs */
  function showLogin(msg) { $('board').hidden = true; $('login').hidden = false; $('login-err').textContent = msg || ''; }
  function api(path, opts) {
    opts = opts || {}; opts.auth = true;
    return KV.api(path, opts).then(function (r) {
      if (r.status === 401) { KV.store.del(KV.KEY); showLogin(t('js.key_bad')); }
      return r;
    });
  }
  function selectTab(name) {
    TABS.forEach(function (n) {
      var tab = $('tab-' + n), on = n === name;
      tab.setAttribute('aria-selected', on ? 'true' : 'false'); tab.tabIndex = on ? 0 : -1;
      $('panel-' + n).hidden = !on;
    });
  }
  TABS.forEach(function (n, i) {
    var tab = $('tab-' + n);
    tab.addEventListener('click', function () { selectTab(n); });
    tab.addEventListener('keydown', function (e) {
      var d = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
      if (!d) return;
      e.preventDefault();
      var next = TABS[(i + d + TABS.length) % TABS.length];
      selectTab(next); $('tab-' + next).focus();
    });
  });

  function load() {
    $('board-err').textContent = '';
    if (!KV.store.get(KV.KEY)) { showLogin(''); return; }
    Promise.all([api('/api/price-cards'), api('/api/price-cards/template'), api('/api/prices/events'), api('/api/prices/holidays')])
      .then(function (rs) {
        if (rs.some(function (r) { return r.status === 401; })) return;
        var bad = rs.filter(function (r) { return !r.ok; })[0];
        if (bad) { $('board-err').textContent = KV.errMsg(bad); return; }
        state.cards = rs[0].data.cards; state.tpl = rs[1].data; state.events = rs[2].data.events; state.holidays = rs[3].data.holidays;
        $('login').hidden = true; $('board').hidden = false;
        drawCards(); drawEvents(); drawHolidays();
      });
  }

  /* ---------------------------------------------------------------- cards: list */
  function drawCards() {
    var p = $('panel-cards');
    p.textContent = '';
    if (state.editing) { p.appendChild(editor(state.editing)); return; }
    p.appendChild(h('h2', {}, t('price.ui_cards_h')));
    var newTpl = h('button', { type: 'button', 'class': 'btn primary' }, t('price.ui_new_tpl'));
    var newEmpty = h('button', { type: 'button', 'class': 'btn' }, t('price.ui_new_empty'));
    newTpl.addEventListener('click', function () { open(JSON.parse(JSON.stringify(state.tpl.card))); });
    newEmpty.addEventListener('click', function () {
      var c = JSON.parse(JSON.stringify(state.tpl.card));
      c.name = ''; c.formats = {}; c.bands = []; c.day_rules = [];
      open(c);
    });
    p.appendChild(h('p', {}, [newTpl, newEmpty]));
    if (!state.cards.length) { p.appendChild(h('p', { 'class': 'muted' }, t('price.ui_no_cards'))); return; }
    var ul = h('ul', { 'class': 'plain pc-list' });
    state.cards.forEach(function (c) {
      var edit = h('button', { type: 'button', 'class': 'btn small' }, t('price.ui_edit'));
      var copy = h('button', { type: 'button', 'class': 'btn small' }, t('price.ui_copy'));
      var del = h('button', { type: 'button', 'class': 'btn small' }, t('price.ui_delete'));
      edit.addEventListener('click', function () { open(JSON.parse(JSON.stringify(c))); });
      copy.addEventListener('click', function () {
        var d = JSON.parse(JSON.stringify(c)); delete d.id; d.name = t('price.ui_copy_of', { name: c.name }).slice(0, 80); open(d);
      });
      del.addEventListener('click', function () {
        KV.busy(del, true);
        api('/api/price-cards/' + encodeURIComponent(c.id), { method: 'DELETE' }).then(function (r) {
          KV.busy(del, false);
          if (!r.ok) { KV.toast(KV.errMsg(r), 'bad'); return; }
          KV.toast(t('price.ui_deleted'), 'ok'); load();
        });
      });
      var fm = Object.keys(c.formats).map(function (f) { return f + ' ' + KV.money(c.formats[f]); }).join(' · ');
      ul.appendChild(h('li', { 'class': 'card' }, [
        h('h3', {}, c.name),
        h('p', { 'class': 'muted' }, [fm || t('price.ui_base_only', { price: KV.money(c.default_base_bani) })]),
        h('p', { 'class': 'muted' }, t('price.ui_card_sum', { bands: c.bands.length, rules: c.day_rules.length, cats: c.categories.length, events: c.used_by })),
        h('p', {}, c.used_by ? [edit, copy] : [edit, copy, del])]));
    });
    p.appendChild(ul);
  }
  function open(card) { state.editing = card; drawCards(); var f = $('pc-name'); if (f) f.focus(); }

  /* ---------------------------------------------------------------- cards: the editor */
  var previewTimer = null, previewSeq = 0, rowsBox = {};
  function input(id, lbl, value, attrs) {
    var a = { id: id, type: 'text', value: value === undefined || value === null ? '' : String(value) };
    Object.keys(attrs || {}).forEach(function (k) { a[k] = attrs[k]; });
    var el = h('input', a);
    return { el: el, box: h('div', { 'class': 'field' }, [h('label', { 'for': id }, lbl), el]) };
  }
  function select(id, lbl, options, value, field) {
    var el = h('select', { id: id, 'data-field': field || '' });
    options.forEach(function (o) { el.appendChild(h('option', { value: o[0] }, o[1])); });
    el.value = value;
    return { el: el, box: h('div', { 'class': 'field' }, [h('label', { 'for': id }, lbl), el]) };
  }
  var uid = 0;
  function nid(p) { uid += 1; return p + uid; }
  function adjustOptions() { return [['amount', t('price.ui_mode_amount')], ['percent', t('price.ui_mode_percent')], ['price', t('price.ui_mode_price')]]; }
  function shownValue(mode, v) { return fromUnits(v); }

  function bandRow(b, i) {
    var li = h('li', {}), f = 'bands[' + i + ']';
    var key = input(nid('bk'), t('price.ui_key'), b.key, { 'data-field': f + '.key', maxlength: '24', 'class': 'k' });
    var lro = input(nid('bl'), t('price.ui_label_ro'), b.label_ro, { 'data-field': f + '.label_ro', maxlength: '40', 'class': 'lro' });
    var len = input(nid('bl'), t('price.ui_label_en'), b.label_en, { 'data-field': f + '.label_en', maxlength: '40', 'class': 'len' });
    var from = input(nid('bf'), t('price.ui_from'), b.from || '17:00', { 'data-field': f + '.from', maxlength: '5', inputmode: 'numeric', 'class': 'from', placeholder: 'HH:MM' });
    var to = input(nid('bt'), t('price.ui_to'), b.to || '22:00', { 'data-field': f + '.to', maxlength: '5', inputmode: 'numeric', 'class': 'to', placeholder: 'HH:MM' });
    var mode = select(nid('bm'), t('price.ui_mode'), adjustOptions(), b.mode || 'amount', f + '.mode');
    mode.el.className = 'mode';
    var val = input(nid('bv'), t('price.ui_value'), shownValue(b.mode, b.value || 0), { 'data-field': f + '.value', inputmode: 'decimal', 'class': 'val' });
    [key, lro, len, from, to, mode, val].forEach(function (x) { li.appendChild(x.box); });
    li.appendChild(removeBtn(li));
    autoKey(lro.el, key.el);
    return li;
  }
  function ruleRow(r, i) {
    var li = h('li', {}), f = 'day_rules[' + i + ']';
    var key = input(nid('rk'), t('price.ui_key'), r.key, { 'data-field': f + '.key', maxlength: '24', 'class': 'k' });
    var lro = input(nid('rl'), t('price.ui_label_ro'), r.label_ro, { 'data-field': f + '.label_ro', maxlength: '40', 'class': 'lro' });
    var len = input(nid('rl'), t('price.ui_label_en'), r.label_en, { 'data-field': f + '.label_en', maxlength: '40', 'class': 'len' });
    var days = h('fieldset', { 'class': 'pc-days', 'data-field': f + '.days' }, [h('legend', {}, t('price.ui_days'))]);
    state.tpl.day_tokens.forEach(function (d) {
      var id = nid('rd');
      var cb = h('input', { type: 'checkbox', id: id, value: d });
      if ((r.days || []).indexOf(d) >= 0) cb.checked = true;
      days.appendChild(h('label', { 'for': id }, [cb, t('price.day_' + d)]));
    });
    var mode = select(nid('rm'), t('price.ui_mode'), adjustOptions(), r.mode || 'amount', f + '.mode');
    mode.el.className = 'mode';
    var val = input(nid('rv'), t('price.ui_value'), shownValue(r.mode, r.value || 0), { 'data-field': f + '.value', inputmode: 'decimal', 'class': 'val' });
    [key, lro, len].forEach(function (x) { li.appendChild(x.box); });
    li.appendChild(days);
    [mode, val].forEach(function (x) { li.appendChild(x.box); });
    li.appendChild(removeBtn(li));
    autoKey(lro.el, key.el);
    return li;
  }
  function catRow(c, i) {
    var li = h('li', {}), f = 'categories[' + i + ']';
    var key = input(nid('ck'), t('price.ui_key'), c.key, { 'data-field': f + '.key', maxlength: '24', 'class': 'k' });
    var lro = input(nid('cl'), t('price.ui_label_ro'), c.label_ro, { 'data-field': f + '.label_ro', maxlength: '40', 'class': 'lro' });
    var len = input(nid('cl'), t('price.ui_label_en'), c.label_en, { 'data-field': f + '.label_en', maxlength: '40', 'class': 'len' });
    var mode = select(nid('cm'), t('price.ui_mode'), [['percent', t('price.ui_mode_off')], ['price', t('price.ui_mode_price')]], c.mode || 'percent', f + '.mode');
    mode.el.className = 'mode';
    var val = input(nid('cv'), t('price.ui_value'), fromUnits(c.value || 0), { 'data-field': f + '.value', inputmode: 'decimal', 'class': 'val' });
    var amin = input(nid('ca'), t('price.ui_age_min'), c.age_min, { 'data-field': f + '.age_min', inputmode: 'numeric', maxlength: '3', 'class': 'amin' });
    var amax = input(nid('cb'), t('price.ui_age_max'), c.age_max, { 'data-field': f + '.age_max', inputmode: 'numeric', maxlength: '3', 'class': 'amax' });
    var idc = nid('ci'), cb = h('input', { type: 'checkbox', id: idc, 'class': 'idc', 'data-field': f + '.requires_id_check' });
    cb.checked = !!c.requires_id_check;
    [key, lro, len, mode, val, amin, amax].forEach(function (x) { li.appendChild(x.box); });
    li.appendChild(h('div', { 'class': 'pc-check' }, [cb, h('label', { 'for': idc }, t('price.ui_id_check'))]));
    li.appendChild(removeBtn(li));
    autoKey(lro.el, key.el);
    return li;
  }
  function autoKey(src, key) {          /* a new row's key follows its Romanian label until the venue types a key */
    var manual = !!key.value;
    key.addEventListener('input', function () { manual = true; });
    src.addEventListener('input', function () { if (!manual) key.value = slug(src.value); });
  }
  function removeBtn(li) {
    var b = h('button', { type: 'button', 'class': 'btn small' }, t('price.ui_remove'));
    b.addEventListener('click', function () { var ul = li.parentNode; ul.removeChild(li); renumber(ul); schedulePreview(); });
    return b;
  }
  function renumber(ul) {               /* data-field paths follow the row's position, so a server error lands on the right input */
    var base = ul.getAttribute('data-list');
    Array.prototype.forEach.call(ul.children, function (li, i) {
      li.querySelectorAll('[data-field]').forEach(function (el) {
        el.setAttribute('data-field', el.getAttribute('data-field').replace(/^[a-z_]+\[\d+\]/, base + '[' + i + ']'));
      });
    });
  }
  function rowList(name, items, make, addLabel, blank, max) {
    var ul = h('ul', { 'class': 'plain pc-rows', 'data-list': name });
    items.forEach(function (x, i) { ul.appendChild(make(x, i)); });
    var add = h('button', { type: 'button', 'class': 'btn small' }, addLabel);
    add.addEventListener('click', function () {
      if (ul.children.length >= max) { KV.toast(t('price.ui_max_rows', { n: max }), 'bad'); return; }
      ul.appendChild(make(blank(), ul.children.length)); schedulePreview();
      var first = ul.lastChild.querySelector('input'); if (first) first.focus();
    });
    rowsBox[name] = ul;
    return [ul, h('p', {}, [add])];
  }

  function editor(card) {
    rowsBox = {};
    var wrap = h('div', { 'class': 'pc-cols' });
    var form = h('form', { 'class': 'pc-editor', novalidate: '' });
    form.appendChild(h('h2', {}, card.id ? t('price.ui_edit_h', { name: card.name }) : t('price.ui_new_h')));
    var name = input('pc-name', t('price.ui_name'), card.name, { maxlength: '80', 'data-field': 'name' });
    var base = input('pc-base', t('price.ui_base'), fromUnits(card.default_base_bani), { inputmode: 'decimal', 'data-field': 'default_base_bani' });
    form.appendChild(h('fieldset', {}, [h('legend', {}, t('price.ui_general')), name.box, base.box,
      h('p', { 'class': 'hint' }, t('price.ui_base_hint'))]));
    var fmts = h('fieldset', { 'data-field': 'formats' }, [h('legend', {}, t('price.ui_formats')), h('p', { 'class': 'hint' }, t('price.ui_formats_hint'))]);
    var fl = h('ul', { 'class': 'plain pc-rows' });
    state.tpl.formats.forEach(function (f) {
      var id = 'pcf-' + f, has = Object.prototype.hasOwnProperty.call(card.formats, f);
      fl.appendChild(h('li', {}, [input(id, t('price.ui_format_price', { format: t('price.fmt_' + f) }), has ? fromUnits(card.formats[f]) : '',
        { inputmode: 'decimal', 'data-field': 'formats.' + f, 'data-format': f, placeholder: t('price.ui_format_none') }).box]));
    });
    fmts.appendChild(fl);
    form.appendChild(fmts);
    var bands = rowList('bands', card.bands, bandRow, t('price.ui_add_band'), function () {
      return { key: '', label_ro: '', label_en: '', from: '17:00', to: '22:00', mode: 'amount', value: 0 };
    }, state.tpl.limits.bands);
    form.appendChild(h('fieldset', {}, [h('legend', {}, t('price.ui_bands')), h('p', { 'class': 'hint' }, t('price.ui_bands_hint'))].concat(bands)));
    var rules = rowList('day_rules', card.day_rules, ruleRow, t('price.ui_add_rule'), function () {
      return { key: '', label_ro: '', label_en: '', days: ['tue'], mode: 'percent', value: -2000 };
    }, state.tpl.limits.day_rules);
    form.appendChild(h('fieldset', {}, [h('legend', {}, t('price.ui_rules')), h('p', { 'class': 'hint' }, t('price.ui_rules_hint'))].concat(rules)));
    var cats = rowList('categories', card.categories, catRow, t('price.ui_add_cat'), function () {
      return { key: '', label_ro: '', label_en: '', mode: 'percent', value: 0, requires_id_check: false };
    }, state.tpl.limits.categories);
    form.appendChild(h('fieldset', {}, [h('legend', {}, t('price.ui_cats')), h('p', { 'class': 'hint' }, t('price.ui_cats_hint'))].concat(cats)));
    var err = h('p', { 'class': 'error', id: 'pc-err', role: 'alert' });
    var save = h('button', { type: 'submit', 'class': 'btn primary' }, t('price.ui_save'));
    var cancel = h('button', { type: 'button', 'class': 'btn' }, t('price.ui_cancel'));
    cancel.addEventListener('click', function () { state.editing = null; drawCards(); });
    form.appendChild(err);
    form.appendChild(h('p', {}, [save, cancel]));
    form.addEventListener('input', schedulePreview);
    form.addEventListener('change', schedulePreview);
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      clearMarks(form);
      var built = build(form);
      if (built.bad) { mark(form, built.bad, t('price.ui_fix_field')); return; }
      KV.busy(save, true);
      var path = card.id ? '/api/price-cards/' + encodeURIComponent(card.id) : '/api/price-cards';
      api(path, { method: card.id ? 'PUT' : 'POST', body: built.card }).then(function (r) {
        KV.busy(save, false);
        if (!r.ok) { mark(form, r.data && r.data.field, KV.errMsg(r)); return; }
        KV.toast(t('price.ui_saved'), 'ok');
        state.editing = null; load();
      });
    });
    var prev = h('section', { 'class': 'pc-preview card', 'aria-labelledby': 'pc-prev-h' }, [h('h3', { id: 'pc-prev-h' }, t('price.ui_preview_h')),
      h('p', { 'class': 'hint' }, t('price.ui_preview_hint'))]);
    var day = select('pc-day', t('price.ui_preview_day'), [['', t('price.ui_preview_plain')]], '', '');
    prev.appendChild(day.box);
    day.el.addEventListener('change', schedulePreview);
    prev.appendChild(h('div', { id: 'pc-grid', 'class': 'pc-scroll', 'aria-live': 'polite' }));
    wrap.appendChild(form); wrap.appendChild(prev);
    setTimeout(schedulePreview, 0);
    return wrap;
  }
  function clearMarks(form) {
    form.querySelectorAll('[aria-invalid="true"]').forEach(function (el) { el.removeAttribute('aria-invalid'); });
    $('pc-err').textContent = '';
  }
  function mark(form, field, text) {
    $('pc-err').textContent = text || '';
    if (!field) return;
    var el = form.querySelector('[data-field="' + String(field).replace(/"/g, '') + '"]');
    if (!el) el = form.querySelector('[data-field^="' + String(field).split('.')[0].replace(/"/g, '') + '"]');
    if (el) {
      var target = el.matches('input, select') ? el : el.querySelector('input, select');
      (target || el).setAttribute('aria-invalid', 'true');
      if (target) target.focus();
    }
  }
  function build(form) {                  /* the card from the form, or {bad: field} for a value that is not a number */
    function v(sel, root) { var el = (root || form).querySelector(sel); return el ? el.value : ''; }
    var card = { name: $('pc-name').value.trim(), formats: {}, bands: [], day_rules: [], categories: [] };
    card.default_base_bani = toUnits($('pc-base').value);
    if (card.default_base_bani === null) return { bad: 'default_base_bani' };
    var bad = null;
    form.querySelectorAll('[data-format]').forEach(function (el) {
      if (!el.value.trim()) return;
      var b = toUnits(el.value);
      if (b === null) bad = bad || el.getAttribute('data-field'); else card.formats[el.getAttribute('data-format')] = b;
    });
    function adjust(li, f) {
      var mode = v('.mode', li), raw = v('.val', li), val = toUnits(raw, mode !== 'price');
      if (val === null) { bad = bad || f + '.value'; val = 0; }
      return { mode: mode, value: val };
    }
    Array.prototype.forEach.call(rowsBox.bands.children, function (li, i) {
      var a = adjust(li, 'bands[' + i + ']');
      card.bands.push({ key: v('.k', li).trim(), label_ro: v('.lro', li), label_en: v('.len', li), from: v('.from', li).trim(),
                        to: v('.to', li).trim(), mode: a.mode, value: a.value });
    });
    Array.prototype.forEach.call(rowsBox.day_rules.children, function (li, i) {
      var a = adjust(li, 'day_rules[' + i + ']');
      var days = Array.prototype.filter.call(li.querySelectorAll('.pc-days input'), function (c) { return c.checked; }).map(function (c) { return c.value; });
      card.day_rules.push({ key: v('.k', li).trim(), label_ro: v('.lro', li), label_en: v('.len', li), days: days, mode: a.mode, value: a.value });
    });
    Array.prototype.forEach.call(rowsBox.categories.children, function (li, i) {
      var f = 'categories[' + i + ']', mode = v('.mode', li), val = toUnits(v('.val', li));
      if (val === null) { bad = bad || f + '.value'; val = 0; }
      var ages = ['.amin', '.amax'].map(function (s, k) {
        var raw = v(s, li).trim();
        if (!raw) return null;
        if (!/^\d{1,3}$/.test(raw)) { bad = bad || f + (k ? '.age_max' : '.age_min'); return null; }
        return parseInt(raw, 10);
      });
      card.categories.push({ key: v('.k', li).trim(), label_ro: v('.lro', li), label_en: v('.len', li), mode: mode, value: val,
                             requires_id_check: li.querySelector('.idc').checked, age_min: ages[0], age_max: ages[1] });
    });
    return bad ? { bad: bad } : { card: card };
  }
  function schedulePreview() {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(preview, 300);
  }
  function preview() {
    var form = document.querySelector('.pc-editor'), grid = $('pc-grid');
    if (!form || !grid) return;
    var built = build(form);
    var daySel = $('pc-day');
    /* the day-rule choice follows the rules on the form */
    if (!built.bad) {
      var keep = daySel.value;
      while (daySel.options.length > 1) daySel.remove(1);
      built.card.day_rules.forEach(function (r) { if (r.key) daySel.appendChild(h('option', { value: r.key }, r['label_' + lang] || r.label_ro || r.key)); });
      daySel.value = Array.prototype.some.call(daySel.options, function (o) { return o.value === keep; }) ? keep : '';
    }
    if (built.bad) { grid.textContent = ''; grid.appendChild(h('p', { 'class': 'msg bad' }, t('price.ui_fix_field'))); return; }
    var mine = ++previewSeq;
    api('/api/price-cards/preview', { method: 'POST', body: { card: built.card, day: daySel.value || null } }).then(function (r) {
      if (mine !== previewSeq) return;
      grid.textContent = '';
      if (!r.ok) { grid.appendChild(h('p', { 'class': 'msg bad' }, KV.errMsg(r))); return; }
      drawGrid(grid, r.data);
    });
  }
  function drawGrid(box, g) {
    g.rows.forEach(function (row) {
      var fmt = row.format === 'other' ? t('price.ui_other_fmt') : t('price.fmt_' + row.format);
      var table = h('table', { 'class': 'pc-grid' }, [h('caption', {}, t('price.ui_grid_caption', { format: fmt, price: KV.money(row.base_bani) }))]);
      var head = h('tr', {}, [h('th', { scope: 'col' }, t('price.ui_grid_cat'))]);
      g.columns.forEach(function (c) {
        head.appendChild(h('th', { scope: 'col' }, label(c) + (c.from ? ' ' + c.from + '-' + c.to : '')));
      });
      table.appendChild(h('thead', {}, [head]));
      var body = h('tbody', {});
      g.categories.forEach(function (cat) {
        var tr = h('tr', {}, [h('th', { scope: 'row' }, label(cat) + (cat.requires_id_check ? ' (' + t('price.ui_id_short') + ')' : ''))]);
        g.columns.forEach(function (c) {
          var v = row.cells[c.key][cat.key];
          tr.appendChild(h('td', v === 0 ? { 'class': 'zero' } : {}, money(v)));
        });
        body.appendChild(tr);
      });
      table.appendChild(body);
      box.appendChild(table);
    });
  }

  /* ---------------------------------------------------------------- events: format and card of each event */
  function drawEvents() {
    var p = $('panel-events');
    p.textContent = '';
    p.appendChild(h('h2', {}, t('price.ui_events_h')));
    p.appendChild(h('p', { 'class': 'hint' }, t('price.ui_events_hint')));
    if (!state.events.length) { p.appendChild(h('p', { 'class': 'muted' }, t('dash.none'))); return; }
    var ul = h('ul', { 'class': 'plain pc-list' });
    state.events.forEach(function (e) {
      var li = h('li', { 'class': 'card' }, [h('h3', {}, e.title), h('p', { 'class': 'muted' }, KV.when(e.starts_at) + ' · ' + t('status.' + e.status))]);
      var box = h('div', { 'class': 'pc-dash' });
      eventControls(box, e);
      li.appendChild(box);
      var out = h('div', { 'class': 'pc-scroll' });
      var show = h('button', { type: 'button', 'class': 'btn small' }, t('price.ui_event_preview'));
      show.addEventListener('click', function () {
        api('/api/events/' + encodeURIComponent(e.event_id) + '/price-preview').then(function (r) {
          out.textContent = '';
          if (!r.ok) { out.appendChild(h('p', { 'class': 'msg bad' }, KV.errMsg(r))); return; }
          out.appendChild(eventTable(r.data));
        });
      });
      li.appendChild(h('p', {}, [show]));
      li.appendChild(out);
      ul.appendChild(li);
    });
    p.appendChild(ul);
  }
  function eventControls(box, e) {
    var fid = 'pf-' + e.event_id, cid = 'pcard-' + e.event_id;
    var fsel = h('select', { id: fid }), csel = h('select', { id: cid });
    fsel.appendChild(h('option', { value: '' }, t('price.ui_no_format')));
    state.tpl.formats.forEach(function (f) { fsel.appendChild(h('option', { value: f }, t('price.fmt_' + f))); });
    csel.appendChild(h('option', { value: '' }, t('price.ui_no_card')));
    state.cards.forEach(function (c) { csel.appendChild(h('option', { value: c.id }, c.name)); });
    fsel.value = e.format || ''; csel.value = e.card_id || '';
    var msg = h('p', { 'class': 'msg', role: 'status', id: 'pmsg-' + e.event_id });
    function save() {
      api('/api/events/' + encodeURIComponent(e.event_id) + '/pricing', { method: 'PUT',
        body: { format: fsel.value || null, card_id: csel.value || null } }).then(function (r) {
        msg.className = 'msg' + (r.ok ? ' ok' : ' bad');
        msg.textContent = r.ok ? t('price.ui_event_saved', { price: KV.money(r.data.price_bani) }) : KV.errMsg(r);
        if (r.ok) { e.format = r.data.format; e.card_id = r.data.card_id; e.price_bani = r.data.price_bani; }
      });
    }
    fsel.addEventListener('change', save); csel.addEventListener('change', save);
    box.appendChild(h('div', { 'class': 'field' }, [h('label', { 'for': fid }, t('price.ui_format')), fsel]));
    box.appendChild(h('div', { 'class': 'field' }, [h('label', { 'for': cid }, t('price.ui_card')), csel]));
    box.appendChild(msg);
  }
  function eventTable(d) {
    if (!d.table) return h('p', { 'class': 'muted' }, t('price.ui_event_no_card'));
    var tb = d.table, wrap = h('div', {});
    var steps = h('ol', { 'class': 'pc-steps' }, [
      h('li', {}, t('price.ui_step_base', { format: tb.format ? t('price.fmt_' + tb.format) : t('price.ui_other_fmt'), price: KV.money(tb.base_bani) })),
      h('li', {}, tb.band ? t('price.ui_step_band', { band: tb.band_label[lang] || tb.band, price: KV.money(tb.after_band_bani) }) : t('price.ui_step_no_band')),
      h('li', {}, tb.day_rule ? t('price.ui_step_day', { rule: tb.day_rule_label[lang] || tb.day_rule, price: KV.money(tb.after_day_bani) }) : t('price.ui_step_no_day'))]);
    wrap.appendChild(h('p', { 'class': 'muted' }, t('price.ui_local', { when: tb.local_start.replace('T', ' ') })));
    wrap.appendChild(steps);
    var table = h('table', { 'class': 'pc-grid' }, [h('thead', {}, [h('tr', {}, [h('th', { scope: 'col' }, t('price.ui_grid_cat')),
      h('th', { scope: 'col' }, t('price.ui_grid_price'))])])]);
    var body = h('tbody', {});
    tb.categories.forEach(function (c) {
      body.appendChild(h('tr', {}, [h('th', { scope: 'row' }, label(c) + (c.requires_id_check ? ' (' + t('price.ui_id_short') + ')' : '')), h('td', {}, money(c.price_bani))]));
    });
    table.appendChild(body);
    wrap.appendChild(table);
    return wrap;
  }

  /* ---------------------------------------------------------------- holidays */
  function drawHolidays() {
    var p = $('panel-holidays');
    p.textContent = '';
    p.appendChild(h('h2', {}, t('price.ui_hol_h')));
    p.appendChild(h('p', { 'class': 'hint' }, t('price.ui_hol_hint')));
    var ul = h('ul', { 'class': 'plain pc-rows' });
    function row(d) {
      var did = nid('hd'), nidn = nid('hn');
      var date = h('input', { id: did, type: 'text', value: d.date || '', placeholder: 'AAAA-LL-ZZ', maxlength: '10', inputmode: 'numeric', 'class': 'hd' });
      var name = h('input', { id: nidn, type: 'text', value: d.name || '', maxlength: '60', 'class': 'hn' });
      var li = h('li', {}, [h('div', { 'class': 'field' }, [h('label', { 'for': did }, t('price.ui_hol_date')), date]),
        h('div', { 'class': 'field' }, [h('label', { 'for': nidn }, t('price.ui_hol_name')), name])]);
      var rm = h('button', { type: 'button', 'class': 'btn small' }, t('price.ui_remove'));
      rm.addEventListener('click', function () { ul.removeChild(li); });
      li.appendChild(rm);
      return li;
    }
    state.holidays.forEach(function (d) { ul.appendChild(row(d)); });
    var add = h('button', { type: 'button', 'class': 'btn small' }, t('price.ui_hol_add'));
    add.addEventListener('click', function () { ul.appendChild(row({})); ul.lastChild.querySelector('input').focus(); });
    var year = new Date().getFullYear(), ysel = h('select', { id: 'hol-year' });
    [year, year + 1, year + 2].forEach(function (y) { ysel.appendChild(h('option', { value: String(y) }, String(y))); });
    var fill = h('button', { type: 'button', 'class': 'btn small' }, t('price.ui_hol_fill'));
    fill.addEventListener('click', function () {
      api('/api/prices/holidays/romania?year=' + encodeURIComponent(ysel.value)).then(function (r) {
        if (!r.ok) { KV.toast(KV.errMsg(r), 'bad'); return; }
        var have = {};
        ul.querySelectorAll('.hd').forEach(function (el) { have[el.value.trim()] = true; });
        r.data.holidays.forEach(function (d) { if (!have[d.date]) ul.appendChild(row(d)); });
        KV.toast(t('price.ui_hol_filled'), 'ok');
      });
    });
    var err = h('p', { 'class': 'error', role: 'alert' });
    var save = h('button', { type: 'button', 'class': 'btn primary' }, t('price.ui_save'));
    save.addEventListener('click', function () {
      var list = [];
      Array.prototype.forEach.call(ul.children, function (li) {
        var d = li.querySelector('.hd').value.trim();
        if (d) list.push({ date: d, name: li.querySelector('.hn').value.trim() });
      });
      KV.busy(save, true); err.textContent = '';
      api('/api/prices/holidays', { method: 'PUT', body: { holidays: list } }).then(function (r) {
        KV.busy(save, false);
        if (!r.ok) { err.textContent = KV.errMsg(r); return; }
        state.holidays = r.data.holidays; drawHolidays(); KV.toast(t('price.ui_saved'), 'ok');
      });
    });
    p.appendChild(ul);
    p.appendChild(h('p', {}, [add]));
    p.appendChild(h('div', { 'class': 'pc-toolbar' }, [h('div', { 'class': 'field' }, [h('label', { 'for': 'hol-year' }, t('price.ui_hol_year')), ysel]), fill]));
    p.appendChild(err);
    p.appendChild(h('p', {}, [save]));
  }

  $('f-login').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var k = $('key').value.trim();
    if (!k) { $('key-msg').textContent = t('js.v_key'); $('key').setAttribute('aria-invalid', 'true'); return; }
    KV.store.set(KV.KEY, k); $('key').value = ''; $('key-msg').textContent = '';
    load();
  });
  $('logout').addEventListener('click', function () { KV.store.del(KV.KEY); showLogin(''); });
  load();
})();
