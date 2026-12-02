import React from 'react';
import { renderToString } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import RemoteApp from './RemoteApp';
import RemotePairingView from './RemotePairingView';
import RemoteSessionsTab from './RemoteSessionsTab';
import RemoteChatTab from './RemoteChatTab';
import RemoteApprovalsTab from './RemoteApprovalsTab';
import RemotePraxisTab from './RemotePraxisTab';
import ApprovalPopup from '../ApprovalPopup';
import PraxisView from '../views/PraxisView';
import { NAV_ITEMS } from '../Rail';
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
        pendingDecisions: [
          {
            nodeId: 'act_1',
            decisionId: 'd_1',
            tool: 'run_command',
            command: 'git push origin dev',
            riskLevel: 'HIGH',
            ruleSuggestion: { eligible: true, pattern: 'cmd:git push', label: 'run_command · git push' },
          },
        ],
        workflowActions: { approvals: [], failedNodes: [] },
        caps,
      }),
    );
    expect(approvalsHtml).toContain('Aprobaciones pendientes');
    expect(approvalsHtml).toContain('En este chat');
    expect(approvalsHtml).toContain('En este workspace');
    expect(approvalsHtml).toContain('run_command · git push');

    const popupEligible = renderToString(
      React.createElement(ApprovalPopup, {
        approvals: [
          {
            nodeId: 'act_1',
            decisionId: 'd_1',
            tool: 'run_command',
            command: 'git commit -m "fix"',
            riskLevel: 'MEDIUM',
            ruleSuggestion: { eligible: true, pattern: 'cmd:git commit', label: 'run_command · git commit' },
          },
        ],
      }),
    );
    expect(popupEligible).toContain('En este chat');
    expect(popupEligible).toContain('Siempre en este workspace');
    expect(popupEligible).toContain('run_command · git commit');

    const popupIneligible = renderToString(
      React.createElement(ApprovalPopup, {
        approvals: [
          {
            nodeId: 'act_2',
            decisionId: 'd_2',
            tool: 'run_command',
            command: 'cat .env',
            riskLevel: 'HIGH',
            ruleSuggestion: { eligible: false, pattern: '', label: 'run_command', reason: 'Acceso a recurso sensible' },
          },
        ],
      }),
    );
    expect(popupIneligible).not.toContain('Siempre en este workspace');
    expect(popupIneligible).toContain('Confirmación obligatoria cada vez');

    expect(NAV_ITEMS.some((i) => i.id === 'praxis')).toBe(true);
    const praxisViewHtml = renderToString(React.createElement(PraxisView, { workspace: { path: '/ws/demo', name: 'demo' } }));
    expect(praxisViewHtml).toContain('Praxis');
    expect(praxisViewHtml).toContain('Nuevo Praxis');

    const remotePraxisHtml = renderToString(
      React.createElement(RemotePraxisTab, {
        selectedWorkspace: { path: '/ws/demo', name: 'demo' },
        caps,
      }),
    );
    expect(remotePraxisHtml).toContain('Praxis');
    expect(remotePraxisHtml).toContain('Nuevo');
  });
});
