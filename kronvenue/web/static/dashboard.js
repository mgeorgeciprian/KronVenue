/* Venue dashboard. The API key lives in sessionStorage only. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$, h = KV.h;

  function showLogin(msg) {
    $('board').hidden = true;
    $('login').hidden = false;
    $('login-err').textContent = msg || '';
  }

  function stat(label, value) {
    return h('div', { 'class': 'card stat' }, [h('strong', {}, value), h('span', { 'class': 'muted' }, label)]);
  }

  function pill(kind, text) {
    return h('span', { 'class': 'pill ' + kind }, text);
  }

  function row(label, value) {
    return h('div', {}, [h('dt', {}, label), h('dd', {}, value)]);
  }

  function render(d) {
    var totals = $('totals');
    totals.textContent = '';
    totals.appendChild(stat(t('dash.month'), d.month_tickets));
    totals.appendChild(stat(t('dash.due'), KV.money(d.month_total_due_bani)));
    totals.appendChild(stat(t('dash.free_left'), d.venue.free_events_left + ' / ' + d.venue.free_events_total));
    if (KV.consentDash) KV.consentDash.mount(totals); /* consentdash.js: news subscribers (counts, CSV export, settings) */
    payIssues(d.payment_issues);
    var list = $('events');
    list.textContent = '';
    hallRows = {};
    $('none').hidden = d.events.length > 0;
    d.events.forEach(function (r) {
      var e = r.event, isPrivate = e.visibility === 'private';
      var title = h('h3', {}, [e.title]);
      if (isPrivate) title.appendChild(h('span', { 'class': 'badge' }, t('dash.private')));
      /* status pills carry words, never colour alone: published / draft / cancelled, plus free period and sold out */
      title.appendChild(pill(e.status, t('status.' + e.status)));
      if (e.tier === 'free_trial') title.appendChild(pill('trial', t('ui.pill_trial')));
      if (e.status === 'published' && r.remaining <= 0) title.appendChild(pill('soldout', t('ui.pill_soldout')));
      var actions = h('div', { 'class': 'actions' }, [
        h('a', { 'class': 'btn', href: '/e/' + encodeURIComponent(e.id) + '/door-code' }, t('dash.door'))
      ]);
      if (!isPrivate && e.status === 'published') {
        actions.appendChild(h('a', { 'class': 'btn', href: '/e/' + encodeURIComponent(e.id) }, t('dash.open')));
      }
      if (e.status === 'draft') actions.appendChild(hallLink(e, 'hall.design', 'hall.design_aria')); /* hall designer (ext_hall) */
      hallRows[e.id] = { actions: actions, e: e };
      var li = h('li', { 'class': 'card evrow' }, [
        title,
        h('p', { 'class': 'muted' }, KV.when(e.starts_at)),
        /* quiet bar: sold out of capacity */
        h('progress', { 'class': 'progress', max: String(e.capacity), value: String(r.sold),
                        'aria-label': t('ui.progress', { sold: r.sold, cap: e.capacity }) }),
        h('dl', {}, [
          row(t('dash.sold'), r.sold), row(t('dash.held'), r.held), row(t('dash.left'), r.remaining),
          row(t('dash.gross'), KV.money(r.gross_bani)), row(t('dash.fees'), KV.money(r.buyer_fees_bani)),
          row(t('dash.comm'), KV.money(r.commission_bani))
        ]),
        actions
      ]);
      list.appendChild(li);
      if (KV.images) KV.images.mount(li, e); /* images manager (imagemgr.js): poster and gallery of this event */
      if (KV.bundlesDash) KV.bundlesDash.mount(li, e); /* bundlesdash.js: pack list and redeemed vouchers of this event */
      if (KV.pricesDash) KV.pricesDash.mount(li, e); /* pricesdash.js: the event's format (2D, 3D ...) and price card */
      if (KV.refundsDash) KV.refundsDash.mount(li, e); /* refundsdash.js: online orders, full refunds, cancel the event */
      if (KV.editDash) KV.editDash.mount(li, e); /* editdash.js: change title, date, tickets, price; buyers told of a new date */
    });
    $('login').hidden = true;
    $('board').hidden = false;
    /* published events that have numbered seats get "View hall" (the hall designer shows them read-only, with sold and held seats) */
    KV.api('/api/venues/me/halls', { auth: true }).then(function (r) {
      if (!r.ok || !r.data || !r.data.halls) return;
      r.data.halls.forEach(function (x) {
        var row = hallRows[x.event_id];
        if (row && row.e.status !== 'draft') row.actions.appendChild(hallLink(row.e, 'hall.view', 'hall.view_aria'));
      });
    });
  }

  /* second payments on orders that were already paid (the engine records them once): a count and a list, shown only when
     there is an open one. Text only. */
  function payIssues(p) {
    var box = $('pay-issues'), list = $('pay-issues-list');
    if (!box || !list) return;
    var open = p && p.open ? p.open : 0;
    box.hidden = open === 0;
    list.textContent = '';
    if (!open) return;
    $('pay-issues-h').textContent = t('dash.pay_issues_h', { n: open });
    (p.items || []).forEach(function (x) {
      var amount = x.amount_bani === null || x.amount_bani === undefined ? t('dash.pay_issue_noamount') : KV.money(x.amount_bani);
      var li = h('li', {}, [h('span', {}, t('dash.pay_issue_line', {
        event: x.event_title, ref: x.psp_ref, when: KV.when(x.created_at), order: x.order_id, amount: amount
      }))]);
      li.appendChild(issueActions(x, amount));          /* the dashboard lists only the open ones */
      list.appendChild(li);
    });
  }

  /* close a second payment (ext_payissues): give it back through the provider, or mark it settled; asked in the page */
  function issueActions(x, amount) {
    var msg = h('p', { 'class': 'msg', role: 'status' });
    var refund = h('button', { 'class': 'btn small', type: 'button' }, t('payiss.refund'));
    var resolve = h('button', { 'class': 'btn small', type: 'button' }, t('payiss.resolve'));
    var ask = h('div', { 'class': 'pay-ask', hidden: '' });
    function askThen(text, yesLabel, path, done) {
      ask.textContent = '';
      var yes = h('button', { 'class': 'btn small primary', type: 'button' }, yesLabel);
      var no = h('button', { 'class': 'btn small', type: 'button' }, t('payiss.no'));
      ask.appendChild(h('p', {}, text));
      ask.appendChild(h('p', { 'class': 'actions' }, [yes, no]));
      ask.hidden = false;
      yes.focus();
      no.addEventListener('click', function () { ask.hidden = true; refund.focus(); });
      yes.addEventListener('click', function () {
        KV.busy(yes, true);
        KV.api('/api/venues/me/payment-issues/' + encodeURIComponent(x.id) + path, { method: 'POST', auth: true, body: {} })
          .then(function (r) {
            KV.busy(yes, false);
            if (!r.ok) { msg.className = 'msg bad'; msg.textContent = KV.errMsg(r); return; }
            KV.toast(t(done), 'ok');
            load();
          });
      });
    }
    refund.addEventListener('click', function () {
      askThen(t('payiss.ask_refund', { amount: amount }), t('payiss.yes_refund', { amount: amount }), '/refund', 'payiss.done_refund');
    });
    resolve.addEventListener('click', function () {
      askThen(t('payiss.ask_resolve'), t('payiss.yes_resolve'), '/resolve', 'payiss.done_resolve');
    });
    return h('div', { 'class': 'pay-actions' }, [h('p', { 'class': 'actions' }, [refund, resolve]), ask, msg]);
  }

  var hallRows = {};
  function hallLink(e, label, aria) {
    return h('a', { 'class': 'btn', href: '/hall/' + encodeURIComponent(e.id), 'aria-label': t(aria, { title: e.title }) }, t(label));
  }

  KV.dashReload = function () { load(); };   /* the row panels (editdash.js) redraw the board after a change */

  function load() {
    $('board-err').textContent = '';
    if (!KV.store.get(KV.KEY)) { showLogin(''); return; }
    KV.api('/api/venues/me/dashboard', { auth: true }).then(function (r) {
      if (r.status === 401) { KV.store.del(KV.KEY); showLogin(t('js.key_bad')); return; }
      if (!r.ok) { $('board-err').textContent = KV.errMsg(r); return; }
      render(r.data);
    });
  }

  $('f-login').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var k = $('key').value.trim();
    if (!k) { $('key-msg').textContent = t('js.v_key'); $('key').setAttribute('aria-invalid', 'true'); return; }
    KV.store.set(KV.KEY, k);
    $('key').value = '';
    $('key-msg').textContent = '';
    load();
  });
  $('logout').addEventListener('click', function () { KV.store.del(KV.KEY); showLogin(''); });
  load();
})();
