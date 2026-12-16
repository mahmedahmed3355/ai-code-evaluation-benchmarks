#!/usr/bin/env bash
# Start the Fleet Console stack locally with seeded demo data.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$HERE/app"
export FLEET_DATA_DIR="${FLEET_DATA_DIR:-$HERE/data}"
export FLEET_OPS_KEY="${FLEET_OPS_KEY:-dev-ops-key}"
export PYTHONPATH="$APP_DIR${PYTHONPATH:+:$PYTHONPATH}"
PORT="${PORT:-8000}"

mkdir -p "$FLEET_DATA_DIR"
cd "$APP_DIR"

# Build the vendor firmware mirror (once) so firmware/OTA features work.
if [ ! -f "$FLEET_DATA_DIR/vendor-mirror/catalog.json" ]; then
    python -m fleet.devsvc.firmware_store build \
        --root "$FLEET_DATA_DIR/vendor-mirror" --keys-dir "$FLEET_DATA_DIR/keys" \
        --key-id "fluxmark-2026" --private-key-out "$FLEET_DATA_DIR/vendor-dev.key"
fi

# Seed demo tenants / devices / telemetry (once).
python -m fleet.seed || true

echo "Starting Fleet Console on http://127.0.0.1:$PORT  (data: $FLEET_DATA_DIR)"
echo "Demo credentials: $FLEET_DATA_DIR/dev-credentials.json"
exec python -m fleet.supervisor --port "$PORT"
