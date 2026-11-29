/* Platform admin page (/admin, kronvenue/ext_admin.py). The admin token is pasted once and kept in sessionStorage only
   (this tab), like the venue key on /dashboard. Every text comes from KV.t('admin.*'); every value goes in as text. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$, h = KV.h;
  var root = $('adm');
  if (!root) return;
  var TOKEN = 'kv_admin_token';
  var MAX = parseInt(root.getAttribute('data-max-months'), 10) || 36;
  var me = null, current = null, pending = null, searchPage = 1, auditPage = 1;

  function token() { return KV.store.get(TOKEN); }

  /* call(path, {method, body, idem}) -> {ok, status, data}. Never throws. A 401 forgets the token and shows the login. */
  function call(path, opts) {
    opts = opts || {};
    var headers = { 'Accept': 'application/json' };
    var tk = token();
    if (tk) headers['Authorization'] = 'Bearer ' + tk;
    if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
    if (opts.idem) headers['Idempotency-Key'] = opts.idem;
    var url = '/api/admin/v1' + path + (path.indexOf('?') >= 0 ? '&' : '?') + 'lang=' + KV.lang;
    return fetch(url, {
      method: opts.method || 'GET', headers: headers, credentials: 'omit', cache: 'no-store',
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body)
    }).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        if (res.status === 401) { KV.store.del(TOKEN); showLogin(t('admin.bad_token')); }
        return { ok: res.ok, status: res.status, data: data };
      });
    }).catch(function () {
      return { ok: false, status: 0, data: { message: t('js.err_network') } };
    });
  }

  function day(d) {
    if (!d) return '';
    try {
      return new Date(String(d).slice(0, 10) + 'T12:00:00Z').toLocaleDateString(KV.lang === 'ro' ? 'ro-RO' : 'en-GB',
        { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' });
    } catch (e) { return String(d); }
  }

  function planBadge(p) {
    if (p.active) return h('span', { 'class': 'pill published' }, t('admin.pl_active', { date: day(p.brand_until) }));
    if (p.expired) return h('span', { 'class': 'badge bad' }, t('admin.pl_expired', { date: day(p.brand_until) }));
    return h('span', { 'class': 'badge' }, t('admin.pl_basic'));
  }

  function msg(el, text, kind) {
    el.textContent = text || '';
    el.className = 'msg' + (kind ? ' ' + kind : '');
  }

  function canWrite() {
    return !!me && me.role === 'superuser' && me.scopes.indexOf('plans:write') >= 0;
  }

  function can(scope) { return !!me && me.scopes.indexOf(scope) >= 0; }

  /* ------------------------------------------------------------------ login */
  function showLogin(text) {
    me = null;
    $('adm-board').hidden = true;
    $('adm-login').hidden = false;
    $('adm-login-err').textContent = text || '';
  }

  function start() {
    $('adm-err').textContent = '';
    if (!token()) { showLogin(''); return; }
    call('/me').then(function (r) {
      if (r.status === 401) return;
      if (!r.ok) { showLogin(KV.errMsg(r)); return; }
      me = r.data;
      var name = me.email || me.token_name || 'KRONVENUE_ADMIN_TOKEN';
      $('adm-who').textContent = t('admin.who', { name: name, role: t('admin.role_' + me.role), scopes: me.scopes.join(', ') });
      $('adm-legacy').hidden = !me.legacy_env_token;
      $('adm-login').hidden = true;
      $('adm-board').hidden = false;
      if (can('venues:read')) { search(1); expiring(); }
    });
  }

  $('adm-login-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var input = $('adm-token'), v = input.value.trim();
    if (!v) { msg($('adm-token-msg'), t('admin.v_token'), 'bad'); input.setAttribute('aria-invalid', 'true'); input.focus(); return; }
    input.removeAttribute('aria-invalid');
    msg($('adm-token-msg'), '');
    KV.store.set(TOKEN, v);
    input.value = '';
    start();
  });

  $('adm-logout').addEventListener('click', function () {
    KV.store.del(TOKEN);
    current = null;
    $('adm-detail').hidden = true;
    showLogin('');
    $('adm-token').focus();
  });

  /* ------------------------------------------------------------------ search */
  function pager(host, page, total, per, go) {
    host.textContent = '';
    var pages = Math.max(1, Math.ceil(total / per));
    if (pages <= 1) return;
    var prev = h('button', { 'class': 'btn small', type: 'button' }, t('admin.prev'));
    var next = h('button', { 'class': 'btn small', type: 'button' }, t('admin.next'));
    prev.disabled = page <= 1;
    next.disabled = page >= pages;
    prev.addEventListener('click', function () { go(page - 1); });
    next.addEventListener('click', function () { go(page + 1); });
    host.appendChild(prev);
    host.appendChild(h('span', { 'class': 'muted' }, t('admin.page', { page: page, pages: pages })));
    host.appendChild(next);
  }

  function venueItem(v, extra) {
    var name = v.name || t('admin.no_name');
    var open = h('button', { 'class': 'btn small', type: 'button', 'aria-label': t('admin.open_aria', { name: name }) }, t('admin.open'));
    open.addEventListener('click', function () { detail(v.venue_id); });
    var meta = [v.city, v.owner_email, v.company_tax_id].filter(function (x) { return !!x; }).join(' · ');
    var kids = [h('h3', {}, name), h('p', { 'class': 'adm-meta' }, meta)];
    if (extra) kids.push(extra);
    kids.push(h('div', { 'class': 'actions' }, [open]));
    return h('li', { 'class': 'card' }, kids);
  }

  function search(page) {
    searchPage = page;
    var q = $('adm-q').value.trim(), plan = $('adm-plan').value;
    var qs = '?page=' + page + '&per_page=20' + (q ? '&q=' + encodeURIComponent(q) : '') + (plan ? '&plan=' + encodeURIComponent(plan) : '');
    $('adm-count').textContent = t('admin.loading');
    call('/venues' + qs).then(function (r) {
      var list = $('adm-results');
      list.textContent = '';
      if (!r.ok) { $('adm-count').textContent = ''; $('adm-err').textContent = KV.errMsg(r); return; }
      $('adm-count').textContent = t('admin.count', { n: r.data.total });
      if (!r.data.venues.length) list.appendChild(h('li', { 'class': 'muted' }, t('admin.none')));
      r.data.venues.forEach(function (v) { list.appendChild(venueItem(v, h('p', {}, [planBadge(v.plan)]))); });
      pager($('adm-pager'), r.data.page, r.data.total, r.data.per_page, search);
    });
  }

  $('adm-search').addEventListener('submit', function (ev) { ev.preventDefault(); search(1); });

  /* ------------------------------------------------------------------ detail */
  function fact(label, value) {
    return h('div', {}, [h('dt', {}, label), h('dd', {}, value)]);
  }

  function detail(id) {
    closeConfirm();
    msg($('adm-plan-msg'), '');
    call('/venues/' + encodeURIComponent(id)).then(function (r) {
      if (!r.ok) { $('adm-err').textContent = KV.errMsg(r); return; }
      var d = r.data, v = d.venue;
      current = d;
      $('adm-detail-h').textContent = v.name || t('admin.no_name');
      var dl = $('adm-facts');
      dl.textContent = '';
      dl.appendChild(fact(t('admin.d_plan'), planBadge(d.plan)));
      dl.appendChild(fact(t('admin.d_owner'), v.owner_email));
      dl.appendChild(fact(t('admin.d_cui'), v.company_tax_id || '-'));
      dl.appendChild(fact(t('admin.d_city'), v.city || '-'));
      dl.appendChild(fact(t('admin.d_address'), v.address || '-'));
      dl.appendChild(fact(t('admin.d_capacity'), v.capacity === null ? '-' : String(v.capacity)));
      dl.appendChild(fact(t('admin.d_onboarding'), t('admin.ob_' + v.onboarding)));
      dl.appendChild(fact(t('admin.d_payout'), v.payout_linked ? t('admin.yes') : t('admin.no')));
      dl.appendChild(fact(t('admin.d_created'), day(v.created_at)));
      if (d.site) dl.appendChild(fact(t('admin.d_site'), h('a', { href: d.site.url, rel: 'noopener' }, '/v/' + d.site.slug)));
      dl.appendChild(fact(t('admin.d_events'), t('admin.d_events_v', d.events)));
      dl.appendChild(fact(t('admin.d_tickets'), t('admin.d_tickets_v', d.tickets)));
      var m = d.this_month;
      dl.appendChild(fact(t('admin.d_due', { month: m.month }), t('admin.d_due_v', {
        total: KV.money(m.total_due_bani), commission: KV.money(m.commission_bani), flat: KV.money(m.flat_fees_bani) })));
      $('adm-ro').hidden = canWrite();
      $('adm-plan-form').hidden = !canWrite();
      $('adm-revoke').hidden = !d.plan.active && !d.plan.expired;
      var sec = $('adm-detail');
      sec.hidden = false;
      sec.focus();
    });
  }

  /* ------------------------------------------------------------------ the Brand plan */
  function mode() { return $('adm-mode-until').checked ? 'until' : 'months'; }

  function todayLocal() {
    var d = new Date(), p = function (n) { return ('0' + n).slice(-2); };
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
  }

  function syncMode() {
    var u = mode() === 'until';
    $('adm-until-f').hidden = !u;
    $('adm-months-f').hidden = u;
    $('adm-until').setAttribute('min', todayLocal());
  }
  $('adm-mode-months').addEventListener('change', syncMode);
  $('adm-mode-until').addEventListener('change', syncMode);
  syncMode();

  function openConfirm(text, yesLabel, action) {
    pending = { action: action, idem: KV.randomId() };   /* one key per confirmation: a retry never applies twice */
    $('adm-confirm-text').textContent = text;
    $('adm-confirm-yes').textContent = yesLabel;
    var box = $('adm-confirm');
    box.hidden = false;
    box.focus();
  }

  function closeConfirm() {
    pending = null;
    $('adm-confirm').hidden = true;
  }

  $('adm-plan-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    if (!current) return;
    var name = current.venue.name || current.venue.owner_email, body = { plan: 'brand' };
    var note = $('adm-note').value.trim();
    if (note) body.note = note;
    if (mode() === 'months') {
      var n = parseInt($('adm-months').value, 10);
      if (!(n >= 1 && n <= MAX)) { msg($('adm-months-msg'), t('admin.v_months', { max: MAX }), 'bad'); $('adm-months').focus(); return; }
      msg($('adm-months-msg'), '');
      body.months = n;
      openConfirm(t('admin.c_months', { venue: name, months: n }), t('admin.yes_grant'), { method: 'POST', body: body });
    } else {
      var u = $('adm-until').value;
      if (!/^\d{4}-\d{2}-\d{2}$/.test(u) || u < todayLocal()) { msg($('adm-until-msg'), t('admin.v_until'), 'bad'); $('adm-until').focus(); return; }
      msg($('adm-until-msg'), '');
      body.until = u;
      openConfirm(t('admin.c_until', { venue: name, date: day(u) }), t('admin.yes_grant'), { method: 'POST', body: body });
    }
  });

  $('adm-revoke').addEventListener('click', function () {
    if (!current) return;
    openConfirm(t('admin.c_revoke', { venue: current.venue.name || current.venue.owner_email }), t('admin.yes_revoke'),
      { method: 'DELETE' });
  });

  $('adm-confirm-no').addEventListener('click', function () { closeConfirm(); $('adm-grant').focus(); });

  $('adm-confirm-yes').addEventListener('click', function () {
    if (!pending || !current) return;
    var btn = $('adm-confirm-yes'), id = current.venue.venue_id, p = pending;
    KV.busy(btn, true);
    call('/venues/' + encodeURIComponent(id) + '/plan', { method: p.action.method, body: p.action.body, idem: p.idem }).then(function (r) {
      KV.busy(btn, false);
      if (!r.ok) { msg($('adm-plan-msg'), KV.errMsg(r), 'bad'); return; }
      closeConfirm();
      var text = r.data.plan.active ? t('admin.ok_granted', { date: day(r.data.plan.brand_until) }) : t('admin.ok_revoked');
      KV.toast(text, 'ok');
      detail(id);
      msg($('adm-plan-msg'), text, 'ok');
      search(searchPage);
      expiring();
    });
  });

  /* ------------------------------------------------------------------ expiring plans */
  function expiring() {
    call('/plans/expiring?days=' + encodeURIComponent($('adm-exp-days').value)).then(function (r) {
      var list = $('adm-expiring');
      list.textContent = '';
      if (!r.ok) return;
      if (!r.data.venues.length) list.appendChild(h('li', { 'class': 'muted' }, t('admin.exp_none')));
      r.data.venues.forEach(function (v) {
        var left = v.days_left === 0 ? t('admin.exp_today') : t('admin.exp_left', { n: v.days_left });
        list.appendChild(venueItem(v, h('p', {}, [h('strong', {}, day(v.brand_until)), ' · ' + left])));
      });
    });
  }
  $('adm-exp-days').addEventListener('change', expiring);

  /* ------------------------------------------------------------------ audit log */
  function audit(page) {
    auditPage = page;
    var btn = $('adm-audit-load');
    KV.busy(btn, true);
    call('/audit?per_page=25&page=' + page).then(function (r) {
      KV.busy(btn, false);
      var list = $('adm-audit');
      list.textContent = '';
      if (!r.ok) { list.appendChild(h('li', { 'class': 'muted' }, KV.errMsg(r))); return; }
      if (!r.data.entries.length) list.appendChild(h('li', { 'class': 'muted' }, t('admin.audit_none')));
      r.data.entries.forEach(function (e) {
        var src = t(e.source === 'env-token' ? 'admin.src_env' : 'admin.src_' + e.source);
        var who = [src, e.token_name, e.admin_email].filter(function (x) { return !!x; }).join(' · ');
        list.appendChild(h('li', { 'class': 'card' }, [
          h('p', {}, [h('strong', {}, e.action), e.target ? ' · ' + e.target : '']),
          h('p', { 'class': 'adm-meta' }, KV.when(e.at) + ' · ' + who),
          h('p', { 'class': 'adm-details' }, JSON.stringify(e.details))
        ]));
      });
      pager($('adm-audit-pager'), r.data.page, r.data.total, r.data.per_page, audit);
    });
  }
  $('adm-audit-load').addEventListener('click', function () { audit(1); });

  /* the accountant's export: the previous month by default; the file comes with the token in a header, never in the URL */
  (function () {
    var month = $('adm-export-month'), msg = $('adm-export-msg');
    if (!month) return;
    var d = new Date(); d.setDate(1); d.setMonth(d.getMonth() - 1);
    month.value = d.getFullYear() + '-' + ('0' + (d.getMonth() + 1)).slice(-2);
    month.max = new Date().toISOString().slice(0, 7);
    function get(kind, btn) {
      msg.textContent = ''; msg.className = 'msg';
      KV.busy(btn, true);
      var q = month.value ? '?month=' + encodeURIComponent(month.value) + '&lang=' + KV.lang : '?lang=' + KV.lang;
      KV.download('/api/admin/v1/export/' + kind + '.csv' + q, { 'Authorization': 'Bearer ' + token() }).then(function (name) {
        msg.className = 'msg ok'; msg.textContent = t('admin.export_done', { name: name });
      }, function (e) {
        msg.className = 'msg bad'; msg.textContent = e.message;
      }).then(function () { KV.busy(btn, false); });
    }
    $('adm-export-invoices').addEventListener('click', function () { get('invoices', this); });
    $('adm-export-orders').addEventListener('click', function () { get('orders', this); });
  })();

  start();
})();
