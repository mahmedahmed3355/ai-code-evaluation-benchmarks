"""Request bodies for the v2 API."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..util import validation

RoleName = Literal["viewer", "operator", "admin", "owner"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# Auth -----------------------------------------------------------------------

class LoginRequest(StrictModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class RefreshRequest(StrictModel):
    refresh_token: str = Field(min_length=10, max_length=4096)


class PasswordChangeRequest(StrictModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)


class PasswordResetRequest(StrictModel):
    email: str = Field(min_length=3, max_length=254)


class PasswordResetConfirm(StrictModel):
    token: str = Field(min_length=10, max_length=200)
    new_password: str = Field(min_length=1, max_length=256)


# Users ----------------------------------------------------------------------

class ProfileUpdate(BaseModel):
    # Profile fields the user can edit; extra keys are passed through to the
    # service layer so new preference fields work without a schema change.
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)
    name: str | None = Field(default=None, max_length=120)
    timezone: str | None = Field(default=None, max_length=64)
    locale: str | None = Field(default=None, max_length=16)


class UserUpdate(StrictModel):
    role: RoleName | None = None
    disabled: bool | None = None
    name: str | None = Field(default=None, max_length=120)


class InvitationCreate(StrictModel):
    email: str
    role: RoleName = "viewer"

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        return validation.validate_email(value)


class ApiKeyCreate(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    role: RoleName = "viewer"
    scopes: list[str] = Field(min_length=1, max_length=16)
    ttl_days: int | None = None


class InvitationAccept(StrictModel):
    token: str = Field(min_length=10, max_length=200)
    name: str = Field(default="", max_length=120)
    password: str = Field(min_length=1, max_length=256)


# Tenant ---------------------------------------------------------------------

class TenantSettingsUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    settings: dict[str, Any] | None = None


# Inventory ------------------------------------------------------------------

class SiteCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    address: str = Field(default="", max_length=300)
    timezone: str = Field(default="UTC", max_length=64)


class SiteUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    address: str | None = Field(default=None, max_length=300)
    timezone: str | None = Field(default=None, max_length=64)


class GroupCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)


class GroupUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)


class GroupMembers(StrictModel):
    device_ids: list[str] = Field(max_length=1000)


class DeviceCreate(StrictModel):
    serial: str = Field(min_length=1, max_length=validation.SERIAL_MAX_LEN)
    name: str = Field(min_length=1, max_length=120)
    model: str = Field(min_length=2, max_length=24)
    site_id: str | None = None
    group_id: str | None = None
    parent_id: str | None = None
    tags: list[str] = Field(default_factory=list, max_length=16)

    @field_validator("serial")
    @classmethod
    def _serial(cls, value: str) -> str:
        return validation.validate_serial(value)

    @field_validator("model")
    @classmethod
    def _model(cls, value: str) -> str:
        return validation.validate_model(value)


class DeviceUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    site_id: str | None = None
    group_id: str | None = None
    status: Literal["provisioned", "online", "offline", "maintenance", "retired"] | None = None
    tags: list[str] | None = Field(default=None, max_length=16)
    parent_id: str | None = None


class DeviceCommandCreate(StrictModel):
    command: str = Field(min_length=1, max_length=40)
    args: dict[str, Any] = Field(default_factory=dict)


class DeviceConfig(StrictModel):
    config: dict[str, Any]


# Alerts ---------------------------------------------------------------------

class AlertRuleCreate(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    metric: str
    op: Literal[">", ">=", "<", "<=", "==", "!="]
    threshold: float
    severity: Literal["info", "warning", "critical"] = "warning"
    enabled: bool = True


class AlertRuleUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    metric: str | None = None
    op: Literal[">", ">=", "<", "<=", "==", "!="] | None = None
    threshold: float | None = None
    severity: Literal["info", "warning", "critical"] | None = None
    enabled: bool | None = None


# Firmware / OTA -------------------------------------------------------------

class FirmwareImport(StrictModel):
    manifest_url: str = Field(min_length=8, max_length=2000)
    binary_url: str = Field(min_length=8, max_length=2000)
    signature: str = Field(min_length=10, max_length=200)
    notes: str = Field(default="", max_length=500)


class RolloutCreate(StrictModel):
    firmware_id: str
    name: str = Field(min_length=1, max_length=120)
    device_ids: list[str] | None = Field(default=None, max_length=1000)
    group_id: str | None = None


# Webhooks -------------------------------------------------------------------

class WebhookCreate(StrictModel):
    url: str = Field(min_length=8, max_length=2000)
    events: list[str] = Field(min_length=1, max_length=20)
    description: str = Field(default="", max_length=300)


class WebhookUpdate(StrictModel):
    url: str | None = Field(default=None, min_length=8, max_length=2000)
    events: list[str] | None = Field(default=None, min_length=1, max_length=20)
    description: str | None = Field(default=None, max_length=300)
    active: bool | None = None


# Exports & reports ------------------------------------------------------------

class ExportCreate(StrictModel):
    kind: Literal["devices", "telemetry", "alerts"]
    format: Literal["csv", "json"] = "csv"
    filters: dict[str, Any] = Field(default_factory=dict)
    compress: bool = False


class ExportShare(StrictModel):
    ttl_seconds: int = Field(default=3600, ge=60)


class ReportParams(StrictModel):
    metric: str
    group_by: Literal["device", "site", "model", "day"] = "device"
    order: Literal["avg_desc", "avg_asc", "samples_desc", "bucket"] = "bucket"
    hours: int = Field(default=24, ge=1, le=2160)
    tag: str | None = Field(default=None, max_length=32)
    limit: int = Field(default=100, ge=1, le=500)


class SavedReportCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    params: dict[str, Any]


# Billing --------------------------------------------------------------------

class CreditPurchase(StrictModel):
    pack: Literal["small", "medium", "large"]


class VoucherRedeem(StrictModel):
    code: str = Field(min_length=4, max_length=40)


# Audit ----------------------------------------------------------------------

class AuditAnnotate(StrictModel):
    note: str = Field(max_length=500)


# Platform admin ---------------------------------------------------------------

class TenantCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    slug: str
    plan: Literal["starter", "pro", "enterprise"] = "starter"
    owner_email: str
    owner_password: str = Field(min_length=1, max_length=256)
    owner_name: str = Field(default="", max_length=120)

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str) -> str:
        return validation.validate_slug(value)

    @field_validator("owner_email")
    @classmethod
    def _email(cls, value: str) -> str:
        return validation.validate_email(value)


class TenantAdminUpdate(StrictModel):
    plan: Literal["starter", "pro", "enterprise"] | None = None
    device_limit: int | None = Field(default=None, ge=0, le=1_000_000)
    clear_device_limit: bool = False
    credits_delta: int | None = Field(default=None, ge=-1_000_000, le=1_000_000)
    disabled: bool | None = None


class ImpersonateRequest(StrictModel):
    user_id: str
    reason: str = Field(min_length=5, max_length=300)


class VoucherCreate(StrictModel):
    credits: int = Field(ge=1, le=100000)
