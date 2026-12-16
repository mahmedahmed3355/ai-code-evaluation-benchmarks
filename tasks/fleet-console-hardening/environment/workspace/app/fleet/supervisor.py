"""Minimal process supervisor for the single-container deployment.

Starts the API, the worker and the local stand-in services, restarts any
that exit, and stops them all on SIGTERM/SIGINT.
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Service:
    name: str
    argv: list[str]
    proc: subprocess.Popen | None = None
    restarts: int = 0
    last_start: float = field(default=0.0)


def build_services(data_dir: Path, store_root: Path, api_port: int, with_devsvc: bool) -> list[Service]:
    py = sys.executable
    services = [
        Service("api", [py, "-m", "uvicorn", "fleet.api.main:app", "--host", "0.0.0.0", "--port", str(api_port),
                        "--no-access-log", "--timeout-keep-alive", "5"]),
        Service("worker", [py, "-m", "fleet.worker"]),
    ]
    if with_devsvc:
        services += [
            Service("metadata", [py, "-m", "fleet.devsvc.metadata", "--log", str(data_dir / "logs" / "metadata.log")]),
            Service("firmware-store", [py, "-m", "fleet.devsvc.firmware_store", "serve", "--root", str(store_root)]),
            Service("partner-sink", [py, "-m", "fleet.devsvc.partner_sink"]),
        ]
    return services


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=os.environ.get("FLEET_DATA_DIR", "/app/data"), type=Path)
    parser.add_argument("--store-root", default=None, type=Path)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-devsvc", action="store_true", help="do not start the local stand-in services")
    args = parser.parse_args()
    store_root = args.store_root or (args.data_dir / "vendor-mirror")
    services = build_services(args.data_dir, store_root, args.port, not args.no_devsvc)
    log_dir = args.data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stopping = False

    def stop(signum, frame):  # noqa: ARG001
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def start(service: Service) -> None:
        out = open(log_dir / f"{service.name}.out", "ab")
        service.proc = subprocess.Popen(service.argv, stdout=out, stderr=subprocess.STDOUT)
        service.last_start = time.time()
        print(f"[supervisor] started {service.name} pid={service.proc.pid}", flush=True)

    for service in services:
        start(service)
    while not stopping:
        time.sleep(0.5)
        for service in services:
            if service.proc and service.proc.poll() is not None and not stopping:
                delay = min(10, 2 ** min(service.restarts, 3)) if time.time() - service.last_start < 5 else 0
                print(f"[supervisor] {service.name} exited ({service.proc.returncode}); restarting in {delay}s",
                      flush=True)
                time.sleep(delay)
                service.restarts += 1
                start(service)
    for service in services:
        if service.proc and service.proc.poll() is None:
            service.proc.terminate()
    deadline = time.time() + 10
    for service in services:
        if service.proc:
            try:
                service.proc.wait(timeout=max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                service.proc.kill()
    print("[supervisor] stopped", flush=True)


if __name__ == "__main__":
    main()
