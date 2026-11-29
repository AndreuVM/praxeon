import { describe, expect, it } from 'vitest';
import {
  computeFormatBitsM,
  computeVersionBits,
  generateQrMatrix,
  generateQrSvgPath,
  gfMul,
  rsComputeRemainder,
} from './qrCode';

describe('qrCode ISO/IEC 18004 (Nivel M)', () => {
  it('calcula constantes BCH exactas de formato y versión según ISO/IEC 18004', () => {
    // Nivel M (00), máscara 0 (000) -> 0x5412 (Anexo C)
    expect(computeFormatBitsM(0)).toBe(0x5412);
    // Nivel M (00), máscara 1 (001) -> 0x5125
    expect(computeFormatBitsM(1)).toBe(0x5125);
    // Versión 7 -> 0x07C94 (Anexo D)
    expect(computeVersionBits(7)).toBe(0x07c94);
  });

  it('cumple síndrome Reed-Solomon igual a cero en todas las raíces del generador', () => {
    const data = new Uint8Array([0x40, 0xd2, 0x75, 0x47, 0x76, 0x17, 0x32, 0x06, 0x27, 0x26, 0x96, 0xc6, 0xc6, 0x96, 0x70, 0xec]);
    const ecCount = 10;
    const rem = rsComputeRemainder(data, ecCount);
    const full = new Uint8Array(data.length + ecCount);
    full.set(data, 0);
    full.set(rem, data.length);

    // Evaluar el polinomio codeword en alpha^0 .. alpha^(ecCount-1) debe dar 0 en GF(256)
    let alpha = 1;
    for (let root = 0; root < ecCount; root += 1) {
      let acc = 0;
      for (let i = 0; i < full.length; i += 1) {
        acc = gfMul(acc, alpha) ^ full[i];
      }
      expect(acc).toBe(0);
      alpha = gfMul(alpha, 2);
    }
  });

  it('coloca los 3 buscadores, patrones de sincronización y módulo oscuro en payloads de emparejamiento', () => {
    const payload = JSON.stringify({
      type: 'praxeon-pair',
      version: 1,
      host_id: 'a1b2c3d4e5f60718',
      pair_id: 'pair_1234567890abcdef',
      pair_secret: 'secret_9876543210fedcba_extra',
      scope: 'controlar',
    });
    const qr = generateQrMatrix(payload);
    expect(qr.version).toBeGreaterThanOrEqual(7);
    expect(qr.size).toBe(17 + 4 * qr.version);

    // Buscar el patrón 7x7 superior izquierdo (borde negro, anillo blanco, centro 3x3 negro)
    for (let i = 0; i < 7; i += 1) {
      expect(qr.modules[0][i]).toBe(1);
      expect(qr.modules[6][i]).toBe(1);
      expect(qr.modules[i][0]).toBe(1);
      expect(qr.modules[i][6]).toBe(1);
    }
    expect(qr.modules[3][3]).toBe(1);
    expect(qr.modules[1][1]).toBe(0);
    // Módulo oscuro fijo ISO/IEC 18004
    expect(qr.modules[4 * qr.version + 9][8]).toBe(1);
    // Patrón de sincronización fila 6
    expect(qr.modules[6][8]).toBe(1);
    expect(qr.modules[6][9]).toBe(0);
  });

  it('genera path SVG válido para deep-link VPN/Tailscale', () => {
    const svg = generateQrSvgPath('https://mi-pc.tail1234.ts.net/?pair=abc123.secret_xyz_456');
    expect(svg.viewBoxSize).toBe(svg.size + 8);
    expect(svg.pathData.startsWith('M4,4h1v1h-1z')).toBe(true);
    expect(svg.pathData.length).toBeGreaterThan(200);
  });
});
