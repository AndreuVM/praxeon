"""Parser cron de 5 campos y cálculo determinista de ejecuciones para Praxis (praxeon/praxis/schedule.py).

Sin dependencias externas: soporta cron estándar (`min hour dom month dow`), intervalos fijos (>= 60s),
ejecuciones puntuales (`once`) y política de misfire (`skip` / `run_once`), respetando la zona horaria
local del equipo o una zona IANA explícita si el sistema dispone de `tzdata`.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from praxeon.praxis.models import (
    DEFAULT_MISFIRE_GRACE_SECONDS,
    MAX_INTERVAL_SECONDS,
    MIN_INTERVAL_SECONDS,
    PraxisBot,
    PraxisSchedule,
)

_MONTH_NAMES: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Cron estándar: 0 y 7 son domingo, 1=lunes ... 6=sábado. Internamente convertimos a Python weekday (0=lunes..6=domingo).
_DOW_NAMES: dict[str, int] = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}

_DOW_ES: dict[int, str] = {
    0: "lun", 1: "mar", 2: "mié", 3: "jue", 4: "vie", 5: "sáb", 6: "dom",
}


@dataclass(frozen=True)
class ParsedCron:
    """Representación compilada de una expresión cron de 5 campos."""

    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week_py: frozenset[int]   # 0=lunes .. 6=domingo (coincide con datetime.weekday())
    dom_wildcard: bool
    dow_wildcard: bool
    raw: str

    def matches_day(self, year: int, month: int, day: int) -> bool:
        if month not in self.months:
            return False
        dom_match = day in self.days_of_month
        py_dow = datetime(year, month, day).weekday()
        dow_match = py_dow in self.days_of_week_py
        # Semántica estándar Vixie cron: si ambos dom y dow están restringidos, basta que cumpla uno (OR).
        if not self.dom_wildcard and not self.dow_wildcard:
            return dom_match or dow_match
        return dom_match and dow_match


def _cron_dow_to_py(cron_val: int) -> int:
    """Convierte cron DOW (0 o 7=domingo, 1=lunes..6=sábado) a datetime.weekday() (0=lunes..6=domingo)."""
    return 6 if cron_val in (0, 7) else cron_val - 1


def _parse_cron_token(
    raw: str,
    *,
    lo: int,
    hi: int,
    names: dict[str, int] | None = None,
) -> int:
    tok = raw.strip().lower()
    if names and tok in names:
        return names[tok]
    if not tok.isdigit():
        raise ValueError(f"Valor cron inválido: {raw!r}")
    val = int(tok)
    if val < lo or val > hi:
        raise ValueError(f"Valor cron fuera de rango ({lo}..{hi}): {val}")
    return val


def _parse_cron_field(
    field: str,
    *,
    lo: int,
    hi: int,
    names: dict[str, int] | None = None,
    is_dow: bool = False,
) -> tuple[frozenset[int], bool]:
    clean = field.strip()
    if not clean:
        raise ValueError("Campo cron vacío.")
    wildcard = clean == "*"
    out: set[int] = set()
    for part in clean.split(","):
        item = part.strip()
        if not item:
            raise ValueError(f"Elemento vacío en campo cron: {field!r}")
        step = 1
        if "/" in item:
            base, step_str = item.split("/", 1)
            if not step_str.strip().isdigit():
                raise ValueError(f"Paso cron inválido en {item!r}")
            step = int(step_str.strip())
            if step <= 0:
                raise ValueError(f"El paso cron debe ser >= 1 en {item!r}")
        else:
            base = item

        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a_str, b_str = base.split("-", 1)
            start = _parse_cron_token(a_str, lo=lo, hi=hi, names=names)
            end = _parse_cron_token(b_str, lo=lo, hi=hi, names=names)
            if start > end:
                raise ValueError(f"Rango cron invertido ({start}-{end}) en {item!r}")
        else:
            start = _parse_cron_token(base, lo=lo, hi=hi, names=names)
            end = hi if "/" in item else start

        for v in range(start, end + 1, step):
            out.add(_cron_dow_to_py(v) if is_dow else v)

    if not out:
        raise ValueError(f"El campo cron {field!r} no produce ningún valor válido.")
    return frozenset(out), wildcard


def parse_cron(expr: str) -> ParsedCron:
    """Valida y compila una expresión cron estándar de 5 campos (`min hour dom month dow`)."""
    clean = " ".join((expr or "").strip().split())
    parts = clean.split(" ")
    if len(parts) != 5:
        raise ValueError(
            f"Expresión cron inválida: {expr!r}. Debe tener exactamente 5 campos: 'min hora día_mes mes día_semana' (ej. '0 9 * * *')."
        )
    minutes, _ = _parse_cron_field(parts[0], lo=0, hi=59)
    hours, _ = _parse_cron_field(parts[1], lo=0, hi=23)
    dom, dom_wild = _parse_cron_field(parts[2], lo=1, hi=31)
    months, _ = _parse_cron_field(parts[3], lo=1, hi=12, names=_MONTH_NAMES)
    dow_py, dow_wild = _parse_cron_field(parts[4], lo=0, hi=7, names=_DOW_NAMES, is_dow=True)
    parsed = ParsedCron(
        minutes=minutes,
        hours=hours,
        days_of_month=dom,
        months=months,
        days_of_week_py=dow_py,
        dom_wildcard=dom_wild,
        dow_wildcard=dow_wild,
        raw=clean,
    )
    # Comprobar que exista al menos una fecha alcanzable en los próximos 4 años (detecta 31 de febrero, etc.)
    if _next_cron_datetime(parsed, datetime.now(UTC)) is None:
        raise ValueError(f"La expresión cron {expr!r} nunca coincide con ninguna fecha válida del calendario.")
    return parsed


def resolve_timezone(tz_name: str | None) -> tzinfo:
    """Resuelve `'local'`, `'UTC'` o un nombre IANA (con degradación segura a la zona local si falta `tzdata`)."""
    clean = (tz_name or "local").strip()
    if not clean or clean.lower() == "local":
        return datetime.now().astimezone().tzinfo or UTC
    if clean.upper() in ("UTC", "Z", "GMT"):
        return UTC
    try:
        return ZoneInfo(clean)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Zona horaria desconocida o no disponible en este sistema: {clean!r}") from exc


def parse_iso_utc(raw: str, tz_name: str = "local") -> datetime:
    """Parsea una fecha ISO-8601 (si es naive, asume `tz_name`) y la devuelve en UTC."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Fecha/hora ISO vacía.")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Fecha/hora ISO inválida: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=resolve_timezone(tz_name))
    return dt.astimezone(UTC)


