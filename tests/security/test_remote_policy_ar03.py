"""Pruebas de seguridad AR-03 (RM-002 2/3): matriz de rutas remotas, workspace explícito conocido
sin mutar el escritorio y controles D10 de paridad Full Access (doble confirmación, token de operador
remoto distinto del local y notificación inmediata del SO en el escritorio).
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from praxeon import workspace_store
from praxeon.desktop.notifications import ApprovalNotifier, RecordingNotifier
from praxeon.server.app import create_app
from praxeon.server.dependencies import RuntimeApplicationService, set_runtime_service

LOCAL_API_KEY = "praxeon-local-desktop-key-ar03-0001"
LOCAL_OPERATOR_KEY = "praxeon-local-operator-key-ar03-0001"


@pytest.fixture
def ar03_env(tmp_path, monkeypatch):
    cache_dir = tmp_path / "ar03_cache"
    ws_a = tmp_path / "proyecto_alpha"
    ws_b = tmp_path / "proyecto_beta"
    ws_secret = tmp_path / "carpeta_privada_no_registrada"
    ws_a.mkdir()
    ws_b.mkdir()
    ws_secret.mkdir()
    (ws_a / "readme.txt").write_text("hola alpha", encoding="utf-8")
    (ws_b / "readme.txt").write_text("hola beta", encoding="utf-8")
    (ws_secret / "secreto.txt").write_text("top secret", encoding="utf-8")

    monkeypatch.setenv("PRAXEON_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("PRAXEON_API_KEY", LOCAL_API_KEY)
    monkeypatch.setenv("PRAXEON_OPERATOR_KEY", LOCAL_OPERATOR_KEY)
    monkeypatch.setenv("PRAXEON_REQUIRE_AUTH", "1")
    monkeypatch.setenv("PRAXEON_ALLOW_FULL_ACCESS", "1")
    monkeypatch.delenv("PRAXEON_REMOTE_JWT_SECRET", raising=False)
    monkeypatch.delenv("PRAXEON_REMOTE_OPERATOR_KEY", raising=False)
    monkeypatch.delenv("PRAXEON_ALLOWED_HOSTS", raising=False)   # un `.env` local con hosts propios no debe invalidar al cliente de pruebas

    # Registrar ws_a (activo en el escritorio) y ws_b (favorito conocido); ws_secret queda fuera
    workspace_store.select_workspace(str(ws_a))
    workspace_store.pin_workspace(str(ws_b), pinned=True)

    service = RuntimeApplicationService(db_dir=str(cache_dir))
    set_runtime_service(service)

    recorder = RecordingNotifier()
    notifier = ApprovalNotifier(recorder)
    notifier.attach(service.event_bus)

    app = create_app(service=service)
    client = TestClient(app)

    yield {
        "client": client,
        "service": service,
        "recorder": recorder,
        "ws_a": str(ws_a),
        "ws_b": str(ws_b),
        "ws_secret": str(ws_secret),
    }

    notifier.detach()
    set_runtime_service(None)


def _local_headers() -> dict[str, str]:
    return {"X-API-Key": LOCAL_API_KEY}


def _pair(client: TestClient, *, scope: str, name: str, confirm_total: bool = False) -> dict[str, Any]:
    start = client.post(
        "/v1/remote/pair/start",
        json={"scope": scope, "device_name": name, "confirm_total": confirm_total},
        headers=_local_headers(),
    )
    assert start.status_code == 201, start.text
    ch = start.json()["data"]
    done = client.post(
        "/v1/remote/pair/complete",
        json={"pair_id": ch["pair_id"], "pair_secret": ch["pair_secret"], "device_name": name},
    )
    assert done.status_code == 200, done.text
    client.cookies.clear()
    return done.json()["data"]


def test_remote_denied_routes_matrix_blocks_all_scopes_and_proxied_clients(ar03_env):
    client: TestClient = ar03_env["client"]
    ws_a: str = ar03_env["ws_a"]
    ws_secret: str = ar03_env["ws_secret"]

    # Crear una sesión local para intentar borrarla desde remoto
    created = client.post("/v1/sessions", json={"goal": "local session", "workspace_root": ws_a}, headers=_local_headers())
    assert created.status_code == 201
    sid = created.json()["data"]["session_id"]

    # Escritorio local SÍ puede usar browse/validate/tree
    assert client.get("/v1/workspace/browse", params={"path": ws_a}, headers=_local_headers()).status_code == 200
    assert client.get("/v1/workspace/validate", params={"path": ws_a}, headers=_local_headers()).status_code == 200
    assert client.get("/v1/workspace/tree", headers=_local_headers()).status_code == 200
    # ... y consultar la terminal integrada (solo lectura: aquí no se abre ninguna shell real)
    assert client.get("/v1/terminal/shells", headers=_local_headers()).status_code == 200
    assert client.get("/v1/terminal", headers=_local_headers()).status_code == 200

    dev_ver = _pair(client, scope="ver", name="PhoneVer")
    dev_ctrl = _pair(client, scope="controlar", name="PhoneCtrl")
    dev_tot = _pair(client, scope="total", name="PhoneTotal", confirm_total=True)

    remote_identities = [
        ("ver", {"Authorization": f"Bearer {dev_ver['tokens']['access_token']}"}),
        ("controlar", {"Authorization": f"Bearer {dev_ctrl['tokens']['access_token']}"}),
        ("total", {"Authorization": f"Bearer {dev_tot['tokens']['access_token']}"}),
        ("proxied_apikey", {**_local_headers(), "X-Forwarded-For": "203.0.113.55"}),
    ]

    for label, hdr in remote_identities:
        # Exploración / sondeo de disco del host -> 403
        assert client.get("/v1/workspace/browse", params={"path": ws_secret}, headers=hdr).status_code == 403, label
        assert client.get("/v1/workspace/validate", params={"path": ws_secret}, headers=hdr).status_code == 403, label

        # Mutaciones de workspace del escritorio -> 403
        assert client.put("/v1/workspace", json={"path": ws_secret}, headers=hdr).status_code == 403, label
        assert client.delete("/v1/workspace", headers=hdr).status_code == 403, label
        assert client.post("/v1/workspace/forget", json={"path": ws_a}, headers=hdr).status_code == 403, label
        assert client.post("/v1/workspace/pin", json={"path": ws_secret, "pinned": True}, headers=hdr).status_code == 403, label
        assert client.post("/v1/workspace/alias", json={"path": ws_a, "alias": "hack"}, headers=hdr).status_code == 403, label

        # Explorador / editor de archivos -> 403
        assert client.get("/v1/workspace/tree", headers=hdr).status_code == 403, label
        assert client.get("/v1/workspace/file", params={"path": "readme.txt"}, headers=hdr).status_code == 403, label
        assert client.get("/v1/workspace/file/raw", params={"path": "readme.txt"}, headers=hdr).status_code == 403, label
        assert client.put("/v1/workspace/file", json={"path": "readme.txt", "content": "x"}, headers=hdr).status_code == 403, label
        assert client.post("/v1/workspace/entry", json={"path": "nuevo.txt", "kind": "file"}, headers=hdr).status_code == 403, label
        assert client.patch("/v1/workspace/entry", json={"path": "readme.txt", "new_path": "r2.txt"}, headers=hdr).status_code == 403, label
        assert client.delete("/v1/workspace/entry", params={"path": "readme.txt"}, headers=hdr).status_code == 403, label
        assert client.post("/v1/workspace/upload", params={"path": "up.txt"}, content=b"abc", headers=hdr).status_code == 403, label

        # Borrado de sesiones -> 403
        assert client.delete(f"/v1/sessions/{sid}", headers=hdr).status_code == 403, label
        assert client.post(f"/v1/sessions/{sid}/delete", headers=hdr).status_code == 403, label
        assert client.delete("/v1/sessions", headers=hdr).status_code == 403, label
        assert client.post("/v1/sessions/clear", headers=hdr).status_code == 403, label

        # Administración del host (MCP / skills / web) -> 403
        assert client.get("/v1/mcp/servers", headers=hdr).status_code == 403, label
        assert client.get("/v1/skills", headers=hdr).status_code == 403, label
        assert client.post("/v1/skills/open-folder", headers=hdr).status_code == 403, label
        assert client.get("/v1/web/settings", headers=hdr).status_code == 403, label

        # Terminal integrada (RQ-013): una shell remota sería Full Access sin supervisión -> 403 en REST y cierre 1008 en el WS
        for method, path in (
            ("GET", "/v1/terminal/shells"),
            ("GET", "/v1/terminal"),
            ("POST", "/v1/terminal"),
            ("DELETE", "/v1/terminal/term_x"),
            ("POST", "/v1/terminal/term_x/ticket"),
        ):
            response = client.request(method, path, json={} if method == "POST" else None, headers=hdr)
            assert response.status_code == 403, (label, method, path)
        with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(
            "/v1/terminal/term_x/stream?ticket=wst_x", headers=hdr
        ):
            pass
        assert closed.value.code == 1008, label


def test_explicit_known_workspace_never_mutates_desktop_active_workspace(ar03_env):
    client: TestClient = ar03_env["client"]
    ws_a: str = ar03_env["ws_a"]
    ws_b: str = ar03_env["ws_b"]
    ws_secret: str = ar03_env["ws_secret"]

    dev_ctrl = _pair(client, scope="controlar", name="CtrlPhone")
    dev_ver = _pair(client, scope="ver", name="VerPhone")
    h_ctrl = {"Authorization": f"Bearer {dev_ctrl['tokens']['access_token']}"}
    h_ver = {"Authorization": f"Bearer {dev_ver['tokens']['access_token']}"}

    # 1. Lista de workspaces conocidos visible desde móvil (sin carpeta desconocida)
    known = client.get("/v1/workspace/known", headers=h_ver)
    assert known.status_code == 200
    known_paths = {item["path"] for item in known.json()["data"]}
    assert ws_a in known_paths and ws_b in known_paths
    assert ws_secret not in known_paths

    # 2. Remoto sin workspace explícito -> 400; con carpeta desconocida -> 403
    assert client.post("/v1/sessions", json={"goal": "sin ws"}, headers=h_ctrl).status_code == 400
    assert client.post("/v1/sessions", json={"goal": "ws secreto", "workspace_root": ws_secret}, headers=h_ctrl).status_code == 403

    # 3. Remoto crea sesión sobre ws_b (conocido) -> 201 y escritorio SIGUE en ws_a
    s_b = client.post("/v1/sessions", json={"goal": "trabajo en beta", "workspace": ws_b}, headers=h_ctrl)
    assert s_b.status_code == 201, s_b.text
    sid_b = s_b.json()["data"]["session_id"]
    assert s_b.json()["data"]["workspace_root"] == ws_b

    s_a = client.post("/v1/sessions", json={"goal": "trabajo en alpha", "workspace_root": ws_a}, headers=_local_headers())
    assert s_a.status_code == 201
    sid_a = s_a.json()["data"]["session_id"]

    # Escritorio sigue en ws_a (sin contaminar workspace global)
    assert client.get("/v1/workspace", headers=_local_headers()).json()["data"]["path"] == ws_a

    # 4. Filtrado de sesiones por parámetro `workspace` conocido
    filtered_b = client.get("/v1/sessions", params={"workspace": ws_b}, headers=h_ver)
    assert filtered_b.status_code == 200
    ids_b = [s["session_id"] for s in filtered_b.json()["data"]]
    assert sid_b in ids_b and sid_a not in ids_b
    assert client.get("/v1/sessions", params={"workspace": ws_secret}, headers=h_ver).status_code == 403

    # 5. Subida de adjunto de chat en ws_b desde `controlar` (no toca ws_a; `ver` y ws_secret -> 403)
    att_ok = client.post(
        "/v1/workspace/attachments",
        params={"session": sid_b, "name": "notas.txt", "workspace": ws_b},
        content=b"contenido adjunto",
        headers=h_ctrl,
    )
    assert att_ok.status_code == 201, att_ok.text
    assert att_ok.json()["data"]["rel_path"].startswith(".praxeon/attachments/")
    assert client.post(
        "/v1/workspace/attachments",
        params={"session": sid_b, "name": "notas.txt", "workspace": ws_b},
        content=b"x",
        headers=h_ver,
    ).status_code == 403
    assert client.post(
        "/v1/workspace/attachments",
        params={"session": sid_b, "name": "notas.txt", "workspace": ws_secret},
        content=b"x",
        headers=h_ctrl,
    ).status_code == 403
    assert client.get("/v1/workspace", headers=_local_headers()).json()["data"]["path"] == ws_a


def test_full_access_d10_controls_operator_token_and_desktop_notifications(ar03_env):
    client: TestClient = ar03_env["client"]
    recorder: RecordingNotifier = ar03_env["recorder"]
    ws_a: str = ar03_env["ws_a"]

    dev_ctrl = _pair(client, scope="controlar", name="CtrlPhone")
    dev_tot = _pair(client, scope="total", name="TotalPhone", confirm_total=True)
    h_ctrl = {"Authorization": f"Bearer {dev_ctrl['tokens']['access_token']}"}
    h_tot = {"Authorization": f"Bearer {dev_tot['tokens']['access_token']}"}
    remote_op_token: str = dev_tot["remote_operator_token"]

    # 1. `controlar` jamás puede abrir sesión Full Access ni activar herramientas críticas de agy
    assert client.post(
        "/v1/sessions",
        json={"goal": "intento FA", "execution_mode": "full_access", "full_access_confirmed": True, "workspace_root": ws_a},
        headers=h_ctrl,
    ).status_code == 403
    assert client.post(
        "/v1/sessions/run",
        json={
            "goal": "intento agy critico",
            "llm_provider": "agy",
            "agy_tools": ["commands"],
            "agy_tools_ack": ["commands"],
            "agy_tools_critical_confirmed": True,
            "workspace_root": ws_a,
        },
        headers=h_ctrl,
    ).status_code == 403

    # 2. `total` exige doble confirmación + X-Remote-Operator-Token (jamás acepta claves locales)
    # 2a. Sin doble confirmación -> 403
    assert client.post(
        "/v1/sessions",
        json={"goal": "FA sin confirm", "execution_mode": "full_access", "full_access_confirmed": False, "workspace_root": ws_a},
        headers={**h_tot, "X-Remote-Operator-Token": remote_op_token},
    ).status_code == 403

    # 2b. Sin token de operador remoto -> 403
    assert client.post(
        "/v1/sessions",
        json={"goal": "FA sin token", "execution_mode": "full_access", "full_access_confirmed": True, "workspace_root": ws_a},
        headers=h_tot,
    ).status_code == 403

    # 2c. Con clave API local o clave de operador local (ni en cabecera ni en metadata) -> 403
    assert client.post(
        "/v1/sessions",
        json={"goal": "FA api key", "execution_mode": "full_access", "full_access_confirmed": True, "workspace_root": ws_a},
        headers={**h_tot, "X-Remote-Operator-Token": LOCAL_API_KEY},
    ).status_code == 403
    assert client.post(
        "/v1/sessions",
        json={
            "goal": "FA local op key",
            "execution_mode": "full_access",
            "full_access_confirmed": True,
            "workspace_root": ws_a,
            "metadata": {"operator_token": LOCAL_OPERATOR_KEY},
        },
        headers={**h_tot, "X-Remote-Operator-Token": LOCAL_OPERATOR_KEY},
    ).status_code == 403
    assert len(recorder.messages) == 0

    # 3. `total` con doble confirmación + X-Remote-Operator-Token válido -> 201 + notificación inmediata en escritorio
    fa_resp = client.post(
        "/v1/sessions",
        json={
            "goal": "FA legitimo",
            "execution_mode": "full_access",
            "full_access_confirmed": True,
            "require_step_confirmation": True,
            "workspace_root": ws_a,
        },
        headers={**h_tot, "X-Remote-Operator-Token": remote_op_token},
    )
    assert fa_resp.status_code == 201, fa_resp.text
    fa_sid = fa_resp.json()["data"]["session_id"]
    assert any("Full Access remoto · TotalPhone" in title and fa_sid in body for title, body in recorder.messages)

    # 4. `controlar` no puede tocar la sesión Full Access ya existente (ni proponer ni pausar/parar/rollback)
    assert client.post(
        f"/v1/sessions/{fa_sid}/actions",
        json={"tool": "run_command", "arguments": {"command": "echo hi"}, "description": "cmd"},
        headers=h_ctrl,
    ).status_code == 403
    assert client.post(f"/v1/sessions/{fa_sid}/rollback", json={}, headers=h_ctrl).status_code == 403

    # 5. Proponer acción de riesgo en sesión Full Access desde `total` -> REVIEW; aprobar exige X-Remote-Operator-Token
    prop = client.post(
        f"/v1/sessions/{fa_sid}/actions",
        json={"tool": "run_command", "arguments": {"command": "git status"}, "description": "check git"},
        headers={**h_tot, "X-Remote-Operator-Token": remote_op_token},
    )
    assert prop.status_code == 200, prop.text
    dec_id = prop.json()["data"]["decision_id"]

    # `controlar` no puede confirmar ni rechazar decisiones de una sesión Full Access
    assert client.post(
        f"/v1/decisions/{dec_id}/confirm",
        json={"approved": True, "reason": "ok"},
        headers=h_ctrl,
    ).status_code == 403
    assert client.post(
        f"/v1/decisions/{dec_id}/reject",
        json={"reason": "no"},
        headers=h_ctrl,
    ).status_code == 403

    # `total` SIN token de operador remoto (o con clave local) NO puede aprobar en Full Access
    assert client.post(
        f"/v1/decisions/{dec_id}/confirm",
        json={"approved": True, "reason": "ok"},
        headers=h_tot,
    ).status_code == 403
    assert client.post(
        f"/v1/decisions/{dec_id}/confirm",
        json={"approved": True, "reason": "ok", "operator_token": LOCAL_OPERATOR_KEY},
        headers=h_tot,
    ).status_code == 403

    # `total` CON X-Remote-Operator-Token válido aprueba y dispara aviso del SO en escritorio
    before_notifs = len(recorder.messages)
    conf_fa = client.post(
        f"/v1/decisions/{dec_id}/confirm",
        json={"approved": True, "reason": "autorizado desde movil"},
        headers={**h_tot, "X-Remote-Operator-Token": remote_op_token},
    )
    assert conf_fa.status_code == 200, conf_fa.text
    assert conf_fa.json()["data"]["status"] == "ALLOW"
    assert len(recorder.messages) > before_notifs
    assert any("Aprobó decisión Full Access" in body for _, body in recorder.messages[before_notifs:])


def test_controlar_can_approve_sandbox_decisions_and_workflow_nodes_without_editing_workflows(ar03_env):
    client: TestClient = ar03_env["client"]
    recorder: RecordingNotifier = ar03_env["recorder"]
    ws_a: str = ar03_env["ws_a"]

    dev_ver = _pair(client, scope="ver", name="VerPhone")
    dev_ctrl = _pair(client, scope="controlar", name="CtrlPhone")
    h_ver = {"Authorization": f"Bearer {dev_ver['tokens']['access_token']}"}
    h_ctrl = {"Authorization": f"Bearer {dev_ctrl['tokens']['access_token']}"}

    # 1. Crear sesión sandbox desde `controlar` y proponer una acción que requiere REVIEW
    sess = client.post(
        "/v1/sessions",
        json={"goal": "tarea sandbox", "execution_mode": "local_restricted", "workspace_root": ws_a},
        headers=h_ctrl,
    )
    assert sess.status_code == 201
    sid = sess.json()["data"]["session_id"]

    prop = client.post(
        f"/v1/sessions/{sid}/actions",
        json={"tool": "write_file", "arguments": {"path": "out.txt", "content": "hola"}, "description": "escribir archivo"},
        headers=h_ctrl,
    )
    assert prop.status_code == 200, prop.text
    dec_id = prop.json()["data"]["decision_id"]

    # `ver` no puede confirmar ni rechazar
    assert client.post(f"/v1/decisions/{dec_id}/confirm", json={"approved": True}, headers=h_ver).status_code == 403

    # `controlar` aprueba la decisión sandbox sin necesitar X-Remote-Operator-Token ni disparar alerta Full Access
    conf = client.post(
        f"/v1/decisions/{dec_id}/confirm",
        json={"approved": True, "reason": "aprobado en sandbox"},
        headers=h_ctrl,
    )
    assert conf.status_code == 200, conf.text
    assert conf.json()["data"]["status"] == "ALLOW"
    assert not any("Full Access remoto" in title for title, _ in recorder.messages)

    # 2. Aprobaciones de workflow: `controlar` NO queda bloqueado por WORKFLOW_WRITE (404 porque no existe la ejecución),
    # mientras que crear/editar workflows sigue bloqueado con 403 y `ver` recibe 403 en todo.
    assert client.post("/v1/workflows", json={"name": "wf remoto"}, headers=h_ctrl).status_code == 403
    assert client.post(
        "/v1/workflows/executions/exec_inexistente/nodes/n1/approve",
        json={"approved": True, "comment": "ok"},
        headers=h_ver,
    ).status_code == 403
    assert client.post(
        "/v1/workflows/executions/exec_inexistente/nodes/n1/approve",
        json={"approved": True, "comment": "ok"},
        headers=h_ctrl,
    ).status_code == 404
