"""Extracción aislada de texto de documentos PDF para `web_fetch` (FE-013, nota N-014).

Un PDF descargado de internet es entrada hostil: la extracción se ejecuta SIEMPRE en un subproceso aparte con
límite de tiempo, límite de memoria, entorno sin credenciales y directorio temporal. Solo se extrae texto en orden
de lectura (sin JavaScript, sin acciones, sin archivos incrustados ni OCR). `pypdf` es un extra opcional
(`praxeon[pdf]`): si no está instalado se devuelve un aviso claro de instalación.
"""

from __future__ import annotations

import ctypes
import importlib.util
import io
import json
import os
import re
import signal
# Subproceso controlado para aislar el análisis de PDFs hostiles
import subprocess  # nosec B404
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PDF_SIGNATURE = b"%PDF-"
DEFAULT_PDF_MAX_BYTES = 20_000_000        # 20 MB por defecto (PRAXEON_WEB_PDF_MAX_BYTES)
MIN_PDF_MAX_BYTES = 65_536
HARD_PDF_MAX_BYTES = 100_000_000
DEFAULT_PDF_TIMEOUT_S = 15.0              # tiempo máximo del subproceso extractor (PRAXEON_WEB_PDF_TIMEOUT_S)
DEFAULT_PDF_MEMORY_MB = 256               # memoria máxima del subproceso (PRAXEON_WEB_PDF_MEMORY_MB)
DEFAULT_PDF_MAX_PAGES_PER_CALL = 10       # páginas por llamada a web_fetch (PRAXEON_WEB_PDF_MAX_PAGES_PER_CALL)
DEFAULT_PDF_MAX_TOTAL_PAGES = 500         # tope de páginas extraídas de un solo PDF (PRAXEON_WEB_PDF_MAX_TOTAL_PAGES)
DEFAULT_PDF_MAX_EXTRACTED_CHARS = 1_400_000
INSTALL_HINT = 'La lectura de documentos PDF necesita pypdf: instala `pip install "praxeon[pdf]"` (o `uv pip install pypdf`).'

_SAFE_ENV_KEYS = (
    "PATH", "SYSTEMROOT", "COMSPEC", "WINDIR", "TEMP", "TMP", "TMPDIR",
    "VIRTUAL_ENV", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "LANG", "LC_ALL",
)
_PAGE_RANGE_RE = re.compile(r"^\s*(\d+)(?:\s*[-–]\s*(\d*))?\s*$")


class PdfError(Exception):
    """Fallo esperable al analizar un PDF (cifrado, dañado, sin texto, timeout, memoria, dependencia ausente)."""


class PdfUnavailable(PdfError):
    """Falta la dependencia opcional `pypdf` (`praxeon[pdf]`)."""


@dataclass(frozen=True)
class PdfDocument:
    title: str
    pages: tuple[str, ...]
    total_pages: int
    pages_truncated: bool = False


def available() -> bool:
    """True si `pypdf` está instalado en el entorno actual."""
    return importlib.util.find_spec("pypdf") is not None


