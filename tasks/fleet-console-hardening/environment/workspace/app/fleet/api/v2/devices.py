"""/api/v2/devices and device sub-resources"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from fastapi import APIRouter, Depends, File, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse

from ...config import get_settings
from ...schemas import models
from ...services import attachments, commands, devices, jobs, provisioning, telemetry
from ...services.common import Principal, Unprocessable
from ..deps import get_conn, get_principal, require_role

router = APIRouter(tags=["devices"])

MAX_YAML_BYTES = 256 * 1024


def etag_response(request: Request, payload: object) -> Response:
    """JSON response with an ETag.

    The ETag is the MD5 hex digest of the body. It is only a cache validator
    for the dashboard's polling (see docs/api.md, "Caching"), not a security
    control, and the legacy dashboard compares it against its own MD5.
    """
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    etag = '"' + hashlib.md5(body).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "private, max-age=0"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


async def _read_text_body(request: Request) -> str:
    raw = await request.body()
    if len(raw) > MAX_YAML_BYTES:
        raise Unprocessable("document is too large")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Unprocessable("document must be UTF-8") from exc


@router.get("/devices")
def list_devices(site_id: str | None = None, group_id: str | None = None, status: str | None = None,
                 tag: str | None = None, model: str | None = None, q: str | None = None,
                 limit: int | None = Query(default=None), offset: int | None = Query(default=None),
                 fields: str | None = Query(default=None, max_length=300),
                 principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    field_list = [f.strip() for f in fields.split(",") if f.strip()] if fields else None
    items = devices.list_devices(conn, principal.tenant_id, site_id=site_id, group_id=group_id, status=status,
                                 tag=tag, model=model, q=q, limit=limit, offset=offset, fields=field_list)
    return {"items": items}


@router.post("/devices", status_code=201)
def create_device(body: models.DeviceCreate, principal: Principal = Depends(require_role("operator")),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return devices.create_device(conn, principal, serial=body.serial, name=body.name, model=body.model,
                                 site_id=body.site_id, group_id=body.group_id, tags=body.tags,
                                 parent_id=body.parent_id)


@router.post("/devices/bulk", status_code=202)
async def bulk_provision(request: Request, principal: Principal = Depends(require_role("operator")),
                         conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    text = await _read_text_body(request)
    provisioning.parse_manifest(text)  # reject obviously broken manifests early
    job = jobs.enqueue(conn, "bulk_provision", tenant_id=principal.tenant_id, user_id=principal.user_id,
                       params={"manifest": text})
    return jobs.present(job)


@router.get("/devices/{device_id}")
def get_device(device_id: str, principal: Principal = Depends(get_principal),
               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return devices.present(devices.get_device(conn, principal.tenant_id, device_id))


@router.patch("/devices/{device_id}")
def update_device(device_id: str, body: models.DeviceUpdate, principal: Principal = Depends(require_role("operator")),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return devices.update_device(conn, principal, device_id, body.model_dump(exclude_unset=True))


@router.delete("/devices/{device_id}", status_code=204)
def delete_device(device_id: str, principal: Principal = Depends(require_role("admin")),
                  conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    devices.delete_device(conn, principal, device_id)
    return Response(status_code=204)


@router.post("/devices/{device_id}/token")
def rotate_token(device_id: str, principal: Principal = Depends(require_role("operator")),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return devices.rotate_token(conn, principal, device_id)


@router.get("/devices/{device_id}/telemetry")
def device_telemetry(device_id: str, request: Request, metric: str | None = None, since: str | None = None,
                     limit: int | None = Query(default=None), offset: int | None = Query(default=None),
                     principal: Principal = Depends(get_principal),
                     conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    points = telemetry.device_telemetry(conn, principal.tenant_id, device_id, metric=metric, since=since,
                                        limit=limit, offset=offset)
    return etag_response(request, {"device_id": device_id, "items": points})


@router.get("/devices/{device_id}/config")
def get_config(device_id: str, principal: Principal = Depends(get_principal),
               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return devices.get_config(conn, principal.tenant_id, device_id)


@router.put("/devices/{device_id}/config")
def put_config(device_id: str, body: models.DeviceConfig, principal: Principal = Depends(require_role("operator")),
               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return devices.put_config(conn, principal, device_id, body.config)


@router.post("/devices/{device_id}/config/import")
async def import_config(device_id: str, request: Request, principal: Principal = Depends(require_role("operator")),
                        conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    text = await _read_text_body(request)
    return devices.import_config_yaml(conn, principal, device_id, text)


@router.get("/devices/{device_id}/attachments")
def list_attachments(device_id: str, principal: Principal = Depends(get_principal),
                     conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": attachments.list_attachments(conn, principal.tenant_id, device_id)}


@router.post("/devices/{device_id}/attachments", status_code=201)
async def upload_attachment(device_id: str, file: UploadFile = File(...),
                            principal: Principal = Depends(require_role("operator")),
                            conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    data = await file.read(get_settings().max_upload_bytes + 1)
    return attachments.upload(conn, principal, device_id, file.filename or "file", file.content_type, data)


@router.post("/devices/{device_id}/attachments/archive", status_code=201)
async def upload_archive(device_id: str, file: UploadFile = File(...),
                         principal: Principal = Depends(require_role("operator")),
                         conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    data = await file.read(get_settings().max_upload_bytes + 1)
    return {"items": attachments.import_archive(conn, principal, device_id, data)}


@router.get("/devices/{device_id}/attachments/{attachment_id}")
def download_attachment(device_id: str, attachment_id: str, principal: Principal = Depends(get_principal),
                        conn: sqlite3.Connection = Depends(get_conn)) -> FileResponse:
    row = attachments.get_attachment(conn, principal.tenant_id, device_id, attachment_id)
    return FileResponse(attachments.attachment_path(row), media_type=row["content_type"], filename=row["filename"])


@router.delete("/devices/{device_id}/attachments/{attachment_id}", status_code=204)
def delete_attachment(device_id: str, attachment_id: str, principal: Principal = Depends(require_role("operator")),
                      conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    attachments.delete(conn, principal, device_id, attachment_id)
    return Response(status_code=204)


@router.get("/devices/{device_id}/commands")
def list_commands(device_id: str, principal: Principal = Depends(get_principal),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": commands.list_commands(conn, principal.tenant_id, device_id)}


@router.post("/devices/{device_id}/commands", status_code=201)
def queue_command(device_id: str, body: models.DeviceCommandCreate,
                  principal: Principal = Depends(require_role("operator")),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return commands.queue_command(conn, principal, device_id, body.command, body.args)


@router.get("/devices/{device_id}/commands/{command_id}")
def get_command(device_id: str, command_id: str, principal: Principal = Depends(get_principal),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return commands.present(commands.get_command(conn, principal.tenant_id, device_id, command_id))


@router.post("/devices/{device_id}/commands/{command_id}/cancel")
def cancel_command(device_id: str, command_id: str, principal: Principal = Depends(require_role("operator")),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return commands.cancel_command(conn, principal, device_id, command_id)
