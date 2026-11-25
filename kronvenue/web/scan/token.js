// Ticket token verification, mirrors kronvenue/tokens.py. ES module, no DOM.
// token = base64url(ticket_id[16] + HMAC-SHA256(event_key, ticket_id)[:16]), 43 characters.

export const TOKEN_LEN = 43;
export const MAC_LEN = 16;
const TOKEN_RE = /^[A-Za-z0-9_-]{43}$/;

function getSubtle(subtle) {
  const s = subtle || (globalThis.crypto && globalThis.crypto.subtle);
  if (!s) throw new Error('WebCrypto unavailable');
  return s;
}

/** Decode standard or url-safe base64 (padding optional). Returns Uint8Array or null. */
export function b64ToBytes(str) {
  if (typeof str !== 'string') return null;
  let s = str.replace(/-/g, '+').replace(/_/g, '/').replace(/=+$/, '');
  if (!/^[A-Za-z0-9+/]*$/.test(s) || s.length % 4 === 1) return null;
  while (s.length % 4) s += '=';
  try {
    const bin = atob(s);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  } catch (e) {
    return null;
  }
}

export function bytesToUuid(b) {
  const h = Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('');
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

/** Import the event key (event_key_b64 from the manifest) as a non-extractable HMAC key. */
export async function importEventKey(eventKeyB64, subtle) {
  const raw = b64ToBytes(eventKeyB64);
  if (!raw || raw.length === 0) throw new Error('bad event key');
  return getSubtle(subtle).importKey('raw', raw, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
}

function constantTimeEqual(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
  return diff === 0;
}

/**
 * Returns the ticket id (lowercase canonical uuid string) when the token is genuine for
 * this event key, otherwise null. Never throws on bad token input.
 */
export async function verifyToken(key, token, subtle) {
  if (typeof token !== 'string' || token.length !== TOKEN_LEN || !TOKEN_RE.test(token)) return null;
  const raw = b64ToBytes(token);
  if (!raw || raw.length !== 16 + MAC_LEN) return null;
  const ticketBytes = raw.slice(0, 16);
  const mac = raw.slice(16);
  const full = new Uint8Array(await getSubtle(subtle).sign('HMAC', key, ticketBytes));
  if (!constantTimeEqual(mac, full.slice(0, MAC_LEN))) return null;
  return bytesToUuid(ticketBytes);
}
