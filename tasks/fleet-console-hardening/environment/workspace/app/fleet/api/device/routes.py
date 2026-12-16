"""/device/v1 - API used by device firmware (authenticated with X-Device-Token)."""
from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from ...services import commands, devices, firmware, ota, telemetry
from ...services.common import DevicePrincipal
from ..deps import get_conn, get_device_principal

router = APIRouter(prefix="/device/v1", tags=["device-api"])


class CheckinBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    fw_version: str | None = Field(default=None, max_length=40)
    status: str | None = Field(default=None, max_length=20)


class TelemetryPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: str | None = Field(default=None, max_length=40)  # gateways reporting for child devices
    metric: str = Field(max_length=32)
    value: float
    ts: str | None = Field(default=None, max_length=40)


class TelemetryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    points: list[TelemetryPoint] = Field(max_length=500)


class UpdateStatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str


@router.post("/checkin")
def checkin(body: CheckinBody, device: DevicePrincipal = Depends(get_device_principal),
            conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return devices.checkin(conn, device, body.fw_version, body.status)


@router.post("/telemetry", status_code=202)
def ingest(body: TelemetryBody, device: DevicePrincipal = Depends(get_device_principal),
           conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    points: list[dict[str, Any]] = [p.model_dump() for p in body.points]
    return telemetry.ingest(conn, device, points)


@router.get("/config")
def get_config(device: DevicePrincipal = Depends(get_device_principal),
               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return devices.get_config(conn, device.tenant_id, device.device_id)


@router.get("/update", response_model=None)
def check_update(device: DevicePrincipal = Depends(get_device_principal),
                 conn: sqlite3.Connection = Depends(get_conn)) -> Response | dict:
    update = ota.pending_update(conn, device)
    if update is None:
        return Response(status_code=204)
    return update


@router.post("/updates/{update_id}/status")
def update_status(update_id: str, body: UpdateStatusBody, device: DevicePrincipal = Depends(get_device_principal),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return ota.report_status(conn, device, update_id, body.status)


@router.get("/firmware/{firmware_id}")
def download_firmware(firmware_id: str, device: DevicePrincipal = Depends(get_device_principal),
                      conn: sqlite3.Connection = Depends(get_conn)) -> FileResponse:
    image = ota.device_may_download(conn, device, firmware_id)
    return FileResponse(firmware.blob_path(image), media_type="application/octet-stream")


class CommandResultBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    output: str | None = Field(default=None, max_length=20000)


@router.get("/commands")
def fetch_commands(device: DevicePrincipal = Depends(get_device_principal),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": commands.fetch_for_device(conn, device)}


@router.post("/commands/{command_id}/result")
def command_result(command_id: str, body: CommandResultBody, device: DevicePrincipal = Depends(get_device_principal),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return commands.report_result(conn, device, command_id, body.status, body.output)
