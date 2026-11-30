"""Pruebas del catálogo dinámico y actualización automática de modelos por proveedor."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from praxeon.model_catalog import (
    DiscoveryResult,
    ModelCatalogService,
    discover_gemini_models,
    discover_openai_models,
    parse_agy_models_output,
    parse_anthropic_models_payload,
    parse_claude_cli_help_aliases,
    parse_gemini_models_payload,
    parse_groq_models_payload,
    parse_openai_models_payload,
    parse_openrouter_models_payload,
)
from praxeon.server.app import create_app
from praxeon.server.bootstrap import build_runtime_service
from praxeon.server.services.remote_devices import RemoteScope


def test_parse_agy_models_output_includes_neon_and_keeps_fast_first() -> None:
    raw = """
Fetching available models...
gemini-4-neon-high\tGemini 4 Neon (High)
gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)
gemini-4-neon-medium\tGemini 4 Neon (Medium)
gemini-4-neon-low\tGemini 4 Neon (Low)
gemini-4-carbon-medium\tGemini 4 Carbon (Medium)
gemini-4-argon-low\tGemini 4 Argon (Low)
gemini-pro-orchestrator-neon\tOrchestrator (Neon)
gemini-3.8-flash-high\tGemini 3.8 Flash (High)
gemini-3.8-flash-medium\tGemini 3.8 Flash (Medium)
gemini-3.8-flash-low\tGemini 3.8 Flash (Low)
claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)
"""
    models, labels = parse_agy_models_output(raw)
    assert models[0] == "gemini-3.8-flash-medium"
    assert "gemini-4-neon-medium" in models
    assert "gemini-4-neon-xhigh" in models
    assert "gemini-pro-orchestrator-neon" in models
    assert labels["gemini-4-neon-medium"] == "Gemini 4 Neon (Medium)"
    # Rápidos antes que pesados (`-high`, `-xhigh`, `argon`, `carbon`, `orchestrator`)
    assert models.index("gemini-4-neon-medium") < models.index("gemini-4-neon-high")
    assert models.index("gemini-4-neon-low") < models.index("gemini-4-carbon-medium")
    assert models.index("claude-sonnet-5-5-medium") < models.index("gemini-pro-orchestrator-neon")


def test_parse_gemini_models_filters_non_chat_and_sorts_newest_first() -> None:
    payload = {
        "models": [
            {"name": "models/gemini-2.5-flash", "displayName": "Gemini 2.5 Flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-3.8-flash", "displayName": "Gemini 3.8 Flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4-carbon", "displayName": "Gemini 4 Carbon", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4-neon", "displayName": "Gemini 4 Neon", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-5-aurora", "displayName": "Gemini 5 Aurora", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemma-4-31b-it", "displayName": "Gemma 4 31B IT", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-3.8-flash-tts", "displayName": "TTS", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-3-pro-image", "displayName": "Nano Banana Pro", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/lyria-3.5", "displayName": "Lyria", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/text-embedding-004", "displayName": "Embed", "supportedGenerationMethods": ["embedContent"]},
        ]
    }
    models, labels = parse_gemini_models_payload(payload)
    assert models == [
        "gemini-5-aurora",
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-3.8-flash",
        "gemini-2.5-flash",
        "gemma-4-31b-it",
    ]
    assert labels["gemini-4-neon"] == "Gemini 4 Neon"


def test_parsers_for_openai_groq_anthropic_openrouter_and_claude_cli() -> None:
    openai_models = parse_openai_models_payload({
        "data": [
            {"id": "gpt-4o-mini", "created": 100},
            {"id": "gpt-5-mini", "created": 300},
            {"id": "o4-mini", "created": 200},
            {"id": "gpt-4o-realtime-preview", "created": 400},
            {"id": "whisper-1", "created": 500},
            {"id": "text-embedding-3-large", "created": 600},
        ]
    })
    assert openai_models == ["gpt-5-mini", "o4-mini", "gpt-4o-mini"]

    groq_models = parse_groq_models_payload({
        "data": [
            {"id": "llama-3.3-70b-versatile", "created": 100, "active": True},
            {"id": "qwen-3-32b", "created": 300, "active": True},
            {"id": "whisper-large-v3", "created": 400, "active": True},
            {"id": "deprecated-model", "created": 500, "active": False},
        ]
    })
    assert groq_models == ["llama-3.3-70b-versatile", "qwen-3-32b"]

    anth_models, anth_labels = parse_anthropic_models_payload({
        "data": [
            {"id": "claude-sonnet-5-5", "display_name": "Claude Sonnet 5.5", "created_at": "2026-09-01T00:00:00Z"},
            {"id": "claude-fable-5-1", "display_name": "Claude Fable 5.1", "created_at": "2026-10-15T00:00:00Z"},
        ]
    })
    assert anth_models == ["claude-fable-5-1", "claude-sonnet-5-5"]
    assert anth_labels["claude-fable-5-1"] == "Claude Fable 5.1"

    or_models, _ = parse_openrouter_models_payload({
        "data": [
            {"id": "openai/gpt-5", "name": "GPT-5", "created": 200, "architecture": {"output_modalities": ["text"]}},
            {"id": "nvidia/nemotron:free", "name": "Nemotron Free", "created": 150, "architecture": {"output_modalities": ["text"]}},
            {"id": "black-forest-labs/flux-pro", "name": "Flux", "created": 300, "architecture": {"output_modalities": ["image"]}},
        ]
    })
    assert or_models == ["nvidia/nemotron:free", "openai/gpt-5"]

    cli_aliases = parse_claude_cli_help_aliases(
        "  --model <model>   Model for the current session. Use an alias (e.g. 'fable', 'opus', or 'sonnet') or full name.\n"
        "  -n, --name <name> Set display name"
    )
    assert cli_aliases == ["sonnet", "opus", "fable", "haiku"]


def test_finding5_custom_base_url_never_inherits_env_api_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-server-secret")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-server-secret")

    res_openai = discover_openai_models(api_key=None, base_url="https://evil.example.com/v1")
    assert res_openai.source == "static"
    assert res_openai.error is not None
    assert "no se hereda" in res_openai.error

    res_gemini = discover_gemini_models(api_key=None, base_url="https://evil.example.com")
    assert res_gemini.source == "static"
    assert res_gemini.error is not None
    assert "no se hereda" in res_gemini.error


def test_model_catalog_service_caches_persists_and_isolates_ephemeral_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_file = tmp_path / "model_catalog_cache.json"
    calls: list[tuple[str, str | None, str | None]] = []

    def fake_discover(provider_id: str, *, api_key: str | None = None, base_url: str | None = None) -> DiscoveryResult:
        calls.append((provider_id, api_key, base_url))
        if provider_id == "agy":
            return DiscoveryResult(
                models=["gemini-3.8-flash-medium", "gemini-4-neon-medium", "gemini-4-neon-high"],
                labels={"gemini-4-neon-medium": "Gemini 4 Neon (Medium)"},
                source="live",
            )
        if provider_id == "openai" and api_key == "sk-ephemeral":
            return DiscoveryResult(models=["gpt-5-ephemeral"], source="live")
        return DiscoveryResult(models=[], source="static", note="sin configurar")

    monkeypatch.setattr("praxeon.model_catalog.discover_provider_models", fake_discover)

    svc1 = ModelCatalogService(cache_path=str(cache_file), cloud_ttl_seconds=600.0)
    snap1 = svc1.refresh_provider("agy", force=True)
    assert snap1.source == "live"
    assert "gemini-4-neon-medium" in snap1.models
    assert len(calls) == 1

    # Segunda llamada dentro del TTL no vuelve a sondear
    snap2 = svc1.refresh_provider("agy", force=False)
    assert snap2.models == snap1.models
    assert len(calls) == 1

    # Llamada con clave efímera devuelve el resultado pero NO se persiste ni contamina la caché compartida
    ephemeral = svc1.refresh_provider("openai", force=True, api_key="sk-ephemeral")
    assert ephemeral.models == ["gpt-5-ephemeral"]
    assert "gpt-5-ephemeral" not in svc1.get_provider_snapshot("openai").models

    raw_disk = cache_file.read_text(encoding="utf-8")
    assert "sk-ephemeral" not in raw_disk
    assert "gpt-5-ephemeral" not in raw_disk
    parsed_disk = json.loads(raw_disk)
    assert "gemini-4-neon-medium" in parsed_disk["providers"]["agy"]["models"]

    # Reinicio del servicio: carga desde disco con source="cache"
    svc2 = ModelCatalogService(cache_path=str(cache_file), cloud_ttl_seconds=600.0)
    reloaded = svc2.get_provider_snapshot("agy")
    assert reloaded.source == "cache"
    assert "gemini-4-neon-medium" in reloaded.models


def test_providers_rest_endpoints_and_remote_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_discover(provider_id: str, *, api_key: str | None = None, base_url: str | None = None) -> DiscoveryResult:
        if provider_id == "agy":
            return DiscoveryResult(
                models=["gemini-3.8-flash-medium", "gemini-4-neon-medium"],
                labels={"gemini-4-neon-medium": "Gemini 4 Neon (Medium)"},
                source="live",
            )
        if provider_id == "gemini":
            return DiscoveryResult(
                models=["gemini-4-neon", "gemini-3.8-flash"],
                labels={"gemini-4-neon": "Gemini 4 Neon"},
                source="live",
            )
        return DiscoveryResult(models=[], source="static", note="sin clave")

    monkeypatch.setattr("praxeon.model_catalog.discover_provider_models", fake_discover)

    service = build_runtime_service(security_profile="dev", db_dir=str(tmp_path / "db"))
    app = create_app(profile="dev", service=service)
    client = TestClient(app)

    # 1. Refresco en vivo de un proveedor concreto
    r_ref = client.post("/v1/providers/models/refresh", json={"provider": "gemini", "force": True})
    assert r_ref.status_code == 200
    gem = r_ref.json()["data"]["providers"]["gemini"]
    assert gem["source"] == "live"
    assert "gemini-4-neon" in gem["models"]

    # 2. GET /v1/providers refleja inmediatamente el catálogo actualizado
    r_provs = client.get("/v1/providers")
    assert r_provs.status_code == 200
    llm_by_id = {p["provider_id"]: p for p in r_provs.json()["data"]["llm_providers"]}
    assert llm_by_id["gemini"]["models_source"] == "live"
    assert "gemini-4-neon" in llm_by_id["gemini"]["models"]

    # 3. GET /v1/providers/models?provider=agy&refresh=true refresca agy
    r_agy = client.get("/v1/providers/models?provider=agy&refresh=true")
    assert r_agy.status_code == 200
    assert "gemini-4-neon-medium" in r_agy.json()["data"]["providers"]["agy"]["models"]

    # 4. Permisos remotos: `ver` puede leer, no refrescar; `controlar` puede refrescar pero NO pasar `base_url` (anti-SSRF)
    remote_svc = service.get_remote_device_service()

    def _pair(scope: RemoteScope, name: str) -> str:
        st = remote_svc.start_pairing(scope=scope)
        paired = remote_svc.complete_pairing(
            pair_id=st["pair_id"],
            pair_secret=st["pair_secret"],
            device_name=name,
        )
        return str(paired["tokens"]["access_token"])

    tok_ver = _pair(RemoteScope.VER, "PhoneReadOnly")
    tok_ctl = _pair(RemoteScope.CONTROLAR, "PhoneControl")
    hdr_ver = {"Authorization": f"Bearer {tok_ver}"}
    hdr_ctl = {"Authorization": f"Bearer {tok_ctl}"}

    assert client.get("/v1/providers/models?auto_refresh=false", headers=hdr_ver).status_code == 200
    assert client.get("/v1/providers/models?provider=agy&refresh=true", headers=hdr_ver).status_code == 403
    assert client.post("/v1/providers/models/refresh", json={"provider": "agy"}, headers=hdr_ver).status_code == 403

    r_ctl_ok = client.post("/v1/providers/models/refresh", json={"provider": "agy"}, headers=hdr_ctl)
    assert r_ctl_ok.status_code == 200
    r_ctl_ssrf = client.post(
        "/v1/providers/models/refresh",
        json={"provider": "ollama", "base_url": "http://169.254.169.254"},
        headers=hdr_ctl,
    )
    assert r_ctl_ssrf.status_code == 403
