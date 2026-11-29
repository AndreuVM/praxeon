/**
 * Cliente criptográfico E2E `praxeon-relay/1` en Web Crypto API nativa (AR-09 · RM-004).
 *
 * Compatible bit a bit con `praxeon/server/remote_e2e.py`:
 * - Identidad: ECDSA P-256 con firmas IEEE P1363 raw `r || s` (64 bytes).
 * - Handshake efímero (secreto hacia adelante): ECDH P-256 + verificación de huella `host_pub_fp`.
 * - Derivación direccional: HKDF-SHA256 (`salt = SHA-256(c_nonce || h_nonce)`, 72 bytes).
 * - Tramas: AES-256-GCM con `nonce = iv_prefix(4B) || seq(8B BE)` y `AAD` sobre cabecera.
 * - Anti-replay estricto: `seq > lastRecvSeq`, actualizado únicamente tras autenticar la etiqueta GCM.
 */

export const PROTOCOL_VERSION = 1;
export const PROTOCOL_LABEL = 'praxeon-relay/1';
export const MAX_SESSION_AGE_MS = 24 * 60 * 60 * 1000;
export const MAX_SEQUENCE = Number.MAX_SAFE_INTEGER;

const encoder = new TextEncoder();
const decoder = new TextDecoder();

function getCrypto() {
  const c = globalThis.crypto;
  if (!c || !c.subtle) {
    throw new Error('Web Crypto API (crypto.subtle) no disponible en este contexto (se requiere HTTPS).');
  }
  return c;
}

export function bytesToBase64(bytes) {
  const u8 = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  if (typeof Buffer !== 'undefined') {
    return Buffer.from(u8.buffer, u8.byteOffset, u8.byteLength).toString('base64');
  }
  let bin = '';
  for (let i = 0; i < u8.length; i += 1) bin += String.fromCharCode(u8[i]);
  return btoa(bin);
}

export function base64ToBytes(b64) {
  if (typeof b64 !== 'string' || !b64) throw new Error('Cadena base64 vacía o inválida.');
  if (typeof Buffer !== 'undefined') {
    return new Uint8Array(Buffer.from(b64, 'base64'));
  }
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) out[i] = bin.charCodeAt(i);
  return out;
}

export function bytesToHex(bytes) {
  const u8 = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  let out = '';
  for (let i = 0; i < u8.length; i += 1) out += u8[i].toString(16).padStart(2, '0');
  return out;
}

function concatBytes(...arrays) {
  const total = arrays.reduce((acc, a) => acc + a.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const a of arrays) {
    out.set(a, offset);
    offset += a.length;
  }
  return out;
}

export function buildNonce(ivPrefix, seq) {
  if (!(ivPrefix instanceof Uint8Array) || ivPrefix.length !== 4) {
    throw new Error('Prefijo de nonce inválido (4 bytes requeridos).');
  }
  if (!Number.isSafeInteger(seq) || seq < 1 || seq > MAX_SEQUENCE) {
    throw new Error(`Secuencia fuera de rango: ${seq}`);
  }
  const out = new Uint8Array(12);
  out.set(ivPrefix, 0);
  const view = new DataView(out.buffer);
  const hi = Math.floor(seq / 0x100000000);
  const lo = seq >>> 0;
  view.setUint32(4, hi, false);
  view.setUint32(8, lo, false);
  return out;
}

export function buildFrameAad({ hostId, deviceId, connId, dir, seq }) {
  return encoder.encode(`${PROTOCOL_LABEL}|${hostId}|${deviceId}|${connId}|${dir}|${seq}`);
}

export function clientHelloTranscript({
  mode,
  hostId,
  deviceId,
  connId,
  clientEphPub,
  clientNonce,
  clientIdentityPub = '',
  pairId = '',
}) {
  return encoder.encode(
    [PROTOCOL_LABEL, 'client_hello', mode, hostId, deviceId, connId, clientEphPub, clientNonce, clientIdentityPub, pairId].join('|'),
  );
}

