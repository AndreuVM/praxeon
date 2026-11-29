import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Camera, Check, Copy, KeyRound, QrCode, ShieldAlert, ShieldCheck, X } from 'lucide-react';
import { completeRemotePairing, parsePairingInput } from '../../services/remoteApi';
import { setApiKey } from '../../services/api';
import { extractPairParam, scopeCapabilities } from '../../utils/remotePolicy';

function defaultDeviceName() {
  if (typeof navigator === 'undefined') return 'Dispositivo móvil';
  const ua = navigator.userAgent || '';
  if (/iPhone/i.test(ua)) return 'iPhone';
  if (/iPad/i.test(ua)) return 'iPad';
  if (/Android/i.test(ua)) return 'Móvil Android';
  return 'Dispositivo móvil';
}

function formatRetryWait(seconds) {
  if (!seconds || seconds <= 0) return 'unos minutos';
  if (seconds < 60) return `${seconds} s`;
  const mins = Math.ceil(seconds / 60);
  return `${mins} min`;
}

/**
 * Pantalla móvil de emparejamiento físico QR o código manual (AR-05 · RM-006).
 * - Escanea QR mediante BarcodeDetector nativo cuando el navegador lo soporta.
 * - Acepta código manual `<pair_id>.<pair_secret>` o JSON copiado del QR.
 * - Si el dispositivo recibe alcance `total`, muestra una sola vez `remote_operator_token`
 *   con botón de copia antes de entrar a la PWA.
 */
