"""Build a ctx.json for run_suite.py from a running stack's data directory."""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--vendor-key-id", default="fluxmark-2026")
    parser.add_argument("--vendor-private-key-file", type=Path, default=None)
    parser.add_argument("--ops-key", default="")
    parser.add_argument("--probe-dir", default="/tmp")
    parser.add_argument("--jwt-secret", default=None)
    parser.add_argument("--admin-email", default=None)
    parser.add_argument("--admin-password", default=None)
    parser.add_argument("--metadata-log", type=Path, default=None)
    args = parser.parse_args()

    if args.admin_email and args.admin_password:
        creds = {"platform_admin": {"email": args.admin_email}, "password": args.admin_password}
    else:
        creds = json.loads((args.data_dir / "dev-credentials.json").read_text())
    jwt_secret = args.jwt_secret or os.environ.get("FLEET_JWT_SECRET")
    if not jwt_secret:
        jwt_secret = (args.data_dir / ".jwt_secret").read_text().strip()
    private_b64 = ""
    if args.vendor_private_key_file and args.vendor_private_key_file.exists():
        private_b64 = args.vendor_private_key_file.read_text().strip()

    ctx = {
        "base_url": args.base_url,
        "data_dir": str(args.data_dir),
        "admin_email": creds["platform_admin"]["email"],
        "admin_password": creds["password"],
        "jwt_secret": jwt_secret,
        "jwt_issuer": "fleet-console",
        "sink_url": "http://127.0.0.1:8091",
        "store_url": "http://127.0.0.1:8090",
        "metadata_url": "http://127.0.0.1:8169",
        "metadata_log": str(args.metadata_log or (args.data_dir / "logs" / "metadata.log")),
        "vendor_key_id": args.vendor_key_id,
        "vendor_private_key": private_b64,
        "probe_dir": args.probe_dir,
        "ops_key": args.ops_key,
    }
    args.out.write_text(json.dumps(ctx, indent=2))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
