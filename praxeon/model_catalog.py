"""Catálogo dinámico y actualización automática de modelos por proveedor (praxeon/model_catalog.py).

Consulta de forma segura y caché-consciente los modelos realmente disponibles en cada proveedor:
- ``agy``: ejecuta ``agy models`` (CLI de Antigravity con sesión de cuenta Google, sin clave de API).
- ``gemini``: ``GET https://generativelanguage.googleapis.com/v1beta/models`` con cabecera ``x-goog-api-key``.
- ``ollama``: ``GET <host>/api/tags`` (modelos instalados localmente).
- ``lmstudio``: ``GET <base_url>/models`` (modelos cargados localmente).
- ``openrouter``: ``GET https://openrouter.ai/api/v1/models`` (endpoint público, funciona incluso sin clave).
- ``groq`` / ``openai``: ``GET <base_url>/models`` con ``Authorization: Bearer <key>``.
- ``anthropic``: ``GET https://api.anthropic.com/v1/models`` con ``x-api-key`` y ``anthropic-version``.
- ``claude_cli``: analiza ``claude --help`` para alias actuales (``sonnet``, ``opus``, ``fable``, ``haiku``...)
  y, si hay ``ANTHROPIC_API_KEY``, añade también los modelos completos de Anthropic.

Garantías de seguridad:
- Las claves de API efímeras pasadas desde la UI jamás se persisten en disco, caché ni logs, ni viajan en query strings.
- Regla Finding 5: si ``base_url`` apunta a un host distinto al oficial de un proveedor cloud, jamás se hereda la
  clave de API del entorno del servidor.
- Todas las URLs pasan por ``praxeon.http_client.validate_http_url`` (solo ``http``/``https`` con host).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Literal
import urllib.error
import urllib.parse

from praxeon import http_client
from praxeon.agent_llm import PROVIDER_PRESETS, _is_custom_endpoint, get_ollama_installed_models

logger = logging.getLogger("praxeon.model_catalog")

CATALOG_PROVIDERS: tuple[str, ...] = (
    "agy",
    "gemini",
    "ollama",
    "groq",
    "openai",
    "anthropic",
    "claude_cli",
    "openrouter",
    "lmstudio",
)

PROVIDER_ALIASES: dict[str, str] = {
    "antigravity": "agy",
    "claude-cli": "claude_cli",
    "simulated": "simulator",
    "sim": "simulator",
}

DEFAULT_CLOUD_TTL_SECONDS = 900.0   # 15 min para APIs cloud y CLIs
DEFAULT_LOCAL_TTL_SECONDS = 30.0    # 30 s para daemons locales (Ollama / LM Studio)

_LOCAL_DAEMON_PROVIDERS = frozenset({"ollama", "lmstudio"})

_AGY_SLOW_RE = re.compile(r"(xhigh|-high$|argon|carbon|orchestrator)", re.IGNORECASE)
_AGY_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{1,120}$")

_GEMINI_EXCLUDE_TOKENS = (
    "-tts",
    "-image",
    "imagen",
    "nano-banana",
    "lyria",
    "transcribe",
    "robotics",
    "computer-use",
    "deep-research",
    "embedding",
    "aqa",
    "veo",
    "bisect",
    "learnlm",
    "native-audio",
    "-audio",
    "-live",
)
_GEMINI_VERSION_RE = re.compile(r"^gemini-(\d+(?:\.\d+)?)(?:-(.+))?$")
_GEMMA_VERSION_RE = re.compile(r"^gemma-(\d+(?:\.\d+)?)(?:-(.+))?$")

_GROQ_EXCLUDE_TOKENS = ("whisper", "tts", "guard", "safeguard", "orpheus")

_OPENAI_INCLUDE_PREFIXES = ("gpt-", "o1", "o3", "o4", "o5", "chatgpt-", "codex")
_OPENAI_EXCLUDE_TOKENS = (
    "audio",
    "realtime",
    "transcribe",
    "tts",
    "image",
    "dall-e",
    "whisper",
    "embedding",
    "moderation",
    "sora",
    "search",
    "instruct",
    "babbage",
    "davinci",
    "vision-preview",
    "diarize",
)

_OPENROUTER_PRIORITY_PREFIXES = (
    "anthropic/",
    "google/",
    "openai/",
    "deepseek/",
    "qwen/",
    "meta-llama/",
    "x-ai/",
    "mistralai/",
    "moonshotai/",
    "z-ai/",
)
_OPENROUTER_EXCLUDE_TOKENS = ("embed", "whisper", "tts", "dall-e", "flux", "stable-diffusion", "image-gen", "moderation")
_OPENROUTER_MAX_MODELS = 120

_CLAUDE_HELP_QUOTED_RE = re.compile(r"'([a-z][a-z0-9._-]{1,30})'")


def canonical_provider(provider: str | None) -> str:
    raw = (provider or "").strip().lower()
    return PROVIDER_ALIASES.get(raw, raw)


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        clean = str(item or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _win_no_window_flags() -> int:
    if sys.platform == "win32":
        return 0x08000000  # CREATE_NO_WINDOW
    return 0


def _resolve_cli_binary(binary: str, explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if os.path.isfile(explicit) else shutil.which(explicit)
    found = shutil.which(binary)
    if found:
        return found
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        user_profile = Path(os.environ.get("USERPROFILE", ""))
        candidates: list[Path] = []
        if binary == "agy":
            candidates.append(local_app / "agy" / "bin" / "agy.exe")
        elif binary == "claude":
            candidates.append(user_profile / ".local" / "bin" / "claude.exe")
        for cand in candidates:
            if cand.is_file():
                return str(cand)
    return None


def _resolve_cloud_key(
    provider: str,
    env_var: str | None,
    api_key: str | None,
    base_url: str | None,
) -> tuple[str | None, str | None]:
    """Resuelve la API key respetando Finding 5: un `base_url` personalizado nunca hereda claves del entorno."""
    clean_key = (api_key or "").strip() or None
    is_custom = False
    if base_url:
        if provider == "gemini":
            host = (urllib.parse.urlparse(base_url.strip()).hostname or "").lower()
            is_custom = host != "generativelanguage.googleapis.com"
        else:
            is_custom = _is_custom_endpoint(provider, base_url)
    if is_custom:
        if not clean_key:
            return None, (
                f"Para un endpoint personalizado de {provider} (`base_url`), proporciona la clave explícitamente; "
                "no se hereda la variable de entorno del servidor."
            )
        return clean_key, None
    if clean_key:
        return clean_key, None
    if env_var:
        env_val = (os.getenv(env_var) or "").strip()
        if env_val:
            return env_val, None
    return None, None


def _normalize_openai_models_url(base_url: str) -> str:
    clean = http_client.validate_http_url(base_url.strip()).rstrip("/")
    if clean.endswith("/models"):
        return clean
    if clean.endswith("/v1"):
        return f"{clean}/models"
    return f"{clean}/v1/models"


@dataclass
class DiscoveryResult:
    """Resultado de una sonda en vivo contra un proveedor concreto."""

    models: list[str]
    labels: dict[str, str] = field(default_factory=dict)
    source: Literal["live", "static"] = "live"
    note: str | None = None
    error: str | None = None


@dataclass
class ProviderCatalogSnapshot:
    """Instantánea serializable de los modelos de un proveedor."""

    provider_id: str
    default_model: str
    models: list[str]
    labels: dict[str, str] = field(default_factory=dict)
    source: Literal["live", "cache", "static"] = "static"
    updated_at: str | None = None
    auto_refresh_supported: bool = True
    note: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "default_model": self.default_model,
            "models": list(self.models),
            "labels": dict(self.labels),
            "source": self.source,
            "updated_at": self.updated_at,
            "auto_refresh_supported": self.auto_refresh_supported,
            "note": self.note,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Ordenación y parseo por proveedor
# ---------------------------------------------------------------------------

def _sort_agy_models(models: list[str], default_model: str) -> list[str]:
    """Coloca primero el predeterminado y los modelos rápidos (low/medium), dejando xhigh/high/argon/carbon/orchestrator al final."""
    clean = _dedupe(models)

    def _key(model_id: str) -> tuple[int, int, int, str]:
        low = model_id.lower()
        if low == default_model.lower():
            return (0, 0, 0, low)
        is_slow = 1 if _AGY_SLOW_RE.search(low) else 0
        # Priorizar familias nuevas (neon, gemini-3.8-flash, hydrogen, claude) dentro de cada bloque
        if "gemini-3.8-flash" in low:
            fam = 0
        elif "neon" in low and "orchestrator" not in low:
            fam = 1
        elif "hydrogen" in low:
            fam = 2
        elif "claude-sonnet" in low:
            fam = 3
        elif "claude-opus" in low:
            fam = 4
        elif "gpt-" in low:
            fam = 5
        elif "argon" in low:
            fam = 6
        elif "carbon" in low:
            fam = 7
        elif "orchestrator" in low:
            fam = 8
        else:
            fam = 9
        effort_rank = (
            0 if low.endswith("-medium")
            else 1 if low.endswith("-low")
            else 2 if low.endswith("-high")
            else 3 if low.endswith("-xhigh")
            else 4
        )
        return (is_slow, fam, effort_rank, low)

    return sorted(clean, key=_key)


def parse_agy_models_output(stdout: str, default_model: str | None = None) -> tuple[list[str], dict[str, str]]:
    """Analiza la salida TSV de `agy models` (`<id>\\t<display_name>`)."""
    models: list[str] = []
    labels: dict[str, str] = {}
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith(("fetching ", "usage:", "error:", "available ", "flags:")):
            continue
        if "\t" in line:
            model_id, display = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            model_id = parts[0]
            display = parts[1] if len(parts) > 1 else ""
        model_id = model_id.strip()
        display = display.strip()
        if not _AGY_MODEL_ID_RE.match(model_id):
            continue
        models.append(model_id)
        if display:
            labels[model_id] = display

    target_default = default_model or str(PROVIDER_PRESETS["agy"]["default_model"])
    return _sort_agy_models(models, target_default), labels


def discover_agy_models(executable: str | None = None, timeout: float = 12.0) -> DiscoveryResult:
    """Consulta en vivo los modelos de Antigravity CLI ejecutando `agy models`."""
    agy_exe = _resolve_cli_binary("agy", executable)
    if not agy_exe:
        return DiscoveryResult(
            models=[],
            source="static",
            note="CLI `agy` no encontrada en el PATH (mostrando lista integrada).",
        )

    env = dict(os.environ)
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        env.pop(k, None)

    try:
        proc = subprocess.run(
            [agy_exe, "models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=_win_no_window_flags(),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return DiscoveryResult(models=[], source="static", error=f"`agy models` excedió el tiempo límite ({timeout:.0f}s).")
    except OSError as exc:
        return DiscoveryResult(models=[], source="static", error=f"No se pudo ejecutar `agy models`: {exc}")

    models, labels = parse_agy_models_output(proc.stdout)
    if not models:
        err = (proc.stderr or "").strip().splitlines()[-1] if (proc.stderr or "").strip() else f"código {proc.returncode}"
        return DiscoveryResult(models=[], source="static", error=f"`agy models` no devolvió modelos ({err}).")
    return DiscoveryResult(models=models, labels=labels, source="live")


def _gemini_sort_key(model_id: str) -> tuple[int, float, int, str]:
    """Ordena los modelos de Google GenAI poniendo primero las generaciones más recientes (4.x > 3.8 > 3.7 > ... > gemma)."""
    low = model_id.lower()
    m = _GEMINI_VERSION_RE.match(low)
    if m:
        ver = float(m.group(1))
        rest = m.group(2) or ""
        # Dentro de Gemini 4+, priorizar neon > hydrogen > carbon > argon > otros
        if "neon" in rest:
            sub = 0
        elif "flash" in rest and "lite" not in rest and "preview" not in rest:
            sub = 1
        elif "hydrogen" in rest:
            sub = 2
        elif "pro" in rest and "preview" not in rest:
            sub = 3
        elif "carbon" in rest:
            sub = 4
        elif "argon" in rest:
            sub = 5
        elif "flash-lite" in rest:
            sub = 6
        elif "preview" in rest:
            sub = 8
        else:
            sub = 7
        return (0, -ver, sub, low)

    if low.startswith("gemini-") and low.endswith("-latest"):
        return (1, 0.0, 0, low)

    mg = _GEMMA_VERSION_RE.match(low)
    if mg:
        ver = float(mg.group(1))
        # Modelos de más parámetros primero (31b > 26b > 12b)
        b_match = re.search(r"(\d+)b", low)
        size = -int(b_match.group(1)) if b_match else 0
        return (2, -ver, size, low)

    if low.startswith("antigravity-preview"):
        latest = 0 if "latest" in low else 1
        return (3, 0.0, latest, low)

    return (4, 0.0, 0, low)


def parse_gemini_models_payload(payload: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    """Filtra y ordena la respuesta de `GET /v1beta/models` de Google GenAI."""
    raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        return [], {}

    models: list[str] = []
    labels: dict[str, str] = {}
    for entry in raw_models:
        if not isinstance(entry, dict):
            continue
        methods = entry.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        name = str(entry.get("name") or "").strip()
        if name.startswith("models/"):
            name = name[len("models/"):]
        if not name:
            continue
        low = name.lower()
        if not low.startswith(("gemini-", "gemma-", "antigravity-")):
            continue
        if any(tok in low for tok in _GEMINI_EXCLUDE_TOKENS):
            continue
        models.append(name)
        disp = str(entry.get("displayName") or "").strip()
        if disp:
            labels[name] = disp

    ordered = sorted(_dedupe(models), key=_gemini_sort_key)
    return ordered, labels


def discover_gemini_models(
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 8.0,
) -> DiscoveryResult:
    """Consulta en vivo los modelos generativos de Google GenAI / Gemini."""
    key, key_err = _resolve_cloud_key("gemini", "GEMINI_API_KEY", api_key, base_url)
    if key_err:
        return DiscoveryResult(models=[], source="static", error=key_err)
    if not key:
        return DiscoveryResult(
            models=[],
            source="static",
            note="Configura `GEMINI_API_KEY` para descubrir automáticamente los modelos de Gemini.",
        )

    origin = http_client.validate_http_url((base_url or "https://generativelanguage.googleapis.com").strip()).rstrip("/")
    all_raw: list[dict[str, Any]] = []
    page_token: str | None = None

    try:
        for _ in range(3):
            params = {"pageSize": "200"}
            if page_token:
                params["pageToken"] = page_token
            url = f"{origin}/v1beta/models?{urllib.parse.urlencode(params)}"
            data = http_client.get_json(url, headers={"x-goog-api-key": key}, timeout=timeout)
            chunk = data.get("models")
            if isinstance(chunk, list):
                all_raw.extend(m for m in chunk if isinstance(m, dict))
            next_tok = data.get("nextPageToken")
            if not next_tok or not isinstance(next_tok, str):
                break
            page_token = next_tok
    except urllib.error.HTTPError as exc:
        return DiscoveryResult(models=[], source="static", error=f"Gemini API devolvió HTTP {exc.code}.")
    except (urllib.error.URLError, ValueError) as exc:
        return DiscoveryResult(models=[], source="static", error=f"No se pudo consultar Gemini API: {exc}")

    models, labels = parse_gemini_models_payload({"models": all_raw})
    if not models:
        return DiscoveryResult(models=[], source="static", note="Gemini API no devolvió modelos de texto compatibles.")
    return DiscoveryResult(models=models, labels=labels, source="live")


def discover_ollama_models(base_url: str | None = None, timeout: float = 0.8) -> DiscoveryResult:
    """Consulta los modelos instalados en Ollama local (`/api/tags`)."""
    raw_host = (base_url or os.getenv("OLLAMA_HOST") or "http://127.0.0.1:11434").strip()
    if raw_host.endswith("/v1"):
        raw_host = raw_host[:-3]
    try:
        clean_host = http_client.validate_http_url(raw_host).rstrip("/")
    except ValueError as exc:
        return DiscoveryResult(models=[], source="static", error=str(exc))

    installed: list[str] = []
    if base_url:
        try:
            data = http_client.get_json(f"{clean_host}/api/tags", timeout=timeout)
            installed = [str(m.get("name")) for m in data.get("models", []) if isinstance(m, dict) and m.get("name")]
        except (urllib.error.HTTPError, urllib.error.URLError, ValueError):
            installed = []
    else:
        installed = get_ollama_installed_models(clean_host)

    if not installed:
        return DiscoveryResult(
            models=[],
            source="static",
            note="Ollama no está activo o no tiene modelos descargados (mostrando lista recomendada).",
        )

    coders = [m for m in installed if "coder" in m.lower()]
    others = [m for m in installed if "coder" not in m.lower()]
    return DiscoveryResult(models=_dedupe(coders + others), source="live")


def discover_lmstudio_models(base_url: str | None = None, timeout: float = 0.8) -> DiscoveryResult:
    """Consulta los modelos cargados en LM Studio (`/v1/models`)."""
    raw_url = (base_url or str(PROVIDER_PRESETS["lmstudio"]["base_url"])).strip()
    try:
        url = _normalize_openai_models_url(raw_url)
        data = http_client.get_json(url, timeout=timeout)
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError):
        return DiscoveryResult(
            models=[],
            source="static",
            note="LM Studio no responde en local (mostrando modelo por defecto).",
        )

    items = data.get("data")
    if not isinstance(items, list):
        return DiscoveryResult(models=[], source="static", note="LM Studio no informó modelos cargados.")
    models = _dedupe([str(m.get("id") or "") for m in items if isinstance(m, dict)])
    if not models:
        return DiscoveryResult(models=[], source="static", note="LM Studio no tiene modelos cargados actualmente.")
    return DiscoveryResult(models=models, source="live")


def parse_groq_models_payload(payload: dict[str, Any]) -> list[str]:
    """Filtra y ordena los modelos de chat activos devueltos por Groq (`/openai/v1/models`)."""
    items = payload.get("data")
    if not isinstance(items, list):
        return []
    rows: list[tuple[int, int, str]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        if entry.get("active") is False:
            continue
        mid = str(entry.get("id") or "").strip()
        if not mid:
            continue
        low = mid.lower()
        if any(tok in low for tok in _GROQ_EXCLUDE_TOKENS):
            continue
        created = int(entry.get("created") or 0) if str(entry.get("created") or "").isdigit() else 0
        pinned = 0 if low == "llama-3.3-70b-versatile" else 1
        rows.append((pinned, -created, mid))
    rows.sort()
    return _dedupe([r[2] for r in rows])


def discover_groq_models(
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 8.0,
) -> DiscoveryResult:
    key, key_err = _resolve_cloud_key("groq", "GROQ_API_KEY", api_key, base_url)
    if key_err:
        return DiscoveryResult(models=[], source="static", error=key_err)
    if not key:
        return DiscoveryResult(models=[], source="static", note="Configura `GROQ_API_KEY` para listar modelos de Groq en vivo.")
    try:
        url = _normalize_openai_models_url(base_url or str(PROVIDER_PRESETS["groq"]["base_url"]))
        data = http_client.get_json(url, headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
    except urllib.error.HTTPError as exc:
        return DiscoveryResult(models=[], source="static", error=f"Groq API devolvió HTTP {exc.code}.")
    except (urllib.error.URLError, ValueError) as exc:
        return DiscoveryResult(models=[], source="static", error=f"No se pudo consultar Groq API: {exc}")

    models = parse_groq_models_payload(data)
    if not models:
        return DiscoveryResult(models=[], source="static", note="Groq API no devolvió modelos de chat.")
    return DiscoveryResult(models=models, source="live")


def parse_openai_models_payload(payload: dict[str, Any]) -> list[str]:
    """Filtra y ordena los modelos de chat/razonamiento de OpenAI (`/v1/models`)."""
    items = payload.get("data")
    if not isinstance(items, list):
        return []
    rows: list[tuple[int, str]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        if not mid:
            continue
        low = mid.lower()
        if not low.startswith(_OPENAI_INCLUDE_PREFIXES):
            continue
        if any(tok in low for tok in _OPENAI_EXCLUDE_TOKENS):
            continue
        created = int(entry.get("created") or 0) if str(entry.get("created") or "").isdigit() else 0
        rows.append((-created, mid))
    rows.sort()
    return _dedupe([r[1] for r in rows])


def discover_openai_models(
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 8.0,
) -> DiscoveryResult:
    key, key_err = _resolve_cloud_key("openai", "OPENAI_API_KEY", api_key, base_url)
    if key_err:
        return DiscoveryResult(models=[], source="static", error=key_err)
    if not key:
        return DiscoveryResult(models=[], source="static", note="Configura `OPENAI_API_KEY` para listar modelos de OpenAI en vivo.")
    try:
        url = _normalize_openai_models_url(base_url or str(PROVIDER_PRESETS["openai"]["base_url"]))
        data = http_client.get_json(url, headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
    except urllib.error.HTTPError as exc:
        return DiscoveryResult(models=[], source="static", error=f"OpenAI API devolvió HTTP {exc.code}.")
    except (urllib.error.URLError, ValueError) as exc:
        return DiscoveryResult(models=[], source="static", error=f"No se pudo consultar OpenAI API: {exc}")

    models = parse_openai_models_payload(data)
    if not models:
        return DiscoveryResult(models=[], source="static", note="OpenAI API no devolvió modelos de chat.")
    return DiscoveryResult(models=models, source="live")


def parse_anthropic_models_payload(payload: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    """Analiza y ordena la respuesta de `GET https://api.anthropic.com/v1/models`."""
    items = payload.get("data")
    if not isinstance(items, list):
        return [], {}
    rows: list[tuple[str, str, str]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        if not mid:
            continue
        created = str(entry.get("created_at") or "")
        disp = str(entry.get("display_name") or "").strip()
        rows.append((created, mid, disp))
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
    models = _dedupe([r[1] for r in rows])
    labels = {r[1]: r[2] for r in rows if r[2]}
    return models, labels


def discover_anthropic_models(
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 8.0,
) -> DiscoveryResult:
    key, key_err = _resolve_cloud_key("anthropic", "ANTHROPIC_API_KEY", api_key, base_url)
    if key_err:
        return DiscoveryResult(models=[], source="static", error=key_err)
    if not key:
        return DiscoveryResult(
            models=[],
            source="static",
            note="Configura `ANTHROPIC_API_KEY` para listar modelos de Anthropic en vivo.",
        )
    try:
        origin = http_client.validate_http_url((base_url or str(PROVIDER_PRESETS["anthropic"]["base_url"])).strip()).rstrip("/")
        if origin.endswith("/v1/models"):
            url = f"{origin}?limit=100"
        elif origin.endswith("/v1"):
            url = f"{origin}/models?limit=100"
        else:
            url = f"{origin}/v1/models?limit=100"
        data = http_client.get_json(
            url,
            headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
            timeout=timeout,
        )
    except urllib.error.HTTPError as exc:
        return DiscoveryResult(models=[], source="static", error=f"Anthropic API devolvió HTTP {exc.code}.")
    except (urllib.error.URLError, ValueError) as exc:
        return DiscoveryResult(models=[], source="static", error=f"No se pudo consultar Anthropic API: {exc}")

    models, labels = parse_anthropic_models_payload(data)
    if not models:
        return DiscoveryResult(models=[], source="static", note="Anthropic API no devolvió modelos.")
    return DiscoveryResult(models=models, labels=labels, source="live")


def parse_claude_cli_help_aliases(help_text: str) -> list[str]:
    """Extrae los alias anunciados en `claude --help` junto a `--model` (ej. 'fable', 'opus', 'sonnet')."""
    lines = (help_text or "").splitlines()
    captured: list[str] = []
    collecting = False
    for line in lines:
        if "--model " in line:
            collecting = True
            captured.append(line)
            continue
        if collecting:
            stripped = line.lstrip()
            if stripped.startswith("-"):
                break
            captured.append(line)
    block = " ".join(captured)
    found = _CLAUDE_HELP_QUOTED_RE.findall(block)
    # Conservar siempre los alias canónicos más los nuevos detectados en la ayuda de la CLI
    return _dedupe(["sonnet", "opus", "fable", "haiku", *found])


def discover_claude_cli_models(
    executable: str | None = None,
    api_key: str | None = None,
    timeout: float = 5.0,
) -> DiscoveryResult:
    """Detecta los alias soportados por `claude` CLI y opcionalmente añade modelos de Anthropic si hay clave."""
    claude_exe = _resolve_cli_binary("claude", executable)
    if not claude_exe:
        return DiscoveryResult(
            models=[],
            source="static",
            note="CLI `claude` no encontrada en el PATH (mostrando alias integrados).",
        )

    aliases = ["sonnet", "opus", "fable", "haiku"]
    try:
        proc = subprocess.run(
            [claude_exe, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_win_no_window_flags(),
            check=False,
        )
        parsed = parse_claude_cli_help_aliases((proc.stdout or "") + "\n" + (proc.stderr or ""))
        if parsed:
            aliases = parsed
    except (subprocess.TimeoutExpired, OSError) as exc:
        return DiscoveryResult(models=[], source="static", error=f"No se pudo inspeccionar `claude --help`: {exc}")

    labels: dict[str, str] = {}
    extra_models: list[str] = []
    key = (api_key or os.getenv("ANTHROPIC_API_KEY") or "").strip()
    if key:
        anth = discover_anthropic_models(api_key=key, timeout=timeout)
        if anth.source == "live" and anth.models:
            extra_models = anth.models
            labels.update(anth.labels)

    return DiscoveryResult(models=_dedupe([*aliases, *extra_models]), labels=labels, source="live")


def parse_openrouter_models_payload(payload: dict[str, Any], max_models: int = _OPENROUTER_MAX_MODELS) -> tuple[list[str], dict[str, str]]:
    """Filtra y ordena los modelos de texto de OpenRouter poniendo `:free` y familias principales primero."""
    items = payload.get("data")
    if not isinstance(items, list):
        return [], {}

    free_rows: list[tuple[int, str, str]] = []
    priority_rows: list[tuple[int, int, str, str]] = []
    other_rows: list[tuple[int, str, str]] = []

    for entry in items:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        if not mid:
            continue
        low = mid.lower()
        if any(tok in low for tok in _OPENROUTER_EXCLUDE_TOKENS):
            continue
        arch = entry.get("architecture")
        if isinstance(arch, dict):
            out_mods = arch.get("output_modalities")
            if isinstance(out_mods, list) and out_mods and "text" not in out_mods:
                continue
        created = int(entry.get("created") or 0) if str(entry.get("created") or "").isdigit() else 0
        disp = str(entry.get("name") or "").strip()
        if low.endswith(":free"):
            free_rows.append((-created, mid, disp))
        else:
            p_idx = next((idx for idx, pref in enumerate(_OPENROUTER_PRIORITY_PREFIXES) if low.startswith(pref)), None)
            if p_idx is not None:
                priority_rows.append((p_idx, -created, mid, disp))
            else:
                other_rows.append((-created, mid, disp))

    free_rows.sort()
    # Dentro de los de pago prioritarios, ordenar globalmente por fecha descendente para destacar lanzamientos recientes
    priority_rows.sort(key=lambda r: (r[1], r[0], r[2]))
    other_rows.sort()

    combined: list[tuple[str, str]] = [
        *((mid, disp) for _, mid, disp in free_rows),
        *((mid, disp) for _, _, mid, disp in priority_rows),
        *((mid, disp) for _, mid, disp in other_rows),
    ]
    models: list[str] = []
    labels: dict[str, str] = {}
    seen: set[str] = set()
    for mid, disp in combined:
        if mid in seen:
            continue
        seen.add(mid)
        models.append(mid)
        if disp:
            labels[mid] = disp
        if len(models) >= max_models:
            break
    return models, labels


def discover_openrouter_models(
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 10.0,
) -> DiscoveryResult:
    """Consulta el catálogo público de OpenRouter (`/api/v1/models`, funciona incluso sin clave)."""
    key, key_err = _resolve_cloud_key("openrouter", "OPENROUTER_API_KEY", api_key, base_url)
    if key_err:
        return DiscoveryResult(models=[], source="static", error=key_err)
    headers: dict[str, str] = {}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        url = _normalize_openai_models_url(base_url or str(PROVIDER_PRESETS["openrouter"]["base_url"]))
        data = http_client.get_json(url, headers=headers or None, timeout=timeout)
    except urllib.error.HTTPError as exc:
        return DiscoveryResult(models=[], source="static", error=f"OpenRouter API devolvió HTTP {exc.code}.")
    except (urllib.error.URLError, ValueError) as exc:
        return DiscoveryResult(models=[], source="static", error=f"No se pudo consultar OpenRouter API: {exc}")

    models, labels = parse_openrouter_models_payload(data)
    if not models:
        return DiscoveryResult(models=[], source="static", note="OpenRouter no devolvió modelos de texto.")
    return DiscoveryResult(models=models, labels=labels, source="live")


def discover_provider_models(
    provider_id: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
) -> DiscoveryResult:
    """Despacha la consulta en vivo al adaptador del proveedor indicado."""
    pid = canonical_provider(provider_id)
    if pid == "agy":
        return discover_agy_models()
    if pid == "gemini":
        return discover_gemini_models(api_key=api_key, base_url=base_url)
    if pid == "ollama":
        return discover_ollama_models(base_url=base_url)
    if pid == "lmstudio":
        return discover_lmstudio_models(base_url=base_url)
    if pid == "openrouter":
        return discover_openrouter_models(api_key=api_key, base_url=base_url)
    if pid == "groq":
        return discover_groq_models(api_key=api_key, base_url=base_url)
    if pid == "openai":
        return discover_openai_models(api_key=api_key, base_url=base_url)
    if pid == "anthropic":
        return discover_anthropic_models(api_key=api_key, base_url=base_url)
    if pid == "claude_cli":
        return discover_claude_cli_models(api_key=api_key)
    return DiscoveryResult(models=[], source="static", note=f"El proveedor '{pid}' no usa catálogo dinámico.")


# ---------------------------------------------------------------------------
# Servicio con caché en memoria + disco + refresco asíncrono deduplicado
# ---------------------------------------------------------------------------

class ModelCatalogService:
    """Gestiona el catálogo dinámico de modelos por proveedor con TTL, caché en disco y refresco en segundo plano."""

    def __init__(
        self,
        cache_path: str | None = None,
        *,
        cloud_ttl_seconds: float = DEFAULT_CLOUD_TTL_SECONDS,
        local_ttl_seconds: float = DEFAULT_LOCAL_TTL_SECONDS,
    ) -> None:
        self._cache_path = Path(cache_path) if cache_path else None
        self._cloud_ttl = max(5.0, float(cloud_ttl_seconds))
        self._local_ttl = max(2.0, float(local_ttl_seconds))
        self._lock = threading.RLock()
        self._provider_locks: dict[str, threading.Lock] = {p: threading.Lock() for p in CATALOG_PROVIDERS}
        self._entries: dict[str, ProviderCatalogSnapshot] = {}
        self._fetched_mono: dict[str, float] = {}
        self._bg_thread: threading.Thread | None = None
        self._load_disk_cache()

    def _ttl_for(self, provider_id: str) -> float:
        return self._local_ttl if provider_id in _LOCAL_DAEMON_PROVIDERS else self._cloud_ttl

    @staticmethod
    def _static_snapshot(provider_id: str, *, note: str | None = None, error: str | None = None) -> ProviderCatalogSnapshot:
        pid = canonical_provider(provider_id)
        if pid == "simulator":
            return ProviderCatalogSnapshot(
                provider_id="simulator",
                default_model="simulator-agent",
                models=[],
                source="static",
                auto_refresh_supported=False,
            )
        preset = PROVIDER_PRESETS.get(pid) or {}
        default_model = str(preset.get("default_model") or "")
        recommended = _dedupe([str(m) for m in (preset.get("recommended_models") or [])])
        if default_model and default_model not in recommended:
            recommended = [default_model, *recommended]
        return ProviderCatalogSnapshot(
            provider_id=pid,
            default_model=default_model or (recommended[0] if recommended else ""),
            models=recommended,
            source="static",
            updated_at=None,
            auto_refresh_supported=pid in CATALOG_PROVIDERS,
            note=note,
            error=error,
        )

    def _load_disk_cache(self) -> None:
        if not self._cache_path or not self._cache_path.is_file():
            return
        try:
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        providers_data = raw.get("providers") if isinstance(raw, dict) else None
        if not isinstance(providers_data, dict):
            return
        now_epoch = time.time()
        now_mono = time.monotonic()
        with self._lock:
            for pid, entry in providers_data.items():
                canon = canonical_provider(pid)
                if canon not in CATALOG_PROVIDERS or not isinstance(entry, dict):
                    continue
                models = _dedupe([str(m) for m in (entry.get("models") or []) if m])
                if not models:
                    continue
                labels = {
                    str(k): str(v)
                    for k, v in (entry.get("labels") or {}).items()
                    if isinstance(k, str) and isinstance(v, str)
                }
                updated_at = entry.get("updated_at") if isinstance(entry.get("updated_at"), str) else None
                preset_default = str((PROVIDER_PRESETS.get(canon) or {}).get("default_model") or "")
                default_model = preset_default if preset_default in models else models[0]
                self._entries[canon] = ProviderCatalogSnapshot(
                    provider_id=canon,
                    default_model=default_model,
                    models=models,
                    labels=labels,
                    source="cache",
                    updated_at=updated_at,
                    auto_refresh_supported=True,
                )
                # Calcular antigüedad real para respetar el TTL tras reinicios
                if updated_at:
                    try:
                        ts = datetime.fromisoformat(updated_at).timestamp()
                        age = max(0.0, now_epoch - ts)
                        self._fetched_mono[canon] = now_mono - age
                    except ValueError:
                        self._fetched_mono[canon] = 0.0

    def _save_disk_cache_locked(self) -> None:
        if not self._cache_path:
            return
        payload = {
            "version": 1,
            "providers": {
                pid: {
                    "models": snap.models,
                    "labels": snap.labels,
                    "updated_at": snap.updated_at,
                }
                for pid, snap in self._entries.items()
                if snap.source in ("live", "cache") and snap.models
            },
        }
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._cache_path)
        except OSError as exc:
            logger.debug("No se pudo persistir caché de catálogo de modelos: %s", exc)

    def is_stale(self, provider_id: str) -> bool:
        pid = canonical_provider(provider_id)
        if pid not in CATALOG_PROVIDERS:
            return False
        with self._lock:
            last = self._fetched_mono.get(pid)
            if last is None:
                return True
            return (time.monotonic() - last) >= self._ttl_for(pid)

    @property
    def is_refreshing(self) -> bool:
        with self._lock:
            return self._bg_thread is not None and self._bg_thread.is_alive()

    def get_provider_snapshot(self, provider_id: str) -> ProviderCatalogSnapshot:
        """Devuelve la instantánea actual (live/cache/static) sin bloquear en red."""
        pid = canonical_provider(provider_id)
        with self._lock:
            existing = self._entries.get(pid)
            if existing is not None:
                return ProviderCatalogSnapshot(
                    provider_id=existing.provider_id,
                    default_model=existing.default_model,
                    models=list(existing.models),
                    labels=dict(existing.labels),
                    source=existing.source,
                    updated_at=existing.updated_at,
                    auto_refresh_supported=existing.auto_refresh_supported,
                    note=existing.note,
                    error=existing.error,
                )
        return self._static_snapshot(pid)

    def get_all_snapshots(self) -> dict[str, ProviderCatalogSnapshot]:
        return {pid: self.get_provider_snapshot(pid) for pid in CATALOG_PROVIDERS}

    def refresh_provider(
        self,
        provider_id: str,
        *,
        force: bool = False,
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> ProviderCatalogSnapshot:
        """Refresca un proveedor consultándolo en vivo (o devuelve la caché si sigue vigente)."""
        pid = canonical_provider(provider_id)
        if pid not in CATALOG_PROVIDERS:
            return self._static_snapshot(pid)

        has_ephemeral_override = bool((api_key or "").strip() or (base_url or "").strip())

        if not force and not has_ephemeral_override and not self.is_stale(pid):
            return self.get_provider_snapshot(pid)

        plock = self._provider_locks.setdefault(pid, threading.Lock())
        with plock:
            # Doble comprobación tras adquirir el candado por proveedor
            if not force and not has_ephemeral_override and not self.is_stale(pid):
                return self.get_provider_snapshot(pid)

            res = discover_provider_models(pid, api_key=api_key, base_url=base_url)
            now_iso = datetime.now(UTC).isoformat()
            now_mono = time.monotonic()

            if res.source == "live" and res.models:
                preset_default = str((PROVIDER_PRESETS.get(pid) or {}).get("default_model") or "")
                default_model = preset_default if preset_default in res.models else res.models[0]
                snap = ProviderCatalogSnapshot(
                    provider_id=pid,
                    default_model=default_model,
                    models=list(res.models),
                    labels=dict(res.labels),
                    source="live",
                    updated_at=now_iso,
                    auto_refresh_supported=True,
                    note=res.note,
                    error=None,
                )
                # Nunca contaminar caché compartida ni disco si la consulta usó credenciales/URL efímeros
                if not has_ephemeral_override:
                    with self._lock:
                        self._entries[pid] = snap
                        self._fetched_mono[pid] = now_mono
                        self._save_disk_cache_locked()
                return snap

            # Fallo o proveedor no configurado: conservar última caché buena si existe, anotando nota/error
            with self._lock:
                prev = self._entries.get(pid)
                if not has_ephemeral_override:
                    # Marcar intento para no reintentar en cada petición hasta el siguiente TTL (o `force=True`)
                    self._fetched_mono[pid] = now_mono
                if prev is not None and prev.models and not has_ephemeral_override:
                    updated = ProviderCatalogSnapshot(
                        provider_id=pid,
                        default_model=prev.default_model,
                        models=list(prev.models),
                        labels=dict(prev.labels),
                        source="cache",
                        updated_at=prev.updated_at,
                        auto_refresh_supported=True,
                        note=res.note,
                        error=res.error,
                    )
                    self._entries[pid] = updated
                    return updated

            fallback = self._static_snapshot(pid, note=res.note, error=res.error)
            if not has_ephemeral_override:
                with self._lock:
                    self._entries[pid] = fallback
            return fallback

    def refresh_all(
        self,
        *,
        force: bool = False,
        providers: tuple[str, ...] | list[str] | None = None,
    ) -> dict[str, ProviderCatalogSnapshot]:
        """Actualiza en paralelo los proveedores indicados (o todos) y devuelve el catálogo completo."""
        targets = [canonical_provider(p) for p in (providers or CATALOG_PROVIDERS)]
        targets = [p for p in _dedupe(targets) if p in CATALOG_PROVIDERS]
        if not targets:
            return self.get_all_snapshots()

        out: dict[str, ProviderCatalogSnapshot] = {}
        max_workers = min(6, len(targets))
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="praxeon-models") as pool:
            futures = {pool.submit(self.refresh_provider, pid, force=force): pid for pid in targets}
            for fut in as_completed(futures):
                pid = futures[fut]
                try:
                    out[pid] = fut.result()
                except Exception as exc:  # noqa: BLE001 - un proveedor defectuoso nunca rompe el resto
                    logger.debug("Error refrescando catálogo de '%s': %s", pid, exc)
                    out[pid] = self._static_snapshot(pid, error=str(exc))

        full = self.get_all_snapshots()
        full.update(out)
        return full

    def refresh_all_async(
        self,
        *,
        force: bool = False,
        providers: tuple[str, ...] | list[str] | None = None,
    ) -> bool:
        """Lanza un refresco en segundo plano si no hay uno ya en marcha. Devuelve True si se inició."""
        targets = list(providers) if providers else list(CATALOG_PROVIDERS)
        if not force and not any(self.is_stale(p) for p in targets):
            return False

        with self._lock:
            if self._bg_thread is not None and self._bg_thread.is_alive():
                return False

            def _worker() -> None:
                try:
                    self.refresh_all(force=force, providers=targets)
                except Exception as exc:  # noqa: BLE001 - hilo demonio best-effort
                    logger.debug("Refresco en segundo plano de catálogo de modelos interrumpido: %s", exc)

            t = threading.Thread(target=_worker, name="praxeon-model-catalog-refresh", daemon=True)
            self._bg_thread = t
            t.start()
            return True

    def to_response_dict(self, provider_id: str | None = None) -> dict[str, Any]:
        """Construye el payload estándar para `GET /v1/providers/models`."""
        if provider_id:
            canon = canonical_provider(provider_id)
            snap = self.get_provider_snapshot(canon)
            return {
                "providers": {snap.provider_id: snap.to_dict()},
                "refreshing": self.is_refreshing,
            }
        snaps = self.get_all_snapshots()
        return {
            "providers": {pid: snap.to_dict() for pid, snap in snaps.items()},
            "refreshing": self.is_refreshing,
        }


__all__ = [
    "CATALOG_PROVIDERS",
    "DEFAULT_CLOUD_TTL_SECONDS",
    "DEFAULT_LOCAL_TTL_SECONDS",
    "DiscoveryResult",
    "ModelCatalogService",
    "ProviderCatalogSnapshot",
    "canonical_provider",
    "discover_agy_models",
    "discover_anthropic_models",
    "discover_claude_cli_models",
    "discover_gemini_models",
    "discover_groq_models",
    "discover_lmstudio_models",
    "discover_ollama_models",
    "discover_openai_models",
    "discover_openrouter_models",
    "discover_provider_models",
    "parse_agy_models_output",
    "parse_anthropic_models_payload",
    "parse_claude_cli_help_aliases",
    "parse_gemini_models_payload",
    "parse_groq_models_payload",
    "parse_openai_models_payload",
    "parse_openrouter_models_payload",
]
