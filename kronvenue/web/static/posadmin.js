/* Door till setup (/door, kronvenue/ext_pos.py): how the door takes money, the till devices with their codes, the items
   sold at the door (snacks, drinks, merch) and the latest door sales with their refunds. Uses the venue key from this
   tab's session (the Dashboard sign-in). Every confirmation is inside the page; every value goes in as text. */
(function () {
  'use strict';
  var KV = window.KV;
  if (!KV) return;
  var t = KV.t, $ = KV.$, h = KV.h;
  var board = $('door-board');
  if (!board) return;

  function say(el, text, kind) {
    el.textContent = text || '';
    el.className = 'msg' + (kind ? ' ' + kind : '');
  }

  function tillLink(venueId) {
    return location.origin + '/pos/?venue=' + encodeURIComponent(venueId);
  }

  /* ---- payments */
  function showSettings(s) {
    $('door-cash').checked = s.cash || s.cash_server;
    $('door-cash').disabled = s.cash_server;          /* the server turns cash on for every venue */
    $('door-terminal').checked = s.terminal;
    $('door-ack').checked = !!s.fiscal_ack_at;
    $('door-open').href = tillLink(s.venue_id);
    board.setAttribute('data-venue', s.venue_id);
  }

  $('door-pay-save').addEventListener('click', function () {
    var btn = this, msg = $('door-pay-msg');
    var body = { cash: $('door-cash').checked && !$('door-cash').disabled, terminal: $('door-terminal').checked,
                 fiscal_ack: $('door-ack').checked };
    if ((body.cash || body.terminal) && !body.fiscal_ack) { say(msg, t('posadm.e_ack'), 'bad'); $('door-ack').focus(); return; }
    KV.busy(btn, true);
    KV.api('/api/pos/settings', { method: 'PUT', auth: true, body: body }).then(function (r) {
      KV.busy(btn, false);
      if (!r.ok) { say(msg, KV.errMsg(r), 'bad'); return; }
      showSettings(r.data);
      say(msg, t('posadm.saved'), 'ok');
    });
  });
  $('door-ack').addEventListener('change', function () { say($('door-pay-msg'), ''); });

  /* ---- devices */
  function showCode(name, code) {
    var box = $('door-code');
    $('door-code-h').textContent = t('posadm.code_h', { name: name });
    $('door-code-value').textContent = code;
    var link = tillLink(board.getAttribute('data-venue') || '');
    $('door-code-link').href = link;
    $('door-code-link').textContent = link;
    box.hidden = false;
    box.focus();
  }

  function deviceRow(d) {
    var when = d.last_login_at ? t('posadm.dev_last', { when: KV.when(d.last_login_at) }) : t('posadm.dev_never');
    var code = h('button', { 'class': 'btn small', type: 'button' }, t('posadm.dev_code'));
    var remove = h('button', { 'class': 'btn small', type: 'button' }, t('posadm.dev_remove'));
    code.addEventListener('click', function () {
      KV.busy(code, true);
      KV.api('/api/pos/devices/' + encodeURIComponent(d.id) + '/code', { method: 'POST', auth: true, body: {} }).then(function (r) {
        KV.busy(code, false);
        if (!r.ok) { say($('door-dev-msg'), KV.errMsg(r), 'bad'); return; }
        showCode(d.name, r.data.code);
      });
    });
    remove.addEventListener('click', function () {
      KV.busy(remove, true);
      KV.api('/api/pos/devices/' + encodeURIComponent(d.id), { method: 'DELETE', auth: true }).then(function (r) {
        KV.busy(remove, false);
        if (!r.ok) { say($('door-dev-msg'), KV.errMsg(r), 'bad'); return; }
        say($('door-dev-msg'), t('posadm.dev_removed'), 'ok');
        loadDevices();
      });
    });
    return h('li', { 'class': 'card' }, [h('span', {}, [h('strong', {}, d.name), ' · ', when]), code, remove]);
  }

  var devNames = {};
  function loadDevices() {
    return KV.api('/api/pos/devices', { auth: true }).then(function (r) {
      var list = $('door-devices');
      list.textContent = '';
      if (!r.ok) { say($('door-dev-msg'), KV.errMsg(r), 'bad'); return; }
      r.data.devices.forEach(function (d) { devNames[d.id] = d.name; });
      var active = r.data.devices.filter(function (d) { return d.active; });
      if (!active.length) list.appendChild(h('li', { 'class': 'muted' }, t('posadm.dev_none')));
      active.forEach(function (d) { list.appendChild(deviceRow(d)); });
    });
  }

  $('door-dev-add').addEventListener('click', function () {
    var btn = this, name = $('door-dev-name'), msg = $('door-dev-msg');
    say(msg, '');
    KV.busy(btn, true);
    KV.api('/api/pos/devices', { method: 'POST', auth: true, body: { name: name.value.trim() } }).then(function (r) {
      KV.busy(btn, false);
      if (!r.ok) { say(msg, KV.errMsg(r), 'bad'); name.focus(); return; }
      name.value = '';
      showCode(r.data.name, r.data.code);
      loadDevices();
    });
  });

  /* ---- items sold at the door */
  function priceText(bani) {
    var s = (bani / 100).toFixed(2);
    return KV.lang === 'ro' ? s.replace('.', ',') : s;
  }
  function parsePrice(s) {
    s = String(s).trim().replace(/\s/g, '').replace(',', '.');
    return /^\d{1,6}(\.\d{1,2})?$/.test(s) ? Math.round(parseFloat(s) * 100) : null;
  }
  function parseStock(s) {           /* null = not tracked; undefined = not a valid stock */
    s = String(s).trim();
    if (s === '') return null;
    return /^\d{1,7}$/.test(s) ? Number(s) : undefined;
  }
  function pct(bps) { return String(bps / 100).replace('.', KV.lang === 'ro' ? ',' : '.') + '%'; }
  function vatSelect(value) {
    var sel = h('select', {});
    [['2100', '21%'], ['1100', '11%'], ['0', t('posadm.vat_0')]].forEach(function (o) {
      sel.appendChild(h('option', { value: o[0] }, o[1]));
    });
    if ([2100, 1100, 0].indexOf(value) < 0) sel.appendChild(h('option', { value: String(value) }, pct(value)));
    sel.value = String(value);
    return sel;
  }

  function itemRow(it) {
    var stock = it.stock === null || it.stock === undefined ? t('posadm.it_stock_free') : t('posadm.it_stock_n', { n: it.stock });
    var label = h('span', {}, [h('strong', {}, it.name), ' · ', t('posadm.cat_' + it.category), ' · ',
      t('posadm.it_line', { price: KV.money(it.price_bani), vat: pct(it.vat_rate_bps), stock: stock }) +
      (it.active ? '' : ' · ' + t('posadm.it_inactive'))]);
    var li = h('li', { 'class': 'card' + (it.active ? '' : ' off') }, [label]);
    var msg = $('door-item-msg');
    function patch(body, btn) {
      KV.busy(btn, true);
      return KV.api('/api/pos/items/' + encodeURIComponent(it.id), { method: 'PATCH', auth: true, body: body }).then(function (r) {
        KV.busy(btn, false);
        if (!r.ok) { say(msg, KV.errMsg(r), 'bad'); return; }
        say(msg, t('posadm.it_saved'), 'ok');
        loadItems();
      });
    }
    if (!it.active) {
      var on = h('button', { 'class': 'btn small', type: 'button' }, t('posadm.it_on'));
      on.addEventListener('click', function () { patch({ active: true }, on); });
      li.appendChild(on);
      return li;
    }
    var editBtn = h('button', { 'class': 'btn small', type: 'button', 'aria-expanded': 'false' }, t('posadm.it_edit'));
    var off = h('button', { 'class': 'btn small', type: 'button' }, t('posadm.it_off'));
    var pid = 'door-it-' + it.id;
    var price = h('input', { id: pid + '-price', type: 'text', inputmode: 'decimal', maxlength: '12' });
    var stockIn = h('input', { id: pid + '-stock', type: 'number', inputmode: 'numeric', min: '0', max: '1000000' });
    var vat = vatSelect(it.vat_rate_bps);
    vat.id = pid + '-vat';
    var save = h('button', { 'class': 'btn small primary', type: 'button' }, t('posadm.it_save'));
    var cancel = h('button', { 'class': 'btn small', type: 'button' }, t('posadm.it_cancel'));
    var box = h('div', { 'class': 'door-it-edit door-item-form', hidden: '' }, [
      h('div', { 'class': 'field' }, [h('label', { 'for': price.id }, t('posadm.it_price')), price]),
      h('div', { 'class': 'field' }, [h('label', { 'for': vat.id }, t('posadm.it_vat')), vat]),
      h('div', { 'class': 'field' }, [h('label', { 'for': stockIn.id }, t('posadm.it_stock')), stockIn]),
      h('p', { 'class': 'actions' }, [save, cancel])
    ]);
    editBtn.addEventListener('click', function () {
      price.value = priceText(it.price_bani);
      stockIn.value = it.stock === null || it.stock === undefined ? '' : String(it.stock);
      box.hidden = false;
      editBtn.setAttribute('aria-expanded', 'true');
      price.focus();
    });
    cancel.addEventListener('click', function () { box.hidden = true; editBtn.setAttribute('aria-expanded', 'false'); editBtn.focus(); });
    save.addEventListener('click', function () {
      var p = parsePrice(price.value), s = parseStock(stockIn.value);
      if (p === null) { say(msg, t('posadm.e_price'), 'bad'); price.focus(); return; }
      if (s === undefined) { say(msg, t('posadm.e_stock'), 'bad'); stockIn.focus(); return; }
      patch({ price_bani: p, vat_rate_bps: Number(vat.value), stock: s }, save);
    });
    off.addEventListener('click', function () {
      KV.busy(off, true);
      KV.api('/api/pos/items/' + encodeURIComponent(it.id), { method: 'DELETE', auth: true }).then(function (r) {
        KV.busy(off, false);
        if (!r.ok) { say(msg, KV.errMsg(r), 'bad'); return; }
        loadItems();
      });
    });
    li.appendChild(editBtn);
    li.appendChild(off);
    li.appendChild(box);
    return li;
  }

  function loadItems() {
    return KV.api('/api/pos/items', { auth: true }).then(function (r) {
      var list = $('door-items');
      list.textContent = '';
      if (!r.ok) { say($('door-item-msg'), KV.errMsg(r), 'bad'); return; }
      var items = r.data.items.slice().sort(function (a, b) { return (b.active ? 1 : 0) - (a.active ? 1 : 0); });
      if (!items.length) list.appendChild(h('li', { 'class': 'muted' }, t('posadm.items_none')));
      items.forEach(function (it) { list.appendChild(itemRow(it)); });
    });
  }

  $('door-item-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var msg = $('door-item-msg'), btn = $('door-it-add');
    var p = parsePrice($('door-it-price').value), s = parseStock($('door-it-stock').value);
    say(msg, '');
    if (p === null) { say(msg, t('posadm.e_price'), 'bad'); $('door-it-price').focus(); return; }
    if (s === undefined) { say(msg, t('posadm.e_stock'), 'bad'); $('door-it-stock').focus(); return; }
    KV.busy(btn, true);
    KV.api('/api/pos/items', { method: 'POST', auth: true, body: {
      name: $('door-it-name').value.trim(), category: $('door-it-cat').value, price_bani: p,
      vat_rate_bps: Number($('door-it-vat').value), stock: s
    } }).then(function (r) {
      KV.busy(btn, false);
      if (!r.ok) { say(msg, KV.errMsg(r), 'bad'); $('door-it-name').focus(); return; }
      $('door-it-name').value = '';
      $('door-it-price').value = '';
      $('door-it-stock').value = '';
      say(msg, t('posadm.it_saved'), 'ok');
      loadItems();
    });
  });

  /* ---- the latest door sales, each with its refund (the venue gives the money back itself) */
  function saleRow(s) {
    var method = s.payment_ref === 'terminal' ? t('posadm.m_terminal') : t('posadm.m_' + s.method);
    var what = (s.lines || []).map(function (l) { return (l.type === 'ticket' ? l.title : l.name) + ' × ' + l.qty; }).join(', ');
    var label = h('span', {}, [
      t('posadm.sale_line', { when: KV.when(s.paid_at || s.created_at), number: s.number, device: devNames[s.device_id] || '-',
                              method: method, total: KV.money(s.total_bani) }),
      h('br', {}), h('span', { 'class': 'muted' }, what)
    ]);
    var li = h('li', { 'class': 'card' }, [label]);
    if (s.status === 'refunded') {
      li.appendChild(h('span', { 'class': 'badge' }, t('posadm.sale_refunded')));
      return li;
    }
    var btn = h('button', { 'class': 'btn small', type: 'button' }, t('posadm.sale_refund'));
    var yes = h('button', { 'class': 'btn small primary', type: 'button' }, t('posadm.sale_yes', { total: KV.money(s.total_bani) }));
    var no = h('button', { 'class': 'btn small', type: 'button' }, t('posadm.it_cancel'));
    var ask = h('div', { 'class': 'door-sale-ask', hidden: '' }, [
      h('p', {}, t('posadm.sale_ask', { number: s.number, total: KV.money(s.total_bani) })), h('p', { 'class': 'actions' }, [yes, no])
    ]);
    btn.addEventListener('click', function () { ask.hidden = false; btn.hidden = true; yes.focus(); });
    no.addEventListener('click', function () { ask.hidden = true; btn.hidden = false; btn.focus(); });
    yes.addEventListener('click', function () {
      KV.busy(yes, true);
      KV.api('/api/pos/sales/' + encodeURIComponent(s.id) + '/refund', { method: 'POST', auth: true, body: {} }).then(function (r) {
        KV.busy(yes, false);
        if (!r.ok) { say($('door-sales-msg'), KV.errMsg(r), 'bad'); return; }
        KV.toast(t('posadm.sale_done', { number: s.number }), 'ok');
        loadSales();
        loadItems();                     /* the stock of the refunded items is back */
      });
    });
    li.appendChild(btn);
    li.appendChild(ask);
    return li;
  }

  function loadSales() {
    return KV.api('/api/pos/sales?limit=50', { auth: true }).then(function (r) {
      var list = $('door-sales');
      list.textContent = '';
      if (!r.ok) { say($('door-sales-msg'), KV.errMsg(r), 'bad'); return; }
      if (!r.data.sales.length) list.appendChild(h('li', { 'class': 'muted' }, t('posadm.sales_none')));
      r.data.sales.forEach(function (s) { list.appendChild(saleRow(s)); });
    });
  }
  $('door-sales-load').addEventListener('click', function () { say($('door-sales-msg'), ''); loadSales(); });

  /* ---- start: needs the venue key of the Dashboard sign-in */
  if (!KV.store.get(KV.KEY)) { $('door-login').hidden = false; return; }
  KV.api('/api/pos/settings', { auth: true }).then(function (r) {
    if (r.status === 401) { $('door-login').hidden = false; return; }
    if (!r.ok) { $('door-err').textContent = KV.errMsg(r); return; }
    showSettings(r.data);
    board.hidden = false;
    loadItems();
    loadDevices().then(loadSales);       /* the sales name their device */
  });
})();
