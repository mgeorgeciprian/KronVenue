/* Dashboard: "Access key". A new API key for the venue (POST /api/venues/me/api-key, kronvenue/api.py): the old key stops
   working at once, everywhere (other tabs, phones, scripts, integrations). The new key is shown once, with a copy button,
   and this tab keeps using it. The confirmation is a tick inside the page (never a browser dialog). Text only. */
(function () {
  'use strict';
  var KV = window.KV;
  if (!KV) return;
  var t = KV.t, $ = KV.$;
  var btn = $('kb-btn'), ack = $('kb-ack'), msg = $('kb-msg'), box = $('kb-new');
  if (!btn || !ack || !msg || !box) return;

  function say(text, kind) {
    msg.className = 'msg' + (kind ? ' ' + kind : '');
    msg.textContent = text || '';
  }

  ack.addEventListener('change', function () { say(''); });
  btn.addEventListener('click', function () {
    if (!ack.checked) { say(t('apikey.need_ack'), 'bad'); ack.focus(); return; }
    KV.busy(btn, true);
    KV.api('/api/venues/me/api-key', { method: 'POST', auth: true, body: { confirm: true } }).then(function (r) {
      KV.busy(btn, false);
      if (!r.ok) { say(KV.errMsg(r), 'bad'); return; }
      KV.store.set(KV.KEY, r.data.api_key);            /* this tab goes on with the new key */
      $('kb-val').textContent = r.data.api_key;
      box.hidden = false;
      ack.checked = false;
      say(t('apikey.done'), 'ok');
      $('kb-copy').focus();
    });
  });
  $('kb-copy').addEventListener('click', function () { KV.copy($('kb-val').textContent, $('kb-copy')); });
})();
