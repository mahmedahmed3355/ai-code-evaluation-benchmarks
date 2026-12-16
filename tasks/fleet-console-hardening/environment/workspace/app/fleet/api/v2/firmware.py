"""/api/v2/firmware and /api/v2/ota"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile
from fastapi.responses import FileResponse

from ...schemas import models
from ...services import firmware, ota
from ...services.common import Principal, Unprocessable
from ..deps import get_conn, get_principal, require_role

router = APIRouter(tags=["firmware"])

MAX_FIRMWARE_BYTES = 32 * 1024 * 1024


@router.get("/firmware")
def list_firmware(model: str | None = None, principal: Principal = Depends(get_principal),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": firmware.list_images(conn, principal.tenant_id, model=model)}


@router.post("/firmware", status_code=201)
async def upload_firmware(file: UploadFile = File(...), manifest: str = Form(...), signature: str = Form(...),
                          notes: str = Form(default=""), principal: Principal = Depends(require_role("admin")),
                          conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    blob = await file.read(MAX_FIRMWARE_BYTES + 1)
    if len(blob) > MAX_FIRMWARE_BYTES:
        raise Unprocessable("firmware image is too large")
    return firmware.upload(conn, principal, manifest_text=manifest, signature=signature, blob=blob, notes=notes[:500])


@router.post("/firmware/import", status_code=202)
def import_firmware(body: models.FirmwareImport, principal: Principal = Depends(require_role("admin")),
                    conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return firmware.request_import(conn, principal, manifest_url=body.manifest_url, binary_url=body.binary_url,
                                   signature=body.signature, notes=body.notes)


@router.get("/firmware/{image_id}")
def get_firmware(image_id: str, principal: Principal = Depends(get_principal),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return firmware.present(firmware.get_image(conn, principal.tenant_id, image_id))


@router.get("/firmware/{image_id}/download")
def download_firmware(image_id: str, principal: Principal = Depends(require_role("operator")),
                      conn: sqlite3.Connection = Depends(get_conn)) -> FileResponse:
    image = firmware.get_image(conn, principal.tenant_id, image_id)
    return FileResponse(firmware.blob_path(image), media_type="application/octet-stream",
                        filename=f"{image['model']}-{image['version']}.bin")


@router.delete("/firmware/{image_id}", status_code=204)
def delete_firmware(image_id: str, principal: Principal = Depends(require_role("admin")),
                    conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    firmware.delete_image(conn, principal, image_id)
    return Response(status_code=204)


@router.get("/ota/rollouts")
def list_rollouts(principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": ota.list_rollouts(conn, principal.tenant_id)}


@router.post("/ota/rollouts", status_code=201)
def create_rollout(body: models.RolloutCreate, principal: Principal = Depends(require_role("admin")),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return ota.create_rollout(conn, principal, firmware_id=body.firmware_id, name=body.name,
                              device_ids=body.device_ids, group_id=body.group_id)


@router.get("/ota/rollouts/{rollout_id}")
def get_rollout(rollout_id: str, principal: Principal = Depends(get_principal),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return ota.get_rollout(conn, principal.tenant_id, rollout_id)


@router.post("/ota/rollouts/{rollout_id}/cancel")
def cancel_rollout(rollout_id: str, principal: Principal = Depends(require_role("admin")),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return ota.cancel_rollout(conn, principal, rollout_id)
