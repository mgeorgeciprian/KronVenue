/* /settings: the bundle configurator. A step-by-step flow: 1 type, 2 what is in it and the price, 3 availability, 4 review and
   publish, with a live preview of exactly what the buyer will see (the same card as the event page, from bundles.js).
   Plain forms: radios, fields, selects and buttons; Enter goes to the next step; nothing is drag-only. Text from the server
   goes in as text. The server checks everything again; its answer names the field, and the flow returns to the step that
   field belongs to. settings.js hands over its helpers as window.KV_SETTINGS. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, h = KV.h, $ = KV.$;
  var S = null;                                             /* window.KV_SETTINGS, read when a flow opens */
  var TYPES = ['food', 'ticket_food', 'ticket_merch', 'family'];
  var STEPS = ['type', 'details', 'when', 'publish'];
  var FIELD_STEP = { kind: 'type', name_ro: 'details', name_en: 'details', desc_ro: 'details', desc_en: 'details', note_ro: 'details',
    note_en: 'details', ticket_qty: 'details', price_bani: 'details', ticket_value_bani: 'details', items: 'details', perks: 'details',
    sizes: 'details', event_id: 'when', sale_from: 'when', sale_until: 'when', stock: 'when', max_per_order: 'when', active: 'publish' };
  var cur = null;                                           /* the open flow */

  function typeTitle(kind) {
    return { food: t('bundle.c_type_food'), ticket_food: t('bundle.c_type_ticket_food'), ticket_merch: t('bundle.c_type_ticket_merch'),
      family: t('bundle.c_type_family') }[kind] || kind;
  }
  function typeText(kind) {
    return { food: t('bundle.c_type_food_d'), ticket_food: t('bundle.c_type_ticket_food_d'), ticket_merch: t('bundle.c_type_ticket_merch_d'),
      family: t('bundle.c_type_family_d') }[kind] || '';
  }
  function stepTitle(step) {
    return { type: t('bundle.c_step_type'), details: t('bundle.c_step_details'), when: t('bundle.c_step_when'), publish: t('bundle.c_step_publish') }[step];
  }

  /* ---------------------------------------------------------------- the draft: what the venue has typed so far (strings) */
  function blank(kind) {
    return { id: null, kind: kind || '', name_ro: '', name_en: '', desc_ro: '', desc_en: '', note_ro: '', note_en: '',
      ticket_qty: '1', price: '', ticket_value: '', sizes: [], items: [], perks: [], event_id: '', sale_from: '', sale_until: '',
      stock: '', max_per_order: '10', active: false };
  }
  function fromBundle(b) {
    var d = blank(b.kind);
    d.id = b.id; d.name_ro = b.name_ro; d.name_en = b.name_en; d.desc_ro = b.desc_ro; d.desc_en = b.desc_en;
    d.note_ro = b.note_ro || ''; d.note_en = b.note_en || '';
    d.ticket_qty = String(b.ticket_qty || 1);
    d.price = b.kind === 'family' ? '' : S.fromBani(b.price_bani);
    d.ticket_value = b.ticket_value_bani === null || b.ticket_value_bani === undefined ? '' : S.fromBani(b.ticket_value_bani);
    d.sizes = (b.sizes || []).map(function (s) {
      return { size: String(s.size), price: S.fromBani(s.price_bani), part: s.ticket_value_bani === null ? '' : S.fromBani(s.ticket_value_bani) };
    });
    d.items = b.items.map(function (i) {
      return { item_id: i.item_id, qty: String(i.qty), chooses: !!i.buyer_chooses, variant_id: i.variant_id || '', per_person: !!i.per_person };
    });
    d.perks = b.perks.map(function (p) {
      return { ro: p.label_ro, en: p.label_en, qty: String(p.qty), kind: p.station_kind, per_person: !!p.per_person, age: !!p.age_restricted };
    });
    d.event_id = b.event_id || ''; d.sale_from = S.localInput(b.sale_from); d.sale_until = S.localInput(b.sale_until);
    d.stock = b.stock === null ? '' : String(b.stock); d.max_per_order = String(b.max_per_order); d.active = !!b.active;
    return d;
  }
  function num(s, dflt) { var n = S.toInt(s); return n === null || Number.isNaN(n) ? dflt : n; }
  function bani(s) { var n = S.toBani(s); return n === null || Number.isNaN(n) ? 0 : n; }

  /* the draft as the API's body (numbers parsed; the checks happen on the server and, before Next, in validate()) */
  function toBody(d, active) {
    var kind = d.kind;
    var body = { kind: kind, name_ro: d.name_ro, name_en: d.name_en, desc_ro: d.desc_ro, desc_en: d.desc_en, note_ro: d.note_ro, note_en: d.note_en,
      event_id: d.event_id || null, sale_from: d.sale_from || null, sale_until: d.sale_until || null, max_per_order: num(d.max_per_order, 10),
      stock: d.stock === '' ? null : num(d.stock, 0), active: active,
      items: d.items.map(function (r) {
        return { item_id: r.item_id, qty: num(r.qty, 1), buyer_chooses: !!r.chooses, variant_id: r.chooses ? null : (r.variant_id || null), per_person: !!r.per_person };
      }),
      perks: kind === 'ticket_food' || kind === 'family' ? d.perks.map(function (p) {
        return { label_ro: p.ro, label_en: p.en, qty: num(p.qty, 1), station_kind: p.kind, per_person: !!p.per_person, age_restricted: !!p.age };
      }) : [] };
    if (kind === 'family') {
      body.sizes = d.sizes.map(function (s) {
        var part = S.toBani(s.part);
        return { size: num(s.size, 0), price_bani: bani(s.price), ticket_value_bani: part === null || Number.isNaN(part) ? null : part };
      });
    } else {
      body.price_bani = bani(d.price);
      if (kind !== 'food') {
        body.ticket_qty = num(d.ticket_qty, 1);
        var tv = S.toBani(d.ticket_value);
        body.ticket_value_bani = tv === null || Number.isNaN(tv) ? null : tv;
      }
    }
    return body;
  }

  /* ---------------------------------------------------------------- the preview: the SAME card the buyer gets */
  function draftView(d) {
    var view = { id: 'draft', kind: d.kind, name_ro: d.name_ro, name_en: d.name_en, desc_ro: d.desc_ro, desc_en: d.desc_en,
      note_ro: d.note_ro, note_en: d.note_en, ticket_qty: d.kind === 'food' || d.kind === 'family' ? 0 : num(d.ticket_qty, 1),
      price_bani: bani(d.price), max_per_order: Math.min(Math.max(num(d.max_per_order, 10), 1), 10),
      stock: d.stock === '' ? null : num(d.stock, 0), event_id: d.event_id || null,
      items: d.items.map(function (r, i) {
        return { id: 'i' + i, item_id: r.item_id, qty: num(r.qty, 1), buyer_chooses: !!r.chooses, variant_id: r.variant_id || null, per_person: !!r.per_person };
      }),
      perks: d.perks.map(function (p) { return { label_ro: p.ro, label_en: p.en, qty: num(p.qty, 1), station_kind: p.kind, per_person: !!p.per_person, age_restricted: !!p.age }; }),
      sizes: d.sizes.filter(function (s) { return num(s.size, 0) >= 1; }).map(function (s) {
        return { size: num(s.size, 0), price_bani: bani(s.price) };
      }).sort(function (a, b) { return a.size - b.size; }) };
    if (d.kind === 'family' && view.sizes.length) view.price_bani = Math.min.apply(null, view.sizes.map(function (s) { return s.price_bani; }));
    return view;
  }
  function renderPreview() {
    if (!cur || !cur.previewBox) return;
    var d = cur.draft, box = cur.previewBox;
    if (cur.refreshInfo) cur.refreshInfo();   /* the per-size ticket part follows the items too */
    box.textContent = '';
    if (!d.kind) { box.appendChild(h('p', { 'class': 'muted' }, t('bundle.c_preview_wait'))); return; }
    var ref = S.refTicketPrice(d.event_id || '');
    var ul = h('ul', { 'class': 'list bundle-list' });
    if (window.KV_BUNDLE_UI) ul.appendChild(window.KV_BUNDLE_UI.card(S.previewSpec(draftView(d), ref.price), { preview: true }));
    box.appendChild(ul);
    box.appendChild(h('p', { 'class': 'hint' }, ref.event ? t('bundle.c_ref_price', { event: ref.event, price: KV.money(ref.price) })
      : ref.price ? t('bundle.c_ref_price_all', { price: KV.money(ref.price) }) : t('bundle.c_ref_none')));
  }

  /* ---------------------------------------------------------------- one control that keeps the draft up to date */
  function bind(control, key, obj) {
    obj = obj || cur.draft;
    control.addEventListener('input', function () {
      obj[key] = control.type === 'checkbox' ? control.checked : control.value;
      S.bad(control, '');
      renderPreview();
    });
    control.addEventListener('change', function () { obj[key] = control.type === 'checkbox' ? control.checked : control.value; renderPreview(); });
    return control;
  }
  function reg(name, control) { cur.fields[name] = control; return control; }
  /* a group of rows (items, perks, sizes): the list, then ONE message line under it, so a refusal has somewhere to show */
  function grouped(form, box, name) {
    box.id = 'cfg-' + name;
    box.tabIndex = -1;
    form.appendChild(box);
    form.appendChild(h('p', { 'class': 'msg', id: box.id + '-msg', role: 'status' }));
    reg(name, box);
  }
  function textField(form, label, key, name, opts) {
    opts = opts || {};
    var c = S.input(opts.type || 'text', cur.draft[key], opts.attrs || { maxlength: '80' });
    bind(c, key);
    form.appendChild(S.fld(label, reg(name || key, c), opts.hint));
    return c;
  }

  /* ---------------------------------------------------------------- items inside the bundle */
  function categoryOk(kind, item) {
    if (kind === 'food' || kind === 'ticket_food') return item.category === 'concession';
    if (kind === 'ticket_merch') return item.category !== 'concession';
    return true;
  }
  function itemChoices(kind) {
    return S.state.items.filter(function (i) { return i.active && categoryOk(kind, i); });
  }
  function itemRows(form) {
    var d = cur.draft, kind = d.kind;
    var box = h('ul', { 'class': 'plain bundle-rows' });
    var choices = itemChoices(kind);
    form.appendChild(h('h4', {}, t('bundle.s_items_inside')));
    form.appendChild(h('p', { 'class': 'hint' }, kind === 'family' ? t('bundle.c_items_hint_family') : t('bundle.c_items_hint')));
    if (!choices.length) {
      var none = kind === 'ticket_merch' ? t('bundle.c_items_none_merch') : t('bundle.c_items_none_food');
      form.appendChild(h('p', { 'class': 'card note' }, none));
      form.appendChild(S.btn(t('bundle.c_go_items'), function () { S.showTab('items', true); }, 'small'));
    }
    function draw() {
      box.textContent = '';
      d.items.forEach(function (r, i) { box.appendChild(oneItemRow(r, i)); });
    }
    function oneItemRow(r, i) {
      var mine = choices.slice(), known = S.itemById(r.item_id);
      if (known && mine.indexOf(known) < 0) mine.unshift(known);        /* an item that is switched off still shows in its own row */
      if (!mine.length) return h('li', {});
      var sel = S.select(mine.map(function (it) { return [it.id, S.nm(it, 'name')]; }), r.item_id || mine[0].id);
      sel.setAttribute('aria-label', t('bundle.s_item'));
      if (!r.item_id) r.item_id = mine[0].id;
      var qty = S.input('number', r.qty, { min: '1', max: '10', inputmode: 'numeric', 'aria-label': t('bundle.js_qty') });
      var extra = h('span', { 'class': 'inline' });
      var li = h('li', { 'class': 'row' }, [sel, qty]);
      function variants() { var it = S.itemById(r.item_id); return ((it && it.variants) || []).filter(function (v) { return v.active; }); }
      function drawExtra() {
        extra.textContent = '';
        var vs = variants();
        if (vs.length > 1) {
          var ch = S.check(t('bundle.s_buyer_chooses'), r.chooses);
          ch.el.addEventListener('change', function () { r.chooses = ch.el.checked; if (!r.chooses && !r.variant_id) r.variant_id = vs[0].id; drawExtra(); renderPreview(); });
          extra.appendChild(ch.wrap);
          if (!r.chooses) {
            var fixed = h('select', { id: S.uid('s'), 'aria-label': t('bundle.s_fixed_variant') });
            vs.forEach(function (v) { fixed.appendChild(h('option', { value: v.id }, v.label || t('bundle.js_standard'))); });
            fixed.value = r.variant_id || vs[0].id; r.variant_id = fixed.value;
            fixed.addEventListener('change', function () { r.variant_id = fixed.value; renderPreview(); });
            extra.appendChild(fixed);
          }
        } else { r.chooses = false; r.variant_id = ''; }
        if (kind === 'family') {
          var pp = S.check(t('bundle.c_each_person'), r.per_person);
          pp.el.addEventListener('change', function () { r.per_person = pp.el.checked; renderPreview(); });
          extra.appendChild(pp.wrap);
        }
      }
      sel.addEventListener('change', function () { r.item_id = sel.value; r.variant_id = ''; r.chooses = variants().length > 1; drawExtra(); renderPreview(); });
      qty.addEventListener('input', function () { r.qty = qty.value; renderPreview(); });
      if (r.chooses === undefined) r.chooses = variants().length > 1;
      drawExtra();
      li.appendChild(extra);
      li.appendChild(S.btn(t('bundle.s_remove'), function () { d.items.splice(i, 1); draw(); renderPreview(); }, 'small'));
      return li;
    }
    grouped(form, box, 'items');
    if (choices.length) {
      form.appendChild(S.btn(t('bundle.s_add_item'), function () {
        var first = choices[0];
        d.items.push({ item_id: first.id, qty: '1', chooses: (first.variants || []).filter(function (v) { return v.active; }).length > 1, variant_id: '', per_person: false });
        draw(); renderPreview();
      }, 'small'));
    }
    draw();
  }

  function perkRows(form) {
    var d = cur.draft, kind = d.kind, box = h('ul', { 'class': 'plain bundle-rows' });
    form.appendChild(h('h4', {}, t('bundle.s_perks')));
    form.appendChild(h('p', { 'class': 'hint' }, t('bundle.s_perks_hint')));
    function draw() {
      box.textContent = '';
      d.perks.forEach(function (p, i) {
        var ro = S.input('text', p.ro, { maxlength: '60', 'aria-label': t('bundle.s_perk_ro') });
        var en = S.input('text', p.en, { maxlength: '60', 'aria-label': t('bundle.s_perk_en') });
        var qty = S.input('number', p.qty, { min: '1', max: '10', 'aria-label': t('bundle.js_qty') });
        var at = S.select(['bar', 'merch', 'other'].map(function (k) { return [k, t('bundle.s_perk_at_' + k)]; }), p.kind);
        at.setAttribute('aria-label', t('bundle.s_perk_station'));
        ro.addEventListener('input', function () { p.ro = ro.value; renderPreview(); });
        en.addEventListener('input', function () { p.en = en.value; renderPreview(); });
        qty.addEventListener('input', function () { p.qty = qty.value; renderPreview(); });
        at.addEventListener('change', function () { p.kind = at.value; });
        var kids = [ro, en, qty, at];
        if (kind === 'family') {
          var pp = S.check(t('bundle.c_each_person'), p.per_person);
          pp.el.addEventListener('change', function () { p.per_person = pp.el.checked; renderPreview(); });
          kids.push(pp.wrap);
        }
        var alc = S.check(t('age.item_flag'), p.age);        /* a free beer: ticked by the venue, never guessed from the name */
        alc.el.addEventListener('change', function () { p.age = alc.el.checked; renderPreview(); });
        kids.push(alc.wrap);
        kids.push(S.btn(t('bundle.s_remove'), function () { d.perks.splice(i, 1); draw(); renderPreview(); }, 'small'));
        box.appendChild(h('li', { 'class': 'row' }, kids));
      });
    }
    grouped(form, box, 'perks');
    form.appendChild(S.btn(t('bundle.s_add_perk'), function () {
      d.perks.push({ ro: '', en: '', qty: '1', kind: 'bar', per_person: false, age: false }); draw(); renderPreview();
    }, 'small'));
    draw();
  }

  /* ---------------------------------------------------------------- the size table of a family pack */
  function sizeTable(form) {
    var d = cur.draft, box = h('ul', { 'class': 'plain cfg-sizes' }), info = h('p', { 'class': 'hint', 'aria-live': 'polite' });
    form.appendChild(h('h4', {}, t('bundle.c_sizes_h')));
    form.appendChild(h('p', { 'class': 'hint' }, t('bundle.c_sizes_hint')));
    function listTotal(people) {
      var total = 0;
      d.items.forEach(function (r) {
        var it = S.itemById(r.item_id);
        if (it) total += it.price_bani * num(r.qty, 1) * (r.per_person ? people : 1);
      });
      return total;
    }
    function showInfo() {
      info.textContent = d.sizes.map(function (s) {
        var n = num(s.size, 0), price = bani(s.price), items = listTotal(n);
        var declared = S.toBani(s.part);
        var part = n < 1 ? 0 : declared !== null && !Number.isNaN(declared) ? Math.min(declared, price) : Math.max(0, price - items);
        return t('bundle.c_size_info', { n: n, part: KV.money(part), items: KV.money(items) });
      }).join(' ');
    }
    function draw() {
      box.textContent = '';
      d.sizes.forEach(function (s, i) {
        var people = S.input('number', s.size, { min: '1', max: '10', inputmode: 'numeric', 'aria-label': t('bundle.c_size_people') });
        var price = S.input('text', s.price, { inputmode: 'decimal', maxlength: '12', 'aria-label': t('bundle.c_size_price') });
        var part = S.input('text', s.part, { inputmode: 'decimal', maxlength: '12', 'aria-label': t('bundle.c_size_part') });
        [[people, 'size'], [price, 'price'], [part, 'part']].forEach(function (p) {
          p[0].addEventListener('input', function () { s[p[1]] = p[0].value; S.bad(p[0], ''); showInfo(); renderPreview(); });
        });
        box.appendChild(h('li', { 'class': 'row' }, [
          h('label', { 'class': 'cfg-cell' }, [h('span', {}, t('bundle.c_size_people')), people]),
          h('label', { 'class': 'cfg-cell' }, [h('span', {}, t('bundle.c_size_price')), price]),
          h('label', { 'class': 'cfg-cell' }, [h('span', {}, t('bundle.c_size_part')), part]),
          S.btn(t('bundle.s_remove'), function () { d.sizes.splice(i, 1); draw(); renderPreview(); }, 'small', t('bundle.c_size_remove', { n: s.size }))
        ]));
        s.controls = { people: people, price: price, part: part };
      });
      showInfo();
    }
    cur.refreshInfo = showInfo;
    grouped(form, box, 'sizes');
    form.appendChild(S.btn(t('bundle.c_sizes_add'), function () {
      var used = d.sizes.map(function (s) { return num(s.size, 0); });
      var next = 2; while (used.indexOf(next) >= 0 && next < 10) next += 1;
      d.sizes.push({ size: String(next), price: '', part: '' }); draw(); renderPreview();
      var last = d.sizes[d.sizes.length - 1].controls; if (last) last.price.focus();
    }, 'small'));
    form.appendChild(info);

    /* helper: base price + price per extra person fills the table (the server does the arithmetic: one rule, one place) */
    var base = { size: '2', price: '', extra: '', from: '2', to: '5' };
    var hb = S.input('number', base.size, { min: '1', max: '10' }), hp = S.input('text', base.price, { inputmode: 'decimal' });
    var he = S.input('text', base.extra, { inputmode: 'decimal' });
    var hf = S.input('number', base.from, { min: '1', max: '10' }), ht = S.input('number', base.to, { min: '1', max: '10' });
    var herr = h('p', { 'class': 'msg', role: 'status' });
    var fill = S.btn(t('bundle.c_helper_apply'), function (btn) {
      herr.textContent = ''; herr.className = 'msg';
      var bs = S.toInt(hb.value), bp = S.toBani(hp.value), ex = S.toBani(he.value), a = S.toInt(hf.value), z = S.toInt(ht.value);
      if ([bs, a, z].some(function (n) { return n === null || Number.isNaN(n); }) || bp === null || Number.isNaN(bp) || ex === null || Number.isNaN(ex) || a > z) {
        herr.textContent = t('bundle.c_helper_bad'); herr.className = 'msg bad'; return;
      }
      var sizes = []; for (var n = a; n <= z; n++) sizes.push(n);
      KV.busy(btn, true);
      S.api('/api/bundles/family-prices', { method: 'POST', body: { sizes: sizes, base_size: bs, base_price_bani: bp, extra_person_bani: ex } }).then(function (r) {
        KV.busy(btn, false);
        if (!r.ok) { herr.textContent = KV.errMsg(r); herr.className = 'msg bad'; return; }
        var old = {}; d.sizes.forEach(function (s) { old[s.size] = s.part; });
        d.sizes = r.data.prices.map(function (p) { return { size: String(p.size), price: S.fromBani(p.price_bani), part: old[String(p.size)] || '' }; });
        draw(); renderPreview();
        herr.textContent = t('bundle.c_helper_done'); herr.className = 'msg ok';
      });
    });
    var det = h('details', { 'class': 'more' }, [h('summary', {}, t('bundle.c_helper_h')), h('div', { 'class': 'cfg-helper' }, [
      S.fld(t('bundle.c_helper_base_size'), hb), S.fld(t('bundle.c_helper_base_price'), hp), S.fld(t('bundle.c_helper_extra'), he, t('bundle.c_helper_extra_hint')),
      S.fld(t('bundle.c_helper_from'), hf), S.fld(t('bundle.c_helper_to'), ht), fill, herr])]);
    if (!d.sizes.length) det.open = true;
    form.appendChild(det);
    draw();
  }

  /* ---------------------------------------------------------------- the four steps */
  function stepType(form) {
    var d = cur.draft;
    form.appendChild(h('p', { 'class': 'muted' }, t('bundle.c_type_p')));
    var set = h('fieldset', { 'class': 'type-options' }, [h('legend', {}, t('bundle.c_type_h'))]);
    TYPES.forEach(function (kind) {
      var r = h('input', { type: 'radio', name: 'cfg-kind', id: 'cfg-kind-' + kind, value: kind });
      r.checked = d.kind === kind;
      if (cur.locked) r.disabled = true;
      r.addEventListener('change', function () { if (r.checked) { d.kind = kind; S.bad(first, ''); renderPreview(); } });
      set.appendChild(h('div', { 'class': 'type-option' + (d.kind === kind ? ' on' : '') }, [r,
        h('label', { 'for': r.id }, [h('strong', {}, typeTitle(kind)), h('span', { 'class': 'muted' }, typeText(kind))])]));
    });
    var first = set.querySelector('input');
    form.appendChild(set);
    form.appendChild(h('p', { 'class': 'msg', id: first.id + '-msg', role: 'status' }));      /* S.bad(first, ...) writes here */
    if (cur.locked) form.appendChild(h('p', { 'class': 'hint' }, t('bundle.c_locked')));
    reg('kind', first);
  }

  function stepDetails(form) {
    var d = cur.draft, kind = d.kind;
    form.appendChild(h('p', { 'class': 'muted' }, {
      food: t('bundle.c_details_food_p'), ticket_food: t('bundle.c_details_ticket_food_p'),
      ticket_merch: t('bundle.c_details_ticket_merch_p'), family: t('bundle.c_details_family_p') }[kind]));
    textField(form, t('bundle.s_name_ro'), 'name_ro');
    textField(form, t('bundle.s_name_en'), 'name_en');
    textField(form, t('bundle.s_desc_ro'), 'desc_ro', null, { attrs: { maxlength: '400' } });
    textField(form, t('bundle.s_desc_en'), 'desc_en', null, { attrs: { maxlength: '400' } });
    if (kind === 'family') {
      textField(form, t('bundle.c_note_ro'), 'note_ro', null, { attrs: { maxlength: '120' }, hint: t('bundle.c_note_hint') });
      textField(form, t('bundle.c_note_en'), 'note_en', null, { attrs: { maxlength: '120' } });
    }
    if (kind === 'ticket_food' || kind === 'ticket_merch') {
      textField(form, t('bundle.s_ticket_qty'), 'ticket_qty', null, { type: 'number', attrs: { min: '1', max: '10', inputmode: 'numeric' }, hint: t('bundle.c_tickets_hint') });
    }
    itemRows(form);
    if (kind === 'ticket_food' || kind === 'family') perkRows(form);
    if (kind === 'family') {
      sizeTable(form);
    } else {
      textField(form, t('bundle.s_bundle_price'), 'price', 'price_bani', { attrs: { inputmode: 'decimal', maxlength: '12' },
        hint: kind === 'food' ? t('bundle.c_price_food_hint') : t('bundle.s_bundle_price_hint') });
      if (kind !== 'food') {
        textField(form, t('bundle.s_ticket_value'), 'ticket_value', 'ticket_value_bani', { attrs: { inputmode: 'decimal', maxlength: '12' }, hint: t('bundle.s_ticket_value_hint') });
        var note = h('p', { 'class': 'hint', 'aria-live': 'polite' });
        form.appendChild(note);
        cur.valueNote = function () {
          var total = 0;
          d.items.forEach(function (r) { var it = S.itemById(r.item_id); if (it) total += it.price_bani * num(r.qty, 1); });
          var price = S.toBani(d.price), declared = S.toBani(d.ticket_value);
          if (price === null || Number.isNaN(price)) { note.textContent = ''; return; }
          var part = declared !== null && !Number.isNaN(declared) ? Math.min(declared, price) : Math.max(0, price - total);
          note.textContent = t('bundle.s_value_info', { items: KV.money(total), part: KV.money(part) });
        };
        ['price', 'ticket_value'].forEach(function (k) { cur.fields[k === 'price' ? 'price_bani' : 'ticket_value_bani'].addEventListener('input', cur.valueNote); });
        cur.valueNote();
      } else {
        form.appendChild(h('p', { 'class': 'hint' }, t('bundle.c_food_commission')));
      }
    }
  }

  function stepWhen(form) {
    var d = cur.draft;
    form.appendChild(h('p', { 'class': 'muted' }, t('bundle.c_when_p')));
    var ev = S.select(S.eventOptions(), d.event_id);
    bind(ev, 'event_id');
    form.appendChild(S.fld(t('bundle.s_event'), reg('event_id', ev), t('bundle.s_event_hint')));
    textField(form, t('bundle.s_sale_from'), 'sale_from', null, { type: 'datetime-local', attrs: {}, hint: t('bundle.s_window_hint') });
    textField(form, t('bundle.s_sale_until'), 'sale_until', null, { type: 'datetime-local', attrs: {} });
    textField(form, t('bundle.s_bundle_stock'), 'stock', null, { type: 'number', attrs: { min: '0', inputmode: 'numeric' }, hint: t('bundle.s_bundle_stock_hint') });
    textField(form, t('bundle.s_max_per_order'), 'max_per_order', null, { type: 'number', attrs: { min: '1', max: '10', inputmode: 'numeric' } });
  }

  function summaryRow(label, value) { return h('div', {}, [h('dt', {}, label), h('dd', {}, value)]); }
  function stepPublish(form) {
    var d = cur.draft, view = draftView(d), kids = [];
    form.appendChild(h('p', { 'class': 'muted' }, t('bundle.c_publish_p')));
    kids.push(summaryRow(t('bundle.c_sum_type'), typeTitle(d.kind)));
    kids.push(summaryRow(t('bundle.c_sum_name'), S.nm(d, 'name') || '-'));
    var inc = [];
    if (d.kind === 'family') inc.push(t('bundle.js_incl_tickets_each'));
    else if (d.kind !== 'food') inc.push(t('bundle.js_incl_tickets', { n: num(d.ticket_qty, 1) }));
    d.items.forEach(function (r) { var it = S.itemById(r.item_id); if (it) inc.push(num(r.qty, 1) + ' × ' + S.nm(it, 'name') + (r.per_person ? ' (' + t('bundle.c_each_person') + ')' : '')); });
    d.perks.forEach(function (p) { inc.push(num(p.qty, 1) + ' × ' + (S.lang === 'en' ? p.en || p.ro : p.ro || p.en)); });
    kids.push(summaryRow(t('bundle.c_sum_items'), inc.join('; ') || '-'));
    if (d.kind === 'family') {
      kids.push(summaryRow(t('bundle.c_sum_sizes'), view.sizes.map(function (s) { return t('bundle.js_size_option', { n: s.size, price: KV.money(s.price_bani) }); }).join(' · ') || '-'));
    } else {
      kids.push(summaryRow(t('bundle.c_sum_price'), KV.money(bani(d.price))));
    }
    var ev = d.event_id ? S.state.events.filter(function (e) { return e.id === d.event_id; })[0] : null;
    var when = [ev ? ev.title : t('bundle.s_all_events')];
    if (d.sale_from || d.sale_until) when.push((d.sale_from || '...') + ' → ' + (d.sale_until || '...'));
    if (d.stock !== '') when.push(t('bundle.s_bundle_stock') + ': ' + d.stock);
    when.push(t('bundle.c_sum_max', { n: num(d.max_per_order, 10) }));
    kids.push(summaryRow(t('bundle.c_sum_when'), when.join('; ')));
    form.appendChild(h('dl', { 'class': 'summary' }, kids));
  }

  /* ---------------------------------------------------------------- checks before Next */
  function validate(step) {
    var d = cur.draft, kind = d.kind, bad = null;
    function fail(control, text) { if (!bad) bad = control; S.bad(control, text); }
    if (step === 'type') {
      if (!kind) fail(cur.fields.kind, t('bundle.c_type_need'));
    } else if (step === 'details') {
      if (!d.name_ro.trim() && !d.name_en.trim()) fail(cur.fields.name_ro, t('bundle.s_name_required'));
      if (kind === 'family') {
        var seen = {};
        if (!d.sizes.length) fail(cur.fields.sizes, t('bundle.c_sizes_need'));
        d.sizes.forEach(function (s) {
          var n = S.toInt(s.size), p = S.toBani(s.price);
          if (n === null || Number.isNaN(n) || n < 1 || n > 10 || seen[n]) fail(s.controls.people, t('bundle.c_size_bad'));
          else seen[n] = true;
          if (p === null || Number.isNaN(p)) fail(s.controls.price, t('bundle.s_price_bad'));
          var part = S.toBani(s.part);
          if (Number.isNaN(part)) fail(s.controls.part, t('bundle.s_price_bad'));
        });
      } else {
        var price = S.toBani(d.price);
        if (price === null || Number.isNaN(price)) fail(cur.fields.price_bani, t('bundle.c_need_price'));
        else if (kind === 'food' && price <= 0) fail(cur.fields.price_bani, t('bundle.v_food_price'));
        if (kind !== 'food') {
          var tq = S.toInt(d.ticket_qty);
          if (tq === null || Number.isNaN(tq) || tq < 1 || tq > 10) fail(cur.fields.ticket_qty, t('bundle.s_int_bad', { lo: 1, hi: 10 }));
          var tv = S.toBani(d.ticket_value);
          if (Number.isNaN(tv)) fail(cur.fields.ticket_value_bani, t('bundle.s_price_bad'));
        }
      }
      if ((kind === 'food' || kind === 'ticket_merch') && !d.items.length) fail(cur.fields.items, t('bundle.c_need_items'));
      if (kind === 'ticket_food' && !d.items.length && !d.perks.length) fail(cur.fields.items, t('bundle.v_need_food'));
      d.perks.forEach(function (p) { if (!p.ro.trim() && !p.en.trim()) fail(cur.fields.perks, t('bundle.v_perk_label', { n: 60 })); });
    } else if (step === 'when') {
      var mpo = S.toInt(d.max_per_order), st = S.toInt(d.stock);
      if (mpo === null || Number.isNaN(mpo) || mpo < 1 || mpo > 10) fail(cur.fields.max_per_order, t('bundle.s_int_bad', { lo: 1, hi: 10 }));
      if (d.stock !== '' && (st === null || Number.isNaN(st))) fail(cur.fields.stock, t('bundle.s_stock_bad'));
    }
    if (bad && bad.focus) bad.focus();
    return !bad;
  }

  /* ---------------------------------------------------------------- the shell, the step bar and the buttons */
  function render() {
    var slot = cur.slot;
    slot.textContent = '';
    cur.fields = {};
    cur.refreshInfo = null;
    var step = STEPS[cur.step];
    var title = h('h3', { id: 'cfg-h', tabindex: '-1' }, cur.draft.id ? t('bundle.s_edit_bundle') : t('bundle.s_new_bundle'));
    var bar = h('ol', { 'class': 'steps', 'aria-label': t('bundle.c_steps_aria') });
    STEPS.forEach(function (s, i) {
      var li = h('li', { 'class': i === cur.step ? 'current' : i < cur.step ? 'done' : '' }, [h('span', { 'class': 'n', 'aria-hidden': 'true' }, String(i + 1)), stepTitle(s)]);
      if (i === cur.step) li.setAttribute('aria-current', 'step');
      bar.appendChild(li);
    });
    var form = h('form', { novalidate: '', 'class': 'cfg-form', 'aria-labelledby': 'cfg-step-h' });
    form.appendChild(h('h4', { id: 'cfg-step-h', tabindex: '-1' }, [stepTitle(step), h('span', { 'class': 'muted' }, ' · ' + t('bundle.c_step_of', { n: cur.step + 1, total: STEPS.length }))]));
    if (cur.fromTemplate && cur.step === 1) form.appendChild(h('p', { 'class': 'card note' }, t('bundle.s_draft_note')));
    ({ type: stepType, details: stepDetails, when: stepWhen, publish: stepPublish }[step])(form);
    cur.err = h('p', { 'class': 'error', role: 'alert' });
    form.appendChild(cur.err);

    var actions = h('div', { 'class': 'actions' });
    var firstStep = cur.locked ? 1 : 0;
    if (cur.step > firstStep) actions.appendChild(S.btn(t('bundle.c_back'), function () { go(cur.step - 1, true); }));
    if (step !== 'publish') {
      actions.appendChild(h('button', { type: 'submit', 'class': 'btn primary' }, t('bundle.c_next')));
    } else if (cur.draft.id) {
      actions.appendChild(S.btn(t('bundle.c_save_changes'), function (b) { save(b, cur.draft.active); }, 'primary'));
      if (!cur.draft.active) actions.appendChild(S.btn(t('bundle.c_save_publish'), function (b) { save(b, true); }));
    } else {
      actions.appendChild(S.btn(t('bundle.c_publish'), function (b) { save(b, true); }, 'primary'));
      actions.appendChild(S.btn(t('bundle.c_save_draft'), function (b) { save(b, false); }));
    }
    actions.appendChild(S.btn(t('bundle.s_cancel'), function () { close(false); }));
    form.appendChild(actions);
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      if (step === 'publish') return;
      if (validate(step)) go(cur.step + 1, true);
    });

    cur.previewBox = h('div', { 'class': 'cfg-preview-box' });
    var aside = h('aside', { 'class': 'cfg-preview', 'aria-label': t('bundle.c_preview_h') }, [h('h4', {}, t('bundle.c_preview_h')), h('p', { 'class': 'hint' }, t('bundle.c_preview_p')), cur.previewBox]);
    slot.appendChild(h('section', { 'class': 'card configurator', 'aria-labelledby': 'cfg-h' }, [title, bar, h('div', { 'class': 'cfg-grid' }, [form, aside])]));
    renderPreview();
  }

  function go(i, focus) {
    cur.step = Math.max(cur.locked ? 1 : 0, Math.min(STEPS.length - 1, i));
    render();
    if (focus) { var hd = $('cfg-step-h'); if (hd) hd.focus(); }
    if (cur.slot.scrollIntoView) cur.slot.scrollIntoView({ block: 'nearest' });
  }

  function save(btn, active) {
    cur.err.textContent = '';
    KV.busy(btn, true);                                  /* every step was checked on the way here; the server checks again */
    var d = cur.draft;
    S.api(d.id ? '/api/bundles/' + encodeURIComponent(d.id) : '/api/bundles', { method: d.id ? 'PATCH' : 'POST', body: toBody(d, active) }).then(function (r) {
      KV.busy(btn, false);
      if (!r.ok) { serverError(r); return; }
      S.flash(active ? t('bundle.c_published') : t('bundle.c_saved_draft'));
      close(true);
    });
  }
  function serverError(r) {
    var field = (r.data || {}).field, step = FIELD_STEP[field], msg = KV.errMsg(r);
    if (step) {
      go(STEPS.indexOf(step), false);
      var c = cur.fields[field];
      if (c) { S.bad(c, msg); if (c.focus) c.focus(); return; }
    }
    cur.err.textContent = msg;
  }

  function close(changed) {
    var done = cur && cur.onDone;
    if (cur) cur.slot.textContent = '';
    cur = null;
    if (done) done(changed);
  }

  /* opts: {bundle: an existing bundle (edit) or null, fromTemplate: bool, kind: preselected type, onDone(changed)} */
  function open(slot, opts) {
    S = window.KV_SETTINGS;
    opts = opts || {};
    var d = opts.bundle ? fromBundle(opts.bundle) : blank(opts.kind || '');
    cur = { slot: slot, draft: d, step: opts.bundle ? 1 : 0, locked: !!opts.bundle, fromTemplate: !!opts.fromTemplate, onDone: opts.onDone, fields: {} };
    render();
    var hd = $('cfg-h'); if (hd) hd.focus();
  }

  window.KV_CONFIG = {
    open: open,
    refresh: function () { if (cur) render(); },      /* the catalogue changed in another tab: its lists are read again */
    isOpen: function () { return !!cur; }
  };
})();
