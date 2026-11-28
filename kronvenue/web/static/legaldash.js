/* Dashboard: asks the venue to accept a new version of its contract (ext_legal). The card shows only when the venue
   accepted an earlier version and not the current one; publishing new events waits for it, sales go on. Text only. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$;
  var DOC = 'contract-local';
  var box = $('contract-update'), board = $('board');
  if (!box || !board) return;

  function say(text, kind) {
    var msg = $('cu-msg');
    msg.textContent = text || '';
    msg.className = 'msg' + (kind ? ' ' + kind : '');
  }

  function show(state) {
    var d = state && state[DOC];
    if (!d || !d.needs_acceptance) { box.hidden = true; return; }
    var last = d.accepted.length ? d.accepted[d.accepted.length - 1].version : '';
    $('cu-p').textContent = t('legal.dash_p', { old: last, v: d.current });
    $('cu-read').textContent = t('legal.dash_read', { v: d.current });
    $('cu-ack-l').textContent = t('legal.dash_ack', { v: d.current });
    $('cu-btn').textContent = t('legal.dash_btn', { v: d.current });
    $('cu-ack').checked = false;
    box.setAttribute('data-version', d.current);
    say('');
    box.hidden = false;
  }

  function load() {
    if (!KV.store.get(KV.KEY)) { box.hidden = true; return; }
    KV.api('/api/venues/me/legal', { auth: true }).then(function (r) { if (r.ok) show(r.data); });
  }

  $('cu-ack').addEventListener('change', function () { say(''); });
  $('cu-btn').addEventListener('click', function () {
    var btn = this, version = box.getAttribute('data-version');
    if (!$('cu-ack').checked) { say(t('legal.dash_need'), 'bad'); $('cu-ack').focus(); return; }
    KV.busy(btn, true);
    KV.api('/api/venues/me/legal/accept', { method: 'POST', auth: true, body: { document: DOC, version: version } })
      .then(function (r) {
        KV.busy(btn, false);
        if (!r.ok) {
          say(KV.errMsg(r), 'bad');
          if (r.status === 409) load();   /* the version changed again while the card was open: show the new one */
          return;
        }
        box.hidden = true;
        KV.toast(t('legal.dash_done', { v: version }), 'ok');
      });
  });

  /* the board appears after a login on this page too, so follow it instead of reading the key only once */
  new MutationObserver(function () { if (!board.hidden) load(); else box.hidden = true; })
    .observe(board, { attributes: true, attributeFilter: ['hidden'] });
  if (!board.hidden) load();
})();
