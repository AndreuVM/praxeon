import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  Check,
  Copy,
  Pause,
  Play,
  QrCode,
  RefreshCw,
  ShieldAlert,
  Smartphone,
  Trash2,
  X,
} from 'lucide-react';
import {
  fetchRemoteAudit,
  fetchRemoteDevices,
  fetchRemoteStatus,
  pauseRemoteAccess,
  resumeRemoteAccess,
  revokeAllRemoteDevices,
  revokeRemoteDevice,
  startRemotePairing,
} from '../services/remoteApi';
import { confirmDialog } from './Dialogs';
import { generateQrSvgPath } from '../utils/qrCode';
import { scopeCapabilities } from '../utils/remotePolicy';

const PUBLIC_URL_KEY = 'praxeon_remote_public_url';

const cardStyle = {
  backgroundColor: 'var(--surface)',
  borderRadius: '9px',
  border: '1px solid var(--line)',
  padding: '20px',
  display: 'flex',
  flexDirection: 'column',
  gap: '16px',
};

const inputStyle = {
  width: '100%',
  padding: '9px 12px',
  borderRadius: '9px',
  backgroundColor: 'var(--bg)',
  border: '1px solid var(--line)',
  color: 'var(--text)',
  fontSize: '12.5px',
  outline: 'none',
  boxSizing: 'border-box',
};

function loadSavedPublicUrl() {
  try {
    return typeof window !== 'undefined' ? window.localStorage.getItem(PUBLIC_URL_KEY) || '' : '';
  } catch {
    return '';
  }
}

function savePublicUrl(url) {
  try {
    if (typeof window !== 'undefined') {
      const clean = String(url || '').trim();
      if (clean) window.localStorage.setItem(PUBLIC_URL_KEY, clean);
      else window.localStorage.removeItem(PUBLIC_URL_KEY);
    }
  } catch {
    // ignorar cuota
  }
}

