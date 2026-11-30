import { describe, expect, it } from 'vitest';
import {
  approvalNotificationTag,
  describeApprovalEventForNotification,
  extractPushSubscriptionPayload,
  isApprovalResolvedEvent,
  parseApprovalNotificationIntent,
  uint8ArrayToBase64Url,
  urlBase64ToUint8Array,
} from './mobileNotifications';

describe('mobileNotifications', () => {
  it('convierte claves VAPID entre base64url y Uint8Array sin perder bytes', () => {
    const raw = new Uint8Array([4, 1, 2, 3, 250, 251, 252, 253, 254, 255]);
    const encoded = uint8ArrayToBase64Url(raw);
    expect(encoded).not.toContain('=');
    expect(Array.from(urlBase64ToUint8Array(encoded))).toEqual(Array.from(raw));
  });

  it('extrae endpoint y claves p256dh/auth desde PushSubscription o JSON', () => {
    const sub = {
      endpoint: 'https://fcm.googleapis.com/fcm/send/abc',
      toJSON: () => ({
        endpoint: 'https://fcm.googleapis.com/fcm/send/abc',
        keys: { p256dh: 'BTestKey', auth: 'AuthSecret' },
      }),
    };
    expect(extractPushSubscriptionPayload(sub)).toEqual({
      endpoint: 'https://fcm.googleapis.com/fcm/send/abc',
      keys: { p256dh: 'BTestKey', auth: 'AuthSecret' },
    });
    expect(extractPushSubscriptionPayload({ endpoint: 'https://x' })).toBeNull();
  });

  it('interpreta parámetros de enlace profundo desde notificación', () => {
    expect(parseApprovalNotificationIntent('?tab=approvals&session=s-abc123')).toEqual({
      tab: 'approvals',
      sessionId: 's-abc123',
    });
    expect(parseApprovalNotificationIntent('?tab=invalida&session=s-1')).toEqual({
      tab: null,
      sessionId: 's-1',
    });
  });

  it('construye avisos y etiquetas deterministas para aprobaciones y workflows', () => {
    const ev = {
      type: 'approval.requested',
      session_id: 's-123',
      node_id: 'act_4',
      decision_id: 'd_4',
      payload: { reasons: ['Acceso a red'], risk_level: 'HIGH' },
    };
    const notice = describeApprovalEventForNotification(ev);
    expect(notice).toMatchObject({
      tag: 'praxeon-approval-s-123-act_4',
      url: '/?tab=approvals&session=s-123',
      sessionId: 's-123',
      nodeId: 'act_4',
      decisionId: 'd_4',
    });
    expect(notice.body).toContain('Acceso a red');
    expect(notice.body).toContain('HIGH');

    const wfTag = approvalNotificationTag({ sessionId: 'wfx-s-9', nodeId: 'gate_1' });
    expect(wfTag).toBe('praxeon-approval-s-9-gate_1');
    expect(isApprovalResolvedEvent({ type: 'approval.completed' })).toBe(true);
    expect(isApprovalResolvedEvent({ type: 'action.proposed' })).toBe(false);
  });
});
