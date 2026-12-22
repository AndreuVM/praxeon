// Apertura segura de enlaces externos desde la interfaz (terminal, visor, etc.).
//
// Solo admite http(s) válidos (rechaza javascript:, file:, data:, blob:, vbscript:…) y jamás navega la ventana actual:
// en la aplicación de escritorio delega en `window.pywebview.api.open_external` si existe, y en el navegador abre una
// pestaña aislada (`noopener,noreferrer`).

const MAX_URL_LENGTH = 2048;

function hasControlChar(text) {
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

/** Devuelve la URL normalizada si es un enlace http(s) seguro, o `null` si se rechaza. */
export function parseSafeExternalUrl(raw) {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > MAX_URL_LENGTH || hasControlChar(trimmed)) return null;
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
  if (!parsed.hostname) return null;
  return parsed.href;
}

/**
 * Abre un enlace externo sin navegar nunca la ventana actual.
 * Devuelve `true` si la URL era segura y se despachó su apertura; `false` si se rechazó.
 */
export function openExternalUrl(raw, { win = typeof window !== 'undefined' ? window : null } = {}) {
  const safeUrl = parseSafeExternalUrl(raw);
  if (!safeUrl || !win) return false;

  const nativeOpener = win.pywebview?.api?.open_external;
  if (typeof nativeOpener === 'function') {
    try {
      nativeOpener(safeUrl);
      return true;
    } catch {
      // Si el puente nativo falla, cae al método seguro del navegador (sin navegar la ventana actual)
    }
  }

  if (typeof win.open !== 'function') return false;
  try {
    const popup = win.open(safeUrl, '_blank', 'noopener,noreferrer');
    if (popup) popup.opener = null;
    return true;
  } catch {
    return false;
  }
}
