/* Door code page: generates a code through the API and shows it once, then wipes it from the page. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$;
  var eventId = $('door').dataset.eventId;
  var wipe = null;

  function needLogin(msg) {
    $('login').hidden = false;
    $('panel').hidden = true;
    $('door-err').textContent = msg || '';
  }
  if (!KV.store.get(KV.KEY)) needLogin('');

  $('f-login').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var k = $('key').value.trim();
    if (!k) { $('key-msg').textContent = t('js.v_key'); return; }
    KV.store.set(KV.KEY, k);
    $('key').value = '';
    $('login').hidden = true;
    $('panel').hidden = false;
    $('door-err').textContent = '';
  });

  $('gen').addEventListener('click', function () {
    var btn = $('gen');
    KV.busy(btn, true);
    $('door-err').textContent = '';
    KV.api('/api/events/' + encodeURIComponent(eventId) + '/door-code', { method: 'POST', auth: true }).then(function (r) {
      KV.busy(btn, false);
      if (r.status === 401) { KV.store.del(KV.KEY); needLogin(t('js.key_bad')); return; }
      if (!r.ok) { $('door-err').textContent = KV.errMsg(r); return; }
      $('code').textContent = r.data.door_code;
      $('result').hidden = false;
      clearTimeout(wipe);
      wipe = setTimeout(function () {
        $('code').textContent = '';
        $('door-err').textContent = t('door.cleared');
        $('result').hidden = true;
      }, 60000);
    });
  });
})();
