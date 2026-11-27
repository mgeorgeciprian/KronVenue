/* /settings: merch with variants and per-variant stock, bundles (from a template or blank, with a preview) and stations.
   The venue key lives in sessionStorage only (as on /dashboard). Plain forms: every control is a button, a field or a select,
   nothing is drag-only. Text from the server goes in as text. The server checks everything again. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$, h = KV.h;
  if (!$('board')) return;
  var lang = KV.lang;
  var CATS = ['merch', 'stationery', 'media', 'concession', 'other'];
  var KINDS = ['bar', 'merch', 'door-merch'];
  var PERKS = ['bar', 'merch', 'other'];
  var VATS = [0, 500, 900, 1100, 1900];
  var state = { items: [], bundles: [], events: [], stations: [], templates: [], venueId: '' };
  var panels = { items: $('panel-items'), bundles: $('panel-bundles'), stations: $('panel-stations') };
  var seq = 0;

  function nm(o, base) { return (o && (o[base + '_' + lang] || o[base + '_ro'])) || ''; }
  function api(path, opts) { opts = opts || {}; opts.auth = true; return KV.api(path, opts); }
  function uid(p) { seq += 1; return p + seq; }
  function itemById(id) { return state.items.filter(function (i) { return i.id === id; })[0]; }

  /* ---- money and numbers: "12,50" -> 1250 bani, '' -> null, nonsense -> NaN ---- */
  function toBani(s) {
    s = String(s).trim().replace(',', '.');
    if (!s) return null;
    if (!/^\d{1,7}(\.\d{1,2})?$/.test(s)) return NaN;
    var p = s.split('.');
    return parseInt(p[0], 10) * 100 + (p[1] ? parseInt((p[1] + '0').slice(0, 2), 10) : 0);
  }
  function fromBani(n) {
    if (n === null || n === undefined) return '';
    var w = Math.floor(n / 100), f = ('0' + (n % 100)).slice(-2);
    return f === '00' ? String(w) : w + ',' + f;
  }
  function toInt(s) { s = String(s).trim(); if (!s) return null; return /^\d{1,7}$/.test(s) ? parseInt(s, 10) : NaN; }
  function localInput(iso) {   /* UTC ISO -> 'YYYY-MM-DDTHH:MM' in Romanian time, for a datetime-local field */
    if (!iso) return '';
    try {
      return new Date(iso).toLocaleString('sv-SE', { timeZone: 'Europe/Bucharest', hour12: false, year: 'numeric', month: '2-digit',
        day: '2-digit', hour: '2-digit', minute: '2-digit' }).replace(' ', 'T');
    } catch (e) { return ''; }
  }

  /* ---- small form pieces ---- */
  function fld(label, control, hint) {
    var id = control.id || (control.id = uid('f'));
    var msg = h('p', { 'class': 'msg', id: id + '-msg', role: 'status' });
    control.setAttribute('aria-describedby', (hint ? id + '-hint ' : '') + id + '-msg');
    var kids = [h('label', { 'for': id }, label), control];
    if (hint) kids.push(h('p', { 'class': 'hint', id: id + '-hint' }, hint));
    kids.push(msg);
    return h('div', { 'class': 'field' }, kids);
  }
  function input(type, value, attrs) {
    var el = h('input', Object.assign({ type: type, id: uid('i') }, attrs || {}));
    el.value = value === null || value === undefined ? '' : value;
    return el;
  }
  function select(options, value) {   /* options: [[value, text]] */
    var el = h('select', { id: uid('s') });
    options.forEach(function (o) { el.appendChild(h('option', { value: String(o[0]) }, o[1])); });
    el.value = String(value === null || value === undefined ? options[0][0] : value);
    return el;
  }
  function check(label, checked, hint) {
    var el = h('input', { type: 'checkbox', id: uid('c') });
    el.checked = !!checked;
    var kids = [el, h('label', { 'for': el.id }, label)];
    if (hint) { el.setAttribute('aria-describedby', el.id + '-hint'); kids.push(h('p', { 'class': 'hint', id: el.id + '-hint' }, hint)); }
    return { el: el, wrap: h('div', { 'class': 'field check' }, kids) };
  }
  function bad(control, text) {
    var m = $(control.id + '-msg');
    if (m) { m.textContent = text || ''; m.className = 'msg' + (text ? ' bad' : ''); }
    control.setAttribute('aria-invalid', text ? 'true' : 'false');
    return false;
  }
  function clear(controls) { controls.forEach(function (c) { bad(c, ''); }); }
  function formError(form, r) {   /* the server refused: under the named field when we have it, else in the form's alert */
    var d = r.data || {}, target = form.fields && form.fields[d.field];
    if (target) { bad(target, KV.errMsg(r)); target.focus(); return; }
    form.err.textContent = KV.errMsg(r);
  }
  function btn(text, onClick, cls, label) {
    var b = h('button', { type: 'button', 'class': 'btn' + (cls ? ' ' + cls : '') }, text);
    if (label) b.setAttribute('aria-label', label);
    b.addEventListener('click', function () { onClick(b); });
    return b;
  }
  function flash(text, kind) { KV.toast(text, kind || 'ok'); }
  function badge(text, cls) { return h('span', { 'class': 'badge' + (cls ? ' ' + cls : '') }, text); }

  /* ---- loading ---- */
  function loadAll() {
    $('board-err').textContent = '';
    return Promise.all([api('/api/merch/items'), api('/api/bundles'), api('/api/venues/me/dashboard'), api('/api/stations'),
      api('/api/bundles/templates'), api('/api/venues/me')]).then(function (rs) {
      if (rs[0].status === 401) { KV.store.del(KV.KEY); showLogin(t('js.key_bad')); return false; }
      var failed = rs.filter(function (r) { return !r.ok; })[0];
      if (failed) { $('board-err').textContent = KV.errMsg(failed); return false; }
      state.items = rs[0].data.items;
      state.bundles = rs[1].data.bundles;
      state.events = rs[2].data.events.map(function (r) { return r.event; });
      state.stations = rs[3].data.stations;
      state.templates = rs[4].data.templates;
      state.venueId = rs[5].data.venue_id;
      $('login').hidden = true;
      $('board').hidden = false;
      return true;
    });
  }
  function showLogin(msg) { $('board').hidden = true; $('login').hidden = false; $('login-err').textContent = msg || ''; }
  function reload(which) {
    return loadAll().then(function (ok) { if (ok) draw(which); });
  }

  /* ---- tabs (arrow keys move between them) ---- */
  var tabs = ['items', 'bundles', 'stations'];
  function kindLabel(kind) {
    return { food: t('bundle.kind_food'), ticket_food: t('bundle.kind_ticket_food'), ticket_merch: t('bundle.kind_ticket_merch'),
      family: t('bundle.kind_family'), custom: t('bundle.kind_custom') }[kind] || kind;
  }
  function showTab(name, focus) {
    if (name === 'bundles' && window.KV_CONFIG) window.KV_CONFIG.refresh();     /* the catalogue may have changed meanwhile */
    tabs.forEach(function (n) {
      var on = n === name;
      $('tab-' + n).setAttribute('aria-selected', on ? 'true' : 'false');
      $('tab-' + n).tabIndex = on ? 0 : -1;
      panels[n].hidden = !on;
    });
    if (focus) $('tab-' + name).focus();
  }
  tabs.forEach(function (n, i) {
    $('tab-' + n).addEventListener('click', function () { showTab(n); });
    $('tab-' + n).addEventListener('keydown', function (e) {
      var to = e.key === 'ArrowRight' ? (i + 1) % tabs.length : e.key === 'ArrowLeft' ? (i + tabs.length - 1) % tabs.length : -1;
      if (to >= 0) { e.preventDefault(); showTab(tabs[to], true); }
    });
  });

  function draw(which) {
    if (!which || which === 'items') drawItems();
    if (!which || which === 'bundles') drawBundles();
    if (!which || which === 'stations') drawStations();
  }

  /* =========================================================== merch and variants */
  function stockText(v) { return v.stock === null ? t('bundle.s_unlimited') : String(v.stock); }

  function variantRow(item, v) {
    var stock = input('number', v.stock === null ? '' : v.stock, { min: '0', max: '1000000', inputmode: 'numeric' });
    var label = v.label || t('bundle.js_standard');
    var row = h('li', { 'class': 'variant' }, [
      h('span', { 'class': 'variant-label' }, label),
      h('label', { 'for': stock.id, 'class': 'sr' }, t('bundle.s_stock_of', { label: label })),
      stock,
      btn(t('bundle.s_save'), function (b) {
        var n = toInt(stock.value);
        if (Number.isNaN(n)) { flash(t('bundle.s_stock_bad'), 'bad'); stock.focus(); return; }
        KV.busy(b, true);
        api('/api/merch/variants/' + encodeURIComponent(v.id), { method: 'PATCH', body: { stock: n } }).then(function (r) {
          KV.busy(b, false);
          if (!r.ok) { flash(KV.errMsg(r), 'bad'); return; }
          flash(t('bundle.s_saved')); reload('items');
        });
      }, 'small', t('bundle.s_save_stock', { label: label })),
      btn(t('bundle.s_remove'), function () {
        api('/api/merch/variants/' + encodeURIComponent(v.id), { method: 'DELETE' }).then(function (r) {
          if (!r.ok) { flash(KV.errMsg(r), 'bad'); return; }
          reload('items');
        });
      }, 'small', t('bundle.s_remove_variant', { label: label }))
    ]);
    return row;
  }

  function addVariantForm(item) {
    var label = input('text', '', { maxlength: '60' }), stock = input('number', '', { min: '0', inputmode: 'numeric' });
    var err = h('p', { 'class': 'error', role: 'alert' });
    var optName = nm(item, 'option_name') || t('bundle.s_option_default');
    return h('div', { 'class': 'add-variant' }, [
      fld(optName, label), fld(t('bundle.s_stock'), stock, t('bundle.s_stock_hint')), err,
      btn(t('bundle.s_add_variant'), function (b) {
        err.textContent = '';
        var n = toInt(stock.value);
        if (Number.isNaN(n)) { bad(stock, t('bundle.s_stock_bad')); return; }
        bad(stock, '');
        if (!label.value.trim()) { bad(label, t('bundle.s_label_required')); return; }
        bad(label, '');
        KV.busy(b, true);
        api('/api/merch/items/' + encodeURIComponent(item.id) + '/variants', { method: 'POST', body: { label: label.value, stock: n } }).then(function (r) {
          KV.busy(b, false);
          if (!r.ok) { err.textContent = KV.errMsg(r); return; }
          flash(t('bundle.s_saved')); reload('items');
        });
      })
    ]);
  }

  function itemForm(item, done) {
    var form = h('form', { 'class': 'card form', novalidate: '' });
    var f = { name_ro: input('text', item ? item.name_ro : '', { maxlength: '80' }), name_en: input('text', item ? item.name_en : '', { maxlength: '80' }),
      desc_ro: input('text', item ? item.desc_ro : '', { maxlength: '300' }), desc_en: input('text', item ? item.desc_en : '', { maxlength: '300' }),
      category: select(CATS.map(function (c) { return [c, t('bundle.cat_' + c)]; }), item ? item.category : 'merch'),
      price_bani: input('text', item ? fromBani(item.price_bani) : '', { inputmode: 'decimal', maxlength: '12' }),
      vat_rate_bps: select(VATS.map(function (v) { return [v, (v / 100) + '%']; }), item ? item.vat_rate_bps : 1900),
      option_name_ro: input('text', item ? item.option_name_ro : '', { maxlength: '30' }),
      option_name_en: input('text', item ? item.option_name_en : '', { maxlength: '30' }) };
    var addon = check(t('bundle.s_addon'), item ? item.addon : false, t('bundle.s_addon_hint'));
    var alcohol = check(t('age.item_flag'), item ? item.age_restricted : false, t('age.item_flag_hint'));   /* ticked by the venue, never guessed */
    form.fields = f;
    form.err = h('p', { 'class': 'error', role: 'alert' });
    var rows = [];   /* variants, on create only */
    var rowsBox = h('ul', { 'class': 'plain variant-rows' });
    function addRow(label, stock) {
      var l = input('text', label, { maxlength: '60', 'aria-label': t('bundle.s_variant_label') }), s = input('number', stock, { min: '0', inputmode: 'numeric', 'aria-label': t('bundle.s_stock') });
      var row = { l: l, s: s };
      var li = h('li', {}, [l, s, btn(t('bundle.s_remove'), function () { rows.splice(rows.indexOf(row), 1); rowsBox.removeChild(li); }, 'small')]);
      rows.push(row); rowsBox.appendChild(li);
    }
    form.appendChild(h('h3', {}, item ? t('bundle.s_edit_item') : t('bundle.s_new_item')));
    form.appendChild(fld(t('bundle.s_name_ro'), f.name_ro)); form.appendChild(fld(t('bundle.s_name_en'), f.name_en));
    form.appendChild(fld(t('bundle.s_desc_ro'), f.desc_ro)); form.appendChild(fld(t('bundle.s_desc_en'), f.desc_en));
    form.appendChild(fld(t('bundle.s_category'), f.category));
    form.appendChild(fld(t('bundle.s_price'), f.price_bani, t('bundle.s_price_hint')));
    form.appendChild(fld(t('bundle.s_vat'), f.vat_rate_bps, t('bundle.s_vat_hint')));
    form.appendChild(fld(t('bundle.s_option_ro'), f.option_name_ro, t('bundle.s_option_hint')));
    form.appendChild(fld(t('bundle.s_option_en'), f.option_name_en));
    form.appendChild(addon.wrap);
    form.appendChild(alcohol.wrap);
    if (!item) {
      form.appendChild(h('h4', {}, t('bundle.s_variants')));
      form.appendChild(h('p', { 'class': 'hint' }, t('bundle.s_variants_hint')));
      form.appendChild(rowsBox);
      form.appendChild(btn(t('bundle.s_add_variant'), function () { addRow('', ''); }, 'small'));
      addRow('', '');
    }
    form.appendChild(form.err);
    var cancel = btn(t('bundle.s_cancel'), function () { done(false); });
    var submit = h('button', { type: 'submit', 'class': 'btn primary' }, t('bundle.s_save'));
    form.appendChild(h('div', { 'class': 'actions' }, [submit, cancel]));
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      form.err.textContent = '';
      clear(Object.keys(f).map(function (k) { return f[k]; }));
      var price = toBani(f.price_bani.value), ok = true;
      if (price === null || Number.isNaN(price)) ok = bad(f.price_bani, t('bundle.s_price_bad'));
      if (!f.name_ro.value.trim() && !f.name_en.value.trim()) ok = bad(f.name_ro, t('bundle.s_name_required'));
      if (!ok) return;
      var body = { name_ro: f.name_ro.value, name_en: f.name_en.value, desc_ro: f.desc_ro.value, desc_en: f.desc_en.value,
        category: f.category.value, price_bani: price, vat_rate_bps: parseInt(f.vat_rate_bps.value, 10),
        option_name_ro: f.option_name_ro.value, option_name_en: f.option_name_en.value, addon: addon.el.checked,
        age_restricted: alcohol.el.checked };
      if (!item) {
        body.variants = [];
        for (var i = 0; i < rows.length; i++) {
          var n = toInt(rows[i].s.value);
          if (Number.isNaN(n)) { bad(rows[i].s, t('bundle.s_stock_bad')); rows[i].s.focus(); return; }
          if (!rows[i].l.value.trim() && rows.length > 1) { bad(rows[i].l, t('bundle.s_label_required')); rows[i].l.focus(); return; }
          body.variants.push({ label: rows[i].l.value, stock: n });
        }
      }
      KV.busy(submit, true);
      api(item ? '/api/merch/items/' + encodeURIComponent(item.id) : '/api/merch/items', { method: item ? 'PATCH' : 'POST', body: body }).then(function (r) {
        KV.busy(submit, false);
        if (!r.ok) { formError(form, r); return; }
        flash(t('bundle.s_saved')); done(true);
      });
    });
    return form;
  }

  function itemCard(item) {
    var li = h('li', { 'class': 'card item' + (item.active ? '' : ' off') });
    var title = h('h3', {}, [nm(item, 'name')]);
    if (!item.active) title.appendChild(badge(t('bundle.s_inactive'), 'bad'));
    if (item.addon) title.appendChild(badge(t('bundle.s_is_addon')));
    if (item.age_restricted) title.appendChild(badge(t('age.badge')));
    li.appendChild(title);
    li.appendChild(h('p', { 'class': 'muted' }, t('bundle.cat_' + item.category) + ' · ' + KV.money(item.price_bani) +
      ' · ' + t('bundle.s_vat_info', { pct: item.vat_rate_bps / 100 }) + (nm(item, 'option_name') ? ' · ' + nm(item, 'option_name') : '')));
    var vars = item.variants.filter(function (v) { return v.active; });
    var ul = h('ul', { 'class': 'plain variants' });
    vars.forEach(function (v) { ul.appendChild(variantRow(item, v)); });
    li.appendChild(ul);
    var slot = h('div', {});
    var actions = h('div', { 'class': 'actions' }, [
      btn(t('bundle.s_edit'), function () {
        slot.textContent = '';
        slot.appendChild(itemForm(item, function (changed) { slot.textContent = ''; if (changed) reload('items'); }));
      }, '', t('bundle.s_edit_n', { name: nm(item, 'name') })),
      btn(item.active ? t('bundle.s_deactivate') : t('bundle.s_activate'), function () {
        var p = item.active ? api('/api/merch/items/' + encodeURIComponent(item.id), { method: 'DELETE' })
          : api('/api/merch/items/' + encodeURIComponent(item.id), { method: 'PATCH', body: { active: true } });
        p.then(function (r) { if (!r.ok) { flash(KV.errMsg(r), 'bad'); return; } reload('items'); });
      }, '', (item.active ? t('bundle.s_deactivate') : t('bundle.s_activate')) + ': ' + nm(item, 'name'))
    ]);
    li.appendChild(actions);
    li.appendChild(h('details', { 'class': 'more' }, [h('summary', {}, t('bundle.s_add_variant')), addVariantForm(item)]));
    li.appendChild(slot);
    return li;
  }

  function drawItems() {
    var p = panels.items, slot = h('div', {});
    p.textContent = '';
    p.appendChild(h('h2', {}, t('bundle.tab_items')));
    p.appendChild(h('p', { 'class': 'muted' }, t('bundle.s_items_intro')));
    p.appendChild(btn(t('bundle.s_new_item'), function () {
      slot.textContent = '';
      slot.appendChild(itemForm(null, function (changed) { slot.textContent = ''; if (changed) reload('items'); }));
    }, 'primary'));
    p.appendChild(slot);
    if (!state.items.length) p.appendChild(h('p', { 'class': 'muted box' }, t('bundle.s_items_none')));
    var ul = h('ul', { 'class': 'list' });
    state.items.forEach(function (i) { ul.appendChild(itemCard(i)); });
    p.appendChild(ul);
  }

  /* =========================================================== bundles */
  function eventOptions() {
    var o = [['', t('bundle.s_all_events')]];
    state.events.forEach(function (e) { o.push([e.id, e.title + ' (' + KV.when(e.starts_at) + ')']); });
    return o;
  }

  /* the ticket price the savings are computed against: the chosen event's, else the lowest of the venue's events */
  function refTicketPrice(eventId) {
    var ev = eventId ? state.events.filter(function (e) { return e.id === eventId; })[0] : null;
    if (ev) return { price: ev.price_bani, event: ev.title };
    var prices = state.events.filter(function (e) { return e.status !== 'cancelled'; }).map(function (e) { return e.price_bani; });
    return { price: prices.length ? Math.min.apply(null, prices) : 0, event: '' };
  }

  /* what a buyer sees for this bundle (the public shape bundles.js draws), with "you save" computed from list prices */
  function previewSpec(b, ref) {
    if (ref === undefined) ref = refTicketPrice(b.event_id || '').price;
    var family = b.kind === 'family';
    function itemsTotal(people) {
      return b.items.reduce(function (sum, bi) {
        var it = itemById(bi.item_id);
        return sum + (it ? it.price_bani * bi.qty * (bi.per_person ? people : 1) : 0);
      }, 0);
    }
    var sizes = family ? (b.sizes || []).map(function (s) {
      var apart = s.size * ref + itemsTotal(s.size);
      return { size: s.size, price_bani: s.price_bani, separate_bani: apart, save_bani: Math.max(0, apart - s.price_bani) };
    }) : [];
    var price = family ? (sizes.length ? Math.min.apply(null, sizes.map(function (s) { return s.price_bani; })) : 0) : b.price_bani;
    var apart = family ? (sizes[0] ? sizes[0].separate_bani : 0) : b.ticket_qty * ref + itemsTotal(1);
    var spec = { id: b.id, kind: b.kind || 'custom', name: nm(b, 'name'), description: nm(b, 'desc'), note: nm(b, 'note'),
      price_bani: price, ticket_qty: b.ticket_qty, sizes: sizes, separate_bani: apart,
      save_bani: family ? (sizes[0] ? sizes[0].save_bani : 0) : Math.max(0, apart - price),
      max_per_order: b.max_per_order, left: b.stock, sold_out: false,
      items: b.items.map(function (bi) {
        var it = itemById(bi.item_id) || { variants: [] };
        return { id: bi.id, name: nm(it, 'name'), qty: bi.qty, option: nm(it, 'option_name'), chooses: bi.buyer_chooses, per_person: !!bi.per_person,
          age_restricted: !!it.age_restricted,
          variants: it.variants.filter(function (v) { return v.active && (bi.buyer_chooses || v.id === bi.variant_id); })
            .map(function (v) { return { id: v.id, label: v.label, left: v.stock, sold_out: v.stock !== null && v.stock <= 0 }; }) };
      }),
      perks: b.perks.map(function (q) { return { label: nm(q, 'label'), qty: q.qty, station_kind: q.station_kind, per_person: !!q.per_person, age_restricted: !!q.age_restricted }; }) };
    spec.age_restricted = spec.items.some(function (i) { return i.age_restricted; }) || spec.perks.some(function (p) { return p.age_restricted; });
    return spec;
  }

  function bundleForm(b, done) {
    var form = h('form', { 'class': 'card form', novalidate: '' });
    var f = { name_ro: input('text', b ? b.name_ro : '', { maxlength: '80' }), name_en: input('text', b ? b.name_en : '', { maxlength: '80' }),
      desc_ro: input('text', b ? b.desc_ro : '', { maxlength: '400' }), desc_en: input('text', b ? b.desc_en : '', { maxlength: '400' }),
      event_id: select(eventOptions(), b && b.event_id ? b.event_id : ''),
      ticket_qty: input('number', b ? b.ticket_qty : 1, { min: '0', max: '10', inputmode: 'numeric' }),
      price_bani: input('text', b ? fromBani(b.price_bani) : '', { inputmode: 'decimal', maxlength: '12' }),
      ticket_value_bani: input('text', b && b.ticket_value_bani !== null ? fromBani(b.ticket_value_bani) : '', { inputmode: 'decimal', maxlength: '12' }),
      max_per_order: input('number', b ? b.max_per_order : 10, { min: '1', max: '10', inputmode: 'numeric' }),
      stock: input('number', b && b.stock !== null ? b.stock : '', { min: '0', inputmode: 'numeric' }),
      sale_from: input('datetime-local', b ? localInput(b.sale_from) : ''), sale_until: input('datetime-local', b ? localInput(b.sale_until) : '') };
    var active = check(t('bundle.s_active'), b ? b.active : true, t('bundle.s_active_hint'));
    form.fields = f;
    form.err = h('p', { 'class': 'error', role: 'alert' });
    var info = h('p', { 'class': 'hint', 'aria-live': 'polite' });

    /* items inside the bundle */
    var itemRows = [], itemsBox = h('ul', { 'class': 'plain bundle-rows' });
    function itemOptions() { return state.items.filter(function (i) { return i.active; }).map(function (i) { return [i.id, nm(i, 'name')]; }); }
    function fillVariants(row) {
      var it = itemById(row.item.value), prev = row.variant.value;
      row.variant.textContent = '';
      ((it && it.variants) || []).filter(function (v) { return v.active; }).forEach(function (v) {
        row.variant.appendChild(h('option', { value: v.id }, v.label || t('bundle.js_standard')));
      });
      if (prev) row.variant.value = prev;
      row.variant.hidden = row.choose.checked; row.vl.hidden = row.choose.checked;
      updateInfo();
    }
    function addItemRow(src) {
      if (!itemOptions().length) { flash(t('bundle.s_need_items'), 'bad'); return; }
      var row = { item: select(itemOptions(), src ? src.item_id : null), qty: input('number', src ? src.qty : 1, { min: '1', max: '10', inputmode: 'numeric' }),
        variant: h('select', { id: uid('s') }), choose: h('input', { type: 'checkbox', id: uid('c') }) };
      row.choose.checked = src ? src.buyer_chooses : true;
      row.item.setAttribute('aria-label', t('bundle.s_item'));
      row.qty.setAttribute('aria-label', t('bundle.js_qty'));
      var vl = h('label', { 'for': row.variant.id, 'class': 'sr' }, t('bundle.s_fixed_variant'));
      row.vl = vl;
      fillVariants(row);
      if (src && src.variant_id) row.variant.value = src.variant_id;
      row.item.addEventListener('change', function () { row.variant.value = ''; fillVariants(row); });
      row.qty.addEventListener('input', updateInfo);
      row.choose.addEventListener('change', function () { fillVariants(row); });
      var li = h('li', { 'class': 'row' }, [row.item, row.qty, h('span', { 'class': 'inline' }, [row.choose, h('label', { 'for': row.choose.id }, t('bundle.s_buyer_chooses'))]),
        vl, row.variant, btn(t('bundle.s_remove'), function () { itemRows.splice(itemRows.indexOf(row), 1); itemsBox.removeChild(li); updateInfo(); }, 'small')]);
      itemRows.push(row); itemsBox.appendChild(li); fillVariants(row);
    }
    /* perks */
    var perkRows = [], perksBox = h('ul', { 'class': 'plain bundle-rows' });
    function addPerkRow(src) {
      var row = { ro: input('text', src ? src.label_ro : '', { maxlength: '60', 'aria-label': t('bundle.s_perk_ro') }),
        en: input('text', src ? src.label_en : '', { maxlength: '60', 'aria-label': t('bundle.s_perk_en') }),
        qty: input('number', src ? src.qty : 1, { min: '1', max: '10', 'aria-label': t('bundle.js_qty') }),
        kind: select(PERKS.map(function (k) { return [k, t('bundle.s_perk_at_' + k)]; }), src ? src.station_kind : 'bar') };
      row.kind.setAttribute('aria-label', t('bundle.s_perk_station'));
      var li = h('li', { 'class': 'row' }, [row.ro, row.en, row.qty, row.kind, btn(t('bundle.s_remove'), function () { perkRows.splice(perkRows.indexOf(row), 1); perksBox.removeChild(li); }, 'small')]);
      perkRows.push(row); perksBox.appendChild(li);
    }
    function updateInfo() {
      var price = toBani(f.price_bani.value), total = 0;
      itemRows.forEach(function (r) { var it = itemById(r.item.value), q = toInt(r.qty.value); if (it && q) total += it.price_bani * q; });
      if (price === null || Number.isNaN(price)) { info.textContent = ''; return; }
      var declared = toBani(f.ticket_value_bani.value), tq = toInt(f.ticket_qty.value) || 0;
      var part = tq === 0 ? 0 : declared !== null && !Number.isNaN(declared) ? Math.min(declared, price) : Math.max(0, price - total);
      info.textContent = t('bundle.s_value_info', { items: KV.money(total), part: KV.money(part) });
    }
    ['price_bani', 'ticket_value_bani', 'ticket_qty'].forEach(function (k) { f[k].addEventListener('input', updateInfo); });

    form.appendChild(h('h3', {}, b && b.id ? t('bundle.s_edit_bundle') : t('bundle.s_new_bundle')));
    if (b && b.fromTemplate) form.appendChild(h('p', { 'class': 'card note' }, t('bundle.s_draft_note')));
    [['s_name_ro', 'name_ro'], ['s_name_en', 'name_en'], ['s_desc_ro', 'desc_ro'], ['s_desc_en', 'desc_en']].forEach(function (p) { form.appendChild(fld(t('bundle.' + p[0]), f[p[1]])); });
    form.appendChild(fld(t('bundle.s_event'), f.event_id, t('bundle.s_event_hint')));
    form.appendChild(fld(t('bundle.s_ticket_qty'), f.ticket_qty, t('bundle.s_ticket_qty_hint')));
    form.appendChild(fld(t('bundle.s_bundle_price'), f.price_bani, t('bundle.s_bundle_price_hint')));
    form.appendChild(fld(t('bundle.s_ticket_value'), f.ticket_value_bani, t('bundle.s_ticket_value_hint')));
    form.appendChild(info);
    form.appendChild(fld(t('bundle.s_max_per_order'), f.max_per_order));
    form.appendChild(fld(t('bundle.s_bundle_stock'), f.stock, t('bundle.s_bundle_stock_hint')));
    form.appendChild(fld(t('bundle.s_sale_from'), f.sale_from, t('bundle.s_window_hint')));
    form.appendChild(fld(t('bundle.s_sale_until'), f.sale_until));
    form.appendChild(h('h4', {}, t('bundle.s_items_inside')));
    form.appendChild(h('p', { 'class': 'hint' }, t('bundle.s_items_inside_hint')));
    form.appendChild(itemsBox);
    form.appendChild(btn(t('bundle.s_add_item'), function () { addItemRow(null); }, 'small'));
    form.appendChild(h('h4', {}, t('bundle.s_perks')));
    form.appendChild(h('p', { 'class': 'hint' }, t('bundle.s_perks_hint')));
    form.appendChild(perksBox);
    form.appendChild(btn(t('bundle.s_add_perk'), function () { addPerkRow(null); }, 'small'));
    form.appendChild(active.wrap);
    form.appendChild(form.err);
    var submit = h('button', { type: 'submit', 'class': 'btn primary' }, t('bundle.s_save'));
    form.appendChild(h('div', { 'class': 'actions' }, [submit, btn(t('bundle.s_cancel'), function () { done(false); })]));
    (b ? b.items : []).forEach(addItemRow);
    (b ? b.perks : []).forEach(addPerkRow);
    updateInfo();

    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      form.err.textContent = '';
      clear(Object.keys(f).map(function (k) { return f[k]; }));
      var price = toBani(f.price_bani.value), value = toBani(f.ticket_value_bani.value), ok = true;
      var tq = toInt(f.ticket_qty.value), mpo = toInt(f.max_per_order.value), stock = toInt(f.stock.value);
      if (!f.name_ro.value.trim() && !f.name_en.value.trim()) ok = bad(f.name_ro, t('bundle.s_name_required'));
      if (price === null || Number.isNaN(price)) ok = bad(f.price_bani, t('bundle.s_price_bad'));
      if (Number.isNaN(value)) ok = bad(f.ticket_value_bani, t('bundle.s_price_bad'));
      if (tq === null || Number.isNaN(tq) || tq > 10) ok = bad(f.ticket_qty, t('bundle.s_int_bad', { lo: 0, hi: 10 }));
      if (mpo === null || Number.isNaN(mpo) || mpo < 1 || mpo > 10) ok = bad(f.max_per_order, t('bundle.s_int_bad', { lo: 1, hi: 10 }));
      if (Number.isNaN(stock)) ok = bad(f.stock, t('bundle.s_stock_bad'));
      if (!ok) { form.querySelector('[aria-invalid="true"]').focus(); return; }
      var items = itemRows.map(function (r) {
        return { item_id: r.item.value, qty: toInt(r.qty.value) || 1, buyer_chooses: r.choose.checked, variant_id: r.choose.checked ? null : (r.variant.value || null) };
      });
      var perks = perkRows.map(function (r) { return { label_ro: r.ro.value, label_en: r.en.value, qty: toInt(r.qty.value) || 1, station_kind: r.kind.value }; });
      var body = { name_ro: f.name_ro.value, name_en: f.name_en.value, desc_ro: f.desc_ro.value, desc_en: f.desc_en.value,
        event_id: f.event_id.value || null, ticket_qty: tq, price_bani: price, ticket_value_bani: value, max_per_order: mpo, stock: stock,
        sale_from: f.sale_from.value || null, sale_until: f.sale_until.value || null, active: active.el.checked, items: items, perks: perks };
      KV.busy(submit, true);
      api(b && b.id ? '/api/bundles/' + encodeURIComponent(b.id) : '/api/bundles', { method: b && b.id ? 'PATCH' : 'POST', body: body }).then(function (r) {
        KV.busy(submit, false);
        if (!r.ok) { formError(form, r); return; }
        flash(t('bundle.s_saved')); done(true);
      });
    });
    return form;
  }

  function bundleCard(b, slot) {
    var li = h('li', { 'class': 'card bundle-admin' + (b.active ? '' : ' off') });
    var title = h('h3', {}, [nm(b, 'name')]);
    title.appendChild(badge(b.active ? t('bundle.s_on') : t('bundle.s_draft'), b.active ? '' : 'bad'));
    title.appendChild(badge(kindLabel(b.kind)));
    li.appendChild(title);
    var family = b.kind === 'family';
    li.appendChild(h('p', { 'class': 'muted' }, (family ? t('bundle.js_from', { price: KV.money(b.price_bani) }) : KV.money(b.price_bani)) + ' · ' +
      (family ? t('bundle.js_incl_tickets_each') : b.kind === 'food' ? t('bundle.c_no_ticket') : t('bundle.js_incl_tickets', { n: b.ticket_qty })) + ' · ' +
      (b.event_title || t('bundle.s_all_events'))));
    var facts = h('ul', { 'class': 'plain' });
    if (family) {
      facts.appendChild(h('li', {}, t('bundle.c_sizes_summary', { list: b.sizes.map(function (s) { return s.size + ': ' + KV.money(s.price_bani); }).join(' · ') })));
      if (nm(b, 'note')) facts.appendChild(h('li', {}, nm(b, 'note')));
    } else if (b.kind !== 'food') {
      facts.appendChild(h('li', {}, t('bundle.s_ticket_part', { part: KV.money(b.ticket_value_effective_bani), items: KV.money(b.items_total_bani) })));
    }
    b.items.forEach(function (bi) {
      var it = itemById(bi.item_id);
      facts.appendChild(h('li', {}, bi.qty + ' × ' + nm(bi, 'name') + ' (' + (bi.buyer_chooses ? t('bundle.s_buyer_chooses') : (bi.variant_label || t('bundle.js_standard'))) +
        (bi.per_person ? ', ' + t('bundle.c_each_person') : '') + ')' + (it && !it.active ? ' - ' + t('bundle.s_inactive') : '')));
    });
    b.perks.forEach(function (p) { facts.appendChild(h('li', {}, p.qty + ' × ' + nm(p, 'label') + ' (' + t('bundle.s_perk_at_' + p.station_kind) + (p.per_person ? ', ' + t('bundle.c_each_person') : '') + ')')); });
    if (b.stock !== null) facts.appendChild(h('li', {}, t('bundle.s_bundle_stock') + ': ' + b.stock));
    if (b.sale_from || b.sale_until) facts.appendChild(h('li', {}, (b.sale_from ? KV.when(b.sale_from) : '...') + ' → ' + (b.sale_until ? KV.when(b.sale_until) : '...')));
    li.appendChild(facts);
    li.appendChild(h('div', { 'class': 'actions' }, [
      btn(t('bundle.s_edit'), function () {
        slot.textContent = '';
        if (b.kind !== 'custom' && window.KV_CONFIG) {       /* the configurator edits every typed bundle */
          window.KV_CONFIG.open(slot, { bundle: b, onDone: function (changed) { if (changed) reload('bundles'); } });
          return;
        }
        slot.appendChild(bundleForm(b, function (changed) { slot.textContent = ''; if (changed) reload('bundles'); }));
        slot.scrollIntoView && slot.scrollIntoView({ block: 'nearest' });
      }, '', t('bundle.s_edit_n', { name: nm(b, 'name') })),
      btn(t('bundle.s_preview'), function () { drawPreview(b, slot); }, '', t('bundle.s_preview_n', { name: nm(b, 'name') })),
      btn(b.active ? t('bundle.s_deactivate') : t('bundle.s_activate'), function () {
        api('/api/bundles/' + encodeURIComponent(b.id), { method: 'PATCH', body: { active: !b.active } }).then(function (r) {
          if (!r.ok) { flash(KV.errMsg(r), 'bad'); return; }
          reload('bundles');
        });
      }, '', (b.active ? t('bundle.s_deactivate') : t('bundle.s_activate')) + ': ' + nm(b, 'name'))
    ]));
    return li;
  }

  function drawPreview(b, slot) {
    slot.textContent = '';
    var ul = h('ul', { 'class': 'list bundle-list' });
    if (window.KV_BUNDLE_UI) ul.appendChild(window.KV_BUNDLE_UI.card(previewSpec(b), { preview: true }));
    var ref = refTicketPrice(b.event_id || '');
    slot.appendChild(h('section', { 'class': 'card note', 'aria-label': t('bundle.s_preview') }, [
      h('h3', {}, t('bundle.s_preview_h')), h('p', { 'class': 'hint' }, t('bundle.s_preview_p')), ul,
      h('p', { 'class': 'hint' }, ref.event ? t('bundle.c_ref_price', { event: ref.event, price: KV.money(ref.price) })
        : ref.price ? t('bundle.c_ref_price_all', { price: KV.money(ref.price) }) : t('bundle.c_ref_none')),
      btn(t('bundle.s_close'), function () { slot.textContent = ''; })
    ]));
  }

  function drawBundles() {
    var p = panels.bundles, slot = h('div', {});
    p.textContent = '';
    p.appendChild(h('h2', {}, t('bundle.tab_bundles')));
    p.appendChild(h('p', { 'class': 'muted' }, t('bundle.s_bundles_intro')));
    p.appendChild(h('h3', {}, t('bundle.s_templates_h')));
    p.appendChild(h('p', { 'class': 'hint' }, t('bundle.s_templates_p')));
    var tl = h('ul', { 'class': 'plain templates' });
    state.templates.forEach(function (tp) {
      tl.appendChild(h('li', {}, btn(tp.name, function (b) {
        KV.busy(b, true);
        api('/api/bundles/templates/' + encodeURIComponent(tp.key), { method: 'POST' }).then(function (r) {
          KV.busy(b, false);
          if (!r.ok) { flash(KV.errMsg(r), 'bad'); return; }
          flash(t('bundle.s_template_made'));
          loadAll().then(function (ok) {
            if (!ok) return;
            draw('items'); drawBundles();
            var made = state.bundles.filter(function (x) { return x.id === r.data.bundle.id; })[0];
            var slot2 = $('bundle-slot');
            if (slot2 && made && window.KV_CONFIG) {            /* the draft opens in the configurator, at the details step */
              window.KV_CONFIG.open(slot2, { bundle: made, fromTemplate: true, onDone: function (ch) { if (ch) reload('bundles'); } });
            }
          });
        });
      }, '', t('bundle.s_template_n', { name: tp.name }))));
    });
    p.appendChild(tl);
    p.appendChild(h('div', { 'class': 'actions' }, [
      btn(t('bundle.s_new_bundle'), function () {
        slot.textContent = '';
        if (window.KV_CONFIG) window.KV_CONFIG.open(slot, { onDone: function (changed) { if (changed) reload('bundles'); } });
      }, 'primary'),
      btn(t('bundle.c_advanced'), function () {            /* the older free-form editor, for a bundle of no particular type */
        slot.textContent = '';
        slot.appendChild(bundleForm(null, function (changed) { slot.textContent = ''; if (changed) reload('bundles'); }));
      }, 'small')]));
    slot.id = 'bundle-slot';
    p.appendChild(slot);
    if (!state.bundles.length) p.appendChild(h('p', { 'class': 'muted box' }, t('bundle.s_bundles_none')));
    var ul = h('ul', { 'class': 'list' });
    state.bundles.forEach(function (b) { ul.appendChild(bundleCard(b, slot)); });
    p.appendChild(ul);
  }

  /* =========================================================== stations */
  function drawStations() {
    var p = panels.stations;
    p.textContent = '';
    p.appendChild(h('h2', {}, t('bundle.tab_stations')));
    p.appendChild(h('p', { 'class': 'muted' }, t('bundle.s_stations_intro')));
    var codeBox = h('div', { 'aria-live': 'polite' });
    var name = input('text', '', { maxlength: '60' }), kind = select(KINDS.map(function (k) { return [k, t('bundle.s_kind_' + k)]; }), 'bar');
    var form = h('form', { 'class': 'card form', novalidate: '' });
    form.fields = { name: name, kind: kind };
    form.err = h('p', { 'class': 'error', role: 'alert' });
    var submit = h('button', { type: 'submit', 'class': 'btn primary' }, t('bundle.s_create_station'));
    form.appendChild(h('h3', {}, t('bundle.s_new_station')));
    form.appendChild(fld(t('bundle.s_station_name'), name, t('bundle.s_station_name_hint')));
    form.appendChild(fld(t('bundle.s_station_kind'), kind, t('bundle.s_station_kind_hint')));
    form.appendChild(form.err);
    form.appendChild(submit);
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      form.err.textContent = ''; clear([name, kind]);
      if (!name.value.trim()) { bad(name, t('bundle.s_name_required')); name.focus(); return; }
      KV.busy(submit, true);
      api('/api/stations', { method: 'POST', body: { name: name.value, kind: kind.value } }).then(function (r) {
        KV.busy(submit, false);
        if (!r.ok) { formError(form, r); return; }
        showCode(codeBox, r.data);
        loadAll().then(function (ok) { if (ok) drawStationList(listBox); });
        name.value = '';
      });
    });
    p.appendChild(form);
    p.appendChild(codeBox);
    var listBox = h('div', {});
    p.appendChild(listBox);
    drawStationList(listBox);
  }

  function showCode(box, st) {
    box.textContent = '';
    var out = h('output', { 'class': 'bigcode mono' }, st.code);
    box.appendChild(h('section', { 'class': 'card note' }, [
      h('h3', {}, t('bundle.s_code_h', { name: st.name || '' })),
      h('p', {}, t('bundle.s_code_once')), out,
      h('p', {}, t('bundle.s_login_at') + ' ' + location.origin + '/station/?venue=' + state.venueId),
      btn(t('common.copy'), function () { KV.copy(st.code); })
    ]));
  }

  function drawStationList(box) {
    box.textContent = '';
    if (!state.stations.length) { box.appendChild(h('p', { 'class': 'muted box' }, t('bundle.s_stations_none'))); return; }
    var ul = h('ul', { 'class': 'list' });
    state.stations.forEach(function (s) {
      var logBox = h('div', {}), codeBox = h('div', { 'aria-live': 'polite' });
      var li = h('li', { 'class': 'card station' + (s.active ? '' : ' off') });
      var title = h('h3', {}, [s.name, badge(t('bundle.s_kind_' + s.kind))]);
      if (!s.active) title.appendChild(badge(t('bundle.s_revoked'), 'bad'));
      li.appendChild(title);
      li.appendChild(h('p', { 'class': 'muted' }, t('bundle.s_redeemed_n', { n: s.redeemed }) + ' · ' +
        (s.last_login_at ? t('bundle.s_last_login', { when: KV.when(s.last_login_at) }) : t('bundle.s_never_logged'))));
      var actions = h('div', { 'class': 'actions' });
      if (s.active) {
        actions.appendChild(btn(t('bundle.s_new_code'), function () {
          api('/api/stations/' + encodeURIComponent(s.id) + '/code', { method: 'POST' }).then(function (r) {
            if (!r.ok) { flash(KV.errMsg(r), 'bad'); return; }
            showCode(codeBox, { code: r.data.code, name: s.name });
          });
        }, '', t('bundle.s_new_code') + ': ' + s.name));
        var armed = false, timer = 0;
        actions.appendChild(btn(t('bundle.s_revoke'), function (b) {
          if (!armed) {   /* two taps: revoking ends the staff's session at once */
            armed = true; b.textContent = t('bundle.s_revoke_confirm');
            timer = setTimeout(function () { armed = false; b.textContent = t('bundle.s_revoke'); }, 5000);
            return;
          }
          clearTimeout(timer);
          api('/api/stations/' + encodeURIComponent(s.id), { method: 'DELETE' }).then(function (r) {
            if (!r.ok) { flash(KV.errMsg(r), 'bad'); return; }
            reload('stations');
          });
        }, '', t('bundle.s_revoke') + ': ' + s.name));
      }
      actions.appendChild(btn(t('bundle.s_log'), function () {
        api('/api/stations/' + encodeURIComponent(s.id) + '/log').then(function (r) {
          logBox.textContent = '';
          if (!r.ok) { flash(KV.errMsg(r), 'bad'); return; }
          var l = h('ul', { 'class': 'plain station-log' });
          if (!r.data.log.length) l.appendChild(h('li', { 'class': 'muted' }, t('bundle.s_log_none')));
          r.data.log.forEach(function (e) { l.appendChild(h('li', {}, [h('span', {}, KV.when(e.at)), h('strong', {}, t('bundle.res_' + e.result)), h('span', {}, e.label || '')])); });
          logBox.appendChild(l);
        });
      }, '', t('bundle.s_log') + ': ' + s.name));
      li.appendChild(actions); li.appendChild(codeBox); li.appendChild(logBox);
      ul.appendChild(li);
    });
    box.appendChild(ul);
  }

  /* what the bundle configurator (configurator.js) uses */
  window.KV_SETTINGS = { state: state, lang: lang, api: api, nm: nm, uid: uid, input: input, select: select, check: check, fld: fld, bad: bad,
    btn: btn, flash: flash, itemById: itemById, eventOptions: eventOptions, toBani: toBani, fromBani: fromBani, toInt: toInt,
    localInput: localInput, previewSpec: previewSpec, refTicketPrice: refTicketPrice, showTab: showTab };

  /* =========================================================== start */
  $('f-login').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var k = $('key').value.trim();
    if (!k) { $('key-msg').textContent = t('js.v_key'); $('key').setAttribute('aria-invalid', 'true'); return; }
    KV.store.set(KV.KEY, k);
    $('key').value = ''; $('key-msg').textContent = '';
    start();
  });
  $('logout').addEventListener('click', function () { KV.store.del(KV.KEY); showLogin(''); });
  function start() {
    if (!KV.store.get(KV.KEY)) { showLogin(''); return; }
    loadAll().then(function (ok) { if (ok) { draw(); showTab('items'); } });
  }
  start();
})();
