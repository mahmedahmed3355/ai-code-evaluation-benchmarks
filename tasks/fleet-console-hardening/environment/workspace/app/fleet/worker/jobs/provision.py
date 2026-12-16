"""Bulk provisioning job (YAML manifest uploaded through the API or the CLI)."""
from __future__ import annotations

import sqlite3
from typing import Any

from ... import db
from ...services import auth_service, provisioning
from ...services.common import Forbidden


def run(conn: sqlite3.Connection, job: dict[str, Any]) -> dict[str, Any]:
    params = db.loads(job["params"], {})
    user = auth_service.get_user(conn, job["user_id"]) if job["user_id"] else None
    if user is None or user["disabled"] or user["tenant_id"] != job["tenant_id"]:
        raise Forbidden("the requesting user is no longer allowed to provision devices")
    principal = auth_service.principal_for_user(user, via="worker")
    principal.require_role("operator")
    document = provisioning.parse_manifest(params["manifest"])
    outcome = provisioning.apply_manifest(conn, principal, document)
    return {"result": {"created": outcome["created"], "errors": outcome["errors"]}}
