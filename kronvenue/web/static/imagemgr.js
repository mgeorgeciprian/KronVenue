/* Image manager of the venue dashboard (loaded after dashboard.js, which calls KV.images.mount for every event row).
   Poster and gallery of one event: choose files, shrink them in the browser (canvas, JPEG, longest side 1600 px) so a phone
   photo fits the 2 MiB limit, upload with progress, reorder with buttons (no drag needed), edit the alt texts, delete.
   The API key stays in sessionStorage (KV.store). Every text comes from KV.t('poster.js_*'); values go in as text, never HTML. */
(function () {
  'use strict';
  var KV = window.KV, t = KV.t, h = KV.h;
  var TARGET = 1600, QUALITY = [0.85, 0.7, 0.55];
  var DEFAULTS = { max_images: 6, min_side: 400, max_side: 4000, max_bytes: 2097152 };
  var seq = 0;

  function key() { return KV.store.get(KV.KEY) || ''; }
  function base(id) { return '/api/events/' + encodeURIComponent(id) + '/images'; }

  /* ---- reading a chosen file and shrinking it ---- */
  function decode(file) {
    if (window.createImageBitmap) {
      var first;
      try { first = createImageBitmap(file, { imageOrientation: 'from-image' }); } catch (e) { first = createImageBitmap(file); }
      return first.catch(function () { return createImageBitmap(file); }).then(function (bmp) {
        return { src: bmp, w: bmp.width, h: bmp.height, done: function () { if (bmp.close) bmp.close(); } };
      });
    }
    return new Promise(function (resolve, reject) { /* older browsers: a data: URL (the page allows img-src data:, not blob:) */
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

  function toBlob(canvas, quality) {
    return new Promise(function (resolve) { canvas.toBlob(resolve, 'image/jpeg', quality); });
  }

  /* -> {blob, w, h}; rejects with {small:true} when the picture is below the minimum side */
  function shrink(file, limits) {
    return decode(file).then(function (pic) {
      var scale = Math.min(1, TARGET / Math.max(pic.w, pic.h));
      var w = Math.max(1, Math.round(pic.w * scale)), hh = Math.max(1, Math.round(pic.h * scale));
      if (Math.min(w, hh) < limits.min_side) { pic.done(); return Promise.reject({ small: true }); }
      var canvas = document.createElement('canvas');
      canvas.width = w;
      canvas.height = hh;
      var ctx = canvas.getContext('2d');
      ctx.fillStyle = '#fff'; /* a transparent PNG would turn black as a JPEG */
      ctx.fillRect(0, 0, w, hh);
      ctx.imageSmoothingQuality = 'high';
      ctx.drawImage(pic.src, 0, 0, w, hh);
      pic.done();
      var out = Promise.resolve(null), i;
      function attempt(q) {
        return function (prev) {
          if (prev && prev.size <= limits.max_bytes) return prev;
          return toBlob(canvas, q);
        };
      }
      for (i = 0; i < QUALITY.length; i++) out = out.then(attempt(QUALITY[i]));
      return out.then(function (blob) {
        if (!blob) return Promise.reject({ read: true });
        return { blob: blob, w: w, h: hh };
      });
    });
  }

  function send(id, blob, onProgress) {
    return new Promise(function (resolve) {
      var x = new XMLHttpRequest();
      x.open('POST', base(id));
      x.setRequestHeader('X-Venue-Key', key());
      x.setRequestHeader('Content-Type', 'image/jpeg');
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

  /* ---- a thumbnail of an image the API will only give to the owner key: fetch it with the header, show it as a data: URL ---- */
  var thumbs = {};
  function loadThumb(image, img) {
    if (thumbs[image.id]) { img.src = thumbs[image.id]; return; }
    fetch(image.url, { headers: { 'X-Venue-Key': key() }, credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.blob() : Promise.reject(); })
      .then(function (blob) {
        var fr = new FileReader();
        fr.onload = function () { thumbs[image.id] = fr.result; img.src = fr.result; };
        fr.readAsDataURL(blob);
      })
      .catch(function () { /* no preview: the alt text still names it */ });
  }

  /* ---- one manager per event row ---- */
  function mount(row, ev) {
    var actions = row.querySelector('.actions');
    if (!actions) return;
    var pid = 'imgmgr-' + (++seq);
    var panel = h('section', { 'class': 'imgmgr', id: pid, hidden: '', 'aria-label': t('poster.js_manage_n', { title: ev.title }) });
    var toggle = h('button', { type: 'button', 'class': 'btn', 'aria-expanded': 'false', 'aria-controls': pid }, t('poster.js_manage'));
    actions.appendChild(toggle);
    row.appendChild(panel);

    var state = { images: [], limits: DEFAULTS, loaded: false, busy: false };
    var heading = h('h4', {}, ''), help = h('p', { 'class': 'hint' }, '');
    var list = h('ol', { 'class': 'imgs' });
    var status = h('p', { 'class': 'msg', role: 'status', 'aria-live': 'polite' });
    var progress = h('progress', { 'class': 'progress', max: '100', value: '0', hidden: '' });
    var fileId = pid + '-file';
    /* a plain, visible file input (keyboard and screen reader friendly); app.css styles its button like .btn */
    var chooser = h('input', { type: 'file', id: fileId, accept: 'image/jpeg,image/png,image/webp', multiple: '', 'class': 'imgmgr-file' });
    var chooseLabel = h('label', { 'for': fileId }, t('poster.js_choose'));
    panel.appendChild(heading);
    panel.appendChild(help);
    panel.appendChild(h('div', { 'class': 'field imgmgr-choose' }, [chooseLabel, chooser]));
    panel.appendChild(progress);
    panel.appendChild(status);
    panel.appendChild(list);

    function say(text, kind) {
      status.textContent = text || '';
      status.className = 'msg' + (kind ? ' ' + kind : '');
    }

    function setImages(images) { state.images = images; render(); }

    function render(focus) {
      var L = state.limits, n = state.images.length;
      heading.textContent = t('poster.js_title', { n: n, max: L.max_images });
      help.textContent = t('poster.js_help', { max: L.max_images, min: L.min_side });
      chooser.disabled = state.busy || n >= L.max_images;
      list.textContent = '';
      if (!n) list.appendChild(h('li', { 'class': 'muted imgs-empty' }, t('poster.js_empty')));
      state.images.forEach(function (img, i) { list.appendChild(item(img, i, n)); });
      if (focus) {
        var target = list.querySelector('[data-act="' + focus.act + '"][data-id="' + focus.id + '"]:not([disabled])') ||
          list.querySelector('[data-act="' + (focus.act === 'up' ? 'down' : 'up') + '"][data-id="' + focus.id + '"]:not([disabled])');
        if (target) target.focus();
      }
    }

    function item(img, i, n) {
      var num = i + 1, uid = pid + '-' + img.id;
      var pic = h('img', { 'class': 'imgs-thumb', width: '96', height: '96', alt: t('poster.js_preview', { n: num }) });
      loadThumb(img, pic);
      var head = h('p', { 'class': 'imgs-head' }, [h('strong', {}, t('poster.js_item', { n: num })),
        img.poster ? h('span', { 'class': 'badge' }, t('poster.js_poster')) : '',
        h('span', { 'class': 'muted' }, img.width + ' × ' + img.height + ' px')]);
      var btn = function (act, label, aria, onclick, disabled) {
        var b = h('button', { type: 'button', 'class': 'btn', 'data-act': act, 'data-id': img.id, 'aria-label': aria }, label);
        if (disabled) b.disabled = true;
        b.addEventListener('click', onclick);
        return b;
      };
      var moves = h('div', { 'class': 'actions' }, [
        btn('up', t('poster.js_up'), t('poster.js_up_n', { n: num }), function () { move(i, -1, img.id, 'up'); }, i === 0),
        btn('down', t('poster.js_down'), t('poster.js_down_n', { n: num }), function () { move(i, 1, img.id, 'down'); }, i === n - 1),
        btn('del', t('poster.js_del'), t('poster.js_del_n', { n: num }), function () { remove(img); })
      ]);
      var ro = h('input', { type: 'text', id: uid + '-ro', maxlength: '200', value: img.alt.ro || '', 'aria-describedby': uid + '-hint' });
      var en = h('input', { type: 'text', id: uid + '-en', maxlength: '200', value: img.alt.en || '', 'aria-describedby': uid + '-hint' });
      var save = h('button', { type: 'submit', 'class': 'btn', 'aria-label': t('poster.js_save_n', { n: num }) }, t('poster.js_save'));
      var form = h('form', { 'class': 'imgs-alt', novalidate: '' }, [
        h('div', { 'class': 'field' }, [h('label', { 'for': uid + '-ro' }, t('poster.js_alt_ro')), ro]),
        h('div', { 'class': 'field' }, [h('label', { 'for': uid + '-en' }, t('poster.js_alt_en')), en]),
        h('p', { 'class': 'hint', id: uid + '-hint' }, t('poster.js_alt_hint')), save]);
      form.addEventListener('submit', function (e) { e.preventDefault(); saveAlt(img, ro.value, en.value, save); });
      return h('li', { 'class': 'card imgs-item' }, [pic, h('div', { 'class': 'imgs-body' }, [head, moves, form])]);
    }

    function call(path, opts) {
      return KV.api(path, Object.assign({ auth: true }, opts || {})).then(function (r) {
        if (r.status === 401) { say(t('js.key_bad'), 'bad'); }
        return r;
      });
    }

    function load() {
      say(t('poster.js_loading'));
      call('/api/public/events/' + encodeURIComponent(ev.id) + '/images').then(function (r) {
        if (!r.ok) { say(KV.errMsg(r), 'bad'); return; }
        state.loaded = true;
        state.limits = Object.assign({}, DEFAULTS, r.data.limits || {});
        say('');
        setImages(r.data.images);
      });
    }

    function move(i, delta, id, act) {
      var order = state.images.map(function (x) { return x.id; });
      var j = i + delta;
      if (j < 0 || j >= order.length) return;
      var tmp = order[i]; order[i] = order[j]; order[j] = tmp;
      call(base(ev.id) + '/order', { method: 'PUT', body: { order: order } }).then(function (r) {
        if (!r.ok) { say(KV.errMsg(r), 'bad'); return; }
        state.images = r.data.images;
        render({ act: act, id: id });
        say(t('poster.js_moved', { n: j + 1 }), 'ok');
      });
    }

    function remove(img) {
      if (!window.confirm(t('poster.js_confirm_del'))) return;
      call(base(ev.id) + '/' + encodeURIComponent(img.id), { method: 'DELETE' }).then(function (r) {
        if (!r.ok) { say(KV.errMsg(r), 'bad'); return; }
        state.images = r.data.images;
        render();
        say(t('poster.js_deleted'), 'ok');
        (chooser.disabled ? toggle : chooser).focus();
      });
    }

    function saveAlt(img, ro, en, button) {
      KV.busy(button, true);
      call(base(ev.id) + '/' + encodeURIComponent(img.id), { method: 'PUT', body: { alt_ro: ro.trim() || null, alt_en: en.trim() || null } })
        .then(function (r) {
          KV.busy(button, false);
          if (!r.ok) { say(KV.errMsg(r), 'bad'); return; }
          img.alt = r.data.alt;
          say(t('poster.js_saved'), 'ok');
        });
    }

    /* files: one after the other, so the progress bar and the messages are about a single image at a time */
    function upload(files) {
      var room = state.limits.max_images - state.images.length;
      if (room <= 0) { say(t('poster.js_err_full', { max: state.limits.max_images }), 'bad'); return; }
      var skipped = files.length > room;
      files = files.slice(0, room);
      state.busy = true;
      render();
      var added = 0, problems = [];
      var chain = Promise.resolve();
      files.forEach(function (file, k) {
        var name = file.name, vars = { name: name, i: k + 1, total: files.length };
        chain = chain.then(function () {
          say(t('poster.js_preparing', vars));
          return shrink(file, state.limits).then(function (pic) {
            say(t('poster.js_sending', vars));
            progress.hidden = false;
            progress.value = 0;
            progress.setAttribute('aria-label', t('poster.js_progress', { name: name }));
            return send(ev.id, pic.blob, function (f) { progress.value = Math.round(f * 100); }).then(function (r) {
              progress.hidden = true;
              if (r.ok) { added++; state.images.push(r.data); render(); }
              else problems.push(t('poster.js_err_upload', { name: name, msg: (r.data && r.data.message) || t('js.err_generic') }));
            });
          }, function (why) {
            problems.push(why && why.small ? t('poster.js_err_small', { name: name, min: state.limits.min_side })
                                           : t('poster.js_err_read', { name: name }));
          });
        });
      });
      chain.then(function () {
        state.busy = false;
        progress.hidden = true;
        chooser.value = '';
        render();
        var msgs = problems.slice();
        if (skipped) msgs.push(t('poster.js_skipped', { n: room, max: state.limits.max_images }));
        if (msgs.length) say(msgs.join(' '), 'bad');
        else say(added > 1 ? t('poster.js_done', { n: added }) : t('poster.js_added'), 'ok');
      });
    }
    chooser.addEventListener('change', function () { if (chooser.files && chooser.files.length) upload([].slice.call(chooser.files)); });
    toggle.addEventListener('click', function () {
      var open = panel.hidden;
      panel.hidden = !open;
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open && !state.loaded) load();
    });
  }

  KV.images = { mount: mount };
})();
