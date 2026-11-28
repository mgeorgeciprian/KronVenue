/* Onboarding wizard: 4 steps, each saved through the API, validated live. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$, api = KV.api;
  var wiz = $('wizard');
  var FREE_MAX = parseInt(wiz.dataset.freeMax, 10);
  var PAYOUT = wiz.dataset.payout || 'iban';   /* 'stripe': step 2 is Stripe's hosted sign-up, not an IBAN */
  var venue = null;
  var pendingEvent = null; // created but not yet published (retry publishes only)
  var busy = false;

  /* email and date rules are the server's own (validate.js); without that script the server alone decides */
  var V = window.KV_VALID || null;
  function bad(key, p) { return { state: 'bad', msg: t(key, p) }; }
  function ok(key, p) { return { state: 'ok', msg: key ? t(key, p) : '' }; }
  function warn(key, p) { return { state: 'warn', msg: t(key, p) }; }

  function vText(id, max) {
    return function () {
      var v = $(id).value.trim();
      if (!v) return bad('js.v_required');
      if (v.length > max) return bad('js.v_max', { n: max });
      return ok();
    };
  }
  function intIn(raw, lo, hi) {
    if (!/^\d{1,5}$/.test(String(raw).trim())) return null;
    var n = parseInt(raw, 10);
    return n >= lo && n <= hi ? n : null;
  }
  function ibanMod97(s) {
    var r = s.slice(4) + s.slice(0, 4), rem = 0;
    for (var i = 0; i < r.length; i++) {
      var c = r.charCodeAt(i), d = c >= 65 ? String(c - 55) : r[i];
      for (var j = 0; j < d.length; j++) rem = (rem * 10 + (d.charCodeAt(j) - 48)) % 97;
    }
    return rem === 1;
  }
  function parsePrice(raw) {
    var m = /^\s*(\d{1,6})(?:[.,](\d{1,2}))?\s*$/.exec(raw);
    if (!m) return null;
    return parseInt(m[1], 10) * 100 + (m[2] ? parseInt((m[2] + '0').slice(0, 2), 10) : 0);
  }
  function maxEventCapacity() { return Math.min(5000, venue && venue.capacity ? venue.capacity : 5000); }

  var validators = {
    owner_email: function () {
      if ($('owner-wrap').hidden) return ok();
      var v = $('owner_email').value.trim();
      if (!v) return bad('js.v_required');
      if (!V) return ok();
      var r = V.email(v);
      return r.ok ? ok() : bad(V.errKey(r.code));
    },
    name: vText('name', 200), address: vText('address', 300), city: vText('city', 100),
    capacity: function () {
      return intIn($('capacity').value, 1, 5000) === null ? bad('js.v_int_range', { lo: 1, hi: 5000 }) : ok();
    },
    company_tax_id: function () {
      return /^[A-Za-z0-9 ]{2,32}$/.test($('company_tax_id').value.trim()) ? ok() : bad('js.v_tax');
    },
    iban: function () {
      var s = $('iban').value.replace(/\s+/g, '').toUpperCase();
      if (!s) return bad('js.v_required');
      if (!/^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$/.test(s)) return bad('js.v_iban_format');
      return ibanMod97(s) ? ok('js.v_iban_ok') : bad('js.v_iban_sum');
    },
    title: vText('title', 200),
    starts_at: function () {
      var v = $('starts_at').value;
      if (!v) return bad('js.v_date_invalid');
      if (!V) {   /* no shared rules loaded: the old check; the server applies the full rules */
        var d = new Date(v);
        if (isNaN(d.getTime())) return bad('js.v_date_invalid');
        return d.getTime() > Date.now() + 60000 ? ok() : bad('js.v_date_future');
      }
      var r = V.eventStart(v);   /* a real date, in the future, at most 2 years ahead (same as the server) */
      return r.ok ? ok() : bad(V.errKey(r.code));
    },
    ev_capacity: function () {
      var max = maxEventCapacity();
      var raw = $('ev_capacity').value.trim();
      if (intIn(raw, 1, 5000) === null) return bad('js.v_int_range', { lo: 1, hi: max });
      var n = parseInt(raw, 10);
      if (n > max) return bad('js.v_capacity_venue', { n: max });
      var price = parsePrice($('price').value);   /* a free-entry event never takes a trial slot: no cap */
      if (n > FREE_MAX && price !== 0 && venue && venue.free_events_left > 0) return warn('js.v_capacity_trial', { n: FREE_MAX });
      return ok();
    },
    price: function () {
      var p = parsePrice($('price').value);
      if (p === null) return bad('js.v_price');
      return p === 0 ? warn('js.v_price_free') : ok();
    }
  };

  function check(id) {
    var r = validators[id]();
    var msg = $(id + '-msg'), input = $(id);
    msg.textContent = r.msg;
    msg.className = 'msg' + (r.state === 'ok' && !r.msg ? '' : ' ' + r.state);
    input.setAttribute('aria-invalid', r.state === 'bad' ? 'true' : 'false');
    return r.state !== 'bad';
  }
  function checkAll(ids) {
    var first = null;
    ids.forEach(function (id) { if (!check(id) && !first) first = id; });
    if (first) $(first).focus();
    return !first;
  }
  Object.keys(validators).forEach(function (id) {
    var el = $(id);
    if (!el) return;   /* the IBAN field is not on the page when payouts go through Stripe */
    el.addEventListener('input', function () { check(id); });
    el.addEventListener('blur', function () { if (el.value) check(id); });
  });
  $('capacity').addEventListener('input', function () { if ($('ev_capacity').value) check('ev_capacity'); });

  /* ---- steps ---- */
  function show(step) {
    ['step1', 'step2', 'step4', 'done'].forEach(function (id) { $(id).hidden = true; });
    var dlg = $('welcome');
    if (dlg.open) dlg.close();
    dlg.removeAttribute('open');
    var heading;
    if (step === 1) { $('step1').hidden = false; heading = $('s1-h'); }
    if (step === 2) { $('step2').hidden = false; heading = $('s2-h'); }
    if (step === 4) { $('step4').hidden = false; heading = $('s4-h'); }
    if (step === 5) { $('done').hidden = false; heading = $('done-h'); }
    if (step === 3) {
      if (typeof dlg.showModal === 'function') dlg.showModal(); else dlg.setAttribute('open', '');
      $('welcome-ok').focus();
    }
    document.querySelectorAll('.steps li').forEach(function (li) {
      var n = parseInt(li.dataset.step, 10), cur = Math.min(step, 4);
      li.classList.toggle('current', n === cur);
      li.classList.toggle('done', n < cur || step === 5);
      if (n === cur) li.setAttribute('aria-current', 'step'); else li.removeAttribute('aria-current');
    });
    if (heading) heading.focus();
  }

  function fail(id, res) {
    if (res.status === 401) {
      KV.store.del(KV.KEY); venue = null; $('owner-wrap').hidden = false;
      $(id).textContent = t('js.key_bad'); show(1); return;
    }
    $(id).textContent = KV.errMsg(res);
  }

  function setBusy(form, on) {
    busy = on;
    form.querySelectorAll('button[type=submit]').forEach(function (b) { KV.busy(b, on); });
  }

  function fillProfile(v) {
    ['name', 'address', 'city', 'capacity', 'company_tax_id'].forEach(function (k) {
      if (v[k] !== null && v[k] !== undefined && !$(k).value) $(k).value = v[k];
    });
  }

  function route(v) {
    venue = v;
    fillProfile(v);
    $('owner-wrap').hidden = true;
    if (v.onboarding === 'active') {
      if (KV.store.get('kv_welcome')) show(4); else show(3);
    } else if (v.onboarding === 'profile_done') show(2);
    else show(1);
  }

  function showKey(key) {
    $('keyval').textContent = key;
    $('keybox').hidden = false;
  }

  $('keycopy').addEventListener('click', function () { KV.copy($('keyval').textContent, $('keycopy')); });

  $('f-profile').addEventListener('submit', function (ev) {
    ev.preventDefault();
    if (busy) return;
    $('err1').textContent = '';
    if (!checkAll(['owner_email', 'name', 'address', 'city', 'capacity', 'company_tax_id'])) return;
    var ack = $('contract_ack'), ackMsg = $('contract_ack-msg');
    if (ack && !ack.checked) {   /* the venue contract and its data processing annex must be accepted */
      ackMsg.textContent = t('legal.wiz_need'); ackMsg.className = 'msg bad'; ack.focus(); return;
    }
    if (ackMsg) { ackMsg.textContent = ''; ackMsg.className = 'msg'; }
    var form = ev.target;
    setBusy(form, true);
    var chain = Promise.resolve({ ok: true });
    if (!KV.store.get(KV.KEY)) {
      chain = api('/api/venues', { method: 'POST', body: { owner_email: $('owner_email').value.trim() } }).then(function (r) {
        if (r.ok) { KV.store.set(KV.KEY, r.data.api_key); showKey(r.data.api_key); $('owner-wrap').hidden = true; }
        return r;
      });
    }
    chain.then(function (r) {
      if (!r.ok) { fail('err1', r); return null; }
      return api('/api/venues/me/profile', {
        method: 'PUT', auth: true,
        body: {
          name: $('name').value.trim(), address: $('address').value.trim(), city: $('city').value.trim(),
          capacity: parseInt($('capacity').value, 10), company_tax_id: $('company_tax_id').value.trim()
        }
      }).then(function (r2) {
        if (!r2.ok) { fail('err1', r2); return null; }
        if (!ack) return r2.data;
        /* record which version of the contract the venue accepted, and when (kept by the server) */
        return api('/api/venues/me/legal/accept', {
          method: 'POST', auth: true, body: { document: 'contract-local', version: form.dataset.contractVersion }
        }).then(function (r3) { if (!r3.ok) { fail('err1', r3); return null; } return r2.data; });
      });
    }).then(function (v) {
      setBusy(form, false);
      if (!v) return;
      venue = v;
      if (v.onboarding === 'active') show(3); else show(2);
    });
  });

  $('f-key').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var key = $('existing_key').value.trim();
    if (!key) { $('existing_key-msg').textContent = t('js.v_key'); return; }
    KV.store.set(KV.KEY, key);
    $('existing_key').value = '';
    resume();
  });

  if ($('f-payout')) $('f-payout').addEventListener('submit', function (ev) {
    ev.preventDefault();
    if (busy) return;
    $('err2').textContent = '';
    if (!checkAll(['iban'])) return;
    var form = ev.target;
    setBusy(form, true);
    api('/api/venues/me/payout', { method: 'POST', auth: true, body: { account_ref: $('iban').value.replace(/\s+/g, '').toUpperCase() } })
      .then(function (r) {
        setBusy(form, false);
        if (!r.ok) { fail('err2', r); return; }
        venue = r.data;
        if (venue.onboarding === 'active') show(3); else show(1);
      });
  });

  /* ---- Stripe: the venue signs up on Stripe's own pages and comes back to /start?stripe=return ---- */
  function checkStripe() {
    $('stripe-state').textContent = t('js.stripe_checking');
    return api('/api/venues/me/stripe', { auth: true }).then(function (r) {
      if (!r.ok) { $('stripe-state').textContent = ''; show(2); fail('err2', r); return; }
      var s = r.data;
      venue = s.venue;
      if (s.charges_enabled) { $('stripe-state').textContent = t('js.stripe_ready'); route(venue); return; }
      if (venue.onboarding === 'draft') { route(venue); return; }
      show(2);
      $('stripe-state').textContent = s.connected ? t('js.stripe_pending') : '';
      $('stripe-check').hidden = !s.connected;
    });
  }
  if (PAYOUT === 'stripe') {
    $('stripe-go').addEventListener('click', function () {
      if (busy) return;
      var b = $('stripe-go');
      $('err2').textContent = '';
      busy = true; KV.busy(b, true);
      $('stripe-state').textContent = t('js.stripe_wait');
      api('/api/venues/me/stripe/onboard', { method: 'POST', auth: true, body: {} }).then(function (r) {
        var url = r.ok && r.data ? r.data.url : null;
        if (typeof url === 'string' && url.indexOf('https://') === 0) { location.href = url; return; }
        busy = false; KV.busy(b, false); $('stripe-state').textContent = '';
        fail('err2', r);
      });
    });
    $('stripe-check').addEventListener('click', function () { checkStripe(); });
  }

  $('welcome-ok').addEventListener('click', function () { KV.store.set('kv_welcome', '1'); show(4); });
  $('welcome').addEventListener('cancel', function (e) { e.preventDefault(); });

  $('f-event').addEventListener('submit', function (ev) {
    ev.preventDefault();
    if (busy) return;
    $('err4').textContent = '';
    if (!checkAll(['title', 'starts_at', 'ev_capacity', 'price'])) return;
    var form = ev.target;
    var capacity = parseInt($('ev_capacity').value, 10);
    setBusy(form, true);
    var create = pendingEvent ? Promise.resolve({ ok: true, data: pendingEvent }) : api('/api/events', {
      method: 'POST', auth: true,
      body: {
        title: $('title').value.trim(), starts_at: new Date($('starts_at').value).toISOString(), capacity: capacity,
        price_bani: parsePrice($('price').value), visibility: $('private').checked ? 'private' : 'public',
        require_phone: $('require_phone').checked
      }
    });
    create.then(function (r) {
      if (!r.ok) { fail('err4', r); return null; }
      pendingEvent = { id: r.data.id, invite_url: r.data.invite_url || null, ok: true };
      return api('/api/events/' + encodeURIComponent(r.data.id) + '/publish', { method: 'POST', auth: true });
    }).then(function (p) {
      setBusy(form, false);
      if (!p) return;
      if (!p.ok) { fail('err4', p); return; }
      var id = pendingEvent.id, invite = pendingEvent.invite_url;
      pendingEvent = null;
      $('done-event').href = invite || ('/e/' + encodeURIComponent(id));
      $('done-door').href = '/e/' + encodeURIComponent(id) + '/door-code';
      if (invite) { $('invite-url').value = invite; $('done-invite').hidden = false; } else { $('done-invite').hidden = true; }
      if (p.data.capacity < capacity) { $('done-cap').textContent = t('wiz.done_cap', { m: p.data.capacity }); $('done-cap').hidden = false; }
      show(5);
    });
  });
  $('invite-copy').addEventListener('click', function () { KV.copy($('invite-url').value, $('invite-copy')); });

  /* default date: next week at 20:00, so the form is valid out of the box */
  (function () {
    var d = new Date(Date.now() + 7 * 86400000); d.setHours(20, 0, 0, 0);
    var p = function (n) { return ('0' + n).slice(-2); };
    $('starts_at').value = d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + 'T20:00';
    /* the picker greys out what the server would refuse: the past and anything more than 2 years ahead */
    var local = function (x) { return x.getFullYear() + '-' + p(x.getMonth() + 1) + '-' + p(x.getDate()) + 'T' + p(x.getHours()) + ':' + p(x.getMinutes()); };
    $('starts_at').min = local(new Date());
    $('starts_at').max = local(new Date(Date.now() + 730 * 86400000));
  })();

  function resume() {
    var key = KV.store.get(KV.KEY);
    if (!key) { $('owner-wrap').hidden = false; show(1); return; }
    api('/api/venues/me', { auth: true }).then(function (r) {
      if (r.status === 401) { KV.store.del(KV.KEY); $('owner-wrap').hidden = false; $('err1').textContent = t('js.key_bad'); show(1); return; }
      if (!r.ok) { $('err1').textContent = KV.errMsg(r); show(1); return; }
      if (PAYOUT === 'stripe' && /[?&]stripe=/.test(location.search)) {
        if (window.history && history.replaceState) {   /* drop ?stripe=..., keep the rest (the language) */
          var q = location.search.replace(/([?&])stripe=[^&]*(&|$)/, function (m, a, b) { return b ? a : ''; });
          history.replaceState(null, '', location.pathname + (q === '?' ? '' : q));
        }
        venue = r.data; fillProfile(r.data); $('owner-wrap').hidden = true;
        checkStripe();
        return;
      }
      route(r.data);
    });
  }
  resume();
})();
