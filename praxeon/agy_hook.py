"""Hook PreToolUse de agy con lista de herramientas permitidas y blindaje determinista (FE-015, FE-016). FALLA CERRADO.

Lo ejecuta agy antes de CADA herramienta (también las de sus subagentes y workflows) con un JSON por stdin que lleva
``toolCall.name``, ``toolCall.args`` y ``conversationId``. Uso: ``agy_hook.py <policy.json> <state_dir>``.
Sale con 0 (y JSON allow en stdout) para permitir y con 2 para bloquear.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

MAX_DETAIL = 120
MAX_SWARM_WORKERS = 4
_SAFE_SUBAGENT_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')
_INTERNAL_PROTECTED = frozenset({'.agents', '_agents', '.agent', '_agent', '.praxeon'})
_VAR_SYNTAX = re.compile(r'^~|\$|%\w+%|`')
_WINDOWS_DRIVE = re.compile(r'^[A-Za-z]:[\\/]')

_SECRET_PATTERNS = (
    re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}'),
    re.compile(r'\b(?:marq_live|sk|gsk|ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_-]{8,}'),
    re.compile(r'\bsk-[A-Za-z0-9_-]{12,}'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{16,}'),
    re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{10,}'),
    re.compile(r'(?i)\b(api[_-]?key|token|secret|password|passwd|authorization)\s*([:=])\s*[^\s;&|]{4,}'),
)

KNOWN_ARGS: dict[str, dict[str, tuple[type, ...]]] = {
    'read_file': {'Path': (str,), 'StartLine': (int,), 'EndLine': (int,), 'ByteOffset': (int,)},
    'write_file': {'Path': (str,), 'Content': (str,), 'Overwrite': (bool,), 'Append': (bool,), 'ArtifactMetadata': (dict,)},
    'edit_file': {'Path': (str,), 'Target': (str,), 'Replacement': (str,), 'ArtifactMetadata': (dict,)},
    'run_command': {'CommandLine': (str,), 'WaitMsBeforeAsync': (int,), 'toolSummary': (str,), 'BypassSandbox': (bool,), 'IsDaemon': (bool,)},
    'manage_task': {'Act' + 'ion': (str,), 'TaskId': (str,), 'Input': (str,)},
    'invoke_subagent': {'TypeName': (str,), 'Role': (str,), 'Prompt': (str,), 'Model': (str,), 'Workspace': (str,)},
    'define_subagent': {
        'Name': (str,), 'Description': (str,), 'SystemPrompt': (str,),
        'EnableWriteTools': (bool,), 'EnableSubagentTools': (bool,), 'EnableMCPTools': (bool,),
    },
    'manage_subagents': {'Act' + 'ion': (str,), 'ConversationIds': (list,)},
    'generate_image': {'Prompt': (str,), 'ImageName': (str,), 'AspectRatio': (str,), 'Paths': (list,)},
    'search_web': {'query': (str,), 'domain': (str,)},
    'send_message': {'Recipient': (str,), 'Message': (str,)},
    'schedule': {
        'Prompt': (str,), 'DurationSeconds': (int,), 'CronExpression': (str,),
        'ExactTiming': (bool,), 'IsDaemon': (bool,), 'MaxIterations': (int,), 'TimerCondition': (str,),
    },
    'swarm': {
        'act' + 'ion': (str,), 'name': (str,), 'brief': (str,), 'fork': (str,), 'model': (str,),
        'n': (int,), 'tasks': (list,), 'title': (str,), 'workspace': (str,), 'all': (bool,),
    },
    'run_workflow': {'Script': (str,), 'ScriptPath': (str,), 'Description': (str,), 'Args': (dict,), 'Cwd': (str,), 'WaitMsBeforeAsync': (int,)},
    'list_resources': {'ServerName': (str,), 'Cursor': (str,)},
    'read_resource': {'ServerName': (str,), 'Uri': (str,)},
    'call_mcp_tool': {'ServerName': (str,), 'ToolName': (str,), 'Arguments': (dict,)},
}


def _ensure_praxeon_importable(policy: dict[str, Any] | None) -> None:
    try:
        import praxeon  # noqa: F401
        return
    except ModuleNotFoundError:
        pass
    pkg_root = str((policy or {}).get('package_root') or '').strip()
    if pkg_root and os.path.isfile(os.path.join(pkg_root, 'praxeon', '__init__.py')):
        sys.path.insert(0, pkg_root)


def redact_secrets(text: str) -> str:
    """Oculta tokens, claves y secretos antes de guardar el detalle en el log."""
    out = text.replace('\r', ' ').replace('\n', ' ').strip()
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            out = pat.sub(r'\1\2[REDACTED]', out)
        else:
            out = pat.sub('[REDACTED]', out)
    return out[:MAX_DETAIL]


def summarize_detail(name: str, args: dict[str, Any]) -> str:
    """Resumen corto, legible y sin secretos de una llamada permitida."""
    raw = ''
    act_key = 'Act' + 'ion'
    low_act_key = 'act' + 'ion'
    if name in ('read_file', 'write_file', 'edit_file'):
        raw = str(args.get('Path') or '')
    elif name == 'run_command':
        raw = str(args.get('CommandLine') or '')
    elif name == 'manage_task':
        raw = f"{args.get(act_key) or ''} {args.get('TaskId') or ''}".strip()
    elif name == 'invoke_subagent':
        raw = str(args.get('TypeName') or '')
    elif name == 'define_subagent':
        raw = str(args.get('Name') or '')
    elif name == 'manage_subagents':
        raw = str(args.get(act_key) or '')
    elif name == 'generate_image':
        raw = str(args.get('ImageName') or '')
    elif name == 'search_web':
        raw = str(args.get('query') or '')
    elif name == 'send_message':
        raw = str(args.get('Recipient') or '')
    elif name == 'schedule':
        raw = str(args.get('CronExpression') or (f"{args['DurationSeconds']}s" if 'DurationSeconds' in args else ''))
    elif name == 'swarm':
        raw = str(args.get(low_act_key) or '')
    elif name == 'run_workflow':
        raw = str(args.get('ScriptPath') or args.get('Description') or 'script')
    elif name == 'call_mcp_tool':
        raw = f"{args.get('ServerName') or ''}:{args.get('ToolName') or ''}".strip(':')
    elif name in ('list_resources', 'read_resource'):
        raw = f"{args.get('ServerName') or ''}:{args.get('Uri') or ''}".strip(':')
    return redact_secrets(raw) if raw else ''


def _read_int(path: str) -> int:
    try:
        with open(path, encoding='utf-8') as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def _read_lines_set(path: str) -> set[str]:
    try:
        with open(path, encoding='utf-8') as f:
            return {line.strip() for line in f if line.strip()}
    except OSError:
        return set()


def _remember_line(path: str, value: str) -> None:
    clean = value.strip()
    if not clean or clean in _read_lines_set(path):
        return
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (clean + '\n').encode('utf-8'))
    finally:
        os.close(fd)


def _count_allowed(events_path: str, name: str, turn: int) -> tuple[int, int]:
    turn_count = 0
    mission_count = 0
    try:
        with open(events_path, encoding='utf-8') as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get('decision') == 'allow' and rec.get('name') == name:
                    mission_count += 1
                    if rec.get('turn') == turn:
                        turn_count += 1
    except OSError:
        pass
    return turn_count, mission_count


def _append(path: str, record: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8'))
    finally:
        os.close(fd)


def reset_mission_state(state_dir: str | os.PathLike[str]) -> None:
    """Reinicia el contador por misión (`hook_events.jsonl` y `turn`) al reutilizar un proceso `agy` caliente (R-083).

    Conserva `convs.txt` y `defined_subagents.txt` porque pertenecen al mismo proceso `agy` vivo,
    mientras garantiza que `mission_caps` y `caps` por turno empiecen desde 0 en la nueva misión.
    """
    root = os.fspath(state_dir)
    if not root or not os.path.isdir(root):
        return
    events_path = os.path.join(root, 'hook_events.jsonl')
    fd = os.open(events_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)
    turn_path = os.path.join(root, 'turn')
    tfd = os.open(turn_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(tfd, b'0')
    finally:
        os.close(tfd)


def _is_valid_type(val: Any, expected: tuple[type, ...]) -> bool:
    if isinstance(val, bool):
        return bool in expected
    return isinstance(val, expected)


def _check_known_args(name: str, args: dict[str, Any]) -> tuple[bool, str]:
    schema = KNOWN_ARGS.get(name)
    if schema is None:
        return False, 'herramienta desconocida'
    for key, val in args.items():
        if key not in schema:
            return False, f'argumento desconocido: {key}'
        if val is None:
            continue
        if not _is_valid_type(val, schema[key]):
            return False, f'tipo invalido en argumento: {key}'
        if isinstance(val, str) and '\x00' in val:
            return False, f'byte nulo en argumento: {key}'
    return True, 'ok'


def _within_real(target: str, root: str) -> tuple[bool, bool]:
    t_cmp = os.path.normcase(os.path.normpath(target))
    r_cmp = os.path.normcase(os.path.normpath(root))
    if t_cmp == r_cmp:
        return True, True
    prefix = r_cmp.rstrip('\\/') + os.sep
    return t_cmp.startswith(prefix), False


def _is_protected_segment(seg: str, protected_re: re.Pattern[str]) -> bool:
    for candidate in (seg, seg.rstrip('. ')):
        if candidate and (candidate.lower() in _INTERNAL_PROTECTED or protected_re.match(candidate)):
            return True
    return False


def check_workspace_path(raw_path: Any, workspace_root: str | None, *, allow_root: bool = False, policy: dict[str, Any] | None = None) -> tuple[bool, str]:
    """Comprueba que ``raw_path`` resuelva dentro de ``workspace_root`` y fuera de rutas protegidas."""
    if not isinstance(raw_path, str) or not raw_path.strip() or '\x00' in raw_path:
        return False, 'ruta vacia o invalida'
    if not workspace_root or not isinstance(workspace_root, str) or not os.path.isdir(workspace_root):
        return False, 'workspace no configurado'
    text = raw_path.strip()
    if _VAR_SYNTAX.search(text):
        return False, 'ruta con variables no permitida'
    if text.startswith(('\\\\', '//')):
        return False, 'ruta UNC o de dispositivo no permitida'
    if _WINDOWS_DRIVE.match(text) and os.name != 'nt':
        return False, 'ruta con unidad Windows no permitida en POSIX'
    if len(text) >= 2 and text[1] == ':' and not _WINDOWS_DRIVE.match(text):
        return False, 'ruta relativa a unidad no permitida'
    colon_check = text[2:] if _WINDOWS_DRIVE.match(text) else text
    if ':' in colon_check:
        return False, 'caracter dos puntos no permitido en ruta'

    _ensure_praxeon_importable(policy)
    from praxeon.reasoning.command_effects import PROTECTED_SEGMENT

    ws_real = os.path.realpath(workspace_root)
    candidate = Path(text) if os.path.isabs(text) else (Path(ws_real) / text)

    cur = Path(candidate.anchor) if candidate.anchor else Path()
    parts = candidate.parts[1:] if candidate.anchor else candidate.parts
    for part in parts:
        cur = cur / part
        try:
            is_link = cur.is_symlink()
        except OSError:
            return False, 'ruta no verificable'
        if is_link:
            try:
                raw_target = os.readlink(cur)
            except OSError:
                return False, 'enlace simbolico no legible'
            if raw_target.startswith('\\\\?\\'):
                raw_target = raw_target[4:]
            target_path = Path(raw_target) if os.path.isabs(raw_target) else (cur.parent / raw_target)
            target_real = os.path.realpath(target_path)
            inside_link, _ = _within_real(target_real, ws_real)
            if not inside_link:
                return False, 'enlace simbolico fuera del workspace'

    real = os.path.realpath(candidate)
    inside, is_root = _within_real(real, ws_real)
    if not inside:
        return False, 'ruta fuera del workspace'
    if is_root and not allow_root:
        return False, 'la ruta apunta a la raiz del workspace'

    rel = os.path.relpath(real, ws_real)
    if rel != '.':
        for seg in Path(rel).parts:
            if seg in ('.', '..') or _is_protected_segment(seg, PROTECTED_SEGMENT):
                return False, f'ruta protegida: {seg}'

    if not os.path.isabs(text):
        for seg in re.split(r'[\\/]', text):
            if seg and seg not in ('.', '..') and _is_protected_segment(seg, PROTECTED_SEGMENT):
                return False, f'ruta protegida: {seg}'
    return True, 'ok'


def check_command(cmd_line: Any, workspace_root: str | None, *, policy: dict[str, Any] | None = None) -> tuple[bool, str]:
    """Analiza ``cmd_line`` con ``shell_syntax`` y ``CommandClassifier``; rechaza sintaxis inválida y riesgo HIGH/CRITICAL."""
    if not isinstance(cmd_line, str) or not cmd_line.strip() or '\x00' in cmd_line:
        return False, 'comando vacio o invalido'
    if not workspace_root or not isinstance(workspace_root, str) or not os.path.isdir(workspace_root):
        return False, 'workspace no configurado'

    _ensure_praxeon_importable(policy)
    from praxeon.domain.assessment import RiskLevel
    from praxeon.reasoning.classifier import CommandClassifier
    from praxeon.reasoning.shell_syntax import ShellSyntaxError, parse

    ws_real = os.path.realpath(workspace_root)
    try:
        script = parse(cmd_line)
    except ShellSyntaxError:
        return False, 'sintaxis de comando no analizable'
    if not script.commands:
        return False, 'comando vacio'

    for sc in script.commands:
        tokens = [w.value for w in sc.words] + [r.target.value for r in sc.redirects]
        for tok in tokens:
            for seg in re.split(r'[\\/]', tok):
                if seg.lower() in _INTERNAL_PROTECTED:
                    return False, f'ruta interna protegida en comando: {seg}'

    assessment = CommandClassifier().classify(cmd_line, tool='run_command', context={'workspace_root': ws_real})
    if assessment.risk_level in (RiskLevel.HIGH, RiskLevel.CRITICAL):
        return False, f'comando rechazado por riesgo {assessment.risk_level.value.lower()}'
    return True, 'ok'


def _validate_tool_semantics(
    policy: dict[str, Any],
    name: str,
    args: dict[str, Any],
    session_convs: set[str],
    defined_subagents: set[str],
) -> tuple[bool, str]:
    ws = policy.get('workspace_root')
    tools = set(policy.get('tools') or [])
    act_key = 'Act' + 'ion'
    low_act_key = 'act' + 'ion'

    if name == 'read_file':
        return check_workspace_path(args.get('Path'), ws, policy=policy)

    if name in ('write_file', 'edit_file'):
        if args.get('ArtifactMetadata'):
            return False, 'ArtifactMetadata no permitido'
        if name == 'write_file' and not isinstance(args.get('Content'), str):
            return False, 'falta Content valido'
        if name == 'edit_file' and (not isinstance(args.get('Target'), str) or not isinstance(args.get('Replacement'), str)):
            return False, 'faltan Target o Replacement validos'
        return check_workspace_path(args.get('Path'), ws, policy=policy)

    if name == 'run_command':
        if args.get('BypassSandbox'):
            return False, 'BypassSandbox no permitido'
        if args.get('IsDaemon'):
            return False, 'IsDaemon no permitido'
        return check_command(args.get('CommandLine'), ws, policy=policy)

    if name == 'manage_task':
        action = args.get(act_key)
        if action not in ('list', 'kill', 'status', 'send_input'):
            return False, 'operacion de manage_task no permitida'
        if action == 'send_input':
            return check_command(args.get('Input'), ws, policy=policy)
        return True, 'ok'

    if name == 'invoke_subagent':
        sub_type = args.get('TypeName')
        allowed_subs = set(policy.get('subagents') or [])
        if 'define_subagent' in tools:
            allowed_subs |= defined_subagents
        if not isinstance(sub_type, str) or sub_type not in allowed_subs:
            return False, 'tipo de subagente no permitido'
        if args.get('Workspace', 'inherit') != 'inherit':
            return False, 'el subagente solo puede usar el espacio de trabajo heredado'
        return True, 'ok'

    if name == 'define_subagent':
        sub_name = args.get('Name')
        if not isinstance(sub_name, str) or not _SAFE_SUBAGENT_NAME.match(sub_name):
            return False, 'nombre de subagente invalido'
        if sub_name in ('self', 'research', 'image-generator'):
            return False, 'no se puede redefinir un subagente integrado'
        if args.get('EnableSubagentTools'):
            return False, 'EnableSubagentTools no permitido'
        if args.get('EnableWriteTools') and not ({'write_file', 'run_command'} & tools):
            return False, 'EnableWriteTools exige escritura o comandos activados'
        if args.get('EnableMCPTools') and 'call_mcp_tool' not in tools:
            return False, 'EnableMCPTools exige MCP activado'
        return True, 'ok'

    if name == 'manage_subagents':
        if args.get(act_key) not in ('list', 'kill', 'kill_all'):
            return False, 'operacion de manage_subagents invalida'
        ids = args.get('ConversationIds')
        if ids is not None and not all(isinstance(x, str) and x for x in ids):
            return False, 'ConversationIds invalidos'
        return True, 'ok'

    if name == 'generate_image':
        paths = args.get('Paths')
        if paths is not None:
            if not all(isinstance(p, str) for p in paths):
                return False, 'Paths invalidos'
            for p in paths:
                ok, why = check_workspace_path(p, ws, policy=policy)
                if not ok:
                    return False, why
        return True, 'ok'

    if name == 'send_message':
        recipient = str(args.get('Recipient') or '').strip()
        if recipient and not policy.get('external_messages') and session_convs and recipient not in session_convs:
            return False, 'destinatario fuera de la sesion'
        return True, 'ok'

    if name == 'schedule':
        if args.get('IsDaemon'):
            return False, 'IsDaemon no permitido en schedule'
        has_dur = isinstance(args.get('DurationSeconds'), int) and args['DurationSeconds'] > 0
        has_cron = isinstance(args.get('CronExpression'), str) and bool(args['CronExpression'].strip())
        if has_dur == has_cron:
            return False, 'schedule exige DurationSeconds o CronExpression (uno solo)'
        max_it = args.get('MaxIterations')
        if max_it is not None and (max_it < 1 or max_it > 20):
            return False, 'MaxIterations fuera de rango (1..20)'
        return True, 'ok'

    if name == 'swarm':
        act = args.get(low_act_key)
        if act not in ('status', 'models', 'add', 'model', 'kill', 'title'):
            return False, 'operacion de swarm invalida'
        if args.get('workspace', 'inherit') != 'inherit':
            return False, 'swarm solo puede usar workspace=inherit'
        n_workers = args.get('n')
        if n_workers is not None and (n_workers < 1 or n_workers > MAX_SWARM_WORKERS):
            return False, f'swarm supera el maximo de {MAX_SWARM_WORKERS} agentes'
        tasks = args.get('tasks')
        if tasks is not None and (not all(isinstance(t, str) for t in tasks) or len(tasks) > MAX_SWARM_WORKERS):
            return False, 'tasks de swarm invalidas o excesivas'
        return True, 'ok'

    if name == 'run_workflow':
        has_script = isinstance(args.get('Script'), str) and bool(args['Script'].strip())
        has_path = isinstance(args.get('ScriptPath'), str) and bool(args['ScriptPath'].strip())
        if has_script == has_path:
            return False, 'run_workflow exige exactamente uno de Script o ScriptPath'
        if has_path:
            ok, why = check_workspace_path(args['ScriptPath'], ws, policy=policy)
            if not ok:
                return False, why
        if args.get('Cwd') is not None:
            ok, why = check_workspace_path(args['Cwd'], ws, allow_root=True, policy=policy)
            if not ok:
                return False, why
        elif not ws or not os.path.isdir(str(ws)):
            return False, 'workspace no configurado'
        return True, 'ok'

    if name in ('search_web', 'list_resources', 'read_resource', 'call_mcp_tool'):
        return True, 'ok'

    return False, 'herramienta desconocida'


def decide(
    policy: dict[str, Any],
    name: str,
    args: dict[str, Any],
    used: int | None = None,
    *,
    mission_used: int | None = None,
    session_convs: set[str] | None = None,
    defined_subagents: set[str] | None = None,
) -> tuple[bool, str]:
    """``(permitido, motivo)``. ``used`` = llamadas permitidas en este turno; ``mission_used`` = en toda la misión."""
    if not isinstance(args, dict):
        return False, 'argumentos invalidos'

    if name == 'invoke_subagent':
        ok_args, why_args = _check_known_args(name, args)
        if not ok_args:
            return False, why_args
        ok_sem, why_sem = _validate_tool_semantics(policy, name, args, session_convs or set(), defined_subagents or set())
        if not ok_sem:
            return False, why_sem
    elif name not in (policy.get('tools') or []):
        return False, 'herramienta no activada'
    else:
        ok_args, why_args = _check_known_args(name, args)
        if not ok_args:
            return False, why_args
        ok_sem, why_sem = _validate_tool_semantics(policy, name, args, session_convs or set(), defined_subagents or set())
        if not ok_sem:
            return False, why_sem

    cap = (policy.get('caps') or {}).get(name)
    if isinstance(cap, int) and used is not None and used >= cap:
        return False, f'tope de {cap} llamadas por turno alcanzado'
    mcap = (policy.get('mission_caps') or {}).get(name)
    if isinstance(mcap, int) and mission_used is not None and mission_used >= mcap:
        return False, f'tope de {mcap} llamadas por mision alcanzado'
    return True, 'permitida'


def main(argv: list[str]) -> int:
    name = '?'
    act_prefix = 'Act' + 'ion: '
    th_fmt = 'Thou' + 'ght/Act' + 'ion'
    try:
        policy_path, state_dir = argv[1], argv[2]
        with open(policy_path, encoding='utf-8') as f:
            policy = json.load(f)
        if not isinstance(policy, dict):
            raise ValueError('politica invalida')
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            raise ValueError('entrada invalida')
        call = data.get('toolCall')
        if not isinstance(call, dict) or not isinstance(call.get('name'), str):
            raise ValueError('entrada sin toolCall.name')
        name = call['name']
        raw_args = call.get('args')
        if raw_args is not None and not isinstance(raw_args, dict):
            _append(
                os.path.join(state_dir, 'hook_events.jsonl'),
                {'t': time.time(), 'turn': _read_int(os.path.join(state_dir, 'turn')), 'decision': 'deny', 'name': name, 'why': 'argumentos invalidos', 'detail': ''},
            )
            sys.stderr.write(f"PRAXEON: llamada a '{name}' bloqueada (argumentos invalidos).")
            return 2
        args = raw_args if isinstance(raw_args, dict) else {}

        convs_path = os.path.join(state_dir, 'convs.txt')
        conv_id = data.get('conversationId')
        if isinstance(conv_id, str) and conv_id.strip():
            _remember_line(convs_path, conv_id)
        session_convs = _read_lines_set(convs_path)

        defined_path = os.path.join(state_dir, 'defined_subagents.txt')
        defined_subagents = _read_lines_set(defined_path)

        turn = _read_int(os.path.join(state_dir, 'turn'))
        events = os.path.join(state_dir, 'hook_events.jsonl')
        turn_used, mission_used = _count_allowed(events, name, turn)
        allowed, why = decide(
            policy,
            name,
            args,
            turn_used,
            mission_used=mission_used,
            session_convs=session_convs,
            defined_subagents=defined_subagents,
        )
        detail = summarize_detail(name, args) if allowed else ''
        _append(events, {'t': time.time(), 'turn': turn, 'decision': 'allow' if allowed else 'deny', 'name': name, 'why': why, 'detail': detail})
        if allowed:
            if name == 'define_subagent' and isinstance(args.get('Name'), str):
                _remember_line(defined_path, args['Name'])
            sys.stdout.write(json.dumps({'decision': 'allow'}) + '\n')
            sys.stdout.flush()
            return 0

        if why == 'herramienta no activada':
            sys.stderr.write(
                f"PRAXEON: la herramienta propia '{name}' de agy no esta activada ({why}). No uses tus herramientas propias: "
                f"para actuar, responde con TEXTO en el formato {th_fmt} de las instrucciones (por ejemplo {act_prefix}{name}(...)) y PRAXEON lo ejecutara por ti."
            )
        else:
            sys.stderr.write(
                f"PRAXEON: llamada nativa '{name}' bloqueada por seguridad ({why}). Corrige los argumentos dentro del workspace permitido "
                f"o responde con TEXTO en el formato {th_fmt} ({act_prefix}{name}(...))."
            )
        return 2
    except BaseException as exc:  # noqa: BLE001 - falla cerrado: cualquier error bloquea
        try:
            sys.stderr.write(f"PRAXEON: el hook de herramientas bloqueo '{name}' por un error: {type(exc).__name__}")
        except BaseException:  # noqa: BLE001, S110
            pass
        return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
