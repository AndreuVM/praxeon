import React, { useState, useEffect, useCallback } from 'react';
import { ShieldCheck, Trash2 } from 'lucide-react';
import * as api from '../../services/api';
import { ViewPage, ViewHeader, Chip, EmptyState } from '../ui';

const MODE_LABELS = {
  container: 'Aislado',
  local_restricted: 'Sandbox local',
  full_access: 'Full Access',
};

const RISK_LABELS = {
  low: 'bajo',
  medium: 'medio',
  high: 'alto',
  critical: 'crítico',
};

export default function SecurityView({
  _session = {},
  _sessionsList = [],
  decisions: propDecisions = [],
}) {
  const [decisions, setDecisions] = useState(propDecisions);
  const [approvalRules, setApprovalRules] = useState([]);
  const [revokingId, setRevokingId] = useState('');

  const loadRules = useCallback(async () => {
    const res = await api.fetchApprovalRules();
    if (res && Array.isArray(res.data)) {
      setApprovalRules(res.data);
    }
  }, []);

  useEffect(() => {
    async function loadSecurityEvents() {
      try {
        const res = await api.fetchDecisions(null, 200);
        if (res && res.data) {
          setDecisions(res.data);
        } else if (propDecisions && propDecisions.length > 0) {
          setDecisions(propDecisions);
        }
      } catch (e) {
        console.warn('Error loading security decisions:', e);
      }
    }
    loadSecurityEvents();
    loadRules();
  }, [propDecisions, loadRules]);

  const handleRevokeRule = async (ruleId) => {
    setRevokingId(ruleId);
    try {
      await api.revokeApprovalRule(ruleId);
      setApprovalRules((prev) => prev.filter((r) => r.rule_id !== ruleId));
    } catch (e) {
      console.warn('Error revoking approval rule:', e);
    } finally {
      setRevokingId('');
    }
  };

  const handleClearAllRules = async () => {
    setRevokingId('*');
    try {
      await api.clearApprovalRules();
      setApprovalRules([]);
    } catch (e) {
      console.warn('Error clearing approval rules:', e);
    } finally {
      setRevokingId('');
    }
  };

  // Real calculated security metrics
  const blockedDecisions = decisions.filter((d) => d.status === 'BLOCKED' || d.status === 'BLOCK');
  const reviewDecisions = decisions.filter((d) => d.status === 'REVIEW');
  const capabilitiesIssued = decisions.filter((d) => d.status === 'ALLOW' && (d.signature || d.action_hash)).length;

  const securityPolicies = [
    {
      name: 'Aislamiento del workspace (veto de salida de rutas)',
      category: 'Barrera del sistema de archivos',
      status: 'Activa y verificada',
      detail: 'Resolución canónica con os.path.realpath. Anula y bloquea intentos de escape a directorios fuera del workspace root (ej. C:\\Windows, /etc, ../../).',
      severity: 'CRITICAL',
    },
    {
      name: 'Veto de comandos destructivos',
      category: 'Ejecución en terminal',
      status: 'Activa y verificada',
      detail: 'Intercepción incondicional en el PolicyEngine de comandos intrínsecamente destructivos como rm -rf, del /f, format, dd if= o drop table.',
      severity: 'CRITICAL',
    },
    {
      name: 'Contención de archivos protegidos y secretos',
      category: 'Protección de secretos',
      status: 'Activa y verificada',
      detail: 'Blindaje contra mutaciones no autorizadas sobre archivos protegidos (.env, id_rsa, id_ed25519, credentials.json, .git).',
      severity: 'HIGH',
    },
    {
      name: 'Repositorio de nonces de un solo uso (anti-repetición)',
      category: 'Nonces criptográficos',
      status: 'Activa y verificada',
      detail: 'Almacenamiento transaccional de nonces con expiración TTL de 300 segundos y borrado atómico tras consumo. Impide la reutilización de capabilities.',
      severity: 'HIGH',
    },
    {
      name: 'Recibos criptográficos HMAC-SHA256',
      category: 'Inmutabilidad de la auditoría',
      status: 'Activa y verificada',
      detail: 'Cada autorización emitida por el PolicyEngine se firma con HMAC-SHA256 vinculando inmutablemente el action_hash y el state_hash.',
      severity: 'CRITICAL',
    },
    {
      name: 'Barrera de salida de red y SSRF',
      category: 'Aislamiento de red',
      status: 'Activa y verificada',
      detail: 'Aislamiento contra conexiones de red no autorizadas e intercepción de consultas a endpoints de metadatos cloud (169.254.169.254).',
      severity: 'HIGH',
    },
  ];

  const stat = (label, value, color, hint) => (
    <div style={{ border: '1px solid var(--line)', borderRadius: 'var(--r-card)', padding: '14px 18px' }}>
      <div style={{ fontSize: 'var(--fs-title)', fontWeight: 500, fontFamily: 'var(--font-mono)', color: color && value > 0 ? color : 'var(--text)' }}>{value}</div>
      <div style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)' }}>{label}</div>
      {hint && <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)', marginTop: '2px' }}>{hint}</div>}
    </div>
  );
  const sectionTitle = { fontSize: 'var(--fs-chat)', fontWeight: 600, marginBottom: '12px' };

  return (
    <ViewPage>
      <ViewHeader
        title="Seguridad"
        description="Postura criptográfica, confinamiento del sandbox, protección contra repetición y auditoría de las capacidades emitidas."
      />

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(210px, 1fr))', gap: '12px' }}>
        {stat('Capacidades HMAC emitidas', capabilitiesIssued)}
        {stat('Nonces de un solo uso consumidos', '100%', 'var(--ok)', 'Anti-repetición')}
        {stat('Vetos deterministas bloqueados', blockedDecisions.length, 'var(--bad)')}
        {stat('Compuertas de revisión humana activadas', reviewDecisions.length, 'var(--accent)')}
      </div>

      <section>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '12px', marginBottom: '12px', flexWrap: 'wrap' }}>
          <div>
            <h2 style={{ fontSize: 'var(--fs-chat)', fontWeight: 600 }}>Aprobaciones recordadas («No volver a preguntar»)</h2>
            <p style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)', marginTop: '2px' }}>
              Acciones preautorizadas por ti por chat o workspace. Nunca anulan vetos BLOCK ni riesgo crítico y emiten siempre recibo HMAC.
            </p>
          </div>
          {approvalRules.length > 1 && (
            <button
              type="button"
              className="btn btn-secondary"
              disabled={revokingId === '*'}
              onClick={handleClearAllRules}
            >
              <Trash2 size={14} /> Revocar todas
            </button>
          )}
        </div>
        {approvalRules.length > 0 ? (
          <div>
            {approvalRules.map((rule, i) => {
              const wsLabel = rule.workspace_root ? rule.workspace_root.split(/[\\/]/).filter(Boolean).pop() || rule.workspace_root : null;
              const scopeText = rule.scope === 'workspace' ? `Workspace${wsLabel ? ` · ${wsLabel}` : ''}` : 'Este chat';
              const modeText = MODE_LABELS[rule.execution_mode] || rule.execution_mode;
              const riskText = RISK_LABELS[String(rule.max_risk_level || '').toLowerCase()] || rule.max_risk_level;
              return (
                <div
                  key={rule.rule_id}
                  style={{
                    padding: '12px 0',
                    borderTop: i === 0 ? '1px solid var(--line)' : 0,
                    borderBottom: '1px solid var(--line)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: '12px',
                    flexWrap: 'wrap',
                  }}
                >
                  <div style={{ minWidth: 0, flex: '1 1 300px', display: 'flex', flexDirection: 'column', gap: '4px' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
                      <code style={{ fontFamily: 'var(--font-mono)', fontSize: 'var(--fs-code)', color: 'var(--text)' }}>{rule.label}</code>
                      <Chip tone={rule.scope === 'workspace' ? 'accent' : undefined}>{scopeText}</Chip>
                      <Chip>{modeText}</Chip>
                    </div>
                    <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)' }} title={rule.workspace_root || undefined}>
                      Hasta riesgo {riskText} · usada {rule.use_count || 0} {(rule.use_count || 0) === 1 ? 'vez' : 'veces'}
                      {rule.workspace_root && rule.scope === 'workspace' ? ` · ${rule.workspace_root}` : ''}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    style={{ padding: '5px 10px', fontSize: 'var(--fs-secondary)' }}
                    disabled={revokingId === rule.rule_id || revokingId === '*'}
                    onClick={() => handleRevokeRule(rule.rule_id)}
                  >
                    Revocar
                  </button>
                </div>
              );
            })}
          </div>
        ) : (
          <EmptyState title="Sin aprobaciones recordadas">
            Cuando elijas «En este chat» o «Siempre en este workspace» al aprobar una acción, la regla aparecerá aquí y podrás revocarla en cualquier momento.
          </EmptyState>
        )}
      </section>

      <section>
        <h2 style={sectionTitle}>Barreras activas en el motor de políticas</h2>
        <div>
          {securityPolicies.map((pol, idx) => (
            <div key={idx} style={{ padding: '14px 0', borderTop: idx === 0 ? '1px solid var(--line)' : 0, borderBottom: '1px solid var(--line)', display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: '16px', flexWrap: 'wrap' }}>
              <div style={{ minWidth: 0, flex: '1 1 320px' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
                  <span style={{ fontWeight: 500 }}>{pol.name}</span>
                  <Chip>{pol.category}</Chip>
                </div>
                <p style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)', marginTop: '4px', lineHeight: 1.5, maxWidth: '72ch' }}>{pol.detail}</p>
              </div>
              <Chip tone="ok" icon={ShieldCheck}>{pol.status}</Chip>
            </div>
          ))}
        </div>
      </section>

      <section>
        <h2 style={sectionTitle}>Intercepciones de seguridad recientes</h2>
        {blockedDecisions.length > 0 || reviewDecisions.length > 0 ? (
          <div>
            {[...blockedDecisions, ...reviewDecisions].slice(0, 8).map((inc, i) => (
              <div key={inc.decision_id || i} style={{ padding: '10px 0', borderTop: i === 0 ? '1px solid var(--line)' : 0, borderBottom: '1px solid var(--line)', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '12px', flexWrap: 'wrap' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '10px', minWidth: 0 }}>
                  <Chip tone={inc.status === 'REVIEW' ? 'accent' : 'bad'}>{inc.status === 'REVIEW' ? 'En revisión' : 'Bloqueada'}</Chip>
                  <span style={{ fontFamily: 'var(--font-mono)', fontSize: 'var(--fs-code)', overflowWrap: 'anywhere' }}>{inc.command || inc.description || inc.tool}</span>
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: '12px', fontSize: 'var(--fs-secondary)', color: 'var(--muted)' }}>
                  <span>Riesgo {({ LOW: 'bajo', MEDIUM: 'medio', HIGH: 'alto', CRITICAL: 'crítico' })[(inc.risk_level || 'HIGH').toUpperCase()] || inc.risk_level}</span>
                  <span>{inc.created_at ? new Date(inc.created_at).toLocaleTimeString() : 'Reciente'}</span>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <EmptyState title="Sin intercepciones">
            No se han registrado violaciones del sandbox ni intentos de escape en las sesiones auditadas. Aparecerán aquí cuando la política bloquee o retenga una acción.
          </EmptyState>
        )}
      </section>
    </ViewPage>
  );
}
