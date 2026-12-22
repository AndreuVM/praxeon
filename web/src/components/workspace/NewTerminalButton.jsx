import React, { useEffect, useRef, useState } from 'react';
import { AlertCircle, Check, ChevronDown, Plus, RefreshCw, Terminal } from 'lucide-react';
import { describeTerminalAvailability } from '../../utils/terminalWorkbench';

const POPOVER_STYLE = {
  position: 'absolute',
  top: 'calc(100% + 4px)',
  right: 0,
  zIndex: 110,
  minWidth: 230,
  maxWidth: 320,
  padding: 6,
  borderRadius: 'var(--r-ui)',
  border: '1px solid var(--line)',
  background: 'var(--surface)',
  color: 'var(--text)',
  boxShadow: 'var(--shadow-overlay)',
  display: 'flex',
  flexDirection: 'column',
  gap: 4,
  fontSize: 'var(--fs-secondary)',
};

const MENU_ITEM_STYLE = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: 10,
  width: '100%',
  padding: '6px 9px',
  border: 0,
  borderRadius: 6,
  background: 'transparent',
  color: 'inherit',
  textAlign: 'left',
  cursor: 'pointer',
  fontSize: 'var(--fs-secondary)',
};

function ShellOption({ shell, isDefault, disabled, onSelect }) {
  const [hover, setHover] = useState(false);
  return (
    <button
      type="button"
      role="menuitemradio"
      aria-checked={isDefault}
      disabled={disabled}
      onClick={() => onSelect(shell.id)}
      onMouseEnter={() => setHover(true)}
      onMouseLeave={() => setHover(false)}
      style={{
        ...MENU_ITEM_STYLE,
        background: hover && !disabled ? 'var(--hover)' : 'transparent',
        opacity: disabled ? 0.5 : 1,
      }}
    >
      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7, minWidth: 0 }}>
        <Terminal size={13} strokeWidth={1.7} style={{ flexShrink: 0, color: isDefault ? 'var(--accent)' : 'var(--muted)' }} />
        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{shell.label}</span>
      </span>
      {isDefault && (
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4, color: 'var(--accent)', fontSize: 'var(--fs-label)', flexShrink: 0 }}>
          <Check size={12} />
          Por defecto
        </span>
      )}
    </button>
  );
}

/**
 * Botón «Nueva terminal» con selector de shell detectada y explicación cuando la función no está disponible
 * (`PRAXEON_TERMINAL=0`, falta de PTY o error de conexión). Usado en la barra del visor y en el panel lateral.
 */
