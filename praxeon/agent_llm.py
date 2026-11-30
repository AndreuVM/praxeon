"""Módulo de cliente LLM desacoplado para el Agente Autónomo en PRAXEON.

Permite sustituir o complementar Google Gemini con proveedores locales (Ollama, LM Studio)
o en la nube con tiers gratuitos generosos (Groq, OpenRouter, OpenAI-compatible) mediante la API
estándar de chat completions (usando urllib nativo, sin dependencias externas pesadas).
"""

from abc import ABC, abstractmethod
import atexit
import base64
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error

from praxeon import http_client, vision
import urllib.parse
import urllib.request


PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "default_model": "llama-3.3-70b-versatile",
        "description": "Groq Cloud (Tier gratuito ultrarrápido: 30 RPM, 14.400 peticiones/día)",
        "env_key": "GROQ_API_KEY",
        "requires_key": True,
        "recommended_models": [
            "llama-3.3-70b-versatile",
            "qwen-2.5-coder-32b",
            "deepseek-r1-distill-llama-70b",
            "llama-3.1-8b-instant",
        ],
    },
    "ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5-coder:7b",
        "description": "Ollama Local (100% privado, offline, sin coste ni límites de cuota)",
        "env_key": "OLLAMA_API_KEY",
        "requires_key": False,
        "recommended_models": [
            "qwen2.5-coder:7b",
            "qwen2.5-coder:1.5b",
            "qwen2.5-coder:14b",
            "llama3.2:3b",
            "deepseek-r1:7b",
            "mistral:7b",
        ],
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "qwen/qwen-2.5-coder-32b-instruct:free",
        "description": "OpenRouter (Modelos gratuitos con sufijo :free y catálogo multimodelo)",
        "env_key": "OPENROUTER_API_KEY",
        "requires_key": True,
        "recommended_models": [
            "qwen/qwen-2.5-coder-32b-instruct:free",
            "meta-llama/llama-3.3-70b-instruct:free",
            "deepseek/deepseek-r1:free",
        ],
    },
    "lmstudio": {
        "base_url": "http://localhost:1234/v1",
        "default_model": "local-model",
        "description": "LM Studio Local (Servidor local compatible con OpenAI en http://localhost:1234)",
        "env_key": "LM_STUDIO_API_KEY",
        "requires_key": False,
        "recommended_models": ["local-model"],
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "description": "OpenAI API Oficial",
        "env_key": "OPENAI_API_KEY",
        "requires_key": True,
        "recommended_models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1", "o4-mini"],
    },
    "anthropic": {
        "base_url": "https://api.anthropic.com",
        "default_model": "claude-sonnet-5-5",
        "description": "Anthropic Claude por API (facturación por tokens, independiente de la suscripción de claude.ai)",
        "env_key": "ANTHROPIC_API_KEY",
        "requires_key": True,
        "recommended_models": ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-1"],
    },
    "claude_cli": {
        "base_url": None,
        "default_model": "sonnet",
        "description": "CLI de Claude en segundo plano (usa la sesión de tu suscripción de claude.ai, sin clave de API)",
        "env_key": None,
        "requires_key": False,
        "recommended_models": ["sonnet", "opus", "fable", "haiku"],
    },
    "agy": {
        "base_url": None,
        "default_model": "gemini-3.8-flash-medium",
        "description": "CLI de Antigravity (agy) en segundo plano, solo como generador de texto y con sus herramientas bloqueadas (usa la sesión de tu cuenta de Google, sin clave de API)",
        "env_key": None,
        "requires_key": False,
        # El primero es el predeterminado (el servidor y la interfaz usan el mismo). Orden: primero los que responden en 2-5 s por turno, luego los
        # de más esfuerzo y las familias argon/carbon, que tardan 3-5 veces más (medido con el agy real). El catálogo vivo se actualiza con `agy models`.
        "recommended_models": [
            "gemini-3.8-flash-medium", "gemini-3.8-flash-low",
            "gemini-4-neon-medium", "gemini-4-neon-low",
            "gemini-4-hydrogen-low", "claude-sonnet-5-5-low", "gpt-oss-120b-medium",
            "claude-sonnet-5-5-medium", "claude-opus-5-5-low", "claude-opus-5-5-medium", "gemini-4-hydrogen-medium",
            "gemini-3.8-flash-high", "gemini-4-neon-high", "gemini-4-neon-xhigh",
            "claude-sonnet-5-5-high", "claude-opus-5-5-high", "gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh",
            "gemini-4-argon-low", "gemini-4-argon-medium", "gemini-4-argon-high",
            "gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high",
        ],
    },
    "gemini": {
        "base_url": None,
        "default_model": "gemini-3.8-flash",
        "description": "Google GenAI / Gemini",
        "env_key": "GEMINI_API_KEY",
        "requires_key": True,
        "recommended_models": [
            "gemini-3.8-flash",
            "gemini-4-neon",
            "gemini-4-hydrogen",
            "gemini-4-carbon",
            "gemini-4-argon",
            "gemini-3.7-flash",
            "gemini-3.6-flash",
            "gemma-4-31b-it",
            "gemma-4-26b-a4b-it",
            "gemini-2.5-pro",
            "gemini-2.5-flash",
        ],
    },
}


class SafeNoAuthForwardRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Manejador de redirección seguro (Finding 5):
    Elimina cabeceras de autorización si una redirección cambia de host o dominio,
    impidiendo la fuga de credenciales a destinos no aprobados.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            orig_netloc = urllib.parse.urlparse(req.get_full_url()).netloc.lower()
            new_netloc = urllib.parse.urlparse(newurl).netloc.lower()
            if orig_netloc and new_netloc and orig_netloc != new_netloc:
                for h in ("Authorization", "authorization", "x-api-key", "X-API-Key"):
                    new_req.headers.pop(h, None)
                    new_req.unredirected_hdrs.pop(h, None)
        return new_req


def _is_custom_endpoint(provider_name: str, base_url: str | None) -> bool:
    """Verifica si base_url apunta a un destino distinto al origin oficial del proveedor (Finding 5)."""
    if not base_url:
        return False
    preset = PROVIDER_PRESETS.get(provider_name)
    if not preset or not preset.get("base_url"):
        return True
    user_host = urllib.parse.urlparse(base_url.rstrip("/")).netloc.lower()
    preset_host = urllib.parse.urlparse(preset["base_url"].rstrip("/")).netloc.lower()
    return bool(user_host and preset_host and user_host != preset_host)


# Configurar el opener seguro por defecto para proteger redirecciones
try:
    urllib.request.install_opener(urllib.request.build_opener(SafeNoAuthForwardRedirectHandler()))
except Exception:  # noqa: BLE001, S110 - best-effort: si no se instala el opener seguro, urllib usa el suyo
    pass


_THINK_TAG_RE = re.compile(r"<think>(.*?)(?:</think>|\Z)", re.DOTALL | re.IGNORECASE)
_AGY_EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh|max)$", re.IGNORECASE)

REASONING_LEVELS: tuple[str, ...] = ("off", "low", "medium", "high")
_OPENAI_REASONING_EFFORT: dict[str, str] = {"off": "none", "low": "low", "medium": "medium", "high": "high"}
_ANTHROPIC_THINKING_BUDGETS: dict[str, int] = {"low": 1024, "medium": 4096, "high": 10240}
_GEMINI_THINKING_BUDGETS: dict[str, int] = {"off": 0, "low": 1024, "medium": 4096, "high": 10240}
_GEMINI_THINKING_LEVELS: dict[str, str] = {"off": "MINIMAL", "low": "LOW", "medium": "MEDIUM", "high": "HIGH"}


def normalize_reasoning_level(value: str | None) -> str | None:
    """Normaliza `reasoning_level` a `None` (por defecto del proveedor) o uno de `off|low|medium|high`."""
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if not cleaned or cleaned in ("default", "auto"):
        return None
    if cleaned not in REASONING_LEVELS:
        raise ValueError(
            f"Nivel de razonamiento inválido: {value!r}. Valores permitidos: {', '.join(REASONING_LEVELS)} (o vacío para usar el valor por defecto)."
        )
    return cleaned


def next_reasoning_level(level: str | None) -> str | None:
    """Devuelve el siguiente peldaño en `off -> low -> medium -> high` (o `None` si ya está en el techo).

    Si el nivel actual es `None` (valor por defecto del proveedor), sube a `'high'` para garantizar un
    incremento efectivo sobre el valor base sin cambiar de modelo.
    """
    normalized = normalize_reasoning_level(level)
    if normalized is None:
        return "high"
    idx = REASONING_LEVELS.index(normalized)
    if idx + 1 >= len(REASONING_LEVELS):
        return None
    return REASONING_LEVELS[idx + 1]


def _split_think_tags(text: str) -> tuple[str, str]:
    """Separa bloques `<think>...</think>` del texto visible (DeepSeek-R1 y modelos razonadores locales)."""
    if "<think>" not in text.lower():
        return "", text
    parts = _THINK_TAG_RE.findall(text)
    visible = _THINK_TAG_RE.sub("", text)
    return "\n".join(parts), visible


def _estimate_thinking_tokens(total_output_tokens: int, thinking_chars: int, visible_chars: int) -> int:
    """Estima la fracción de tokens de razonamiento cuando el proveedor los incluye en la salida sin desglosar el entero."""
    if total_output_tokens <= 0 or thinking_chars <= 0:
        return 0
    if visible_chars <= 0:
        return total_output_tokens
    est = round(total_output_tokens * thinking_chars / (thinking_chars + visible_chars))
    return max(1, min(total_output_tokens, est))


class BaseAgentLLM(ABC):
    """Interfaz base para modelos LLM generativos del Agente Autónomo."""

    # True si el proveedor guarda la conversación en una sesión abierta: no hace falta comprimir el historial
    stateful_session = False
    # False en CLIs cuyo `--effort` queda fijado al arrancar el subproceso (S1G-03 · R-083)
    supports_runtime_reasoning_change = True
    # Tokens reales de la última llamada ({prompt_tokens, output_tokens, cached_tokens, reasoning_tokens}); None si no se informaron.
    # Invariante: output_tokens incluye siempre reasoning_tokens (total facturable de salida) y prompt_tokens incluye cached_tokens.
    last_usage: dict[str, int] | None = None
    # Coste en USD de la última llamada si el proveedor lo informa (p. ej. la CLI de Claude); None si no
    last_cost_usd: float | None = None
    # Nivel de razonamiento interno configurado (None = valor por defecto del proveedor; off/low/medium/high)
    _reasoning_level: str | None = None

    @property
    def reasoning_level(self) -> str | None:
        return self._reasoning_level

    def set_reasoning_level(self, level: str | None) -> None:
        self._reasoning_level = normalize_reasoning_level(level)

    def _record_usage(self, prompt: Any, output: Any, cached: Any = 0, reasoning: Any = 0) -> None:
        def _n(value: Any) -> int:
            try:
                return max(0, int(value or 0))
            except (TypeError, ValueError):
                return 0

        prompt_n = _n(prompt)
        output_n = _n(output)
        cached_n = _n(cached)
        reasoning_n = _n(reasoning)
        if reasoning_n > output_n:
            output_n = reasoning_n
        self.last_usage = {
            "prompt_tokens": prompt_n,
            "output_tokens": output_n,
            "cached_tokens": cached_n,
            "reasoning_tokens": reasoning_n,
        }

    def _usage_from_openai(self, usage: Any) -> None:
        """Formato OpenAI/Groq/OpenRouter/Ollama(/v1): cached_tokens y completion_tokens_details.reasoning_tokens."""
        if isinstance(usage, dict):
            prompt_details = usage.get("prompt_tokens_details")
            cached = prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else 0
            comp_details = usage.get("completion_tokens_details")
            reasoning = (
                comp_details.get("reasoning_tokens") if isinstance(comp_details, dict) else None
            ) or usage.get("reasoning_tokens") or 0
            self._record_usage(usage.get("prompt_tokens"), usage.get("completion_tokens"), cached, reasoning)

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Nombre del proveedor del LLM."""
        pass

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Nombre o identificador del modelo."""
        pass

    @abstractmethod
    def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
        """Genera una respuesta en formato texto para el turno del agente.

        Un mensaje puede traer `images` (lista de `{mime, data (base64)}`, ver `praxeon.vision`): cada cliente las pone con la forma de su proveedor.
        """
        pass

    def end_session(self) -> None:
        """Libera recursos de la conversación (procesos abiertos, etc.). Por defecto no hace nada."""
        return None

    def abort(self) -> None:
        """Corta de inmediato cualquier operación en curso (botón Detener). Por defecto no hace nada."""
        return None


