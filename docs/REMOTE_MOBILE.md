# PRAXEON en móvil (acceso remoto PWA)

Controla tus workspaces y sesiones activas de PRAXEON desde el navegador de tu teléfono (iOS o Android) sin instalar aplicaciones de tiendas y sin abrir puertos en tu router.

La interfaz móvil es una **PWA instalable** servida por tu propio equipo con cuatro vistas adaptadas a pantalla pequeña —**Workspaces**, **Sesiones**, **Chat** y **Aprobaciones**— que reutiliza el mismo runtime supervisado del escritorio (políticas, recibos HMAC, aprobaciones humanas y streaming en vivo).

## Qué puedes hacer desde el móvil (y qué queda bloqueado)

- **Permitido (según alcance del dispositivo):** consultar todos los workspaces conocidos del escritorio sin cambiar el workspace activo local, abrir sesiones en curso o pasadas, enviar mensajes y lanzar misiones con la misma configuración (proveedor, modelo, supervisor, flujo, adjuntos y modo de ejecución), pausar/detener misiones, recibir notificaciones del sistema cuando se solicite confirmación humana y aprobar o vetar decisiones y nodos de workflow.
- **Siempre bloqueado desde remoto (`403`):** explorar el disco del host (`/v1/workspace/browse`), leer/editar archivos arbitrarios, cambiar el workspace del escritorio (`PUT /v1/workspace`), gestionar servidores MCP/skills, modificar ajustes del host, borrar sesiones o administrar dispositivos remotos.
- **Sin caché de datos privados:** el Service Worker (`sw.js`) solo cachea los recursos estáticos de la interfaz y jamás almacena respuestas de `/v1/*` ni `/ws/*`.

---

## Requisitos previos

1. Tener la interfaz web compilada (`web/dist`, o empaquetada en `praxeon/server/static`):
   ```bash
   cd web && npm ci && npm run build
   ```
2. Elegir cómo llega el teléfono hasta tu equipo por HTTPS (sin abrir puertos en el router). PRAXEON sigue escuchando **solo en `127.0.0.1`**.

| Transporte | ¿Instalar app en el móvil? | Cuándo elegirlo |
|---|:---:|---|
| **Tailscale Serve** *(recomendado)* | Sí (app Tailscale) | PRAXEON **no queda expuesto a internet público**: solo tus dispositivos acceden con HTTPS automático y cero dominio propio. |
| **Cloudflare Tunnel** | **No** (solo navegador) | Quieres conectar el teléfono sin instalar nada en él; conviene proteger la URL con Cloudflare Access. |
| **WireGuard + Caddy/nginx** | Sí (app WireGuard) | Prefieres tu propia VPN privada con terminación TLS local. |
| **Relay ciego autoalojado (`praxeon/relay/`)** | **No** | Despliegue avanzado en VPS propio con Docker y cifrado E2E `praxeon-relay/1` (ver sección final). |

---

## Paso 1. Conectar tu PC por HTTPS

### Opción A (recomendada): Tailscale Serve

