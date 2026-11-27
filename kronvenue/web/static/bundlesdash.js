/* Dashboard: under an event row, the pack list (what merch to prepare, per item and variant, from paid orders) and how many
   voucher codes were redeemed. dashboard.js calls KV.bundlesDash.mount(row, event) for every row; nothing is added to an
   event with no bundle orders. Text only: nothing from the server is used as markup. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, h = KV.h;
  var lang = KV.lang;
  var cache = null, at = 0;

  function overview() {
    if (cache && Date.now() - at < 20000) return cache;
    at = Date.now();
    cache = KV.api('/api/bundles/overview', { auth: true }).then(function (r) { return r.ok && r.data ? r.data.events : []; });
    return cache;
  }

  function nm(o, base) { return o[base + '_' + lang] || o[base + '_ro'] || ''; }

  /* the age limit of an event (kronvenue/age.py): none, 16+ or 18+. Buyers then tick a confirmation at checkout and the door
     scanner shows "Check age". It applies to orders made after the change. */
  var limits = null, limitsAt = 0;
  function ageLimits() {
    if (limits && Date.now() - limitsAt < 20000) return limits;
    limitsAt = Date.now();
    limits = KV.api('/api/age/events', { auth: true }).then(function (r) { return r.ok && r.data ? r.data.events : []; });
    return limits;
  }
  function mountAge(li, e) {
    ageLimits().then(function (list) {
      var o = list.filter(function (x) { return x.event_id === e.id; })[0];
      if (!o || !li.parentNode) return;
      var id = 'age-limit-' + e.id;
      var sel = h('select', { id: id });
      [['', 'none'], ['16', '16'], ['18', '18']].forEach(function (p) { sel.appendChild(h('option', { value: p[0] }, t('age.limit_' + p[1]))); });
      sel.value = o.min_age ? String(o.min_age) : '';
      var msg = h('p', { 'class': 'msg', id: id + '-msg', role: 'status' });
      sel.setAttribute('aria-describedby', id + '-hint ' + id + '-msg');
      sel.addEventListener('change', function () {
        KV.api('/api/age/events/' + encodeURIComponent(e.id), { method: 'PUT', auth: true, body: { min_age: sel.value ? parseInt(sel.value, 10) : null } }).then(function (r) {
          msg.textContent = r.ok ? t('age.limit_saved') : KV.errMsg(r); msg.className = 'msg' + (r.ok ? ' ok' : ' bad');
          if (r.ok) limits = null;
        });
      });
      var box = h('div', { 'class': 'field age-limit' }, [
        h('label', { 'for': id }, t('age.limit_label', { event: e.title })), sel,
        h('p', { 'class': 'hint', id: id + '-hint' }, t('age.limit_hint')), msg]);
      var actions = li.querySelector('.actions');
      if (actions) li.insertBefore(box, actions); else li.appendChild(box);
    });
  }

  function mount(li, e) {
    mountAge(li, e);
    overview().then(function (list) {
      var o = list.filter(function (x) { return x.event_id === e.id; })[0];
      if (!o || !li.parentNode) return;
      var box = h('div', { 'class': 'packlist' }, [h('h4', {}, t('bundle.dash_pack_h'))]);
      if (o.pack_list.length) {
        var ul = h('ul', { 'class': 'plain' });
        o.pack_list.forEach(function (p) {
          var label = nm(p, 'name') + (p.variant_label ? ' (' + (nm(p, 'option') ? nm(p, 'option') + ': ' : '') + p.variant_label + ')' : '');
          ul.appendChild(h('li', {}, t('bundle.dash_item_line', { name: label, qty: p.qty })));
        });
        box.appendChild(ul);
      }
      box.appendChild(h('p', { 'class': 'muted' }, t('bundle.dash_perks', { used: o.vouchers.perk.redeemed, total: o.vouchers.perk.total }) + ' · ' +
        t('bundle.dash_merch', { used: o.vouchers.merch.redeemed, total: o.vouchers.merch.total })));
      var actions = li.querySelector('.actions');
      if (actions) li.insertBefore(box, actions); else li.appendChild(box);
    });
  }

  KV.bundlesDash = { mount: mount };
})();
