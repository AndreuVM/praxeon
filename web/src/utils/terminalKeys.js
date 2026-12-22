// Reglas de teclado para la terminal interactiva (RQ-013, plan §3).
//
// Invariante clave: `Ctrl+C` (sin Shift) SIEMPRE llega a la shell como SIGINT, haya o no selección.
// Copiar y pegar van en `Ctrl+Shift+C` / `Ctrl+Shift+V` (y `Cmd+C` / `Cmd+V` en macOS, más clic derecho).

/** Detecta el atajo `Ctrl+\`` (mostrar/ocultar panel de terminal) de forma uniforme entre xterm y la app. */
export function isTerminalToggleShortcut(event) {
  if (!event || event.type !== 'keydown') return false;
  const key = typeof event.key === 'string' ? event.key.toLowerCase() : '';
  const code = typeof event.code === 'string' ? event.code : '';
  return Boolean(event.ctrlKey) && !event.shiftKey && !event.altKey && !event.metaKey && (code === 'Backquote' || key === '`');
}

/**
 * Clasifica un evento de teclado dentro de xterm.js:
 * - `'copy'`   → copiar la selección al portapapeles (no enviar a la shell)
 * - `'paste'`  → pegar desde el portapapeles mediante `term.paste()` (no enviar tecla cruda)
 * - `'bubble'` → dejar subir el atajo a la app (p. ej. `Ctrl+\`` para mostrar/ocultar el panel)
 * - `'pass'`   → entregar normalmente a xterm.js / la shell
 */
export function classifyTerminalKey(event, { isMac = false, hasSelection = false } = {}) {
  if (!event || event.type !== 'keydown') return 'pass';

  const key = typeof event.key === 'string' ? event.key.toLowerCase() : '';
  const ctrl = Boolean(event.ctrlKey);
  const shift = Boolean(event.shiftKey);
  const alt = Boolean(event.altKey);
  const meta = Boolean(event.metaKey);

  // Ctrl+C (sin Shift) SIEMPRE llega a la shell para interrumpir el proceso en curso
  if (ctrl && !shift && !alt && !meta && key === 'c') {
    return 'pass';
  }

  // Ctrl+Shift+C / Ctrl+Shift+V (estándar en terminales Linux/Windows)
  if (ctrl && shift && !alt && !meta) {
    if (key === 'c') return 'copy';
    if (key === 'v') return 'paste';
  }

  // En macOS: Cmd+C (si hay selección) y Cmd+V
  if (isMac && meta && !ctrl && !alt && !shift) {
    if (key === 'c' && hasSelection) return 'copy';
    if (key === 'v') return 'paste';
  }

  // Ctrl+` (atajo del panel de terminal en Fase 4): dejar que burbujee a la app sin ser tragado por xterm
  if (isTerminalToggleShortcut(event)) {
    return 'bubble';
  }

  return 'pass';
}
