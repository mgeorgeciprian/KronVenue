/* Dashboard: under every event row, the event's format (2D, 3D, IMAX ...) and its price card (kronvenue/ext_prices.py), saved on
   change. dashboard.js calls KV.pricesDash.mount(row, event) for every row. Text only (h()). */
(function () {
  'use strict';
  var KV = window.KV;
  if (!KV) return;
  var t = KV.t, h = KV.h;
  var cache = null, at = 0;

  function info() {
    if (cache && Date.now() - at < 20000) return cache;
    at = Date.now();
    cache = Promise.all([KV.api('/api/prices/events', { auth: true }), KV.api('/api/price-cards', { auth: true })]).then(function (rs) {
      return rs[0].ok && rs[1].ok ? { events: rs[0].data.events, formats: rs[0].data.formats, cards: rs[1].data.cards } : null;
    });
    return cache;
  }

  function mount(li, e) {
    info().then(function (d) {
      if (!d || !li.parentNode) return;
      var o = d.events.filter(function (x) { return x.event_id === e.id; })[0];
      if (!o) return;
      var fid = 'dash-fmt-' + e.id, cid = 'dash-card-' + e.id;
      var fsel = h('select', { id: fid }), csel = h('select', { id: cid });
      fsel.appendChild(h('option', { value: '' }, t('price.ui_no_format')));
      d.formats.forEach(function (f) { fsel.appendChild(h('option', { value: f }, t('price.fmt_' + f))); });
      csel.appendChild(h('option', { value: '' }, t('price.ui_no_card')));
      d.cards.forEach(function (c) { csel.appendChild(h('option', { value: c.id }, c.name)); });
      fsel.value = o.format || ''; csel.value = o.card_id || '';
      var msg = h('p', { 'class': 'msg', id: 'dash-price-msg-' + e.id, role: 'status' });
      [fsel, csel].forEach(function (sel) {
        sel.setAttribute('aria-describedby', msg.id);
        sel.addEventListener('change', function () {
          KV.api('/api/events/' + encodeURIComponent(e.id) + '/pricing', { method: 'PUT', auth: true,
            body: { format: fsel.value || null, card_id: csel.value || null } }).then(function (r) {
            msg.className = 'msg' + (r.ok ? ' ok' : ' bad');
            msg.textContent = r.ok ? t('price.ui_event_saved', { price: KV.money(r.data.price_bani) }) : KV.errMsg(r);
            if (r.ok) cache = null;
          });
        });
      });
      var box = h('div', { 'class': 'pc-dash' }, [
        h('div', { 'class': 'field' }, [h('label', { 'for': fid }, t('price.ui_format')), fsel]),
        h('div', { 'class': 'field' }, [h('label', { 'for': cid }, t('price.ui_card')), csel]), msg]);
      var actions = li.querySelector('.actions');
      if (actions) li.insertBefore(box, actions); else li.appendChild(box);
    });
  }

  KV.pricesDash = { mount: mount };
})();
