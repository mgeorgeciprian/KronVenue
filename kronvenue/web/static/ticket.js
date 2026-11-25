/* Ticket page: draws each QR in the browser (qrcode-generator from cdnjs). The text code is always shown too. */
(function () {
  'use strict';
  var KV = window.KV;
  var page = KV.$('ticketpage');
  if (!page) return;

  function failAll() {
    document.querySelectorAll('.qr-fail').forEach(function (p) { p.hidden = false; });
  }

  document.querySelectorAll('.qr[data-token]').forEach(function (el) {
    var token = el.getAttribute('data-token');
    var fail = el.parentNode.querySelector('.qr-fail');
    try {
      if (typeof window.qrcode !== 'function') throw new Error('qr library missing');
      var q = window.qrcode(0, 'M');
      q.addData(token);
      q.make();
      el.innerHTML = q.createSvgTag({ cellSize: 6, margin: 4, scalable: true }); /* library-generated SVG, no user HTML */
      if (!el.querySelector('svg')) throw new Error('no svg');
    } catch (e) {
      el.hidden = true;
      if (fail) fail.hidden = false;
    }
  });

  if (page.dataset.status === 'pending') {
    var started = Date.now();
    var timer = setInterval(function () {
      if (Date.now() - started > 15 * 60 * 1000) { clearInterval(timer); return; }
      KV.api('/api/orders/' + encodeURIComponent(page.dataset.orderId)).then(function (r) {
        if (r.ok && r.data.status !== 'pending') { clearInterval(timer); location.reload(); }
      });
    }, 4000);
  }
})();
