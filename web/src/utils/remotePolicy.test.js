import { describe, expect, it } from 'vitest';
import {
  extractPairParam,
  extractPendingWorkflowActions,
  isDecisionFullAccess,
  isLoopbackHost,
  resolveAppShellMode,
  scopeCapabilities,
  wsStatusPresentation,
} from './remotePolicy';
import { parsePairingInput } from '../services/remoteApi';

describe('scopeCapabilities', () => {
  it('restringe correctamente ver, controlar y total', () => {
    expect(scopeCapabilities('ver')).toMatchObject({ canRead: true, canControl: false, canFullAccess: false });
    expect(scopeCapabilities('controlar')).toMatchObject({ canRead: true, canControl: true, canFullAccess: false });
    expect(scopeCapabilities('total')).toMatchObject({ canRead: true, canControl: true, canFullAccess: true });
    expect(scopeCapabilities('desconocido')).toMatchObject({ scope: 'ver', canControl: false, canFullAccess: false });
  });
});

describe('resolveAppShellMode', () => {
  it('bloquea siempre a la PWA móvil cuando el token es remoto, incluso en localhost', () => {
    expect(
      resolveAppShellMode({
        authState: 'authenticated',
        authMe: { remote: true, remote_scope: 'ver' },
        hostname: '127.0.0.1',
      }),
    ).toBe('remote-app');
  });

  it('muestra emparejamiento QR en orígenes externos no autenticados', () => {
    expect(
      resolveAppShellMode({
        authState: 'unauthenticated',
        authMe: null,
        hostname: 'mi-pc.tail1234.ts.net',
      }),
    ).toBe('remote-pair');
  });

  it('mantiene el escritorio intacto y sin retrasos en localhost sin parámetros móviles', () => {
    expect(resolveAppShellMode({ authState: 'loading', hostname: 'localhost' })).toBe('desktop');
    expect(resolveAppShellMode({ authState: 'unauthenticated', hostname: '127.0.0.1' })).toBe('desktop');
    expect(resolveAppShellMode({ authState: 'authenticated', authMe: { remote: false }, hostname: 'localhost' })).toBe('desktop');
  });

  it('admite ?pair=... y ?mode=mobile para emparejamiento directo o vista previa móvil', () => {
    expect(resolveAppShellMode({ authState: 'unauthenticated', hostname: 'localhost', search: '?pair=abc.def' })).toBe('remote-pair');
    expect(resolveAppShellMode({ authState: 'authenticated', authMe: { remote: false }, hostname: 'localhost', search: '?mode=mobile' })).toBe('remote-app');
    expect(resolveAppShellMode({ authState: 'paused', hostname: 'mi-pc.tail.ts.net' })).toBe('remote-paused');
  });

  it('identifica correctamente hosts loopback', () => {
    expect(isLoopbackHost('localhost')).toBe(true);
    expect(isLoopbackHost('127.0.0.1')).toBe(true);
    expect(isLoopbackHost('::1')).toBe(true);
    expect(isLoopbackHost('praxeon.tail.ts.net')).toBe(false);
    expect(extractPairParam('?pair=p1.s1', '')).toBe('p1.s1');
    expect(extractPairParam('', '#pair=p2.s2')).toBe('p2.s2');
  });
});

describe('parsePairingInput', () => {
  it('acepta JSON de QR, código manual <id>.<secreto> y URL con ?pair=', () => {
    const fromJson = parsePairingInput(JSON.stringify({ pair_id: 'pid_1', pair_secret: 'sec_1', scope: 'controlar', host_id: 'h1' }));
    expect(fromJson).toEqual({
      pair_id: 'pid_1',
      pair_secret: 'sec_1',
      manual_code: 'pid_1.sec_1',
      scope: 'controlar',
      host_id: 'h1',
    });

    const fromManual = parsePairingInput('  pid_2.sec_2  ');
    expect(fromManual).toEqual({ pair_id: 'pid_2', pair_secret: 'sec_2', manual_code: 'pid_2.sec_2' });

    const fromUrl = parsePairingInput('https://pc.tail.ts.net/?pair=pid_3.sec_3');
    expect(fromUrl).toEqual({ pair_id: 'pid_3', pair_secret: 'sec_3', manual_code: 'pid_3.sec_3' });

    const fromQueryPair = parsePairingInput('https://pc.tail.ts.net/?pair_id=pid_4&pair_secret=sec_4');
    expect(fromQueryPair).toEqual({ pair_id: 'pid_4', pair_secret: 'sec_4', manual_code: 'pid_4.sec_4' });
  });

  it('rechaza cadenas vacías o mal formadas', () => {
    expect(parsePairingInput('')).toBeNull();
    expect(parsePairingInput('sin_punto')).toBeNull();
    expect(parsePairingInput('con espacio.secreto')).toBeNull();
    expect(parsePairingInput('{json invalido}')).toBeNull();
  });
});

describe('extractPendingWorkflowActions e isDecisionFullAccess', () => {
  it('rastrea nodos en espera de aprobación y fallidos y los limpia al resolverse', () => {
    const events = [
      { sequence: 1, type: 'workflow.approval_requested', payload: { execution_id: 'wfx-1', node_id: 'n1', node_name: 'Deploy', prompt: '¿Desplegar?' } },
      { sequence: 2, type: 'workflow.approval_requested', payload: { execution_id: 'wfx-1', node_id: 'n2', node_name: 'Tests' } },
      { sequence: 3, type: 'workflow.approval_resolved', payload: { execution_id: 'wfx-1', node_id: 'n2' } },
      { sequence: 4, type: 'workflow.node_failed', payload: { execution_id: 'wfx-1', node_id: 'n3', node_name: 'Build', error: 'exit 1' } },
    ];
    const pending = extractPendingWorkflowActions(events, { sessionId: '1', execution_mode: 'full_access' });
    expect(pending.approvals).toHaveLength(1);
    expect(pending.approvals[0]).toMatchObject({ executionId: 'wfx-1', nodeId: 'n1', isFullAccess: true });
    expect(pending.failedNodes).toHaveLength(1);
    expect(pending.failedNodes[0]).toMatchObject({ executionId: 'wfx-1', nodeId: 'n3', isFullAccess: true });

    const afterDone = extractPendingWorkflowActions(
      [...events, { sequence: 5, type: 'workflow.node_resolved', payload: { execution_id: 'wfx-1', node_id: 'n3' } }],
      { sessionId: '1' },
    );
    expect(afterDone.failedNodes).toHaveLength(0);
  });

  it('detecta decisiones Full Access y formatea estados WS', () => {
    expect(isDecisionFullAccess({ execution_mode: 'full_access' }, {})).toBe(true);
    expect(isDecisionFullAccess({}, { execution_mode: 'full_access' })).toBe(true);
    expect(isDecisionFullAccess({ execution_mode: 'local_restricted' }, { execution_mode: 'local_restricted' })).toBe(false);
    expect(wsStatusPresentation('connected').label).toBe('En vivo');
    expect(wsStatusPresentation('paused').label).toBe('Pausado');
  });
});
