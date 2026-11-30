"""Pruebas de memoria de aprobaciones humanas («Confirmar y no volver a preguntar»)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from praxeon.domain.assessment import CommandCategory, CommandRiskAssessment, RiskAssessment, RiskLevel
from praxeon.policy.registry import ToolSpec
from praxeon.runtime.approval_rules import ApprovalRuleStore, extract_approval_signature
from praxeon.server.app import create_app
from praxeon.server.bootstrap import build_runtime_service
from praxeon.server.schemas.action import ProposeActionRequest
from praxeon.server.services.remote_devices import RemoteScope


def _risk(level: RiskLevel = RiskLevel.HIGH, *, destructive: bool = False) -> RiskAssessment:
    return RiskAssessment(level=level, requires_confirmation=True, executable=not destructive, destructive_potential=destructive)


def _op(
    cmd: str,
    cat: CommandCategory = CommandCategory.REMOTE_MUTATION,
    level: RiskLevel = RiskLevel.HIGH,
    *,
    destructive: bool = False,
    privilege: bool = False,
) -> CommandRiskAssessment:
    return CommandRiskAssessment(
        operation=cmd,
        category=cat,
        risk_level=level,
        destructive=destructive,
        privilege_escalation=privilege,
    )


# ================================================================================================
# 1. Extracción de firmas y barreras fail-closed
# ================================================================================================


def test_extract_signature_command_families_and_safety_boundaries() -> None:
    # Familias de comandos bien delimitadas
    s_commit = extract_approval_signature(
        "run_command",
        {"command": 'git commit -m "feat: add tests"'},
        operation_assessment=_op("git commit", CommandCategory.LOCAL_MUTATION, RiskLevel.MEDIUM),
        risk_assessment=_risk(RiskLevel.MEDIUM),
    )
    assert s_commit.eligible is True
    assert s_commit.pattern == "cmd:git commit"
    assert s_commit.label == "run_command · git commit"

    # Flags globales antes del subcomando (`git -C repo commit`, `uv --no-sync run pytest`)
    s_git_flag = extract_approval_signature(
        "run_command",
        {"command": 'git -C subdir commit -m "otra"'},
        risk_assessment=_risk(RiskLevel.MEDIUM),
    )
    assert s_git_flag.eligible is True and s_git_flag.pattern == "cmd:git commit"

    s_npm_build = extract_approval_signature(
        "run_command",
        {"command": "cd web && npm.cmd run build"},
        risk_assessment=_risk(RiskLevel.MEDIUM),
    )
    assert s_npm_build.eligible is True and s_npm_build.pattern == "cmd:npm run build"

    s_npm_deploy = extract_approval_signature(
        "run_command",
        {"command": "npm run deploy"},
        risk_assessment=_risk(RiskLevel.HIGH),
    )
    assert s_npm_deploy.pattern == "cmd:npm run deploy"
    assert s_npm_deploy.pattern != s_npm_build.pattern

    s_uv_pytest = extract_approval_signature(
        "run_command",
        {"command": "uv --no-sync run pytest tests/a.py"},
        risk_assessment=_risk(RiskLevel.MEDIUM),
    )
    assert s_uv_pytest.eligible is True and s_uv_pytest.pattern == "cmd:uv run pytest"

    # MCP concreto
    s_mcp = extract_approval_signature(
        "mcp__marq__pm_update_task",
        {"taskId": "R-081"},
        risk_assessment=_risk(RiskLevel.MEDIUM),
        tool_source="mcp:marq",
    )
    assert s_mcp.eligible is True
    assert s_mcp.pattern == "tool:mcp__marq__pm_update_task"
    assert s_mcp.label == "MCP · mcp__marq__pm_update_task"

    # Barreras fail-closed: jamás elegibles para preautorización
    ineligible_cases = [
        ("run_command", {"command": 'python -c "import os; print(1)"'}, _risk(RiskLevel.MEDIUM), None),
        ("run_command", {"command": 'node -e "console.log(1)"'}, _risk(RiskLevel.MEDIUM), None),
        ("run_command", {"command": 'bash -c "echo hola"'}, _risk(RiskLevel.HIGH), None),
        ("run_command", {"command": 'powershell -Command "Get-Date"'}, _risk(RiskLevel.HIGH), None),
        ("run_command", {"command": 'git commit -m "$(whoami)"'}, _risk(RiskLevel.MEDIUM), None),
        ("run_command", {"command": "cat .env"}, _risk(RiskLevel.HIGH), None),
        ("read_file", {"path": "/home/u/.ssh/id_rsa"}, _risk(RiskLevel.HIGH), None),
        ("run_command", {"command": "rm -rf /tmp/x"}, _risk(RiskLevel.CRITICAL, destructive=True), _op("rm -rf", CommandCategory.DESTRUCTIVE, RiskLevel.CRITICAL, destructive=True)),
        ("run_command", {"command": "sudo apt update"}, _risk(RiskLevel.CRITICAL), _op("sudo", CommandCategory.PRIVILEGE, RiskLevel.CRITICAL, privilege=True)),
    ]
    for tool, args, risk, op in ineligible_cases:
        sig = extract_approval_signature(tool, args, operation_assessment=op, risk_assessment=risk)
        assert sig.eligible is False, f"No debió ser elegible: {tool} {args}"


# ================================================================================================
# 2. Ámbito `chat` vs `workspace`, persistencia SQLite, modo de ejecución y riesgo máximo
# ================================================================================================


def test_chat_scope_rule_reuses_within_same_chat_and_clears_on_chat_close(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))
    app = create_app(profile="dev", service=service)
    client = TestClient(app)

    s1 = service.create_session(
        goal="Push 1",
        execution_mode="local_restricted",
        metadata={"chat_id": "c-hilo-1", "workspace_root": str(ws)},
    )["session_id"]

    # 1. Primera propuesta `git push` -> REVIEW con sugerencia `run_command · git push`
    p1 = service.propose_action(
        s1,
        ProposeActionRequest(tool="run_command", operation="git push", arguments={"command": "git push origin dev"}),
    )
    assert p1.status == "REVIEW"
    assert p1.policy.requires_confirmation is True

    evs1 = service.event_bus.get_all_events(s1)
    req_evs = [e for e in evs1 if e.type.value == "approval.requested"]
    assert len(req_evs) == 1
    assert req_evs[0].payload["approval_rule_suggestion"]["pattern"] == "cmd:git push"
    assert req_evs[0].payload["approval_rule_suggestion"]["eligible"] is True

    # 2. Confirmar con remember_scope="chat"
    r_conf = client.post(
        f"/v1/decisions/{p1.decision_id}/confirm",
        json={"approved": True, "reason": "ok", "remember_scope": "chat"},
    )
    assert r_conf.status_code == 200
    saved = r_conf.json()["data"]["saved_rule"]
    assert saved is not None
    assert saved["scope"] == "chat"
    assert saved["pattern"] == "cmd:git push"

    # 3. Segunda misión (session_id distinto) en el MISMO chat_id -> ALLOW automático con capability HMAC
    s2 = service.create_session(
        goal="Push 2",
        execution_mode="local_restricted",
        metadata={"chat_id": "c-hilo-1", "workspace_root": str(ws)},
    )["session_id"]
    p2 = service.propose_action(
        s2,
        ProposeActionRequest(tool="run_command", operation="git push", arguments={"command": "git push origin feature-x"}),
    )
    assert p2.status == "ALLOW"
    assert p2.policy.requires_confirmation is False
    assert p2.capability is not None
    assert any(code.startswith("OPERATOR_APPROVAL_RULE:") for code in p2.policy.reason_codes)

    # 4. Otro comando distinto (`curl`) en el mismo chat -> sigue pidiendo REVIEW
    p_other_cmd = service.propose_action(
        s2,
        ProposeActionRequest(tool="run_command", operation="curl", arguments={"command": "curl https://example.com"}),
    )
    assert p_other_cmd.status == "REVIEW"

    # 5. Otro chat_id distinto en el mismo workspace -> sigue pidiendo REVIEW (la regla era scope="chat")
    s_other_chat = service.create_session(
        goal="Push otro chat",
        execution_mode="local_restricted",
        metadata={"chat_id": "c-hilo-2", "workspace_root": str(ws)},
    )["session_id"]
    p_other_chat = service.propose_action(
        s_other_chat,
        ProposeActionRequest(tool="run_command", operation="git push", arguments={"command": "git push origin dev"}),
    )
    assert p_other_chat.status == "REVIEW"

    # 6. Cerrar el chat (`DELETE /v1/chats/c-hilo-1/cli`) limpia también sus reglas en memoria
    r_close = client.delete("/v1/chats/c-hilo-1/cli")
    assert r_close.status_code == 200
    assert r_close.json()["data"]["cleared_approval_rules"] == 1

    p_after_close = service.propose_action(
        s2,
        ProposeActionRequest(tool="run_command", operation="git push", arguments={"command": "git push origin dev"}),
    )
    assert p_after_close.status == "REVIEW"


def test_workspace_scope_persists_across_restart_isolates_mode_and_can_be_revoked(tmp_path: Path) -> None:
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    db_dir = tmp_path / "db"
    ws1.mkdir()
    ws2.mkdir()

    service1 = build_runtime_service(security_profile="dev", db_dir=str(db_dir))
    app1 = create_app(profile="dev", service=service1)
    client1 = TestClient(app1)

    sid1 = service1.create_session(
        goal="Instalar paquete",
        execution_mode="local_restricted",
        metadata={"chat_id": "c-1", "workspace_root": str(ws1)},
    )["session_id"]

    p1 = service1.propose_action(
        sid1,
        ProposeActionRequest(tool="run_command", operation="npm install", arguments={"command": "npm install zod"}),
    )
    assert p1.status == "REVIEW"

    r_conf = client1.post(
        f"/v1/decisions/{p1.decision_id}/confirm",
        json={"approved": True, "reason": "confío en npm install aquí", "remember_scope": "workspace"},
    )
    assert r_conf.status_code == 200
    rule_id = r_conf.json()["data"]["saved_rule"]["rule_id"]
    assert r_conf.json()["data"]["saved_rule"]["scope"] == "workspace"

    # Simular reinicio completo del servidor sobre el mismo db_dir
    service2 = build_runtime_service(security_profile="dev", db_dir=str(db_dir))
    app2 = create_app(profile="dev", service=service2)
    client2 = TestClient(app2)

    # Nuevo chat en el MISMO workspace y MISMO modo -> ALLOW automático con capability HMAC
    sid2 = service2.create_session(
        goal="Instalar otro paquete",
        execution_mode="local_restricted",
        metadata={"chat_id": "c-nuevo", "workspace_root": str(ws1)},
    )["session_id"]
    p2 = service2.propose_action(
        sid2,
        ProposeActionRequest(tool="run_command", operation="npm install", arguments={"command": "npm install lucide-react"}),
    )
    assert p2.status == "ALLOW"
    assert p2.capability is not None

    # Mismo workspace pero modo `container` -> NO hereda la regla de `local_restricted`
    sid_container = service2.create_session(
        goal="Contenedor",
        execution_mode="container",
        metadata={"chat_id": "c-ctr", "workspace_root": str(ws1)},
    )["session_id"]
    p_container = service2.propose_action(
        sid_container,
        ProposeActionRequest(tool="run_command", operation="npm install", arguments={"command": "npm install zod"}),
    )
    assert p_container.status == "REVIEW"

    # Aislamiento estricto frente a `full_access`: ni el almacén ni una acción que exige confirmación
    # en `full_access` (REMOTE_MUTATION `git push`) heredan una regla guardada en `local_restricted`.
    assert (
        service2.approval_rules.match(
            tool="run_command",
            arguments={"command": "npm install zod"},
            execution_mode="full_access",
            workspace_root=str(ws1),
            chat_id="c-fa",
        )
        is None
    )
    p_push_lr = service2.propose_action(
        sid2,
        ProposeActionRequest(tool="run_command", operation="git push", arguments={"command": "git push origin feature"}),
    )
    assert p_push_lr.status == "REVIEW"
    r_push_conf = client2.post(
        f"/v1/decisions/{p_push_lr.decision_id}/confirm",
        json={"approved": True, "reason": "ok en sandbox", "remember_scope": "workspace"},
    )
    assert r_push_conf.status_code == 200
    push_rule_id = r_push_conf.json()["data"]["saved_rule"]["rule_id"]

    sid_fa = service2.create_session(
        goal="Full access",
        execution_mode="full_access",
        metadata={"chat_id": "c-fa", "workspace_root": str(ws1), "require_step_confirmation": True},
    )["session_id"]
    p_fa = service2.propose_action(
        sid_fa,
        ProposeActionRequest(tool="run_command", operation="git push", arguments={"command": "git push origin feature"}),
    )
    assert p_fa.status == "REVIEW"
    # Limpiar la regla auxiliar de `git push` antes de comprobar el listado de `npm install`
    assert client2.delete(f"/v1/approval-rules/{push_rule_id}").status_code == 200

    # Otro workspace distinto -> NO hereda la regla
    sid_ws2 = service2.create_session(
        goal="Otro proyecto",
        execution_mode="local_restricted",
        metadata={"chat_id": "c-ws2", "workspace_root": str(ws2)},
    )["session_id"]
    p_ws2 = service2.propose_action(
        sid_ws2,
        ProposeActionRequest(tool="run_command", operation="npm install", arguments={"command": "npm install zod"}),
    )
    assert p_ws2.status == "REVIEW"

    # Riesgo CRITICAL/BLOCK sigue bloqueado SIEMPRE aunque contenga texto similar
    p_crit = service2.propose_action(
        sid2,
        ProposeActionRequest(tool="run_command", operation="destructive", arguments={"command": "npm install zod && rm -rf /"}),
    )
    assert p_crit.status == "BLOCK"

    # Listar reglas vía REST muestra use_count >= 1
    r_list = client2.get("/v1/approval-rules")
    assert r_list.status_code == 200
    rules = r_list.json()["data"]
    assert len(rules) == 1
    assert rules[0]["rule_id"] == rule_id
    assert rules[0]["use_count"] >= 1

    # Revocar la regla -> la siguiente ejecución vuelve a pedir REVIEW
    r_del = client2.delete(f"/v1/approval-rules/{rule_id}")
    assert r_del.status_code == 200
    assert r_del.json()["data"] == {"rule_id": rule_id, "revoked": True}

    p_after = service2.propose_action(
        sid2,
        ProposeActionRequest(tool="run_command", operation="npm install", arguments={"command": "npm install zod"}),
    )
    assert p_after.status == "REVIEW"


def test_mcp_tool_remembered_explicitly_and_risk_escalation_blocked(tmp_path: Path) -> None:
    ws = tmp_path / "ws_mcp"
    ws.mkdir()
    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))

    # Registrar dos herramientas MCP con efectos (`auto_confirm=False`, `requires_confirmation=True`)
    service.registry.register_tool(ToolSpec(
        name="mcp__marq__pm_update_task",
        category="external",
        risk_level=RiskLevel.MEDIUM,
        read_only=False,
        external_side_effect=True,
        requires_confirmation=True,
        source="mcp:marq",
        auto_confirm=False,
    ))
    service.registry.register_tool(ToolSpec(
        name="mcp__marq__pm_delete_note",
        category="external",
        risk_level=RiskLevel.HIGH,
        read_only=False,
        external_side_effect=True,
        requires_confirmation=True,
        source="mcp:marq",
        auto_confirm=False,
    ))

    sid = service.create_session(
        goal="Actualizar MarQ",
        execution_mode="local_restricted",
        metadata={"chat_id": "c-mcp", "workspace_root": str(ws)},
    )["session_id"]

    # Primera llamada MCP -> REVIEW
    p1 = service.propose_action(
        sid,
        ProposeActionRequest(tool="mcp__marq__pm_update_task", operation="update", arguments={"taskId": "R-081"}),
    )
    assert p1.status == "REVIEW"

    # El operador aprueba explícitamente y recuerda para este workspace
    conf = service.confirm_decision(p1.decision_id, approved=True, reason="ok", remember_scope="workspace")
    assert conf.saved_rule is not None
    assert conf.saved_rule["pattern"] == "tool:mcp__marq__pm_update_task"

    # Segunda llamada a la MISMA herramienta MCP -> ALLOW sin preguntar
    p2 = service.propose_action(
        sid,
        ProposeActionRequest(tool="mcp__marq__pm_update_task", operation="update", arguments={"taskId": "R-082"}),
    )
    assert p2.status == "ALLOW"

    # Otra herramienta MCP distinta del mismo servidor -> sigue pidiendo REVIEW
    p_other = service.propose_action(
        sid,
        ProposeActionRequest(tool="mcp__marq__pm_delete_note", operation="delete", arguments={"noteId": "N-1"}),
    )
    assert p_other.status == "REVIEW"

    # Riesgo superior no coincide con una regla aprobada en MEDIUM
    store = ApprovalRuleStore(db_path=str(tmp_path / "risk_test.db"))
    sig_med = extract_approval_signature("run_command", {"command": "curl https://api.local"}, risk_assessment=_risk(RiskLevel.MEDIUM))
    store.save_rule(sig_med, scope="workspace", execution_mode="local_restricted", workspace_root=str(ws))
    assert store.match(
        tool="run_command",
        arguments={"command": "curl https://api.local/v2"},
        risk_assessment=_risk(RiskLevel.MEDIUM),
        execution_mode="local_restricted",
        workspace_root=str(ws),
    ) is not None
    assert store.match(
        tool="run_command",
        arguments={"command": "curl https://api.local/v2"},
        risk_assessment=_risk(RiskLevel.HIGH),
        execution_mode="local_restricted",
        workspace_root=str(ws),
    ) is None


def test_approval_rules_routes_enforce_remote_permissions(tmp_path: Path) -> None:
    ws = tmp_path / "ws_rem"
    ws.mkdir()
    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))
    app = create_app(profile="dev", service=service)
    client = TestClient(app)
    remote_svc = service.get_remote_device_service()

    def _pair(name: str, scope: RemoteScope) -> str:
        st = remote_svc.start_pairing(scope=scope)
        done = remote_svc.complete_pairing(pair_id=st["pair_id"], pair_secret=st["pair_secret"], device_name=name)
        return str(done["tokens"]["access_token"])

    tok_ver = _pair("Solo lectura", RemoteScope.VER)
    tok_ctrl = _pair("Controlador", RemoteScope.CONTROLAR)

    sig = extract_approval_signature("run_command", {"command": "git push origin dev"}, risk_assessment=_risk(RiskLevel.HIGH))
    saved = service.approval_rules.save_rule(sig, scope="workspace", execution_mode="local_restricted", workspace_root=str(ws))

    # Dispositivo 'ver' puede listar pero NO revocar
    assert client.get("/v1/approval-rules", headers={"Authorization": f"Bearer {tok_ver}"}).status_code == 200
    assert client.delete(f"/v1/approval-rules/{saved.rule_id}", headers={"Authorization": f"Bearer {tok_ver}"}).status_code == 403

    # Borrado masivo sin filtros está bloqueado desde remoto incluso en 'controlar'
    assert client.delete("/v1/approval-rules", headers={"Authorization": f"Bearer {tok_ctrl}"}).status_code == 403

    # Revocar una regla concreta desde 'controlar' sí está permitido
    r_ok = client.delete(f"/v1/approval-rules/{saved.rule_id}", headers={"Authorization": f"Bearer {tok_ctrl}"})
    assert r_ok.status_code == 200
    assert r_ok.json()["data"]["revoked"] is True
