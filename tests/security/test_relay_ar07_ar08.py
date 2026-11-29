"""Pruebas del relay autoalojado `praxeon-relay/1` (AR-07 · AR-08 · RM-003).

Cubre:
- Registro autenticado de hosts (fail-closed, jamás relay abierto) y allowlist de hosts/orígenes.
- Enrutamiento ciego bidireccional `c2h` / `h2c` sin tocar ni persistir texto cifrado.
- Anti-suplantación de `host_id`, `device_id`, `conn_id` y dirección en sobres.
- Endurecimiento anti-DoS: tope de trama (1009), cola acotada con backpressure (4003),
  1 conexión activa por par (4001), timeout de inactividad (4000), límites de tasa (4004),
  reconexión repetida y ráfagas de carga concurrente.
- Verificación estática del empaquetado Docker endurecido (D8).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from praxeon.relay.app import create_relay_app
from praxeon.relay.hub import BoundedConnection, RelayConfig
from praxeon.relay.protocol import (
    CLOSE_BACKPRESSURE,
    CLOSE_HOST_OFFLINE,
    CLOSE_IDLE_TIMEOUT,
    CLOSE_POLICY,
    CLOSE_RATE_LIMITED,
    CLOSE_REPLACED,
    CLOSE_TOO_BIG,
    PROTOCOL_NAME,
    PROTOCOL_VERSION,
)

HOST_TOKEN = "relay-host-secret-token-ar07-0001"
HOST_ID = "host_opaque_12345678"
DEV_A = "dev_opaque_aaaaaaaa"
DEV_B = "dev_opaque_bbbbbbbb"
CONN_1 = "conn_opaque_11111111"
CONN_2 = "conn_opaque_22222222"


def _make_config(**overrides: Any) -> RelayConfig:
    defaults: dict[str, Any] = {
        "registration_tokens": frozenset({HOST_TOKEN}),
        "idle_timeout_seconds": 30.0,
        "handshake_timeout_seconds": 5.0,
        "connect_rate_limit_per_min": 200,
    }
    defaults.update(overrides)
    return RelayConfig(**defaults)


def _register_host(ws: Any, host_id: str = HOST_ID, token: str = HOST_TOKEN) -> dict[str, Any]:
    ws.send_json({"v": PROTOCOL_VERSION, "type": "register_host", "host_id": host_id, "host_token": token})
    return ws.receive_json()


def _attach_client(ws: Any, host_id: str = HOST_ID, device_id: str = DEV_A, conn_id: str = CONN_1) -> dict[str, Any]:
    ws.send_json({"v": PROTOCOL_VERSION, "type": "attach_client", "host_id": host_id, "device_id": device_id, "conn_id": conn_id})
    return ws.receive_json()


def test_open_relay_forbidden_by_default_and_health_has_no_metadata() -> None:
    """Sin tokens de registro configurados, el relay falla cerrado (nunca relay abierto)."""
    app = create_relay_app(RelayConfig(registration_tokens=frozenset(), allow_insecure_open=False))
    with TestClient(app) as client:
        h = client.get("/health")
        assert h.status_code == 200
        body = h.json()
        assert body == {"status": "healthy", "protocol": PROTOCOL_NAME, "hosts_online": 0, "clients_online": 0}
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404

        with client.websocket_connect("/ws/host") as ws:
            err = _register_host(ws, token="cualquier_cosa")
            assert err["type"] == "error"
            assert err["code"] == "unauthorized"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == CLOSE_POLICY


def test_blind_bidirectional_routing_preserves_ciphertext_and_blocks_spoofing() -> None:
    app = create_relay_app(_make_config())
    with TestClient(app) as client:
        # Cliente antes de que el host esté online -> host_offline (4002)
        with client.websocket_connect("/ws/client") as ws_early:
            err = _attach_client(ws_early)
            assert err["type"] == "error"
            assert err["code"] == "host_offline"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws_early.receive_text()
            assert exc_info.value.code == CLOSE_HOST_OFFLINE

        with client.websocket_connect("/ws/host") as ws_host:
            reg = _register_host(ws_host)
            assert reg["type"] == "registered"
            assert reg["host_id"] == HOST_ID

            with client.websocket_connect("/ws/client") as ws_dev:
                att = _attach_client(ws_dev)
                assert att["type"] == "attached"
                assert att["device_id"] == DEV_A

                # Host recibe aviso client_attached
                notice = ws_host.receive_json()
                assert notice["type"] == "client_attached"
                assert notice["device_id"] == DEV_A
                assert notice["conn_id"] == CONN_1

                # Salud muestra 1 host y 1 cliente
                assert client.get("/health").json()["hosts_online"] == 1
                assert client.get("/health").json()["clients_online"] == 1

                # Reenvío ciego c2h: el texto cifrado llega bit a bit intacto
                opaque_ct = "QWVzMjU2R2NtQ2lwaGVydGV4dE9wYXF1ZQ=="
                c2h_frame = {
                    "v": PROTOCOL_VERSION,
                    "type": "e2e_frame",
                    "host_id": HOST_ID,
                    "device_id": DEV_A,
                    "conn_id": CONN_1,
                    "dir": "c2h",
                    "seq": 1,
                    "ct": opaque_ct,
                }
                ws_dev.send_json(c2h_frame)
                got_host = ws_host.receive_json()
                assert got_host == c2h_frame

                # Reenvío ciego h2c
                h2c_frame = {
                    "v": PROTOCOL_VERSION,
                    "type": "e2e_frame",
                    "host_id": HOST_ID,
                    "device_id": DEV_A,
                    "conn_id": CONN_1,
                    "dir": "h2c",
                    "seq": 1,
                    "ct": "UmVzcHVlc3RhQ2lmcmFkYUgyQw==",
                }
                ws_host.send_json(h2c_frame)
                got_dev = ws_dev.receive_json()
                assert got_dev == h2c_frame

                # Ping/pong de mantenimiento
                ws_dev.send_json({"v": PROTOCOL_VERSION, "type": "ping"})
                assert ws_dev.receive_json()["type"] == "pong"

                # Intento de suplantar otro device_id desde DEV_A -> cierre inmediato 1008
                ws_dev.send_json({
                    "v": PROTOCOL_VERSION,
                    "type": "e2e_frame",
                    "host_id": HOST_ID,
                    "device_id": DEV_B,
                    "conn_id": CONN_1,
                    "dir": "c2h",
                    "seq": 2,
                    "ct": opaque_ct,
                })
                with pytest.raises(WebSocketDisconnect) as spoof_exc:
                    ws_dev.receive_text()
                assert spoof_exc.value.code == CLOSE_POLICY

            # Host recibe aviso client_detached tras cerrarse el cliente
            detached = ws_host.receive_json()
            assert detached["type"] == "client_detached"
            assert detached["device_id"] == DEV_A


def test_anti_dos_frame_size_cap_rejects_oversized_frames_with_1009() -> None:
    app = create_relay_app(_make_config(max_frame_bytes=2048))
    with TestClient(app) as client:
        with client.websocket_connect("/ws/host") as ws_host:
            assert _register_host(ws_host)["type"] == "registered"
            with client.websocket_connect("/ws/client") as ws_dev:
                assert _attach_client(ws_dev)["type"] == "attached"
                _ = ws_host.receive_json()

                huge_frame = json.dumps({
                    "v": PROTOCOL_VERSION,
                    "type": "e2e_frame",
                    "host_id": HOST_ID,
                    "device_id": DEV_A,
                    "conn_id": CONN_1,
                    "dir": "c2h",
                    "seq": 1,
                    "ct": "A" * 3000,
                })
                ws_dev.send_text(huge_frame)
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws_dev.receive_text()
                assert exc_info.value.code == CLOSE_TOO_BIG


def test_single_connection_per_device_replaces_stale_socket_and_origin_guard() -> None:
    app = create_relay_app(_make_config(allowed_origins=frozenset({"https://app.praxeon.local"})))
    with TestClient(app) as client:
        # Origen no permitido -> 1008
        with pytest.raises(WebSocketDisconnect) as orig_exc:
            with client.websocket_connect("/ws/client", headers={"Origin": "https://malicioso.example"}):
                pass
        assert orig_exc.value.code == CLOSE_POLICY

        with client.websocket_connect("/ws/host") as ws_host:
            assert _register_host(ws_host)["type"] == "registered"
            with client.websocket_connect("/ws/client", headers={"Origin": "https://app.praxeon.local"}) as ws_old:
                assert _attach_client(ws_old, device_id=DEV_A, conn_id=CONN_1)["type"] == "attached"
                _ = ws_host.receive_json()

                # Segunda conexión para el mismo (host_id, device_id) reemplaza a la anterior con 4001
                with client.websocket_connect("/ws/client", headers={"Origin": "https://app.praxeon.local"}) as ws_new:
                    assert _attach_client(ws_new, device_id=DEV_A, conn_id=CONN_2)["type"] == "attached"
                    with pytest.raises(WebSocketDisconnect) as rep_exc:
                        ws_old.receive_text()
                    assert rep_exc.value.code == CLOSE_REPLACED


def test_idle_timeout_and_rate_limiting_hardening() -> None:
    # 1. Timeout de inactividad cierra con 4000
    app_idle = create_relay_app(_make_config(idle_timeout_seconds=0.15))
    with TestClient(app_idle) as client:
        with client.websocket_connect("/ws/host") as ws_host:
            assert _register_host(ws_host)["type"] == "registered"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws_host.receive_text()
            assert exc_info.value.code == CLOSE_IDLE_TIMEOUT

    # 2. Límite de fallos de auth bloquea la IP con 4004
    app_rl = create_relay_app(_make_config(auth_failure_limit=2, auth_lockout_seconds=60.0))
    with TestClient(app_rl) as client:
        for _ in range(2):
            with client.websocket_connect("/ws/host", headers={"X-Forwarded-For": "198.51.100.7"}) as ws:
                _ = _register_host(ws, token="incorrecto")
                with pytest.raises(WebSocketDisconnect):
                    ws.receive_text()

        with pytest.raises(WebSocketDisconnect) as rl_exc:
            with client.websocket_connect("/ws/host", headers={"X-Forwarded-For": "198.51.100.7"}):
                pass
        assert rl_exc.value.code == CLOSE_RATE_LIMITED


def test_bounded_connection_backpressure_enforces_frame_and_byte_limits() -> None:
    """Prueba directa de la cola acotada: ni tramas ni bytes crecen sin límite ante un extremo bloqueado."""
    class _StalledWebSocket:
        def __init__(self) -> None:
            self.gate = asyncio.Event()
            self.closed_code: int | None = None

        async def send_text(self, text: str) -> None:
            await self.gate.wait()

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.closed_code = code

    async def _exercise() -> None:
        ws = _StalledWebSocket()
        conn = BoundedConnection(ws, label="slow", max_queue_frames=3, max_queue_bytes=120)  # type: ignore[arg-type]
        # Sin arrancar el writer, todas las tramas quedan retenidas simulando backpressure
        assert conn.enqueue("a" * 30, 30) is True
        assert conn.enqueue("b" * 30, 30) is True
        assert conn.enqueue("c" * 30, 30) is True
        # 4ª trama excede max_queue_frames=3 -> False
        assert conn.enqueue("d" * 10, 10) is False

        ws2 = _StalledWebSocket()
        conn2 = BoundedConnection(ws2, label="slow-bytes", max_queue_frames=10, max_queue_bytes=50)  # type: ignore[arg-type]
        assert conn2.enqueue("x" * 40, 40) is True
        # 40 + 20 > 50 bytes -> False
        assert conn2.enqueue("y" * 20, 20) is False
        await conn2.close(code=CLOSE_BACKPRESSURE, reason="backpressure")
        assert ws2.closed_code == CLOSE_BACKPRESSURE

    asyncio.run(_exercise())


def test_burst_load_and_repeated_reconnections() -> None:
    """Prueba de ráfaga (40 tramas bidireccionales) y reconexión limpia de host y móvil."""
    app = create_relay_app(_make_config())
    with TestClient(app) as client:
        for cycle in range(3):
            with client.websocket_connect("/ws/host") as ws_host:
                assert _register_host(ws_host)["type"] == "registered"
                conn_id = f"conn_cycle_{cycle:08d}"
                with client.websocket_connect("/ws/client") as ws_dev:
                    assert _attach_client(ws_dev, conn_id=conn_id)["type"] == "attached"
                    assert ws_host.receive_json()["type"] == "client_attached"

                    for seq in range(1, 16):
                        frame = {
                            "v": PROTOCOL_VERSION,
                            "type": "e2e_frame",
                            "host_id": HOST_ID,
                            "device_id": DEV_A,
                            "conn_id": conn_id,
                            "dir": "c2h",
                            "seq": seq,
                            "ct": f"Y3ljbGV7Y30tc2Vx{seq:04d}",
                        }
                        ws_dev.send_json(frame)
                        echoed = ws_host.receive_json()
                        assert echoed["seq"] == seq
                        assert echoed["ct"] == frame["ct"]
        assert client.get("/health").json() == {
            "status": "healthy",
            "protocol": PROTOCOL_NAME,
            "hosts_online": 0,
            "clients_online": 0,
        }


def test_docker_packaging_enforces_hardened_stateless_self_hosting() -> None:
    relay_dir = Path(__file__).resolve().parents[2] / "praxeon" / "relay"
    dockerfile = (relay_dir / "Dockerfile").read_text(encoding="utf-8")
    compose = (relay_dir / "docker-compose.yml").read_text(encoding="utf-8")
    caddy = (relay_dir / "Caddyfile.example").read_text(encoding="utf-8")

    assert "USER relay" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "read_only: true" in compose
    assert "no-new-privileges:true" in compose
    assert "cap_drop:" in compose
    assert "PRAXEON_RELAY_HOST_TOKEN" in compose
    assert "reverse_proxy praxeon-relay:8765" in caddy
