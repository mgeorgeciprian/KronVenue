/* Door till setup (/door, kronvenue/ext_pos.py): how the door takes money and the till devices with their codes. Uses
   the venue key from this tab's session (the Dashboard sign-in). Every value goes in as text. */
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

  function loadDevices() {
    KV.api('/api/pos/devices', { auth: true }).then(function (r) {
      var list = $('door-devices');
      list.textContent = '';
      if (!r.ok) { say($('door-dev-msg'), KV.errMsg(r), 'bad'); return; }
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

  /* ---- start: needs the venue key of the Dashboard sign-in */
  if (!KV.store.get(KV.KEY)) { $('door-login').hidden = false; return; }
  KV.api('/api/pos/settings', { auth: true }).then(function (r) {
    if (r.status === 401) { $('door-login').hidden = false; return; }
    if (!r.ok) { $('door-err').textContent = KV.errMsg(r); return; }
    showSettings(r.data);
    board.hidden = false;
    loadDevices();
  });
})();
