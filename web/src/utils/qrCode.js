/**
 * Codificador QR ISO/IEC 18004 en modo Byte con corrección de errores nivel M (versiones 1–14).
 * Sin dependencias externas: genera la matriz booleana y un SVG compacto para emparejamiento físico (AR-06).
 */

// [totalCodewords, ecPerBlock, g1Blocks, g1Data, g2Blocks, g2Data] — ISO/IEC 18004 Tabla 9 (Nivel M)
const VERSION_SPEC_M = [
  null,
  [26, 10, 1, 16, 0, 0],
  [44, 16, 1, 28, 0, 0],
  [70, 26, 1, 44, 0, 0],
  [100, 18, 2, 32, 0, 0],
  [134, 24, 2, 43, 0, 0],
  [172, 16, 4, 27, 0, 0],
  [196, 18, 4, 31, 0, 0],
  [242, 22, 2, 38, 2, 39],
  [292, 22, 3, 36, 2, 37],
  [346, 26, 4, 43, 1, 44],
  [404, 30, 1, 50, 4, 51],
  [466, 22, 6, 36, 2, 37],
  [532, 22, 8, 37, 1, 38],
  [581, 24, 4, 40, 5, 41],
];

// Centros de patrones de alineación — ISO/IEC 18004 Anexo E Tabla E.1
const ALIGNMENT_CENTERS = [
  null,
  [],
  [6, 18],
  [6, 22],
  [6, 26],
  [6, 30],
  [6, 34],
  [6, 22, 38],
  [6, 24, 42],
  [6, 26, 46],
  [6, 28, 50],
  [6, 30, 54],
  [6, 32, 58],
  [6, 34, 62],
  [6, 26, 46, 66],
];

