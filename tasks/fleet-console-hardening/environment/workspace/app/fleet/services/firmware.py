"""Firmware image registry.

Images are either vendor releases synchronised from the vendor mirror
(``tenant_id`` NULL, visible to every tenant) or images uploaded/imported
by a tenant. Every image must carry a manifest signed by a trusted vendor
key and the binary must match the manifest.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .. import db
from ..config import get_settings
from ..security import egress, signing
from ..util import versions
from . import audit, jobs
from .common import Conflict, NotFound, Principal, Unprocessable

ALLOWED_CHANNELS = ("stable", "beta")


def present(image: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": image["id"],
        "vendor": image["tenant_id"] is None,
        "model": image["model"],
        "version": image["version"],
        "channel": image["channel"],
        "size": image["size"],
        "sha256": image["sha256"],
        "key_id": image["key_id"],
        "manifest": db.loads(image["manifest"], {}),
        "signature": image["signature"],
        "notes": image["notes"],
        "source": image["source"],
        "created_at": image["created_at"],
    }


def list_images(conn: sqlite3.Connection, tenant_id: str, *, model: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM firmware_images WHERE (tenant_id = ? OR tenant_id IS NULL)"
    params: list[Any] = [tenant_id]
    if model:
        sql += " AND model = ?"
        params.append(model)
    rows = db.fetch_all(conn, sql, params)
    rows.sort(key=lambda r: (r["model"], versions.Version.parse(r["version"])), reverse=True)
    return [present(r) for r in rows]


def get_image(conn: sqlite3.Connection, tenant_id: str, image_id: str) -> dict[str, Any]:
    row = db.fetch_one(conn, "SELECT * FROM firmware_images WHERE id = ?", (image_id,))
    if row is None:
        raise NotFound("firmware image not found")
    return row


def blob_path(image: dict[str, Any]) -> Path:
    return get_settings().firmware_dir / image["blob_path"]


def parse_manifest(text: str | bytes) -> dict[str, Any]:
    try:
        manifest = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise Unprocessable("manifest is not valid JSON") from exc
    try:
        return signing.check_manifest_fields(manifest)
    except signing.SignatureError as exc:
        raise Unprocessable(str(exc)) from exc


def verify_release(manifest: dict[str, Any], signature_b64: str, blob: bytes) -> str:
    """Full verification of a release. Returns the signing key id."""
    if manifest.get("channel") not in ALLOWED_CHANNELS:
        raise Unprocessable(f"channel must be one of {', '.join(ALLOWED_CHANNELS)}")
    if not versions.is_valid(str(manifest.get("version", ""))):
        raise Unprocessable("manifest version is not a valid MAJOR.MINOR.PATCH version")
    try:
        key_id = signing.verify_manifest_signature(manifest, signature_b64)
        signing.check_binary_matches(manifest, blob)
    except signing.SignatureError as exc:
        raise Unprocessable(f"firmware rejected: {exc}") from exc
    return key_id


def register_image(conn: sqlite3.Connection, *, tenant_id: str | None, manifest: dict[str, Any], signature: str,
                   key_id: str, blob: bytes, source: str, created_by: str | None, notes: str = "") -> dict[str, Any]:
    with db.transaction(conn, immediate=True):
        if tenant_id is None:
            clash = conn.execute(
                "SELECT id FROM firmware_images WHERE tenant_id IS NULL AND model = ? AND version = ?",
                (manifest["model"], manifest["version"]),
            ).fetchone()
        else:
            clash = conn.execute(
                "SELECT id FROM firmware_images WHERE tenant_id = ? AND model = ? AND version = ?",
                (tenant_id, manifest["model"], manifest["version"]),
            ).fetchone()
        if clash:
            raise Conflict("an image for this model and version already exists")
        image_id = db.new_id("fw")
        relative = f"{image_id}.bin"
        (get_settings().firmware_dir / relative).write_bytes(blob)
        row = {
            "id": image_id,
            "tenant_id": tenant_id,
            "model": manifest["model"],
            "version": manifest["version"],
            "channel": manifest["channel"],
            "size": len(blob),
            "sha256": manifest["sha256"],
            "manifest": db.dumps(manifest),
            "signature": signature,
            "key_id": key_id,
            "blob_path": relative,
            "notes": notes,
            "source": source,
            "created_by": created_by,
            "created_at": db.now_iso(),
        }
        db.insert(conn, "firmware_images", row)
    return row


def upload(conn: sqlite3.Connection, principal: Principal, *, manifest_text: str, signature: str, blob: bytes,
           notes: str = "") -> dict[str, Any]:
    principal.require_role("admin")
    manifest = parse_manifest(manifest_text)
    key_id = verify_release(manifest, signature.strip(), blob)
    row = register_image(conn, tenant_id=principal.tenant_id, manifest=manifest, signature=signature.strip(),
                         key_id=key_id, blob=blob, source="upload", created_by=principal.user_id, notes=notes)
    audit.record(conn, "firmware.uploaded", principal=principal, target_type="firmware", target_id=row["id"],
                 details={"model": row["model"], "version": row["version"], "sha256": row["sha256"]})
    return present(row)


def request_import(conn: sqlite3.Connection, principal: Principal, *, manifest_url: str, binary_url: str,
                   signature: str, notes: str = "") -> dict[str, Any]:
    principal.require_role("admin")
    for url in (manifest_url, binary_url):
        try:
            egress.check_url(url)
        except egress.EgressDenied as exc:
            raise Unprocessable(f"import URL rejected: {exc}") from exc
    job = jobs.enqueue(conn, "firmware_import", tenant_id=principal.tenant_id, user_id=principal.user_id,
                       params={"manifest_url": manifest_url, "binary_url": binary_url,
                               "signature": signature.strip(), "notes": notes})
    audit.record(conn, "firmware.import_requested", principal=principal, target_type="job", target_id=job["id"],
                 details={"manifest_url": manifest_url, "binary_url": binary_url})
    return jobs.present(job)


def delete_image(conn: sqlite3.Connection, principal: Principal, image_id: str) -> None:
    principal.require_role("admin")
    image = db.fetch_one(conn, "SELECT * FROM firmware_images WHERE id = ? AND tenant_id = ?",
                         (image_id, principal.tenant_id))
    if image is None:
        raise NotFound("firmware image not found")
    in_use = conn.execute(
        "SELECT COUNT(*) AS n FROM ota_rollouts WHERE firmware_id = ? AND status = 'active'", (image_id,)
    ).fetchone()["n"]
    if in_use:
        raise Conflict("image is used by an active rollout")
    conn.execute("DELETE FROM firmware_images WHERE id = ? AND tenant_id = ?", (image_id, principal.tenant_id))
    try:
        blob_path(image).unlink()
    except FileNotFoundError:
        pass
    audit.record(conn, "firmware.deleted", principal=principal, target_type="firmware", target_id=image_id)