class OpenAICompatibleLLM(BaseAgentLLM):
    """Cliente universal compatible con OpenAI (Ollama, LM Studio, Groq, OpenRouter, Mistral, etc.)."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        provider_name: str = "openai_compatible",
        timeout: float = 120.0,
        temperature: float = 0.2,
        max_tokens: int = 1024,
        reasoning_level: str | None = None,
    ) -> None:
        clean_url = base_url.rstrip("/")
        if not clean_url.endswith("/v1"):
            clean_url = f"{clean_url}/v1"
        self._endpoint = f"{clean_url}/chat/completions"
        self._base_url = clean_url
        self._model = model
        self._api_key = api_key or "sk-no-key-required"
        self._provider_name = provider_name
        self._timeout = timeout
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._reasoning_level = normalize_reasoning_level(reasoning_level)
        self._reasoning_unsupported = False

    @property
    def provider_name(self) -> str:
        return self._provider_name

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def endpoint(self) -> str:
        return self._endpoint

    def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
        payload_messages: list[dict[str, Any]] = []
        if system_prompt:
            payload_messages.append({"role": "system", "content": system_prompt})

        for m in messages:
            role = m.get("role", "user")
            content: Any = m.get("content", "")
            if role not in ("system", "user", "assistant"):
                role = "user"
            images = vision.valid_images(m.get("images"))
            if images and role == "user":
                content = vision.openai_content(str(content), images)      # `image_url` con una URL de datos (OpenAI, Groq, OpenRouter…)
            payload_messages.append({"role": role, "content": content})

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": payload_messages,
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
            "stream": False,
        }
        if self._reasoning_level and not self._reasoning_unsupported:
            payload["reasoning_effort"] = _OPENAI_REASONING_EFFORT[self._reasoning_level]

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Praxeon/1.0.0 (Autonomous Agent Runtime)",
        }
        if self._api_key and self._api_key != "none":
            headers["Authorization"] = f"Bearer {self._api_key}"

        if "openrouter" in self._provider_name.lower() or "openrouter" in self._base_url:
            headers["HTTP-Referer"] = "https://github.com/AndreuVM/praxeon"
            headers["X-Title"] = "PRAXEON Agent Supervisor"

        # Intentar con endpoint configurado y con fallback de loopback (localhost <-> 127.0.0.1)
        endpoints_to_try = [self._endpoint]
        if "localhost" in self._endpoint:
            endpoints_to_try.append(self._endpoint.replace("localhost", "127.0.0.1"))
        elif "127.0.0.1" in self._endpoint:
            endpoints_to_try.append(self._endpoint.replace("127.0.0.1", "localhost"))

        last_url_err = None
        for ep in endpoints_to_try:
            try:
                data = http_client.post_json(ep, payload, headers=headers, timeout=self._timeout)
                self._usage_from_openai(data.get("usage"))
                choices = data.get("choices", [])
                if not choices:
                    return ""
                msg = choices[0].get("message", {})
                # Si respondió con un endpoint alternativo, guardarlo para futuras llamadas
                self._endpoint = ep
                return (msg.get("content") or "").strip()
            except urllib.error.HTTPError as http_err:
                body = ""
                try:
                    body = http_err.read().decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001, S110 - best-effort: leer el cuerpo del error HTTP no debe enmascarar el error original
                    pass
                if (
                    http_err.code == 400
                    and "reasoning_effort" in payload
                    and any(tok in body.lower() for tok in ("reasoning_effort", "reasoning", "unsupported", "unrecognized", "unknown", "extra_forbidden"))
                ):
                    logging.getLogger(__name__).info(
                        "[%s] El modelo '%s' no admite reasoning_effort=%s; degradando en silencio al valor por defecto.",
                        self._provider_name, self._model, payload["reasoning_effort"],
                    )
                    self._reasoning_unsupported = True
                    payload.pop("reasoning_effort", None)
                    data = http_client.post_json(ep, payload, headers=headers, timeout=self._timeout)
                    self._usage_from_openai(data.get("usage"))
                    choices = data.get("choices", [])
                    if not choices:
                        return ""
                    msg = choices[0].get("message", {})
                    self._endpoint = ep
                    return (msg.get("content") or "").strip()
                if http_err.code == 429:
                    raise RuntimeError(
                        f"[{self._provider_name}] Límite de cuota excedido (HTTP 429) en {ep}. "
                        f"Detalle: {body}"
                    ) from http_err
                elif http_err.code in (401, 403):
                    raise RuntimeError(
                        f"[{self._provider_name}] Error de autenticación (HTTP {http_err.code}). "
                        f"Verifica la clave de API para {self._provider_name}. Detalle: {body}"
                    ) from http_err
                else:
                    raise RuntimeError(
                        f"[{self._provider_name}] Error HTTP {http_err.code} llamando a {ep}: {body}"
                    ) from http_err
            except urllib.error.URLError as url_err:
                last_url_err = url_err
                err_str = str(getattr(url_err, "reason", url_err)).lower()
                if "timed out" in err_str:
                    raise TimeoutError(
                        f"[{self._provider_name}] Timeout tras {self._timeout:.0f}s esperando respuesta del modelo '{self.model_name}'. "
                        "El modelo puede estar cargando pesos en RAM/VRAM o el hardware requiere más tiempo. "
                        "Puedes aumentar PRAXEON_LLM_TIMEOUT en tu entorno si tu hardware requiere más tiempo."
                    ) from url_err
                continue

        if last_url_err:
            if "localhost" in self._endpoint or "127.0.0.1" in self._endpoint:
                raise ConnectionError(
                    f"[{self._provider_name}] No se pudo conectar al servidor local en {self._base_url}. "
                    "Verifica que el servicio esté activo ejecutando 'ollama serve' en tu terminal o abriendo la app de Ollama."
                ) from last_url_err
            raise ConnectionError(
                f"[{self._provider_name}] Error de conexión de red hacia {self._endpoint}: {last_url_err.reason}"
            ) from last_url_err


class OllamaLLM(OpenAICompatibleLLM):
    """Ollama por su API nativa (/api/chat).

    El endpoint compatible con OpenAI (/v1) ignora `num_ctx` y Ollama usa entonces su contexto por defecto (4096 tokens
    en muchas instalaciones): un prompt más largo se trunca por el principio, justo donde van las instrucciones. La API
    nativa permite fijar el contexto. El valor debe ser constante entre llamadas: cambiarlo recarga el modelo y pierde
    la caché del prefijo, que Ollama reutiliza por sí mismo mientras el principio del prompt no cambia.
    """

    def __init__(self, *args: Any, num_ctx: int | None = None, keep_alive: str = "30m", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._num_ctx = int(num_ctx or os.getenv("PRAXEON_OLLAMA_NUM_CTX", "8192"))
        self._keep_alive = keep_alive
        root = self._base_url[:-3] if self._base_url.endswith("/v1") else self._base_url
        self._native_endpoint = f"{root}/api/chat"
        self._use_native = True
        self._think_mode = "auto"   # "auto" | "bool" | "unsupported"

    @property
    def num_ctx(self) -> int:
        return self._num_ctx

    def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
        if not self._use_native:
            return super().generate(messages, system_prompt)
        payload_messages: list[dict[str, Any]] = []
        if system_prompt:
            payload_messages.append({"role": "system", "content": system_prompt})
        for m in messages:
            role = m.get("role", "user")
            msg: dict[str, Any] = {"role": role if role in ("system", "user", "assistant") else "user", "content": m.get("content", "")}
            images = vision.valid_images(m.get("images"))
            if images and msg["role"] == "user":
                msg["images"] = vision.ollama_images(images)               # Ollama nativo: lista de base64 sin cabecera
            payload_messages.append(msg)
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": payload_messages,
            "stream": False,
            "keep_alive": self._keep_alive,
            "options": {"num_ctx": self._num_ctx, "num_predict": self._max_tokens, "temperature": self._temperature},
        }
        if self._reasoning_level and self._think_mode != "unsupported":
            if self._reasoning_level == "off":
                payload["think"] = False
            elif self._think_mode == "bool":
                payload["think"] = True
            else:
                payload["think"] = self._reasoning_level
        while True:
            try:
                data = http_client.post_json(self._native_endpoint, payload, timeout=self._timeout)
                break
            except urllib.error.HTTPError as http_err:
                if http_err.code == 404:   # Ollama muy antiguo, o un servidor que solo habla /v1
                    self._use_native = False
                    return super().generate(messages, system_prompt)
                detail = ""
                try:
                    detail = http_err.read().decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001, S110 - best-effort: leer el cuerpo del error HTTP no debe enmascarar el error original
                    pass
                low_detail = detail.lower()
                if http_err.code == 400 and "think" in payload:
                    if isinstance(payload["think"], str) and "does not support thinking" not in low_detail:
                        # Modelos como deepseek-r1 solo aceptan think booleano (true/false), no niveles textuales
                        self._think_mode = "bool"
                        payload["think"] = True
                        continue
                    if "think" in low_detail or "does not support" in low_detail:
                        logging.getLogger(__name__).info(
                            "[ollama] El modelo '%s' no admite el parámetro 'think'; degradando en silencio al valor por defecto.",
                            self._model,
                        )
                        self._think_mode = "unsupported"
                        payload.pop("think", None)
                        continue
                raise RuntimeError(f"[ollama] Error HTTP {http_err.code} llamando a {self._native_endpoint}: {detail}") from http_err
            except urllib.error.URLError:
                return super().generate(messages, system_prompt)   # reutiliza sus mensajes de error (daemon apagado, timeout...)

        msg = data.get("message") or {}
        raw_content = str(msg.get("content") or "")
        msg_thinking = str(msg.get("thinking") or "")
        tag_thinking, visible_content = _split_think_tags(raw_content)
        thinking_text = msg_thinking + ("\n" if msg_thinking and tag_thinking else "") + tag_thinking
        prompt_tokens = int(data.get("prompt_eval_count") or 0)
        eval_count = int(data.get("eval_count") or 0)
        cached_tokens = int(data.get("prompt_eval_cached_count") or 0)
        explicit_reasoning = data.get("reasoning_tokens")
        if explicit_reasoning is None:
            explicit_reasoning = data.get("thinking_tokens")
        if explicit_reasoning is not None:
            reasoning_tokens = explicit_reasoning
        else:
            reasoning_tokens = _estimate_thinking_tokens(eval_count, len(thinking_text), len(visible_content.strip()))
        self._record_usage(prompt_tokens, eval_count, cached_tokens, reasoning_tokens)
        if prompt_tokens >= self._num_ctx * 0.95:
            logging.getLogger(__name__).warning(
                "[ollama] El prompt (%d tokens) llena el contexto num_ctx=%d: Ollama puede haber descartado el principio "
                "(instrucciones). Sube PRAXEON_OLLAMA_NUM_CTX si tu VRAM lo permite.", prompt_tokens, self._num_ctx,
            )
        cleaned = visible_content.strip() if tag_thinking else raw_content.strip()
        return cleaned or raw_content.strip()


class AnthropicLLM(BaseAgentLLM):
    """Cliente de la API de mensajes de Anthropic (Claude). Se factura por tokens con la clave de API."""

    API_VERSION = "2023-06-01"
    RETRY_STATUS = (429, 500, 502, 503, 529)

    def __init__(
        self,
        api_key: str,
        model: str = "claude-sonnet-5-5",
        base_url: str = "https://api.anthropic.com",
        timeout: float = 180.0,
        max_tokens: int = 8192,
        temperature: float | None = None,
        max_retries: int = 2,
        retry_delay: float = 2.0,
        prompt_cache: bool | None = None,
        reasoning_level: str | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._endpoint = f"{base_url.rstrip('/')}/v1/messages"
        # Caching automático de prompt (el punto de corte se mueve al último bloque): solo contra la API oficial
        self._prompt_cache = self._endpoint.startswith("https://api.anthropic.com/") if prompt_cache is None else prompt_cache
        self._timeout = timeout
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._max_retries = max_retries
        self._retry_delay = retry_delay
        self._reasoning_level = normalize_reasoning_level(reasoning_level)
        self._thinking_unsupported = False

    @property
    def provider_name(self) -> str:
        return "anthropic"

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @staticmethod
    def _build_messages(messages: list[dict[str, Any]], system_prompt: str | None):
        """La API exige turnos que alternen user/assistant empezando por user y sin textos vacíos."""
        system_parts = [system_prompt] if system_prompt else []
        turns: list[dict[str, Any]] = []
        for m in messages:
            text = str(m.get("content", "")).strip()
            images = vision.valid_images(m.get("images")) if m.get("role") != "assistant" else []
            if not text and not images:
                continue
            role = m.get("role", "user")
            if role == "system":
                system_parts.append(text)
                continue
            role = "assistant" if role == "assistant" else "user"
            if turns and turns[-1]["role"] == role:
                if text:
                    turns[-1]["content"] = (turns[-1]["content"] + "\n\n" + text) if turns[-1]["content"] else text
                turns[-1]["images"].extend(images)
            else:
                turns.append({"role": role, "content": text, "images": list(images)})
        if not turns or turns[0]["role"] != "user":
            turns.insert(0, {"role": "user", "content": "Comienza.", "images": []})
        built: list[dict[str, Any]] = []
        for t in turns:
            if t["images"]:                                              # imágenes antes del texto, como bloques `image` en base64
                built.append({"role": t["role"], "content": vision.anthropic_content(t["content"] or "Mira la imagen adjunta.", t["images"])})
            else:
                built.append({"role": t["role"], "content": t["content"]})
        return "\n\n".join(system_parts), built

    def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
        system, turns = self._build_messages(messages, system_prompt)
        payload: dict[str, Any] = {"model": self._model, "max_tokens": self._max_tokens, "messages": turns}
        if system:
            payload["system"] = system
        if self._prompt_cache:
            payload["cache_control"] = {"type": "ephemeral"}
        thinking_enabled = False
        if self._reasoning_level and not self._thinking_unsupported:
            if self._reasoning_level == "off":
                payload["thinking"] = {"type": "disabled"}
            else:
                budget = _ANTHROPIC_THINKING_BUDGETS[self._reasoning_level]
                payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
                payload["max_tokens"] = max(self._max_tokens, budget + 1024)
                thinking_enabled = True
        # La API de Anthropic prohíbe enviar temperature != 1 cuando extended thinking está habilitado
        if self._temperature is not None and not thinking_enabled:
            payload["temperature"] = self._temperature
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self._api_key,
            "anthropic-version": self.API_VERSION,
            "User-Agent": "Praxeon/1.0.0 (Autonomous Agent Runtime)",
        }

        attempt = 0
        while True:
            try:
                data = http_client.post_json(self._endpoint, payload, headers=headers, timeout=self._timeout)
                break
            except urllib.error.HTTPError as http_err:
                detail = ""
                try:
                    detail = http_err.read().decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001, S110 - best-effort: leer el cuerpo del error HTTP no debe enmascarar el error original
                    pass
                if (
                    http_err.code == 400
                    and "thinking" in payload
                    and any(tok in detail.lower() for tok in ("thinking", "budget_tokens", "unsupported", "not supported"))
                ):
                    logging.getLogger(__name__).info(
                        "[anthropic] El modelo '%s' no admite el parámetro 'thinking'; degradando en silencio al valor por defecto.",
                        self._model,
                    )
                    self._thinking_unsupported = True
                    payload.pop("thinking", None)
                    payload["max_tokens"] = self._max_tokens
                    if self._temperature is not None:
                        payload["temperature"] = self._temperature
                    continue
                if http_err.code in self.RETRY_STATUS and attempt < self._max_retries:
                    attempt += 1
                    try:
                        wait = float(http_err.headers.get("retry-after") or self._retry_delay)
                    except (TypeError, ValueError):
                        wait = self._retry_delay
                    time.sleep(min(max(wait, 0.0), 20.0))
                    continue
                if http_err.code in (401, 403):
                    raise RuntimeError(
                        f"[anthropic] Error de autenticación (HTTP {http_err.code}). Verifica ANTHROPIC_API_KEY. Detalle: {detail}"
                    ) from http_err
                if http_err.code == 429:
                    raise RuntimeError(f"[anthropic] Límite de uso o de saldo excedido (HTTP 429). Detalle: {detail}") from http_err
                if http_err.code == 529:
                    raise RuntimeError(f"[anthropic] La API está sobrecargada (HTTP 529). Detalle: {detail}") from http_err
                raise RuntimeError(f"[anthropic] Error HTTP {http_err.code} llamando a {self._endpoint}: {detail}") from http_err
            except urllib.error.URLError as url_err:
                if "timed out" in str(getattr(url_err, "reason", url_err)).lower():
                    raise TimeoutError(
                        f"[anthropic] Timeout tras {self._timeout:.0f}s esperando al modelo '{self._model}'. "
                        "Puedes aumentar PRAXEON_LLM_TIMEOUT."
                    ) from url_err
                raise ConnectionError(f"[anthropic] Error de conexión hacia {self._endpoint}: {url_err.reason}") from url_err

        usage = data.get("usage") or {}
        read = usage.get("cache_read_input_tokens") or 0
        written = usage.get("cache_creation_input_tokens") or 0
        output_tokens = int(usage.get("output_tokens") or 0)
        blocks = data.get("content") or []
        text = "".join(block.get("text", "") for block in blocks if isinstance(block, dict) and block.get("type") == "text").strip()
        thinking_text = "".join(block.get("thinking", "") for block in blocks if isinstance(block, dict) and block.get("type") == "thinking")
        explicit_reasoning = usage.get("thinking_tokens")
        if explicit_reasoning is None:
            explicit_reasoning = usage.get("reasoning_tokens")
        if explicit_reasoning is not None:
            reasoning_tokens = explicit_reasoning
        else:
            reasoning_tokens = _estimate_thinking_tokens(output_tokens, len(thinking_text), len(text))
        self._record_usage((usage.get("input_tokens") or 0) + read + written, output_tokens, read, reasoning_tokens)
        if data.get("stop_reason") == "max_tokens":
            logging.getLogger(__name__).warning(
                "[anthropic] La respuesta se cortó por max_tokens (%d): el modelo no pudo terminar. Sube el límite si escribe archivos largos.",
                self._max_tokens,
            )
        return text


class _CliSession:
    """Un proceso de una CLI de modelos (`claude -p` en modo stream-json) que se mantiene abierto entre turnos.

    Las subclases cambian solo el protocolo: cómo se codifica un mensaje de usuario (`_encode`), cuál de las líneas que
    devuelve es el resultado del turno (`_result_of`) y qué se vigila del resto del flujo (`_observe`).
    """

    label = "claude_cli"
    cli_name = "la CLI de Claude"
    thread_name = "praxeon-claude-cli"

    def __init__(self, cmd: list[str], env: dict[str, str], workdir: str, *, cleanup_dirs: tuple[str, ...] | None = None) -> None:
        self.workdir = workdir
        self._cleanup_dirs = tuple(cleanup_dirs) if cleanup_dirs is not None else (workdir,)
        self.aborted = False
        self.users: list[str] = []   # textos user ya entregados al proceso (para validar que la conversación continúa)
        self.n_turns = 0             # nº de mensajes de la conversación que el proceso ya conoce
        self.cost_total = 0.0        # coste acumulado (USD) que informa la CLI en este proceso
        self._lines: queue.Queue[str | None] = queue.Queue()
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", cwd=workdir, env=env,
        )
        threading.Thread(target=self._pump, name=self.thread_name, daemon=True).start()

    def _pump(self) -> None:
        try:
            for line in self.proc.stdout:  # type: ignore[union-attr]
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        self._lines.put(None)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def _encode(self, text: str) -> str:
        return json.dumps({"type": "user", "message": {"role": "user", "content": text}})

    def _result_of(self, event: Any) -> dict[str, Any] | None:
        """El resultado del turno si `event` es el evento final; None si no."""
        return event if isinstance(event, dict) and event.get("type") == "result" else None

    def _begin_turn(self) -> None:
        """Se llama antes de enviar cada turno (para reiniciar contadores propios de la subclase)."""

    def _observe(self, event: Any) -> None:
        """Se llama con cada evento JSON del flujo que no es el resultado. Puede lanzar para abortar el turno."""

    def ask(self, text: str, timeout: float) -> dict[str, Any]:
        """Envía un turno de usuario y espera el evento de resultado de la CLI."""
        self._begin_turn()
        assert self.proc.stdin is not None
        self.proc.stdin.write(self._encode(text) + "\n")
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        tail: list[str] = []
        while True:
            try:
                line = self._lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError(f"[{self.label}] Timeout tras {timeout:.0f}s esperando a {self.cli_name}.") from None
            if line is None:
                raise RuntimeError(f"[{self.label}] La CLI terminó inesperadamente. Salida: {' '.join(tail)[-400:]}")
            try:
                event = json.loads(line)
            except ValueError:
                tail.append(line.strip())
                continue
            result = self._result_of(event)
            if result is not None:
                return result
            self._observe(event)
            if time.monotonic() > deadline:
                raise TimeoutError(f"[{self.label}] Timeout tras {timeout:.0f}s esperando a {self.cli_name}.")

    def kill_tree(self) -> None:
        """Mata inmediatamente el árbol de procesos de la CLI (incluidos subagentes y comandos hijos)."""
        self.aborted = True
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:  # noqa: BLE001, S110
            pass
        if self.proc.poll() is not None:
            return
        if sys.platform == "win32":
            try:
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True, timeout=5, check=False)  # nosec B603, B607
            except Exception:  # noqa: BLE001, S110
                pass
        try:
            self.proc.kill()
        except Exception:  # noqa: BLE001, S110
            pass

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=3)
        except Exception:  # noqa: BLE001 - limpieza del proceso hijo: cualquier fallo al cerrarlo se resuelve matándolo
            self.kill_tree()
        for d in self._cleanup_dirs:
            shutil.rmtree(d, ignore_errors=True)


class ClaudeCLILLM(BaseAgentLLM):
    """Usa la CLI `claude` instalada como LLM puro (sin herramientas), con la sesión de la suscripción de claude.ai.

    Mantiene un proceso abierto por conversación (modo stream-json): el primer turno lo arranca y los siguientes solo
    envían el mensaje nuevo, sin reiniciar la CLI ni reenviar el historial. Si la conversación no continúa la anterior
    (reintento, historial comprimido) o el proceso muere, se abre uno nuevo con el historial completo. Se quitan del
    entorno las claves de API de Anthropic para que use el inicio de sesión de la suscripción y no facture por tokens.
    """

    _STRIP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
    MAX_SESSIONS = 4
    stateful_session = True   # la CLI guarda la conversación: el historial no se comprime
    supports_runtime_reasoning_change = False  # --effort se fija en _open(); S1G-03 no muta ni reemplaza la sesión base (R-083)
    _NO_IMAGES = "[claude_cli] La CLI de Claude no admite imágenes por este canal: usa el proveedor Anthropic con su clave de API."
    _BINARY = "claude"
    _MISSING = "No se encuentra la CLI 'claude' en el PATH. Instálala e inicia sesión con tu cuenta (ejecuta 'claude' una vez)."

    def __init__(
        self,
        model: str = "sonnet",
        executable: str | None = None,
        timeout: float = 300.0,
        reasoning_level: str | None = None,
    ) -> None:
        self._model = model
        self._executable = executable or shutil.which(self._BINARY)
        self._timeout = timeout
        self._reasoning_level = normalize_reasoning_level(reasoning_level)
        self._sessions: dict[Any, _CliSession] = {}
        self._live_sessions: set[_CliSession] = set()
        self._live_lock = threading.Lock()
        self._lock = threading.RLock()
        self._tainted = False
        self._warm_session: _CliSession | None = None
        self._warm_next_turn = False
        if not self._executable:
            raise ValueError(self._MISSING)
        atexit.register(self.end_session)

    @property
    def provider_name(self) -> str:
        return "claude_cli"

    @property
    def model_name(self) -> str:
        return self._model

    @staticmethod
    def _transcript(turns: list[Any]) -> str:
        lines = [f"[{'ASSISTANT' if role == 'assistant' else 'USER'}]: {text}" for role, text in turns]
        return "\n\n".join(lines) + "\n\n[ASSISTANT]:"

    def _open(self, system: str) -> _CliSession:
        env = {k: v for k, v in os.environ.items() if k not in self._STRIP_ENV}
        workdir = tempfile.mkdtemp(prefix="praxeon-claude-")
        cmd = [
            self._executable, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--tools", "", "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config",
            "--disable-slash-commands", "--model", self._model,
        ]
        # La CLI de Claude admite --effort (low/medium/high); con 'off' se omite (degradación silenciosa al modo sin thinking)
        if self._reasoning_level in ("low", "medium", "high"):
            cmd += ["--effort", self._reasoning_level]
        if system:
            sp_file = Path(workdir) / "system.txt"
            sp_file.write_text(system, encoding="utf-8")
            cmd += ["--system-prompt-file", str(sp_file)]
        try:
            return _CliSession(cmd, env, workdir)
        except OSError as exc:
            shutil.rmtree(workdir, ignore_errors=True)
            raise ConnectionError(f"[claude_cli] No se pudo ejecutar la CLI de Claude: {exc}") from exc

    def _drop(self, key: Any) -> None:
        session = self._sessions.pop(key, None)
        if session is not None:
            with self._live_lock:
                self._live_sessions.discard(session)
            session.close()

    def abort(self) -> None:
        """Corta de inmediato todos los procesos CLI vivos sin bloquearse en el turno en curso."""
        self._tainted = True
        with self._live_lock:
            live = list(self._live_sessions)
        for session in live:
            session.kill_tree()

    def is_tainted(self) -> bool:
        """True si el proceso CLI fue abortado o sufrió un fallo que impide reciclarlo en el pool."""
        if self._tainted:
            return True
        with self._live_lock:
            return any(s.aborted for s in self._live_sessions)

    def set_reasoning_level(self, level: str | None) -> None:
        """Fija el nivel base antes de `_open()`. Con un proceso CLI ya vivo (`--effort` fijo) no muta la sesión base (R-083)."""
        normalized = normalize_reasoning_level(level)
        if self.has_alive_session():
            if normalized != self._reasoning_level:
                logging.getLogger(__name__).debug(
                    "[%s] Ignorando cambio de reasoning_level en caliente (%s -> %s): --effort fijo en proceso CLI vivo",
                    self.provider_name,
                    self._reasoning_level,
                    normalized,
                )
            return
        self._reasoning_level = normalized

    def has_alive_session(self) -> bool:
        """True si conserva al menos un subproceso CLI vivo y sin abortar."""
        with self._lock:
            candidates: list[_CliSession] = list(self._sessions.values())
            if self._warm_session is not None:
                candidates.append(self._warm_session)
            return any(s.alive() and not s.aborted for s in candidates)

    def active_pid(self) -> int | None:
        """PID del subproceso CLI vivo activo, o None si no hay ninguno."""
        with self._lock:
            if self._warm_session is not None and self._warm_session.alive() and not self._warm_session.aborted:
                return int(self._warm_session.proc.pid)
            for s in reversed(list(self._sessions.values())):
                if s.alive() and not s.aborted:
                    return int(s.proc.pid)
        return None

    def prepare_warm_mission(self) -> bool:
        """Prepara el subproceso CLI caliente para una nueva misión del mismo hilo `chat_id` (RQ-010).

        Conserva el mismo proceso hijo (y sus acumulados `cost_total`/`usage_totals`) pero reinicia el
        seguimiento por misión (`n_turns`, `users`) para que el paso 1 envíe solo el nuevo prompt delta
        sin reenviar `<instrucciones_del_sistema>` ni `chat_history`. Devuelve False si ya no está vivo.
        """
        with self._lock:
            if self.is_tainted():
                return False
            chosen: _CliSession | None = None
            if self._warm_session is not None and self._warm_session.alive() and not self._warm_session.aborted:
                chosen = self._warm_session
            else:
                for s in reversed(list(self._sessions.values())):
                    if s.alive() and not s.aborted:
                        chosen = s
                        break
            if chosen is None:
                return False
            # Cerrar cualquier otra sesión secundaria que no sea la elegida
            for k in list(self._sessions):
                s = self._sessions.pop(k)
                if s is not chosen:
                    with self._live_lock:
                        self._live_sessions.discard(s)
                    s.close()
            chosen.n_turns = 0
            chosen.users = []
            self._warm_session = chosen
            self._warm_next_turn = True
            return True

    def end_session(self) -> None:
        """Cierra todos los procesos abiertos (al terminar el nodo o la misión)."""
        with self._lock:
            self._warm_next_turn = False
            warm = self._warm_session
            self._warm_session = None
            for key in list(self._sessions):
                s = self._sessions.pop(key, None)
                if s is not None:
                    if s is warm:
                        warm = None
                    with self._live_lock:
                        self._live_sessions.discard(s)
                    s.close()
            if warm is not None:
                with self._live_lock:
                    self._live_sessions.discard(warm)
                warm.close()
        atexit.unregister(self.end_session)

    def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
        if any(vision.valid_images(m.get("images")) for m in messages):
            raise RuntimeError(self._NO_IMAGES)
        system_parts = [system_prompt] if system_prompt else []
        turns: list[Any] = []
        base_users: list[str] = []
        for m in messages:
            text = str(m.get("content", "")).strip()
            if not text:
                continue
            role = m.get("role", "user")
            if role == "system":
                system_parts.append(text)
            else:
                norm_role = "assistant" if role == "assistant" else "user"
                turns.append((norm_role, text))
                if norm_role == "user":
                    base_text = str(m.get("base_content", text)).strip() or text
                    base_users.append(base_text)
        if not turns:
            turns = [("user", "Comienza.")]
            base_users = ["Comienza."]
        system = "\n\n".join(system_parts)

        with self._lock:
            root_turn = ("user", base_users[0]) if turns[0][0] == "user" and base_users else turns[0]
            key = (system, root_turn, self._reasoning_level)
            session = self._sessions.get(key)
            outgoing: str | None = None

            # Entrega incremental en el paso 1 de una nueva misión reutilizando un proceso caliente del pool
            if self._warm_next_turn:
                warm = self._warm_session
                self._warm_next_turn = False
                self._warm_session = None
                if warm is not None and warm.alive() and not warm.aborted:
                    session = warm
                    self._sessions[key] = session
                    outgoing = turns[0][1] if len(turns) == 1 and turns[0][0] == "user" else self._transcript(turns)
                elif warm is not None:
                    with self._live_lock:
                        self._live_sessions.discard(warm)
                    warm.close()

            if session is not None and outgoing is None:
                outgoing = self._continuation(session, turns) if session.alive() else None
                if outgoing is None:
                    self._drop(key)
                    session = None
            if session is None:
                while len(self._sessions) >= self.MAX_SESSIONS:
                    self._drop(next(iter(self._sessions)))
                session = self._open(system)
                with self._live_lock:
                    self._live_sessions.add(session)
                self._sessions[key] = session
                outgoing = turns[0][1] if len(turns) == 1 and turns[0][0] == "user" else self._transcript(turns)
                outgoing = self._first_message(system, outgoing)

            try:
                data = session.ask(outgoing or "", self._timeout)
            except Exception:
                self._tainted = True
                self._drop(key)   # el estado del proceso es incierto: el siguiente turno empieza de cero
                raise
            try:
                text = self._read_result(data, session)
            except Exception:
                self._tainted = True
                self._drop(key)
                raise
            session.n_turns = len(turns)
            session.users = base_users
            return text

    def _first_message(self, system: str, text: str) -> str:
        """Texto del primer mensaje de una conversación nueva. Claude recibe el sistema por archivo, así que no cambia."""
        return text

    def _read_result(self, data: dict[str, Any], session: _CliSession) -> str:
        """Texto de la respuesta a partir del evento de resultado; registra uso y coste. Lanza si la CLI informa un error."""
        if data.get("is_error"):
            detail = str(data.get("result") or "")[:500]
            if "login" in detail.lower() or "authenticat" in detail.lower():
                raise RuntimeError(f"[claude_cli] La CLI no tiene sesión iniciada. Ejecuta 'claude' y haz login. Detalle: {detail}")
            raise RuntimeError(f"[claude_cli] La CLI devolvió un error: {detail}")
        if data.get("permission_denials"):
            logging.getLogger(__name__).warning("[claude_cli] La CLI denegó usos de herramientas")
        usage = data.get("usage") or {}
        read = usage.get("cache_read_input_tokens") or 0
        reasoning = usage.get("thinking_tokens")
        if reasoning is None:
            reasoning = usage.get("reasoning_tokens") or 0
        self._record_usage(
            (usage.get("input_tokens") or 0) + read + (usage.get("cache_creation_input_tokens") or 0),
            usage.get("output_tokens"), read, reasoning,
        )
        total_cost = data.get("total_cost_usd")
        if isinstance(total_cost, (int, float)):
            # la CLI informa el coste acumulado del proceso: el de este turno es la diferencia
            self.last_cost_usd = max(0.0, float(total_cost) - session.cost_total)
            session.cost_total = float(total_cost)
        return str(data.get("result") or "").strip()

    @staticmethod
    def _continuation(session: _CliSession, turns: list[Any]) -> str | None:
        """Mensaje nuevo si `turns` continúa la conversación que el proceso ya conoce; None si hay que reiniciar."""
        known = session.n_turns
        if known == 0 or len(turns) <= known:
            return None
        if [t for r, t in turns[:known] if r == "user"] != session.users:
            return None                       # el historial cambió (compresión, reintento): reiniciar
        rest = turns[known:]
        if rest and rest[0][0] == "assistant":
            rest = rest[1:]                   # la respuesta del modelo ya está en su contexto
        if not rest or any(r != "user" for r, _ in rest):
            return None
        return "\n\n".join(t for _, t in rest)


# --------------------------------------------------------------------------------------------------------------------
# agy (CLI de Antigravity) como LLM puro (FE-014, nota N-017).
#
# `agy` es un AGENTE: en modo `-p` arranca con ~60 herramientas propias (ejecutar comandos, escribir archivos, buscar en la web,
# subagentes, programar tareas, navegador…) y, según el settings.json del usuario, con todas aprobadas de antemano. No tiene un
# equivalente de `claude --tools ""`. Una CLI que actúa por su cuenta se saltaría la política, el supervisor y el sandbox de
# PRAXEON, así que se la usa solo como generador de texto y se le CIERRAN todas las herramientas con varias barreras
# (comprobado con el agy real, ver la nota N-018 de MarQ y docs/plans/…-plan-funciones-pendientes.md §4.7):
#   1. Un hook PreToolUse en `<workdir>/.agents/hooks.json` (`praxeon/agy_hook.py`) que rechaza toda herramienta que el usuario no
#      haya activado a mano, y con un mensaje que le dice al modelo qué hacer en su lugar. Es la barrera principal: las reglas
#      `permissions.deny` solo cubren siete categorías y `deny:["*"]` no es un comodín. FALLA CERRADO: un comando que no existe o
#      que sale con código distinto de cero también bloquea.
#   2. `toolPermission: request-review`, reglas deny de esas siete categorías y `allowNonWorkspaceAccess: false`
#      (con `--settings`, solo para esta sesión: no toca el settings.json del usuario) y `--sandbox`.
#   3. El flujo de eventos se vigila: una ACCIÓN de agy (paso con `tool_name` o de tipo `tool`/`subagent`) que llegue a ejecutarse (estado
#      DONE) sin estar activada mata el proceso y falla el turno. Un paso que no es una acción (p. ej. `error_message`) es un aviso, no una
#      herramienta ejecutada: tomarlo por una violación hizo fallar misiones reales (el modelo llamaba a su `run_command` nativo y el bloqueo
#      llegaba como `error_message`).
# El directorio de trabajo es temporal y vacío.
_AGY_DENIED_CATEGORIES = ("command", "write_file", "read_file", "read_url", "mcp", "execute_url", "download_url")
_AGY_SETTINGS = {
    "toolPermission": "request-review",
    "allowNonWorkspaceAccess": False,
    "permissions": {"allow": [], "ask": [], "deny": [f"{c}(*)" for c in _AGY_DENIED_CATEGORIES]},
}
# PRAXEON y agy llaman IGUAL a sus herramientas (run_command, read_file, write_file…): sin esta aclaración el modelo llama a la nativa, que
# está bloqueada, en vez de escribir la acción como texto para que PRAXEON la ejecute.
_AGY_SAME_NAMES = (
    "OJO: las acciones del formato de respuesta (run_command, read_file, write_file, list_dir…) NO son tus herramientas nativas aunque se llamen "
    "igual: escríbelas como TEXTO en la línea «Action: …» y PRAXEON las ejecutará. Nunca las invoques como herramienta propia."
)
_AGY_TEXT_FORMAT_EXAMPLE = (
    "\nPROHIBIDO usar function calling (tool_calls nativos) para las acciones de PRAXEON. "
    "Escribe SIEMPRE las 2 líneas como texto plano exacto, ejemplo:\n"
    "Thought: Voy a listar el directorio actual para inspeccionar los archivos reales del proyecto.\n"
    'Action: list_dir({"path": "."})'
)
_AGY_NO_TOOLS_NOTE = (
    "Eres un módulo de razonamiento puro: NO uses ninguna de tus herramientas propias (están desactivadas y cualquier intento "
    "se bloquea). Responde solo con texto, siguiendo exactamente las instrucciones anteriores. "
    + _AGY_SAME_NAMES
    + _AGY_TEXT_FORMAT_EXAMPLE
)


class _AgySession(_CliSession):
    """Un proceso `agy -p= --input-format stream-json` abierto entre turnos (protocolo NDJSON propio de agy)."""

    label = "agy"
    cli_name = "la CLI de agy"
    thread_name = "praxeon-agy-cli"
    # Pasos del flujo que SON una acción de agy (los vigila el monitor). Cualquier paso con `tool_name` también lo es. Lo demás (respuesta,
    # mensaje del sistema, `error_message`…) no es una herramienta ejecutada.
    _ACTION_STEPS = frozenset({"tool", "subagent"})

    blocked_tools: list[str]
    executed_tools: list[str]
    notices: list[str]                            # pasos de error/aviso de agy que no son una acción (p. ej. `error_message`)
    allowed_tools: frozenset[str] = frozenset()   # lo que el usuario activó (nombres de paso del flujo); vacío = ninguna
    state_dir: str | None = None                  # donde el hook deja sus eventos y PRAXEON el número de turno
    conversation_id: str | None = None
    turn = 0
    events_offset = 0
    turn_started = 0.0

    def _encode(self, text: str) -> str:
        return json.dumps({"event": "user", "message": {"content": text}})

    def _result_of(self, event: Any) -> dict[str, Any] | None:
        if isinstance(event, dict) and event.get("event") == "result" and isinstance(event.get("result"), dict):
            return event["result"]
        return None

    def _begin_turn(self) -> None:
        self.blocked_tools = []
        self.executed_tools = []
        self.notices = []
        self.turn += 1
        self.turn_started = time.time()
        if self.state_dir:
            # el hook cuenta las llamadas permitidas POR TURNO: este fichero le dice en cuál está
            Path(self.state_dir, "turn").write_text(str(self.turn), encoding="utf-8")

    def _observe(self, event: Any) -> None:
        if not isinstance(event, dict):
            return
        if event.get("event") == "init" and isinstance(event.get("conversation_id"), str):
            self.conversation_id = event["conversation_id"]
            logging.getLogger(__name__).info(
                "[agy] Sesión iniciada: conversation_id=%s (pid=%s)", self.conversation_id, self.proc.pid
            )
            return
        step = event.get("step_update")
        if not isinstance(step, dict):
            return
        name = str(step.get("tool_name") or "")
        step_type = str(step.get("step_type") or "")
        state = step.get("state")
        if not name and step_type not in self._ACTION_STEPS:
            if state == "ERROR" or "error" in step_type:
                self.notices.append(step_type or "?")
            return
        name = name or step_type
        if state == "DONE":
            if name in self.allowed_tools:
                self.executed_tools.append(name)
                return
            raise RuntimeError(
                f"[agy] La CLI ejecutó por su cuenta «{name}», que no está activada: el bloqueo de herramientas no ha funcionado. "
                "Se cierra la sesión; no uses este proveedor hasta revisar la versión de agy."
            )
        if state == "ERROR":
            self.blocked_tools.append(name)


class AgyCLILLM(ClaudeCLILLM):
    """Usa la CLI `agy` (Antigravity) como LLM puro, con la sesión de tu cuenta de Google y SIN sus herramientas.

    Mismo esquema que `ClaudeCLILLM`: un proceso por conversación, solo se envía el mensaje nuevo y se reinicia si el
    historial no continúa. Diferencias: agy no tiene `--system-prompt-file`, así que el prompt de sistema viaja dentro del
    primer mensaje; y sus herramientas se cierran como se explica arriba.

    `tools` son los grupos de `praxeon.agy_tools` que el usuario activó (ya validados y confirmados). Con ninguno, el hook
    es el `exit 2` de siempre. Con alguno, el hook es `praxeon/agy_hook.py` con una lista de permitidas: lo demás sigue
    bloqueado. Lo que agy genere (imágenes) se recoge con `take_activity()` tras cada turno.
    """

    _STRIP_ENV = ("GEMINI_API_KEY", "GOOGLE_API_KEY")   # que use el inicio de sesión de la cuenta, no una clave de API
    _NO_IMAGES = "[agy] La CLI de agy no admite imágenes por este canal: usa un proveedor con clave de API y un modelo con visión."
    _BINARY = "agy"
    _MISSING = "No se encuentra la CLI 'agy' en el PATH. Instálala e inicia sesión con tu cuenta (ejecuta 'agy' una vez)."
    MAX_IMAGES_PER_TURN = 4
    MAX_IMAGE_BYTES = 15 * 1024 * 1024
    _IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")

    def __init__(
        self,
        model: str = "gemini-3.8-flash-medium",
        executable: str | None = None,
        timeout: float = 300.0,
        tools: tuple[str, ...] | list[str] | None = None,
        workspace_root: str | None = None,
        reasoning_level: str | None = None,
    ) -> None:
        max_turn_env = os.environ.get("PRAXEON_AGY_MAX_TURN_SECONDS", "").strip()
        if max_turn_env:
            try:
                timeout = min(timeout, max(5.0, float(max_turn_env)))
            except ValueError:
                pass
        super().__init__(model=model, executable=executable, timeout=timeout, reasoning_level=reasoning_level)
        from praxeon import agy_tools

        self._tools = tuple(tools or ())
        self._workspace_root = os.path.realpath(workspace_root) if workspace_root and os.path.isdir(workspace_root) else None
        pkg_root = str(Path(__file__).resolve().parent.parent) if self._workspace_root else None
        self._policy = agy_tools.build_policy(self._tools, workspace_root=self._workspace_root, package_root=pkg_root) if self._tools else None
        self._activity: dict[str, Any] = {"tools": [], "denied": 0, "images": []}

    @property
    def provider_name(self) -> str:
        return "agy"

    @property
    def enabled_tools(self) -> tuple[str, ...]:
        return self._tools

    def prepare_warm_mission(self) -> bool:
        """Prepara el subproceso `agy` caliente para una nueva misión aislando `mission_caps` y actividad (R-083).

        Trunca `state_dir/hook_events.jsonl` y reinicia `events_offset = 0` y `turn = 0` para que los topes por misión
        (`mission_caps`) cuenten solo la misión nueva, conservando `seen_artifacts` y `usage_totals` (deltas S1G-04).
        """
        if not super().prepare_warm_mission():
            return False
        from praxeon import agy_hook

        with self._lock:
            warm = self._warm_session
            if isinstance(warm, _AgySession):
                warm.turn = 0
                warm.events_offset = 0
                if warm.state_dir:
                    agy_hook.reset_mission_state(warm.state_dir)
            self._activity = {"tools": [], "denied": 0, "images": []}
        return True

    @staticmethod
    def _quote(path: str) -> str:
        return '"' + path.replace('"', "") + '"'

    def _hook_command(self, hook: Path, policy: Path, state: Path) -> str:
        """Comando del hook. Un solo par de comillas por argumento: agy lo ejecuta con el shell del sistema."""
        return f"{self._quote(sys.executable)} -I {self._quote(str(hook))} {self._quote(str(policy))} {self._quote(str(state))}"

    def _build_settings(self) -> dict[str, Any]:
        from praxeon import agy_tools

        allowed_cats = set(agy_tools.allowed_permissions(self._tools))
        if not allowed_cats:
            return _AGY_SETTINGS
        return {
            "toolPermission": "request-review",
            "allowNonWorkspaceAccess": False,
            "permissions": {
                "allow": [f"{c}(*)" for c in _AGY_DENIED_CATEGORIES if c in allowed_cats],
                "ask": [],
                "deny": [f"{c}(*)" for c in _AGY_DENIED_CATEGORIES if c not in allowed_cats],
            },
        }

    @staticmethod
    def _resolve_model_and_effort(model: str, reasoning_level: str | None) -> tuple[str, str | None]:
        """Traduce `reasoning_level` al esquema de `agy`: los modelos con sufijo (`-medium`, `-high`…) rechazan `--effort` si
        no se quita el sufijo. Modelos de nivel único (`gpt-oss-*`, `orchestrator`) degradan en silencio."""
        if not reasoning_level:
            return model, None
        low = model.lower()
        if low.startswith("gpt-oss-") or "orchestrator" in low:
            return model, None
        # agy admite low|medium|high|xhigh|max; 'off' se degrada a 'low' (mínimo disponible en agy)
        effort = "low" if reasoning_level == "off" else reasoning_level
        base = _AGY_EFFORT_SUFFIX_RE.sub("", model)
        return (base or model), effort

    def _open(self, system: str) -> _CliSession:
        from praxeon import agy_tools

        real_home = Path(os.environ.get("USERPROFILE") or os.environ.get("HOME") or Path.home())
        env = {k: v for k, v in os.environ.items() if k not in self._STRIP_ENV}
        state_dir = tempfile.mkdtemp(prefix="praxeon-agy-")
        root = Path(state_dir)
        use_ws = bool(self._workspace_root and agy_tools.needs_workspace(self._tools))
        cwd = str(self._workspace_root) if use_ws else state_dir
        session_agy_home: Path | None = None
        try:
            if self._isolate_profile():
                profile = self._profile_dir()
                profile.mkdir(parents=True, exist_ok=True)
                self._prune_profile()
                if agy_tools.needs_mcp(self._tools):
                    user_mcp = real_home / ".gemini" / "config" / "mcp_config.json"
                    if user_mcp.is_file():
                        mcp_profile = root / "agy-mcp-profile"
                        (mcp_profile / ".gemini" / "config").mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(user_mcp, mcp_profile / ".gemini" / "config" / "mcp_config.json")
                        profile = mcp_profile
                        if not os.environ.get("PRAXEON_AGY_HOME"):
                            session_agy_home = mcp_profile / ".gemini" / "antigravity-cli"
                env["USERPROFILE"] = env["HOME"] = str(profile)      # agy busca su configuración, plugins y memoria bajo la carpeta de usuario
            (root / ".agents").mkdir()
            # copia del hook DENTRO de state_dir: no ensucia el workspace del usuario. Con herramientas de workspace activas
            # agy arranca en el workspace real y descubre el hook mediante `--add-dir <state_dir>` con nombre único por sesión.
            policy_data = self._policy if self._policy is not None else {"tools": [], "subagents": [], "caps": {}}
            hook = root / "agy_hook.py"
            shutil.copyfile(Path(__file__).with_name("agy_hook.py"), hook)
            policy = root / "agy_policy.json"
            policy.write_text(json.dumps(policy_data), encoding="utf-8")
            hook_name = f"praxeon-gate-{root.name}" if use_ws else "hooks"
            hooks = {hook_name: {"PreToolUse": [{"matcher": ".*", "hooks": [{"type": "command", "command": self._hook_command(hook, policy, root)}]}]}}
            allowed = set(policy_data["tools"]) | ({"invoke_subagent"} if policy_data["subagents"] else set())
            (root / ".agents" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
            settings = root / "praxeon-agy-settings.json"
            settings.write_text(json.dumps(self._build_settings()), encoding="utf-8")
            eff_model, eff_level = self._resolve_model_and_effort(self._model, self._reasoning_level)
            cmd = [
                self._executable, "--input-format", "stream-json", "--output-format", "stream-json", "--model", eff_model,
                "--settings", str(settings), "--disable-slash-commands", "--sandbox",
            ]
            if eff_level:
                cmd += ["--effort", eff_level]
            if use_ws:
                cmd += ["--add-dir", state_dir]
            cmd.append("-p=")
            session = _AgySession(cmd, env, cwd, cleanup_dirs=(state_dir,))
            session.allowed_tools = frozenset(allowed)
            session.state_dir = state_dir
            session.agy_home_override = session_agy_home  # type: ignore[attr-defined]
            session.blocked_tools, session.executed_tools, session.notices = [], [], []
            logging.getLogger(__name__).info(
                "[agy] Proceso CLI arrancado (_open): pid=%s, modelo=%s, isolate=%s",
                session.proc.pid, self._model, self._isolate_profile(),
            )
            return session
        except OSError as exc:
            shutil.rmtree(state_dir, ignore_errors=True)
            raise ConnectionError(f"[agy] No se pudo ejecutar la CLI de agy: {exc}") from exc

    @staticmethod
    def _continuation(session: _CliSession, turns: list[Any]) -> str | None:
        """Con sesión viva y más turnos que `session.n_turns`, envía `turns[session.n_turns:]` sin exigir igualdad byte a byte con `session.users`."""
        known = session.n_turns
        if not getattr(session, "alive", lambda: True)() or known == 0 or len(turns) <= known:
            return None
        rest = turns[known:]
        if rest and rest[0][0] == "assistant":
            rest = rest[1:]                   # la respuesta previa del asistente ya está en la memoria de sesión de agy
        if not rest:
            return None
        return "\n\n".join(t if r == "user" else f"[ASSISTANT]: {t}" for r, t in rest)

    def _first_message(self, system: str, text: str) -> str:
        head = f"<instrucciones_del_sistema>\n{system}\n</instrucciones_del_sistema>\n\n" if system else ""
        return f"{head}{_AGY_NO_TOOLS_NOTE if self._policy is None else self._tools_note()}\n\n{text}"

    def _tools_note(self) -> str:
        from praxeon import agy_tools

        names = ", ".join(agy_tools.GROUPS[g].title.lower() for g in self._tools)
        ws_hint = (
            f"Si usas herramientas propias de archivos o comandos, trabaja únicamente dentro de '{self._workspace_root}' (ignora cualquier carpeta auxiliar 'praxeon-agy-*'). "
            if self._workspace_root else ""
        )
        return (
            "Eres un módulo de razonamiento. Solo tienes activadas estas capacidades: " + names + ". Úsalas solo si la tarea las pide; "
            "cualquier otra herramienta tuya está desactivada y se bloquea. " + ws_hint
            + "Responde con texto siguiendo exactamente las instrucciones anteriores. "
            + _AGY_SAME_NAMES
            + _AGY_TEXT_FORMAT_EXAMPLE
        )

    # ---------------------------------------------------------------------------------------- resultado y actividad
    # Los modelos de Gemini en agy a veces intentan una LLAMADA A FUNCIÓN en vez de escribir la acción como texto (PRAXEON y agy usan los mismos
    # nombres de herramienta) y agy la rechaza: «Your previous response contained an improperly formatted function call… Malformed function
    # call». Es un fallo del modelo, no del proveedor: se le pide de nuevo la respuesta SOLO en texto (acotado) en vez de degradar la misión.
    MALFORMED_CALL_RETRIES = 2
    _MALFORMED_CALL_MARKERS = ("improperly formatted function call", "malformed function call")
    _MALFORMED_CALL_NUDGE = (
        "Tu respuesta anterior no se pudo interpretar: agy la tomó por una llamada a función mal formada. No llames a ninguna función ni "
        "herramienta: responde de nuevo SOLO con texto, en el formato Thought/Action de las instrucciones."
    )

    @classmethod
    def _is_malformed_call(cls, data: dict[str, Any]) -> bool:
        if str(data.get("status") or "").upper() == "SUCCESS":
            return False
        text = f"{data.get('error') or ''} {data.get('response') or ''}".lower()
        return any(marker in text for marker in cls._MALFORMED_CALL_MARKERS)

    def _read_result(self, data: dict[str, Any], session: _CliSession) -> str:
        retries = 0
        while isinstance(session, _AgySession) and retries < self.MALFORMED_CALL_RETRIES and self._is_malformed_call(data):
            retries += 1
            logging.getLogger(__name__).warning(
                "[agy] El modelo dejó una llamada a función mal formada (reintento %d de %d): se le pide la respuesta de nuevo, solo en texto",
                retries, self.MALFORMED_CALL_RETRIES,
            )
            data = session.ask(self._MALFORMED_CALL_NUDGE, self._timeout)
        status = str(data.get("status") or "").upper()
        if status != "SUCCESS":
            detail = str(data.get("error") or data.get("response") or status or "sin detalle")[:500]
            low = detail.lower()
            if any(w in low for w in ("login", "log in", "sign in", "authenticat", "credential", "unauthorized")):
                hint = (
                    f" PRAXEON usa un perfil propio de agy ({self._profile_dir()}): si tu sesión no se comparte (credenciales en un archivo en vez del "
                    "almacén del sistema), inicia sesión en ese perfil o desactívalo con PRAXEON_AGY_ISOLATE=0."
                    if self._isolate_profile() else ""
                )
                raise RuntimeError(f"[agy] La CLI no tiene sesión iniciada. Ejecuta 'agy' y haz login.{hint} Detalle: {detail}")
            if any(w in low for w in ("quota", "rate limit", "resource_exhausted", "exhausted", "429")):
                raise RuntimeError(f"[agy] Cuota o límite de uso agotado en tu cuenta. Detalle: {detail}")
            raise RuntimeError(f"[agy] La CLI devolvió un error: {detail}")
        blocked = getattr(session, "blocked_tools", [])
        if blocked:
            logging.getLogger(__name__).warning("[agy] PRAXEON bloqueó %d intento(s) de la CLI de usar herramientas propias: %s", len(blocked), ", ".join(blocked))
        notices = getattr(session, "notices", [])
        if notices:
            logging.getLogger(__name__).warning("[agy] La CLI informó %d aviso(s) de error durante el turno (%s): suele ser el bloqueo de una herramienta propia", len(notices), ", ".join(sorted(set(notices))))
        usage = data.get("usage") or {}
        raw_in = int(usage.get("input_tokens") or 0)
        raw_out = int(usage.get("output_tokens") or 0)
        raw_cached = int(usage.get("cache_read_tokens") or 0)
        raw_reasoning_val = usage.get("thinking_tokens")
        if raw_reasoning_val is None:
            raw_reasoning_val = usage.get("reasoning_tokens") or 0
        raw_reasoning = int(raw_reasoning_val or 0)
        # agy informa contadores acumulados de toda la sesión (y `input_tokens` excluye `cache_read_tokens`):
        # calculamos el delta de este turno respecto al acumulado anterior del proceso.
        prev = getattr(session, "usage_totals", None)
        if not isinstance(prev, dict):
            prev = {"input": 0, "output": 0, "cached": 0, "reasoning": 0}
            try:
                session.usage_totals = prev  # type: ignore[attr-defined]
            except AttributeError:
                pass
        d_in = raw_in - prev["input"] if raw_in >= prev["input"] else raw_in
        d_out = raw_out - prev["output"] if raw_out >= prev["output"] else raw_out
        d_cached = raw_cached - prev["cached"] if raw_cached >= prev["cached"] else raw_cached
        d_reasoning = raw_reasoning - prev["reasoning"] if raw_reasoning >= prev["reasoning"] else raw_reasoning
        prev.update({"input": raw_in, "output": raw_out, "cached": raw_cached, "reasoning": raw_reasoning})
        self._record_usage(d_in + d_cached, d_out, d_cached, d_reasoning)
        if isinstance(session, _AgySession) and session.conversation_id:
            logging.getLogger(__name__).info(
                "[agy] Turno %d completado en conversation_id=%s (pid=%s)",
                session.turn, session.conversation_id, session.proc.pid,
            )
        if self._policy is not None and isinstance(session, _AgySession):
            self._collect_activity(session)
        return str(data.get("response") or "").strip()

    # ------------------------------------------------------------------------------------------------ perfil propio de agy
    # Con el perfil del usuario, agy tardaba 20-40 s POR TURNO aunque el modelo respondiera en 2 s: antes de cada llamada carga sus plugins,
    # skills (48 solo en «science»), reglas, memoria, servidores MCP y hooks globales. Con un perfil limpio un turno tarda 1-5 s (medido con el
    # agy real). PRAXEON usa agy solo como generador de texto, así que no necesita nada de eso, y el perfil propio es además más seguro: no hereda
    # el `toolPermission: always-proceed`, los permisos ni los hooks globales del usuario. El inicio de sesión se comparte porque agy lo guarda en el
    # almacén de credenciales del sistema (comprobado en Windows). Solo se verificó en Windows: allí es lo predeterminado; en otros sistemas, con
    # PRAXEON_AGY_ISOLATE=1. Con PRAXEON_AGY_ISOLATE=0 se usa el perfil del usuario.
    PROFILE_MAX_AGE_DAYS = 7

    @staticmethod
    def _isolate_profile() -> bool:
        value = os.environ.get("PRAXEON_AGY_ISOLATE", "").strip().lower()
        if value in ("1", "true", "yes", "on"):
            return True
        if value in ("0", "false", "no", "off"):
            return False
        return sys.platform == "win32"

    @staticmethod
    def _profile_dir() -> Path:
        return Path(os.environ.get("PRAXEON_AGY_PROFILE_DIR") or Path.home() / ".praxeon" / "agy-home")

    @classmethod
    def _agy_home(cls) -> Path:
        """Carpeta de datos de agy donde deja las conversaciones y artefactos (de ahí se recogen las imágenes generadas)."""
        if os.environ.get("PRAXEON_AGY_HOME"):
            return Path(os.environ["PRAXEON_AGY_HOME"])
        base = cls._profile_dir() if cls._isolate_profile() else Path.home()
        return base / ".gemini" / "antigravity-cli"

    def _prune_profile(self) -> None:
        """Borra las conversaciones de más de PROFILE_MAX_AGE_DAYS del perfil PROPIO de PRAXEON. Nunca toca datos del usuario ni nada fuera de él."""
        if not self._isolate_profile():
            return
        try:
            root = self._profile_dir().resolve()
            brain = (self._agy_home() / "brain").resolve()
            if root not in brain.parents or not brain.is_dir():
                return                                       # PRAXEON_AGY_HOME apunta fuera del perfil propio: no se toca
            limit = time.time() - self.PROFILE_MAX_AGE_DAYS * 86400
            for entry in brain.iterdir():
                if entry.is_dir() and not entry.is_symlink() and entry.stat().st_mtime < limit:
                    shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass                                             # limpieza de cortesía: un fallo no debe impedir la sesión

    def _artifact_dir(self, session: _AgySession) -> Path | None:
        """Carpeta de artefactos de esta conversación, solo si está DENTRO de `<agy>/brain/` (nunca una ruta que dé agy sin comprobar)."""
        if not session.conversation_id:
            return None
        home = getattr(session, "agy_home_override", None) or self._agy_home()
        brain = (home / "brain").resolve()
        try:
            resolved = (brain / session.conversation_id).resolve()
        except (OSError, ValueError):
            return None
        # el id viene del flujo de agy: solo vale si cae directamente dentro de brain/ (sin «..» ni separadores)
        return resolved if resolved.parent == brain and resolved.is_dir() else None

    def _collect_activity(self, session: _AgySession) -> None:
        """Anota las herramientas permitidas que se usaron y recoge las imágenes nuevas que agy generó en este turno."""
        events = Path(session.state_dir or "", "hook_events.jsonl")
        offset = getattr(session, "events_offset", 0)
        try:
            with open(events, encoding="utf-8") as f:
                f.seek(offset)
                lines = f.read().splitlines()
                session.events_offset = f.tell()  # type: ignore[attr-defined]
        except OSError:
            lines = []
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("decision") == "allow":
                self._activity["tools"].append({"name": rec.get("name"), "detail": rec.get("detail") or ""})
            else:
                self._activity["denied"] += 1
        if "image-generator" not in (self._policy or {}).get("subagents", []):
            return
        self._collect_images(session)

    def _collect_images(self, session: _AgySession) -> None:
        if not vision.available():
            logging.getLogger(__name__).warning("[agy] No se recogen las imágenes generadas: falta Pillow (%s)", vision.INSTALL_HINT)
            return
        art = self._artifact_dir(session)
        if art is None:
            logging.getLogger(__name__).warning("[agy] No se encontró la carpeta de artefactos de la conversación: no se recogen imágenes.")
            return
        seen: set[str] = getattr(session, "seen_artifacts", set())
        session.seen_artifacts = seen  # type: ignore[attr-defined]
        taken = 0
        for path in sorted(art.iterdir(), key=lambda q: q.stat().st_mtime if q.exists() else 0.0):
            if taken >= self.MAX_IMAGES_PER_TURN:
                break
            if path.suffix.lower() not in self._IMAGE_SUFFIXES or path.name in seen or path.is_symlink() or not path.is_file():
                continue
            try:
                st = path.stat()
                if st.st_mtime < session.turn_started - 2 or st.st_size > self.MAX_IMAGE_BYTES:
                    seen.add(path.name)
                    continue
                processed = vision.process_image(path.read_bytes())
            except (OSError, vision.ImageError) as exc:
                logging.getLogger(__name__).warning("[agy] Se descarta el archivo generado «%s»: %s", path.name, exc)
                seen.add(path.name)
                continue
            seen.add(path.name)
            taken += 1
            self._activity["images"].append({
                "name": path.stem, "data": processed.data, "mime": processed.mime, "width": processed.width, "height": processed.height,
            })

    def take_activity(self) -> dict[str, Any]:
        """Lo que agy hizo con las herramientas activadas desde la última vez: usadas, bloqueadas e imágenes (ya sin metadatos)."""
        activity, self._activity = self._activity, {"tools": [], "denied": 0, "images": []}
        return activity


class GeminiLLM(BaseAgentLLM):
    """Cliente para la API de Google GenAI / Gemini."""

    def __init__(self, api_key: str, model: str = "gemini-3.8-flash", reasoning_level: str | None = None) -> None:
        self._api_key = api_key
        self._model = model
        self._reasoning_level = normalize_reasoning_level(reasoning_level)
        self._thinking_unsupported = False
        try:
            from google import genai
            from google.genai import types
            self._client = genai.Client(api_key=api_key)
            self._config = types.GenerateContentConfig(
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True)
            )
        except ImportError as imp_err:
            raise ImportError(
                "El paquete 'google-genai' no está instalado. Ejecuta 'pip install google-genai'."
            ) from imp_err

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_name(self) -> str:
        return self._model

    def _build_thinking_config(self, types: Any) -> Any | None:
        """Traduce `reasoning_level` a `google.genai.types.ThinkingConfig` con degradación silenciosa en modelos sin thinking."""
        level = getattr(self, "_reasoning_level", None)
        if not level or getattr(self, "_thinking_unsupported", False):
            return None
        low = self._model.lower()
        if any(low.startswith(prefix) for prefix in ("gemma", "gemini-1.", "gemini-2.0")):
            return None
        thinking_cfg_cls = getattr(types, "ThinkingConfig", None)
        if thinking_cfg_cls is None:
            return None
        if low.startswith("gemini-2.5"):
            return thinking_cfg_cls(thinking_budget=_GEMINI_THINKING_BUDGETS[level])
        thinking_level_enum = getattr(types, "ThinkingLevel", None)
        level_name = _GEMINI_THINKING_LEVELS[level]
        if thinking_level_enum is not None and hasattr(thinking_level_enum, level_name):
            return thinking_cfg_cls(thinking_level=getattr(thinking_level_enum, level_name))
        return thinking_cfg_cls(thinking_budget=_GEMINI_THINKING_BUDGETS[level])

    def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
        from google.genai import types

        is_antigravity = "antigravity" in self._model.lower()
        if is_antigravity:
            # La API de interacciones recibe texto plano
            parts_txt: list[str] = []
            if system_prompt:
                parts_txt.append(f"[SYSTEM]: {system_prompt}")
            for m in messages:
                parts_txt.append(f"[{m.get('role', 'user').upper()}]: {m.get('content', '')}")
            parts_txt.append("[ASSISTANT]:\n")
            res = self._client.interactions.create(
                model="antigravity-preview-09-2026",
                input="\n\n".join(parts_txt),
            )
            return (res.output_text or "").strip()

        # Turnos con su rol real y el prompt de sistema como system_instruction: con una transcripción plana
        # («[USER]: ... [ASSISTANT]:») el modelo tiende a continuarla e inventar los turnos siguientes.
        contents: list[Any] = []
        last_role = None
        for m in messages:
            text = str(m.get("content", ""))
            images = vision.valid_images(m.get("images")) if m.get("role") != "assistant" else []
            if not text.strip() and not images:
                continue
            role = "model" if m.get("role") == "assistant" else "user"
            # imágenes como partes `inline_data` (bytes + tipo) antes del texto
            new_parts = [types.Part.from_bytes(data=base64.b64decode(im["data"]), mime_type=im["mime"]) for im in images]
            if text.strip():
                new_parts.append(types.Part(text=text))
            if role == last_role:
                prev = contents[-1].parts
                if not images and prev and getattr(prev[-1], "text", None) is not None:
                    prev[-1] = types.Part(text=prev[-1].text + "\n\n" + text)    # solo texto: se unen, como siempre
                else:
                    prev.extend(new_parts)
            else:
                contents.append(types.Content(role=role, parts=new_parts))
            last_role = role
        if not contents or contents[0].role != "user":
            contents.insert(0, types.Content(role="user", parts=[types.Part(text="Comienza.")]))

        timeout_ms = int(float(os.getenv("PRAXEON_LLM_TIMEOUT", "180")) * 1000)
        thinking_cfg = self._build_thinking_config(types)
        config_kwargs: dict[str, Any] = {
            "system_instruction": system_prompt or None,
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
            "http_options": types.HttpOptions(timeout=timeout_ms),
        }
        if thinking_cfg is not None:
            config_kwargs["thinking_config"] = thinking_cfg
        config = types.GenerateContentConfig(**config_kwargs)
        try:
            res = self._client.models.generate_content(model=self._model, contents=contents, config=config)
        except Exception as exc:  # noqa: BLE001 - degradación silenciosa si el modelo/API rechaza thinking_config
            err_low = str(exc).lower()
            if thinking_cfg is not None and any(tok in err_low for tok in ("thinking", "budget", "not supported", "invalid")):
                logging.getLogger(__name__).info(
                    "[gemini] El modelo '%s' no admite thinking_config (%s); degradando en silencio al valor por defecto.",
                    self._model, self._reasoning_level,
                )
                self._thinking_unsupported = True
                config_kwargs.pop("thinking_config", None)
                res = self._client.models.generate_content(
                    model=self._model, contents=contents, config=types.GenerateContentConfig(**config_kwargs),
                )
            else:
                raise
        text = (res.text or "").strip()
        if not text and thinking_cfg is not None:
            # Gemini 3 con thinking_level bajo/minimal puede devolver ocasionalmente respuesta vacía (MALFORMED_RESPONSE):
            # reintentamos una vez sin thinking_config para no devolver texto vacío al bucle del agente.
            cand0 = (getattr(res, "candidates", None) or [None])[0]
            logging.getLogger(__name__).warning(
                "[gemini] Respuesta vacía con reasoning_level=%s (finish_reason=%s); reintentando con configuración por defecto.",
                self._reasoning_level, getattr(cand0, "finish_reason", None),
            )
            config_kwargs.pop("thinking_config", None)
            res = self._client.models.generate_content(
                model=self._model, contents=contents, config=types.GenerateContentConfig(**config_kwargs),
            )
            text = (res.text or "").strip()
        meta = getattr(res, "usage_metadata", None)
        if meta is not None:
            prompt_tok = int(getattr(meta, "prompt_token_count", 0) or 0)
            candidates_tok = int(getattr(meta, "candidates_token_count", 0) or 0)
            thoughts_tok = int(getattr(meta, "thoughts_token_count", 0) or 0)
            cached_tok = int(getattr(meta, "cached_content_token_count", 0) or 0)
            total_tok = int(getattr(meta, "total_token_count", 0) or 0)
            # En Google GenAI `candidates_token_count` excluye `thoughts_token_count`, pero ambos facturan a tarifa de salida
            # (`total_token_count = prompt + candidates + thoughts`). Normalizamos output_tokens al total de salida facturable.
            if thoughts_tok > 0 and not (total_tok > 0 and total_tok == prompt_tok + candidates_tok):
                output_tok = candidates_tok + thoughts_tok
            else:
                output_tok = candidates_tok
            self._record_usage(prompt_tok, output_tok, cached_tok, thoughts_tok)
        return text


class SimulatedAgentLLM(BaseAgentLLM):
    """Simulador determinista de agente para demostraciones offline y tests sin llamadas a API."""

    def __init__(self, model_name: str = "agent-simulator", reasoning_level: str | None = None) -> None:
        self._model_name = model_name
        self._reasoning_level = normalize_reasoning_level(reasoning_level)
        self._step_counter = 0

    @property
    def provider_name(self) -> str:
        return "simulator"

    @property
    def model_name(self) -> str:
        return self._model_name

    def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
        self._step_counter += 1

        if self._step_counter == 1:
            return (
                "Thought: Primero exploraré el directorio del proyecto para entender su estructura.\n"
                'Action: run_command("dir /b")'
            )
        elif self._step_counter == 2:
            return (
                "Thought: Leeré el archivo de configuración para verificar dependencias.\n"
                'Action: read_file("pyproject.toml")'
            )
        else:
            return (
                "Thought: He recopilado la información necesaria y he concluido la tarea.\n"
                'Action: finish("Tarea completada con éxito tras inspeccionar el entorno.")'
            )


def is_ollama_online(host: str = "http://127.0.0.1:11434") -> bool:
    """Comprueba de forma no bloqueante (<350ms) si el daemon de Ollama está activo."""
    hosts = [host]
    if "127.0.0.1" in host:
        hosts.append(host.replace("127.0.0.1", "localhost"))
    elif "localhost" in host:
        hosts.append(host.replace("localhost", "127.0.0.1"))

    for h in hosts:
        try:
            if http_client.get_status(f"{h.rstrip('/')}/api/tags", timeout=0.35) == 200:
                return True
        except Exception:  # noqa: BLE001, S112 - sondeo: cualquier fallo de red equivale a servidor no disponible
            continue
    return False


def get_ollama_installed_models(host: str = "http://127.0.0.1:11434") -> list[str]:
    """Obtiene la lista de nombres de modelos descargados e instalados en Ollama."""
    hosts = [host]
    if "127.0.0.1" in host:
        hosts.append(host.replace("127.0.0.1", "localhost"))
    elif "localhost" in host:
        hosts.append(host.replace("localhost", "127.0.0.1"))

    for h in hosts:
        try:
            data = http_client.get_json(f"{h.rstrip('/')}/api/tags", timeout=0.6)
            models = [m.get("name") for m in data.get("models", []) if m.get("name")]
            if models:
                return models
        except Exception:  # noqa: BLE001, S112 - sondeo: cualquier fallo de red equivale a servidor no disponible
            continue
    return []


def try_start_ollama_daemon() -> bool:
    """Intenta arrancar en segundo plano el daemon local de Ollama si está instalado pero apagado."""
    if is_ollama_online():
        return True

    ollama_exe = shutil.which("ollama")
    if not ollama_exe and sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
        if local_app.is_file():
            ollama_exe = str(local_app)

    if not ollama_exe:
        return False

    try:
        flags = 0
        if sys.platform == "win32":
            # DETACHED_PROCESS = 0x00000008, CREATE_NO_WINDOW = 0x08000000
            flags = 0x00000008 | 0x08000000
        subprocess.Popen(
            [ollama_exe, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        for _ in range(20):
            time.sleep(0.2)
            if is_ollama_online():
                return True
    except Exception:  # noqa: BLE001, S110 - arranque best-effort de Ollama: si no se puede lanzar, se informa que no está disponible
        pass
    return False


def create_agent_llm(
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 120.0,
    max_tokens: int = 1024,
    agy_tools: tuple[str, ...] | list[str] | None = None,
    workspace_root: str | None = None,
    reasoning_level: str | None = None,
) -> BaseAgentLLM:
    """Fábrica universal para inicializar el cliente LLM del Agente Autónomo.

    Args:
        provider: 'auto', 'groq', 'ollama', 'openrouter', 'lmstudio', 'openai', 'gemini' o 'simulator'.
        model: Identificador del modelo (si no se indica, usa el recomendado del proveedor).
        api_key: Clave de API (o tomada automáticamente de variables de entorno).
        base_url: URL base personalizada para endpoints OpenAI-compatible.
        timeout: Timeout de conexión y generación en segundos.
        agy_tools: Grupos de herramientas de agy que el usuario activó (solo con el proveedor agy; ver ``praxeon.agy_tools``).
        reasoning_level: Nivel de razonamiento interno ('off', 'low', 'medium', 'high'; None = valor por defecto del modelo).

    Returns:
        Instancia de BaseAgentLLM lista para generar respuestas.
    """
    norm_reasoning = normalize_reasoning_level(reasoning_level)
    prov_key = (provider or "auto").lower().strip()

    # Detección automática inteligente cuando provider es 'auto'
    if prov_key == "auto":
        groq_key = api_key or os.getenv("GROQ_API_KEY")
        openrouter_key = api_key or os.getenv("OPENROUTER_API_KEY")
        openai_key = api_key or os.getenv("OPENAI_API_KEY")
        gemini_key = api_key or os.getenv("GEMINI_API_KEY")

        # 1. Si hay clave de Groq configurada, usar Groq (máxima velocidad y cuota gratis generosa)
        if groq_key and groq_key.strip():
            prov_key = "groq"
        # 2. Si Ollama está corriendo en localhost o 127.0.0.1, usar Ollama
        elif is_ollama_online():
            prov_key = "ollama"
        # 3. Si hay clave de OpenRouter, usar OpenRouter
        elif openrouter_key and openrouter_key.strip():
            prov_key = "openrouter"
        # 4. Si hay clave de Gemini, usar Gemini
        elif gemini_key and gemini_key.strip():
            prov_key = "gemini"
        # 5. Si hay clave de OpenAI, usar OpenAI
        elif openai_key and openai_key.strip():
            prov_key = "openai"
        # 6. Fallback a simulador offline si no hay claves ni servicios locales
        else:
            return SimulatedAgentLLM(model_name="simulated-agent-v04", reasoning_level=norm_reasoning)

    # Proveedor: Groq Cloud
    if prov_key == "groq":
        preset = PROVIDER_PRESETS["groq"]
        is_custom = _is_custom_endpoint("groq", base_url)
        if is_custom:
            if not api_key:
                raise ValueError(
                    "Para endpoints personalizados de Groq (base_url), la clave de API debe ser suministrada "
                    "explícitamente y no puede heredarse de las variables de entorno del servidor (Finding 5)."
                )
            key = api_key
        else:
            key = api_key or os.getenv("GROQ_API_KEY")
        if not key or not key.strip():
            raise ValueError(
                "Para usar Groq debes configurar la variable GROQ_API_KEY en tu archivo .env "
                "o pasarla con --api-key. Consigue una clave gratuita en: https://console.groq.com/keys"
            )
        target_model = model or preset["default_model"]
        return OpenAICompatibleLLM(
            base_url=base_url or preset["base_url"],
            model=target_model,
            api_key=key,
            provider_name="groq",
            timeout=timeout,
            max_tokens=max_tokens,
            reasoning_level=norm_reasoning,
        )

    # Proveedor: Ollama Local
    elif prov_key == "ollama":
        preset = PROVIDER_PRESETS["ollama"]
        # 1. Si no responde, intentar arrancar el daemon local automáticamente
        if not is_ollama_online():
            try_start_ollama_daemon()

        target_url = base_url or os.getenv("OLLAMA_HOST") or preset["base_url"]
        target_model = model
        if not target_model:
            # 2. Si no se especificó modelo concreto, detectar qué modelos tiene ya descargados
            installed = get_ollama_installed_models(target_url.replace("/v1", ""))
            if installed:
                # Priorizar modelos de coding (ej. qwen2.5-coder) si están presentes
                coder_candidates = [m for m in installed if "coder" in m.lower()]
                target_model = coder_candidates[0] if coder_candidates else installed[0]
            else:
                target_model = preset["default_model"]

        return OllamaLLM(
            base_url=target_url,
            model=target_model,
            api_key=api_key or "ollama",
            provider_name="ollama",
            timeout=timeout,
            max_tokens=max_tokens,
            reasoning_level=norm_reasoning,
        )

    # Proveedor: OpenRouter
    elif prov_key == "openrouter":
        preset = PROVIDER_PRESETS["openrouter"]
        is_custom = _is_custom_endpoint("openrouter", base_url)
        if is_custom:
            if not api_key:
                raise ValueError(
                    "Para endpoints personalizados de OpenRouter (base_url), la clave de API debe ser suministrada "
                    "explícitamente y no puede heredarse de las variables de entorno del servidor (Finding 5)."
                )
            key = api_key
        else:
            key = api_key or os.getenv("OPENROUTER_API_KEY")
        if not key or not key.strip():
            raise ValueError(
                "Para usar OpenRouter debes configurar la variable OPENROUTER_API_KEY en tu archivo .env. "
                "Consigue una clave en: https://openrouter.ai/keys"
            )
        target_model = model or preset["default_model"]
        return OpenAICompatibleLLM(
            base_url=base_url or preset["base_url"],
            model=target_model,
            api_key=key,
            provider_name="openrouter",
            timeout=timeout,
            max_tokens=max_tokens,
            reasoning_level=norm_reasoning,
        )

    # Proveedor: LM Studio Local
    elif prov_key == "lmstudio":
        preset = PROVIDER_PRESETS["lmstudio"]
        target_url = base_url or preset["base_url"]
        target_model = model or preset["default_model"]
        return OpenAICompatibleLLM(
            base_url=target_url,
            model=target_model,
            api_key="lm-studio",
            provider_name="lmstudio",
            timeout=timeout,
            max_tokens=max_tokens,
            reasoning_level=norm_reasoning,
        )

    # Proveedor: OpenAI Oficial o Endpoint Genérico
    elif prov_key in ("openai", "custom", "openai_compatible"):
        preset = PROVIDER_PRESETS["openai"]
        is_custom = _is_custom_endpoint("openai", base_url) if prov_key == "openai" else True
        if is_custom and base_url:
            # Finding 5: Endpoint personalizado no debe heredar OPENAI_API_KEY ambiental
            key = api_key
        else:
            key = api_key or os.getenv("OPENAI_API_KEY")
        target_url = base_url or preset["base_url"]
        target_model = model or preset["default_model"]
        return OpenAICompatibleLLM(
            base_url=target_url,
            model=target_model,
            api_key=key,
            provider_name=prov_key,
            timeout=timeout,
            max_tokens=max_tokens,
            reasoning_level=norm_reasoning,
        )

    # Proveedor: Google Gemini
    elif prov_key == "gemini":
        key = api_key or os.getenv("GEMINI_API_KEY")
        if not key or not key.strip():
            raise ValueError(
                "Para usar Gemini debes configurar GEMINI_API_KEY en tu .env o usar otro proveedor como "
                "'--provider groq' o '--provider ollama'."
            )
        target_model = model or PROVIDER_PRESETS["gemini"]["default_model"]
        return GeminiLLM(api_key=key, model=target_model, reasoning_level=norm_reasoning)

    # Proveedor: Anthropic Claude (API de pago por tokens; nunca se elige en modo auto para no generar gasto sin avisar)
    elif prov_key == "anthropic":
        preset = PROVIDER_PRESETS["anthropic"]
        if _is_custom_endpoint("anthropic", base_url):
            if not api_key:
                raise ValueError(
                    "Para un endpoint personalizado de Anthropic (base_url) la clave de API debe darse explícitamente; "
                    "no se hereda de las variables de entorno del servidor."
                )
            key = api_key
        else:
            key = api_key or os.getenv("ANTHROPIC_API_KEY")
        if not key or not key.strip():
            raise ValueError(
                "Para usar Anthropic configura ANTHROPIC_API_KEY (consola de desarrolladores de Anthropic) o indica la clave "
                "en los ajustes del chat. La API se factura por tokens, aparte de la suscripción de claude.ai."
            )
        return AnthropicLLM(
            api_key=key.strip(),
            model=model or preset["default_model"],
            base_url=base_url or preset["base_url"],
            timeout=timeout,
            max_tokens=max(max_tokens, 8192),  # escribir archivos necesita más de los 1024 por defecto
            reasoning_level=norm_reasoning,
        )

    # Proveedor: CLI de Claude (suscripción; nunca se elige en modo auto)
    elif prov_key in ("claude_cli", "claude-cli"):
        return ClaudeCLILLM(
            model=model or PROVIDER_PRESETS["claude_cli"]["default_model"],
            timeout=max(timeout, 300.0),
            reasoning_level=norm_reasoning,
        )

    # Proveedor: CLI de Antigravity (agy), solo como LLM y con sus herramientas bloqueadas (nunca se elige en modo auto)
    elif prov_key in ("agy", "antigravity"):
        return AgyCLILLM(
            model=model or PROVIDER_PRESETS["agy"]["default_model"],
            timeout=max(timeout, 300.0),
            tools=agy_tools,
            workspace_root=workspace_root,
            reasoning_level=norm_reasoning,
        )

    elif prov_key in ("simulator", "simulated"):
        return SimulatedAgentLLM(model_name=model or "simulated-agent-v04", reasoning_level=norm_reasoning)

    else:
        # Si pasan un proveedor desconocido pero con base_url, asumimos OpenAI-compatible
        if base_url:
            return OpenAICompatibleLLM(
                base_url=base_url,
                model=model or "custom-model",
                api_key=api_key,
                provider_name=prov_key,
                timeout=timeout,
            )
        raise ValueError(
            f"Proveedor de LLM desconocido: '{provider}'. Opciones válidas: "
            f"auto, groq, ollama, openrouter, lmstudio, openai, anthropic, claude_cli, agy, gemini, simulator."
        )
