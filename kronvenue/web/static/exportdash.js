/* Dashboard: "Export for your accountant" (kronvenue/ext_export.py). The previous month by default; the files come with
   the venue key in a header, never in the URL. Text only. */
(function () {
  'use strict';
  var KV = window.KV;
  if (!KV) return;
  var t = KV.t, $ = KV.$;
  var month = $('exp-month'), msg = $('exp-msg');
  if (!month || !msg) return;

  var d = new Date();
  month.max = d.getFullYear() + '-' + ('0' + (d.getMonth() + 1)).slice(-2);
  d.setDate(1);
  d.setMonth(d.getMonth() - 1);
  month.value = d.getFullYear() + '-' + ('0' + (d.getMonth() + 1)).slice(-2);

  function get(kind, btn) {
    msg.textContent = '';
    msg.className = 'msg';
    KV.busy(btn, true);
    var q = '?lang=' + KV.lang + (month.value ? '&month=' + encodeURIComponent(month.value) : '');
    KV.download('/api/venues/me/export/' + kind + '.csv' + q, { 'X-Venue-Key': KV.store.get(KV.KEY) || '' }).then(function (name) {
      msg.className = 'msg ok';
      msg.textContent = t('export.done', { name: name });
    }, function (e) {
      msg.className = 'msg bad';
      msg.textContent = e.message;
    }).then(function () { KV.busy(btn, false); });
  }

  $('exp-tickets').addEventListener('click', function () { get('tickets', this); });
  $('exp-items').addEventListener('click', function () { get('items', this); });
})();
