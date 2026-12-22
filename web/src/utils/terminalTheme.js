// Tema de xterm.js derivado de las variables CSS de PRAXEON (soporta tema oscuro y tema claro).
//
// Lee `--bg`, `--surface`, `--text`, `--muted`, `--accent`, `--ok`, `--bad`, `--line` y `--font-mono`.
// Detecta automáticamente si el fondo es claro u oscuro por su luminancia relativa para elegir una paleta ANSI legible.

const DARK_DEFAULTS = {
  bg: '#0e1013',
  surface: '#15181c',
  line: '#22262c',
  text: '#e4e6e9',
  muted: '#80888f',
  accent: '#7aa2f7',
  ok: '#6fbf8b',
  bad: '#e07a76',
  fontMono: "'Geist Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
};

const LIGHT_DEFAULTS = {
  bg: '#f7f8fa',
  surface: '#ffffff',
  line: '#d8dde6',
  text: '#1b1f24',
  muted: '#5f6b7a',
  accent: '#2b5fd9',
  ok: '#1f7a44',
  bad: '#c93c37',
  fontMono: "'Geist Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
};

/** Parsea colores `#rgb`, `#rrggbb`, `rgb(...)` o `rgba(...)` a `[r, g, b]` (0–255), o `null` si no se reconoce. */
export function parseCssColor(value) {
  if (typeof value !== 'string') return null;
  const s = value.trim();
  if (!s) return null;

  const hex3 = /^#([0-9a-f]{3})$/i.exec(s);
  if (hex3) {
    return hex3[1].split('').map((c) => parseInt(c + c, 16));
  }
  const hex6 = /^#([0-9a-f]{6})(?:[0-9a-f]{2})?$/i.exec(s);
  if (hex6) {
    const h = hex6[1];
    return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
  }
  const rgb = /^rgba?\(\s*([0-9.]+)[\s,]+([0-9.]+)[\s,]+([0-9.]+)/i.exec(s);
  if (rgb) {
    return [Number(rgb[1]), Number(rgb[2]), Number(rgb[3])].map((n) => Math.max(0, Math.min(255, Math.round(n))));
  }
  return null;
}

/** Luminancia relativa WCAG (0 = negro, 1 = blanco). Devuelve `null` si el color no se puede interpretar. */
export function relativeLuminance(color) {
  const rgb = parseCssColor(color);
  if (!rgb) return null;
  const [r, g, b] = rgb.map((c) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function withAlpha(color, alpha, fallback) {
  const rgb = parseCssColor(color);
  if (!rgb) return fallback;
  return `rgba(${rgb[0]}, ${rgb[1]}, ${rgb[2]}, ${alpha})`;
}

function pickVar(vars, name, fallback) {
  const v = vars?.[name];
  return typeof v === 'string' && v.trim() ? v.trim() : fallback;
}

/**
 * Construye `{ theme, fontFamily, isLight }` para xterm.js a partir de un mapa de variables CSS.
 * Si no se indica `isLight`, se deduce de la luminancia de `--bg` (o de `colorScheme`).
 */
export function buildTerminalTheme(vars = {}, { isLight: explicitLight } = {}) {
  const rawBg = pickVar(vars, '--bg', '');
  const lum = relativeLuminance(rawBg);
  let isLight;
  if (typeof explicitLight === 'boolean') {
    isLight = explicitLight;
  } else if (lum !== null) {
    isLight = lum > 0.45;
  } else {
    isLight = String(vars?.colorScheme || '').toLowerCase().trim() === 'light';
  }

  const base = isLight ? LIGHT_DEFAULTS : DARK_DEFAULTS;
  const bg = rawBg || base.bg;
  const surface = pickVar(vars, '--surface', base.surface);
  const line = pickVar(vars, '--line', base.line);
  const text = pickVar(vars, '--text', base.text);
  const muted = pickVar(vars, '--muted', base.muted);
  const accent = pickVar(vars, '--accent', base.accent);
  const ok = pickVar(vars, '--ok', base.ok);
  const bad = pickVar(vars, '--bad', base.bad);
  const fontFamily = pickVar(vars, '--font-mono', base.fontMono);

  const selectionBg = withAlpha(accent, isLight ? 0.24 : 0.30, isLight ? 'rgba(43, 95, 217, 0.24)' : 'rgba(122, 162, 247, 0.30)');
  const selectionInactiveBg = withAlpha(muted, isLight ? 0.18 : 0.22, isLight ? 'rgba(95, 107, 122, 0.18)' : 'rgba(128, 136, 143, 0.22)');

  const theme = isLight
    ? {
        background: bg,
        foreground: text,
        cursor: accent,
        cursorAccent: bg,
        selectionBackground: selectionBg,
        selectionInactiveBackground: selectionInactiveBg,
        scrollbarSliderBackground: withAlpha(muted, 0.22, 'rgba(95, 107, 122, 0.22)'),
        scrollbarSliderHoverBackground: withAlpha(muted, 0.40, 'rgba(95, 107, 122, 0.40)'),
        scrollbarSliderActiveBackground: withAlpha(muted, 0.55, 'rgba(95, 107, 122, 0.55)'),
        black: text,
        red: bad,
        green: ok,
        yellow: '#9a6700',
        blue: accent,
        magenta: '#8250df',
        cyan: '#0e7490',
        white: line,
        brightBlack: muted,
        brightRed: '#b91c1c',
        brightGreen: '#15803d',
        brightYellow: '#b45309',
        brightBlue: '#1d4ed8',
        brightMagenta: '#7e22ce',
        brightCyan: '#0f766e',
        brightWhite: surface,
      }
    : {
        background: bg,
        foreground: text,
        cursor: accent,
        cursorAccent: bg,
        selectionBackground: selectionBg,
        selectionInactiveBackground: selectionInactiveBg,
        scrollbarSliderBackground: withAlpha(muted, 0.22, 'rgba(128, 136, 143, 0.22)'),
        scrollbarSliderHoverBackground: withAlpha(muted, 0.42, 'rgba(128, 136, 143, 0.42)'),
        scrollbarSliderActiveBackground: withAlpha(muted, 0.58, 'rgba(128, 136, 143, 0.58)'),
        black: surface,
        red: bad,
        green: ok,
        yellow: '#d8b46a',
        blue: accent,
        magenta: '#bb9af7',
        cyan: '#7dcfff',
        white: text,
        brightBlack: muted,
        brightRed: '#f08f8b',
        brightGreen: '#86d6a2',
        brightYellow: '#e6c884',
        brightBlue: '#9ab8ff',
        brightMagenta: '#cfaeff',
        brightCyan: '#9de0ff',
        brightWhite: '#ffffff',
      };

  return { theme, fontFamily, isLight };
}

/** Lee las variables CSS vigentes del elemento (o `:root`) y devuelve el tema de xterm.js. */
export function readTerminalTheme(element = null) {
  if (typeof window === 'undefined' || typeof window.getComputedStyle !== 'function') {
    return buildTerminalTheme({});
  }
  const target = element || (typeof document !== 'undefined' ? document.documentElement : null);
  if (!target) return buildTerminalTheme({});
  const cs = window.getComputedStyle(target);
  return buildTerminalTheme({
    '--bg': cs.getPropertyValue('--bg'),
    '--surface': cs.getPropertyValue('--surface'),
    '--line': cs.getPropertyValue('--line'),
    '--text': cs.getPropertyValue('--text'),
    '--muted': cs.getPropertyValue('--muted'),
    '--accent': cs.getPropertyValue('--accent'),
    '--ok': cs.getPropertyValue('--ok'),
    '--bad': cs.getPropertyValue('--bad'),
    '--font-mono': cs.getPropertyValue('--font-mono'),
    colorScheme: cs.colorScheme,
  });
}
