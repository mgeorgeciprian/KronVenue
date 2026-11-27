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
  /* name, email and phone are checked with the server's own rules (validate.js, KV_VALID); without that script the
     server alone decides. The server checks everything again whatever happens here. */
  var V = window.KV_VALID || null;
  var askPhone = form.dataset.requirePhone === '1';
  var FIELDS = ['name', 'email', 'phone'];
  var dirty = {};
  var idem = null, idemFor = '', busy = false;

  /* bundles.js (only on an event with bundles or add-ons) sets window.KV_BUNDLES; it is looked up when needed because it loads
     after this script. With bundles chosen the plain ticket count may be 0 and the server's quote prices the whole order. */
  function bundles() { var b = window.KV_BUNDLES; return b && b.active() ? b : null; }
  /* prices.js (only on an event with a price card) sets window.KV_PRICES: ticket categories and the member price; the server's
     price quote then prices the order. Not active while bundles are chosen (a bundle's price wins). */
  function prices() { var p = window.KV_PRICES; return p && p.active() ? p : null; }
  function minQty() { var b = window.KV_BUNDLES; return b && b.canSkipTickets() ? 0 : 1; }   /* tickets in a bundle, or a food-only pre-order */
  function maxPlain() { var b = window.KV_BUNDLES; return Math.min(max, 10) - (b ? b.tickets() : 0); }

  function qty() {
    if (seatApi) return seatApi.selected().length;
    var n = parseInt($('qty').value, 10);
    return isNaN(n) ? 1 : n;
  }
  /* seat events: the server prices the chosen seats ([subtotal, fee, total], null until it answers) */
  function isFree() {
    var b = bundles();
    if (b) return b.total() === 0;
    var p = prices();
    if (p) return p.total() === 0;
    var q = seatApi && seatApi.quote(); return seatApi ? !!q && q[2] === 0 : free;
  }
  function render() {
    var b = bundles();
    if (b) { b.render(qty()); return; }
    var p = prices();
    if (p) { p.render(qty()); return; }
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
    var lo = minQty(), hi = maxPlain();
    var good = seatApi ? n >= 1 && n <= Math.min(max, 10)
      : n >= lo && n <= hi && n <= 10 && /^\d+$/.test($('qty').value.trim());
    if (!seatApi) { $('qty').min = String(lo); $('qty').max = String(Math.max(hi, lo)); }
    msg.textContent = good ? '' : (seatApi ? t('seat.js_pick')
      : lo === 0 || hi < Math.min(max, 10) ? t('bundle.js_plain_range', { lo: lo, hi: Math.max(hi, 0) }) : t('js.v_qty', { n: Math.min(max, 10) }));
    msg.className = 'msg' + (good ? '' : ' bad');
    $('qty').setAttribute('aria-invalid', good ? 'false' : 'true');
    if (good) render();
    return good;
  }

  /* ---- buyer fields: message under the field, aria-invalid, "did you mean" for the email ---- */
  function showField(id, text) {
    var msg = $(id + '-msg');
    msg.textContent = text || '';
    msg.className = 'msg' + (text ? ' bad' : '');
    $(id).setAttribute('aria-invalid', text ? 'true' : 'false');
  }
  function showSuggestion(address) {
    var btn = $('email-suggest');
    if (!btn) return;
    btn.hidden = !address;
    btn.textContent = address ? t('buyer.did_you_mean', { email: address }) : '';
    btn.dataset.address = address || '';
  }
  /* {ok, value} for a field (the message is shown under it when it is not acceptable). `suggest`: also offer the
     "did you mean" fix for the email (on leaving the field and on submit, not on every key) */
  function checkField(id, suggest) {
    var el = $(id), raw = el.value, r;
    if (!V) return { ok: true, value: raw.trim() };
    if (id === 'phone' && !askPhone && !raw.trim()) r = { ok: true, value: '' };
    else r = V[id](raw);
    showField(id, r.ok ? '' : t(V.errKey(r.code)));
    if (id === 'email') showSuggestion(suggest ? (r.ok ? V.suggestEmail(raw) : (r.suggestion || null)) : null);
    return r;
  }
  function onBlur(id) {
    dirty[id] = true;
    if (id === 'phone' && V && $(id).value) $(id).value = V.formatPhoneLive($(id).value);
    checkField(id, true);
  }
  /* '0722123456' becomes '0722 123 456' while typing; the caret stays after the same digit */
  function liveFormatPhone(inputType) {
    var el = $('phone');
    if (!V || (inputType || '').indexOf('delete') === 0) return;
    var v = el.value, f = V.formatPhoneLive(v);
    if (f === v) return;
    var pos = el.selectionStart, keep = 0, i;
    if (pos !== null && pos !== undefined && document.activeElement === el) {
      for (i = 0; i < pos; i++) if (/[0-9+]/.test(v.charAt(i))) keep++;
    } else { pos = null; }
    el.value = f;
    if (pos !== null) {
      var at = 0;
      for (i = 0; i < f.length && keep > 0; i++) { at = i + 1; if (/[0-9+]/.test(f.charAt(i))) keep--; }
      try { el.setSelectionRange(at, at); } catch (e) { /* a field type without a caret: nothing to restore */ }
    }
  }
  FIELDS.forEach(function (id) {
    var el = $(id);
    el.addEventListener('blur', function () { onBlur(id); });
    el.addEventListener('input', function (e) {
      if (id === 'phone') liveFormatPhone(e && e.inputType);
      if (id === 'email') showSuggestion(null);   /* a suggestion belongs to the text it was made for */
      if (dirty[id] || $(id + '-msg').textContent) { dirty[id] = true; checkField(id); }   /* once shown, an error goes away as soon as it is fixed */
    });
  });
  /* marketing opt-ins (ext_consent, #consent): never ticked in advance, never needed to buy; SMS only with a valid phone */
  var mkSms = $('mk-sms');
  function syncSms() {
    var raw = $('phone').value, ok = !!raw.trim() && (!V || V.phone(raw).ok);
    mkSms.disabled = !ok;
    if (!ok) mkSms.checked = false;
    if ($('mk-sms-hint')) $('mk-sms-hint').hidden = ok;
  }
  if (mkSms) { ['input', 'change', 'blur'].forEach(function (n) { $('phone').addEventListener(n, syncSms); }); syncSms(); }
  if ($('email-suggest')) $('email-suggest').addEventListener('click', function () {
    var address = this.dataset.address;
    if (!address) return;
    $('email').value = address;
    dirty.email = true;
    checkField('email');
    $('email').focus();
  });
  if (seatApi) {
    seatApi.onChange(function () { if ($('qty-msg').textContent) checkQty(); render(); });
  } else {
    $('qty-minus').addEventListener('click', function () { $('qty').value = Math.max(minQty(), qty() - 1); checkQty(); });
    $('qty-plus').addEventListener('click', function () { $('qty').value = Math.min(Math.max(maxPlain(), minQty()), qty() + 1); checkQty(); });
    $('qty').addEventListener('input', checkQty);
  }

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
    var okQty = checkQty();
    var checked = {}, firstBad = null;   /* every field shows its own message; focus goes to the first wrong one */
    FIELDS.forEach(function (id) { dirty[id] = true; checked[id] = checkField(id, true); if (!checked[id].ok && !firstBad) firstBad = id; });
    if (!okQty) { if (seatApi) seatApi.focus(); else $('qty').focus(); return; }
    if (firstBad) { $(firstBad).focus(); return; }
    var ageApi = window.KV_AGE;   /* age.js: "I confirm that I am 18 or older", when the event or the chosen items need it */
    if (ageApi && !ageApi.ok()) { ageApi.complain(); return; }
    var ack = $('ack');
    if (!isFree() && ack && !ack.checked) { $('ack-msg').textContent = t('js.v_ack'); $('ack-msg').className = 'msg bad'; ack.focus(); return; }
    var n = qty(), email = checked.email.value, who = checked.name.value, tel = checked.phone.value;
    var picked = seatApi ? seatApi.selected().sort() : null;
    /* a new key whenever anything the server compares on a replay changes: the same key with other details is refused */
    var withLines = bundles(), withCats = prices();
    var sig = n + '|' + email.toLowerCase() + '|' + who + '|' + tel + (picked ? '|' + picked.join(',') : '')
      + (withLines ? '|' + JSON.stringify(withLines.lines()) : '') + (withCats ? '|' + withCats.sig() : '');
    if (!idem || sig !== idemFor) { idem = KV.randomId(); idemFor = sig; }
    busy = true; KV.busy($('buy-btn'), true);
    var body = { event_id: root.dataset.eventId, name: who, email: email, qty: n, idempotency_key: idem };
    if (tel) body.phone = tel;
    if (picked) body.seats = picked;
    if (withLines) body.lines = withLines.lines();   /* bundles and add-ons: the server prices and checks them again */
    if (withCats) withCats.extend(body);             /* categories (one per ticket) and the member token */
    if (invite) body.invite_token = invite;
    if (ageApi) ageApi.extend(body);   /* age_confirmed: true, only when it was needed and ticked */
    var mkEmail = $('mk-email'), wantSms = !!mkSms && !mkSms.disabled && mkSms.checked;
    if (mkEmail && (mkEmail.checked || wantSms)) {   /* only what was ticked, and which text version (and language) was shown */
      body.marketing_email = mkEmail.checked; body.marketing_sms = wantSms;
      body.consent_version = $('consent').dataset.version; body.consent_lang = $('consent').dataset.lang;
    }
    api('/api/checkout', { method: 'POST', body: body }).then(function (r) {
      busy = false; KV.busy($('buy-btn'), false);
      if (!r.ok) {
        var d = r.data || {};
        if (FIELDS.indexOf(d.field) >= 0) {   /* the server refused one of the three: say so under that field */
          showField(d.field, KV.errMsg(r));
          if (d.field === 'email') showSuggestion(d.suggestion || null);
          $(d.field).focus();
          return;
        }
        $('buy-err').textContent = KV.errMsg(r);
        if (seatApi && r.data && r.data.error === 'seat_taken') seatApi.refresh(); /* drop the seats someone else took */
        if (withLines && r.data && r.data.error === 'sold_out') withLines.refresh(); /* a size ran out: show the new stock */
        if (withCats && r.data && r.data.error === 'member_token') withCats.memberFailed(); /* the member check ran out */
        return;
      }
      if (r.data.status === 'paid') { go(r.data.order_id); return; }
      $('buy-btn').hidden = true;
      if (seatApi) seatApi.lock(r.data);
      showPayment(r.data);
    });
  });
  /* the handle bundles.js uses to tell this page that the chosen bundles changed */
  window.KV_EVENT = { render: checkQty, maxTickets: function () { return Math.min(max, 10); } };
  render();
})();
