import { describe, expect, it, vi } from 'vitest';
import { openExternalUrl, parseSafeExternalUrl } from './safeExternalLink.js';
import { classifyTerminalKey } from './terminalKeys.js';
import { buildTerminalTheme, parseCssColor, relativeLuminance } from './terminalTheme.js';

describe('safeExternalLink: validación y apertura segura', () => {
  it('acepta http y https válidos y rechaza esquemas peligrosos o basura', () => {
    expect(parseSafeExternalUrl('https://example.com/docs?q=1')).toBe('https://example.com/docs?q=1');
    expect(parseSafeExternalUrl('http://localhost:5173/test')).toBe('http://localhost:5173/test');
    for (const bad of [
      '',
      null,
      'javascript:alert(1)',
      'JAVASCRIPT:alert(1)',
      'file:///C:/Windows/System32/cmd.exe',
      'data:text/html,<script>alert(1)</script>',
      'blob:https://example.com/123',
      'vbscript:msgbox(1)',
      'mailto:user@example.com',
      'https://example.com/\nnewline',
      `https://example.com/${'a'.repeat(2100)}`,
    ]) {
      expect(parseSafeExternalUrl(bad)).toBeNull();
    }
  });

  it('usa el manejador nativo de pywebview si existe sin tocar window.open ni location', () => {
    const openExternal = vi.fn();
    const winOpen = vi.fn();
    const win = {
      location: { href: 'http://127.0.0.1:8000/' },
      open: winOpen,
      pywebview: { api: { open_external: openExternal } },
    };

    expect(openExternalUrl('https://praxeon.dev/docs', { win })).toBe(true);
    expect(openExternal).toHaveBeenCalledWith('https://praxeon.dev/docs');
    expect(winOpen).not.toHaveBeenCalled();
    expect(win.location.href).toBe('http://127.0.0.1:8000/');
  });

  it('en navegador usa window.open con noopener,noreferrer y anula opener, sin navegar la ventana', () => {
    const fakePopup = { opener: { dangerous: true } };
    const winOpen = vi.fn(() => fakePopup);
    const win = { location: { href: 'http://127.0.0.1:8000/' }, open: winOpen };

    expect(openExternalUrl('https://github.com/AndreuVM/praxeon', { win })).toBe(true);
    expect(winOpen).toHaveBeenCalledWith('https://github.com/AndreuVM/praxeon', '_blank', 'noopener,noreferrer');
    expect(fakePopup.opener).toBeNull();
    expect(win.location.href).toBe('http://127.0.0.1:8000/');

    expect(openExternalUrl('javascript:alert(1)', { win })).toBe(false);
    expect(winOpen).toHaveBeenCalledTimes(1);
  });
});

describe('terminalTheme: variables CSS claro y oscuro', () => {
  it('parsea colores hex y rgb y calcula luminancia', () => {
    expect(parseCssColor('#0e1013')).toEqual([14, 16, 19]);
    expect(parseCssColor('#fff')).toEqual([255, 255, 255]);
    expect(parseCssColor('rgb(248, 250, 252)')).toEqual([248, 250, 252]);
    expect(parseCssColor('no-color')).toBeNull();
    expect(relativeLuminance('#0e1013')).toBeLessThan(0.1);
    expect(relativeLuminance('#ffffff')).toBeGreaterThan(0.9);
  });

  it('construye tema oscuro desde las variables CSS de PRAXEON Sereno', () => {
    const res = buildTerminalTheme({
      '--bg': '#0e1013',
      '--surface': '#15181c',
      '--text': '#e4e6e9',
      '--muted': '#80888f',
      '--accent': '#7aa2f7',
      '--ok': '#6fbf8b',
      '--bad': '#e07a76',
      '--font-mono': "'Geist Mono', monospace",
    });
    expect(res.isLight).toBe(false);
    expect(res.fontFamily).toBe("'Geist Mono', monospace");
    expect(res.theme).toMatchObject({
      background: '#0e1013',
      foreground: '#e4e6e9',
      cursor: '#7aa2f7',
      green: '#6fbf8b',
      red: '#e07a76',
      brightBlack: '#80888f',
    });
  });

  it('detecta automáticamente tema claro cuando --bg es luminoso', () => {
    const res = buildTerminalTheme({
      '--bg': '#f8fafc',
      '--surface': '#ffffff',
      '--text': '#111827',
      '--accent': '#2563eb',
      '--ok': '#16a34a',
      '--bad': '#dc2626',
    });
    expect(res.isLight).toBe(true);
    expect(res.theme).toMatchObject({
      background: '#f8fafc',
      foreground: '#111827',
      cursor: '#2563eb',
      green: '#16a34a',
      red: '#dc2626',
    });
  });
});

describe('terminalKeys: copiar/pegar y Ctrl+C hacia la shell', () => {
  const key = (overrides) => ({ type: 'keydown', ctrlKey: false, shiftKey: false, altKey: false, metaKey: false, key: '', code: '', ...overrides });

  it('Ctrl+C (sin Shift) SIEMPRE pasa a la shell, haya o no selección', () => {
    expect(classifyTerminalKey(key({ ctrlKey: true, key: 'c' }), { hasSelection: false })).toBe('pass');
    expect(classifyTerminalKey(key({ ctrlKey: true, key: 'c' }), { hasSelection: true })).toBe('pass');
    expect(classifyTerminalKey(key({ ctrlKey: true, key: 'c' }), { isMac: true, hasSelection: true })).toBe('pass');
  });

  it('Ctrl+Shift+C copia y Ctrl+Shift+V pega', () => {
    expect(classifyTerminalKey(key({ ctrlKey: true, shiftKey: true, key: 'C' }))).toBe('copy');
    expect(classifyTerminalKey(key({ ctrlKey: true, shiftKey: true, key: 'V' }))).toBe('paste');
  });

  it('en macOS Cmd+C copia solo si hay selección y Cmd+V pega', () => {
    expect(classifyTerminalKey(key({ metaKey: true, key: 'c' }), { isMac: true, hasSelection: true })).toBe('copy');
    expect(classifyTerminalKey(key({ metaKey: true, key: 'c' }), { isMac: true, hasSelection: false })).toBe('pass');
    expect(classifyTerminalKey(key({ metaKey: true, key: 'v' }), { isMac: true })).toBe('paste');
  });

  it('Ctrl+` burbujea a la aplicación y keyup siempre pasa', () => {
    expect(classifyTerminalKey(key({ ctrlKey: true, code: 'Backquote', key: '`' }))).toBe('bubble');
    expect(classifyTerminalKey({ type: 'keyup', ctrlKey: true, shiftKey: true, key: 'C' })).toBe('pass');
  });
});
