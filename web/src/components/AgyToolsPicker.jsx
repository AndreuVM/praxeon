import React from 'react';
import { ShieldAlert } from 'lucide-react';
import { agySelection, confirmGroup, toggleGroup } from '../utils/agyTools';

const RISK_LABEL = {
  bajo: 'Riesgo bajo',
  medio: 'Riesgo medio',
  alto: 'Riesgo alto',
  critico: 'Riesgo crítico · doble confirmación',
};
const RISK_COLOR = {
  bajo: 'var(--muted)',
  medio: 'var(--warn, #d9a441)',
  alto: '#e5793b',
  critico: 'var(--bad, #e5484d)',
};

/** Catálogo de herramientas de agy, con nivel de riesgo, aviso de alcance y confirmación proporcional (doble en críticas). */
export default function AgyToolsPicker({ config, onChange, disabled = false, catalog }) {
  const { data, loaded } = catalog;
  const selection = agySelection(config);
  if (!loaded) return <div style={{ fontSize: 12, color: 'var(--muted)' }}>Cargando las herramientas de agy…</div>;
  if (!data) return <div style={{ fontSize: 12, color: 'var(--muted)' }}>No se pudieron cargar las herramientas de agy.</div>;

  const unblindedLimits = Array.isArray(data.unblinded_limits) ? data.unblinded_limits : [];
  const unsupportedEntries = data.unsupported && typeof data.unsupported === 'object' ? Object.entries(data.unsupported) : [];

  return (
    <fieldset style={{ border: '1px solid var(--line)', borderRadius: 8, padding: '8px 10px', margin: 0, display: 'flex', flexDirection: 'column', gap: 8 }} disabled={disabled}>
      <legend style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)', padding: '0 4px' }}>Herramientas propias de agy (desactivadas por defecto)</legend>
      <div style={{ fontSize: 12, color: 'var(--muted)', lineHeight: 1.5 }}>
        agy es un agente con herramientas propias. PRAXEON las bloquea todas salvo las que actives aquí, y las que actives <strong>las ejecuta agy por su cuenta, sin pasar por
        la política, el supervisor ni el sandbox de PRAXEON</strong>. Las de riesgo crítico exigen doble confirmación (aquí y de nuevo al iniciar la misión). Nada se guarda ni pasa a otros paneles.
      </div>
      {data.groups.map((g) => {
        const on = selection.tools.includes(g.id);
        const confirmed = selection.ack.includes(g.id);
        const unavailable = g.needs_images && data.images_available === false;
        const isCritical = g.risk === 'critico' || g.requires_double_confirmation;
        return (
          <div
            key={g.id}
            style={{
              border: `1px solid ${on && isCritical ? 'var(--bad, #e5484d)' : 'var(--line)'}`,
              borderRadius: 6,
              padding: '6px 8px',
              display: 'flex',
              flexDirection: 'column',
              gap: 6,
            }}
          >
            <label style={{ display: 'flex', alignItems: 'flex-start', gap: 8, cursor: unavailable ? 'not-allowed' : 'pointer' }}>
              <input
                type="checkbox"
                checked={on}
                disabled={unavailable}
                onChange={(e) => onChange(toggleGroup(config, g.id, e.target.checked))}
                aria-label={`Activar ${g.title}`}
              />
              <span style={{ flex: 1 }}>
                <span style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <strong style={{ fontWeight: 600 }}>{g.title}</strong>
                  <span style={{ fontSize: 11, fontWeight: isCritical ? 600 : 400, color: RISK_COLOR[g.risk] || 'var(--muted)' }}>
                    {RISK_LABEL[g.risk] || g.risk}
                  </span>
                  {g.unblinded && (
                    <span
                      style={{
                        fontSize: 11,
                        padding: '1px 6px',
                        borderRadius: 4,
                        border: '1px solid var(--bad, #e5484d)',
                        color: 'var(--bad, #e5484d)',
                      }}
                    >
                      sin comprobación de rutas/destinos
                    </span>
                  )}
                </span>
                <span style={{ display: 'block', fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>{g.summary}</span>
                {unavailable && <span style={{ display: 'block', fontSize: 12, color: 'var(--bad, #e5484d)' }}>Necesita Pillow: instala «praxeon[vision]».</span>}
              </span>
            </label>
            {on && (
              <div role="group" aria-label={`Confirmación de ${g.title}`} style={{ borderTop: '1px solid var(--line)', paddingTop: 6, display: 'flex', flexDirection: 'column', gap: 6 }}>
                <div style={{ fontSize: 12, display: 'flex', gap: 6, alignItems: 'flex-start', color: RISK_COLOR[g.risk] || 'var(--text)' }}>
                  <ShieldAlert size={14} style={{ flex: 'none', marginTop: 1 }} aria-hidden="true" />
                  <span>{g.warning}</span>
                </div>
                <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12, cursor: 'pointer' }}>
                  <input type="checkbox" checked={confirmed} onChange={(e) => onChange(confirmGroup(config, g.id, e.target.checked))} aria-label={`Confirmo ${g.title}`} />
                  <span>
                    {isCritical
                      ? 'Entiendo el riesgo crítico y confirmo activarlo (se volverá a confirmar al iniciar la misión)'
                      : 'Entiendo el riesgo y quiero activarlo en esta misión'}
                  </span>
                </label>
              </div>
            )}
          </div>
        );
      })}
      {(unblindedLimits.length > 0 || unsupportedEntries.length > 0) && (
        <details style={{ fontSize: 12, color: 'var(--muted)', borderTop: '1px solid var(--line)', paddingTop: 6 }}>
          <summary style={{ cursor: 'pointer' }}>Alcance del blindaje de PRAXEON y qué no se puede comprobar</summary>
          <ul style={{ margin: '6px 0 0 18px', padding: 0, display: 'flex', flexDirection: 'column', gap: 4, lineHeight: 1.45 }}>
            {unblindedLimits.map((item, idx) => (
              <li key={`lim-${idx}`}>{item}</li>
            ))}
            {unsupportedEntries.map(([tool, reason]) => (
              <li key={`unsup-${tool}`}><code>{tool}</code>: {reason}</li>
            ))}
          </ul>
        </details>
      )}
    </fieldset>
  );
}
