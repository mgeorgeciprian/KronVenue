/* Public event page: quantity picker, price breakdown (from the server's quotes), checkout. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$, api = KV.api;
  var root = $('event'), form = $('buy');
  if (!root || !form) return;
  var quotes = JSON.parse(root.dataset.quotes);
  var max = parseInt(form.dataset.max, 10);
  var free = form.dataset.free === '1';
  var testMode = root.dataset.testMode === '1';
  var invite = new URLSearchParams(location.search).get('invite');
  var seatApi = window.KV_SEATS || null; /* set by seatmap.js on an event with a seat layout: the chosen seats are the order */
  /* same rule as the server: one mailbox, no characters that add recipients to a mail header */
  var EMAIL_RE = /^[^@\s,;:<>()[\]\\"\x00-\x1f\x7f]{1,64}@[^@\s,;:<>()[\]\\"\x00-\x1f\x7f]{1,255}\.[^@\s,;:<>()[\]\\"\x00-\x1f\x7f]{2,}$/;
  var idem = null, idemFor = '', busy = false;

  function qty() {
    if (seatApi) return seatApi.selected().length;
    var n = parseInt($('qty').value, 10);
    return isNaN(n) ? 1 : n;
  }
  /* seat events: the server prices the chosen seats ([subtotal, fee, total], null until it answers) */
  function isFree() { var q = seatApi && seatApi.quote(); return seatApi ? !!q && q[2] === 0 : free; }
  function render() {
    var n = seatApi ? qty() : Math.min(Math.max(qty(), 1), Math.min(max, 10));
    var q = seatApi ? seatApi.quote() : quotes[n - 1];
    if ($('sum-qty')) {
      $('sum-qty').textContent = n;
      $('sum-sub').textContent = q ? KV.money(q[0]) : '-';
      $('sum-fee').textContent = q ? KV.money(q[1]) : '-';
      $('sum-total').textContent = q ? KV.money(q[2]) : '-';
    }
    $('buy-btn').textContent = !q ? (seatApi ? t(n ? 'seat.js_quote_wait' : 'seat.pick_h') : '')
      : isFree() ? t('event.buy_free') : t('event.buy_total', { total: KV.money(q[2]) });
  }
  function checkQty() {
    var n = qty(), msg = $('qty-msg');
    var good = seatApi ? n >= 1 && n <= Math.min(max, 10)
      : n >= 1 && n <= max && n <= 10 && /^\d+$/.test($('qty').value.trim());
    msg.textContent = good ? '' : (seatApi ? t('seat.js_pick') : t('js.v_qty', { n: Math.min(max, 10) }));
    msg.className = 'msg' + (good ? '' : ' bad');
    $('qty').setAttribute('aria-invalid', good ? 'false' : 'true');
    if (good) render();
    return good;
  }
  function checkEmail() {
    var v = $('email').value.trim(), msg = $('email-msg');
    var good = EMAIL_RE.test(v) && v.length <= 254;
    msg.textContent = good || !v ? '' : t('js.v_email');
    msg.className = 'msg' + (good || !v ? '' : ' bad');
    $('email').setAttribute('aria-invalid', good || !v ? 'false' : 'true');
    return good;
  }
  if (seatApi) {
    seatApi.onChange(function () { if ($('qty-msg').textContent) checkQty(); render(); });
  } else {
    $('qty-minus').addEventListener('click', function () { $('qty').value = Math.max(1, qty() - 1); checkQty(); });
    $('qty-plus').addEventListener('click', function () { $('qty').value = Math.min(max, qty() + 1); checkQty(); });
    $('qty').addEventListener('input', checkQty);
  }
  $('email').addEventListener('input', checkEmail);

  function go(orderId) { location.href = '/t/' + encodeURIComponent(orderId); }

  function showPayment(order) {
    var pay = order.payment || {};
    var url = pay.redirect_url;
    /* https:// or a same-site path; '//host' (protocol-relative) is another site, so it is not followed */
    if (typeof url === 'string' && (url.indexOf('https://') === 0 || (url.charAt(0) === '/' && url.charAt(1) !== '/'))) { location.href = url; return; }
    var box = $('pay-test'), btn = $('pay-test-btn');
    $('pay-instr').textContent = pay.test_mode ? t('js.pay_test_note') : (pay.instructions || t('js.pay_other'));
    box.hidden = false;
    if (pay.test_mode && testMode && pay.test_complete_path) {
      btn.hidden = false; btn.textContent = t('js.pay_test');
      btn.onclick = function () {
        KV.busy(btn, true); btn.textContent = t('js.pay_wait');
        api(pay.test_complete_path, { method: 'POST' }).then(function (r) {
          if (r.ok) { go(order.order_id); return; }
          KV.busy(btn, false); btn.textContent = t('js.pay_test'); $('buy-err').textContent = KV.errMsg(r);
        });
      };
      btn.focus();
    } else {
      btn.hidden = true;
    }
  }

  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    if (busy) return;
    $('buy-err').textContent = '';
    var okQty = checkQty(), okMail = checkEmail();
    if (!okQty) { if (seatApi) seatApi.focus(); else $('qty').focus(); return; }
    if (!okMail) { $('email-msg').textContent = $('email').value.trim() ? t('js.v_email') : t('js.v_required'); $('email-msg').className = 'msg bad'; $('email').focus(); return; }
    var ack = $('ack');
    if (!isFree() && ack && !ack.checked) { $('ack-msg').textContent = t('js.v_ack'); $('ack-msg').className = 'msg bad'; ack.focus(); return; }
    var n = qty(), email = $('email').value.trim();
    var picked = seatApi ? seatApi.selected().sort() : null;
    var sig = n + '|' + email.toLowerCase() + (picked ? '|' + picked.join(',') : '');
    if (!idem || sig !== idemFor) { idem = KV.randomId(); idemFor = sig; }
    busy = true; KV.busy($('buy-btn'), true);
    var body = { event_id: root.dataset.eventId, email: email, qty: n, idempotency_key: idem };
    if (picked) body.seats = picked;
    if (invite) body.invite_token = invite;
    api('/api/checkout', { method: 'POST', body: body }).then(function (r) {
      busy = false; KV.busy($('buy-btn'), false);
      if (!r.ok) {
        $('buy-err').textContent = KV.errMsg(r);
        if (seatApi && r.data && r.data.error === 'seat_taken') seatApi.refresh(); /* drop the seats someone else took */
        return;
      }
      if (r.data.status === 'paid') { go(r.data.order_id); return; }
      $('buy-btn').hidden = true;
      if (seatApi) seatApi.lock(r.data);
      showPayment(r.data);
    });
  });
  render();
})();
