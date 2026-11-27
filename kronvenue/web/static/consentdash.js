/* Dashboard: the venue's news subscribers (ext_consent). dashboard.js calls KV.consentDash.mount(totals) after each render;
   this adds one card under the totals: how many people agreed (email, SMS), the CSV export, the email double opt-in switch
   and the address of the venue's privacy notice. No campaign is sent from here (no email or SMS provider yet).
   Contacts are never shown on the page: the export goes straight to a file. Text only: nothing from the server is markup. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, h = KV.h;

  function download(channel, btn) {
    KV.busy(btn, true);
    fetch('/api/venues/me/audience.csv?channel=' + encodeURIComponent(channel), {
      headers: { 'X-Venue-Key': KV.store.get(KV.KEY) || '' }, credentials: 'same-origin'
    }).then(function (res) {
      if (!res.ok) throw new Error('export ' + res.status);
      var name = (/filename="([A-Za-z0-9._-]+)"/.exec(res.headers.get('Content-Disposition') || '') || [])[1] || 'subscribers.csv';
      return res.blob().then(function (blob) {
        var url = URL.createObjectURL(blob), a = h('a', { href: url, download: name });
        document.body.appendChild(a); a.click(); a.parentNode.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
      });
    }).catch(function () { KV.toast(t('consent.dash_export_fail'), 'bad'); })
      .then(function () { KV.busy(btn, false); });
  }

  function field(id, labelKey, hintKey, input) {
    return h('div', { 'class': 'field' }, [
      h('label', { 'for': id }, t(labelKey)), input,
      h('p', { 'class': 'hint', id: id + '-hint' }, t(hintKey)),
      h('p', { 'class': 'msg', id: id + '-msg', role: 'status' })
    ]);
  }

  function render(box, d) {
    var c = d.counts, s = d.settings;
    box.appendChild(h('p', {}, [h('strong', {}, t('consent.dash_counts', { email: c.email, sms: c.sms }))]));
    if (c.email_pending) box.appendChild(h('p', { 'class': 'muted' }, t('consent.dash_pending', { n: c.email_pending })));
    box.appendChild(h('p', {}, t('consent.dash_coming')));
    var be = h('button', { type: 'button', 'class': 'btn' }, t('consent.dash_export_email'));
    var bs = h('button', { type: 'button', 'class': 'btn' }, t('consent.dash_export_sms'));
    be.addEventListener('click', function () { download('email', be); });
    bs.addEventListener('click', function () { download('sms', bs); });
    box.appendChild(h('div', { 'class': 'actions' }, [be, bs]));
    box.appendChild(h('p', { 'class': 'muted' }, t('consent.dash_unsub')));
    box.appendChild(h('p', { 'class': 'muted' }, t('consent.dash_sms_note')));

    var doi = h('input', { id: 'mk-doi', type: 'checkbox', 'aria-describedby': 'mk-doi-hint' });
    doi.checked = !!s.email_double_opt_in;
    var url = h('input', { id: 'mk-privacy', type: 'url', inputmode: 'url', maxlength: '300', autocomplete: 'off',
                           placeholder: 'https://', 'aria-describedby': 'mk-privacy-hint mk-privacy-msg' });
    url.value = s.privacy_url || '';
    var save = h('button', { type: 'submit', 'class': 'btn primary' }, t('consent.dash_save'));
    var form = h('form', { novalidate: 'novalidate' }, [
      h('div', { 'class': 'field check' }, [doi, h('label', { 'for': 'mk-doi' }, t('consent.dash_doi')),
        h('p', { 'class': 'hint', id: 'mk-doi-hint' }, t('consent.dash_doi_hint'))]),
      field('mk-privacy', 'consent.dash_privacy_l', 'consent.dash_privacy_hint', url),
      h('p', { 'class': 'actions' }, [save, h('a', { 'class': 'btn', href: d.privacy_page, target: '_blank', rel: 'noopener' },
        t('consent.dash_privacy_view'))])
    ]);
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var msg = document.getElementById('mk-privacy-msg');
      msg.textContent = ''; msg.className = 'msg'; url.setAttribute('aria-invalid', 'false');
      KV.busy(save, true);
      KV.api('/api/venues/me/marketing', { method: 'PUT', auth: true,
        body: { email_double_opt_in: doi.checked, privacy_url: url.value.trim() || null } }).then(function (r) {
        KV.busy(save, false);
        if (!r.ok) {
          msg.textContent = KV.errMsg(r); msg.className = 'msg bad';
          if (r.data && r.data.field === 'privacy_url') { url.setAttribute('aria-invalid', 'true'); url.focus(); }
          return;
        }
        KV.toast(t('consent.dash_saved'), 'ok');
      });
    });
    box.appendChild(form);
  }

  function mount(totals) {
    var old = document.getElementById('consent-dash');
    if (old) old.parentNode.removeChild(old);
    var box = h('section', { 'class': 'card', id: 'consent-dash', 'aria-labelledby': 'consent-dash-h' },
                [h('h2', { id: 'consent-dash-h' }, t('consent.dash_h'))]);
    totals.parentNode.insertBefore(box, totals.nextSibling);
    KV.api('/api/venues/me/marketing', { auth: true }).then(function (r) {
      if (!r.ok || !r.data || !r.data.counts) { if (box.parentNode) box.parentNode.removeChild(box); return; }
      render(box, r.data);
    });
  }

  KV.consentDash = { mount: mount };
})();