export function serverHelloTranscript({
  mode,
  hostId,
  deviceId,
  connId,
  clientEphPub,
  clientNonce,
  hostIdentityPub,
  hostEphPub,
  hostNonce,
  pairId = '',
}) {
  return encoder.encode(
    [
      PROTOCOL_LABEL,
      'server_hello',
      mode,
      hostId,
      deviceId,
      connId,
      clientEphPub,
      clientNonce,
      hostIdentityPub,
      hostEphPub,
      hostNonce,
      pairId,
    ].join('|'),
  );
}

export async function publicKeyFingerprint(pubOrB64) {
  const c = getCrypto();
  const raw = typeof pubOrB64 === 'string' ? base64ToBytes(pubOrB64) : new Uint8Array(pubOrB64);
  if (raw.length !== 65 || raw[0] !== 0x04) {
    throw new Error('Clave pública P-256 inválida (65 bytes sin comprimir requeridos).');
  }
  const digest = await c.subtle.digest('SHA-256', raw);
  return bytesToHex(new Uint8Array(digest));
}

export async function generateIdentityKeyPair() {
  const c = getCrypto();
  const pair = await c.subtle.generateKey(
    { name: 'ECDSA', namedCurve: 'P-256' },
    true,
    ['sign', 'verify'],
  );
  const rawPub = new Uint8Array(await c.subtle.exportKey('raw', pair.publicKey));
  const publicB64 = bytesToBase64(rawPub);
  const fingerprint = await publicKeyFingerprint(rawPub);
  return {
    privateKey: pair.privateKey,
    publicKey: pair.publicKey,
    publicB64,
    fingerprint,
  };
}

export async function exportIdentityJwk(identity) {
  const c = getCrypto();
  const jwk = await c.subtle.exportKey('jwk', identity.privateKey);
  return { jwk, publicB64: identity.publicB64, fingerprint: identity.fingerprint };
}

export async function importIdentityJwk(saved) {
  const c = getCrypto();
  const privateKey = await c.subtle.importKey(
    'jwk',
    saved.jwk,
    { name: 'ECDSA', namedCurve: 'P-256' },
    true,
    ['sign'],
  );
  const publicB64 = saved.publicB64;
  const rawPub = base64ToBytes(publicB64);
  const publicKey = await c.subtle.importKey(
    'raw',
    rawPub,
    { name: 'ECDSA', namedCurve: 'P-256' },
    true,
    ['verify'],
  );
  const fingerprint = await publicKeyFingerprint(rawPub);
  return { privateKey, publicKey, publicB64, fingerprint };
}

export async function signP1363(privateKey, dataBytes) {
  const c = getCrypto();
  const sig = await c.subtle.sign({ name: 'ECDSA', hash: 'SHA-256' }, privateKey, dataBytes);
  return bytesToBase64(new Uint8Array(sig));
}

export async function verifyP1363(pubB64, dataBytes, sigB64) {
  try {
    const c = getCrypto();
    const rawPub = base64ToBytes(pubB64);
    const rawSig = base64ToBytes(sigB64);
    if (rawPub.length !== 65 || rawPub[0] !== 0x04 || rawSig.length !== 64) return false;
    const pubKey = await c.subtle.importKey(
      'raw',
      rawPub,
      { name: 'ECDSA', namedCurve: 'P-256' },
      false,
      ['verify'],
    );
    return await c.subtle.verify({ name: 'ECDSA', hash: 'SHA-256' }, pubKey, rawSig, dataBytes);
  } catch {
    return false;
  }
}

export async function deriveSessionKeys({
  sharedSecret,
  clientNonceBytes,
  hostNonceBytes,
  hostId,
  deviceId,
  connId,
}) {
  const c = getCrypto();
  const salt = new Uint8Array(await c.subtle.digest('SHA-256', concatBytes(clientNonceBytes, hostNonceBytes)));
  const info = encoder.encode(`${PROTOCOL_LABEL}|${hostId}|${deviceId}|${connId}`);
  const hkdfBase = await c.subtle.importKey('raw', sharedSecret, 'HKDF', false, ['deriveBits']);
  const okm = new Uint8Array(
    await c.subtle.deriveBits({ name: 'HKDF', hash: 'SHA-256', salt, info }, hkdfBase, 72 * 8),
  );
  const kC2h = await c.subtle.importKey('raw', okm.slice(0, 32), { name: 'AES-GCM' }, false, ['encrypt', 'decrypt']);
  const kH2c = await c.subtle.importKey('raw', okm.slice(32, 64), { name: 'AES-GCM' }, false, ['encrypt', 'decrypt']);
  return {
    kC2h,
    kH2c,
    ivC2h: okm.slice(64, 68),
    ivH2c: okm.slice(68, 72),
  };
}

