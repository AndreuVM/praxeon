"""Auditoría de la terminal integrada SIN contenido (praxeon/runtime/terminal/audit.py, D8 del plan RQ-013).

Se registra que una terminal se abrió y se cerró (shell, carpeta relativa, pid, código de salida, duración). JAMÁS lo que el
usuario escribió ni lo que la shell mostró: pueden ser contraseñas o claves. Para que ningún campo se cuele por descuido,
`record` descarta todo lo que no esté en la lista de campos permitidos.

El registro es independiente del bus de eventos de las misiones: ningún agente lo recibe (D1).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections import deque
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("praxeon.runtime.terminal.audit")

EVENT_OPENED = "terminal.opened"
EVENT_CLOSED = "terminal.closed"

# Lo único que puede constar en una entrada: metadatos de la sesión, nunca lo escrito ni la salida
ALLOWED_FIELDS = frozenset({
    "terminal_id", "shell", "workspace", "cwd", "pid", "exit_code", "duration_seconds", "reason",
})

_MAX_IN_MEMORY = 200


class TerminalAuditLog:
    """Registro append-only JSONL (`<caché>/terminal_audit.jsonl`) de aperturas y cierres de terminales."""

    def __init__(self, log_path: str | None = None, max_in_memory: int = _MAX_IN_MEMORY) -> None:
        self.log_path = log_path
        self._lock = threading.Lock()
        self._recent: deque[dict[str, Any]] = deque(maxlen=max_in_memory)

    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        """Anota un evento. Los campos que no estén en `ALLOWED_FIELDS` se descartan."""
        entry: dict[str, Any] = {"ts": datetime.now(UTC).isoformat(), "event": event}
        entry.update({name: value for name, value in fields.items() if name in ALLOWED_FIELDS})
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._recent.append(entry)
            if self.log_path:
                try:
                    parent = os.path.dirname(os.path.abspath(self.log_path))
                    os.makedirs(parent, exist_ok=True)
                    with open(self.log_path, "a", encoding="utf-8") as handle:
                        handle.write(line + "\n")
                except OSError as exc:
                    logger.warning("No se pudo escribir en el registro de la terminal %s: %s", self.log_path, exc)
        logger.info("%s %s", event, line)
        return entry

    def read_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """Las últimas `limit` entradas de esta ejecución, la más reciente primero."""
        capped = max(1, min(int(limit), _MAX_IN_MEMORY))
        with self._lock:
            return list(reversed(list(self._recent)[-capped:]))
