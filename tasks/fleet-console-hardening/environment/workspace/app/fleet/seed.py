"""Development seed data.

``python -m fleet.seed`` creates a platform admin and two customer tenants
with users, sites, groups, devices, telemetry and alert rules. Credentials
are written to ``<data_dir>/dev-credentials.json``.
"""
from __future__ import annotations

import json
import random
from datetime import timedelta

from . import db
from .config import get_settings
from .services import auth_service, devices, inventory, telemetry, tenants, webhooks
from .services.common import DevicePrincipal
from .services.users import create_user_direct
from .services import firmware

PASSWORD = "Fleet-Dev-2026!"

TENANTS = [
    {
        "slug": "acme-water",
        "name": "Acme Water Utility",
        "plan": "pro",
        "sites": [("North Pumping Station", "12 Reservoir Rd"), ("Treatment Plant B", "4 Filter Ln")],
        "groups": ["Pumps", "Flow meters"],
        "devices": [("FX-200", "PUMP"), ("FX-200", "PUMP"), ("FX-200", "FLOW"), ("GW-10", "GW")],
    },
    {
        "slug": "borealis-ag",
        "name": "Borealis Agritech",
        "plan": "starter",
        "sites": [("Greenhouse 1", "Field 7"), ("Silo Yard", "Field 2")],
        "groups": ["Climate", "Irrigation"],
        "devices": [("FX-200", "CLIM"), ("FX-200", "IRR"), ("GW-10", "GW")],
    },
]


def _seed_vendor_firmware(conn) -> None:
    import json

    settings = get_settings()
    mirror = settings.data_dir / "vendor-mirror"
    catalog_path = mirror / "catalog.json"
    if not catalog_path.is_file():
        return
    catalog = json.loads(catalog_path.read_text())
    for release in catalog.get("releases", []):
        manifest_text = (mirror / release["manifest"]).read_text()
        signature = (mirror / release["signature"]).read_text().strip()
        blob = (mirror / release["binary"]).read_bytes()
        manifest = firmware.parse_manifest(manifest_text)
        key_id = firmware.verify_release(manifest, signature, blob)
        firmware.register_image(conn, tenant_id=None, manifest=manifest, signature=signature, key_id=key_id,
                                blob=blob, source="vendor-catalog", created_by=None,
                                notes=str(release.get("notes", ""))[:500])


def main() -> None:
    settings = get_settings()
    db.init_db(settings.db_path)
    rng = random.Random(7)
    credentials: dict[str, object] = {"password": PASSWORD, "tenants": {}}
    with db.connection() as conn:
        if db.fetch_one(conn, "SELECT id FROM tenants WHERE slug = 'platform'"):
            print("database already seeded")
            return
        platform = tenants.create_tenant(conn, name="Fleet Platform", slug="platform", plan="enterprise",
                                         owner_email="ops@fleet.test", owner_password=PASSWORD,
                                         owner_name="Platform Ops", is_platform=True)
        credentials["platform_admin"] = {"email": "ops@fleet.test", "tenant_id": platform["id"]}
        # Register the vendor firmware catalog directly from the local mirror so
        # vendor releases are available without the HTTP store being up.
        _seed_vendor_firmware(conn)
        for spec in TENANTS:
            owner_email = f"owner@{spec['slug']}.test"
            tenant = tenants.create_tenant(conn, name=spec["name"], slug=spec["slug"], plan=spec["plan"],
                                           owner_email=owner_email, owner_password=PASSWORD, owner_name="Owner")
            tid = tenant["id"]
            people = {"owner": owner_email}
            for role in ("admin", "operator", "viewer"):
                email = f"{role}@{spec['slug']}.test"
                create_user_direct(conn, tid, email, PASSWORD, role, name=role.title())
                people[role] = email
            admin_user = auth_service.get_user_by_email(conn, people["admin"])
            principal = auth_service.principal_for_user(admin_user, via="seed")
            sites = [inventory.create_site(conn, principal, name, address, "UTC") for name, address in spec["sites"]]
            groups = [inventory.create_group(conn, principal, name, "") for name in spec["groups"]]
            device_tokens = {}
            for index, (model, prefix) in enumerate(spec["devices"], start=1):
                serial = f"{prefix}-{spec['slug'][:3].upper()}-{index:04d}"
                created = devices.create_device(
                    conn, principal, serial=serial, name=f"{prefix.title()} {index}", model=model,
                    site_id=sites[index % len(sites)]["id"], group_id=groups[index % len(groups)]["id"],
                    tags=["field", prefix.lower()], fw_version="1.4.0" if model == "FX-200" else "2.0.0",
                )
                device_tokens[created["id"]] = created["device_token"]
                device = DevicePrincipal(created["id"], tid, serial, model)
                now = db.utcnow()
                points = []
                for minute in range(0, 24 * 60, 20):
                    ts = (now - timedelta(minutes=minute)).isoformat()
                    points.append({"metric": "temperature_c", "value": round(rng.uniform(4, 38), 2), "ts": ts})
                    points.append({"metric": "pressure_kpa", "value": round(rng.uniform(80, 140), 1), "ts": ts})
                for chunk in range(0, len(points), 400):
                    telemetry.ingest(conn, device, points[chunk:chunk + 400])
            telemetry.create_rule(conn, principal, name="Overheat", metric="temperature_c", op=">", threshold=37.5,
                                  severity="critical")
            webhooks.create_webhook(conn, principal, f"http://127.0.0.1:8091/hooks/{spec['slug']}",
                                    ["alert.created", "export.completed"], "Partner sandbox")
            credentials["tenants"][spec["slug"]] = {"tenant_id": tid, "users": people, "device_tokens": device_tokens}
    path = settings.data_dir / "dev-credentials.json"
    path.write_text(json.dumps(credentials, indent=2))
    print(f"seeded; credentials in {path}")


if __name__ == "__main__":
    main()