// Aritmética GF(256) con polinomio primitivo 0x11D (x^8 + x^4 + x^3 + x^2 + 1)
const GF_EXP = new Uint8Array(512);
const GF_LOG = new Uint8Array(256);
(() => {
  let x = 1;
  for (let i = 0; i < 255; i += 1) {
    GF_EXP[i] = x;
    GF_LOG[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i += 1) {
    GF_EXP[i] = GF_EXP[i - 255];
  }
})();

export function gfMul(a, b) {
  if (a === 0 || b === 0) return 0;
  return GF_EXP[GF_LOG[a] + GF_LOG[b]];
}

function rsGeneratorPoly(degree) {
  let poly = new Uint8Array([1]);
  for (let i = 0; i < degree; i += 1) {
    const next = new Uint8Array(poly.length + 1);
    const factor = GF_EXP[i];
    for (let j = 0; j < poly.length; j += 1) {
      next[j] ^= poly[j];
      next[j + 1] ^= gfMul(poly[j], factor);
    }
    poly = next;
  }
  return poly;
}

export function rsComputeRemainder(data, ecCount) {
  const gen = rsGeneratorPoly(ecCount);
  const rem = new Uint8Array(ecCount);
  for (let i = 0; i < data.length; i += 1) {
    const factor = data[i] ^ rem[0];
    rem.copyWithin(0, 1);
    rem[ecCount - 1] = 0;
    if (factor !== 0) {
      for (let j = 0; j < ecCount; j += 1) {
        rem[j] ^= gfMul(gen[j + 1], factor);
      }
    }
  }
  return rem;
}

function bchRemainder(value, poly, polyDegree) {
  let rem = value << polyDegree;
  for (let bit = 17; bit >= polyDegree; bit -= 1) {
    if ((rem >>> bit) & 1) {
      rem ^= poly << (bit - polyDegree);
    }
  }
  return rem;
}

/** Información de formato de 15 bits para nivel M (`00`) y máscara `0..7`. */
export function computeFormatBitsM(mask) {
  const data = mask & 0x07; // Nivel M = 00 << 3
  const bits = (data << 10) | bchRemainder(data, 0x537, 10);
  return bits ^ 0x5412;
}

/** Información de versión de 18 bits para versiones >= 7. */
export function computeVersionBits(version) {
  return (version << 12) | bchRemainder(version, 0x1f25, 12);
}

function selectVersion(byteLen) {
  for (let v = 1; v < VERSION_SPEC_M.length; v += 1) {
    const [, , g1b, g1d, g2b, g2d] = VERSION_SPEC_M[v];
    const dataCapacityBytes = g1b * g1d + g2b * g2d;
    const countBits = v <= 9 ? 8 : 16;
    const neededBits = 4 + countBits + byteLen * 8;
    if (neededBits <= dataCapacityBytes * 8) return v;
  }
  throw new Error(`Texto demasiado largo para el generador QR integrado (${byteLen} bytes).`);
}

function encodeDataCodewords(bytes, version) {
  const [, , g1b, g1d, g2b, g2d] = VERSION_SPEC_M[version];
  const capacityBytes = g1b * g1d + g2b * g2d;
  const capacityBits = capacityBytes * 8;
  const bits = [];

  const pushBits = (val, len) => {
    for (let i = len - 1; i >= 0; i -= 1) bits.push((val >>> i) & 1);
  };

  pushBits(0b0100, 4); // Modo Byte
  pushBits(bytes.length, version <= 9 ? 8 : 16);
  for (let i = 0; i < bytes.length; i += 1) pushBits(bytes[i], 8);

  // Terminador (hasta 4 ceros) y relleno a límite de byte
  const term = Math.min(4, capacityBits - bits.length);
  for (let i = 0; i < term; i += 1) bits.push(0);
  while (bits.length % 8 !== 0) bits.push(0);

  const codewords = new Uint8Array(capacityBytes);
  let byteIdx = 0;
  for (let i = 0; i < bits.length; i += 8) {
    let b = 0;
    for (let j = 0; j < 8; j += 1) b = (b << 1) | bits[i + j];
    codewords[byteIdx++] = b;
  }
  const padBytes = [0xec, 0x11];
  let padIdx = 0;
  while (byteIdx < capacityBytes) {
    codewords[byteIdx++] = padBytes[padIdx];
    padIdx ^= 1;
  }
  return codewords;
}

function interleaveBlocks(dataCodewords, version) {
  const [totalCodewords, ecPerBlock, g1b, g1d, g2b, g2d] = VERSION_SPEC_M[version];
  const blocks = [];
  const ecBlocks = [];
  let offset = 0;

  for (let i = 0; i < g1b; i += 1) {
    const blk = dataCodewords.subarray(offset, offset + g1d);
    offset += g1d;
    blocks.push(blk);
    ecBlocks.push(rsComputeRemainder(blk, ecPerBlock));
  }
  for (let i = 0; i < g2b; i += 1) {
    const blk = dataCodewords.subarray(offset, offset + g2d);
    offset += g2d;
    blocks.push(blk);
    ecBlocks.push(rsComputeRemainder(blk, ecPerBlock));
  }

  const out = new Uint8Array(totalCodewords);
  let pos = 0;
  const maxDataLen = Math.max(g1d, g2d);
  for (let i = 0; i < maxDataLen; i += 1) {
    for (let b = 0; b < blocks.length; b += 1) {
      if (i < blocks[b].length) out[pos++] = blocks[b][i];
    }
  }
  for (let i = 0; i < ecPerBlock; i += 1) {
    for (let b = 0; b < ecBlocks.length; b += 1) {
      out[pos++] = ecBlocks[b][i];
    }
  }
  return out;
}

function buildFunctionGrid(version) {
  const size = 17 + 4 * version;
  const isFunc = Array.from({ length: size }, () => new Uint8Array(size));
  const modules = Array.from({ length: size }, () => new Uint8Array(size));

  const setFunc = (r, c, dark) => {
    if (r < 0 || c < 0 || r >= size || c >= size) return;
    isFunc[r][c] = 1;
    modules[r][c] = dark ? 1 : 0;
  };

  // Patrones de búsqueda (3 esquinas) + separador blanco de 1 módulo
  const drawFinder = (top, left) => {
    for (let dr = -1; dr <= 7; dr += 1) {
      for (let dc = -1; dc <= 7; dc += 1) {
        const r = top + dr;
        const c = left + dc;
        if (r < 0 || c < 0 || r >= size || c >= size) continue;
        const inOuter = dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6;
        const dark =
          inOuter &&
          (dr === 0 || dr === 6 || dc === 0 || dc === 6 || (dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4));
        setFunc(r, c, dark);
      }
    }
  };
  drawFinder(0, 0);
  drawFinder(0, size - 7);
  drawFinder(size - 7, 0);

  // Patrones de alineación
  const centers = ALIGNMENT_CENTERS[version];
  for (let i = 0; i < centers.length; i += 1) {
    for (let j = 0; j < centers.length; j += 1) {
      const cr = centers[i];
      const cc = centers[j];
      const onTopLeft = i === 0 && j === 0;
      const onTopRight = i === 0 && j === centers.length - 1;
      const onBottomLeft = i === centers.length - 1 && j === 0;
      if (onTopLeft || onTopRight || onBottomLeft) continue;
      for (let dr = -2; dr <= 2; dr += 1) {
        for (let dc = -2; dc <= 2; dc += 1) {
          const dist = Math.max(Math.abs(dr), Math.abs(dc));
          setFunc(cr + dr, cc + dc, dist === 0 || dist === 2);
        }
      }
    }
  }

  // Patrones de sincronización (fila 6 y columna 6)
  for (let i = 8; i < size - 8; i += 1) {
    if (!isFunc[6][i]) setFunc(6, i, i % 2 === 0);
    if (!isFunc[i][6]) setFunc(i, 6, i % 2 === 0);
  }

  // Reservar áreas de formato y módulo oscuro fijo
  for (let i = 0; i <= 8; i += 1) {
    if (!isFunc[8][i]) setFunc(8, i, false);
    if (!isFunc[i][8]) setFunc(i, 8, false);
  }
  for (let i = size - 8; i < size; i += 1) {
    if (!isFunc[8][i]) setFunc(8, i, false);
    if (!isFunc[i][8]) setFunc(i, 8, false);
  }
  setFunc(4 * version + 9, 8, true);

  // Información de versión (versiones >= 7)
  if (version >= 7) {
    const vBits = computeVersionBits(version);
    for (let i = 0; i < 18; i += 1) {
      const dark = Boolean((vBits >>> i) & 1);
      const a = Math.floor(i / 3);
      const b = size - 11 + (i % 3);
      setFunc(a, b, dark);
      setFunc(b, a, dark);
    }
  }

  return { size, isFunc, modules };
}

function placeDataBits(modules, isFunc, codewords) {
  const size = modules.length;
  let bitIdx = 0;
  const totalBits = codewords.length * 8;
  let upward = true;

  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5; // saltar columna de sincronización
    for (let step = 0; step < size; step += 1) {
      const r = upward ? size - 1 - step : step;
      for (let dx = 0; dx < 2; dx += 1) {
        const c = right - dx;
        if (isFunc[r][c]) continue;
        let dark = false;
        if (bitIdx < totalBits) {
          const byte = codewords[bitIdx >>> 3];
          dark = Boolean((byte >>> (7 - (bitIdx & 7))) & 1);
          bitIdx += 1;
        }
        modules[r][c] = dark ? 1 : 0;
      }
    }
    upward = !upward;
  }
}

