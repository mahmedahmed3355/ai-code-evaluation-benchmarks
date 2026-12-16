"""Shared service-layer types: principals, roles and errors."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ROLES = ("viewer", "operator", "admin", "owner")
ROLE_RANK = {name: index for index, name in enumerate(ROLES)}


class ServiceError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, detail: str = "", **extra: Any) -> None:
        super().__init__(detail)
        self.detail = detail or self.code.replace("_", " ")
        self.extra = extra


class BadRequest(ServiceError):
    status_code = 400
    code = "bad_request"


class Unauthorized(ServiceError):
    status_code = 401
    code = "unauthorized"


class Forbidden(ServiceError):
    status_code = 403
    code = "forbidden"


class NotFound(ServiceError):
    status_code = 404
    code = "not_found"


class Conflict(ServiceError):
    status_code = 409
    code = "conflict"


class QuotaExceeded(ServiceError):
    status_code = 402
    code = "quota_exceeded"


class Unprocessable(ServiceError):
    status_code = 422
    code = "unprocessable"


@dataclass
class Principal:
    """The authenticated caller of a console API request."""

    user_id: str
    tenant_id: str
    email: str
    role: str
    is_platform_admin: bool = False
    actor_id: str | None = None  # set when a platform admin impersonates
    ip: str = ""
    via: str = "jwt"
    claims: dict[str, Any] = field(default_factory=dict)

    def has_role(self, minimum: str) -> bool:
        return ROLE_RANK.get(self.role, -1) >= ROLE_RANK[minimum]

    def require_role(self, minimum: str) -> None:
        if not self.has_role(minimum):
            raise Forbidden(f"requires {minimum} role")

    @property
    def audit_actor(self) -> str:
        return self.actor_id or self.user_id


@dataclass
class DevicePrincipal:
    """A device authenticated with its device token (device API only)."""

    device_id: str
    tenant_id: str
    serial: str
    model: str


def role_at_most(actor_role: str, target_role: str) -> bool:
    return ROLE_RANK.get(target_role, 99) <= ROLE_RANK.get(actor_role, -1)


def page_bounds(limit: int | None, offset: int | None, *, default: int, maximum: int) -> tuple[int, int]:
    """Validate pagination parameters. Raises Unprocessable when out of range."""
    if limit is None:
        limit = default
    if offset is None:
        offset = 0
    if limit < 1:
        raise Unprocessable("limit must be >= 1")
    if offset < 0:
        raise Unprocessable("offset must be >= 0")
    return limit, offset
