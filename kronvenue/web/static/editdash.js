/* Dashboard: "Edit" under every draft and every published event that has not started (kronvenue/ext_eventedit.py).
   Title, date and time (Romanian time), number of tickets, price (locked once tickets are sold or held) and the phone
   setting. A new date for an event with tickets sold asks first, inside the page: the buyers get an e-mail.
   dashboard.js calls KV.editDash.mount(row, event). Text only (h()). */
(function () {
  'use strict';
  var KV = window.KV;
  if (!KV) return;
  var t = KV.t, h = KV.h;

  /* an ISO time -> 'YYYY-MM-DDTHH:MM' in Romanian time, for <input type="datetime-local"> */
  function bucharest(iso) {
    var parts = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Europe/Bucharest', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
      hourCycle: 'h23'
    }).formatToParts(new Date(iso));
    var p = {};
    parts.forEach(function (x) { p[x.type] = x.value; });
    return p.year + '-' + p.month + '-' + p.day + 'T' + p.hour + ':' + p.minute;
  }

  function priceText(bani) {
    var s = (bani / 100).toFixed(2);
    return KV.lang === 'ro' ? s.replace('.', ',') : s;
  }

  function parsePrice(s) {
    s = String(s).trim().replace(/\s/g, '').replace(',', '.');
    if (!/^\d{1,7}(\.\d{1,2})?$/.test(s)) return null;
    return Math.round(parseFloat(s) * 100);
  }

  /* "un cumpărător", "3 cumpărători", "20 de cumpărători" (Romanian puts "de" from 20 on, except after 01-19) */
  function notifiedText(n) {
    if (!n) return t('evedit.saved');
    if (n === 1) return t('evedit.saved_notified_1');
    var r = n % 100;
    return t(r === 0 || r >= 20 ? 'evedit.saved_notified_de' : 'evedit.saved_notified', { n: n });
  }

  function field(id, label, input, hint) {
    var kids = [h('label', { 'for': id }, label), input];
    if (hint) kids.push(h('p', { 'class': 'hint' }, hint));
    return h('div', { 'class': 'field' }, kids);
  }

  function mount(li, e) {
    if (e.status !== 'draft' && e.status !== 'published') return;
    if (e.status === 'published' && new Date(e.starts_at) <= new Date()) return;
    var id = 'ed-' + e.id;
    var sold = e.sold || 0;
    var priceLocked = e.status === 'published' && sold > 0;
    var orig = { title: e.title, when: bucharest(e.starts_at), capacity: e.capacity, price: e.price_bani,
                 phone: !!e.require_phone };

    var title = h('input', { id: id + '-title', type: 'text', maxlength: '200', required: '' });
    var when = h('input', { id: id + '-when', type: 'datetime-local', required: '' });
    var cap = h('input', { id: id + '-cap', type: 'number', inputmode: 'numeric', min: String(Math.max(1, sold)), max: '5000' });
    var price = h('input', { id: id + '-price', type: 'text', inputmode: 'decimal', maxlength: '12' });
    var phone = h('input', { id: id + '-phone', type: 'checkbox' });
    var msg = h('p', { 'class': 'msg', id: id + '-msg', role: 'status' });
    var save = h('button', { 'class': 'btn primary', type: 'button' }, t('evedit.save'));
    var close = h('button', { 'class': 'btn', type: 'button' }, t('evedit.cancel'));
    var askYes = h('button', { 'class': 'btn primary', type: 'button' }, t('evedit.moved_yes'));
    var askNo = h('button', { 'class': 'btn', type: 'button' }, t('evedit.cancel'));
    var ask = h('div', { 'class': 'card note', hidden: '', role: 'group' }, [
      h('p', {}, t('evedit.moved_ask')), h('p', { 'class': 'actions' }, [askYes, askNo])
    ]);
    if (priceLocked) price.disabled = true;
    var panel = h('section', { 'class': 'ed-panel', id: id, hidden: '', 'aria-labelledby': id + '-h' }, [
      h('h4', { id: id + '-h' }, t('evedit.h')),
      field(id + '-title', t('evedit.title'), title),
      field(id + '-when', t('evedit.when'), when),
      h('div', { 'class': 'ed-row' }, [
        field(id + '-cap', t('evedit.capacity'), cap),
        field(id + '-price', t('evedit.price'), price, priceLocked ? t('evedit.price_locked') : null)
      ]),
      h('div', { 'class': 'field check' }, [phone, h('label', { 'for': id + '-phone' }, t('evedit.phone'))]),
      msg, ask,
      h('p', { 'class': 'actions' }, [save, close])
    ]);
    [title, when, cap, price].forEach(function (el) { el.setAttribute('aria-describedby', msg.id); });

    function fill() {
      title.value = orig.title;
      when.value = orig.when;
      cap.value = String(orig.capacity);
      price.value = priceText(orig.price);
      phone.checked = orig.phone;
      msg.textContent = '';
      msg.className = 'msg';
      ask.hidden = true;
    }

    function say(text, kind) {
      msg.textContent = text || '';
      msg.className = 'msg' + (kind ? ' ' + kind : '');
    }

    function changes() {
      var out = {};
      if (title.value.trim() !== orig.title) out.title = title.value.trim();
      if (when.value && when.value !== orig.when) out.starts_at = when.value + ':00';   /* no offset: Romanian time */
      if (Number(cap.value) !== orig.capacity) out.capacity = Number(cap.value);
      if (!priceLocked) {
        var p = parsePrice(price.value);
        if (p === null) return { error: t('evedit.e_price_format'), focus: price };
        if (p !== orig.price) out.price_bani = p;
      }
      if (phone.checked !== orig.phone) out.require_phone = phone.checked;
      return out;
    }

    function send(body, btn) {
      KV.busy(btn, true);
      KV.api('/api/events/' + encodeURIComponent(e.id), { method: 'PATCH', auth: true, body: body }).then(function (r) {
        KV.busy(btn, false);
        if (!r.ok) { ask.hidden = true; say(KV.errMsg(r), 'bad'); return; }
        KV.toast(notifiedText(r.data.notified), 'ok');
        if (KV.dashReload) KV.dashReload();
      });
    }

    save.addEventListener('click', function () {
      say('');
      var body = changes();
      if (body.error) { say(body.error, 'bad'); body.focus.focus(); return; }
      if (!Object.keys(body).length) { say(t('evedit.none')); return; }
      if (body.starts_at && e.status === 'published' && sold > 0) {      /* the buyers will be told: ask first */
        ask.hidden = false;
        askYes.focus();
        askYes.onclick = function () { send(body, askYes); };
        return;
      }
      send(body, save);
    });
    askNo.addEventListener('click', function () { ask.hidden = true; save.focus(); });

    var btn = h('button', { 'class': 'btn', type: 'button', 'aria-expanded': 'false', 'aria-controls': id }, t('evedit.btn'));
    btn.addEventListener('click', function () {
      var open = btn.getAttribute('aria-expanded') !== 'true';
      btn.setAttribute('aria-expanded', String(open));
      panel.hidden = !open;
      if (open) { fill(); title.focus(); }
    });
    close.addEventListener('click', function () {
      btn.setAttribute('aria-expanded', 'false');
      panel.hidden = true;
      btn.focus();
    });
    var actions = li.querySelector('.actions');
    if (actions) {
      actions.insertBefore(btn, actions.firstChild);
      li.insertBefore(panel, actions.nextSibling);
    } else {
      li.appendChild(btn);
      li.appendChild(panel);
    }
  }

  KV.editDash = { mount: mount };
})();