function maskBit(mask, r, c) {
  switch (mask) {
    case 0: return (r + c) % 2 === 0;
    case 1: return r % 2 === 0;
    case 2: return c % 3 === 0;
    case 3: return (r + c) % 3 === 0;
    case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
    case 5: return ((r * c) % 2) + ((r * c) % 3) === 0;
    case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0;
    case 7: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0;
    default: return false;
  }
}

function writeFormatBits(grid, mask) {
  const size = grid.length;
  const bits = computeFormatBitsM(mask);
  const bitAt = (i) => (bits >>> i) & 1;

  // Copia 1 alrededor del buscador superior izquierdo (bit 14 -> bit 0)
  const copy1Coords = [
    [8, 0], [8, 1], [8, 2], [8, 3], [8, 4], [8, 5], [8, 7], [8, 8],
    [7, 8], [5, 8], [4, 8], [3, 8], [2, 8], [1, 8], [0, 8],
  ];
  for (let idx = 0; idx < 15; idx += 1) {
    const [r, c] = copy1Coords[idx];
    grid[r][c] = bitAt(14 - idx);
  }

  // Copia 2 (inferior izquierda + superior derecha)
  for (let i = 0; i < 7; i += 1) {
    grid[size - 1 - i][8] = bitAt(14 - i);
  }
  for (let i = 0; i < 8; i += 1) {
    grid[8][size - 8 + i] = bitAt(7 - i);
  }
}