def sniff_pdf(data: bytes) -> bool:
    """Detecta un PDF por su firma de bytes (`%PDF-`), ignorando el `Content-Type` HTTP."""
    return data[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").startswith(PDF_SIGNATURE)


def _env_int(name: str, fallback: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            return max(minimum, min(int(raw), maximum))
        except ValueError:
            pass
    return max(minimum, min(fallback, maximum))


def _env_float(name: str, fallback: float, minimum: float, maximum: float) -> float:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            return max(minimum, min(float(raw), maximum))
        except ValueError:
            pass
    return max(minimum, min(fallback, maximum))


def pdf_max_bytes_from_env() -> int:
    return _env_int("PRAXEON_WEB_PDF_MAX_BYTES", DEFAULT_PDF_MAX_BYTES, MIN_PDF_MAX_BYTES, HARD_PDF_MAX_BYTES)


def pdf_timeout_from_env() -> float:
    return _env_float("PRAXEON_WEB_PDF_TIMEOUT_S", DEFAULT_PDF_TIMEOUT_S, 0.2, 120.0)


def pdf_memory_mb_from_env() -> int:
    return _env_int("PRAXEON_WEB_PDF_MEMORY_MB", DEFAULT_PDF_MEMORY_MB, 64, 2048)


def pdf_max_pages_per_call_from_env() -> int:
    return _env_int("PRAXEON_WEB_PDF_MAX_PAGES_PER_CALL", DEFAULT_PDF_MAX_PAGES_PER_CALL, 1, 50)


def pdf_max_total_pages_from_env() -> int:
    return _env_int("PRAXEON_WEB_PDF_MAX_TOTAL_PAGES", DEFAULT_PDF_MAX_TOTAL_PAGES, 1, 2000)


def parse_page_range(spec: str | int | None, total_pages: int, max_pages_per_call: int) -> tuple[int, int, bool]:
    """Devuelve `(inicio, fin, limitado_por_tope)` en base 1 (ambos incluidos). Lanza `PdfError` si el rango es inválido."""
    if total_pages <= 0:
        raise PdfError("El PDF no tiene páginas legibles.")
    cap = max(1, max_pages_per_call)
    if spec is None or str(spec).strip() == "":
        end = min(total_pages, cap)
        return 1, end, end < total_pages

    m = _PAGE_RANGE_RE.match(str(spec))
    if not m:
        raise PdfError("Formato de «pages» no válido (usa por ejemplo '1-5', '3' o '6-').")
    start = int(m.group(1))
    if start < 1:
        raise PdfError("El número de página inicial debe ser mayor o igual que 1.")
    if start > total_pages:
        raise PdfError(f"El PDF solo tiene {total_pages} página(s); pediste desde la página {start}.")

    end_group = m.group(2)
    if end_group is None:
        end = start
    elif end_group == "":
        end = total_pages
    else:
        end = int(end_group)
        if end < start:
            raise PdfError(f"Rango de páginas inválido ({start}-{end}): la página final no puede ser menor que la inicial.")
        end = min(end, total_pages)

    capped = False
    if end - start + 1 > cap:
        end = start + cap - 1
        capped = True
    return start, end, capped


def format_pages(pages: tuple[str, ...], start: int, end: int) -> str:
    """Formatea las páginas `[start..end]` (1-indexed, inclusivo) con cabeceras `--- página N ---`."""
    blocks: list[str] = []
    for num in range(start, end + 1):
        body = pages[num - 1].strip() if 0 <= num - 1 < len(pages) else ""
        blocks.append(f"--- página {num} ---\n{body or '(página sin texto extraíble)'}")
    return "\n\n".join(blocks)


def _clean_worker_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONNOUSERSITE"] = "1"
    return env


def _worker_command(memory_mb: int, max_total_pages: int, max_extracted_chars: int) -> list[str]:
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        str(memory_mb),
        str(max_total_pages),
        str(max_extracted_chars),
    ]


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            # Terminación del subproceso PDF huérfano por PID exacto antes del fallback proc.kill()
            subprocess.run(  # nosec B603, B607
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass


def _attach_windows_memory_job(proc: subprocess.Popen[bytes], memory_mb: int) -> int | None:
    """Asigna un Windows Job Object con tope de memoria de proceso (best-effort; en POSIX no se usa)."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        job = int(kernel32.CreateJobObjectW(None, None))
        if not job:
            return None

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class _BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class _EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BASIC_LIMIT),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = _EXTENDED_LIMIT()
        # JOB_OBJECT_LIMIT_PROCESS_MEMORY (0x100) | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000)
        info.BasicLimitInformation.LimitFlags = 0x00000100 | 0x00002000
        info.ProcessMemoryLimit = memory_mb * 1024 * 1024
        # JobObjectExtendedLimitInformation = 9
        ok = kernel32.SetInformationJobObject(ctypes.c_void_p(job), 9, ctypes.byref(info), ctypes.sizeof(info))
        if ok:
            proc_handle = int(getattr(proc, "_handle", 0))
            if proc_handle:
                kernel32.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(proc_handle))
        return job
    except Exception:  # noqa: BLE001 - entorno sin permisos de Job Object (p. ej. contenedor anidado): sigue el resto de límites
        return None


def _close_windows_handle(handle: int | None) -> None:
    if sys.platform == "win32" and handle:
        try:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
        except (OSError, AttributeError):
            return


def extract_pdf(
    data: bytes,
    *,
    timeout_s: float | None = None,
    memory_mb: int | None = None,
    max_total_pages: int | None = None,
    max_extracted_chars: int = DEFAULT_PDF_MAX_EXTRACTED_CHARS,
) -> PdfDocument:
    """Extrae título y texto por página de un PDF en un subproceso aislado con límites de tiempo y memoria."""
    if not sniff_pdf(data):
        raise PdfError("El archivo no es un PDF válido (falta la firma %PDF-).")
    if not available():
        raise PdfUnavailable(INSTALL_HINT)

    timeout = pdf_timeout_from_env() if timeout_s is None else max(0.1, float(timeout_s))
    mem = pdf_memory_mb_from_env() if memory_mb is None else max(64, int(memory_mb))
    page_cap = pdf_max_total_pages_from_env() if max_total_pages is None else max(1, int(max_total_pages))
    cmd = _worker_command(mem, page_cap, max(10_000, int(max_extracted_chars)))

    popen_kw: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": tempfile.gettempdir(),
        "env": _clean_worker_env(),
    }
    if sys.platform != "win32":
        popen_kw["start_new_session"] = True
    else:
        # CREATE_NO_WINDOW para no parpadear consolas en Windows escritorio
        popen_kw["creationflags"] = 0x08000000

    job_handle: int | None = None
    try:
        # Ejecutable propio y script fijo del módulo (sin shell)
        proc: subprocess.Popen[bytes] = subprocess.Popen(cmd, **popen_kw)  # nosec B603
    except OSError as exc:
        raise PdfError(f"No se pudo lanzar el proceso aislado de lectura de PDF: {exc}") from exc

    try:
        job_handle = _attach_windows_memory_job(proc, mem)
        try:
            stdout_b, stderr_b = proc.communicate(input=data, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_process_tree(proc)
            raise PdfError(
                f"La extracción del PDF superó el tiempo máximo ({timeout:.1f}s) y se detuvo de forma segura."
            ) from exc
    finally:
        _close_windows_handle(job_handle)

    if stdout_b:
        try:
            payload = json.loads(stdout_b.decode("utf-8", errors="replace"))
        except ValueError:
            payload = None
    else:
        payload = None

    if isinstance(payload, dict) and payload.get("ok") is True:
        raw_pages = payload.get("pages")
        if not isinstance(raw_pages, list):
            raise PdfError("El PDF está dañado o no devolvió páginas válidas.")
        pages = tuple(str(p) for p in raw_pages)
        total_pages = int(payload.get("total_pages") or len(pages))
        if not any(p.strip() for p in pages):
            raise PdfError(
                f"El PDF ({total_pages} página(s)) no contiene texto extraíble "
                "(probablemente es un documento escaneado como imagen; OCR desactivado)."
            )
        return PdfDocument(
            title=str(payload.get("title") or "").strip(),
            pages=pages,
            total_pages=total_pages,
            pages_truncated=bool(payload.get("pages_truncated", False)),
        )

    if isinstance(payload, dict) and payload.get("ok") is False:
        code = str(payload.get("code") or "corrupt")
        message = str(payload.get("message") or "No se pudo leer el PDF.")
        if code == "missing_dep":
            raise PdfUnavailable(INSTALL_HINT)
        raise PdfError(message)

    rc = proc.returncode
    if rc in (-9, 137, -11, 139) or (sys.platform == "win32" and rc in (-1073741801, 3221225495, -1073741819)):
        raise PdfError(f"La extracción del PDF superó el límite de memoria ({mem} MB) y se detuvo de forma segura.")
    err_tail = stderr_b.decode("utf-8", errors="replace").strip()[-200:]
    if "MemoryError" in err_tail:
        raise PdfError(f"La extracción del PDF superó el límite de memoria ({mem} MB) y se detuvo de forma segura.")
    raise PdfError("El PDF está dañado o tiene un formato no válido y no se pudo leer.")


# --------------------------------------------------------------------------- proceso trabajador aislado
def _apply_posix_memory_limit(memory_mb: int) -> None:
    if sys.platform == "win32":
        return
    import resource

    limit_bytes = max(64, memory_mb) * 1024 * 1024
    for attr in ("RLIMIT_AS", "RLIMIT_DATA"):
        res_id = getattr(resource, attr, None)
        if res_id is None:
            continue
        try:
            soft, hard = resource.getrlimit(res_id)
            target = limit_bytes if hard in (-1, resource.RLIM_INFINITY) else min(limit_bytes, hard)
            resource.setrlimit(res_id, (target, hard))
            return
        except (OSError, ValueError):
            continue


def _worker_extract(data: bytes, max_total_pages: int, max_extracted_chars: int) -> dict[str, Any]:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError, PyPdfError
    except ImportError:
        return {"ok": False, "code": "missing_dep", "message": INSTALL_HINT}

    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            return {
                "ok": False,
                "code": "encrypted",
                "message": "El PDF está cifrado con contraseña y no se puede leer (PRAXEON no intenta descifrarlo).",
            }
        total_pages = len(reader.pages)
        if total_pages == 0:
            return {"ok": False, "code": "no_text", "message": "El PDF no contiene páginas legibles."}

        title = ""
        try:
            meta = reader.metadata
            if meta is not None and getattr(meta, "title", None):
                title = " ".join(str(meta.title).split())[:300]
        except Exception:  # noqa: BLE001 - metadatos rotos en un PDF no impiden extraer el texto de sus páginas
            title = ""

        limit_pages = min(total_pages, max_total_pages)
        pages: list[str] = []
        acc_chars = 0
        pages_truncated = total_pages > limit_pages
        for idx in range(limit_pages):
            raw_text = reader.pages[idx].extract_text() or ""
            clean = re.sub(r"[ \t\r\f\v]+", " ", raw_text)
            clean = re.sub(r"\n\s*\n+", "\n\n", re.sub(r" ?\n ?", "\n", clean)).strip()
            if acc_chars + len(clean) > max_extracted_chars:
                remaining = max(0, max_extracted_chars - acc_chars)
                pages.append(clean[:remaining])
                pages_truncated = True
                break
            pages.append(clean)
            acc_chars += len(clean)

        if not any(p.strip() for p in pages):
            return {
                "ok": False,
                "code": "no_text",
                "message": (
                    f"El PDF ({total_pages} página(s)) no contiene texto extraíble "
                    "(probablemente es un documento escaneado como imagen; OCR desactivado)."
                ),
            }
        return {
            "ok": True,
            "title": title,
            "pages": pages,
            "total_pages": total_pages,
            "pages_truncated": pages_truncated,
        }
    except MemoryError:
        return {
            "ok": False,
            "code": "memory",
            "message": "La extracción del PDF superó el límite de memoria permitido y se detuvo de forma segura.",
        }
    except (PdfReadError, PyPdfError, ValueError, KeyError, IndexError, TypeError, RecursionError, EOFError, OSError):
        return {
            "ok": False,
            "code": "corrupt",
            "message": "El PDF está dañado o tiene un formato no válido y no se pudo leer.",
        }
    except Exception:  # noqa: BLE001 - frontera con parser de PDF hostil: nunca filtrar trazas internas ni colgar el servidor
        return {
            "ok": False,
            "code": "corrupt",
            "message": "El PDF está dañado o tiene un formato no válido y no se pudo leer.",
        }


def _worker_main(argv: list[str]) -> int:
    try:
        memory_mb = int(argv[0]) if len(argv) > 0 else DEFAULT_PDF_MEMORY_MB
        max_total_pages = int(argv[1]) if len(argv) > 1 else DEFAULT_PDF_MAX_TOTAL_PAGES
        max_extracted_chars = int(argv[2]) if len(argv) > 2 else DEFAULT_PDF_MAX_EXTRACTED_CHARS
    except ValueError:
        memory_mb, max_total_pages, max_extracted_chars = (
            DEFAULT_PDF_MEMORY_MB, DEFAULT_PDF_MAX_TOTAL_PAGES, DEFAULT_PDF_MAX_EXTRACTED_CHARS,
        )
    _apply_posix_memory_limit(memory_mb)
    data = sys.stdin.buffer.read()
    result = _worker_extract(data, max_total_pages, max_extracted_chars)
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    sys.stdout.flush()
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_worker_main(sys.argv[1:]))
