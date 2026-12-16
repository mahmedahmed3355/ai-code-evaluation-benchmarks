"""/api/v1 - legacy API kept for the old dashboard and customer scripts.

v1 responses use ``{"data": ..., "meta": ...}`` envelopes and page-based
pagination. New features are only added to v2.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ... import db
from ...config import get_settings
from ...services import auth_service, devices, exports, ota, telemetry, tenants, users
from ...services.common import Principal, Unprocessable
from ...util import validation
from ..deps import client_ip, get_conn, legacy_platform_admin, legacy_principal, legacy_require_role

router = APIRouter(prefix="/api/v1", tags=["v1-legacy"])


class TokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=254)
    password: str = Field(max_length=256)


class LegacyDeviceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    serial: str = Field(min_length=1, max_length=validation.SERIAL_MAX_LEN)
    name: str = Field(min_length=1, max_length=120)
    model: str = Field(min_length=2, max_length=24)
    site_id: str | None = None

    @field_validator("serial")
    @classmethod
    def _serial(cls, value: str) -> str:
        return validation.validate_serial(value)


class LegacyProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=120)
    timezone: str | None = Field(default=None, max_length=64)


class LegacyRollout(BaseModel):
    model_config = ConfigDict(extra="forbid")
    firmware_id: str
    device_ids: list[str] = Field(min_length=1, max_length=1000)
    name: str = Field(default="legacy rollout", max_length=120)


class LegacyTenantUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan: str | None = None
    device_limit: int | None = Field(default=None, ge=0)
    credits_delta: int | None = None


def envelope(data: Any, **meta: Any) -> dict[str, Any]:
    return {"data": data, "meta": meta}


def _page(page: int, per_page: int) -> tuple[int, int]:
    maximum = get_settings().max_page_size
    if page < 1:
        raise Unprocessable("page must be >= 1")
    if per_page < 1 or per_page > maximum:
        raise Unprocessable(f"per_page must be between 1 and {maximum}")
    return per_page, (page - 1) * per_page


@router.post("/auth/token")
def token(body: TokenRequest, request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    pair = auth_service.login(conn, body.username, body.password, ip=client_ip(request),
                              user_agent=request.headers.get("user-agent", ""))
    return {"access_token": pair["access_token"], "token_type": "bearer", "expires_in": pair["expires_in"]}


@router.get("/devices")
def list_devices(page: int = 1, per_page: int = 50, site_id: str | None = None,
                 principal: Principal = Depends(legacy_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    limit, offset = _page(page, per_page)
    items = devices.list_devices(conn, principal.tenant_id, site_id=site_id, limit=limit, offset=offset)
    return envelope(items, page=page, per_page=per_page)


@router.get("/devices/{device_id}")
def get_device(device_id: str, principal: Principal = Depends(legacy_principal),
               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return envelope(devices.present(devices.get_device(conn, principal.tenant_id, device_id)))


@router.post("/devices", status_code=201)
def create_device(body: LegacyDeviceCreate, principal: Principal = Depends(legacy_require_role("operator")),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return envelope(devices.create_device(conn, principal, serial=body.serial, name=body.name, model=body.model,
                                          site_id=body.site_id, source="api-v1"))


@router.get("/alerts")
def list_alerts(page: int = 1, per_page: int = 50, principal: Principal = Depends(legacy_principal),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    limit, offset = _page(page, per_page)
    return envelope(telemetry.list_alerts(conn, principal.tenant_id, limit=limit, offset=offset),
                    page=page, per_page=per_page)


@router.put("/profile")
def update_profile(body: LegacyProfile, principal: Principal = Depends(legacy_principal),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return envelope(users.update_profile(conn, principal, body.model_dump(exclude_unset=True)))


@router.get("/exports/files/{name:path}")
def legacy_export_download(name: str, principal: Principal = Depends(legacy_require_role("operator"))) -> FileResponse:
    path = exports.legacy_export_file(principal.tenant_id, name)
    return FileResponse(path, filename=path.name)


@router.post("/ota/rollouts", status_code=201)
def legacy_rollout(body: LegacyRollout, principal: Principal = Depends(legacy_require_role("admin")),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    rollout = ota.create_rollout(conn, principal, firmware_id=body.firmware_id, name=body.name,
                                 device_ids=body.device_ids)
    return envelope(rollout)


@router.get("/admin/tenants")
def admin_tenants(principal: Principal = Depends(legacy_platform_admin),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return envelope(tenants.list_tenants(conn, limit=200))


@router.patch("/admin/tenants/{tenant_id}")
def admin_update_tenant(tenant_id: str, body: LegacyTenantUpdate, principal: Principal = Depends(legacy_platform_admin),
                        conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return envelope(tenants.admin_update(conn, principal, tenant_id, plan=body.plan, device_limit=body.device_limit,
                                         credits_delta=body.credits_delta))


@router.get("/admin/users")
def admin_find_user(email: str = Query(min_length=3), principal: Principal = Depends(legacy_platform_admin),
                    conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    user = db.fetch_one(conn, "SELECT * FROM users WHERE email = ?", (email.strip().lower(),))
    return envelope(users.present(user) if user else None)
