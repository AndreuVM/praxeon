/**
 * Transporte multiplexado HTTP + WebSocket sobre túnel E2E `praxeon-relay/1` (AR-09 · AR-10 · RM-004).
 *
 * Permite que la PWA móvil se comunique con el escritorio a través del relay autoalojado ciego:
 * - Establece el handshake efímero ECDH/ECDSA P-256 verificando `host_pub_fp`.
 * - Cifra cada petición HTTP (`http_req`/`http_res`) y cada canal WebSocket (`ws_open`/`ws_frame`/`ws_close`)
 *   con AES-256-GCM y contadores monótonos por dirección.
 * - Soporta emparejamiento inicial sobre el relay (`pairOverRelay`) sin exponer jamás `pair_secret` ni `remote_operator_token`.
 */

import {
  PROTOCOL_VERSION,
  base64ToBytes,
  bytesToBase64,
  createClientHandshake,
  generateIdentityKeyPair,
} from './relayE2E';

function randomOpaqueId(prefix) {
  const bytes = new Uint8Array(12);
  globalThis.crypto.getRandomValues(bytes);
  let hex = '';
  for (let i = 0; i < bytes.length; i += 1) hex += bytes[i].toString(16).padStart(2, '0');
  return `${prefix}_${hex}`;
}

function toRelayWsUrl(relayUrl, path = '/ws/client') {
  const clean = String(relayUrl || '').trim().replace(/\/+$/, '');
  if (!clean) throw new Error('relay_url no configurada.');
  if (clean.startsWith('ws://') || clean.startsWith('wss://')) {
    return clean.endsWith(path) ? clean : `${clean}${path}`;
  }
  if (clean.startsWith('https://')) return `wss://${clean.slice(8)}${path}`;
  if (clean.startsWith('http://')) return `ws://${clean.slice(7)}${path}`;
  return `wss://${clean}${path}`;
}

/**
 * Empareja un dispositivo móvil nuevo a través del relay ciego usando el QR del escritorio.
 * `pair_secret` y `remote_operator_token` viajan exclusivamente dentro de AES-256-GCM.
 */
export async function pairOverRelay({
  relayUrl,
  hostId,
  hostPubFp,
  pairId,
  pairSecret,
  deviceName = 'Dispositivo móvil',
  WebSocketCtor = globalThis.WebSocket,
}) {
  const identity = await generateIdentityKeyPair();
  const tempDeviceId = `pair_${String(pairId).replace(/[^A-Za-z0-9_-]/g, '')}`.slice(0, 64);
  const connId = randomOpaqueId('conn');
  const wsUrl = toRelayWsUrl(relayUrl, '/ws/client');

  return await new Promise((resolve, reject) => {
    const ws = new WebSocketCtor(wsUrl);
    let handshake = null;
    let session = null;
    let settled = false;

    const fail = (err) => {
      if (settled) return;
      settled = true;
      try { ws.close(); } catch { /* noop */ }
      reject(err instanceof Error ? err : new Error(String(err)));
    };
    const finish = (val) => {
      if (settled) return;
      settled = true;
      try { ws.close(); } catch { /* noop */ }
      resolve(val);
    };

    ws.onopen = () => {
      ws.send(JSON.stringify({
        v: PROTOCOL_VERSION,
        type: 'attach_client',
        host_id: hostId,
        device_id: tempDeviceId,
        conn_id: connId,
      }));
    };

    ws.onmessage = async (event) => {
      try {
        const msg = JSON.parse(event.data);
        if (msg.type === 'error') {
          fail(new Error(msg.detail || msg.code || 'Error del relay durante el emparejamiento.'));
          return;
        }
        if (msg.type === 'e2e_close') {
          fail(new Error(msg.reason || 'Emparejamiento rechazado o cerrado por el escritorio.'));
          return;
        }
        if (msg.type === 'attached') {
          handshake = await createClientHandshake({
            identity,
            hostId,
            deviceId: tempDeviceId,
            connId,
            expectedHostPubFp: hostPubFp,
            mode: 'pair',
            pairId,
          });
          ws.send(JSON.stringify(handshake.clientHello));
          return;
        }
        if (msg.type === 'e2e_handshake' && handshake && !session) {
          session = await handshake.processServerHello(msg);
          const reqFrame = await session.encryptJson({
            op: 'pair_complete',
            pair_id: pairId,
            pair_secret: pairSecret,
            device_name: deviceName,
          });
          ws.send(JSON.stringify(reqFrame));
          return;
        }
        if (msg.type === 'e2e_frame' && session) {
          const inner = await session.decryptEnvelope(msg);
          if (inner.op === 'pair_result') {
            if (!inner.ok) {
              fail(new Error(inner.detail || 'Emparejamiento rechazado por el escritorio.'));
              return;
            }
            finish({
              ...inner.data,
              identity,
              relayUrl,
              hostId,
              hostPubFp,
            });
          }
        }
      } catch (err) {
        fail(err);
      }
    };

    ws.onerror = () => fail(new Error('Error de conexión WebSocket con el relay.'));
    ws.onclose = (ev) => {
      if (!settled) fail(new Error(ev?.reason || `Conexión cerrada por el relay (${ev?.code || 'unknown'}).`));
    };
  });
}

