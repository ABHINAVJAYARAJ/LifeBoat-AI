"""Shared helpers for the Compute tests (worker subprocesses, terms, keys)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from lifeboat_worker.g1 import terms_now

ROOT = Path(__file__).resolve().parents[1]


def run_cli(args: list[str], cwd: Path, timeout: float = 120) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, "-m", "lifeboat_worker", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout
    )
    lines = proc.stdout.strip().splitlines()
    assert lines, proc.stderr
    return proc.returncode, json.loads(lines[-1])


def spawn_cli(args: list[str], cwd: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "lifeboat_worker", *args],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


__all__ = ["ROOT", "run_cli", "spawn_cli", "terms_now"]
