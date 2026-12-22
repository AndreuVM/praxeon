"""Entorno de las shells de la terminal integrada (praxeon/runtime/terminal/environment.py, D4 del plan RQ-013).

La terminal es una herramienta del OPERADOR: equivale a abrir una terminal del sistema, así que su entorno es el del usuario
(PATH, JAVA_HOME, conda, VIRTUAL_ENV…). Una lista blanca como la de `child_environment()` rompería sus herramientas habituales.
A cambio se retira todo lo que PRAXEON necesita para sí y no debe llegar a una shell (ni a una captura de pantalla):

- las variables `PRAXEON_*` y `JEV_*` (claves de la API, token por arranque, secretos de recibos y de acceso remoto…),
- las que declaró el `.env` de PRAXEON (solo los nombres; los valores no se leen aquí),
- las claves de los proveedores de modelos que PRAXEON conoce.

Quien necesite alguna de ellas en su terminal puede definirla en el perfil de su shell (`~/.bashrc`, `$PROFILE`…).
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping

from praxeon.env import dotenv_loaded_keys

# Prefijos propios de PRAXEON (el segundo es el histórico, aún aceptado)
PRAXEON_PREFIXES = ("PRAXEON_", "JEV_")

# Credenciales de los proveedores de modelos y servicios que PRAXEON lee del entorno
PROVIDER_SECRET_ENV = frozenset({
    "TYPESAFE_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OLLAMA_API_KEY", "LM_STUDIO_API_KEY", "KEV_API_KEY",
    "LAYA_AUTH_TOKEN", "BRAVE_API_KEY",
})

# Variables de tamaño que la shell que lanzó PRAXEON pudo dejar: la terminal recibe el tamaño real del pseudoterminal
STALE_SIZE_ENV = frozenset({"LINES", "COLUMNS"})

# Lo que el visor (xterm.js) entiende y que las herramientas usan para decidir los colores
TERMINAL_ENV = {"TERM": "xterm-256color", "COLORTERM": "truecolor", "TERM_PROGRAM": "praxeon"}


def blocked_names(dotenv_keys: Iterable[str] | None = None) -> frozenset[str]:
    """Nombres exactos (en mayúsculas) que se retiran además de los prefijos `PRAXEON_`/`JEV_`."""
    dotenv = dotenv_loaded_keys() if dotenv_keys is None else frozenset(name.upper() for name in dotenv_keys)
    return PROVIDER_SECRET_ENV | dotenv | STALE_SIZE_ENV


def is_blocked(name: str, blocked: frozenset[str]) -> bool:
    """True si esta variable del entorno de PRAXEON no debe llegar a la shell del usuario."""
    upper = name.upper()
    return upper.startswith(PRAXEON_PREFIXES) or upper in blocked


def terminal_environment(
    source: Mapping[str, str] | None = None,
    *,
    dotenv_keys: Iterable[str] | None = None,
) -> dict[str, str]:
    """Entorno de una terminal nueva: el del proceso sin los secretos de PRAXEON, más `TERM`, `COLORTERM` y `TERM_PROGRAM`.

    `source` es el entorno de partida (por defecto, el del proceso). `dotenv_keys` fija los nombres que declaró el `.env`
    (por defecto se leen de `praxeon.env.dotenv_loaded_keys()`); las pruebas lo pasan para no depender del `.env` real.
    """
    env = os.environ if source is None else source
    blocked = blocked_names(dotenv_keys)
    clean = {name: value for name, value in env.items() if not is_blocked(name, blocked)}
    # `TERM` y compañía se fijan siempre: el que hubiera (p. ej. el de la consola que lanzó PRAXEON) no describe a xterm.js
    for name in list(clean):
        if name.upper() in TERMINAL_ENV:
            del clean[name]
    clean.update(TERMINAL_ENV)
    return clean