/**
 * Canal persistente E2E de un dispositivo emparejado sobre el relay ciego.
 * Multiplexa llamadas HTTP (`request`) y streams WebSocket (`openStream`) sobre una sola conexión WSS cifrada.
 */
export class RelayTunnelClient {
  constructor({
    relayUrl,
    hostId,
    hostPubFp,
    deviceId,
    identity,
    WebSocketCtor = globalThis.WebSocket,
    onStatusChange = null,
  }) {
    this.relayUrl = relayUrl;
    this.hostId = hostId;
    this.hostPubFp = hostPubFp;
    this.deviceId = deviceId;
    this.identity = identity;
    this.WebSocketCtor = WebSocketCtor;
    this.onStatusChange = onStatusChange;

    this.ws = null;
    this.session = null;
    this.connId = null;
    this.readyPromise = null;
    this.pendingHttp = new Map();
    this.streams = new Map();
    this.closedManually = false;
    this.sendChain = Promise.resolve();
  }

  connect() {
    if (this.session && this.ws && this.ws.readyState === 1) {
      return Promise.resolve(this.session);
    }
    if (this.readyPromise) return this.readyPromise;
    this.closedManually = false;
    const connId = randomOpaqueId('conn');
    this.connId = connId;
    const wsUrl = toRelayWsUrl(this.relayUrl, '/ws/client');

    this.readyPromise = new Promise((resolve, reject) => {
      const ws = new this.WebSocketCtor(wsUrl);
      this.ws = ws;
      let handshake = null;
      let resolved = false;
      this.onStatusChange?.('connecting');

      const rejectReady = (err) => {
        if (!resolved) {
          resolved = true;
          this.readyPromise = null;
          reject(err instanceof Error ? err : new Error(String(err)));
        }
      };

      ws.onopen = () => {
        ws.send(JSON.stringify({
          v: PROTOCOL_VERSION,
          type: 'attach_client',
          host_id: this.hostId,
          device_id: this.deviceId,
          conn_id: connId,
        }));
      };

      ws.onmessage = async (event) => {
        try {
          const msg = JSON.parse(event.data);
          if (msg.type === 'error') {
            rejectReady(new Error(msg.detail || msg.code || 'Error del relay'));
            return;
          }
          if (msg.type === 'e2e_close') {
            const reason = msg.reason || 'Sesión E2E cerrada por el escritorio.';
            this.session = null;
            rejectReady(new Error(reason));
            try { ws.close(1008, reason.slice(0, 100)); } catch { /* noop */ }
            return;
          }
          if (msg.type === 'attached') {
            handshake = await createClientHandshake({
              identity: this.identity,
              hostId: this.hostId,
              deviceId: this.deviceId,
              connId,
              expectedHostPubFp: this.hostPubFp,
              mode: 'session',
            });
            ws.send(JSON.stringify(handshake.clientHello));
            return;
          }
          if (msg.type === 'e2e_handshake' && handshake && !this.session) {
            this.session = await handshake.processServerHello(msg);
            resolved = true;
            this.onStatusChange?.('connected');
            resolve(this.session);
            return;
          }
          if (msg.type === 'e2e_frame' && this.session) {
            const inner = await this.session.decryptEnvelope(msg);
            this._handleDecrypted(inner);
          }
        } catch (err) {
          rejectReady(err);
          this.onStatusChange?.('error', err);
        }
      };

      ws.onerror = () => {
        rejectReady(new Error('Error en la conexión con el relay.'));
      };

      ws.onclose = (ev) => {
        const reason = ev?.reason || 'Desconectado del relay';
        this.session = null;
        this.readyPromise = null;
        this.onStatusChange?.('disconnected', { code: ev?.code, reason });
        for (const [, pending] of this.pendingHttp) {
          pending.reject(new Error(reason));
        }
        this.pendingHttp.clear();
        for (const [, stream] of this.streams) {
          stream.onClose?.(ev?.code || 1006, reason);
        }
        this.streams.clear();
        rejectReady(new Error(reason));
      };
    });

    return this.readyPromise;
  }