function formatEpoch(ts) {
  if (!ts) return '—';
  try {
    const ms = Number(ts) > 1e12 ? Number(ts) : Number(ts) * 1000;
    const d = new Date(ms);
    if (Number.isNaN(d.getTime())) return '—';
    return d.toLocaleString([], { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' });
  } catch {
    return '—';
  }
}

function formatCountdown(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${m}:${String(rem).padStart(2, '0')}`;
}

function buildQrContent(challenge, publicUrl) {
  if (!challenge) return { text: '', mode: 'json', deepLink: null };
  const base = String(publicUrl || '').trim().replace(/\/+$/, '');
  if (base && /^https?:\/\//i.test(base) && challenge.manual_code) {
    const deepLink = `${base}/?pair=${encodeURIComponent(challenge.manual_code)}`;
    return { text: deepLink, mode: 'url', deepLink };
  }
  const raw = challenge.qr_payload ? JSON.stringify(challenge.qr_payload) : challenge.manual_code || '';
  return { text: raw, mode: 'json', deepLink: null };
}

/**
 * Panel de gobierno de acceso remoto en el escritorio (AR-06 · RM-006).
 * Solo funciona desde el escritorio local (`require_local_operator` en backend):
 * - Estado del host y botón «Pausar / Reanudar acceso remoto».
 * - Generador de QR SVG y código manual de un solo uso con selector de alcance (ver/controlar/total).
 * - Lista de dispositivos emparejados con último uso y revocación individual o masiva.
 * - Auditoría remota reciente (sin secretos ni payloads).
 */
export default function RemoteAccessPanel() {
  const [status, setStatus] = useState(null);
  const [devices, setDevices] = useState([]);
  const [includeRevoked, setIncludeRevoked] = useState(false);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState(null);

  // Estado del generador QR
  const [scope, setScope] = useState('controlar');
  const [confirmTotal, setConfirmTotal] = useState(false);
  const [deviceHint, setDeviceHint] = useState('');
  const [ttlSeconds, setTtlSeconds] = useState(120);
  const [publicUrl, setPublicUrl] = useState(loadSavedPublicUrl);
  const [challenge, setChallenge] = useState(null);
  const [remainingSec, setRemainingSec] = useState(0);
  const [copiedField, setCopiedField] = useState('');

  // Auditoría
  const [auditEntries, setAuditEntries] = useState([]);
  const [auditLoaded, setAuditLoaded] = useState(false);
  const [auditLoading, setAuditLoading] = useState(false);

  const loadAll = useCallback(async (withRevoked = includeRevoked) => {
    setLoading(true);
    try {
      const [st, devs] = await Promise.all([
        fetchRemoteStatus(),
        fetchRemoteDevices(withRevoked),
      ]);
      setStatus(st);
      setDevices(devs);
    } catch (err) {
      setFeedback({ ok: false, text: err?.message || 'No se pudo consultar el estado del acceso remoto.' });
    } finally {
      setLoading(false);
    }
  }, [includeRevoked]);

  useEffect(() => {
    loadAll(includeRevoked);
  }, [loadAll, includeRevoked]);

  // Cuenta atrás del reto QR activo y detección automática de emparejamiento completado
  useEffect(() => {
    if (!challenge?.expires_at) return undefined;
    const initialCount = devices.filter((d) => !d.revoked_at).length;

    const tick = () => {
      const left = Math.max(0, Math.ceil(Number(challenge.expires_at) - Date.now() / 1000));
      setRemainingSec(left);
      if (left <= 0) {
        setChallenge(null);
      }
    };
    tick();
    const timer = setInterval(tick, 1000);

    const poll = setInterval(async () => {
      try {
        const [st, devs] = await Promise.all([fetchRemoteStatus(), fetchRemoteDevices(includeRevoked)]);
        setStatus(st);
        setDevices(devs);
        const nowCount = devs.filter((d) => !d.revoked_at).length;
        if (nowCount > initialCount) {
          setChallenge(null);
          setFeedback({ ok: true, text: 'Nuevo dispositivo emparejado correctamente.' });
        }
      } catch {
        // ignorar fallo puntual de sondeo
      }
    }, 3000);

    return () => {
      clearInterval(timer);
      clearInterval(poll);
    };
  }, [challenge, includeRevoked]); // eslint-disable-line react-hooks/exhaustive-deps

  const qrContent = useMemo(() => buildQrContent(challenge, publicUrl), [challenge, publicUrl]);
  const qrSvg = useMemo(() => {
    if (!qrContent.text) return null;
    try {
      return generateQrSvgPath(qrContent.text, 4);
    } catch {
      return null;
    }
  }, [qrContent.text]);

  const handleTogglePause = async () => {
    if (!status) return;
    setBusy(true);
    setFeedback(null);
    try {
      if (status.paused) {
        await resumeRemoteAccess();
        setFeedback({ ok: true, text: 'Acceso remoto reanudado. Los dispositivos emparejados ya pueden reconectar.' });
      } else {
        const res = await pauseRemoteAccess();
        setChallenge(null);
        setFeedback({
          ok: true,
          text: `Acceso remoto pausado${res?.disconnected_ws ? ` (${res.disconnected_ws} WebSocket(s) remoto(s) cerrado(s))` : ''}.`,
        });
      }
      await loadAll();
    } catch (err) {
      setFeedback({ ok: false, text: err?.message || 'No se pudo cambiar el estado de pausa.' });
    } finally {
      setBusy(false);
    }
  };

  const handleStartPairing = async () => {
    setBusy(true);
    setFeedback(null);
    try {
      savePublicUrl(publicUrl);
      const data = await startRemotePairing({
        scope,
        deviceName: deviceHint.trim() || null,
        ttlSeconds: Number(ttlSeconds) || 120,
        confirmTotal: scope === 'total' && confirmTotal,
      });
      setChallenge(data);
      setRemainingSec(data.ttl_seconds || Number(ttlSeconds) || 120);
      setFeedback({ ok: true, text: `Código de emparejamiento (${scope}) generado. Válido para un único dispositivo.` });
    } catch (err) {
      setFeedback({ ok: false, text: err?.message || 'No se pudo generar el reto de emparejamiento.' });
    } finally {
      setBusy(false);
    }
  };

  const handleRevokeOne = async (dev) => {
    const ok = await confirmDialog(
      `¿Revocar el dispositivo «${dev.name}» (${dev.scope})? Se cerrarán sus sesiones WebSocket al instante y tendrá que volver a emparejarse.`,
      { title: 'Revocar dispositivo remoto', confirmLabel: 'Revocar', danger: true },
    );
    if (!ok) return;
    setBusy(true);
    try {
      const res = await revokeRemoteDevice(dev.device_id);
      setFeedback({
        ok: true,
        text: `Dispositivo «${dev.name}» revocado${res?.disconnected_ws ? ` (${res.disconnected_ws} WS cerrado(s))` : ''}.`,
      });
      await loadAll();
    } catch (err) {
      setFeedback({ ok: false, text: err?.message || 'No se pudo revocar el dispositivo.' });
    } finally {
      setBusy(false);
    }
  };

  const handleRevokeAll = async () => {
    const ok = await confirmDialog(
      '¿Revocar TODOS los dispositivos remotos emparejados? Ningún móvil podrá volver a conectarse hasta escanear un nuevo QR en este escritorio.',
      { title: 'Revocar todos los dispositivos', confirmLabel: 'Sí, revocar todos', danger: true },
    );
    if (!ok) return;
    setBusy(true);
    try {
      const res = await revokeAllRemoteDevices();
      setChallenge(null);
      setFeedback({
        ok: true,
        text: `Revocados ${res?.revoked_count ?? 0} dispositivo(s)${res?.disconnected_ws ? ` y cerrado(s) ${res.disconnected_ws} WebSocket(s)` : ''}.`,
      });
      await loadAll();
    } catch (err) {
      setFeedback({ ok: false, text: err?.message || 'No se pudieron revocar los dispositivos.' });
    } finally {
      setBusy(false);
    }
  };

  const loadAudit = async () => {
    setAuditLoading(true);
    try {
      const list = await fetchRemoteAudit(50);
      setAuditEntries(list);
      setAuditLoaded(true);
    } catch (err) {
      setFeedback({ ok: false, text: err?.message || 'No se pudo cargar la auditoría remota.' });
    } finally {
      setAuditLoading(false);
    }
  };

  const copyValue = (key, text) => {
    navigator.clipboard?.writeText(text);
    setCopiedField(key);
    setTimeout(() => setCopiedField(''), 1800);
  };

  const activeDevicesCount = devices.filter((d) => !d.revoked_at).length;
  const scopeMeta = scopeCapabilities(scope);
  const canGenerate = !busy && !status?.paused && (scope !== 'total' || confirmTotal);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '18px' }}>
      {feedback && (
        <div
          role={feedback.ok ? 'status' : 'alert'}
          style={{
            padding: '10px 14px',
            borderRadius: '9px',
            border: `1px solid ${feedback.ok ? 'color-mix(in srgb, var(--ok) 45%, transparent)' : 'var(--bad)'}`,
            color: feedback.ok ? 'var(--ok)' : 'var(--bad)',
            fontSize: '12.5px',
            display: 'flex',
            alignItems: 'center',
            gap: '8px',
          }}
        >
          {feedback.ok ? <Check size={14} /> : <AlertTriangle size={14} />}
          <span>{feedback.text}</span>
        </div>
      )}

      {/* 1. Estado global e interruptor «Pausar acceso remoto» */}
      <div style={cardStyle}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '12px', flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
            <Smartphone size={17} style={{ color: 'var(--accent)' }} />
            <div>
              <div style={{ fontSize: '13.5px', fontWeight: 600 }}>Acceso remoto desde móvil (PWA)</div>
              <div style={{ fontSize: '12px', color: 'var(--muted)' }}>
                Host ID: <code style={{ fontFamily: 'var(--font-mono)' }}>{status?.host_id || '—'}</code>
                {' · '}
                {status?.active_devices ?? activeDevicesCount} dispositivo(s) activo(s)
                {' · '}
                {status?.active_ws_connections ?? 0} WebSocket(s) remoto(s)
              </div>
            </div>
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
            <span
              className="badge"
              style={{
                color: status?.paused ? 'var(--bad)' : 'var(--ok)',
                borderColor: status?.paused ? 'var(--bad)' : 'color-mix(in srgb, var(--ok) 45%, transparent)',
              }}
            >
              {status?.paused ? 'Pausado' : 'Activo'}
            </span>
            <button type="button" className="btn btn-secondary" onClick={() => loadAll()} disabled={loading || busy} title="Actualizar estado">
              <RefreshCw size={13} />
            </button>
            <button
              type="button"
              className={status?.paused ? 'btn btn-primary' : 'btn btn-danger'}
              onClick={handleTogglePause}
              disabled={busy || !status}
            >
              {status?.paused ? <Play size={13} /> : <Pause size={13} />}
              <span>{status?.paused ? 'Reanudar acceso remoto' : 'Pausar acceso remoto'}</span>
            </button>
          </div>
        </div>
        <p style={{ fontSize: '12px', color: 'var(--muted)', lineHeight: 1.5, margin: 0 }}>
          Pausar corta al instante todas las conexiones remotas sin afectar tus sesiones locales de escritorio y sin borrar los dispositivos emparejados.
          Expón PRAXEON solo sobre TLS mediante VPN/túnel (Tailscale Serve, WireGuard o Cloudflare Tunnel) con <code>PRAXEON_REQUIRE_TLS=1</code>.
        </p>
      </div>

      {/* 2. Generador de QR y código manual de emparejamiento */}
      <div style={cardStyle}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
          <QrCode size={16} style={{ color: 'var(--accent)' }} />
          <strong style={{ fontSize: '13px' }}>Emparejar un nuevo dispositivo</strong>
        </div>

        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(210px, 1fr))', gap: '12px' }}>
          <div>
            <label htmlFor="ra-scope" style={{ display: 'block', fontSize: '12px', color: 'var(--muted)', marginBottom: '5px' }}>
              Alcance del dispositivo
            </label>
            <select
              id="ra-scope"
              style={{ ...inputStyle, color: scope === 'total' ? 'var(--bad)' : 'var(--text)' }}
              value={scope}
              onChange={(e) => {
                setScope(e.target.value);
                if (e.target.value !== 'total') setConfirmTotal(false);
              }}
              disabled={busy}
            >
              <option value="ver">ver — Solo lectura</option>
              <option value="controlar">controlar — Control en sandbox (recomendado)</option>
              <option value="total">total — Paridad total incluido Full Access ⚠</option>
            </select>
          </div>

          <div>
            <label htmlFor="ra-name" style={{ display: 'block', fontSize: '12px', color: 'var(--muted)', marginBottom: '5px' }}>
              Nombre sugerido (opcional)
            </label>
            <input
              id="ra-name"
              type="text"
              maxLength={64}
              style={inputStyle}
              value={deviceHint}
              onChange={(e) => setDeviceHint(e.target.value)}
              placeholder="Ej. iPhone de trabajo"
              disabled={busy}
            />
          </div>

          <div>
            <label htmlFor="ra-ttl" style={{ display: 'block', fontSize: '12px', color: 'var(--muted)', marginBottom: '5px' }}>
              Caducidad del QR
            </label>
            <select id="ra-ttl" style={inputStyle} value={ttlSeconds} onChange={(e) => setTtlSeconds(Number(e.target.value))} disabled={busy}>
              <option value={60}>1 minuto</option>
              <option value={120}>2 minutos (recomendado)</option>
              <option value={300}>5 minutos</option>
            </select>
          </div>
        </div>

        <div>
          <label htmlFor="ra-public-url" style={{ display: 'block', fontSize: '12px', color: 'var(--muted)', marginBottom: '5px' }}>
            URL HTTPS de tu túnel/VPN (opcional, para abrir directo al escanear con la cámara)
          </label>
          <input
            id="ra-public-url"
            type="url"
            style={{ ...inputStyle, fontFamily: 'var(--font-mono)' }}
            value={publicUrl}
            onChange={(e) => {
              setPublicUrl(e.target.value);
              savePublicUrl(e.target.value);
            }}
            placeholder="https://mi-pc.tail1234.ts.net"
            disabled={busy}
          />
        </div>

        <div style={{ fontSize: '12px', color: 'var(--muted)', lineHeight: 1.45 }}>
          <strong style={{ color: scopeMeta.tone }}>{scopeMeta.label}:</strong> {scopeMeta.description}
        </div>

        {scope === 'total' && (
          <div
            role="alert"
            style={{
              padding: '12px',
              borderRadius: '9px',
              border: '1px solid var(--bad)',
              backgroundColor: 'rgba(224, 122, 118, 0.08)',
              display: 'flex',
              flexDirection: 'column',
              gap: '8px',
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: '8px', color: 'var(--bad)', fontWeight: 600, fontSize: '12.5px' }}>
              <ShieldAlert size={15} />
              <span>Alcance «total» habilita misiones y aprobaciones en modo Full Access sin aislamiento</span>
            </div>
            <label style={{ display: 'flex', alignItems: 'center', gap: '8px', fontSize: '12.5px', color: 'var(--text)', cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={confirmTotal}
                onChange={(e) => setConfirmTotal(e.target.checked)}
                disabled={busy}
              />
              <span>Confirmo que este dispositivo podrá operar Full Access (con token propio de operador y aviso en escritorio)</span>
            </label>
          </div>
        )}

        <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
          <button type="button" className="btn btn-primary" onClick={handleStartPairing} disabled={!canGenerate}>
            <QrCode size={14} />
            <span>Generar código QR de emparejamiento</span>
          </button>
          {challenge && (
            <button type="button" className="btn btn-secondary" onClick={() => setChallenge(null)}>
              <X size={13} /> Ocultar QR
            </button>
          )}
        </div>

        {challenge && (
          <div
            style={{
              border: '1px solid var(--line)',
              borderRadius: '9px',
              backgroundColor: 'var(--bg)',
              padding: '16px',
              display: 'flex',
              gap: '20px',
              alignItems: 'center',
              flexWrap: 'wrap',
            }}
          >
            {qrSvg && (
              <div
                style={{
                  background: '#ffffff',
                  padding: '10px',
                  borderRadius: '8px',
                  flexShrink: 0,
                  lineHeight: 0,
                }}
              >
                <svg
                  viewBox={`0 0 ${qrSvg.viewBoxSize} ${qrSvg.viewBoxSize}`}
                  width="196"
                  height="196"
                  shapeRendering="crispEdges"
                  role="img"
                  aria-label="Código QR de emparejamiento de PRAXEON"
                >
                  <rect width={qrSvg.viewBoxSize} height={qrSvg.viewBoxSize} fill="#ffffff" />
                  <path d={qrSvg.pathData} fill="#0e1013" />
                </svg>
              </div>
            )}

            <div style={{ flex: '1 1 260px', minWidth: 0, display: 'flex', flexDirection: 'column', gap: '10px' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
                <span className="badge" style={{ color: scopeCapabilities(challenge.scope).tone, borderColor: scopeCapabilities(challenge.scope).tone }}>
                  Alcance: {challenge.scope}
                </span>
                <span className="badge">Caduca en {formatCountdown(remainingSec)}</span>
                <span className="badge">{qrContent.mode === 'url' ? 'Enlace directo (cámara)' : 'QR JSON (app PRAXEON)'}</span>
              </div>

              <div>
                <div style={{ fontSize: '11px', color: 'var(--muted)', marginBottom: '4px' }}>
                  Código manual de un solo uso (alternativa al escaneo QR)
                </div>
                <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
                  <code
                    style={{
                      flex: 1,
                      minWidth: 0,
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                      fontFamily: 'var(--font-mono)',
                      fontSize: '12px',
                      padding: '6px 9px',
                      borderRadius: '6px',
                      backgroundColor: 'var(--surface)',
                      border: '1px solid var(--line)',
                      userSelect: 'text',
                    }}
                  >
                    {challenge.manual_code}
                  </code>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    onClick={() => copyValue('manual', challenge.manual_code)}
                  >
                    {copiedField === 'manual' ? <Check size={13} /> : <Copy size={13} />}
                    <span>{copiedField === 'manual' ? 'Copiado' : 'Copiar'}</span>
                  </button>
                </div>
              </div>

              {qrContent.deepLink && (
                <div>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    onClick={() => copyValue('link', qrContent.deepLink)}
                  >
                    {copiedField === 'link' ? <Check size={13} /> : <Copy size={13} />}
                    <span>{copiedField === 'link' ? 'Enlace copiado' : 'Copiar enlace directo de emparejamiento'}</span>
                  </button>
                </div>
              )}
            </div>
          </div>
        )}
      </div>

      {/* 3. Dispositivos emparejados */}
      <div style={cardStyle}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '10px', flexWrap: 'wrap' }}>
          <strong style={{ fontSize: '13px' }}>Dispositivos emparejados ({activeDevicesCount})</strong>
          <div style={{ display: 'flex', alignItems: 'center', gap: '10px', flexWrap: 'wrap' }}>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', fontSize: '12px', color: 'var(--muted)', cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={includeRevoked}
                onChange={(e) => setIncludeRevoked(e.target.checked)}
              />
              <span>Mostrar revocados</span>
            </label>
            {activeDevicesCount > 0 && (
              <button type="button" className="btn btn-danger" onClick={handleRevokeAll} disabled={busy}>
                <Trash2 size={13} />
                <span>Revocar todos</span>
              </button>
            )}
          </div>
        </div>

        {devices.length === 0 ? (
          <div style={{ fontSize: '12.5px', color: 'var(--muted)', padding: '8px 0' }}>
            No hay dispositivos remotos emparejados todavía.
          </div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
            {devices.map((dev) => {
              const cap = scopeCapabilities(dev.scope);
              const revoked = Boolean(dev.revoked_at);
              return (
                <div
                  key={dev.device_id}
                  style={{
                    border: '1px solid var(--line)',
                    borderRadius: '8px',
                    backgroundColor: 'var(--bg)',
                    padding: '11px 13px',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: '12px',
                    flexWrap: 'wrap',
                    opacity: revoked ? 0.55 : 1,
                  }}
                >
                  <div style={{ minWidth: 0, flex: '1 1 260px' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '7px', flexWrap: 'wrap' }}>
                      <span style={{ fontWeight: 600, fontSize: '13px' }}>{dev.name}</span>
                      <span className="badge" style={{ color: cap.tone, borderColor: cap.tone }}>
                        {cap.shortLabel}
                      </span>
                      {dev.has_operator_key && (
                        <span className="badge" style={{ color: 'var(--bad)', borderColor: 'var(--bad)' }}>
                          Token operador Full Access
                        </span>
                      )}
                      {revoked && <span className="badge">Revocado</span>}
                    </div>
                    <div style={{ fontSize: '11.5px', color: 'var(--muted)', marginTop: '4px' }}>
                      ID <code style={{ fontFamily: 'var(--font-mono)' }}>{String(dev.device_id).slice(0, 14)}</code>
                      {' · '}Emparejado: {formatEpoch(dev.created_at)}
                      {' · '}Último uso: {formatEpoch(dev.last_seen_at)}
                    </div>
                  </div>

                  {!revoked && (
                    <button type="button" className="btn btn-danger" onClick={() => handleRevokeOne(dev)} disabled={busy}>
                      Revocar
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* 4. Auditoría remota reciente */}
      <details
        style={cardStyle}
        onToggle={(e) => {
          if (e.currentTarget.open && !auditLoaded) loadAudit();
        }}
      >
        <summary style={{ cursor: 'pointer', listStyle: 'none', display: 'flex', alignItems: 'center', justifyContent: 'space-between', fontWeight: 600, fontSize: '13px' }}>
          <span>Registro de auditoría remota reciente</span>
          <span style={{ fontSize: '12px', color: 'var(--muted)', fontWeight: 400 }}>Ver eventos</span>
        </summary>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '10px', marginTop: '8px' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <span style={{ fontSize: '12px', color: 'var(--muted)' }}>
              Solo metadatos (sin tokens ni contenido de prompts).
            </span>
            <button type="button" className="btn btn-secondary" onClick={loadAudit} disabled={auditLoading}>
              <RefreshCw size={12} /> Actualizar
            </button>
          </div>
          {auditLoading && auditEntries.length === 0 ? (
            <div style={{ fontSize: '12px', color: 'var(--muted)' }}>Cargando auditoría…</div>
          ) : auditEntries.length === 0 ? (
            <div style={{ fontSize: '12px', color: 'var(--muted)' }}>Sin actividad remota registrada.</div>
          ) : (
            <div style={{ maxHeight: '260px', overflowY: 'auto', fontFamily: 'var(--font-mono)', fontSize: '11.5px' }}>
              {auditEntries.map((ev, i) => (
                <div
                  key={`${ev.ts || i}-${i}`}
                  style={{
                    display: 'flex',
                    gap: '10px',
                    padding: '5px 0',
                    borderBottom: '1px solid var(--line)',
                    flexWrap: 'wrap',
                  }}
                >
                  <span style={{ color: 'var(--muted)' }}>{formatEpoch(ev.ts)}</span>
                  <span style={{ color: ev.status >= 400 ? 'var(--bad)' : 'var(--ok)' }}>{ev.status ?? ev.outcome}</span>
                  <span>{ev.method || 'WS'} {ev.path}</span>
                  {ev.device_id && <span style={{ color: 'var(--muted)' }}>{String(ev.device_id).slice(0, 12)}</span>}
                  {ev.scope && <span style={{ color: 'var(--accent)' }}>{ev.scope}</span>}
                </div>
              ))}
            </div>
          )}
        </div>
      </details>
    </div>
  );
}
