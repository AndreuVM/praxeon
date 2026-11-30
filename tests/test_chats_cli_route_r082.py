"""Pruebas del endpoint DELETE /v1/chats/{chat_id}/cli y su política de seguridad (R-082)."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from praxeon.runtime.cli_pool import build_cli_pool_key
from praxeon.server.app import create_app
from praxeon.server.bootstrap import build_runtime_service
from praxeon.server.services.remote_devices import RemoteScope


class _DummyCliLLM:
    def __init__(self) -> None:
        self.alive = True
        self.closed = 0

    def has_alive_session(self) -> bool:
        return self.alive

    def is_tainted(self) -> bool:
        return False

    def end_session(self) -> None:
        self.closed += 1
        self.alive = False


def _make_key(provider: str = "agy") -> Any:
    return build_cli_pool_key(
        provider=provider,
        model="gemini-3.8-flash-medium",
        base_reasoning_level="medium",
        workspace_root=None,
        agy_tools=(),
        system_prompt="SYS",
    )


def test_delete_chat_cli_evicts_idle_and_respects_active_lease(tmp_path):
    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path))
    app = create_app(profile="dev", service=service)
    client = TestClient(app)

    # 1. Sin entrada en el pool: idempotente -> evicted=False
    r0 = client.delete("/v1/chats/c-inexistente/cli")
    assert r0.status_code == 200
    assert r0.json()["data"] == {"chat_id": "c-inexistente", "evicted": False, "cleared_approval_rules": 0}

    # 2. Entrada prestada (misión activa): NO se mata -> evicted=False
    active_llm = _DummyCliLLM()
    lease = service.cli_pool.acquire(chat_id="c-activo", key=_make_key(), factory=lambda: active_llm)
    r_busy = client.delete("/v1/chats/c-activo/cli")
    assert r_busy.status_code == 200
    assert r_busy.json()["data"] == {"chat_id": "c-activo", "evicted": False, "cleared_approval_rules": 0}
    assert active_llm.closed == 0
    assert active_llm.alive is True

    # 3. Al devolver al pool (ocioso), DELETE sí lo expulsa y llama a end_session()
    assert service.cli_pool.release(lease, keep=True) is True
    r_idle = client.delete("/v1/chats/c-activo/cli")
    assert r_idle.status_code == 200
    assert r_idle.json()["data"] == {"chat_id": "c-activo", "evicted": True, "cleared_approval_rules": 0}
    assert active_llm.closed == 1
    assert service.cli_pool.stats()["metrics"]["explicit_close"] == 1

    # 4. chat_id demasiado largo -> 400
    r_long = client.delete(f"/v1/chats/{'x' * 129}/cli")
    assert r_long.status_code == 400


def test_delete_chat_cli_enforces_remote_scope_and_pause(tmp_path):
    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path))
    app = create_app(profile="dev", service=service)
    remote_svc = service.get_remote_device_service()
    client = TestClient(app)

    def _pair(name: str, scope: RemoteScope) -> str:
        started = remote_svc.start_pairing(scope=scope)
        completed = remote_svc.complete_pairing(
            pair_id=started["pair_id"],
            pair_secret=started["pair_secret"],
            device_name=name,
        )
        return str(completed["tokens"]["access_token"])

    token_ver = _pair("Móvil solo lectura", RemoteScope.VER)
    token_ctrl = _pair("Móvil controlar", RemoteScope.CONTROLAR)

    # Dispositivo remoto con alcance 'ver' (solo lectura) -> 403
    r_ver = client.delete(
        "/v1/chats/c-remoto/cli",
        headers={"Authorization": f"Bearer {token_ver}"},
    )
    assert r_ver.status_code == 403

    # Poblar una entrada ociosa y liberarla desde dispositivo con alcance 'controlar' -> 200 y evicted=True
    llm = _DummyCliLLM()
    lease = service.cli_pool.acquire(chat_id="c-remoto", key=_make_key(), factory=lambda: llm)
    service.cli_pool.release(lease, keep=True)

    r_ctrl = client.delete(
        "/v1/chats/c-remoto/cli",
        headers={"Authorization": f"Bearer {token_ctrl}"},
    )
    assert r_ctrl.status_code == 200
    assert r_ctrl.json()["data"] == {"chat_id": "c-remoto", "evicted": True, "cleared_approval_rules": 0}
    assert llm.closed == 1

    # Con acceso remoto pausado -> 503
    remote_svc.set_paused(True)
    r_paused = client.delete(
        "/v1/chats/c-remoto/cli",
        headers={"Authorization": f"Bearer {token_ctrl}"},
    )
    assert r_paused.status_code == 503
