import React from 'react';
import { Bell, BellOff, BellRing, X } from 'lucide-react';

/**
 * Controles compactos de notificaciones del sistema (Web Push) para la PWA móvil.
 */
export function RemotePushBell({ isRemoteDevice, pushState, onToggle }) {
  if (!isRemoteDevice) return null;
  const icon = pushState.subscribed
    ? <BellRing size={16} />
    : pushState.permission === 'denied'
      ? <BellOff size={16} />
      : <Bell size={16} />;
  const color = pushState.subscribed ? 'var(--ok)' : pushState.permission === 'denied' ? 'var(--bad)' : undefined;
  return (
    <button
      type="button"
      className="btn-icon"
      onClick={onToggle}
      title={pushState.subscribed ? 'Notificaciones del sistema activas' : 'Configurar notificaciones del sistema'}
      aria-label="Notificaciones del sistema"
      style={{ color }}
    >
      {icon}
    </button>
  );
}

export function RemotePushPromptBanner({ visible, busy, onEnable, onDismiss }) {
  if (!visible) return null;
  return (
    <div role="status" className="remote-info-banner" style={{ margin: '8px 12px 0', alignItems: 'center' }}>
      <Bell size={15} style={{ flexShrink: 0, color: 'var(--accent)' }} />
      <span style={{ flex: 1, fontSize: '12px' }}>
        Activa los avisos del sistema para recibir confirmaciones aunque salgas de la app.
      </span>
      <button
        type="button"
        className="btn btn-primary"
        style={{ padding: '5px 10px', fontSize: '12px', minHeight: '34px' }}
        disabled={busy}
        onClick={onEnable}
      >
        Activar
      </button>
      <button
        type="button"
        className="btn-icon"
        aria-label="Ocultar aviso de notificaciones"
        onClick={onDismiss}
      >
        <X size={14} />
      </button>
    </div>
  );
}

export function RemotePushPanel({ open, isRemoteDevice, pushState, onClose, onEnable, onDisable, onTest }) {
  if (!open || !isRemoteDevice) return null;
  return (
    <div className="remote-card" style={{ margin: '8px 12px 0', gap: '10px' }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px' }}>
        <strong style={{ fontSize: '13px', display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
          {pushState.subscribed ? <BellRing size={14} style={{ color: 'var(--ok)' }} /> : <Bell size={14} />}
          <span>Notificaciones del sistema</span>
        </strong>
        <button type="button" className="btn-icon" onClick={onClose} aria-label="Cerrar panel de notificaciones">
          <X size={14} />
        </button>
      </div>

      {!pushState.supported ? (
        <p style={{ fontSize: '12px', color: 'var(--muted)', lineHeight: 1.45, margin: 0 }}>
          {!pushState.standalone
            ? 'Para recibir avisos del sistema en segundo plano, instala PRAXEON en tu pantalla de inicio (Añadir a pantalla de inicio) y ábrela desde el icono.'
            : 'Este navegador no expone PushManager/Notification en esta vista.'}
        </p>
      ) : !pushState.serverEnabled ? (
        <p style={{ fontSize: '12px', color: 'var(--muted)', lineHeight: 1.45, margin: 0 }}>
          Web Push no está disponible en el servidor en este momento.
        </p>
      ) : pushState.permission === 'denied' ? (
        <p style={{ fontSize: '12px', color: 'var(--bad)', lineHeight: 1.45, margin: 0 }}>
          El permiso de notificaciones está bloqueado en los ajustes del navegador o de Android para este sitio.
        </p>
      ) : (
        <p style={{ fontSize: '12px', color: 'var(--muted)', lineHeight: 1.45, margin: 0 }}>
          {pushState.subscribed
            ? 'Activas en este dispositivo: recibirás una notificación del sistema cada vez que PRAXEON pida confirmación humana, aunque la app esté cerrada.'
            : 'Recibe un aviso del sistema operativo cuando PRAXEON espere tu confirmación humana.'}
        </p>
      )}

      {pushState.error && (
        <div role="alert" className="remote-alert-bad" style={{ fontSize: '12px', padding: '8px 10px' }}>
          <span>{pushState.error}</span>
        </div>
      )}

      {pushState.supported && pushState.serverEnabled && pushState.permission !== 'denied' && (
        <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
          {!pushState.subscribed ? (
            <button
              type="button"
              className="btn btn-primary"
              style={{ flex: 1, minHeight: '40px' }}
              disabled={pushState.busy}
              onClick={onEnable}
            >
              Activar notificaciones
            </button>
          ) : (
            <>
              <button
                type="button"
                className="btn btn-primary"
                style={{ flex: 1, minHeight: '40px' }}
                disabled={pushState.busy}
                onClick={onTest}
              >
                Probar notificación
              </button>
              <button
                type="button"
                className="btn btn-secondary"
                style={{ minHeight: '40px' }}
                disabled={pushState.busy}
                onClick={onDisable}
              >
                Desactivar
              </button>
            </>
          )}
        </div>
      )}
    </div>
  );
}
