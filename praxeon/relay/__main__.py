"""Punto de entrada CLI del servidor relay autoalojado (`praxeon-relay` / `python -m praxeon.relay`)."""

from __future__ import annotations

import argparse
import os
import uvicorn


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Servidor relay ciego autoalojado de PRAXEON (praxeon-relay/1)")
    parser.add_argument(
        "--host",
        default=os.environ.get("PRAXEON_RELAY_HOST", "127.0.0.1"),
        help="Interfaz de escucha (por defecto 127.0.0.1; en Docker se fija PRAXEON_RELAY_HOST=0.0.0.0)",
    )
    parser.add_argument("--port", type=int, default=int(os.environ.get("PRAXEON_RELAY_PORT", "8765")), help="Puerto HTTP/WS")
    parser.add_argument("--log-level", default=os.environ.get("PRAXEON_RELAY_LOG_LEVEL", "info"), help="Nivel de logs")
    args = parser.parse_args(argv)
    uvicorn.run(
        "praxeon.relay.app:get_default_relay_app",
        factory=True,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        ws_max_size=2 * 1024 * 1024,
    )


if __name__ == "__main__":
    main()
