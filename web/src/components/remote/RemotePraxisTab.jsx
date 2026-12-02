import React, { useCallback, useEffect, useState } from 'react';
import { CalendarClock, ExternalLink, Pause, Play, Plus, RefreshCw, X } from 'lucide-react';
import * as api from '../../services/api';
import { notify } from '../Dialogs';

function fmtTime(iso) {
  if (!iso) return '—';
  try {
    return new Date(iso).toLocaleString('es-ES', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
  } catch {
    return String(iso);
  }
}

/**
 * Pestaña Praxis en la PWA móvil: ver bots programados, ejecutar ahora, pausar/reanudar y crear bots básicos.
 */
export default function RemotePraxisTab({
  selectedWorkspace = null,
  caps = { canControl: false, canFullAccess: false },
  operatorToken = '',
  onSelectSession = null,
}) {
  const [bots, setBots] = useState([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState('');
  const [creating, setCreating] = useState(false);
  const [draft, setDraft] = useState({
    name: '',
    prompt: '',
    mode: 'daily',
    time: '09:00',
    intervalMinutes: 60,
    reviewPolicy: 'pause_and_notify',
    memoryEnabled: true,
  });

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const list = await api.fetchPraxisBots({ workspace: selectedWorkspace?.path || null });
      setBots(Array.isArray(list) ? list : []);
    } catch (err) {
      notify(err?.message || 'No se pudieron cargar los bots Praxis.');
    } finally {
      setLoading(false);
    }
  }, [selectedWorkspace?.path]);

  useEffect(() => {
    load();
  }, [load]);

  const authOptsFor = (bot) =>
    bot?.execution_mode === 'full_access'
      ? { includeRemoteOperatorToken: true, remoteOperatorToken: operatorToken.trim() }
      : {};

  const handleToggle = async (bot) => {
    if (!caps.canControl) return;
    setBusyId(bot.bot_id);
    try {
      await api.togglePraxisBot(bot.bot_id, !bot.enabled, authOptsFor(bot));
      notify(bot.enabled ? `Praxis «${bot.name}» pausado.` : `Praxis «${bot.name}» activado.`, { tone: 'info' });
      await load();
    } catch (err) {
      notify(err?.message || 'Error al actualizar el bot.');
    } finally {
      setBusyId('');
    }
  };

  const handleRun = async (bot) => {
    if (!caps.canControl) return;
    setBusyId(bot.bot_id);
    try {
      const run = await api.runPraxisBotNow(bot.bot_id, authOptsFor(bot));
      notify(`Praxis «${bot.name}» iniciado.`, { tone: 'info' });
      await load();
      if (run?.session_id && onSelectSession) {
        onSelectSession(run.session_id);
      }
    } catch (err) {
      notify(err?.message || 'Error al lanzar el bot.');
    } finally {
      setBusyId('');
    }
  };

  const handleCreate = async (e) => {
    e.preventDefault();
    if (!caps.canControl || !selectedWorkspace?.path) return;
    const [hh, mm] = String(draft.time || '09:00').split(':');
    const schedule =
      draft.mode === 'interval'
        ? { kind: 'interval', interval_seconds: Math.max(60, Number(draft.intervalMinutes || 60) * 60), timezone: 'local', misfire_policy: 'skip' }
        : { kind: 'cron', cron: `${Number(mm || 0)} ${Number(hh || 9)} * * *`, timezone: 'local', misfire_policy: 'skip' };

    setBusyId('__create__');
    try {
      await api.createPraxisBot({
        name: draft.name.trim(),
        prompt: draft.prompt.trim(),
        workspace_root: selectedWorkspace.path,
        schedule,
        review_policy: draft.reviewPolicy,
        memory_enabled: draft.memoryEnabled,
        execution_mode: 'local_restricted',
      });
      setCreating(false);
      setDraft({ name: '', prompt: '', mode: 'daily', time: '09:00', intervalMinutes: 60, reviewPolicy: 'pause_and_notify', memoryEnabled: true });
      notify('Bot Praxis creado.', { tone: 'info' });
      await load();
    } catch (err) {
      notify(err?.message || 'No se pudo crear el bot Praxis.');
    } finally {
      setBusyId('');
    }
  };

  return (
    <div style={{ padding: '14px', display: 'flex', flexDirection: 'column', gap: '12px' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px' }}>
        <div>
          <h2 style={{ fontSize: '15px', fontWeight: 600, margin: 0 }}>Praxis · Bots programados</h2>
          <div style={{ fontSize: '11.5px', color: 'var(--muted)' }}>
            {selectedWorkspace?.name || 'Todos los workspaces conocidos'}
          </div>
        </div>
        <div style={{ display: 'flex', gap: '6px' }}>
          <button type="button" className="btn btn-secondary" style={{ padding: '6px 10px' }} onClick={load} disabled={loading}>
            <RefreshCw size={13} className={loading ? 'spin' : ''} />
          </button>
          {caps.canControl && selectedWorkspace?.path && (
            <button type="button" className="btn btn-primary" style={{ padding: '6px 10px' }} onClick={() => setCreating((v) => !v)}>
              {creating ? <X size={13} /> : <Plus size={13} />}
              <span>{creating ? 'Cerrar' : 'Nuevo'}</span>
            </button>
          )}
        </div>
      </div>

      {creating && caps.canControl && (
        <form
          onSubmit={handleCreate}
          style={{
            background: 'var(--surface)',
            border: '1px solid var(--line)',
            borderRadius: '10px',
            padding: '12px',
            display: 'flex',
            flexDirection: 'column',
            gap: '8px',
          }}
        >
          <input
            type="text"
            required
            placeholder="Nombre del bot"
            value={draft.name}
            onChange={(e) => setDraft((d) => ({ ...d, name: e.target.value }))}
            style={{ width: '100%' }}
          />
          <textarea
            required
            rows={3}
            placeholder="Prompt / tarea que ejecutará periódicamente"
            value={draft.prompt}
            onChange={(e) => setDraft((d) => ({ ...d, prompt: e.target.value }))}
            style={{ width: '100%', resize: 'vertical' }}
          />
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '8px' }}>
            <select value={draft.mode} onChange={(e) => setDraft((d) => ({ ...d, mode: e.target.value }))}>
              <option value="daily">Todos los días</option>
              <option value="interval">Cada X minutos</option>
            </select>
            {draft.mode === 'daily' ? (
              <input type="time" value={draft.time} onChange={(e) => setDraft((d) => ({ ...d, time: e.target.value }))} />
            ) : (
              <input
                type="number"
                min={1}
                value={draft.intervalMinutes}
                onChange={(e) => setDraft((d) => ({ ...d, intervalMinutes: e.target.value }))}
                placeholder="Minutos"
              />
            )}
          </div>
          <select value={draft.reviewPolicy} onChange={(e) => setDraft((d) => ({ ...d, reviewPolicy: e.target.value }))}>
            <option value="pause_and_notify">REVIEW: Pausar y avisar (Web Push)</option>
            <option value="strict_preapproved">REVIEW: Estricto (solo preaprobadas)</option>
          </select>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', fontSize: '12px' }}>
            <input
              type="checkbox"
              checked={draft.memoryEnabled}
              onChange={(e) => setDraft((d) => ({ ...d, memoryEnabled: e.target.checked }))}
            />
            Recordar último resumen
          </label>
          <button type="submit" className="btn btn-primary" disabled={busyId === '__create__'}>
            {busyId === '__create__' ? 'Creando…' : 'Crear bot Praxis'}
          </button>
        </form>
      )}

      {!loading && bots.length === 0 ? (
        <div style={{ padding: '24px 12px', textAlign: 'center', color: 'var(--muted)', fontSize: '12.5px' }}>
          <CalendarClock size={22} style={{ marginBottom: '6px', opacity: 0.7 }} />
          <div>No hay bots Praxis en este workspace.</div>
        </div>
      ) : (
        bots.map((bot) => {
          const busy = busyId === bot.bot_id;
          return (
            <div
              key={bot.bot_id}
              style={{
                background: 'var(--surface)',
                border: '1px solid var(--line)',
                borderRadius: '10px',
                padding: '12px',
                display: 'flex',
                flexDirection: 'column',
                gap: '8px',
              }}
            >
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px' }}>
                <strong style={{ fontSize: '13.5px' }}>{bot.name}</strong>
                <span
                  style={{
                    fontSize: '11px',
                    padding: '2px 7px',
                    borderRadius: '999px',
                    border: '1px solid var(--line)',
                    color: bot.is_running ? 'var(--accent)' : bot.enabled ? 'var(--ok)' : 'var(--muted)',
                  }}
                >
                  {bot.is_running ? 'Ejecutando' : bot.enabled ? 'Activo' : 'Pausado'}
                </span>
              </div>
              <div style={{ fontSize: '11.5px', color: 'var(--muted)' }}>
                {bot.schedule_label || bot.schedule?.kind} · Próx: {fmtTime(bot.next_run_at)}
              </div>
              <div style={{ fontSize: '12px', color: 'var(--text)' }}>
                {bot.prompt.slice(0, 160)}{bot.prompt.length > 160 ? '…' : ''}
              </div>
              {bot.last_run_summary && (
                <div style={{ fontSize: '11.5px', color: 'var(--muted)', background: 'var(--bg)', padding: '6px 8px', borderRadius: '6px', border: '1px solid var(--line)' }}>
                  {bot.last_run_summary.slice(0, 160)}{bot.last_run_summary.length > 160 ? '…' : ''}
                </div>
              )}
              <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
                {caps.canControl && (
                  <>
                    <button type="button" className="btn btn-primary" style={{ padding: '6px 10px', fontSize: '12px' }} disabled={busy || bot.is_running} onClick={() => handleRun(bot)}>
                      <Play size={12} /> Ejecutar
                    </button>
                    <button type="button" className="btn btn-secondary" style={{ padding: '6px 10px', fontSize: '12px' }} disabled={busy} onClick={() => handleToggle(bot)}>
                      {bot.enabled ? <><Pause size={12} /> Pausar</> : <><Play size={12} /> Activar</>}
                    </button>
                  </>
                )}
                {bot.last_session_id && onSelectSession && (
                  <button type="button" className="btn btn-secondary" style={{ padding: '6px 10px', fontSize: '12px' }} onClick={() => onSelectSession(bot.last_session_id)}>
                    <ExternalLink size={12} /> Sesión
                  </button>
                )}
              </div>
            </div>
          );
        })
      )}
    </div>
  );
}
