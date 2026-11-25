"""Catálogo de herramientas de agy que el usuario puede activar a mano (FE-015, FE-016; notas N-020 y N-021).

``agy`` se usa por defecto como generador de texto con todas sus herramientas bloqueadas por ``praxeon/agy_hook.py``
(``agent_llm.AgyCLILLM``). Aquí se define QUÉ puede desbloquear el usuario, por grupos y con su nivel de riesgo:

- ``medio`` y ``alto``: exigen marcar la casilla del grupo y su confirmación explícita en la configuración.
- ``critico`` (escritura de archivos, comandos, tareas programadas, workflows de Python y servidores MCP): exigen
  **doble confirmación** como Full Access — una en la configuración y otra de nuevo al iniciar la misión — y el
  servidor rechaza la petición si falta cualquiera de las dos.

Lo activado lo ejecuta ``agy`` por su cuenta, **sin pasar por la política, el supervisor ni el sandbox de PRAXEON**.
El hook aplica todo el blindaje determinista posible (confinamiento real al workspace resolviendo enlaces simbólicos y
``..``, bloqueo de ``.git``/``.env``/claves/``.agents``, clasificador sintáctico de comandos ``shell_syntax``, rechazo
de argumentos desconocidos y topes por turno y por misión). Lo que técnicamente no admite comprobación estática de
destinos lleva ``unblinded=True`` y el aviso explícito «sin comprobación de rutas/destinos».

En modo ``-p`` la sesión principal de ``agy`` declara 17 herramientas: 16 se cubren en este catálogo (más
``generate_image`` del subagente de imágenes) y ``ask_question`` permanece bloqueada porque es un diálogo interactivo
de consola (TUI) sin canal de respuesta en ``stream-json``.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from praxeon import vision

RISK_LEVELS = ("bajo", "medio", "alto", "critico")

UNSUPPORTED_TOOLS: dict[str, str] = {
    "ask_question": (
        "Diálogo interactivo de consola (TUI): en modo no interactivo (-p / stream-json) no tiene canal de respuesta "
        "y bloquearía el turno; agy pregunta en texto plano a través del chat de PRAXEON."
    ),
    "browser_*": "El navegador integrado de agy no está declarado ni disponible en modo -p (comprobado con el agy real, nota N-021).",
}

UNBLINDED_LIMITS: list[str] = [
    "run_workflow ejecuta código Python arbitrario en su propio proceso python3: se confinan ScriptPath y Cwd al workspace, pero no las operaciones de archivos o red dentro del código Python.",
    "call_mcp_tool / list_resources / read_resource invocan servidores MCP del usuario (incluido MarQ y sus tokens) fuera del workspace: no hay comprobación de rutas/destinos dentro del servidor MCP.",
    "schedule programa temporizadores/cron dentro de la sesión de agy (IsDaemon se bloquea): el texto programado dispara turnos nuevos sin comprobación previa de rutas/destinos.",
    "messages (send_message externo) permite enviar mensajes a otros conversationId de agy del mismo perfil sin poder verificar a qué proyecto pertenecen.",
    "commands filtra CommandLine con el clasificador sintáctico de PRAXEON (bloqueando HIGH/CRITICAL), pero no inspecciona el interior de scripts ejecutados indirectamente (p. ej. python script.py o npm test).",
]


@dataclass(frozen=True)
class ToolGroup:
    id: str
    title: str
    risk: str
    summary: str
    warning: str
    tools: tuple[str, ...] = ()                   # herramientas que el hook deja pasar
    subagents: tuple[str, ...] = ()               # tipos de subagente que se pueden invocar
    caps: tuple[tuple[str, int], ...] = ()         # tope de llamadas por turno de cada herramienta
    mission_caps: tuple[tuple[str, int], ...] = () # tope de llamadas por misión de cada herramienta
    permissions: tuple[str, ...] = ()              # categorías de permisos de agy en --settings (read_file, write_file, command, mcp)
    needs_images: bool = False                    # necesita Pillow para recoger y limpiar lo generado
    needs_workspace: bool = False                 # necesita el workspace de la misión como cwd de agy
    needs_mcp: bool = False                       # necesita copiar mcp_config.json del usuario si el perfil de agy está aislado
    external_messages: bool = False               # permite send_message hacia conversaciones ajenas a esta sesión
    unblinded: bool = False                       # contiene efectos sin comprobación estática de rutas/destinos

    @property
    def requires_double_confirmation(self) -> bool:
        return self.risk == "critico"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "risk": self.risk,
            "summary": self.summary,
            "warning": self.warning,
            "tools": list(self.tools) + [f"invoke_subagent:{s}" for s in self.subagents],
            "caps": dict(self.caps),
            "mission_caps": dict(self.mission_caps),
            "needs_images": self.needs_images,
            "needs_workspace": self.needs_workspace,
            "unblinded": self.unblinded,
            "requires_double_confirmation": self.requires_double_confirmation,
        }


GROUPS: dict[str, ToolGroup] = {
    g.id: g
    for g in (
        ToolGroup(
            id="images",
            title="Generación de imágenes",
            risk="medio",
            summary="Permite que agy genere imágenes con su subagente «image-generator». Las imágenes se recogen, se limpian de metadatos y se muestran en el chat.",
            warning=(
                "agy ejecuta esto por su cuenta, sin pasar por la política, el supervisor ni el sandbox de PRAXEON. Cada imagen gasta cuota de tu cuenta de "
                "Google y el texto que escribas en la misión sale hacia el servicio de imágenes. El subagente usa send_message restringido a esta sesión. "
                "Máximo 4 imágenes por turno (12 por misión)."
            ),
            tools=("generate_image", "send_message"),
            subagents=("image-generator",),
            caps=(("generate_image", 4), ("invoke_subagent", 2), ("send_message", 12)),
            mission_caps=(("generate_image", 12), ("invoke_subagent", 6), ("send_message", 36)),
            needs_images=True,
        ),
        ToolGroup(
            id="web_search",
            title="Búsqueda web",
            risk="medio",
            summary="Permite que agy busque en la web con su herramienta «search_web».",
            warning=(
                "agy ejecuta esto por su cuenta, sin pasar por la política, el supervisor ni el sandbox de PRAXEON. Cada consulta sale hacia el buscador de "
                "Google y puede contener texto de tu misión; lo que devuelve son datos externos no fiables. Máximo 8 búsquedas por turno (30 por misión)."
            ),
            tools=("search_web",),
            caps=(("search_web", 8),),
            mission_caps=(("search_web", 30),),
        ),
        ToolGroup(
            id="file_read",
            title="Lectura de archivos del workspace",
            risk="medio",
            summary="Permite que agy lea directamente archivos del workspace con «read_file» (bloqueando fuera del workspace, enlaces externos y .git/.env/claves).",
            warning=(
                "agy ejecuta esto por su cuenta, sin pasar por la política, el supervisor ni el sandbox de PRAXEON. El hook confina las rutas al workspace "
                "resolviendo enlaces simbólicos y «..» y bloquea .git, .env y claves, pero el contenido leído viaja directamente a tu sesión de agy."
            ),
            tools=("read_file",),
            caps=(("read_file", 30),),
            mission_caps=(("read_file", 120),),
            permissions=("read_file",),
            needs_workspace=True,
        ),
        ToolGroup(
            id="subagents",
            title="Subagentes propios (research y self)",
            risk="alto",
            summary="Permite definir y lanzar subagentes propios de agy («define_subagent», «invoke_subagent» con research/self y «manage_subagents») sobre el workspace heredado.",
            warning=(
                "agy ejecuta esto por su cuenta, sin pasar por la política, el supervisor ni el sandbox de PRAXEON. Los subagentes heredan el hook de PRAXEON "
                "y solo pueden usar el workspace heredado y las demás herramientas ya activadas, pero multiplican el consumo de cuota y llamadas internas."
            ),
            tools=("define_subagent", "manage_subagents", "send_message", "read_file"),
            subagents=("research", "self"),
            caps=(("invoke_subagent", 4), ("define_subagent", 3), ("manage_subagents", 8), ("send_message", 16), ("read_file", 30)),
            mission_caps=(("invoke_subagent", 12), ("define_subagent", 6), ("manage_subagents", 24), ("send_message", 48), ("read_file", 120)),
            permissions=("read_file",),
            needs_workspace=True,
        ),
        ToolGroup(
            id="swarm",
            title="Enjambre de agentes (swarm)",
            risk="alto",
            summary="Permite que agy coordine varios trabajadores en paralelo con «swarm» sobre el workspace heredado (máximo 4 agentes por llamada).",
            warning=(
                "agy ejecuta esto por su cuenta, sin pasar por la política, el supervisor ni el sandbox de PRAXEON. El hook impide clonar otros directorios "
                "(exige workspace=inherit) y acota el número de agentes, pero cada trabajador consume mucha cuota en paralelo."
            ),
            tools=("swarm", "send_message"),
            caps=(("swarm", 6), ("send_message", 20)),
            mission_caps=(("swarm", 18), ("send_message", 60)),
            needs_workspace=True,
        ),
        ToolGroup(
            id="messages",
            title="Mensajes entre conversaciones",
            risk="alto",
            summary="Permite que «send_message» envíe mensajes a otras conversaciones de agy fuera de esta misión.",
            warning=(
                "Aviso: sin comprobación de rutas/destinos. agy ejecuta esto por su cuenta, sin pasar por la política, el supervisor ni el sandbox de PRAXEON. "
                "Permite enviar mensajes a cualquier conversationId del perfil activo de agy (no solo a los subagentes de esta sesión)."
            ),
            tools=("send_message",),
            caps=(("send_message", 12),),
            mission_caps=(("send_message", 36),),
            external_messages=True,
            unblinded=True,
        ),
        ToolGroup(
            id="file_write",
            title="Edición y escritura de archivos",
            risk="critico",
            summary="Permite que agy cree y modifique archivos del workspace con «write_file» y «edit_file» (requiere doble confirmación).",
            warning=(
                "RIESGO CRÍTICO: agy ejecuta esto por su cuenta, sin pasar por la política, el supervisor ni el sandbox de PRAXEON, modificando archivos en disco "
                "sin checkpoints ni recibos de PRAXEON. El hook confina toda ruta al workspace (resolviendo enlaces simbólicos y «..») y bloquea .git, .env, claves y .agents."
            ),
            tools=("read_file", "write_file", "edit_file"),
            caps=(("read_file", 30), ("write_file", 12), ("edit_file", 20)),
            mission_caps=(("read_file", 120), ("write_file", 40), ("edit_file", 60)),
            permissions=("read_file", "write_file"),
            needs_workspace=True,
        ),
        ToolGroup(
            id="commands",
            title="Ejecución de comandos",
            risk="critico",
            summary="Permite que agy ejecute comandos en el workspace con «run_command» y «manage_task», filtrados por el clasificador sintáctico (requiere doble confirmación).",
            warning=(
                "RIESGO CRÍTICO (sin comprobación de rutas/destinos dentro de scripts invocados): agy ejecuta esto por su cuenta, sin pasar por la política, "
                "el supervisor ni el sandbox de PRAXEON. El hook pasa CommandLine por el clasificador sintáctico de PRAXEON y rechaza riesgo HIGH/CRITICAL, "
                "BypassSandbox e IsDaemon, pero no puede inspeccionar el interior de scripts que el comando lance."
            ),
            tools=("run_command", "manage_task"),
            caps=(("run_command", 10), ("manage_task", 15)),
            mission_caps=(("run_command", 40), ("manage_task", 60)),
            permissions=("command",),
            needs_workspace=True,
            unblinded=True,
        ),
        ToolGroup(
            id="schedule",
            title="Tareas programadas",
            risk="critico",
            summary="Permite que agy programe temporizadores o tareas cron en la sesión con «schedule» (IsDaemon bloqueado; requiere doble confirmación).",
            warning=(
                "RIESGO CRÍTICO — sin comprobación de rutas/destinos: agy ejecuta esto por su cuenta, sin pasar por la política, el supervisor ni el sandbox "
                "de PRAXEON. El hook bloquea IsDaemon=true para que no sobrevivan a la tarea, pero los avisos programados reactivan turnos automáticamente."
            ),
            tools=("schedule", "manage_task"),
            caps=(("schedule", 4), ("manage_task", 10)),
            mission_caps=(("schedule", 10), ("manage_task", 30)),
            unblinded=True,
        ),
        ToolGroup(
            id="workflows",
            title="Workflows de Python (run_workflow)",
            risk="critico",
            summary="Permite que agy ejecute scripts de orquestación en Python con «run_workflow» dentro del workspace (requiere doble confirmación).",
            warning=(
                "RIESGO CRÍTICO — sin comprobación de rutas/destinos: agy ejecuta esto por su cuenta, sin pasar por la política, el supervisor ni el sandbox "
                "de PRAXEON. El hook confina ScriptPath y Cwd al workspace, pero el código Python de Script/ScriptPath corre en su propio proceso sin filtrado interno de rutas ni red."
            ),
            tools=("run_workflow", "send_message"),
            caps=(("run_workflow", 3), ("send_message", 15)),
            mission_caps=(("run_workflow", 8), ("send_message", 45)),
            permissions=("read_file",),
            needs_workspace=True,
            unblinded=True,
        ),
        ToolGroup(
            id="mcp",
            title="Servidores MCP del usuario",
            risk="critico",
            summary="Permite que agy llame directamente a tus servidores MCP («call_mcp_tool», «list_resources», «read_resource»; requiere doble confirmación).",
            warning=(
                "RIESGO CRÍTICO — sin comprobación de rutas/destinos: agy ejecuta esto por su cuenta, sin pasar por la política, el supervisor ni el sandbox "
                "de PRAXEON. Da acceso directo a los servidores MCP de tu configuración de usuario (incluido MarQ y sus tokens/credenciales) con efectos externos."
            ),
            tools=("call_mcp_tool", "list_resources", "read_resource"),
            caps=(("call_mcp_tool", 12), ("list_resources", 8), ("read_resource", 12)),
            mission_caps=(("call_mcp_tool", 40), ("list_resources", 20), ("read_resource", 40)),
            permissions=("mcp",),
            needs_mcp=True,
            unblinded=True,
        ),
    )
}


def catalog() -> list[dict[str, Any]]:
    """Grupos activables, para la interfaz."""
    return [g.as_dict() for g in GROUPS.values()]


def critical_groups(selected: Iterable[str]) -> list[str]:
    """IDs de los grupos de riesgo crítico incluidos en ``selected`` (en el mismo orden)."""
    return [g for g in selected if g in GROUPS and GROUPS[g].requires_double_confirmation]


def has_critical(selected: Iterable[str]) -> bool:
    """True si ``selected`` incluye al menos un grupo de riesgo crítico."""
    return bool(critical_groups(selected))


def needs_workspace(selected: Iterable[str]) -> bool:
    """True si alguno de los grupos elegidos necesita operar sobre el workspace real de la misión."""
    return any(g in GROUPS and GROUPS[g].needs_workspace for g in selected)


def needs_mcp(selected: Iterable[str]) -> bool:
    """True si alguno de los grupos elegidos necesita la configuración MCP del usuario."""
    return any(g in GROUPS and GROUPS[g].needs_mcp for g in selected)


def allowed_permissions(selected: Iterable[str]) -> tuple[str, ...]:
    """Categorías de permisos de agy que deben pasar de ``deny`` a ``allow`` en ``--settings``."""
    seen: list[str] = []
    for gid in selected:
        if gid in GROUPS:
            for perm in GROUPS[gid].permissions:
                if perm not in seen:
                    seen.append(perm)
    return tuple(seen)


def validate(
    selected: list[str] | None,
    acked: list[str] | None,
    *,
    critical_confirmed: bool = False,
) -> tuple[str, ...]:
    """Grupos pedidos ya comprobados. Lanza ``ValueError`` (mensaje para el usuario) si hay uno desconocido, repetido, sin confirmar o no usable.

    La confirmación proporcional se exige AQUÍ, en el servidor:
    - Todo grupo exige estar en ``acked`` (confirmación en la configuración).
    - Todo grupo ``critico`` exige ADEMÁS ``critical_confirmed=True`` (segunda confirmación al iniciar la misión).
    """
    chosen = list(selected or [])
    if len(set(chosen)) != len(chosen):
        raise ValueError("Hay grupos de herramientas de agy repetidos.")
    unknown = [g for g in chosen if g not in GROUPS]
    if unknown:
        raise ValueError(f"Herramientas de agy desconocidas: {', '.join(sorted(map(str, unknown)))}.")
    unconfirmed = [g for g in chosen if g not in set(acked or [])]
    if unconfirmed:
        names = ", ".join(GROUPS[g].title for g in unconfirmed)
        raise ValueError(f"Falta la confirmación explícita para activar: {names}. Esas herramientas las ejecuta agy por su cuenta, sin la política de PRAXEON.")
    crit = critical_groups(chosen)
    if crit and not critical_confirmed:
        names = ", ".join(GROUPS[g].title for g in crit)
        raise ValueError(
            f"Falta la doble confirmación al iniciar la misión para herramientas críticas de agy: {names}. "
            "Sin la doble confirmación (en la configuración y al iniciar la misión) la misión no arranca."
        )
    if any(GROUPS[g].needs_images for g in chosen) and not vision.available():
        raise ValueError(f"La generación de imágenes necesita Pillow para limpiar lo generado. {vision.INSTALL_HINT}")
    return tuple(chosen)


def build_policy(
    selected: tuple[str, ...] | list[str],
    *,
    workspace_root: str | None = None,
    package_root: str | None = None,
) -> dict[str, Any]:
    """Política que lee el hook (``agy_hook.py``)."""
    tools: list[str] = []
    subagents: list[str] = []
    caps: dict[str, int] = {}
    mission_caps: dict[str, int] = {}
    external_messages = False
    for gid in selected:
        group = GROUPS[gid]
        tools.extend(t for t in group.tools if t not in tools)
        subagents.extend(s for s in group.subagents if s not in subagents)
        for name, cap in group.caps:
            caps[name] = max(cap, caps.get(name, 0))
        for name, mcap in group.mission_caps:
            mission_caps[name] = max(mcap, mission_caps.get(name, 0))
        if group.external_messages:
            external_messages = True
    policy: dict[str, Any] = {"tools": tools, "subagents": subagents, "caps": caps}
    if not selected:
        return policy
    if mission_caps:
        policy["mission_caps"] = mission_caps
    if workspace_root:
        policy["workspace_root"] = os.path.realpath(workspace_root)
    if external_messages:
        policy["external_messages"] = True
    if package_root:
        policy["package_root"] = os.path.realpath(package_root)
    return policy
