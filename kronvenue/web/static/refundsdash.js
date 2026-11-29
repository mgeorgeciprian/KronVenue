/* Dashboard: under every published or cancelled event, "Orders and refunds" (kronvenue/ext_refunds.py). It lists the
   online orders, each with a full refund, and offers "Cancel the event", which stops sales and refunds every order in
   batches. Every confirmation is inside the page (never confirm()). dashboard.js calls KV.refundsDash.mount(row, event).
   Text only (h()). The list shows a name and a shortened address, never an order id. */
(function () {
  'use strict';
  var KV = window.KV;
  if (!KV) return;
  var t = KV.t, h = KV.h, $ = KV.$;

  function call(e, path, opts) {
    return KV.api('/api/events/' + encodeURIComponent(e.id) + path, opts);
  }

  function say(msg, text, kind) {
    msg.className = 'msg' + (kind ? ' ' + kind : '');
    msg.textContent = text || '';
  }

  /* "1 bilet", "3 bilete", "20 de bilete" (Romanian puts "de" from 20 on, except after 01-19) */
  function qtyText(n) {
    if (n === 1) return t('refund.qty_1');
    var r = n % 100;
    return t(r === 0 || r >= 20 ? 'refund.qty_de' : 'refund.qty_n', { n: n });
  }

  function stateText(o) {
    if (o.status !== 'refunded' && o.refund && o.refund.status === 'failed') {
      return t('refund.st_failed', { message: o.refund.message || '-' });
    }
    if (o.refund && o.refund.status === 'pending') return t('refund.st_pending');
    return t('refund.st_' + o.status);
  }

  function orderRow(ctx, o) {
    var total = KV.money(o.total_bani);
    var failed = o.status !== 'refunded' && o.refund && o.refund.status === 'failed';
    var row = h('li', { 'class': 'rf-row' }, [
      h('span', {}, t('refund.row', { buyer: o.buyer || '-', email: o.email_hint, qty: qtyText(o.qty), total: total })),
      h('span', { 'class': 'badge' + (failed ? ' bad' : '') }, stateText(o))
    ]);
    if (o.status !== 'paid' && o.status !== 'refund_due') return row;
    var act = h('button', { 'class': 'btn small', type: 'button' }, t('refund.act'));
    var yes = h('button', { 'class': 'btn primary small', type: 'button' }, t('refund.yes', { total: total }));
    var no = h('button', { 'class': 'btn small', type: 'button' }, t('refund.no'));
    var ask = h('div', { 'class': 'rf-ask', hidden: '' }, [
      h('p', {}, t('refund.ask', { total: total, buyer: o.buyer || o.email_hint })), h('p', { 'class': 'actions' }, [yes, no])
    ]);
    act.addEventListener('click', function () { ask.hidden = false; act.hidden = true; yes.focus(); });
    no.addEventListener('click', function () { ask.hidden = true; act.hidden = false; act.focus(); });
    yes.addEventListener('click', function () {
      KV.busy(yes, true);
      call(ctx.e, '/orders/' + encodeURIComponent(o.ref) + '/refund', { method: 'POST', auth: true }).then(function (r) {
        KV.busy(yes, false);
        if (!r.ok) { say(ctx.msg, KV.errMsg(r), 'bad'); load(ctx); return; }
        KV.toast(t('refund.done', { total: total }), 'ok');
        load(ctx);
      });
    });
    row.appendChild(act);
    row.appendChild(ask);
    return row;
  }

  /* cancel (or finish refunding) the event: one call refunds a batch; go on while each call makes progress */
  function run(ctx, msg, btn) {
    var done = 0;
    KV.busy(btn, true);
    (function step() {
      call(ctx.e, '/cancel', { method: 'POST', auth: true, body: { confirm: true } }).then(function (r) {
        if (!r.ok) { KV.busy(btn, false); say(msg, KV.errMsg(r), 'bad'); return; }
        done += r.data.refunded;
        markCancelled(ctx);
        say(msg, t('refund.cancel_progress', { done: done, left: r.data.remaining }));
        if (r.data.remaining > 0 && r.data.refunded > 0) { step(); return; }
        KV.busy(btn, false);
        var left = r.data.remaining;
        KV.toast(left > 0 ? t('refund.cancel_left', { left: left }) : t('refund.cancel_done'), left > 0 ? 'bad' : 'ok');
        load(ctx);
      });
    })();
  }

  function markCancelled(ctx) {
    var pill = ctx.li.querySelector('h3 .pill.published');
    if (pill) { pill.className = 'pill cancelled'; pill.textContent = t('status.cancelled'); }
    ctx.e.status = 'cancelled';
  }

  function cancelBox(ctx) {
    var id = ctx.e.id;
    var open = h('button', { 'class': 'btn', type: 'button' }, t('refund.cancel_btn'));
    var ack = h('input', { type: 'checkbox', id: 'rf-ack-' + id, 'aria-describedby': 'rf-cmsg-' + id });
    var msg = h('p', { 'class': 'msg', id: 'rf-cmsg-' + id, role: 'status' });
    var go = h('button', { 'class': 'btn primary', type: 'button' }, t('refund.cancel_go'));
    var keep = h('button', { 'class': 'btn', type: 'button' }, t('refund.no'));
    var box = h('section', { 'class': 'card rf-cancel', hidden: '', 'aria-labelledby': 'rf-ch-' + id }, [
      h('h4', { id: 'rf-ch-' + id }, t('refund.cancel_h')),
      h('p', {}, t('refund.cancel_p')),
      h('div', { 'class': 'field check' }, [ack, h('label', { 'for': 'rf-ack-' + id }, t('refund.cancel_ack'))]),
      msg,
      h('p', { 'class': 'actions' }, [go, keep])
    ]);
    ack.addEventListener('change', function () { say(msg, ''); });
    open.addEventListener('click', function () { box.hidden = false; open.hidden = true; ack.focus(); });
    keep.addEventListener('click', function () { box.hidden = true; open.hidden = false; open.focus(); });
    go.addEventListener('click', function () {
      if (!ack.checked) { say(msg, t('refund.cancel_need'), 'bad'); ack.focus(); return; }
      run(ctx, msg, go);
    });
    return h('div', { 'class': 'rf-cancel-wrap' }, [open, box]);
  }

  function retryBox(ctx, n) {
    var msg = h('p', { 'class': 'msg', role: 'status' }, t('refund.to_refund', { n: n }));
    var go = h('button', { 'class': 'btn primary', type: 'button' }, t('refund.cancel_retry'));
    go.addEventListener('click', function () { run(ctx, msg, go); });
    return h('div', { 'class': 'rf-retry' }, [msg, go]);
  }

  function load(ctx) {
    call(ctx.e, '/orders', { auth: true }).then(function (r) {
      var panel = ctx.panel;
      panel.textContent = '';
      if (!r.ok) { panel.appendChild(h('p', { 'class': 'error', role: 'alert' }, KV.errMsg(r))); return; }
      var d = r.data;
      ctx.msg = h('p', { 'class': 'msg', role: 'status' });
      panel.appendChild(h('h4', {}, t('refund.h')));
      panel.appendChild(h('p', { 'class': 'hint' }, t('refund.policy')));
      if (!d.orders.length) {
        panel.appendChild(h('p', { 'class': 'muted' }, t('refund.none')));
      } else {
        var list = h('ul', { 'class': 'rf-list' });
        d.orders.forEach(function (o) { list.appendChild(orderRow(ctx, o)); });
        panel.appendChild(list);
      }
      panel.appendChild(ctx.msg);
      if (d.event_status === 'published') panel.appendChild(cancelBox(ctx));
      else if (d.event_status === 'cancelled' && d.to_refund > 0) panel.appendChild(retryBox(ctx, d.to_refund));
    });
  }

  function mount(li, e) {
    if (e.status !== 'published' && e.status !== 'cancelled') return;
    var pid = 'rf-' + e.id;
    var panel = h('div', { 'class': 'rf-panel', id: pid, hidden: '' });
    var btn = h('button', { 'class': 'btn', type: 'button', 'aria-expanded': 'false', 'aria-controls': pid }, t('refund.btn'));
    var ctx = { li: li, e: e, panel: panel, msg: null };
    btn.addEventListener('click', function () {
      var open = btn.getAttribute('aria-expanded') !== 'true';
      btn.setAttribute('aria-expanded', String(open));
      panel.hidden = !open;
      if (open) load(ctx);
    });
    var actions = li.querySelector('.actions');
    if (actions) {
      actions.appendChild(btn);
      li.insertBefore(panel, actions.nextSibling);
    } else {
      li.appendChild(btn);
      li.appendChild(panel);
    }
  }

  /* refunds the bank refused later (the money went back to the venue's balance): shown until the venue marks them settled */
  function failureRow(f) {
    var li = h('li', {}, [h('span', {}, t('refund.fail_line', { event: f.event_title, buyer: f.buyer || '-',
      email: f.email_hint, amount: KV.money(f.amount_bani), reason: f.reason }))]);
    var btn = h('button', { 'class': 'btn small', type: 'button' }, t('refund.fail_resolve'));
    var yes = h('button', { 'class': 'btn small primary', type: 'button' }, t('refund.fail_yes'));
    var no = h('button', { 'class': 'btn small', type: 'button' }, t('refund.no'));
    var msg = h('p', { 'class': 'msg', role: 'status' });
    var ask = h('div', { hidden: '' }, [h('p', {}, t('refund.fail_ask')), h('p', { 'class': 'actions' }, [yes, no])]);
    btn.addEventListener('click', function () { ask.hidden = false; btn.hidden = true; yes.focus(); });
    no.addEventListener('click', function () { ask.hidden = true; btn.hidden = false; btn.focus(); });
    yes.addEventListener('click', function () {
      KV.busy(yes, true);
      KV.api('/api/venues/me/refund-failures/' + encodeURIComponent(f.ref) + '/resolve', { method: 'POST', auth: true, body: {} })
        .then(function (r) {
          KV.busy(yes, false);
          if (!r.ok) { say(msg, KV.errMsg(r), 'bad'); return; }
          KV.toast(t('refund.fail_done'), 'ok');
          loadFailures();
        });
    });
    li.appendChild(h('p', { 'class': 'actions' }, [btn]));
    li.appendChild(ask);
    li.appendChild(msg);
    return li;
  }

  function loadFailures() {
    var box = $('refund-fails'), list = $('rf-fails-list');
    if (!box || !list || !KV.store.get(KV.KEY)) return;
    KV.api('/api/venues/me/refund-failures', { auth: true }).then(function (r) {
      list.textContent = '';
      var items = r.ok && r.data ? r.data.failures : [];
      box.hidden = !items.length;
      items.forEach(function (f) { list.appendChild(failureRow(f)); });
    });
  }

  var board = $('board');
  if (board) {
    new MutationObserver(function () { if (!board.hidden) loadFailures(); })
      .observe(board, { attributes: true, attributeFilter: ['hidden'] });
    if (!board.hidden) loadFailures();
  }

  KV.refundsDash = { mount: mount };
})();
