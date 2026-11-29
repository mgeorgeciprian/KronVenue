/* /members: the venue's member list (search, add, tier, deactivate), the loyalty programme (tiers in order, member price per
   category, thresholds, cap per order, points per RON, automatic upgrade) and CSV import / export. Member data is personal data:
   it only travels with the venue key. Text only (h() / textContent). The server checks everything again. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$, h = KV.h, lang = KV.lang;
  var TABS = ['list', 'tiers', 'import'];
  var state = { prog: null, cats: [], q: '', tier: '', active: '', offset: 0, limit: 25 };
  var uid = 0;
  function nid(p) { uid += 1; return p + uid; }

  function toUnits(s) {
    s = String(s === undefined || s === null ? '' : s).trim().replace(/\s/g, '').replace(',', '.');
    if (!/^\d{1,9}(\.\d{1,2})?$/.test(s)) return null;
    var p = s.split('.');
    return parseInt(p[0], 10) * 100 + (p[1] ? parseInt((p[1] + '0').slice(0, 2), 10) : 0);
  }
  function fromUnits(v) {
    if (v === null || v === undefined) return '';
    var s = Math.floor(v / 100) + (v % 100 ? '.' + ('0' + (v % 100)).slice(-2) : '');
    return lang === 'ro' ? s.replace('.', ',') : s;
  }
  function tierName(tr) { return tr['name_' + lang] || tr.name_ro || tr.key; }

  function showLogin(msg) { $('board').hidden = true; $('login').hidden = false; $('login-err').textContent = msg || ''; }
  function api(path, opts) {
    opts = opts || {}; opts.auth = true;
    return KV.api(path, opts).then(function (r) {
      if (r.status === 401) { KV.store.del(KV.KEY); showLogin(t('js.key_bad')); }
      return r;
    });
  }
  function selectTab(name) {
    TABS.forEach(function (n) {
      var tab = $('tab-' + n), on = n === name;
      tab.setAttribute('aria-selected', on ? 'true' : 'false'); tab.tabIndex = on ? 0 : -1;
      $('panel-' + n).hidden = !on;
    });
  }
  TABS.forEach(function (n, i) {
    var tab = $('tab-' + n);
    tab.addEventListener('click', function () { selectTab(n); });
    tab.addEventListener('keydown', function (e) {
      var d = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
      if (!d) return;
      e.preventDefault();
      var next = TABS[(i + d + TABS.length) % TABS.length];
      selectTab(next); $('tab-' + next).focus();
    });
  });
  function field(id, label, el) { return h('div', { 'class': 'field' }, [h('label', { 'for': id }, label), el]); }

  function load() {
    $('board-err').textContent = '';
    if (!KV.store.get(KV.KEY)) { showLogin(''); return; }
    Promise.all([api('/api/members/program'), api('/api/price-cards')]).then(function (rs) {
      if (rs.some(function (r) { return r.status === 401; })) return;
      if (!rs[0].ok) { $('board-err').textContent = KV.errMsg(rs[0]); return; }
      state.prog = rs[0].data;
      var seen = {};
      state.cats = [];
      ((rs[1].ok && rs[1].data.cards) || []).forEach(function (c) {
        c.categories.forEach(function (k) { if (!seen[k.key]) { seen[k.key] = true; state.cats.push(k); } });
      });
      $('login').hidden = true; $('board').hidden = false;
      drawList(); drawTiers(); drawImport();
    });
  }

  /* ---------------------------------------------------------------- the member list */
  function tierSelect(id, value, withAll) {
    var sel = h('select', { id: id });
    if (withAll) sel.appendChild(h('option', { value: '' }, t('price.mui_all_tiers')));
    state.prog.tiers.forEach(function (tr) { sel.appendChild(h('option', { value: tr.key }, tierName(tr))); });
    sel.value = value || (withAll ? '' : state.prog.tiers[0].key);
    return sel;
  }
  function drawList() {
    var p = $('panel-list');
    p.textContent = '';
    /* add a member */
    var card = h('input', { id: 'm-card', type: 'text', maxlength: '40', autocomplete: 'off', spellcheck: 'false' });
    var email = h('input', { id: 'm-email', type: 'email', maxlength: '254', autocomplete: 'off' });
    var name = h('input', { id: 'm-name', type: 'text', maxlength: '80', autocomplete: 'off' });
    var tsel = tierSelect('m-tier', '', false);
    var addErr = h('p', { 'class': 'error', role: 'alert' });
    var add = h('button', { type: 'submit', 'class': 'btn primary' }, t('price.mui_add'));
    var form = h('form', { 'class': 'card form', novalidate: '' }, [h('h2', {}, t('price.mui_add_h')),
      h('div', { 'class': 'pc-member' }, [field('m-card', t('price.js_card_l'), card), field('m-email', t('price.mui_email'), email),
        field('m-name', t('price.mui_name'), name), field('m-tier', t('price.mui_tier'), tsel)]), addErr, h('p', {}, [add])]);
    form.addEventListener('submit', function (ev) {
      ev.preventDefault(); addErr.textContent = ''; KV.busy(add, true);
      api('/api/members', { method: 'POST', body: { card_number: card.value, email: email.value, name: name.value, tier: tsel.value } }).then(function (r) {
        KV.busy(add, false);
        if (!r.ok) {
          addErr.textContent = KV.errMsg(r);
          var map = { card_number: card, email: email, name: name, tier: tsel };
          if (r.data && map[r.data.field]) map[r.data.field].focus();
          return;
        }
        KV.toast(t('price.mui_added'), 'ok'); card.value = email.value = name.value = ''; search();
      });
    });
    p.appendChild(form);
    /* search */
    var q = h('input', { id: 'm-q', type: 'search', maxlength: '80', value: state.q });
    var fsel = tierSelect('m-ftier', state.tier, true);
    var asel = h('select', { id: 'm-active' });
    [['', t('price.mui_any')], ['1', t('price.mui_active')], ['0', t('price.mui_inactive')]].forEach(function (o) { asel.appendChild(h('option', { value: o[0] }, o[1])); });
    asel.value = state.active;
    var go = h('button', { type: 'submit', 'class': 'btn' }, t('price.mui_search'));
    var sf = h('form', { 'class': 'pc-toolbar', role: 'search', novalidate: '' }, [field('m-q', t('price.mui_q'), q), field('m-ftier', t('price.mui_tier'), fsel),
      field('m-active', t('price.mui_status'), asel), go]);
    sf.addEventListener('submit', function (ev) { ev.preventDefault(); state.q = q.value.trim(); state.tier = fsel.value; state.active = asel.value; state.offset = 0; search(); });
    p.appendChild(h('h2', {}, t('price.mui_list_h')));
    p.appendChild(sf);
    p.appendChild(h('div', { id: 'm-results', 'aria-live': 'polite' }));
    search();
  }
  function search() {
    var qs = '?limit=' + state.limit + '&offset=' + state.offset + (state.q ? '&q=' + encodeURIComponent(state.q) : '') +
      (state.tier ? '&tier=' + encodeURIComponent(state.tier) : '') + (state.active ? '&active=' + state.active : '');
    api('/api/members' + qs).then(function (r) {
      var box = $('m-results');
      if (!box) return;
      box.textContent = '';
      if (!r.ok) { box.appendChild(h('p', { 'class': 'error' }, KV.errMsg(r))); return; }
      box.appendChild(h('p', { 'class': 'muted' }, t('price.mui_count', { n: r.data.count })));
      var ul = h('ul', { 'class': 'plain pc-list' });
      r.data.members.forEach(function (m) { ul.appendChild(memberRow(m)); });
      box.appendChild(ul);
      var prev = h('button', { type: 'button', 'class': 'btn small' }, t('price.mui_prev'));
      var next = h('button', { type: 'button', 'class': 'btn small' }, t('price.mui_next'));
      if (state.offset <= 0) prev.disabled = true;
      if (state.offset + state.limit >= r.data.count) next.disabled = true;
      prev.addEventListener('click', function () { state.offset = Math.max(0, state.offset - state.limit); search(); });
      next.addEventListener('click', function () { state.offset += state.limit; search(); });
      box.appendChild(h('p', {}, [prev, next]));
    });
  }
  function memberRow(m) {
    var sid = nid('mt'), sel = tierSelect(sid, m.tier, false);
    var msg = h('p', { 'class': 'msg', role: 'status' });
    sel.addEventListener('change', function () { patch(m, { tier: sel.value }, msg); });
    var toggle = h('button', { type: 'button', 'class': 'btn small' }, m.active ? t('price.mui_deactivate') : t('price.mui_reactivate'));
    toggle.addEventListener('click', function () { patch(m, { active: !m.active }, msg, true); });
    var head = h('h3', {}, [m.card_number]);
    if (!m.active) head.appendChild(h('span', { 'class': 'badge bad' }, t('price.mui_inactive')));
    return h('li', { 'class': 'card' + (m.active ? '' : ' off') }, [head,
      h('div', { 'class': 'pc-member' }, [h('p', { 'class': 'pc-who' }, [m.name || '-', h('br'), m.email]),
        h('p', {}, t('price.mui_points', { n: m.points })), field(sid, t('price.mui_tier'), sel), h('p', {}, [toggle])]), msg]);
  }
  function patch(m, body, msg, redraw) {
    api('/api/members/' + encodeURIComponent(m.id), { method: 'PATCH', body: body }).then(function (r) {
      msg.className = 'msg' + (r.ok ? ' ok' : ' bad');
      msg.textContent = r.ok ? t('price.mui_saved') : KV.errMsg(r);
      if (r.ok && redraw) search();
    });
  }

  /* ---------------------------------------------------------------- the programme and its tiers */
  function ruleEditor(id, rule, label) {
    var mode = h('select', { id: id + '-m', 'class': 'rm' });
    [['', t('price.mui_rule_none')], ['percent', t('price.ui_mode_off')], ['price', t('price.ui_mode_price')]].forEach(function (o) { mode.appendChild(h('option', { value: o[0] }, o[1])); });
    mode.value = rule ? rule.mode : '';
    var val = h('input', { id: id + '-v', type: 'text', inputmode: 'decimal', 'class': 'rv', value: rule ? fromUnits(rule.value) : '' });
    function sync() { val.disabled = !mode.value; }
    mode.addEventListener('change', sync); sync();
    return [field(id + '-m', label, mode), field(id + '-v', t('price.ui_value'), val)];
  }
  function readRule(scope) {            /* null (no member price), {mode, value} or {bad: input} */
    var m = scope.querySelector('.rm'), v = scope.querySelector('.rv');
    if (!m.value) return null;
    var units = toUnits(v.value);
    return units === null ? { bad: v } : { mode: m.value, value: units };
  }
  function tierRow(tr, ul) {
    var li = h('li', {}), id = nid('tier');
    var key = h('input', { id: id + '-k', type: 'text', maxlength: '24', value: tr.key, 'class': 'tk' });
    var ro = h('input', { id: id + '-ro', type: 'text', maxlength: '40', value: tr.name_ro, 'class': 'tro' });
    var en = h('input', { id: id + '-en', type: 'text', maxlength: '40', value: tr.name_en, 'class': 'ten' });
    var pts = h('input', { id: id + '-p', type: 'text', inputmode: 'numeric', value: String(tr.min_points || 0), 'class': 'tp' });
    var spend = h('input', { id: id + '-s', type: 'text', inputmode: 'decimal', value: fromUnits(tr.min_spend_bani || 0), 'class': 'ts' });
    [field(id + '-k', t('price.ui_key'), key), field(id + '-ro', t('price.mui_tier_ro'), ro), field(id + '-en', t('price.mui_tier_en'), en)]
      .forEach(function (x) { li.appendChild(x); });
    var def = h('div', { 'class': 'tdef' }, ruleEditor(id + '-d', tr['default'], t('price.mui_default_rule')));
    li.appendChild(def);
    li.appendChild(field(id + '-p', t('price.mui_min_points'), pts));
    li.appendChild(field(id + '-s', t('price.mui_min_spend'), spend));
    /* per-category member prices (a category not listed takes the default rule) */
    var cats = h('ul', { 'class': 'plain tcats' });
    function catLine(key, rule) {
      var cid = nid('tc'), csel = h('select', { id: cid, 'class': 'ck' });
      state.cats.forEach(function (c) { csel.appendChild(h('option', { value: c.key }, c['label_' + lang] || c.label_ro)); });
      if (key && !state.cats.some(function (c) { return c.key === key; })) csel.appendChild(h('option', { value: key }, key));
      csel.value = key || (state.cats[0] ? state.cats[0].key : '');
      var line = h('li', { 'class': 'pc-member' }, [field(cid, t('price.mui_category'), csel)].concat(ruleEditor(cid + '-r', rule, t('price.mui_cat_rule'))));
      var rm = h('button', { type: 'button', 'class': 'btn small' }, t('price.ui_remove'));
      rm.addEventListener('click', function () { cats.removeChild(line); });
      line.appendChild(rm);
      cats.appendChild(line);
    }
    Object.keys(tr.categories || {}).forEach(function (k) { catLine(k, tr.categories[k]); });
    var addCat = h('button', { type: 'button', 'class': 'btn small' }, t('price.mui_add_cat_rule'));
    addCat.addEventListener('click', function () { if (!state.cats.length) { KV.toast(t('price.mui_no_cats'), 'bad'); return; } catLine('', null); });
    li.appendChild(h('div', { 'class': 'tcats-box' }, [h('p', { 'class': 'hint' }, t('price.mui_cat_hint')), cats, h('p', {}, [addCat])]));
    var up = h('button', { type: 'button', 'class': 'btn small', 'aria-label': t('price.mui_up_aria') }, t('price.mui_up'));
    var down = h('button', { type: 'button', 'class': 'btn small', 'aria-label': t('price.mui_down_aria') }, t('price.mui_down'));
    var rm = h('button', { type: 'button', 'class': 'btn small' }, t('price.ui_remove'));
    up.addEventListener('click', function () { if (li.previousSibling) ul.insertBefore(li, li.previousSibling); up.focus(); });
    down.addEventListener('click', function () { if (li.nextSibling) ul.insertBefore(li.nextSibling, li); down.focus(); });
    rm.addEventListener('click', function () { if (ul.children.length > 1) ul.removeChild(li); });
    li.appendChild(h('p', {}, [up, down, rm]));
    return li;
  }
  function drawTiers() {
    var p = $('panel-tiers'), prog = state.prog;
    p.textContent = '';
    var en = h('input', { type: 'checkbox', id: 'pg-enabled' }); en.checked = !!prog.enabled;
    var nro = h('input', { id: 'pg-ro', type: 'text', maxlength: '60', value: prog.name_ro });
    var nen = h('input', { id: 'pg-en', type: 'text', maxlength: '60', value: prog.name_en });
    var cap = h('input', { id: 'pg-cap', type: 'number', min: '1', max: '10', value: String(prog.max_member_tickets) });
    var ppr = h('input', { id: 'pg-ppr', type: 'number', min: '0', max: '100', value: String(prog.points_per_ron) });
    var pval = h('input', { id: 'pg-pval', type: 'text', inputmode: 'decimal', maxlength: '8', value: fromUnits(prog.points_value_bani || 0), 'aria-describedby': 'pg-pval-hint' });
    var up = h('select', { id: 'pg-up' });
    [['none', t('price.mui_up_none')], ['points', t('price.mui_up_points')], ['spend', t('price.mui_up_spend')]].forEach(function (o) { up.appendChild(h('option', { value: o[0] }, o[1])); });
    up.value = prog.upgrade_by;
    var ul = h('ul', { 'class': 'plain pc-rows' });
    prog.tiers.forEach(function (tr) { ul.appendChild(tierRow(tr, ul)); });
    var addTier = h('button', { type: 'button', 'class': 'btn small' }, t('price.mui_add_tier'));
    addTier.addEventListener('click', function () {
      if (ul.children.length >= 8) { KV.toast(t('price.ui_max_rows', { n: 8 }), 'bad'); return; }
      ul.appendChild(tierRow({ key: 'tier' + (ul.children.length + 1), name_ro: '', name_en: '', 'default': { mode: 'percent', value: 1000 }, categories: {}, min_points: 0, min_spend_bani: 0 }, ul));
    });
    var err = h('p', { 'class': 'error', role: 'alert' });
    var save = h('button', { type: 'submit', 'class': 'btn primary' }, t('price.ui_save'));
    var form = h('form', { 'class': 'pc-editor', novalidate: '' }, [
      h('fieldset', {}, [h('legend', {}, t('price.mui_prog_h')),
        h('div', { 'class': 'pc-check' }, [en, h('label', { 'for': 'pg-enabled' }, t('price.mui_enabled'))]),
        h('div', { 'class': 'pc-member' }, [field('pg-ro', t('price.mui_prog_ro'), nro), field('pg-en', t('price.mui_prog_en'), nen),
          field('pg-cap', t('price.mui_cap'), cap), field('pg-ppr', t('price.mui_ppr'), ppr), field('pg-pval', t('price.mui_pval'), pval),
          field('pg-up', t('price.mui_upgrade'), up)]),
        h('p', { 'class': 'hint', id: 'pg-pval-hint' }, t('price.mui_pval_hint')),
        h('p', { 'class': 'hint' }, t('price.mui_prog_hint'))]),
      h('fieldset', {}, [h('legend', {}, t('price.mui_tiers_h')), h('p', { 'class': 'hint' }, t('price.mui_tiers_hint')), ul, h('p', {}, [addTier])]),
      err, h('p', {}, [save])]);
    form.addEventListener('submit', function (ev) {
      ev.preventDefault(); err.textContent = '';
      var tiers = [], bad = null;
      Array.prototype.forEach.call(ul.children, function (li) {
        var d = readRule(li.querySelector('.tdef')), cats = {};
        if (d && d.bad) bad = bad || d.bad;
        li.querySelectorAll('.tcats > li').forEach(function (line) {
          var r = readRule(line);
          if (r && r.bad) bad = bad || r.bad;
          cats[line.querySelector('.ck').value] = r && !r.bad ? r : null;
        });
        var spend = toUnits(li.querySelector('.ts').value), pts = li.querySelector('.tp').value.trim();
        if (spend === null) bad = bad || li.querySelector('.ts');
        if (!/^\d{1,10}$/.test(pts)) bad = bad || li.querySelector('.tp');
        tiers.push({ key: li.querySelector('.tk').value.trim(), name_ro: li.querySelector('.tro').value, name_en: li.querySelector('.ten').value,
                     'default': d && !d.bad ? d : null, categories: cats, min_points: parseInt(pts, 10) || 0, min_spend_bani: spend || 0 });
      });
      var pv = toUnits(pval.value);
      if (pv === null || pv > 100000) bad = bad || pval;
      if (bad) { err.textContent = t('price.ui_fix_field'); bad.setAttribute('aria-invalid', 'true'); bad.focus(); return; }
      KV.busy(save, true);
      api('/api/members/program', { method: 'PUT', body: { enabled: en.checked, name_ro: nro.value, name_en: nen.value,
        max_member_tickets: parseInt(cap.value, 10), points_per_ron: parseInt(ppr.value, 10), points_value_bani: pv,
        upgrade_by: up.value, tiers: tiers } }).then(function (r) {
        KV.busy(save, false);
        if (!r.ok) { err.textContent = KV.errMsg(r); return; }
        state.prog = r.data; KV.toast(t('price.ui_saved'), 'ok'); drawTiers(); drawList();
      });
    });
    p.appendChild(form);
  }

  /* ---------------------------------------------------------------- import and export */
  function drawImport() {
    var p = $('panel-import');
    p.textContent = '';
    p.appendChild(h('h2', {}, t('price.mui_import_h')));
    p.appendChild(h('p', { 'class': 'hint' }, t('price.mui_import_hint')));
    var file = h('input', { type: 'file', id: 'imp-file', accept: '.csv,text/csv' });
    var area = h('textarea', { id: 'imp-csv', rows: '10', spellcheck: 'false' });
    area.value = 'card_number,email,name,tier\n';
    file.addEventListener('change', function () {
      var f = file.files && file.files[0];
      if (!f) return;
      if (f.size > 1024 * 1024) { KV.toast(t('price.mui_too_big'), 'bad'); return; }
      var rd = new FileReader();
      rd.onload = function () { area.value = String(rd.result || ''); };
      rd.readAsText(f);
    });
    var report = h('div', { id: 'imp-report', 'aria-live': 'polite' });
    function run(dry, btn) {
      KV.busy(btn, true); report.textContent = '';
      api('/api/members/import', { method: 'POST', body: { csv: area.value, dry_run: dry } }).then(function (r) {
        KV.busy(btn, false);
        var d = r.data || {};
        if (!d.errors) { report.appendChild(h('p', { 'class': 'error' }, KV.errMsg(r))); return; }
        report.appendChild(h('p', { 'class': 'msg ' + (d.ok ? 'ok' : 'bad') }, d.ok
          ? (dry ? t('price.mui_dry_ok', { add: d.would_add, upd: d.would_update }) : t('price.mui_done', { add: d.added, upd: d.updated }))
          : t('price.mui_errors', { n: d.errors.length })));
        if (d.errors.length) {
          var ol = h('ul', { 'class': 'pc-errors' });
          d.errors.slice(0, 200).forEach(function (e) { ol.appendChild(h('li', {}, t('price.mui_row_error', { line: e.line, message: e.message }))); });
          report.appendChild(ol);
        }
        if (d.ok && !dry) search();
      });
    }
    var check = h('button', { type: 'button', 'class': 'btn' }, t('price.mui_check'));
    var go = h('button', { type: 'button', 'class': 'btn primary' }, t('price.mui_import'));
    check.addEventListener('click', function () { run(true, check); });
    go.addEventListener('click', function () { run(false, go); });
    p.appendChild(field('imp-file', t('price.mui_file'), file));
    p.appendChild(field('imp-csv', t('price.mui_csv'), area));
    p.appendChild(h('p', {}, [check, go]));
    p.appendChild(report);
    p.appendChild(h('h2', {}, t('price.mui_export_h')));
    p.appendChild(h('p', { 'class': 'hint' }, t('price.mui_export_hint')));
    var exp = h('button', { type: 'button', 'class': 'btn' }, t('price.mui_export'));
    exp.addEventListener('click', function () {
      KV.busy(exp, true);
      fetch('/api/members/export.csv', { headers: { 'X-Venue-Key': KV.store.get(KV.KEY) || '' }, credentials: 'same-origin' }).then(function (res) {
        if (!res.ok) throw new Error(String(res.status));
        var name = (/filename="([A-Za-z0-9._-]+)"/.exec(res.headers.get('Content-Disposition') || '') || [])[1] || 'members.csv';
        return res.blob().then(function (blob) {
          var url = URL.createObjectURL(blob), a = h('a', { href: url, download: name });
          document.body.appendChild(a); a.click(); document.body.removeChild(a);
          setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
        });
      }).catch(function () { KV.toast(t('js.err_generic'), 'bad'); }).then(function () { KV.busy(exp, false); });
    });
    p.appendChild(h('p', {}, [exp]));
  }

  $('f-login').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var k = $('key').value.trim();
    if (!k) { $('key-msg').textContent = t('js.v_key'); $('key').setAttribute('aria-invalid', 'true'); return; }
    KV.store.set(KV.KEY, k); $('key').value = ''; $('key-msg').textContent = '';
    load();
  });
  $('logout').addEventListener('click', function () { KV.store.del(KV.KEY); showLogin(''); });
  load();
})();
