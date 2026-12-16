"""Firmware import job: fetch a vendor release from URLs and register it."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

import httpx

from ... import db
from ...security import egress, signing
from ...services import audit, firmware, webhooks
from ...util import versions

MAX_MANIFEST_BYTES = 64 * 1024
MAX_BINARY_BYTES = 32 * 1024 * 1024


class ImportError_(Exception):
    pass


def _get(url: str, max_bytes: int) -> bytes:
    try:
        response = egress.fetch("GET", url, timeout=20, max_bytes=max_bytes + 1)
    except egress.EgressDenied as exc:
        raise ImportError_(f"URL rejected: {exc}") from exc
    except httpx.HTTPError as exc:
        raise ImportError_(f"download failed: {exc.__class__.__name__}") from exc
    if response.status_code != 200:
        raise ImportError_(f"download failed with HTTP {response.status_code}")
    if len(response.content) > max_bytes:
        raise ImportError_("download is too large")
    return response.content


def _verify(manifest: dict[str, Any], signature: str, blob: bytes) -> str:
    if manifest.get("channel") not in firmware.ALLOWED_CHANNELS:
        raise ImportError_("channel is not allowed")
    if not versions.is_valid(str(manifest.get("version", ""))):
        raise ImportError_("manifest version is invalid")
    try:
        key_id = signing.verify_manifest_signature(manifest, signature)
        signing.check_binary_matches(manifest, blob)
    except signing.SignatureError as exc:
        raise ImportError_(f"verification failed: {exc}") from exc
    return key_id


def run(conn: sqlite3.Connection, job: dict[str, Any]) -> dict[str, Any]:
    params = db.loads(job["params"], {})
    try:
        manifest_raw = _get(params["manifest_url"], MAX_MANIFEST_BYTES)
        try:
            manifest = signing.check_manifest_fields(json.loads(manifest_raw))
        except (ValueError, signing.SignatureError) as exc:
            raise ImportError_("manifest is not a valid firmware manifest") from exc
        blob = _get(params["binary_url"], MAX_BINARY_BYTES)
        key_id = _verify(manifest, params["signature"], blob)
    except ImportError_ as exc:
        raise RuntimeError(str(exc)) from exc
    row = firmware.register_image(conn, tenant_id=job["tenant_id"], manifest=manifest, signature=params["signature"],
                                  key_id=key_id, blob=blob, source="import", created_by=job["user_id"],
                                  notes=params.get("notes", ""))
    audit.record(conn, "firmware.imported", tenant_id=job["tenant_id"], actor_id=job["user_id"],
                 target_type="firmware", target_id=row["id"],
                 details={"model": row["model"], "version": row["version"]})
    webhooks.emit(conn, job["tenant_id"], "firmware.imported",
                  {"firmware_id": row["id"], "model": row["model"], "version": row["version"]})
    return {"result": {"firmware_id": row["id"], "model": row["model"], "version": row["version"]}}
