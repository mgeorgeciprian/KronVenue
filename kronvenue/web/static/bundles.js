/* Bundles and add-ons on the event page, and the card renderer that /settings reuses for its preview.
   Everything the server sent goes in as TEXT (h() and textContent), never as markup. The server prices and checks the order
   again whatever happens here. Rules for the page script (event.js): it reads window.KV_BUNDLES when it needs it.
   Types (the server's `kind`): family (pick how many people), ticket_food, ticket_merch, food (no ticket: a pre-order for the
   bar) and custom. The packs are shown grouped by type. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$, h = KV.h;
  var GROUPS = ['family', 'ticket_food', 'ticket_merch', 'food', 'custom'];

  var uid = 0;
  function nextId(prefix) { uid += 1; return prefix + uid; }

  /* "Only 3 left in M" / "Sold out" / '' */
  function stockHint(left, label) {
    if (left === null || left === undefined) return '';
    if (left <= 0) return t('bundle.js_sold_out');
    if (left > 5) return '';
    return label ? t('bundle.js_left_in', { n: left, label: label }) : t('bundle.js_left', { n: left });
  }

  /* "You save 37,00 RON compared with buying separately (77,00 RON)" or '' when there is nothing to save */
  function saveText(save, apart) {
    return save > 0 ? t('bundle.js_save', { save: KV.money(save), apart: KV.money(apart) }) : '';
  }

  /* <select> of the variants of one item: sold out ones are shown but cannot be picked */
  function variantSelect(id, variants, onChange) {
    var sel = h('select', { id: id, name: id });
    sel.appendChild(h('option', { value: '' }, t('bundle.js_choose')));
    variants.forEach(function (v) {
      var text = v.label || t('bundle.js_standard');
      if (v.sold_out) text += ' - ' + t('bundle.js_sold_out');
      else if (v.left !== null && v.left !== undefined && v.left <= 5) text += ' - ' + stockHint(v.left, '');
      var o = h('option', { value: v.id }, text);
      if (v.sold_out) o.disabled = true;
      sel.appendChild(o);
    });
    if (variants.length === 1 && !variants[0].sold_out) sel.value = variants[0].id;
    sel.addEventListener('change', onChange);
    return sel;
  }

  function field(id, labelText, control) {
    return h('div', { 'class': 'field' }, [h('label', { 'for': id }, labelText), control]);
  }

  /* one card for a bundle or an add-on. `spec` is a public-bundle object, or {addon: item} for an add-on.
     opts.onAdd(entry, msg) is called with {type, id, qty, choices, size, variantId, name, labels, unit, tickets, food};
     opts.preview disables the button. */
  function card(spec, opts) {
    opts = opts || {};
    var isAddon = !!spec.addon;
    var b = isAddon ? spec.addon : spec;
    var family = !isAddon && b.kind === 'family';
    var cardId = nextId('bc');
    var li = h('li', { 'class': 'card bundle kind-' + (isAddon ? 'addon' : (b.kind || 'custom')) + (b.sold_out ? ' soldout' : '') });
    li.appendChild(h('h3', {}, b.name));
    if (b.description) li.appendChild(h('p', { 'class': 'muted' }, b.description));
    if (b.note) li.appendChild(h('p', { 'class': 'hint bundle-note' }, b.note));
    var priceEl = h('p', { 'class': 'bundle-price' });
    var saveEl = h('p', { 'class': 'bundle-save', 'aria-live': 'polite' });
    li.appendChild(priceEl);
    li.appendChild(saveEl);

    /* what is inside */
    var incl = h('ul', { 'class': 'plain incl' });
    if (!isAddon) {
      if (family) incl.appendChild(h('li', {}, t('bundle.js_incl_tickets_each')));
      else if (b.ticket_qty > 0) incl.appendChild(h('li', {}, t('bundle.js_incl_tickets', { n: b.ticket_qty })));
      b.items.forEach(function (it) {
        var name = it.name;
        if (it.variants.length === 1 && it.variants[0].label) name += ' (' + it.variants[0].label + ')';
        incl.appendChild(h('li', {}, it.per_person ? t('bundle.js_per_person', { qty: it.qty, name: name }) : it.qty + ' × ' + name));
      });
      b.perks.forEach(function (p) {
        incl.appendChild(h('li', {}, p.per_person ? t('bundle.js_per_person', { qty: p.qty, name: p.label }) : p.qty + ' × ' + p.label));
      });
    }
    if (incl.children.length) li.appendChild(incl);
    if (!isAddon && b.kind === 'food') li.appendChild(h('p', { 'class': 'hint' }, t('bundle.js_food_note')));
    if (b.age_restricted) li.appendChild(h('p', { 'class': 'hint age-note' }, t('age.card_note')));   /* an item or perk marked "contains alcohol (18+)" */

    var selects = [];   /* {id: bundle item id (or '' for an add-on), el, item} */
    var hint = h('p', { 'class': 'hint stock', id: cardId + '-hint', 'aria-live': 'polite' });
    var msg = h('p', { 'class': 'msg', id: cardId + '-msg', role: 'status' });
    var single = isAddon && b.variants.length === 1 && !b.variants[0].label ? b.variants[0] : null;   /* no option to pick */

    /* the size of a family pack: how many people */
    var sizeSel = null;
    function chosenSize() {
      if (!sizeSel || !sizeSel.value) return null;
      return b.sizes.filter(function (s) { return String(s.size) === sizeSel.value; })[0] || null;
    }
    function showPrice() {
      var s = chosenSize();
      if (family) {
        priceEl.textContent = s ? KV.money(s.price_bani) : t('bundle.js_from', { price: KV.money(b.price_bani) });
        saveEl.textContent = s ? saveText(s.save_bani, s.separate_bani) : '';
      } else {
        priceEl.textContent = KV.money(b.price_bani);
        saveEl.textContent = isAddon ? '' : saveText(b.save_bani, b.separate_bani);
      }
    }
    if (family) {
      sizeSel = h('select', { id: cardId + '-size', name: cardId + '-size' });
      sizeSel.appendChild(h('option', { value: '' }, t('bundle.js_choose')));
      b.sizes.forEach(function (s) {
        sizeSel.appendChild(h('option', { value: String(s.size) }, t('bundle.js_size_option', { n: s.size, price: KV.money(s.price_bani) })));
      });
      if (b.sizes.length === 1) sizeSel.value = String(b.sizes[0].size);
      sizeSel.addEventListener('change', function () { sizeSel.removeAttribute('aria-invalid'); showPrice(); });
      li.appendChild(field(cardId + '-size', t('bundle.js_size'), sizeSel));
    }
    showPrice();

    function hintText() {
      var parts = [];
      selects.forEach(function (s) {
        var v = (s.item.variants || []).filter(function (x) { return x.id === s.el.value; })[0];
        if (v) { var hh = stockHint(v.left, v.label); if (hh) parts.push(hh); }
      });
      if (single) { var one = stockHint(single.left, ''); if (one) parts.push(one); }
      if (!isAddon && b.left !== null && b.left !== undefined && b.left > 0 && b.left <= 5) parts.push(t('bundle.js_bundles_left', { n: b.left }));
      hint.textContent = parts.join(' ');
    }

    if (isAddon) {
      if (!single) {
        selects.push({ id: '', el: variantSelect(cardId + '-v', b.variants, hintText), item: b });
        li.appendChild(field(cardId + '-v', b.option || t('bundle.js_option'), selects[0].el));
      }
    } else {
      b.items.forEach(function (it, i) {
        if (!it.chooses || it.variants.length < 2) return;     /* one possible variant: the server picks it */
        var el = variantSelect(cardId + '-v' + i, it.variants, hintText);
        selects.push({ id: it.id, el: el, item: it });
        li.appendChild(field(cardId + '-v' + i, (it.option ? it.option + ': ' : '') + it.name, el));
      });
    }

    /* quantity stepper (the same control as the ticket quantity) */
    var cap = isAddon ? 10 : Math.min(b.max_per_order, 10);
    var qtyInput = h('input', { id: cardId + '-q', type: 'number', inputmode: 'numeric', min: '1', max: String(cap), value: '1' });
    var minus = h('button', { type: 'button', 'class': 'btn', 'aria-label': t('bundle.js_qty_less', { name: b.name }) }, '−');
    var plus = h('button', { type: 'button', 'class': 'btn', 'aria-label': t('bundle.js_qty_more', { name: b.name }) }, '+');
    function qtyNow() { var n = parseInt(qtyInput.value, 10); return isNaN(n) ? 1 : Math.min(Math.max(n, 1), cap); }
    minus.addEventListener('click', function () { qtyInput.value = Math.max(1, qtyNow() - 1); });
    plus.addEventListener('click', function () { qtyInput.value = Math.min(cap, qtyNow() + 1); });
    li.appendChild(h('div', { 'class': 'field' }, [
      h('label', { 'for': cardId + '-q' }, t(family ? 'bundle.js_qty_packs' : 'bundle.js_qty')),
      h('div', { 'class': 'qty', role: 'group' }, [minus, qtyInput, plus])
    ]));
    li.appendChild(hint);

    var add = h('button', { type: 'button', 'class': 'btn' }, b.sold_out ? t('bundle.js_sold_out') : t('bundle.js_add'));
    if (b.sold_out || opts.preview) add.disabled = true;
    add.addEventListener('click', function () {
      msg.textContent = ''; msg.className = 'msg';
      var size = chosenSize();
      if (family && !size) {
        msg.textContent = t('bundle.js_choose_size'); msg.className = 'msg bad';
        sizeSel.setAttribute('aria-invalid', 'true'); sizeSel.focus();
        return;
      }
      var choices = {}, labels = [], missing = null;
      selects.forEach(function (s) {
        if (!s.el.value) { missing = missing || s; return; }
        var v = s.item.variants.filter(function (x) { return x.id === s.el.value; })[0];
        if (s.id) choices[s.id] = s.el.value;
        if (v && v.label) labels.push(v.label);
      });
      if (missing) {
        msg.textContent = t('bundle.js_choose_msg', { option: (missing.item.option || missing.item.name) });
        msg.className = 'msg bad';
        missing.el.setAttribute('aria-invalid', 'true');
        missing.el.focus();
        return;
      }
      var variantId = !isAddon ? null : single ? single.id : selects[0].el.value;
      if (opts.onAdd) {
        opts.onAdd({
          type: isAddon ? 'addon' : 'bundle', id: b.id, qty: qtyNow(), choices: choices, variantId: variantId,
          size: size ? size.size : null, name: b.name, labels: labels, unit: size ? size.price_bani : b.price_bani,
          tickets: isAddon ? 0 : family ? size.size : b.ticket_qty, food: !isAddon && b.kind === 'food', age: !!b.age_restricted
        }, msg);
      }
    });
    li.appendChild(add);
    li.appendChild(msg);
    hintText();
    return li;
  }

  /* the whole picker: grouped cards + the selection ("cart") */
  function mount() {
    var root = $('bundles');
    if (!root || !$('buy')) return;
    var listEl = $('bundles-list'), cartEl = $('bundles-cart'), msgEl = $('bundles-msg');
    var invite = new URLSearchParams(location.search).get('invite');
    var q = invite ? '?invite=' + encodeURIComponent(invite) : '';
    var cart = [], quote = null, quoteKey = '', timer = 0, data = null;

    function lines() {
      return cart.map(function (e) {
        if (e.type !== 'bundle') return { kind: 'addon', item_id: e.id, variant_id: e.variantId, qty: e.qty };
        var ln = { kind: 'bundle', bundle_id: e.id, qty: e.qty, choices: e.choices };
        if (e.size) ln.size = e.size;
        return ln;
      });
    }
    function tickets() { return cart.reduce(function (n, e) { return n + e.tickets * e.qty; }, 0); }
    /* the plain ticket count may be 0 when the bundles bring tickets, or when the whole order is food & drinks */
    function canSkipTickets() {
      return cart.length > 0 && (tickets() > 0 || cart.every(function (e) { return e.food; }));
    }

    function drawCart() {
      cartEl.textContent = '';
      if (!cart.length) return;
      cartEl.appendChild(h('h3', {}, t('bundle.js_selection_h')));
      var ul = h('ul', { 'class': 'plain cart' });
      cart.forEach(function (e, i) {
        var text = e.qty + ' × ' + e.name + (e.size ? ' (' + t('bundle.people_n', { n: e.size }) + ')' : '') +
          (e.labels.length ? ' (' + e.labels.join(', ') + ')' : '');
        var rm = h('button', { type: 'button', 'class': 'btn small', 'aria-label': t('bundle.js_remove_n', { name: e.name }) }, t('bundle.js_remove'));
        rm.addEventListener('click', function () { cart.splice(i, 1); changed(); });
        ul.appendChild(h('li', {}, [h('span', {}, text), h('strong', {}, KV.money(e.unit * e.qty)), rm]));
      });
      cartEl.appendChild(ul);
      if (cart.every(function (e) { return e.food; })) {
        /* only food & drinks: no ticket needed. One tap sets the ticket count to 0 */
        var none = h('button', { type: 'button', 'class': 'btn' }, t('bundle.js_no_tickets'));
        none.addEventListener('click', function () {
          var qty = $('qty');
          qty.value = '0';
          qty.dispatchEvent(new Event('input', { bubbles: true }));
        });
        cartEl.appendChild(h('p', { 'class': 'hint' }, t('bundle.js_food_cart_hint')));
        cartEl.appendChild(none);
      }
    }

    function changed() {
      drawCart();
      if (!cart.length) { quote = null; quoteKey = ''; setPlainRows(false); }   /* the ticket rows come back */
      if (window.KV_EVENT) window.KV_EVENT.render();
      document.dispatchEvent(new Event('kv:cart'));   /* age.js: does the selection need the age confirmation? */
    }

    function onAdd(entry, msg) {
      var same = cart.filter(function (e) { return e.type === entry.type && e.id === entry.id; }).reduce(function (n, e) { return n + e.qty; }, 0);
      if (entry.type === 'bundle' && data) {
        var spec = data.bundles.filter(function (x) { return x.id === entry.id; })[0];
        if (spec && same + entry.qty > spec.max_per_order) {
          msg.textContent = t('bundle.js_max_per_order', { n: spec.max_per_order }); msg.className = 'msg bad'; return;
        }
      }
      var maxT = window.KV_EVENT ? window.KV_EVENT.maxTickets() : 10;
      if (tickets() + entry.tickets * entry.qty > maxT) {
        msg.textContent = t('bundle.js_max_tickets', { n: maxT }); msg.className = 'msg bad'; return;
      }
      cart.push(entry);
      msg.textContent = t('bundle.js_added', { name: entry.name }); msg.className = 'msg ok';
      changed();
    }

    function group(title, cards, onAddCard) {
      listEl.appendChild(h('h3', {}, title));
      var ul = h('ul', { 'class': 'list bundle-list' });
      cards.forEach(function (c) { ul.appendChild(card(c, { onAdd: onAddCard })); });
      listEl.appendChild(ul);
    }

    function load() {
      return KV.api('/api/public/events/' + encodeURIComponent($('event').dataset.eventId) + '/bundles' + q).then(function (r) {
        if (!r.ok || !r.data || r.data.seated) { root.hidden = true; return; }
        data = r.data;
        listEl.textContent = '';
        GROUPS.forEach(function (kind) {
          var mine = data.bundles.filter(function (b) { return (GROUPS.indexOf(b.kind) < 0 ? 'custom' : b.kind) === kind; });
          if (mine.length) group(t('bundle.js_group_' + kind), mine, onAdd);
        });
        if (data.addons.length) group(t('bundle.js_addons_h'), data.addons.map(function (a) { return { addon: a }; }), onAdd);
        root.hidden = !(data.bundles.length || data.addons.length);
      });
    }

    /* ---- the order summary: the server's quote, drawn into the existing "Cât plătești" card ---- */
    var sumCard = document.querySelector('.sum-card');
    var sumList = null;
    function ensureSumList() {
      if (sumList || !sumCard) return sumList;
      sumList = h('ul', { 'class': 'plain order-list', id: 'bundle-sum', 'aria-live': 'polite' });
      var dl = sumCard.querySelector('dl.sum');
      sumCard.insertBefore(sumList, dl);
      return sumList;
    }
    function setPlainRows(off) {
      var sub = $('sum-sub');
      if (sub && sub.parentNode) sub.parentNode.classList.toggle('is-off', off);
      if (sumList) sumList.classList.toggle('is-off', !off);
    }
    function draw(qtyPlain) {
      var list = ensureSumList();
      if (!sumCard || !list) return;
      setPlainRows(true);
      list.textContent = '';
      if (!quote) {
        list.appendChild(h('li', { 'class': 'muted' }, t('bundle.js_loading')));
        ['sum-fee', 'sum-total'].forEach(function (id) { $(id).textContent = '-'; });
        $('buy-btn').textContent = t('bundle.js_loading');
        return;
      }
      quote.lines.forEach(function (ln) {
        var name = ln.qty + ' × ' + ln.name + (ln.size ? ' (' + t('bundle.people_n', { n: ln.size }) + ')' : '') +
          (ln.variant ? ' (' + ln.variant + ')' : '') + (ln.detail.length ? ' (' + ln.detail.join(', ') + ')' : '');
        list.appendChild(h('li', {}, [h('span', {}, name), h('strong', {}, KV.money(ln.total_bani))]));
      });
      $('sum-fee').textContent = KV.money(quote.buyer_fee_bani);
      $('sum-total').textContent = KV.money(quote.total_bani);
      $('buy-btn').textContent = quote.total_bani === 0 ? t('event.buy_free') : t('event.buy_total', { total: KV.money(quote.total_bani) });
    }
    function ask(qtyPlain) {
      var body = { qty: qtyPlain, lines: lines() };
      var key = JSON.stringify(body);
      if (key === quoteKey) return;
      quoteKey = key; quote = null;
      clearTimeout(timer);
      timer = setTimeout(function () {
        KV.api($('bundles').dataset.quoteUrl + q, { method: 'POST', body: body }).then(function (r) {
          if (JSON.stringify({ qty: qtyPlain, lines: lines() }) !== key) return;   /* the order changed meanwhile */
          if (!r.ok) {
            msgEl.textContent = KV.errMsg(r); msgEl.className = 'msg bad';
            if (r.data && r.data.error === 'sold_out') load();
            quote = null; quoteKey = '';
            return;
          }
          msgEl.textContent = ''; msgEl.className = 'msg';
          quote = r.data;
          draw(qtyPlain);
        });
      }, 120);
    }

    window.KV_BUNDLES = {
      active: function () { return cart.length > 0; },
      tickets: tickets,
      canSkipTickets: canSkipTickets,
      ageRestricted: function () { return cart.some(function (e) { return e.age; }); },
      lines: lines,
      total: function () { return quote ? quote.total_bani : null; },
      render: function (qtyPlain) { ask(qtyPlain); draw(qtyPlain); },
      refresh: load
    };
    load();
  }

  window.KV_BUNDLE_UI = { card: card, stockHint: stockHint, saveText: saveText, GROUPS: GROUPS };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount); else mount();
})();
