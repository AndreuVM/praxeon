import { describe, expect, it } from 'vitest';
import {
  E2EClientSession,
  createClientHandshake,
  deriveSessionKeys,
  exportIdentityJwk,
  generateIdentityKeyPair,
  importIdentityJwk,
  publicKeyFingerprint,
  signP1363,
  verifyP1363,
} from './relayE2E';

describe('relayE2E — Web Crypto praxeon-relay/1 (AR-09)', () => {
  it('genera identidad P-256, exporta/importa JWK y firma/verifica IEEE P1363', async () => {
    const id = await generateIdentityKeyPair();
    expect(id.fingerprint).toMatch(/^[0-9a-f]{64}$/);
    expect(await publicKeyFingerprint(id.publicB64)).toBe(id.fingerprint);

    const exported = await exportIdentityJwk(id);
    const restored = await importIdentityJwk(exported);
    expect(restored.fingerprint).toBe(id.fingerprint);
    expect(restored.publicB64).toBe(id.publicB64);

    const data = new TextEncoder().encode('mensaje-de-prueba-e2e');
    const sig = await signP1363(restored.privateKey, data);
    expect(await verifyP1363(id.publicB64, data, sig)).toBe(true);
    expect(await verifyP1363(id.publicB64, new TextEncoder().encode('alterado'), sig)).toBe(false);
  });

  it('cifra y descifra AES-256-GCM, rechaza AAD manipulado y bloquea replay/reordenación', async () => {
    const shared = new Uint8Array(32).fill(0x5a);
    const cNonce = new Uint8Array(16).fill(0x11);
    const hNonce = new Uint8Array(16).fill(0x22);

    const keysClient = await deriveSessionKeys({
      sharedSecret: shared,
      clientNonceBytes: cNonce,
      hostNonceBytes: hNonce,
      hostId: 'host_12345678',
      deviceId: 'dev_12345678',
      connId: 'conn_12345678',
    });
    const keysHost = await deriveSessionKeys({
      sharedSecret: shared,
      clientNonceBytes: cNonce,
      hostNonceBytes: hNonce,
      hostId: 'host_12345678',
      deviceId: 'dev_12345678',
      connId: 'conn_12345678',
    });

    const clientSess = new E2EClientSession({
      hostId: 'host_12345678',
      deviceId: 'dev_12345678',
      connId: 'conn_12345678',
      keys: keysClient,
      role: 'client',
    });
    const hostSess = new E2EClientSession({
      hostId: 'host_12345678',
      deviceId: 'dev_12345678',
      connId: 'conn_12345678',
      keys: keysHost,
      role: 'host',
    });

    const f1 = await clientSess.encryptJson({ op: 'http_req', path: '/v1/auth/me' });
    const f2 = await clientSess.encryptJson({ op: 'http_req', path: '/v1/sessions' });
    expect(f1.seq).toBe(1);
    expect(f2.seq).toBe(2);
    expect(f1.ct).not.toContain('sessions');

    // AAD manipulado (p. ej. relay cambia seq o device_id) -> falla
    await expect(hostSess.decryptEnvelope({ ...f1, seq: 99 })).rejects.toThrow();
    await expect(hostSess.decryptEnvelope({ ...f1, device_id: 'dev_otro1234' })).rejects.toThrow();
    // El fallo anterior NO avanzó lastRecvSeq, así que f1 legítimo sigue funcionando
    expect(await hostSess.decryptEnvelope(f1)).toEqual({ op: 'http_req', path: '/v1/auth/me' });
    // Replay de f1 rechazado estrictamente
    await expect(hostSess.decryptEnvelope(f1)).rejects.toThrow(/repetida/i);
    // f2 legítimo aceptado
    expect(await hostSess.decryptEnvelope(f2)).toEqual({ op: 'http_req', path: '/v1/sessions' });
  });

  it('rechaza server_hello con huella host_pub_fp incorrecta (defensa MITM)', async () => {
    const clientId = await generateIdentityKeyPair();
    const attackerId = await generateIdentityKeyPair();
    const hs = await createClientHandshake({
      identity: clientId,
      hostId: 'host_12345678',
      deviceId: 'dev_12345678',
      connId: 'conn_12345678',
      expectedHostPubFp: '0'.repeat(64),
      mode: 'session',
    });

    await expect(
      hs.processServerHello({
        v: 1,
        type: 'e2e_handshake',
        host_id: 'host_12345678',
        device_id: 'dev_12345678',
        conn_id: 'conn_12345678',
        dir: 'h2c',
        payload: {
          step: 'server_hello',
          host_identity_pub: attackerId.publicB64,
          host_eph_pub: attackerId.publicB64,
          host_nonce: 'AAAAAAAAAAAAAAAAAAAAAA==',
          server_sig: 'A'.repeat(86) + '==',
        },
      }),
    ).rejects.toThrow(/huella/i);
  });
});