export class E2EClientSession {
  constructor({ hostId, deviceId, connId, keys, role = 'client', maxAgeMs = MAX_SESSION_AGE_MS }) {
    this.hostId = hostId;
    this.deviceId = deviceId;
    this.connId = connId;
    this.role = role;
    this.maxAgeMs = maxAgeMs;
    this.createdAt = Date.now();
    this.sendDir = role === 'client' ? 'c2h' : 'h2c';
    this.recvDir = role === 'client' ? 'h2c' : 'c2h';
    this.sendKey = role === 'client' ? keys.kC2h : keys.kH2c;
    this.recvKey = role === 'client' ? keys.kH2c : keys.kC2h;
    this.sendIvPrefix = role === 'client' ? keys.ivC2h : keys.ivH2c;
    this.recvIvPrefix = role === 'client' ? keys.ivH2c : keys.ivC2h;
    this.sendSeq = 0;
    this.lastRecvSeq = 0;
  }

  isExpired(now = Date.now()) {
    return now - this.createdAt >= this.maxAgeMs;
  }

  async encryptJson(payload, now = Date.now()) {
    if (this.isExpired(now)) throw new Error('Sesión E2E caducada.');
    if (this.sendSeq >= MAX_SEQUENCE) throw new Error('Contador de secuencia agotado.');
    const c = getCrypto();
    const nextSeq = this.sendSeq + 1;
    const nonce = buildNonce(this.sendIvPrefix, nextSeq);
    const aad = buildFrameAad({
      hostId: this.hostId,
      deviceId: this.deviceId,
      connId: this.connId,
      dir: this.sendDir,
      seq: nextSeq,
    });
    const pt = encoder.encode(JSON.stringify(payload));
    const ctBuf = await c.subtle.encrypt(
      { name: 'AES-GCM', iv: nonce, additionalData: aad, tagLength: 128 },
      this.sendKey,
      pt,
    );
    this.sendSeq = nextSeq;
    return {
      v: PROTOCOL_VERSION,
      type: 'e2e_frame',
      host_id: this.hostId,
      device_id: this.deviceId,
      conn_id: this.connId,
      dir: this.sendDir,
      seq: nextSeq,
      ct: bytesToBase64(new Uint8Array(ctBuf)),
    };
  }

  async decryptEnvelope(envelope, now = Date.now()) {
    if (this.isExpired(now)) throw new Error('Sesión E2E caducada.');
    if (
      !envelope ||
      envelope.v !== PROTOCOL_VERSION ||
      envelope.type !== 'e2e_frame' ||
      envelope.host_id !== this.hostId ||
      envelope.device_id !== this.deviceId ||
      envelope.conn_id !== this.connId ||
      envelope.dir !== this.recvDir
    ) {
      throw new Error('Cabecera de sobre E2E inválida o manipulada.');
    }
    const seq = envelope.seq;
    if (!Number.isSafeInteger(seq) || seq < 1) {
      throw new Error('Secuencia de trama inválida.');
    }
    if (seq <= this.lastRecvSeq) {
      throw new Error(`Trama repetida o fuera de orden (seq=${seq} <= last=${this.lastRecvSeq}).`);
    }
    const c = getCrypto();
    const nonce = buildNonce(this.recvIvPrefix, seq);
    const aad = buildFrameAad({
      hostId: this.hostId,
      deviceId: this.deviceId,
      connId: this.connId,
      dir: this.recvDir,
      seq,
    });
    const ct = base64ToBytes(envelope.ct);
    const ptBuf = await c.subtle.decrypt(
      { name: 'AES-GCM', iv: nonce, additionalData: aad, tagLength: 128 },
      this.recvKey,
      ct,
    );
    // Avanzar anti-replay solo tras superar AES-256-GCM
    this.lastRecvSeq = seq;
    return JSON.parse(decoder.decode(ptBuf));
  }
}

