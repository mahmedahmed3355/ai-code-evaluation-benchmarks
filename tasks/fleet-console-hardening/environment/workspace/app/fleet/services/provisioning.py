"""Bulk device provisioning from YAML manifests.

Manifest format (as produced by the factory line tooling)::

    site: site_abc123          # optional default site
    group: grp_abc123          # optional default group
    devices:
      - serial: FX200-0001
        name: Pump 1
        model: FX-200
        tags: [pump, north]
"""
from __future__ import annotations

import sqlite3
from typing import Any

import yaml

from .common import Principal, ServiceError, Unprocessable
from .devices import create_device

MAX_DEVICES_PER_MANIFEST = 200


def parse_manifest(text: str) -> dict[str, Any]:
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise Unprocessable(f"invalid YAML: {exc.__class__.__name__}") from exc
    if isinstance(document, list):
        document = {"devices": document}
    if not isinstance(document, dict) or not isinstance(document.get("devices"), list):
        raise Unprocessable("manifest must contain a 'devices' list")
    devices = document["devices"]
    if not devices:
        raise Unprocessable("manifest has no devices")
    if len(devices) > MAX_DEVICES_PER_MANIFEST:
        raise Unprocessable(f"at most {MAX_DEVICES_PER_MANIFEST} devices per manifest")
    for entry in devices:
        if not isinstance(entry, dict):
            raise Unprocessable("each device entry must be a mapping")
        for field in ("serial", "name", "model"):
            if not isinstance(entry.get(field), str):
                raise Unprocessable(f"device entry is missing {field!r}")
    return document


def apply_manifest(conn: sqlite3.Connection, principal: Principal, document: dict[str, Any]) -> dict[str, Any]:
    created: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    default_site = document.get("site")
    default_group = document.get("group")
    for index, entry in enumerate(document["devices"]):
        try:
            device = create_device(
                conn,
                principal,
                serial=entry["serial"],
                name=entry["name"],
                model=entry["model"],
                site_id=entry.get("site", default_site),
                group_id=entry.get("group", default_group),
                tags=entry.get("tags"),
                source="bulk",
            )
        except (ServiceError, ValueError) as exc:
            errors.append({"index": index, "serial": entry.get("serial"),
                           "error": getattr(exc, "detail", None) or str(exc)})
            continue
        created.append({"id": device["id"], "serial": device["serial"], "device_token": device["device_token"]})
    return {"created": created, "errors": errors}
