/* The age confirmation on the event page: "I confirm that I am 18 or older" (kronvenue/age.py; the markup comes from
   ext_bundles.event_hook). The box is shown when the event has an age limit, or when the chosen bundles hold an item or a perk
   the venue marked "contains alcohol (18+)"; otherwise it stays hidden. It is never ticked in advance. event.js asks ok() before it
   sends, and extend() adds `age_confirmed: true` to the checkout body; the server checks it again and keeps the tick with the order.
   Text only: nothing from the server is used as markup. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t;
  function $(id) { return document.getElementById(id); }
  var box = $('age-box'), input = $('age-confirm'), label = $('age-label'), msg = $('age-msg');
  if (!box || !input || !label || !msg) return;
  var limit = parseInt(box.dataset.minAge, 10) || 0;          /* the event's own limit: 0, 16 or 18 */
  var itemAge = parseInt(box.dataset.itemAge, 10) || 18;      /* what an item marked "contains alcohol" needs */

  function need() {
    var b = window.KV_BUNDLES;
    return Math.max(limit, b && b.ageRestricted && b.ageRestricted() ? itemAge : 0);
  }
  function sync() {
    var n = need();
    box.hidden = !n;
    if (!n) { input.checked = false; clear(); return; }
    label.textContent = t('age.confirm', { n: n });
  }
  function clear() { msg.textContent = ''; msg.className = 'msg'; input.removeAttribute('aria-invalid'); }

  input.addEventListener('change', function () { if (input.checked) clear(); });
  document.addEventListener('kv:cart', sync);               /* bundles.js: the selection changed */

  window.KV_AGE = {
    needed: need,
    ok: function () { return !need() || input.checked; },
    complain: function () {
      msg.textContent = t('age.err_required', { n: need() }); msg.className = 'msg bad';
      input.setAttribute('aria-invalid', 'true'); input.focus();
    },
    /* only when it was needed and ticked; age_lang is the language of the sentence that was ticked (it is stored with the order) */
    extend: function (body) { if (need() && input.checked) { body.age_confirmed = true; body.age_lang = box.dataset.lang; } }
  };
  sync();
})();
