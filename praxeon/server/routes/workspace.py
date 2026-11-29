"""Workspace del proyecto: consultar, elegir, explorar carpetas, gestionar recientes y acceder a sus archivos."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from praxeon import attachments, vision, workspace_files, workspace_store
from praxeon.server.auth_deps import get_current_tenant
from praxeon.server.remote_policy import is_remote_caller, require_local_only, resolve_workspace_for_request
from praxeon.server.schemas.common import APIResponse
from praxeon.server.services.auth_service import TenantContext

router = APIRouter(prefix="/v1/workspace", tags=["Workspace"])
attachments_router = APIRouter(prefix="/v1/workspace", tags=["Workspace"])

# Un adjunto se lee entero en memoria antes de guardarse (hasta PRAXEON_ATTACH_MAX_MB): se limitan las subidas simultáneas para acotar la memoria
_ATTACH_UPLOADS = asyncio.Semaphore(4)


class SelectWorkspaceRequest(BaseModel):
    path: str = Field(..., min_length=1, description="Carpeta que será el workspace por defecto")


class ForgetWorkspaceRequest(BaseModel):
    path: str = Field(..., min_length=1)


class PinWorkspaceRequest(BaseModel):
    path: str = Field(..., min_length=1)
    pinned: bool = True


class AliasWorkspaceRequest(BaseModel):
    path: str = Field(..., min_length=1)
    alias: str = Field("", description="Nombre corto; vacío lo quita")


class SaveFileRequest(BaseModel):
    path: str = Field(..., min_length=1, description="Ruta relativa al workspace")
    content: str
    etag: str | None = Field(None, description="etag leído; si ya no coincide se devuelve 409")
    encoding: str = Field("utf-8", description="Codificación con la que se leyó (se conserva al guardar)")


class CreateEntryRequest(BaseModel):
    path: str = Field(..., min_length=1, description="Ruta relativa del archivo o carpeta nuevos")
    kind: str = Field(..., pattern="^(file|dir)$")


class RenameEntryRequest(BaseModel):
    path: str = Field(..., min_length=1)
    new_path: str = Field(..., min_length=1)


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, workspace_files.WorkspaceFileNotFound):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, workspace_files.WorkspaceTooLarge):
        return HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc))
    if isinstance(exc, (workspace_files.WorkspaceConflict, workspace_files.WorkspaceExists)):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("", response_model=APIResponse[dict[str, Any]])
def get_workspace() -> APIResponse[dict[str, Any]]:
    """Workspace en uso, de dónde sale (elegido / variable de entorno / autodetectado) y los conocidos."""
    return APIResponse(data=workspace_store.describe_workspace())


@router.get("/known", response_model=APIResponse[list[dict[str, Any]]])
def list_known_workspaces() -> APIResponse[list[dict[str, Any]]]:
    """Lista de solo lectura de todos los workspaces conocidos (favoritos, recientes y activo) sin explorar el disco."""
    return APIResponse(data=workspace_store.list_known_workspaces())


@router.put("", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def select_workspace(req: SelectWorkspaceRequest) -> APIResponse[dict[str, Any]]:
    """Fija el workspace por defecto de las nuevas misiones."""
    try:
        workspace_store.select_workspace(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return APIResponse(data=workspace_store.describe_workspace())


@router.delete("", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def clear_workspace() -> APIResponse[dict[str, Any]]:
    """Quita la elección y vuelve a la detección automática."""
    workspace_store.clear_selection()
    return APIResponse(data=workspace_store.describe_workspace())


@router.post("/forget", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def forget_workspace(req: ForgetWorkspaceRequest) -> APIResponse[dict[str, Any]]:
    """Quita una carpeta de la lista de recientes."""
    workspace_store.forget_recent(req.path)
    return APIResponse(data=workspace_store.describe_workspace())


@router.post("/pin", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def pin_workspace(req: PinWorkspaceRequest) -> APIResponse[dict[str, Any]]:
    """Fija (o quita) un workspace como favorito para el acceso rápido Alt+1…9. Fijar uno nuevo lo añade sin elegirlo."""
    try:
        workspace_store.pin_workspace(req.path, req.pinned)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return APIResponse(data=workspace_store.describe_workspace())


@router.post("/alias", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def alias_workspace(req: AliasWorkspaceRequest) -> APIResponse[dict[str, Any]]:
    """Pone o quita un nombre corto a un workspace de la lista."""
    try:
        workspace_store.set_alias(req.path, req.alias)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return APIResponse(data=workspace_store.describe_workspace())


@router.get("/validate", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def validate_workspace(path: str) -> APIResponse[dict[str, Any]]:
    """Comprueba si una ruta escrita a mano es una carpeta utilizable."""
    norm, reason = workspace_store.validate_directory(path)
    return APIResponse(
        data={
            "path": norm,
            "valid": reason is None,
            "reason": reason,
            "hints": workspace_store.project_hints(norm) if reason is None else [],
        }
    )


@router.get("/browse", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def browse_workspace(path: str | None = None, show_hidden: bool = False) -> APIResponse[dict[str, Any]]:
    """Subcarpetas de una ruta, para elegir el workspace sin escribir rutas."""
    try:
        return APIResponse(data=workspace_store.browse_directory(path, show_hidden=show_hidden))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


# --- FE-001: árbol de archivos del workspace activo ---------------------------------------


@router.get("/tree", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def workspace_tree(path: str = "", show_hidden: bool = False) -> APIResponse[dict[str, Any]]:
    """Entradas de una carpeta del workspace (carga perezosa, carpetas primero)."""
    try:
        return APIResponse(data=workspace_files.list_tree(path, show_hidden=show_hidden))
    except workspace_files.WorkspacePathError as exc:
        raise _http_error(exc) from exc


# --- FE-003: visor y editor de archivos ---------------------------------------------------


@router.get("/file", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def read_workspace_file(path: str) -> APIResponse[dict[str, Any]]:
    """Contenido de texto y etag de un archivo; los binarios devuelven solo metadatos."""
    try:
        return APIResponse(data=workspace_files.read_file(path))
    except workspace_files.WorkspacePathError as exc:
        raise _http_error(exc) from exc


@router.get("/file/raw", dependencies=[Depends(require_local_only)])
def raw_workspace_file(path: str) -> FileResponse:
    """Bytes del archivo con su Content-Type (PDF, imágenes) para previsualizar."""
    try:
        target, mime = workspace_files.read_raw(path)
    except workspace_files.WorkspacePathError as exc:
        raise _http_error(exc) from exc
    return FileResponse(target, media_type=mime, headers={"X-Content-Type-Options": "nosniff"})


@router.put("/file", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def save_workspace_file(req: SaveFileRequest) -> APIResponse[dict[str, Any]]:
    """Guarda el archivo de forma atómica; 409 si cambió en disco desde la lectura."""
    try:
        return APIResponse(data=workspace_files.write_file(req.path, req.content, req.etag, req.encoding))
    except workspace_files.WorkspaceConflict as exc:
        raise _http_error(exc) from exc
    except workspace_files.WorkspacePathError as exc:
        raise _http_error(exc) from exc


# --- gestión: crear, renombrar y eliminar archivos y carpetas -------------------------------------------------------


def _manage(action: Callable[..., Any], *args: Any) -> APIResponse[dict[str, Any]]:
    try:
        return APIResponse(data=action(*args))
    except (workspace_files.WorkspacePathError, workspace_files.WorkspaceExists, workspace_files.WorkspaceConflict) as exc:
        raise _http_error(exc) from exc
    except OSError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"No se pudo completar la operación: {exc}") from exc


@router.post("/entry", response_model=APIResponse[dict[str, Any]], status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_local_only)])
def create_workspace_entry(req: CreateEntryRequest) -> APIResponse[dict[str, Any]]:
    """Crea un archivo vacío o una carpeta (409 si ya existe)."""
    return _manage(workspace_files.create_entry, req.path, req.kind)


@router.patch("/entry", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def rename_workspace_entry(req: RenameEntryRequest) -> APIResponse[dict[str, Any]]:
    """Renombra o mueve dentro del workspace (409 si el destino existe)."""
    return _manage(workspace_files.rename_entry, req.path, req.new_path)


@router.delete("/entry", response_model=APIResponse[dict[str, Any]], dependencies=[Depends(require_local_only)])
def delete_workspace_entry(path: str) -> APIResponse[dict[str, Any]]:
    """Elimina un archivo o una carpeta con todo su contenido. No se puede deshacer."""
    return _manage(workspace_files.delete_entry, path)


@router.get("/attachments/vision", response_model=APIResponse[dict[str, Any]])
def attachment_vision(provider: str = "", model: str = "", base_url: str = "") -> APIResponse[dict[str, Any]]:
    """¿Admite imágenes este proveedor/modelo? ¿Saldrían de la máquina? ¿Está Pillow? (para avisar en la interfaz antes de enviar)."""
    from praxeon.agent_llm import PROVIDER_PRESETS

    prov = provider.lower().strip()
    return APIResponse(data=vision.capability(prov, model or PROVIDER_PRESETS.get(prov, {}).get("default_model"), base_url or None))


@router.get("/attachments/limits", response_model=APIResponse[dict[str, Any]])
def attachment_limits() -> APIResponse[dict[str, Any]]:
    """Límites de los adjuntos del chat (tamaño por archivo y archivos por mensaje)."""
    return APIResponse(data=attachments.limits())


@attachments_router.post("/attachments", response_model=APIResponse[dict[str, Any]], status_code=status.HTTP_201_CREATED)
async def upload_attachment(
    request: Request,
    session: str = "",
    name: str = "",
    workspace: str | None = None,
    tenant: TenantContext = Depends(get_current_tenant),
) -> APIResponse[dict[str, Any]]:
    """Guarda un adjunto del chat (cuerpo = bytes en bruto) en `.praxeon/attachments/<sesión>/`. El nombre se sanea en el servidor."""
    remote = is_remote_caller(request, tenant)
    resolved_ws = resolve_workspace_for_request(
        workspace,
        is_remote=remote,
        required_for_remote=True,
        require_known_always=bool(workspace),
    )
    target_root = Path(resolved_ws) if resolved_ws else None

    limit = attachments.limits()["max_file_bytes"]
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise _http_error(workspace_files.WorkspaceTooLarge(f"El archivo supera el límite de {limit // (1024 * 1024)} MB."))
    async with _ATTACH_UPLOADS:
        chunks, received = [], 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > limit:
                raise _http_error(workspace_files.WorkspaceTooLarge(f"El archivo supera el límite de {limit // (1024 * 1024)} MB."))
            chunks.append(chunk)
        try:
            return _manage(attachments.save_attachment, session, name, chunks, target_root)
        except vision.VisionUnavailable as exc:
            raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(exc)) from exc
        except vision.ImageError as exc:
            raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=str(exc)) from exc


@router.post("/upload", response_model=APIResponse[dict[str, Any]], status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_local_only)])
async def upload_workspace_file(request: Request, path: str, overwrite: bool = False) -> APIResponse[dict[str, Any]]:
    """Sube un archivo (cuerpo = bytes en bruto) a `path`, creando las carpetas que falten. 409 si existe y no se sobrescribe."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > workspace_files.MAX_UPLOAD_BYTES:
        raise _http_error(workspace_files.WorkspaceTooLarge(f"El archivo supera el límite de {workspace_files.MAX_UPLOAD_BYTES // (1024 * 1024)} MB."))
    chunks, received = [], 0
    async for chunk in request.stream():           # se corta en cuanto pasa del límite, aunque no declare Content-Length
        received += len(chunk)
        if received > workspace_files.MAX_UPLOAD_BYTES:
            raise _http_error(workspace_files.WorkspaceTooLarge(f"El archivo supera el límite de {workspace_files.MAX_UPLOAD_BYTES // (1024 * 1024)} MB."))
        chunks.append(chunk)
    return _manage(workspace_files.save_upload, path, chunks, overwrite)
