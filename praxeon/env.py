"""Lectura de variables de entorno con el prefijo PRAXEON_ y compatibilidad con el prefijo histórico JEV_ (auditoría A-08).

Módulo sin dependencias ni efectos al importarse, para poder usarlo desde cualquier capa.

También recuerda QUÉ NOMBRES de variables ha declarado el `.env` de PRAXEON (nunca sus valores): la terminal integrada los
retira del entorno de las shells del usuario para que las claves del `.env` no lleguen a ellas (RQ-013, D4).
"""

from __future__ import annotations

import os
import warnings
from collections.abc import Iterable

_DOTENV_KEYS: set[str] = set()


def env_setting(name: str, default: str) -> str:
    """Lee `PRAXEON_<name>`; acepta el nombre histórico `JEV_<name>` con un aviso de obsolescencia (se retira en v2.0.0)."""
    value = os.environ.get(f"PRAXEON_{name}")
    if value is not None:
        return value
    legacy = os.environ.get(f"JEV_{name}")
    if legacy is not None:
        warnings.warn(
            f"La variable de entorno JEV_{name} está en desuso; use PRAXEON_{name} (se retira en v2.0.0).",
            DeprecationWarning,
            stacklevel=2,
        )
        return legacy
    return default


def dotenv_disabled() -> bool:
    """True si `PRAXEON_NO_DOTENV` pide no cargar ningún `.env` (lo activa la suite de tests)."""
    return os.environ.get("PRAXEON_NO_DOTENV", "").strip().lower() in ("1", "true", "yes")


def record_dotenv_keys(names: Iterable[str]) -> None:
    """Anota (en mayúsculas) los nombres de variables que un `.env` de PRAXEON ha declarado en este proceso."""
    _DOTENV_KEYS.update(name.upper() for name in names if name)


def load_dotenv_tracked(dotenv_path: str | os.PathLike[str] | None = None) -> bool:
    """`dotenv.load_dotenv` que además anota los NOMBRES que declara el archivo (sus valores no se guardan en ningún sitio).

    Sin `dotenv_path` busca el `.env` como `load_dotenv()`: sube por las carpetas desde la de este paquete. Devuelve `False`
    si no hay archivo. Lanza `ImportError` si `python-dotenv` no está instalado (quien lo llama ya lo trata como opcional).
    Igual que `load_dotenv()`, llama SIEMPRE a `load_dotenv` (aunque no haya archivo): quien lo sustituya en una prueba lo ve.
    """
    from dotenv import dotenv_values, find_dotenv, load_dotenv

    path = str(dotenv_path) if dotenv_path else find_dotenv()
    if path:
        try:
            record_dotenv_keys(dotenv_values(path).keys())
        except OSError:
            pass                      # ilegible: `load_dotenv` tampoco lo cargará
    return bool(load_dotenv(path or None))


def dotenv_loaded_keys() -> frozenset[str]:
    """Nombres (en mayúsculas) que el `.env` de PRAXEON ha cargado o cargaría: lo anotado más los del `.env` por defecto.

    Cubre también el caso en que un lanzador (`run_praxeon.py`) cargó el `.env` en un proceso padre y este proceso lo recibió
    ya en el entorno, sin haber pasado por `load_dotenv_tracked`. Con `PRAXEON_NO_DOTENV` solo devuelve lo anotado.
    """
    names = set(_DOTENV_KEYS)
    if not dotenv_disabled():
        try:
            from dotenv import dotenv_values, find_dotenv

            path = find_dotenv()
            if path:
                names.update(name.upper() for name in dotenv_values(path))
        except (ImportError, OSError):
            pass
    return frozenset(names)