export async function createClientHandshake({
  identity,
  hostId,
  deviceId,
  connId,
  expectedHostPubFp,
  mode = 'session',
  pairId = '',
}) {
  const c = getCrypto();
  const eph = await c.subtle.generateKey(
    { name: 'ECDH', namedCurve: 'P-256' },
    true,
    ['deriveBits'],
  );
  const clientEphPub = bytesToBase64(new Uint8Array(await c.subtle.exportKey('raw', eph.publicKey)));
  const clientNonceBytes = new Uint8Array(16);
  c.getRandomValues(clientNonceBytes);
  const clientNonce = bytesToBase64(clientNonceBytes);
  const clientIdentityPub = mode === 'pair' ? identity.publicB64 : '';

  const cTranscript = clientHelloTranscript({
    mode,
    hostId,
    deviceId,
    connId,
    clientEphPub,
    clientNonce,
    clientIdentityPub,
    pairId,
  });
  const clientSig = await signP1363(identity.privateKey, cTranscript);

  const payload = {
    step: 'client_hello',
    mode,
    client_eph_pub: clientEphPub,
    client_nonce: clientNonce,
    client_sig: clientSig,
  };
  if (mode === 'pair') {
    payload.client_identity_pub = clientIdentityPub;
    payload.pair_id = pairId;
  }

  const clientHello = {
    v: PROTOCOL_VERSION,
    type: 'e2e_handshake',
    host_id: hostId,
    device_id: deviceId,
    conn_id: connId,
    dir: 'c2h',
    payload,
  };

  async function processServerHello(envelope) {
    if (
      !envelope ||
      envelope.v !== PROTOCOL_VERSION ||
      envelope.type !== 'e2e_handshake' ||
      envelope.dir !== 'h2c' ||
      envelope.host_id !== hostId ||
      envelope.device_id !== deviceId ||
      envelope.conn_id !== connId
    ) {
      throw new Error('Sobre server_hello inválido.');
    }
    const p = envelope.payload || {};
    if (p.step !== 'server_hello') throw new Error('Se esperaba step=server_hello.');

    const actualFp = await publicKeyFingerprint(p.host_identity_pub);
    if (actualFp !== String(expectedHostPubFp || '').toLowerCase().trim()) {
      throw new Error('La huella de clave pública del host no coincide con la verificada en el QR.');
    }

    const sTranscript = serverHelloTranscript({
      mode,
      hostId,
      deviceId,
      connId,
      clientEphPub,
      clientNonce,
      hostIdentityPub: p.host_identity_pub,
      hostEphPub: p.host_eph_pub,
      hostNonce: p.host_nonce,
      pairId,
    });
    const ok = await verifyP1363(p.host_identity_pub, sTranscript, p.server_sig);
    if (!ok) throw new Error('Firma del host inválida en server_hello.');

    const hostNonceBytes = base64ToBytes(p.host_nonce);
    if (hostNonceBytes.length !== 16) throw new Error('host_nonce inválido.');
    const peerEphKey = await c.subtle.importKey(
      'raw',
      base64ToBytes(p.host_eph_pub),
      { name: 'ECDH', namedCurve: 'P-256' },
      false,
      [],
    );
    const sharedSecret = new Uint8Array(
      await c.subtle.deriveBits({ name: 'ECDH', public: peerEphKey }, eph.privateKey, 256),
    );
    const keys = await deriveSessionKeys({
      sharedSecret,
      clientNonceBytes,
      hostNonceBytes,
      hostId,
      deviceId,
      connId,
    });
    return new E2EClientSession({ hostId, deviceId, connId, keys, role: 'client' });
  }

  return { clientHello, processServerHello };
}