export default function NewTerminalButton({
  capabilities = null,
  capabilitiesError = null,
  defaultShellId = null,
  terminalCount = 0,
  opening = false,
  compact = false,
  onOpenTerminal,
  onRefreshCapabilities,
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [infoOpen, setInfoOpen] = useState(false);
  const rootRef = useRef(null);

  const availability = describeTerminalAvailability(capabilities, capabilitiesError);
  const shells = Array.isArray(capabilities?.shells) ? capabilities.shells : [];
  const maxTerminals = Number.isInteger(capabilities?.max_terminals) && capabilities.max_terminals > 0
    ? capabilities.max_terminals
    : null;
  const atLimit = Boolean(maxTerminals && terminalCount >= maxTerminals);
  const defaultShell = shells.find((s) => s.id === defaultShellId) || shells[0] || null;

  useEffect(() => {
    if (!menuOpen && !infoOpen) return undefined;
    const onPointerDown = (e) => {
      if (!rootRef.current?.contains(e.target)) {
        setMenuOpen(false);
        setInfoOpen(false);
      }
    };
    const onKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        setMenuOpen(false);
        setInfoOpen(false);
      }
    };
    window.addEventListener('pointerdown', onPointerDown);
    window.addEventListener('keydown', onKeyDown, true);
    return () => {
      window.removeEventListener('pointerdown', onPointerDown);
      window.removeEventListener('keydown', onKeyDown, true);
    };
  }, [menuOpen, infoOpen]);

  // Estado inicial cargando capacidades
  if (availability.status === 'loading') {
    return (
      <div ref={rootRef} style={{ position: 'relative', display: 'inline-flex', alignItems: 'center' }}>
        <button
          type="button"
          disabled
          title={availability.reason}
          aria-label="Nueva terminal (comprobando disponibilidad)"
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 5,
            padding: compact ? '3px 7px' : '3px 9px',
            borderRadius: 6,
            border: '1px solid var(--line)',
            background: 'transparent',
            color: 'var(--muted)',
            fontSize: 12,
            opacity: 0.65,
          }}
        >
          {compact ? <Plus size={13} /> : <Terminal size={13} />}
          {!compact && <span>Nueva terminal</span>}
        </button>
      </div>
    );
  }

  // Función desactivada (`PRAXEON_TERMINAL=0`), sin PTY, sin shells o error: explica por qué en lugar de fallar
  if (!availability.available) {
    return (
      <div ref={rootRef} style={{ position: 'relative', display: 'inline-flex', alignItems: 'center' }}>
        <button
          type="button"
          aria-expanded={infoOpen}
          aria-haspopup="dialog"
          title={availability.reason}
          onClick={() => setInfoOpen((v) => !v)}
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 5,
            padding: compact ? '3px 7px' : '3px 9px',
            borderRadius: 6,
            border: '1px solid var(--line)',
            background: infoOpen ? 'var(--hover)' : 'transparent',
            color: 'var(--muted)',
            fontSize: 12,
          }}
        >
          <AlertCircle size={13} style={{ color: 'var(--bad)' }} />
          {!compact && <span>Nueva terminal</span>}
        </button>

        {infoOpen && (
          <div role="dialog" aria-label={availability.title} style={{ ...POPOVER_STYLE, padding: 12, gap: 8 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, color: 'var(--text)' }}>
              <AlertCircle size={14} style={{ color: 'var(--bad)', flexShrink: 0 }} />
              <span>{availability.title}</span>
            </div>
            <p style={{ color: 'var(--muted)', lineHeight: 1.45 }}>{availability.reason}</p>
            {availability.hint && (
              <div style={{ padding: '6px 8px', borderRadius: 6, background: 'var(--bg)', border: '1px solid var(--line)', fontSize: 'var(--fs-code)', color: 'var(--text)', lineHeight: 1.4, overflowWrap: 'anywhere' }}>
                {availability.hint}
              </div>
            )}
            {onRefreshCapabilities && (
              <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 2 }}>
                <button
                  type="button"
                  className="btn btn-secondary"
                  style={{ padding: '3px 9px', fontSize: 'var(--fs-label)' }}
                  onClick={() => {
                    onRefreshCapabilities();
                    setInfoOpen(false);
                  }}
                >
                  <RefreshCw size={12} />
                  Comprobar de nuevo
                </button>
              </div>
            )}
          </div>
        )}
      </div>
    );
  }

  const handlePrimaryClick = () => {
    setMenuOpen(false);
    onOpenTerminal?.(defaultShell?.id || null, { rememberDefault: false });
  };

  const handleSelectShell = (shellId) => {
    setMenuOpen(false);
    onOpenTerminal?.(shellId, { rememberDefault: true });
  };

  const primaryTitle = atLimit
    ? `Límite de terminales alcanzado (${terminalCount}/${maxTerminals})`
    : defaultShell
      ? `Nueva terminal (${defaultShell.label})`
      : 'Nueva terminal';

  return (
    <div ref={rootRef} style={{ position: 'relative', display: 'inline-flex', alignItems: 'center' }}>
      <div style={{ display: 'inline-flex', alignItems: 'stretch', border: '1px solid var(--line)', borderRadius: 6, overflow: 'hidden' }}>
        <button
          type="button"
          disabled={opening}
          title={primaryTitle}
          aria-label={compact ? primaryTitle : undefined}
          onClick={handlePrimaryClick}
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 5,
            padding: compact ? '3px 7px' : '3px 8px',
            border: 0,
            background: 'transparent',
            color: atLimit ? 'var(--muted)' : 'var(--text)',
            fontSize: 12,
            whiteSpace: 'nowrap',
            opacity: opening ? 0.6 : 1,
          }}
        >
          {compact ? <Plus size={13} /> : <Terminal size={13} />}
          {!compact && <span>Nueva terminal</span>}
        </button>

        <button
          type="button"
          disabled={opening}
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          aria-label="Elegir shell"
          title="Elegir shell"
          onClick={() => setMenuOpen((v) => !v)}
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: '3px 5px',
            border: 0,
            borderLeft: '1px solid var(--line)',
            background: menuOpen ? 'var(--hover)' : 'transparent',
            color: 'var(--muted)',
          }}
        >
          <ChevronDown size={12} />
        </button>
      </div>

      {menuOpen && (
        <div role="menu" aria-label="Seleccionar shell" style={POPOVER_STYLE}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '4px 9px 2px', fontSize: 'var(--fs-label)', color: 'var(--muted)', letterSpacing: '0.04em', textTransform: 'uppercase' }}>
            <span>Shell detectada</span>
            {maxTerminals && <span>{terminalCount}/{maxTerminals}</span>}
          </div>
          {shells.map((shell) => (
            <ShellOption
              key={shell.id}
              shell={shell}
              isDefault={shell.id === defaultShell?.id}
              disabled={opening}
              onSelect={handleSelectShell}
            />
          ))}
          <div style={{ padding: '4px 9px 2px', borderTop: '1px solid var(--line)', marginTop: 2, fontSize: 'var(--fs-label)', color: 'var(--muted)' }}>
            La shell elegida se recuerda por defecto.
          </div>
        </div>
      )}
    </div>
  );
}
