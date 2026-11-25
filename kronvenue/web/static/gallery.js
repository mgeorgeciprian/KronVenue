/* Event page gallery: the poster and the thumbnails open a simple lightbox.
   Without this script the links open the plain image, so nothing depends on it.
   Escape closes, Left/Right (and the buttons, and a swipe) change image, Tab stays inside the dialog,
   the page behind is inert, and focus goes back to the link that opened it. Texts come from KV.t('poster.js_*'). */
(function () {
  'use strict';
  var KV = window.KV || { t: function (k) { return k; } };
  var t = KV.t;
  var links = [].slice.call(document.querySelectorAll('a[data-gallery]'));
  if (!links.length) return;

  var items = links.map(function (a) {
    var img = a.querySelector('img');
    return { href: a.getAttribute('href'), alt: img ? img.getAttribute('alt') || '' : '', w: a.getAttribute('data-w'), h: a.getAttribute('data-h') };
  });
  var box, imgEl, countEl, capEl, closeBtn, prevBtn, nextBtn;
  var current = 0, opener = null, inerted = [], touchX = null;

  function el(tag, cls, attrs) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
    return e;
  }

  function build() {
    box = el('div', 'lb', { role: 'dialog', 'aria-modal': 'true', 'aria-label': t('poster.gallery_label'), tabindex: '-1' });
    box.hidden = true;
    var bar = el('div', 'lb-bar');
    closeBtn = el('button', 'btn', { type: 'button' });
    closeBtn.textContent = t('poster.js_close');
    bar.appendChild(closeBtn);
    var stage = el('div', 'lb-stage');
    prevBtn = el('button', 'btn lb-prev', { type: 'button', 'aria-label': t('poster.js_prev') });
    prevBtn.textContent = '‹';
    nextBtn = el('button', 'btn lb-next', { type: 'button', 'aria-label': t('poster.js_next') });
    nextBtn.textContent = '›';
    imgEl = el('img', 'lb-img', { alt: '' });
    stage.appendChild(prevBtn);
    stage.appendChild(imgEl);
    stage.appendChild(nextBtn);
    capEl = el('p', 'lb-cap', { 'aria-live': 'polite', 'aria-atomic': 'true' });
    countEl = el('span', 'lb-count');
    capEl.appendChild(countEl);
    capEl.appendChild(document.createTextNode(' '));
    capEl.appendChild(el('span', 'lb-alt'));
    box.appendChild(bar);
    box.appendChild(stage);
    box.appendChild(capEl);
    document.body.appendChild(box);

    closeBtn.addEventListener('click', close);
    prevBtn.addEventListener('click', function () { show(current - 1); });
    nextBtn.addEventListener('click', function () { show(current + 1); });
    box.addEventListener('click', function (ev) { if (ev.target === box || ev.target === stage) close(); });
    box.addEventListener('touchstart', function (ev) { touchX = ev.changedTouches[0].clientX; }, { passive: true });
    box.addEventListener('touchend', function (ev) {
      if (touchX === null) return;
      var dx = ev.changedTouches[0].clientX - touchX;
      touchX = null;
      if (Math.abs(dx) > 50) show(current + (dx < 0 ? 1 : -1));
    }, { passive: true });
  }

  function focusables() {
    return [closeBtn, prevBtn, nextBtn].filter(function (b) { return !b.hidden && !b.disabled; });
  }

  function onKey(ev) {
    if (!box || box.hidden) return;
    if (ev.key === 'Escape') { ev.preventDefault(); close(); }
    else if (ev.key === 'ArrowLeft') { ev.preventDefault(); show(current - 1); }
    else if (ev.key === 'ArrowRight') { ev.preventDefault(); show(current + 1); }
    else if (ev.key === 'Tab') {
      var list = focusables();
      if (!list.length) { ev.preventDefault(); box.focus(); return; }
      var first = list[0], last = list[list.length - 1], active = document.activeElement;
      if (ev.shiftKey && (active === first || active === box)) { ev.preventDefault(); last.focus(); }
      else if (!ev.shiftKey && active === last) { ev.preventDefault(); first.focus(); }
      else if (list.indexOf(active) < 0) { ev.preventDefault(); first.focus(); }
    }
  }

  function show(i) {
    var n = items.length;
    current = ((i % n) + n) % n;
    var it = items[current];
    if (it.w) imgEl.setAttribute('width', it.w);
    if (it.h) imgEl.setAttribute('height', it.h);
    imgEl.setAttribute('alt', it.alt);
    imgEl.setAttribute('src', it.href);
    countEl.textContent = t('poster.js_counter', { n: current + 1, total: n });
    capEl.querySelector('.lb-alt').textContent = it.alt;
    prevBtn.hidden = nextBtn.hidden = n < 2;
    if (n > 1) { /* warm the neighbours so the arrows feel instant */
      [current - 1, current + 1].forEach(function (j) { new Image().src = items[((j % n) + n) % n].href; });
    }
  }

  /* everything outside the dialog is inert while it is open (aria-hidden as the fallback for old browsers) */
  function lock(on) {
    if (on) {
      inerted = [].slice.call(document.body.children).filter(function (c) { return c !== box && c.tagName !== 'SCRIPT'; });
      inerted.forEach(function (c) { c.setAttribute('inert', ''); c.setAttribute('aria-hidden', 'true'); });
    } else {
      inerted.forEach(function (c) { c.removeAttribute('inert'); c.removeAttribute('aria-hidden'); });
      inerted = [];
    }
    document.documentElement.classList.toggle('lb-open', on);
  }

  function open(i, from) {
    if (!box) build();
    opener = from || null;
    show(i);
    lock(true);
    box.hidden = false;
    closeBtn.focus();
    document.addEventListener('keydown', onKey, true);
  }

  function close() {
    if (!box || box.hidden) return;
    box.hidden = true;
    imgEl.removeAttribute('src');
    document.removeEventListener('keydown', onKey, true);
    lock(false);
    if (opener && document.contains(opener)) opener.focus();
    opener = null;
  }

  links.forEach(function (a, i) {
    a.addEventListener('click', function (ev) {
      if (ev.defaultPrevented || ev.button || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return; /* new-tab clicks keep working */
      ev.preventDefault();
      open(i, a);
    });
  });
})();