export default function RemotePairingView({ onPaired, onLocalKeyEntered, pausedReason = null }) {
  const [rawCode, setRawCode] = useState('');
  const [deviceName, setDeviceName] = useState(defaultDeviceName);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(pausedReason || '');
  const [scannerOpen, setScannerOpen] = useState(false);
  const [scannerError, setScannerError] = useState('');
  const [pairedOperatorReveal, setPairedOperatorReveal] = useState(null);
  const [copiedToken, setCopiedToken] = useState(false);
  const [showLocalKey, setShowLocalKey] = useState(false);
  const [localKeyInput, setLocalKeyInput] = useState('');

  const videoRef = useRef(null);
  const streamRef = useRef(null);
  const scanTimerRef = useRef(null);

  const canScanNative =
    typeof window !== 'undefined' &&
    typeof navigator !== 'undefined' &&
    Boolean(navigator.mediaDevices?.getUserMedia) &&
    typeof window.BarcodeDetector === 'function';

  // Leer ?pair=... o #pair=... una sola vez y limpiarlo inmediatamente de la URL del navegador
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const param = extractPairParam(window.location.search, window.location.hash);
    if (!param) return;
    setRawCode(param);
    try {
      const cleanUrl = new URL(window.location.href);
      cleanUrl.searchParams.delete('pair');
      cleanUrl.hash = '';
      window.history.replaceState(null, '', cleanUrl.pathname + cleanUrl.search);
    } catch {
      // ignorar si history está restringido
    }
  }, []);

  const stopScanner = useCallback(() => {
    if (scanTimerRef.current) {
      clearInterval(scanTimerRef.current);
      scanTimerRef.current = null;
    }
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((t) => {
        try { t.stop(); } catch { /* noop */ }
      });
      streamRef.current = null;
    }
    setScannerOpen(false);
  }, []);

  useEffect(() => () => stopScanner(), [stopScanner]);

  const submitPairingCode = useCallback(async (inputText, chosenName) => {
    const parsed = parsePairingInput(inputText);
    if (!parsed) {
      setError('El código no tiene un formato válido. Pega el código <id>.<secreto> o escanea el QR del escritorio.');
      return;
    }
    setSubmitting(true);
    setError('');
    try {
      const data = await completeRemotePairing({
        pairId: parsed.pair_id,
        pairSecret: parsed.pair_secret,
        manualCode: parsed.manual_code,
        deviceName: chosenName,
      });
      if (data?.remote_operator_token) {
        // Mostrar una única vez el token de operador para dispositivos con alcance 'total'
        setPairedOperatorReveal(data);
      } else {
        onPaired?.(data);
      }
    } catch (err) {
      if (err?.status === 503) {
        setError('El acceso remoto está pausado desde el escritorio. Reanúdalo allí para emparejar.');
      } else if (err?.status === 429) {
        setError(`Demasiados intentos de emparejamiento. Espera ${formatRetryWait(err.retryAfter)} antes de volver a intentarlo.`);
      } else {
        setError(err?.message || 'Código de emparejamiento inválido o caducado.');
      }
    } finally {
      setSubmitting(false);
    }
  }, [onPaired]);

  const startScanner = async () => {
    setScannerError('');
    if (!canScanNative) {
      setScannerError('Tu navegador no admite escaneo QR nativo. Usa la cámara del sistema o pega el código manual.');
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: 'environment' } },
        audio: false,
      });
      streamRef.current = stream;
      setScannerOpen(true);
      const detector = new window.BarcodeDetector({ formats: ['qr_code'] });

      setTimeout(() => {
        if (videoRef.current) {
          videoRef.current.srcObject = stream;
          videoRef.current.play().catch(() => {});
        }
      }, 40);

      scanTimerRef.current = setInterval(async () => {
        const video = videoRef.current;
        if (!video || video.readyState < 2) return;
        try {
          const codes = await detector.detect(video);
          const raw = codes?.[0]?.rawValue;
          if (raw) {
            stopScanner();
            setRawCode(raw);
            submitPairingCode(raw, deviceName);
          }
        } catch {
          // frame aún no listo
        }
      }, 350);
    } catch (err) {
      stopScanner();
      setScannerError(err?.message || 'No se pudo acceder a la cámara. Comprueba los permisos o pega el código manual.');
    }
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    submitPairingCode(rawCode, deviceName);
  };

  const handleLocalKeySubmit = (e) => {
    e.preventDefault();
    if (!localKeyInput.trim()) return;
    setApiKey(localKeyInput.trim());
    onLocalKeyEntered?.();
  };

  // Paso 2 (solo si scope === 'total'): mostrar el token de operador una única vez
  if (pairedOperatorReveal) {
    const dev = pairedOperatorReveal.device || {};
    const token = pairedOperatorReveal.remote_operator_token;
    const caps = scopeCapabilities(dev.scope || 'total');
    return (
      <div className="remote-auth-shell">
        <div className="remote-card" style={{ maxWidth: '460px', width: '100%', gap: '16px' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '10px', color: 'var(--bad)' }}>
            <ShieldAlert size={22} />
            <h1 style={{ fontSize: '18px', fontWeight: 600 }}>Guarda tu token de operador remoto</h1>
          </div>
          <p style={{ color: 'var(--muted)', fontSize: 'var(--fs-ui)', lineHeight: 1.55 }}>
            El dispositivo <strong style={{ color: 'var(--text)' }}>{dev.name || 'Móvil'}</strong> se ha emparejado con alcance{' '}
            <strong style={{ color: caps.tone }}>{caps.label}</strong>. Para lanzar o aprobar misiones en modo{' '}
            <strong style={{ color: 'var(--bad)' }}>Full Access</strong> necesitarás este token exclusivo del dispositivo.
          </p>
          <div
            style={{
              background: 'var(--bg)',
              border: '1px solid var(--bad)',
              borderRadius: 'var(--r-card)',
              padding: '12px',
              display: 'flex',
              flexDirection: 'column',
              gap: '10px',
            }}
          >
            <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)', textTransform: 'uppercase', letterSpacing: '0.06em' }}>
              X-Remote-Operator-Token (se muestra una sola vez)
            </div>
            <div style={{ fontFamily: 'var(--font-mono)', fontSize: '13px', overflowWrap: 'anywhere', userSelect: 'text', color: 'var(--text)' }}>
              {token}
            </div>
            <button
              type="button"
              className="btn btn-secondary"
              style={{ alignSelf: 'flex-start' }}
              onClick={() => {
                navigator.clipboard?.writeText(token);
                setCopiedToken(true);
                setTimeout(() => setCopiedToken(false), 2000);
              }}
            >
              {copiedToken ? <Check size={14} /> : <Copy size={14} />}
              <span>{copiedToken ? 'Copiado' : 'Copiar token'}</span>
            </button>
          </div>
          <p style={{ color: 'var(--muted)', fontSize: 'var(--fs-secondary)', lineHeight: 1.5 }}>
            Guárdalo en tu gestor de contraseñas. En esta pestaña ya queda activo en memoria, pero nunca se persiste en{' '}
            <code>localStorage</code> y el servidor solo conserva su hash.
          </p>
          <button
            type="button"
            className="btn btn-primary"
            style={{ width: '100%', minHeight: '44px' }}
            onClick={() => onPaired?.(pairedOperatorReveal)}
          >
            <ShieldCheck size={16} />
            <span>Ya lo he guardado, entrar a PRAXEON</span>
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="remote-auth-shell">
      <div className="remote-card" style={{ maxWidth: '460px', width: '100%', gap: '18px' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
          <div
            style={{
              width: '38px',
              height: '38px',
              borderRadius: '10px',
              background: 'var(--bg)',
              border: '1px solid var(--line)',
              display: 'grid',
              placeItems: 'center',
              flexShrink: 0,
            }}
          >
            <QrCode size={18} style={{ color: 'var(--accent)' }} />
          </div>
          <div>
            <h1 style={{ fontSize: '18px', fontWeight: 600 }}>Conectar con tu PRAXEON</h1>
            <p style={{ color: 'var(--muted)', fontSize: 'var(--fs-secondary)' }}>
              Empareja este dispositivo con un código QR de un solo uso generado en tu escritorio.
            </p>
          </div>
        </div>

        {error && (
          <div
            role="alert"
            style={{
              padding: '10px 12px',
              borderRadius: 'var(--r-card)',
              border: '1px solid var(--bad)',
              background: 'rgba(224, 122, 118, 0.1)',
              color: 'var(--bad)',
              fontSize: 'var(--fs-secondary)',
              lineHeight: 1.45,
            }}
          >
            {error}
          </div>
        )}

        {scannerOpen ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
            <div style={{ position: 'relative', borderRadius: 'var(--r-card)', overflow: 'hidden', border: '1px solid var(--line)', background: '#000' }}>
              <video ref={videoRef} playsInline muted style={{ width: '100%', maxHeight: '280px', objectFit: 'cover', display: 'block' }} />
            </div>
            <button type="button" className="btn btn-secondary" onClick={stopScanner} style={{ minHeight: '42px' }}>
              <X size={15} />
              <span>Cerrar cámara</span>
            </button>
          </div>
        ) : (
          <button
            type="button"
            className="btn btn-secondary"
            onClick={startScanner}
            style={{ width: '100%', minHeight: '44px' }}
          >
            <Camera size={16} />
            <span>{canScanNative ? 'Escanear QR con la cámara' : 'Escanear QR (si el navegador lo permite)'}</span>
          </button>
        )}

        {scannerError && (
          <div style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)', lineHeight: 1.45 }}>
            {scannerError}
          </div>
        )}

        <form onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
          <div>
            <label htmlFor="remote-device-name" style={{ display: 'block', fontSize: 'var(--fs-secondary)', color: 'var(--muted)', marginBottom: '5px' }}>
              Nombre de este dispositivo
            </label>
            <input
              id="remote-device-name"
              type="text"
              maxLength={64}
              value={deviceName}
              onChange={(e) => setDeviceName(e.target.value)}
              placeholder="Ej. iPhone personal"
              style={{ width: '100%', minHeight: '42px' }}
              disabled={submitting}
            />
          </div>

          <div>
            <label htmlFor="remote-pair-code" style={{ display: 'block', fontSize: 'var(--fs-secondary)', color: 'var(--muted)', marginBottom: '5px' }}>
              Código de emparejamiento o contenido del QR
            </label>
            <textarea
              id="remote-pair-code"
              rows={3}
              value={rawCode}
              onChange={(e) => { setRawCode(e.target.value); if (error) setError(''); }}
              placeholder="Pega aquí el código <pair_id>.<secreto> o el JSON del QR"
              autoComplete="off"
              autoCorrect="off"
              autoCapitalize="off"
              spellCheck={false}
              style={{ width: '100%', fontFamily: 'var(--font-mono)', fontSize: '12px', resize: 'vertical' }}
              disabled={submitting}
            />
          </div>

          <button
            type="submit"
            className="btn btn-primary"
            disabled={submitting || !rawCode.trim()}
            style={{ width: '100%', minHeight: '44px' }}
          >
            {submitting ? 'Emparejando…' : 'Emparejar dispositivo'}
          </button>
        </form>

        <div style={{ borderTop: '1px solid var(--line)', paddingTop: '12px' }}>
          {!showLocalKey ? (
            <button
              type="button"
              onClick={() => setShowLocalKey(true)}
              style={{
                background: 'none',
                border: 0,
                padding: 0,
                color: 'var(--muted)',
                fontSize: 'var(--fs-secondary)',
                display: 'inline-flex',
                alignItems: 'center',
                gap: '6px',
              }}
            >
              <KeyRound size={13} />
              <span>Acceso avanzado con clave de API</span>
            </button>
          ) : (
            <form onSubmit={handleLocalKeySubmit} style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
              <label htmlFor="remote-local-key" style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)' }}>
                Clave de API (solo si eres operador con clave directa)
              </label>
              <div style={{ display: 'flex', gap: '8px' }}>
                <input
                  id="remote-local-key"
                  type="password"
                  value={localKeyInput}
                  onChange={(e) => setLocalKeyInput(e.target.value)}
                  placeholder="PRAXEON_API_KEY"
                  autoComplete="off"
                  style={{ flex: 1, minHeight: '40px' }}
                />
                <button type="submit" className="btn btn-secondary" disabled={!localKeyInput.trim()}>
                  Entrar
                </button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
