/* KronVenue input rules in the browser: the same rules as kronvenue/validation.py, so the buyer hears about a mistake
   before sending the form. The server checks everything again and is the authority: nothing here is trusted.
   tests/validation_vectors.json is the case table both sides are tested against.

   Every check returns {ok: true, value} or {ok: false, code[, suggestion]}. The codes are the server's codes; the
   sentence for a code is the i18n text 'buyer.err_<code>'. Exposed as window.KV_VALID. */
(function () {
  'use strict';

  function good(value) { return { ok: true, value: value }; }
  function bad(code, suggestion) {
    var r = { ok: false, code: code };
    if (suggestion) r.suggestion = suggestion;
    return r;
  }
  function blank(v) { return v === null || v === undefined || (typeof v === 'string' && !v.trim()); }
  /* Unicode property escapes (\p{L}) need a recent browser. If they are missing the check that needs them is skipped
     and the server decides: a syntax error here would take the whole checkout script down with it. */
  function uni(src) { try { return new RegExp(src, 'u'); } catch (e) { return null; } }
  function chars(s) { return Array.from ? Array.from(s) : s.split(''); }

  /* ================================================================ email */
  var EMAIL_MAX = 254, LOCAL_MAX = 64, LABEL_MAX = 63, RAW_MAX = 320;
  var LOCAL_RE = /^[A-Za-z0-9!#$%&'*+\/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+\/=?^_`{|}~-]+)*$/;
  var LABEL_RE = /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/;
  var TLD_RE = /^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$/;
  var RE_BAD = uni('[\\s\\p{C}\\p{Z}]');

  /* the lists below are the same as KNOWN_EMAIL_DOMAINS and _SAFE_DOMAINS in validation.py (a test compares them) */
  var KNOWN_EMAIL_DOMAINS = ['gmail.com', 'yahoo.com', 'yahoo.ro', 'outlook.com', 'hotmail.com', 'icloud.com'];
  var SAFE_DOMAINS = [
    'mail.com', 'gmx.com', 'gmx.net', 'gmx.de', 'aol.com', 'msn.com', 'live.com', 'ymail.com', 'me.com',
    'mac.com', 'proton.me', 'pm.me', 'protonmail.com', 'yandex.com', 'yandex.ru', 'zoho.com', 'hey.com',
    'fastmail.com', 'tutanota.com', 'web.de', 't-online.de', 'libero.it', 'yahoo.fr', 'yahoo.de', 'yahoo.es',
    'yahoo.it', 'yahoo.co.uk', 'hotmail.fr', 'hotmail.it', 'hotmail.de', 'hotmail.es', 'hotmail.co.uk',
    'outlook.fr', 'outlook.de', 'outlook.es', 'outlook.it', 'googlemail.com', 'gmail.co.uk'
  ];
  var CANONICAL_TLD = { gmail: 'com', outlook: 'com', hotmail: 'com', icloud: 'com', yahoo: 'com' };
  var WRONG_TLDS = ['ro', 'net', 'org', 'eu', 'co', 'cm', 'con', 'cmo', 'vom', 'xom', 'om', 'comm', 'cpm'];

  function hasBadChar(s) { return RE_BAD ? RE_BAD.test(s) : /[\s\x00-\x1f\x7f-\x9f]/.test(s); }
  function isAscii(s) { return /^[\x00-\x7f]*$/.test(s); }
  function toAscii(domain) {   /* internationalised domain -> punycode (xn--), like Python's idna codec */
    try { return new URL('http://' + domain + '/').hostname; } catch (e) { return null; }
  }

  function emailCore(value) {
    if (typeof value !== 'string') return bad('email_invalid');
    var s = value.trim();
    if (s.length > RAW_MAX) return bad('email_too_long');
    if (hasBadChar(s)) return bad('email_invalid');
    var parts = s.split('@');
    if (parts.length !== 2) return bad('email_invalid');
    var local = parts[0], domain = parts[1];
    if (!local) return bad('email_invalid');
    if (local.length > LOCAL_MAX) return bad('email_too_long');
    if (!LOCAL_RE.test(local)) return bad('email_invalid');
    if (!domain) return bad('email_invalid');
    if (!isAscii(domain)) {
      if (/(^|\.)-|-(\.|$)/.test(domain)) return bad('email_invalid');
      domain = toAscii(domain);
      if (domain === null) return bad('email_invalid');
    }
    domain = domain.toLowerCase();
    var labels = domain.split('.');
    if (labels.length < 2) return bad('email_invalid');
    for (var i = 0; i < labels.length; i++) {
      if (labels[i].length > LABEL_MAX) return bad('email_too_long');
      if (!LABEL_RE.test(labels[i])) return bad('email_invalid');
    }
    if (!TLD_RE.test(labels[labels.length - 1])) return bad('email_invalid');
    var out = local + '@' + domain;
    if (out.length > EMAIL_MAX) return bad('email_too_long');
    return good(out);
  }

  /* edit distance counting insert, delete, replace and swapping two neighbours as one step each */
  function osa(a, b) {
    if (a === b) return 0;
    var la = a.length, lb = b.length, prev2 = [], prev = [], i, j;
    for (j = 0; j <= lb; j++) prev.push(j);
    for (i = 1; i <= la; i++) {
      var cur = [i];
      for (j = 1; j <= lb; j++) {
        var cost = a.charAt(i - 1) === b.charAt(j - 1) ? 0 : 1;
        cur[j] = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost);
        if (i > 1 && j > 1 && a.charAt(i - 1) === b.charAt(j - 2) && a.charAt(i - 2) === b.charAt(j - 1)) {
          cur[j] = Math.min(cur[j], prev2[j - 2] + 1);
        }
      }
      prev2 = prev; prev = cur;
    }
    return prev[lb];
  }

  function closestProvider(domain) {
    if (KNOWN_EMAIL_DOMAINS.indexOf(domain) >= 0 || SAFE_DOMAINS.indexOf(domain) >= 0) return null;
    var dot = domain.indexOf('.');
    var sld = dot < 0 ? domain : domain.slice(0, dot), tld = dot < 0 ? '' : domain.slice(dot + 1);
    if (Object.prototype.hasOwnProperty.call(CANONICAL_TLD, sld) && (!tld || WRONG_TLDS.indexOf(tld) >= 0)) {
      return sld + '.' + CANONICAL_TLD[sld];
    }
    var best = null, bestD = 99;
    for (var i = 0; i < KNOWN_EMAIL_DOMAINS.length; i++) {
      var known = KNOWN_EMAIL_DOMAINS[i], kd = known.indexOf('.');
      var ksld = known.slice(0, kd), ktld = known.slice(kd + 1);
      var dAll = osa(domain, known), dSld = osa(sld, ksld), dTld = osa(tld, ktld);
      if (domain.length >= 6 && (dAll <= 1 || (ksld.length >= 5 && dSld <= 1 && dTld <= 1))) {
        var d = dAll > 1 ? Math.max(dAll, dSld + dTld) : dAll;
        if (d < bestD) { best = known; bestD = d; }
      }
    }
    return best;
  }

  function repairDomain(domain) {
    return domain.trim().toLowerCase().replace(/[,;\s]+/g, '.').replace(/\.{2,}/g, '.').replace(/^\.+|\.+$/g, '');
  }

  /* a likely correction for a mistyped address, or null: only ever offered as a question, never applied by itself */
  function suggestEmail(value) {
    if (typeof value !== 'string') return null;
    var s = value.trim();
    if (s.length > RAW_MAX) return null;
    s = s.replace(/@{2,}/g, '@');
    var parts = s.split('@');
    if (parts.length !== 2 || !parts[0] || !parts[1]) return null;
    var fixed = repairDomain(parts[1]);
    var close = closestProvider(fixed);
    var cand = emailCore(parts[0] + '@' + (close || fixed));
    if (!cand.ok) return null;
    var orig = emailCore(value);
    if (orig.ok && orig.value === cand.value) return null;
    return cand.value;
  }

  function email(value) {
    if (blank(value)) return bad('email_required');
    var r = emailCore(value);
    if (!r.ok && r.code === 'email_invalid') {
      var sug = suggestEmail(value);
      if (sug) r.suggestion = sug;
    }
    return r;
  }

  /* ================================================================ phone */
  var RO_NSN_RE = /^(?:7[2-8]\d{7}|[23][1-9]\d{7})$/;
  var PHONE_OK = '0123456789  .-()/+';
  var RE_LETTER = uni('^\\p{L}$');

  function junk(digits) {
    var seen = {}, n = 0;
    for (var i = 0; i < digits.length; i++) if (!seen[digits.charAt(i)]) { seen[digits.charAt(i)] = 1; n++; }
    return n <= 2 || /(\d)\1{5}/.test(digits);
  }
  function romanian(nsn) {
    if (nsn.length < 9) return bad('phone_too_short');
    if (nsn.length > 9) return bad('phone_too_long');
    if (junk(nsn)) return bad('phone_junk');
    if (!RO_NSN_RE.test(nsn)) return bad('phone_invalid');
    return good('+40' + nsn);
  }
  function hasLetter(s) {
    var cs = chars(s);
    for (var i = 0; i < cs.length; i++) {
      if (RE_LETTER ? RE_LETTER.test(cs[i]) : cs[i].toLowerCase() !== cs[i].toUpperCase()) return true;
    }
    return false;
  }

  /* Romanian numbers in any common writing -> +40...; other countries only with + or 00 and 8 to 15 digits */
  function phone(value) {
    if (blank(value)) return bad('phone_required');
    if (typeof value !== 'string') return bad('phone_invalid');
    var s = value.trim(), i;
    if (s.length > 40) return bad('phone_too_long');
    if (hasLetter(s)) return bad('phone_letters');
    for (i = 0; i < s.length; i++) if (PHONE_OK.indexOf(s.charAt(i)) < 0) return bad('phone_invalid');
    var opens = s.split('(').length - 1, closes = s.split(')').length - 1;
    if (s.indexOf('+', 1) >= 0 || opens !== closes || opens > 1 || (opens && s.indexOf(')') < s.indexOf('('))) {
      return bad('phone_invalid');
    }
    var digits = s.replace(/[^0-9]/g, '');
    var intl = s.charAt(0) === '+';
    if (!intl && digits.indexOf('00') === 0) { intl = true; digits = digits.slice(2); }
    if (!digits) return bad('phone_too_short');
    if (intl && digits.indexOf('40') === 0) {
      var rest = digits.slice(2);
      if (rest.charAt(0) === '0') rest = rest.slice(1);
      return romanian(rest);
    }
    if (intl) {
      if (digits.length < 8) return bad('phone_too_short');
      if (digits.length > 15) return bad('phone_too_long');
      if (junk(digits)) return bad('phone_junk');
      if (digits.charAt(0) === '0') return bad('phone_invalid');
      return good('+' + digits);
    }
    if (digits.length < 10) return bad('phone_too_short');
    if (digits.length > 10) return bad('phone_too_long');
    if (digits.charAt(0) !== '0') return bad('phone_invalid');
    return romanian(digits.slice(1));
  }

  /* '0722 123 456' (mobile), '021 123 4567' (Bucharest), '0268 123 456' (other landlines); +40... as '+40 722 123 456'.
     Works on what is typed so far, so it can be used while the buyer is still typing; anything else is left as typed. */
  function formatPhoneLive(raw) {
    var s = String(raw).replace(/[\s .\-()\/]/g, '');
    var plus = s.charAt(0) === '+';
    var d = s.replace(/[^0-9]/g, '');
    if (plus) {
      if (d.indexOf('40') !== 0) return String(raw);   /* another country: leave it as typed */
      var n = d.slice(2);
      return '+40' + (n ? ' ' + group(n, [3, 3, 3]) : '');
    }
    if (d.charAt(0) !== '0' || d.indexOf('00') === 0) return String(raw);
    var head3 = d.slice(0, 3);
    if (d.charAt(1) === '7') return group(d, [4, 3, 3]);
    if (d.charAt(1) === '2' || d.charAt(1) === '3') return group(d, head3 === '021' || head3 === '031' ? [3, 3, 4] : [4, 3, 3]);
    return String(raw);
  }
  function group(digits, sizes) {
    var out = [], pos = 0;
    for (var i = 0; i < sizes.length && pos < digits.length; i++) { out.push(digits.substr(pos, sizes[i])); pos += sizes[i]; }
    if (pos < digits.length) out.push(digits.slice(pos));   /* too many digits: keep them, the check will say so */
    return out.join(' ');
  }
  function formatPhone(e164) {
    return /^\+40\d{9}$/.test(e164) ? formatPhoneLive('0' + e164.slice(3)) : String(e164);
  }

  /* ================================================================ name */
  var NAME_MIN = 2, NAME_MAX = 80;
  var NAME_PUNCT = "-'.’‐‑";
  var RE_L = uni('^\\p{L}$'), RE_M = uni('^[\\p{Mn}\\p{Mc}]$'), RE_ZS = uni('^\\p{Zs}$'), RE_CZ = uni('^[\\p{C}\\p{Z}]$');
  var NAME_URL_RE = /http|www\.|\.(?:com|net|org|ro|eu|io|info|biz|xyz|ru|cn|top|me|co|app|shop|site|online)\b/i;
  var NAME_DOUBLE_RE = /([-'.’‐‑])\1/;

  /* letters of any alphabet (Romanian diacritics, comma and cedilla forms), spaces, hyphen, apostrophe, dot; 2 to 80 */
  function name(value) {
    if (blank(value)) return bad('name_required');
    if (typeof value !== 'string') return bad('name_invalid');
    if (value.length > 400) return bad('name_too_long');
    if (!RE_L) {   /* no Unicode property escapes in this browser: tidy the spaces, the server does the rest */
      var plain = value.replace(/\s+/g, ' ').trim();
      return plain.length < NAME_MIN ? bad('name_too_short') : plain.length > NAME_MAX ? bad('name_too_long') : good(plain);
    }
    var s = value.normalize ? value.normalize('NFC') : value, cs = chars(s), out = [], i, ch;
    for (i = 0; i < cs.length; i++) {
      ch = cs[i];
      if (ch === '\t' || RE_ZS.test(ch)) out.push(' ');
      else if (RE_CZ.test(ch)) return bad('name_invalid');
      else out.push(ch);
    }
    s = out.join('').replace(/ {2,}/g, ' ').replace(/^ +| +$/g, '');
    cs = chars(s);
    if (cs.length < NAME_MIN) return bad('name_too_short');
    if (cs.length > NAME_MAX) return bad('name_too_long');
    var letters = 0, prevLetter = false;
    for (i = 0; i < cs.length; i++) {
      ch = cs[i];
      if (RE_L.test(ch)) { letters++; prevLetter = true; continue; }
      if (RE_M.test(ch) && prevLetter) continue;
      prevLetter = false;
      if (ch === ' ' || NAME_PUNCT.indexOf(ch) >= 0) continue;
      return bad('name_invalid');
    }
    var first = cs[0], last = cs[cs.length - 1];
    if (!RE_L.test(first) || !(RE_L.test(last) || RE_M.test(last) || last === '.')) return bad('name_invalid');
    if (letters < 2 || NAME_DOUBLE_RE.test(s) || NAME_URL_RE.test(s)) return bad('name_invalid');
    return good(s);
  }

  /* ================================================================ dates */
  var MAX_DAYS_AHEAD = 730, YEAR_MIN = 2000, YEAR_MAX = 2100;
  var ISO_RE = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?(Z|[+-]\d{2}(?::?\d{2})?)?$/;
  function daysIn(y, m) { return [31, (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0 ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]; }

  /* An event start: ISO 8601, with or without an offset (without one it is read on this device's clock; the server reads
     it as Romanian time). Not in the past, at most 730 days ahead, a real date, years 2000-2100. Returns the instant in
     milliseconds as `value`. opts: {now (ms), maxDays, allowPast} */
  function eventStart(value, opts) {
    opts = opts || {};
    var now = opts.now === undefined ? Date.now() : opts.now;
    var maxDays = opts.maxDays === undefined ? MAX_DAYS_AHEAD : opts.maxDays;
    if (blank(value)) return bad('date_required');
    if (typeof value !== 'string' || value.length > 64) return bad('date_invalid');
    var m = ISO_RE.exec(value.trim());
    if (!m) return bad('date_invalid');
    var y = +m[1], mo = +m[2], d = +m[3], hh = +m[4], mi = +m[5], ss = +(m[6] || 0), off = m[8], ms;
    if (mo < 1 || mo > 12 || d < 1 || d > daysIn(y, mo) || hh > 23 || mi > 59 || ss > 59) return bad('date_invalid');
    if (!off) {
      var dt = new Date(2001, 0, 1, 12, 0, 0);   /* noon: no clock change near it; the real date and time are set next */
      dt.setFullYear(y, mo - 1, d);
      dt.setHours(hh, mi, ss, 0);
      if (dt.getFullYear() !== y || dt.getMonth() !== mo - 1 || dt.getDate() !== d || dt.getHours() !== hh) {
        return bad('date_invalid');   /* a local time that never happens (the hour the clocks skip) */
      }
      ms = dt.getTime();
    } else {
      var u = new Date(0);
      u.setUTCFullYear(y, mo - 1, d); u.setUTCHours(hh, mi, ss, 0);
      ms = u.getTime();
      if (off !== 'Z') {
        var sign = off.charAt(0) === '-' ? -1 : 1, body = off.slice(1).replace(':', '');
        var oh = +body.slice(0, 2), om = +(body.slice(2, 4) || 0), minutes = sign * (oh * 60 + om);
        if (om > 59 || minutes < -12 * 60 || minutes > 14 * 60) return bad('date_invalid');
        ms -= minutes * 60000;
      }
    }
    if (!opts.allowPast && ms <= now) return bad('date_in_past');
    if (maxDays !== null && ms > now + maxDays * 86400000) return bad('date_too_far');
    if (y < YEAR_MIN || y > YEAR_MAX) return bad('date_out_of_range');
    return good(ms);
  }

  /* the i18n key of the sentence for a code */
  function errKey(code) { return 'buyer.err_' + code; }

  window.KV_VALID = {
    email: email, suggestEmail: suggestEmail, phone: phone, formatPhoneLive: formatPhoneLive, formatPhone: formatPhone,
    name: name, eventStart: eventStart, errKey: errKey,
    EMAIL_MAX: EMAIL_MAX, NAME_MAX: NAME_MAX, MAX_DAYS_AHEAD: MAX_DAYS_AHEAD
  };
})();
