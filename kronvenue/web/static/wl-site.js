/* Site settings page /site (kronvenue/ext_sites.py settings_markup): identity, look, logo, domain and plan of a venue.
   The API key stays in sessionStorage (KV.store), like the dashboard. Every text comes from KV.t('wl.*') or the server's
   own localized messages; values go in as text, never HTML. The colours under test reach the preview through the CSSOM
   (element.style.setProperty), which the CSP allows (there are no style attributes). Branding needs the Brand plan: locked
   controls stay visible with an "Available with the Brand plan" note; trying colours in the preview is always allowed. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, $ = KV.$, h = KV.h;
  var root = $('wl');
  if (!root) return;
  function num(name, fallback) { var n = Number(root.getAttribute(name)); return isFinite(n) && n > 0 ? n : fallback; }
  var LIM = {
    min: num('data-logo-min', 64), maxBytes: num('data-logo-max-bytes', 1048576),
    ratioMin: num('data-logo-ratio-min', 0.5), ratioMax: num('data-logo-ratio-max', 8), wide: num('data-logo-wide', 1.6),
    boxW: 960, boxH: 480   /* the browser shrinks a logo into this box before sending (headers show it 40 px high) */
  };
  var HEX = /^#[0-9a-f]{6}$/;
  var SLUG = /^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$/;
  var DEFAULTS = { background: '#1e252b', accent: '#00f5ad' };
  var S = { plan: null, site: null, logo: null, preview: null, venueName: '' };

  /* ------------------------------------------------------------------ helpers */
  function v(id) { return $(id).value.trim(); }
  function fieldMsg(id, text, kind) {
    var el = $(id + '-msg'), input = $(id);
    kind = kind || 'bad';
    if (el) { el.textContent = text || ''; el.className = 'msg' + (text ? ' ' + kind : ''); }
    if (input) {
      if (text && kind === 'bad') input.setAttribute('aria-invalid', 'true'); else input.removeAttribute('aria-invalid');
    }
  }
  function say(id, text, kind) { var el = $(id); el.textContent = text || ''; el.className = 'msg' + (text && kind ? ' ' + kind : ''); }
  function normHex(val) {
    val = String(val || '').trim().toLowerCase();
    if (val && val.charAt(0) !== '#') val = '#' + val;
    return val;
  }
  function isLocked(btn) { return btn.getAttribute('aria-disabled') === 'true'; }
  function setLocked(btn, on) { if (on) btn.setAttribute('aria-disabled', 'true'); else btn.removeAttribute('aria-disabled'); }
  function fmtDate(iso) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso || '');
    if (!m) return iso || '';
    try {
      return new Date(Date.UTC(+m[1], +m[2] - 1, +m[3])).toLocaleDateString(KV.lang === 'ro' ? 'ro-RO' : 'en-GB',
        { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' });
    } catch (e) { return iso; }
  }
  function each(sel, fn) { [].forEach.call(document.querySelectorAll(sel), fn); }

  /* ------------------------------------------------------------------ sign in and load */
  function showLogin(msg) {
    root.hidden = true;
    $('wl-loading').hidden = true;
    $('login').hidden = false;
    $('login-err').textContent = msg || '';
  }
  function call(path, opts) {
    return KV.api(path, Object.assign({ auth: true }, opts || {})).then(function (r) {
      if (r.status === 401) { KV.store.del(KV.KEY); showLogin(t('js.key_bad')); }
      return r;
    });
  }
  function load() {
    $('wl-err').textContent = '';
    if (!KV.store.get(KV.KEY)) { showLogin(''); return; }
    $('login').hidden = true;
    $('wl-loading').hidden = false;
    Promise.all([call('/api/venues/me/site/plan'), call('/api/venues/me/site'), call('/api/venues/me')]).then(function (rs) {
      var p = rs[0], s = rs[1], me = rs[2];
      $('wl-loading').hidden = true;
      if (p.status === 401 || s.status === 401) return;
      if (!p.ok) { $('wl-err').textContent = KV.errMsg(p); return; }
      if (!s.ok && s.status !== 404) { $('wl-err').textContent = KV.errMsg(s); return; }
      S.plan = p.data;
      S.venueName = (me.ok && me.data && me.data.name) || '';
      setSite(s.ok ? s.data : null);
      root.hidden = false;
      renderAll(true);
    });
  }
  function setSite(site) {
    S.site = site;
    S.logo = site ? site.logo : null;
    if (site && site.plan) S.plan = site.plan;
  }
  function reloadSite() {
    return call('/api/venues/me/site').then(function (r) {
      if (r.ok) { setSite(r.data); renderAll(false); }
      else if (r.status === 404) { setSite(null); renderAll(false); }
    });
  }
  function renderAll(resetLook) {
    renderPlan();
    renderIdentity();
    if (resetLook) renderLook();
    renderLogo();
    renderDomain();
    applyLocks();
  }

  /* ------------------------------------------------------------------ plan and locks */
  function renderPlan() {
    var p = S.plan;
    $('wl-plan-now').textContent = p.active ? t('wl.plan_now_brand', { date: fmtDate(p.brand_until) })
      : p.expired ? t('wl.plan_now_expired', { date: fmtDate(p.brand_until) }) : t('wl.plan_now_basic');
    $('wl-vid').textContent = p.venue_id || '';
    var basic = $('wl-plan-basic'), brand = $('wl-plan-brand');
    basic.classList.toggle('is-current', !p.active);
    brand.classList.toggle('is-current', !!p.active);
    basic.querySelector('.badge').hidden = !!p.active;
    brand.querySelector('.badge').hidden = !p.active;
  }
  function applyLocks() {
    var hasSite = !!S.site, active = !!(S.plan && S.plan.active);
    ['wl-look', 'wl-logo', 'wl-domain'].forEach(function (id) {
      $(id + '-lock').hidden = active;
      $(id + '-need').hidden = hasSite;
    });
    $('wl-look-try').hidden = active;
    setLocked($('wl-look-save'), !active || !hasSite);
    setLocked($('wl-dom-req'), !active || !hasSite);
    $('wl-hide').disabled = !active || !hasSite;
    $('wl-logo-file').disabled = !active || !hasSite;
    $('wl-domain-name').disabled = !active || !hasSite;
    $('wl-dom-verify').disabled = !active;
    /* the controls name the reason they are locked */
    [['wl-hide', 'wl-look-lock'], ['wl-logo-file', 'wl-logo-lock'], ['wl-domain-name', 'wl-domain-lock']].forEach(function (pair) {
      var el = $(pair[0]), base = (el.getAttribute('aria-describedby') || '').replace(pair[1], '').trim();
      el.setAttribute('aria-describedby', active ? base : (base + ' ' + pair[1]).trim());
    });
  }
  function lockedNotice(errId) { $(errId).textContent = t('wl.locked'); }

  /* ------------------------------------------------------------------ identity */
  var FIELDS = { slug: 'wl-slug', display_name: 'wl-name', tagline_ro: 'wl-tagline-ro', tagline_en: 'wl-tagline-en',
                 about_ro: 'wl-about-ro', about_en: 'wl-about-en', email: 'wl-email', phone: 'wl-phone',
                 instagram_url: 'wl-instagram', facebook_url: 'wl-facebook' };
  function renderIdentity() {
    var s = S.site;
    $('wl-identity-first').hidden = !!s;
    var val = s ? { slug: s.slug, display_name: s.display_name, tagline_ro: s.tagline.ro, tagline_en: s.tagline.en,
                    about_ro: s.about.ro, about_en: s.about.en, email: s.contact.email, phone: s.contact.phone,
                    instagram_url: s.contact.instagram_url, facebook_url: s.contact.facebook_url }
                : { display_name: S.venueName };
    Object.keys(FIELDS).forEach(function (k) { $(FIELDS[k]).value = val[k] || ''; fieldMsg(FIELDS[k], ''); });
    var view = $('wl-view');
    view.hidden = !s;
    if (s) view.href = s.domain_live && s.domain_url ? s.domain_url : '/v/' + encodeURIComponent(s.slug);
    paintNames();
  }
  $('f-identity').addEventListener('submit', function (e) {
    e.preventDefault();
    $('err-identity').textContent = '';
    var slug = v('wl-slug').toLowerCase(), first = null;
    $('wl-slug').value = slug;
    if (!slug || !SLUG.test(slug)) { fieldMsg('wl-slug', t(slug ? 'wl.v_slug' : 'wl.v_required')); first = 'wl-slug'; }
    else fieldMsg('wl-slug', '');
    if (!v('wl-name')) { fieldMsg('wl-name', t('wl.v_required')); first = first || 'wl-name'; }
    else fieldMsg('wl-name', '');
    if (first) { $(first).focus(); return; }
    var body = {
      slug: slug, display_name: v('wl-name'),
      tagline: { ro: v('wl-tagline-ro') || null, en: v('wl-tagline-en') || null },
      about: { ro: v('wl-about-ro') || null, en: v('wl-about-en') || null },
      contact: { email: v('wl-email') || null, phone: v('wl-phone') || null,
                 instagram_url: v('wl-instagram') || null, facebook_url: v('wl-facebook') || null }
    };
    var btn = $('wl-identity-save'), created = !S.site;
    KV.busy(btn, true);
    call('/api/venues/me/site', { method: 'PUT', body: body }).then(function (r) {
      KV.busy(btn, false);
      if (!r.ok) { if (r.status !== 401) $('err-identity').textContent = KV.errMsg(r); return; }
      setSite(r.data);
      renderAll(created);
      KV.toast(t(created ? 'wl.identity_created' : 'wl.identity_saved'), 'ok');
    });
  });
  $('wl-name').addEventListener('input', paintNames);

  /* ------------------------------------------------------------------ look: palettes, pickers, contrast, preview */
  var bgPick = $('wl-background-pick'), bgHex = $('wl-background-hex');
  var acPick = $('wl-accent-pick'), acHex = $('wl-accent-hex');
  var radios = [].slice.call(document.querySelectorAll('input[name="wl-palette"]'));
  radios.forEach(function (r) {
    var sw = r.parentNode.querySelector('.wl-sw');
    if (r.value !== 'custom' && sw) {
      sw.style.setProperty('--sw-bg', r.getAttribute('data-background'));
      sw.style.setProperty('--sw-ac', r.getAttribute('data-accent'));
    }
    r.addEventListener('change', function () {
      if (r.checked && r.value !== 'custom') setColours(r.getAttribute('data-background'), r.getAttribute('data-accent'));
    });
  });
  function colours() { return { background: normHex(bgHex.value), accent: normHex(acHex.value) }; }
  function setColours(bg, ac) {
    bgHex.value = bg; bgPick.value = bg; acHex.value = ac; acPick.value = ac;
    fieldMsg('wl-background-hex', '');
    fieldMsg('wl-accent-hex', '');
    syncPalette();
    schedulePreview();
  }
  function syncPalette() {
    var c = colours(), hit = null;
    radios.forEach(function (r) {
      if (r.value !== 'custom' && r.getAttribute('data-background') === c.background && r.getAttribute('data-accent') === c.accent) hit = r;
    });
    (hit || radios[radios.length - 1]).checked = true;
  }
  function wirePair(pick, hex) {
    pick.addEventListener('input', function () {
      hex.value = pick.value.toLowerCase();
      fieldMsg(hex.id, '');
      syncPalette();
      schedulePreview();
    });
    hex.addEventListener('input', function () {
      var val = normHex(hex.value);
      if (HEX.test(val)) { pick.value = val; fieldMsg(hex.id, ''); syncPalette(); schedulePreview(); }
    });
    hex.addEventListener('blur', function () {
      var val = normHex(hex.value);
      if (HEX.test(val)) { hex.value = val; fieldMsg(hex.id, ''); } else fieldMsg(hex.id, t('wl.v_hex'));
    });
  }
  wirePair(bgPick, bgHex);
  wirePair(acPick, acHex);

  function renderLook() {
    var s = S.site;
    setColours(s ? s.background : DEFAULTS.background, s ? s.accent : DEFAULTS.accent);
    $('wl-hide').checked = !!(s && s.hide_kronvenue_branding);
    paintFoot();
  }

  var timer = null, seq = 0;
  function schedulePreview() { clearTimeout(timer); timer = setTimeout(preview, 150); }
  function preview() {
    var c = colours();
    if (!HEX.test(c.background) || !HEX.test(c.accent)) return;
    var mine = ++seq;
    call('/api/venues/me/site/theme-preview', { method: 'POST', body: c }).then(function (r) {
      if (mine !== seq) return;            /* a newer colour is already on its way */
      if (!r.ok) { if (r.status !== 401) $('err-look').textContent = KV.errMsg(r); return; }
      $('err-look').textContent = '';
      S.preview = r.data;
      paint();
    });
  }
  function setVars(el, vars) { Object.keys(vars || {}).forEach(function (k) { el.style.setProperty(k, vars[k]); }); }
  function paint() {
    var d = S.preview;
    if (!d) return;
    each('.wl-pane', function (pane) { setVars(pane, d.vars[pane.getAttribute('data-mode')]); });
    renderChecks(d.checks || []);
    paintNames();
    paintTiles();
  }
  function renderChecks(list) {
    var ul = $('wl-checks'), adjusted = 0, bad = false;
    ul.textContent = '';
    list.forEach(function (c) {
      if (c.adjusted) adjusted++;
      if (!c.ok) bad = true;
      var chip = h('span', { 'class': 'wl-chip', 'aria-hidden': 'true' });
      chip.style.setProperty('--chip', c.colour);
      var head = h('p', {}, [h('strong', {}, c.label + ': '), h('span', { 'class': 'wl-ratio' }, c.ratio_text)]);
      if (c.adjusted) head.appendChild(h('span', { 'class': 'badge' }, t('wl.c_adjusted')));
      ul.appendChild(h('li', { 'class': c.ok ? 'ok' : 'bad' }, [head, h('p', { 'class': 'wl-note' }, [chip, c.note])]));
    });
    if (!bad) say('wl-checks-sum', adjusted ? t('wl.checks_adjusted', { n: adjusted }) : t('wl.checks_ok'), 'ok');
  }
  function currentName() { return v('wl-name') || (S.site && S.site.display_name) || S.venueName || ''; }
  function paintNames() {
    var name = currentName(), logo = S.logo, wide = !!(logo && logo.width / logo.height >= LIM.wide);
    each('.wl-pane', function (pane) {
      var img = pane.querySelector('.wl-pv-logo'), nm = pane.querySelector('.wl-pv-name');
      if (logo) { img.src = logo.url; img.hidden = false; } else { img.hidden = true; img.removeAttribute('src'); }
      nm.textContent = name;
      nm.hidden = wide;
      pane.querySelector('.wl-pv-place').textContent = name;
      pane.querySelector('.wl-pv-fname').textContent = name;
    });
  }
  function paintFoot() { each('.wl-pv-foot', function (f) { f.classList.toggle('is-off', $('wl-hide').checked); }); }
  $('wl-hide').addEventListener('change', paintFoot);

  $('f-look').addEventListener('submit', function (e) {
    e.preventDefault();
    var btn = $('wl-look-save');
    $('err-look').textContent = '';
    if (isLocked(btn)) { lockedNotice('err-look'); return; }
    var c = colours();
    if (!HEX.test(c.background)) { fieldMsg('wl-background-hex', t('wl.v_hex')); bgHex.focus(); return; }
    if (!HEX.test(c.accent)) { fieldMsg('wl-accent-hex', t('wl.v_hex')); acHex.focus(); return; }
    KV.busy(btn, true);
    call('/api/venues/me/site', { method: 'PUT', body: { background: c.background, accent: c.accent,
                                                          hide_kronvenue_branding: $('wl-hide').checked } })
      .then(function (r) {
        KV.busy(btn, false);
        if (!r.ok) { if (r.status !== 401) $('err-look').textContent = KV.errMsg(r); applyLocks(); return; }
        setSite(r.data);
        renderAll(false);
        KV.toast(t('wl.look_saved'), 'ok');
      });
  });

  /* ------------------------------------------------------------------ logo */
  function paintTiles() {
    var d = S.preview;
    if (!d) return;
    var set = { light: [d.vars.light['--card'], d.vars.light['--fg']], dark: [d.vars.dark['--card'], d.vars.dark['--fg']],
                brand: [d.vars.light['--ink-bg'], d.vars.light['--ink-fg']] };
    each('.wl-tile', function (f) {
      var c = set[f.getAttribute('data-tile')];
      if (c) { f.style.setProperty('--tile', c[0]); f.style.setProperty('--tile-fg', c[1]); }
    });
  }
  function renderLogo() {
    var logo = S.logo, has = !!logo;
    $('wl-logo-none').hidden = has;
    $('wl-logo-tiles').hidden = !has;
    $('wl-logo-del').hidden = !has;
    $('wl-logo-dims').textContent = has ? t('wl.logo_dims', { w: logo.width, h: logo.height }) : '';
    each('#wl-logo-tiles img', function (img, i) {
      if (has) {
        img.src = logo.url;
        img.hidden = false;
        img.alt = i === 0 ? t('wl.logo_alt', { name: currentName() }) : '';
      } else { img.hidden = true; img.removeAttribute('src'); }
    });
    paintNames();
    paintTiles();
  }
  function decode(file) {
    if (window.createImageBitmap) {
      var first;
      try { first = createImageBitmap(file, { imageOrientation: 'from-image' }); } catch (e) { first = createImageBitmap(file); }
      return first.catch(function () { return createImageBitmap(file); }).then(function (bmp) {
        return { src: bmp, w: bmp.width, h: bmp.height, done: function () { if (bmp.close) bmp.close(); } };
      });
    }
    return new Promise(function (resolve, reject) {   /* older browsers: a data: URL (the page allows img-src data:, not blob:) */
      var fr = new FileReader();
      fr.onerror = reject;
      fr.onload = function () {
        var img = new Image();
        img.onerror = reject;
        img.onload = function () { resolve({ src: img, w: img.naturalWidth, h: img.naturalHeight, done: function () {} }); };
        img.src = fr.result;
      };
      fr.readAsDataURL(file);
    });
  }
  function toBlob(canvas, type, quality) {
    return new Promise(function (resolve) { canvas.toBlob(resolve, type, quality); });
  }
  /* -> a PNG (keeps transparency, and Wallet passes need PNG); WebP or JPEG only when the PNG is too big */
  function shrink(file) {
    return decode(file).then(function (pic) {
      var ratio = pic.w / pic.h;
      if (!(ratio >= LIM.ratioMin && ratio <= LIM.ratioMax)) { pic.done(); return Promise.reject({ ratio: true }); }
      var scale = Math.min(1, LIM.boxW / pic.w, LIM.boxH / pic.h);
      var w = Math.max(1, Math.round(pic.w * scale)), hh = Math.max(1, Math.round(pic.h * scale));
      if (Math.min(w, hh) < LIM.min) { pic.done(); return Promise.reject({ small: true }); }
      var canvas = document.createElement('canvas');
      canvas.width = w;
      canvas.height = hh;
      var ctx = canvas.getContext('2d');
      ctx.imageSmoothingQuality = 'high';
      ctx.drawImage(pic.src, 0, 0, w, hh);
      pic.done();
      return toBlob(canvas, 'image/png').then(function (png) {
        if (png && png.size <= LIM.maxBytes) return png;
        return toBlob(canvas, 'image/webp', 0.92).then(function (webp) {
          if (webp && webp.type === 'image/webp' && webp.size <= LIM.maxBytes) return webp;
          var flat = document.createElement('canvas');   /* JPEG has no transparency: white underneath */
          flat.width = w;
          flat.height = hh;
          var fx = flat.getContext('2d');
          fx.fillStyle = '#fff';
          fx.fillRect(0, 0, w, hh);
          fx.drawImage(canvas, 0, 0);
          return toBlob(flat, 'image/jpeg', 0.88);
        });
      }).then(function (blob) { return blob || Promise.reject({ read: true }); });
    });
  }
  function send(blob, onProgress) {
    return new Promise(function (resolve) {
      var x = new XMLHttpRequest();
      x.open('POST', '/api/venues/me/site/logo');
      x.setRequestHeader('X-Venue-Key', KV.store.get(KV.KEY) || '');
      x.setRequestHeader('Content-Type', blob.type);
      x.setRequestHeader('Accept', 'application/json');
      x.upload.onprogress = function (e) { if (e.lengthComputable) onProgress(e.loaded / e.total); };
      x.onload = function () {
        var data = null;
        try { data = JSON.parse(x.responseText); } catch (e) { /* not JSON */ }
        resolve({ ok: x.status >= 200 && x.status < 300, status: x.status, data: data });
      };
      x.onerror = function () { resolve({ ok: false, status: 0, data: { message: t('js.err_network') } }); };
      x.send(blob);
    });
  }
  $('wl-logo-file').addEventListener('change', function () {
    var input = $('wl-logo-file'), file = input.files && input.files[0], bar = $('wl-logo-progress');
    if (!file) return;
    input.disabled = true;
    say('wl-logo-msg', t('wl.logo_preparing'));
    shrink(file).then(function (blob) {
      say('wl-logo-msg', t('wl.logo_sending'));
      bar.hidden = false;
      bar.value = 0;
      bar.setAttribute('aria-label', t('wl.logo_progress'));
      return send(blob, function (f) { bar.value = Math.round(f * 100); }).then(function (r) {
        bar.hidden = true;
        if (r.status === 401) { KV.store.del(KV.KEY); showLogin(t('js.key_bad')); return; }
        if (!r.ok) { say('wl-logo-msg', (r.data && r.data.message) || t('js.err_generic'), 'bad'); return; }
        S.logo = r.data.logo;
        renderLogo();
        say('wl-logo-msg', t('wl.logo_saved'), 'ok');
      });
    }, function (why) {
      say('wl-logo-msg', why && why.small ? t('wl.logo_err_small', { min: LIM.min })
        : why && why.ratio ? t('wl.v_logo_ratio') : t('wl.logo_err_read'), 'bad');
    }).then(function () {
      input.value = '';
      applyLocks();
    });
  });
  $('wl-logo-del').addEventListener('click', function () {
    if (!window.confirm(t('wl.logo_confirm'))) return;
    var btn = $('wl-logo-del');
    KV.busy(btn, true);
    call('/api/venues/me/site/logo', { method: 'DELETE' }).then(function (r) {
      KV.busy(btn, false);
      if (!r.ok) { if (r.status !== 401) say('wl-logo-msg', KV.errMsg(r), 'bad'); return; }
      S.logo = null;
      renderLogo();
      say('wl-logo-msg', t('wl.logo_deleted'), 'ok');
      $('wl-logo-file').focus();
    });
  });

  /* ------------------------------------------------------------------ domain */
  function renderDomain() {
    var s = S.site, pending = !!(s && s.custom_domain && !s.domain_verified), live = !!(s && s.custom_domain && s.domain_verified);
    $('f-domain').hidden = pending || live;
    $('wl-dom-pending').hidden = !pending;
    $('wl-dom-live').hidden = !live;
    if (pending) {
      $('wl-dom-records-p').textContent = t('wl.domain_records', { domain: s.custom_domain });
      var ul = $('wl-dns');
      ul.textContent = '';
      (s.dns_records || []).forEach(function (rec) {
        var copy = h('button', { type: 'button', 'class': 'btn small', 'aria-label': t('wl.copy_n', { type: rec.type }) }, t('common.copy'));
        copy.addEventListener('click', function () { KV.copy(rec.value, copy); });
        ul.appendChild(h('li', {}, [h('dl', {}, [
          h('div', {}, [h('dt', {}, t('wl.th_type')), h('dd', {}, [h('code', {}, rec.type)])]),
          h('div', {}, [h('dt', {}, t('wl.th_name')), h('dd', {}, [h('code', {}, rec.name)])]),
          h('div', {}, [h('dt', {}, t('wl.th_value')), h('dd', {}, [h('code', {}, rec.value), copy])])
        ]), h('p', { 'class': 'hint' }, rec.note || '')]));
      });
    }
    if (live) {
      var url = s.domain_url || ('https://' + s.custom_domain + '/');
      var a = $('wl-dom-url');
      a.href = url;
      a.textContent = url;
      var paused = $('wl-dom-paused');
      paused.hidden = !!S.plan.active;
      paused.textContent = t('wl.domain_paused', { domain: s.custom_domain });
    }
  }
  function domainCall(path, method, body, btn) {
    $('err-domain').textContent = '';
    say('wl-dom-msg', '');
    if (btn) KV.busy(btn, true);
    return call(path, { method: method, body: body }).then(function (r) {
      if (btn) KV.busy(btn, false);
      if (!r.ok && r.status !== 401) $('err-domain').textContent = KV.errMsg(r);
      applyLocks();
      return r;
    });
  }
  $('f-domain').addEventListener('submit', function (e) {
    e.preventDefault();
    var btn = $('wl-dom-req');
    if (isLocked(btn)) { lockedNotice('err-domain'); return; }
    var d = v('wl-domain-name');
    if (!d) { fieldMsg('wl-domain-name', t('wl.v_required')); $('wl-domain-name').focus(); return; }
    fieldMsg('wl-domain-name', '');
    domainCall('/api/venues/me/site/domain', 'POST', { domain: d }, btn).then(function (r) { if (r.ok) reloadSite(); });
  });
  $('wl-dom-verify').addEventListener('click', function () {
    domainCall('/api/venues/me/site/domain/verify', 'POST', undefined, $('wl-dom-verify')).then(function (r) {
      if (!r.ok) return;
      say('wl-dom-msg', r.data.message || '', r.data.verified ? 'ok' : 'warn');
      if (r.data.verified) reloadSite();
    });
  });
  $('wl-dom-cancel').addEventListener('click', function () {
    domainCall('/api/venues/me/site/domain', 'DELETE', undefined, $('wl-dom-cancel')).then(function (r) {
      if (r.ok) reloadSite().then(function () { $('wl-domain-name').focus(); });
    });
  });
  $('wl-dom-release').addEventListener('click', function () {
    var d = S.site && S.site.custom_domain;
    if (!window.confirm(t('wl.domain_confirm', { domain: d || '' }))) return;
    domainCall('/api/venues/me/site/domain', 'DELETE', undefined, $('wl-dom-release')).then(function (r) {
      if (r.ok) reloadSite().then(function () { say('wl-dom-msg', t('wl.domain_released'), 'ok'); });
    });
  });

  /* ------------------------------------------------------------------ start */
  $('f-login').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var k = $('key').value.trim();
    if (!k) { $('key-msg').textContent = t('js.v_key'); $('key').setAttribute('aria-invalid', 'true'); return; }
    KV.store.set(KV.KEY, k);
    $('key').value = '';
    $('key-msg').textContent = '';
    $('key').removeAttribute('aria-invalid');
    load();
  });
  $('logout').addEventListener('click', function () { KV.store.del(KV.KEY); showLogin(''); });
  load();
})();