  _sendEncrypted(payload) {
    // Serializar cifrado y envío para garantizar orden estricto de `seq` en el cable
    const run = async () => {
      const sess = await this.connect();
      const frame = await sess.encryptJson(payload);
      if (!this.ws || this.ws.readyState !== 1) {
        throw new Error('Túnel E2E no conectado.');
      }
      this.ws.send(JSON.stringify(frame));
    };
    this.sendChain = this.sendChain.then(run, run);
    return this.sendChain;
  }

  _handleDecrypted(inner) {
    const op = inner?.op;
    if (op === 'http_res') {
      const pending = this.pendingHttp.get(inner.id);
      if (!pending) return;
      this.pendingHttp.delete(inner.id);
      const bodyBytes = inner.body_b64 ? base64ToBytes(inner.body_b64) : new Uint8Array(0);
      const headers = new Headers(inner.headers || {});
      pending.resolve(new Response(bodyBytes, { status: inner.status || 200, headers }));
      return;
    }
    if (op === 'ws_opened') {
      this.streams.get(inner.stream_id)?.onOpen?.();
      return;
    }
    if (op === 'ws_frame') {
      this.streams.get(inner.stream_id)?.onMessage?.(inner.text);
      return;
    }
    if (op === 'ws_close') {
      const st = this.streams.get(inner.stream_id);
      if (st) {
        this.streams.delete(inner.stream_id);
        st.onClose?.(inner.code || 1000, inner.reason || '');
      }
    }
  }

  async request(url, init = {}) {
    await this.connect();
    const parsed = new URL(url, 'https://praxeon.local');
    const reqId = randomOpaqueId('req');
    const hdrObj = {};
    const h = new Headers(init.headers || {});
    h.forEach((v, k) => { hdrObj[k] = v; });

    let bodyB64 = '';
    if (init.body !== undefined && init.body !== null) {
      if (typeof init.body === 'string') {
        bodyB64 = bytesToBase64(new TextEncoder().encode(init.body));
      } else if (init.body instanceof Uint8Array) {
        bodyB64 = bytesToBase64(init.body);
      } else if (typeof init.body.arrayBuffer === 'function') {
        bodyB64 = bytesToBase64(new Uint8Array(await init.body.arrayBuffer()));
      }
    }

    return await new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (this.pendingHttp.delete(reqId)) {
          reject(new Error('Tiempo agotado esperando respuesta E2E del escritorio.'));
        }
      }, 30000);
      this.pendingHttp.set(reqId, {
        resolve: (res) => { clearTimeout(timer); resolve(res); },
        reject: (err) => { clearTimeout(timer); reject(err); },
      });
      this._sendEncrypted({
        op: 'http_req',
        id: reqId,
        method: String(init.method || 'GET').toUpperCase(),
        path: parsed.pathname,
        query: parsed.search.replace(/^\?/, ''),
        headers: hdrObj,
        body_b64: bodyB64,
      }).catch((err) => {
        if (this.pendingHttp.delete(reqId)) {
          clearTimeout(timer);
          reject(err);
        }
      });
    });
  }

  openStream(pathWithQuery, { onOpen, onMessage, onClose } = {}) {
    const streamId = randomOpaqueId('ws');
    const parsed = new URL(pathWithQuery, 'https://praxeon.local');
    this.streams.set(streamId, { onOpen, onMessage, onClose });
    this._sendEncrypted({
      op: 'ws_open',
      stream_id: streamId,
      path: parsed.pathname,
      query: parsed.search.replace(/^\?/, ''),
    }).catch((err) => {
      this.streams.delete(streamId);
      onClose?.(1006, err?.message || 'Error abriendo stream E2E');
    });

    return {
      send: (text) => {
        const msg = typeof text === 'string' ? text : JSON.stringify(text);
        return this._sendEncrypted({ op: 'ws_frame', stream_id: streamId, text: msg });
      },
      close: (code = 1000, reason = '') => {
        this.streams.delete(streamId);
        this._sendEncrypted({ op: 'ws_close', stream_id: streamId, code, reason }).catch(() => {});
      },
    };
  }

  close() {
    this.closedManually = true;
    this.session = null;
    this.readyPromise = null;
    if (this.ws) {
      try { this.ws.close(1000, 'client_close'); } catch { /* noop */ }
      this.ws = null;
    }
  }
}
