import React from 'react';
import { renderToString } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import RemoteApp from './RemoteApp';
import RemotePairingView from './RemotePairingView';
import RemoteSessionsTab from './RemoteSessionsTab';
import RemoteChatTab from './RemoteChatTab';
import RemoteApprovalsTab from './RemoteApprovalsTab';
import { scopeCapabilities } from '../../utils/remotePolicy';

describe('RemoteApp y vistas móviles — smoke tests de renderizado', () => {
  it.each(['ver', 'controlar', 'total'])(
    'renderiza RemoteApp sin errores para alcance "%s"',
    (scope) => {
      const html = renderToString(
        React.createElement(RemoteApp, {
          authMe: {
            remote: true,
            device_id: 'dev_smoke_1',
            device_name: 'Móvil Test',
            remote_scope: scope,
          },
        }),
      );
      expect(html).toContain('PRAXEON');
      expect(html).toContain('Workspaces');
      expect(html).toContain('Sesiones');
      expect(html).toContain('Chat');
      expect(html).toContain('Aprobaciones');
    },
  );

  it('renderiza RemotePairingView sin errores', () => {
    const html = renderToString(React.createElement(RemotePairingView, {}));
    expect(html).toContain('Conectar con tu PRAXEON');
    expect(html).toContain('Emparejar dispositivo');
  });

  it('renderiza RemoteSessionsTab, RemoteChatTab y RemoteApprovalsTab sin errores', () => {
    const ws = { path: '/tmp/ws', name: 'Proyecto', exists: true };
    const caps = scopeCapabilities('total');

    const sessionsHtml = renderToString(
      React.createElement(RemoteSessionsTab, { workspace: ws, sessions: [], canControl: true }),
    );
    expect(sessionsHtml).toContain('Proyecto');

    const chatHtml = renderToString(
      React.createElement(RemoteChatTab, {
        session: { sessionId: 's-real-1', status: 'Completed', goal: 'Revisar tests' },
        selectedWorkspace: ws,
        caps,
        missionConfig: {},
        events: [
          { type: 'session.completed', payload: { summary: 'Todo correcto.' } },
          { type: 'action.proposed', node_id: 'n1', payload: { step: 1, tool: 'read_file', operation: '1. read_file' } },
        ],
        messages: [
          { id: 'u1', role: 'user', text: 'Revisar tests', time: '18:00' },
          {
            id: 'a1',
            role: 'assistant',
            status: 'completed',
            thoughts: [{ step: 1, nodeId: 'n1', tool: 'read_file', operation: '1. read_file', verdict: 'ALLOW' }],
            finalAnswer: 'Todo correcto.',
          },
        ],
      }),
    );
    expect(chatHtml).toContain('Revisar tests');
    expect(chatHtml).toContain('Todo correcto.');

    const approvalsHtml = renderToString(
      React.createElement(RemoteApprovalsTab, {
        pendingDecisions: [],
        workflowActions: { approvals: [], failedNodes: [] },
        caps,
      }),
    );
    expect(approvalsHtml).toContain('Aprobaciones pendientes');
  });
});