function penaltyScore(grid) {
  const size = grid.length;
  let score = 0;

  // Regla 1: corridas de >= 5 módulos del mismo color
  const scoreRuns = (get) => {
    for (let a = 0; a < size; a += 1) {
      let runColor = get(a, 0);
      let runLen = 1;
      for (let b = 1; b < size; b += 1) {
        const cur = get(a, b);
        if (cur === runColor) {
          runLen += 1;
        } else {
          if (runLen >= 5) score += 3 + (runLen - 5);
          runColor = cur;
          runLen = 1;
        }
      }
      if (runLen >= 5) score += 3 + (runLen - 5);
    }
  };
  scoreRuns((r, c) => grid[r][c]);
  scoreRuns((c, r) => grid[r][c]);

  // Regla 2: bloques 2x2 homogéneos
  for (let r = 0; r < size - 1; r += 1) {
    for (let c = 0; c < size - 1; c += 1) {
      const v = grid[r][c];
      if (v === grid[r][c + 1] && v === grid[r + 1][c] && v === grid[r + 1][c + 1]) {
        score += 3;
      }
    }
  }

  // Regla 3: patrones tipo buscador 1:1:3:1:1 con 4 blancos a un lado
  const pA = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0];
  const pB = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1];
  const matchPattern = (get, fixed, start, pat) => {
    for (let k = 0; k < 11; k += 1) {
      if (get(fixed, start + k) !== pat[k]) return false;
    }
    return true;
  };
  for (let a = 0; a < size; a += 1) {
    for (let start = 0; start <= size - 11; start += 1) {
      if (matchPattern((r, c) => grid[r][c], a, start, pA) || matchPattern((r, c) => grid[r][c], a, start, pB)) score += 40;
      if (matchPattern((c, r) => grid[r][c], a, start, pA) || matchPattern((c, r) => grid[r][c], a, start, pB)) score += 40;
    }
  }

  // Regla 4: equilibrio de módulos oscuros respecto al 50 %
  let dark = 0;
  for (let r = 0; r < size; r += 1) {
    for (let c = 0; c < size; c += 1) dark += grid[r][c];
  }
  const percent = (dark * 100) / (size * size);
  score += Math.floor(Math.abs(percent - 50) / 5) * 10;

  return score;
}

/**
 * Genera la matriz QR (nivel M) para un texto UTF-8.
 * Devuelve `{ version, size, mask, modules }` donde `modules[r][c]` es `0` o `1`.
 */
export function generateQrMatrix(text) {
  const bytes = new TextEncoder().encode(String(text || ''));
  const version = selectVersion(bytes.length);
  const dataCw = encodeDataCodewords(bytes, version);
  const finalCw = interleaveBlocks(dataCw, version);
  const { size, isFunc, modules } = buildFunctionGrid(version);
  placeDataBits(modules, isFunc, finalCw);

  let bestMask = 0;
  let bestScore = Infinity;
  let bestGrid = null;

  for (let mask = 0; mask < 8; mask += 1) {
    const candidate = modules.map((row, r) =>
      row.map((val, c) => (isFunc[r][c] ? val : (maskBit(mask, r, c) ? val ^ 1 : val))),
    );
    writeFormatBits(candidate, mask);
    const sc = penaltyScore(candidate);
    if (sc < bestScore) {
      bestScore = sc;
      bestMask = mask;
      bestGrid = candidate;
    }
  }

  return { version, size, mask: bestMask, modules: bestGrid };
}

/**
 * Convierte el texto en un elemento `<svg>` (string) listo para mostrar con zona tranquila (quiet zone) de 4 módulos.
 */
export function generateQrSvgPath(text, quietZone = 4) {
  const qr = generateQrMatrix(text);
  const dim = qr.size + quietZone * 2;
  const parts = [];
  for (let r = 0; r < qr.size; r += 1) {
    for (let c = 0; c < qr.size; c += 1) {
      if (qr.modules[r][c]) {
        parts.push(`M${c + quietZone},${r + quietZone}h1v1h-1z`);
      }
    }
  }
  return {
    ...qr,
    viewBoxSize: dim,
    pathData: parts.join(''),
  };
}
