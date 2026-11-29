"""Relay WebSocket autoalojado sin estado de PRAXEON (`praxeon-relay/1`, AR-07 · AR-08 · RM-003).

El relay está fuera de la frontera de confianza: solo autentica el registro de hosts,
valida los identificadores opacos de enrutamiento y reenvía ciegamente sobres cifrados E2E
en memoria sin persistencia en disco.
"""

from praxeon.relay.app import create_relay_app
from praxeon.relay.hub import RelayConfig, RelayHub
from praxeon.relay.protocol import PROTOCOL_NAME, PROTOCOL_VERSION

__all__ = [
    "PROTOCOL_NAME",
    "PROTOCOL_VERSION",
    "RelayConfig",
    "RelayHub",
    "create_relay_app",
]