def validate_schedule(schedule: PraxisSchedule) -> None:
    """Valida todos los campos de un `PraxisSchedule` antes de guardarlo."""
    resolve_timezone(schedule.timezone)
    if schedule.kind == "cron":
        if not schedule.cron:
            raise ValueError("El tipo 'cron' requiere el campo `cron` (ej. '0 9 * * *').")
        parse_cron(schedule.cron)
    elif schedule.kind == "interval":
        if schedule.interval_seconds is None:
            raise ValueError("El tipo 'interval' requiere `interval_seconds`.")
        if schedule.interval_seconds < MIN_INTERVAL_SECONDS:
            raise ValueError(
                f"El intervalo mínimo permitido por seguridad es {MIN_INTERVAL_SECONDS} segundos (recibido: {schedule.interval_seconds}s)."
            )
        if schedule.interval_seconds > MAX_INTERVAL_SECONDS:
            raise ValueError(f"El intervalo máximo permitido es {MAX_INTERVAL_SECONDS} segundos.")
    elif schedule.kind == "once":
        if not schedule.run_at:
            raise ValueError("El tipo 'once' requiere `run_at` en formato ISO-8601.")
        parse_iso_utc(schedule.run_at, schedule.timezone)
    else:
        raise ValueError(f"Tipo de programación no soportado: {schedule.kind!r}")


def _next_cron_datetime(parsed: ParsedCron, after_dt: datetime, tz: tzinfo | None = None) -> datetime | None:
    """Calcula el siguiente instante estrictamente posterior a `after_dt` que cumple `parsed` (devuelto en UTC)."""
    target_tz = tz or (datetime.now().astimezone().tzinfo or UTC)
    local_start = after_dt.astimezone(target_tz).replace(second=0, microsecond=0) + timedelta(minutes=1)

    sorted_months = sorted(parsed.months)
    sorted_hours = sorted(parsed.hours)
    sorted_minutes = sorted(parsed.minutes)

    year = local_start.year
    month = local_start.month
    day = local_start.day
    hour = local_start.hour
    minute = local_start.minute
    max_year = year + 5  # cubre años bisiestos (29 de febrero)

    while year <= max_year:
        if month not in parsed.months:
            nxt_months = [m for m in sorted_months if m > month]
            if nxt_months:
                month = nxt_months[0]
                day, hour, minute = 1, sorted_hours[0], sorted_minutes[0]
            else:
                year += 1
                month = sorted_months[0]
                day, hour, minute = 1, sorted_hours[0], sorted_minutes[0]
            continue

        days_in_month = calendar.monthrange(year, month)[1]
        if day > days_in_month:
            month += 1
            if month > 12:
                year += 1
                month = 1
            day, hour, minute = 1, sorted_hours[0], sorted_minutes[0]
            continue

        if not parsed.matches_day(year, month, day):
            day += 1
            hour, minute = sorted_hours[0], sorted_minutes[0]
            continue

        if hour not in parsed.hours:
            nxt_hours = [h for h in sorted_hours if h > hour]
            if nxt_hours:
                hour = nxt_hours[0]
                minute = sorted_minutes[0]
            else:
                day += 1
                hour, minute = sorted_hours[0], sorted_minutes[0]
            continue

        nxt_mins = [m for m in sorted_minutes if m >= minute]
        if nxt_mins:
            minute = nxt_mins[0]
            candidate = datetime(year, month, day, hour, minute, tzinfo=target_tz)
            return candidate.astimezone(UTC)

        # No quedan minutos en esta hora -> siguiente hora
        nxt_hours = [h for h in sorted_hours if h > hour]
        if nxt_hours:
            hour = nxt_hours[0]
            minute = sorted_minutes[0]
        else:
            day += 1
            hour, minute = sorted_hours[0], sorted_minutes[0]

    return None


