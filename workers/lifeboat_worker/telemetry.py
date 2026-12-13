"""Measured host and process telemetry.

CPU, memory and process figures come from psutil and are tagged MEASURED.
GPU figures are reported only when `nvidia-smi` answers; otherwise the GPU
block is UNKNOWN. Nothing here infers capacity from configuration.
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import socket
import subprocess
import time
from datetime import datetime, timezone

import psutil

SAMPLE_TTL_SECS = 6


def _cpu_model() -> str:
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def host_fingerprint() -> str:
    """SHA-256 over machine-id and hostname. Identifies a host; does not prove what hardware it has."""
    machine_id = ""
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            machine_id = open(path, encoding="utf-8").read().strip()
            break
        except OSError:
            continue
    return hashlib.sha256(f"{machine_id}|{socket.gethostname()}".encode()).hexdigest()


def _gpu() -> dict:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {"provenance": "UNKNOWN", "reason": "nvidia-smi not found; no GPU telemetry"}
    query = "name,memory.total,memory.used,utilization.gpu,temperature.gpu,power.draw"
    try:
        out = subprocess.run(
            [exe, f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError) as exc:
        return {"provenance": "UNKNOWN", "reason": f"nvidia-smi failed: {exc}"}
    devices = []
    for line in out.strip().splitlines():
        name, mem_total, mem_used, util, temp, power = (v.strip() for v in line.split(","))
        devices.append(
            {
                "name": name,
                "memory_total_mib": mem_total,
                "memory_used_mib": mem_used,
                "utilization_pct": util,
                "temperature_c": temp,
                "power_w": power,
            }
        )
    return {"provenance": "MEASURED", "source": "nvidia-smi", "devices": devices}


def sample(pid: int | None = None) -> dict:
    proc = psutil.Process(pid or os.getpid())
    with proc.oneshot():
        times = proc.cpu_times()
        process = {
            "pid": proc.pid,
            "rss_bytes": proc.memory_info().rss,
            "cpu_user_s": round(times.user, 3),
            "cpu_system_s": round(times.system, 3),
            "num_threads": proc.num_threads(),
        }
    vm = psutil.virtual_memory()
    load1 = os.getloadavg()[0] if hasattr(os, "getloadavg") else None
    return {
        "schema": 1,
        "provenance": "MEASURED",
        "source": "psutil",
        "sampled_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ttl_secs": SAMPLE_TTL_SECS,
        "resource_class": "cpu",
        "host": {
            "fingerprint_sha256": host_fingerprint(),
            "cpu_model": _cpu_model(),
            "logical_cpus": psutil.cpu_count(logical=True),
            "physical_cpus": psutil.cpu_count(logical=False),
            "memory_total_bytes": vm.total,
        },
        "cpu_percent": psutil.cpu_percent(interval=None),
        "load_avg_1m": None if load1 is None else round(load1, 3),
        "memory_used_bytes": vm.total - vm.available,
        "process": process,
        "gpu": _gpu(),
        "monotonic_s": round(time.monotonic(), 3),
    }
