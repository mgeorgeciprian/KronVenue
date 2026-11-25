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
    var list = $('events');
    list.textContent = '';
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
      list.appendChild(h('li', { 'class': 'card evrow' }, [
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
      ]));
    });
    $('login').hidden = true;
    $('board').hidden = false;
  }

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