def compute_next_run(
    schedule: PraxisSchedule,
    *,
    now: datetime | None = None,
    already_ran_once: bool = False,
) -> datetime | None:
    """Devuelve el próximo instante de ejecución en UTC (o `None` si una tarea `once` ya pasó o se ejecutó)."""
    validate_schedule(schedule)
    ref = (now or datetime.now(UTC)).astimezone(UTC)

    if schedule.kind == "interval":
        assert schedule.interval_seconds is not None
        return ref + timedelta(seconds=schedule.interval_seconds)

    if schedule.kind == "once":
        if already_ran_once or not schedule.run_at:
            return None
        target = parse_iso_utc(schedule.run_at, schedule.timezone)
        if target <= ref:
            return None
        return target

    assert schedule.cron is not None
    parsed = parse_cron(schedule.cron)
    tz = resolve_timezone(schedule.timezone)
    return _next_cron_datetime(parsed, ref, tz=tz)


def evaluate_due(
    bot: PraxisBot,
    *,
    now: datetime | None = None,
    misfire_grace_seconds: int = DEFAULT_MISFIRE_GRACE_SECONDS,
) -> tuple[bool, bool, datetime | None]:
    """Evalúa si un bot debe dispararse ahora.

    Devuelve ``(should_run, is_misfire, next_run_after)``:
    - ``should_run=True, is_misfire=False``: venció dentro de la ventana normal.
    - ``should_run=True, is_misfire=True``: venció hace más de `misfire_grace_seconds` y `misfire_policy == 'run_once'`.
    - ``should_run=False, is_misfire=True``: venció hace mucho y `misfire_policy == 'skip'` -> solo avanzar `next_run_after`.
    - ``should_run=False, is_misfire=False``: todavía no toca.
    """
    if not bot.enabled or not bot.next_run_at:
        return False, False, None

    ref = (now or datetime.now(UTC)).astimezone(UTC)
    scheduled = parse_iso_utc(bot.next_run_at, "UTC")
    if scheduled > ref:
        return False, False, None

    lag = (ref - scheduled).total_seconds()
    next_after = compute_next_run(bot.schedule, now=ref, already_ran_once=(bot.schedule.kind == "once"))
    if lag > max(1, misfire_grace_seconds):
        if bot.schedule.misfire_policy == "run_once":
            return True, True, next_after
        return False, True, next_after

    return True, False, next_after


def describe_schedule(schedule: PraxisSchedule) -> str:
    """Genera una etiqueta legible en español para la UI y el resumen de agentes."""
    if schedule.kind == "interval" and schedule.interval_seconds:
        sec = int(schedule.interval_seconds)
        if sec % 86400 == 0:
            days = sec // 86400
            return f"Cada {days} {'día' if days == 1 else 'días'}"
        if sec % 3600 == 0:
            hrs = sec // 3600
            return f"Cada {hrs} {'hora' if hrs == 1 else 'horas'}"
        if sec % 60 == 0:
            mins = sec // 60
            return f"Cada {mins} min"
        return f"Cada {sec} s"

    if schedule.kind == "once" and schedule.run_at:
        try:
            dt = parse_iso_utc(schedule.run_at, schedule.timezone).astimezone(resolve_timezone(schedule.timezone))
            return f"Una vez · {dt.strftime('%d/%m %H:%M')}"
        except ValueError:
            return f"Una vez · {schedule.run_at}"

    if schedule.kind == "cron" and schedule.cron:
        try:
            parsed = parse_cron(schedule.cron)
            if len(parsed.minutes) == 1 and len(parsed.hours) == 1 and parsed.dom_wildcard and len(parsed.months) == 12:
                hh = next(iter(parsed.hours))
                mm = next(iter(parsed.minutes))
                hm = f"{hh:02d}:{mm:02d}"
                if parsed.dow_wildcard:
                    return f"Todos los días a las {hm}"
                if parsed.days_of_week_py == frozenset({0, 1, 2, 3, 4}):
                    return f"Lun–Vie a las {hm}"
                if parsed.days_of_week_py == frozenset({5, 6}):
                    return f"Sáb–Dom a las {hm}"
                days = ", ".join(_DOW_ES[d] for d in sorted(parsed.days_of_week_py))
                return f"{days} a las {hm}"
        except ValueError:
            pass
        return f"Cron · {schedule.cron}"

    return schedule.kind