1. Instala [Tailscale](https://tailscale.com) en tu PC y en tu teléfono con la misma cuenta.
2. En la consola web de Tailscale (**DNS**), activa **MagicDNS** y **HTTPS Certificates**.
3. Anota el nombre completo de tu equipo (p. ej. `mi-pc.tail1234.ts.net`, visible con `tailscale status`).
4. Comprueba el puerto local donde corre PRAXEON:
   - Si usas la **app de escritorio (`praxeon app`)**, el puerto estable se guarda en `.praxeon_cache/desktop.json` (p. ej. `61250`).
   - Si usas el **servidor web (`praxeon-web`)**, el puerto por defecto es `8000`.
5. Publica ese puerto local únicamente dentro de tu tailnet con HTTPS:
   ```powershell
   # Windows PowerShell (sustituye 61250 por tu puerto de desktop.json o 8000 si usas praxeon-web)
   tailscale serve --bg 61250
   # Si `tailscale` no está en el PATH de Windows:
   & "C:\Program Files\Tailscale\tailscale.exe" serve --bg 61250
   ```
   ```bash
   # Linux / macOS
   tailscale serve --bg 61250
   ```
   *(Si es la primera vez, Tailscale te mostrará un enlace para habilitar Serve en tu tailnet; ábrelo, pulsa Enable y repite el comando. Para desactivarlo después: `tailscale serve off`.)*
6. Arranca (o reinicia) PRAXEON autorizando tu dominio Tailscale junto al loopback local:

   **Con la app de escritorio (`praxeon app`):**
   ```powershell
   # Windows PowerShell
   $env:PRAXEON_ALLOWED_HOSTS  = "127.0.0.1,localhost,mi-pc.tail1234.ts.net"
   $env:PRAXEON_TLS_TERMINATED = "1"
   $env:PRAXEON_REQUIRE_TLS    = "1"
   praxeon app
   ```
   ```bash
   # Linux / macOS
   export PRAXEON_ALLOWED_HOSTS="127.0.0.1,localhost,mi-pc.tail1234.ts.net"
   export PRAXEON_TLS_TERMINATED=1
   export PRAXEON_REQUIRE_TLS=1
   praxeon app
   ```

   **Con el servidor web (`praxeon-web`):**
   ```bash
   export PRAXEON_ALLOWED_HOSTS="127.0.0.1,localhost,mi-pc.tail1234.ts.net"
   export PRAXEON_CORS_ORIGINS="https://mi-pc.tail1234.ts.net"
   export PRAXEON_TLS_TERMINATED=1
   export PRAXEON_REQUIRE_TLS=1
   praxeon-web --host 127.0.0.1 --port 8000
   ```

> **Importante:** incluye siempre `127.0.0.1,localhost` dentro de `PRAXEON_ALLOWED_HOSTS`; de lo contrario, la ventana local del escritorio dejará de pasar la comprobación de `Host`.

### Opción B (sin instalar nada en el móvil): Cloudflare Tunnel

1. Instala `cloudflared` en tu PC y apunta el túnel al puerto local de PRAXEON (`61250` para `praxeon app` o `8000` para `praxeon-web`):
   ```bash
   cloudflared tunnel --url http://127.0.0.1:8000
   ```
   *(Para uso habitual, crea un túnel nombrado con dominio propio y activa **Cloudflare Access** delante.)*
2. Copia el hostname `https://…` que genera `cloudflared` y arranca PRAXEON con `PRAXEON_ALLOWED_HOSTS="127.0.0.1,localhost,<tu-hostname>"`, `PRAXEON_CORS_ORIGINS="https://<tu-hostname>"`, `PRAXEON_TLS_TERMINATED=1` y `PRAXEON_REQUIRE_TLS=1`.

### Opción C: WireGuard + Caddy (o nginx)

Mantén PRAXEON en `127.0.0.1:8000` con `PRAXEON_ALLOWED_HOSTS="127.0.0.1,localhost,praxeon.wg.interno"`, `PRAXEON_TLS_TERMINATED=1`, `PRAXEON_REQUIRE_TLS=1` y termina TLS en tu interfaz WireGuard:

```caddyfile
praxeon.wg.interno {
    tls internal
    reverse_proxy 127.0.0.1:8000 {
        header_up X-Forwarded-Proto https
    }
}
```

---

## Paso 2. Emparejar el teléfono con código QR

El emparejamiento exige estar físicamente frente al escritorio: el código QR es de **un solo uso** y caduca por defecto en **2 minutos**.

1. En el escritorio de PRAXEON, abre **Ajustes → Acceso remoto** (o pulsa `Ctrl+K` y escribe *Acceso remoto*).
2. En **URL HTTPS de tu túnel/VPN**, escribe tu dirección completa (por ejemplo `https://mi-pc.tail1234.ts.net`).
   - Con esta URL rellena, el QR codifica un enlace clickable (`https://tu-url/?pair=…`) que abre directamente el navegador del teléfono.
   - Si la dejas vacía, el QR contiene un JSON en crudo para escanearlo desde el escáner integrado dentro de la web móvil.
3. Elige el **alcance** del dispositivo:
   - **`ver` (Solo lectura):** consulta workspaces, sesiones, chat y decisiones sin modificar ni aprobar.
   - **`controlar` (Control en sandbox):** permite chatear, lanzar misiones en modo aislado/restringido, pausar/parar y aprobar o rechazar decisiones.
   - **`total` (Acceso total):** añade la posibilidad de lanzar y aprobar misiones en **Full Access** (requiere marcar la confirmación explícita en el escritorio). Ver [FULL_ACCESS_POLICY.md](FULL_ACCESS_POLICY.md).
4. Pulsa **Generar código QR de emparejamiento**.
5. **En el teléfono:**
   - Escanea el QR con la cámara y abre el enlace en Chrome o Safari (el parámetro `?pair=` se limpia de la URL automáticamente), o abre `https://tu-url` y pega el código manual `<pair_id>.<secreto>`.
   - Pulsa **Emparejar dispositivo**. Recibirás cookies `HttpOnly; SameSite=Strict; Secure` con JWT de acceso (15 min) y refresco rotativo automático (7 días).
   - **Si elegiste alcance `total`:** la pantalla mostrará **una única vez** tu `X-Remote-Operator-Token` (`rop_…`). Guárdalo en tu gestor de contraseñas; el servidor solo conserva su hash (`scrypt`) y nunca acepta tu `PRAXEON_API_KEY` local desde el móvil.

---

## Paso 3. Instalar como app en la pantalla de inicio (PWA) y activar notificaciones

Una vez dentro de PRAXEON en el navegador móvil:
- **Android (Chrome):** menú `⋮` → **Instalar aplicación** (o *Añadir a pantalla de inicio*).
- **iOS (Safari):** botón **Compartir** → **Añadir a pantalla de inicio** (obligatorio en iOS 16.4+ para habilitar Web Push).

Al abrirla desde el icono se ejecuta a pantalla completa con barra de pestañas inferior y reconexión automática al recuperar cobertura o volver de segundo plano.

### Notificaciones del sistema en segundo plano (Web Push)

Para enterarte aunque estés fuera de la app o con la pantalla bloqueada:

1. Pulsa **Activar** en el aviso inicial o toca el icono de la campana en la cabecera de la PWA móvil y concede el permiso del navegador.
2. Puedes verificar la entrega al instante con **Probar notificación**.
3. Cuando PRAXEON pida confirmación humana (decisión en `REVIEW`, confirmación por paso o nodo de workflow), el servidor envía un aviso **Web Push** cifrado extremo a extremo con RFC 8291 (`aes128gcm`) y firmado con VAPID (`ES256`, usando `cryptography` de `praxeon[remote]`).
   - **Privacidad:** el mensaje push nunca incluye tokens, rutas locales ni comandos completos; solo indica el aviso y un enlace directo a `Aprobaciones`.
   - **Al tocar la notificación:** Android/iOS abre o enfoca la PWA directamente en la pestaña **Aprobaciones** de esa sesión.
   - **Limpieza automática:** al revocar un dispositivo, cerrar sesión en el móvil o recibir `404/410` del servicio push, su suscripción se elimina de `remote_devices.db`. Si el acceso remoto está pausado desde el escritorio, no se envían notificaciones push.
   - *(Requisito de red del PC: el equipo anfitrión necesita salida HTTPS hacia el servicio push del navegador del teléfono —por ejemplo FCM en Android o APNs Web Push en Safari—, además del túnel/VPN).* 

---

## Paso 4. Gobierno, alertas y controles desde el escritorio

Desde **Ajustes → Acceso remoto** en el escritorio local (nunca accesible desde el móvil) dispones de:

- **Pausar / Reanudar acceso remoto:** corta al instante todos los WebSockets y túneles activos y responde `503` a cualquier petición remota hasta que lo reanudes.
- **Revocación instantánea:** revoca un dispositivo individual o todos de golpe; su sesión queda invalidada al instante.
- **Rotación de credenciales:** rota el `X-Remote-Operator-Token` de cualquier dispositivo `total` (mostrándose una sola vez) o rota la identidad ECDSA P-256 del host.
- **Avisos del sistema operativo:** cada vez que un dispositivo `total` inicia o escribe en una sesión **Full Access**, el escritorio muestra una notificación nativa al instante.
- **Visor de auditoría remota y alertas:** registra cada acción en `.praxeon_cache/remote_audit.jsonl` (sin prompts ni tokens) y destaca automáticamente bloqueos por límite de tasa, denegaciones repetidas y actividad *Full Access*.

---

## Opción avanzada: relay ciego autoalojado E2E (`praxeon/relay/`)

Si cuentas con un VPS propio con Docker y dominio HTTPS, PRAXEON incluye un relay WebSocket sin estado ni almacenamiento en disco ([docker-compose.yml](../praxeon/relay/docker-compose.yml), [Caddyfile.example](../praxeon/relay/Caddyfile.example)) junto al protocolo cifrado extremo a extremo `praxeon-relay/1` (ECDSA/ECDH P-256 + HKDF-SHA256 + AES-256-GCM) y el conector saliente en proceso (`PRAXEON_RELAY_URL` + `PRAXEON_RELAY_HOST_TOKEN`).

> **Nota de estado actual:** el servidor relay, el conector saliente del escritorio (`RelayHostConnector`) y el motor Web Crypto (`web/src/services/relayE2E.js` y `relayTransport.js`) están implementados y probados extremo a extremo, mientras que la pantalla de emparejamiento móvil utiliza actualmente el flujo directo sobre HTTPS (Tailscale Serve, Cloudflare Tunnel o WireGuard + TLS).

---

## Solución de problemas frecuentes

| Síntoma | Causa más habitual | Solución |
|---|---|---|
| Al escanear el QR el móvil solo copia texto JSON y no abre el navegador | El campo **URL HTTPS de tu túnel/VPN** estaba vacío | Escribe `https://tu-dominio` en ese campo del panel y vuelve a generar el QR. |
| `400 Invalid host header` | El dominio del túnel no está en `PRAXEON_ALLOWED_HOSTS` | Reinicia PRAXEON con `PRAXEON_ALLOWED_HOSTS="127.0.0.1,localhost,<tu-dominio>"`. |
| Con Tailscale no carga nada en el móvil | Falta `tailscale serve`, falta activar HTTPS Certificates o el puerto no coincide con `praxeon app` | Comprueba **DNS → HTTPS Certificates** en Tailscale, revisa `.praxeon_cache/desktop.json` para ver el puerto real de `praxeon app` y ejecuta `tailscale serve --bg <puerto>`. |
| `426 Upgrade Required` | `PRAXEON_REQUIRE_TLS=1` está activo pero el proxy no envía `X-Forwarded-Proto: https` | Termina TLS con Tailscale Serve, Cloudflare Tunnel o Caddy (`header_up X-Forwarded-Proto https`). |
| Tras intentar activar notificaciones no llegan avisos al teléfono | Faltan permisos, en iOS no se instaló en pantalla de inicio o falta `praxeon[remote]` (`cryptography`) | Abre el icono instalado (en iOS), activa permisos en la campana y verifica `Probar notificación`. |
| Tras actualizar PRAXEON la interfaz móvil se ve desactualizada | Falta recompilar `web/dist` o el navegador conserva la vista abierta | Ejecuta `cd web && npm run build` y recarga la página en el teléfono. |

Para el modelo de amenazas completo y las garantías criptográficas, consulta [SECURITY.md](../SECURITY.md) y [FULL_ACCESS_POLICY.md](FULL_ACCESS_POLICY.md).
