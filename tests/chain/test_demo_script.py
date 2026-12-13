"""`scripts/demo.sh` must never say a chain settles while the control plane reports otherwise
(ASR31-01). These tests run the real script with `--check`: it starts the services, prints the
start banner and stops. They need Node and the terminal's dependencies; the local-validator
case also needs the Solana CLI and the built programme. Absent prerequisites skip with the
reason, and fail instead when LIFEBOAT_REQUIRE_CHAIN=1."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lifeboat_chain.localnet import unavailable_reason
from lifeboat_control.app import create_app

ROOT = Path(__file__).resolve().parents[2]


def _unavailable(reason: str):
    if os.environ.get("LIFEBOAT_REQUIRE_CHAIN") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


def _banner(state: Path, *args: str, mode: str | None = None) -> str:
    if not shutil.which("node") or not shutil.which("npm"):
        _unavailable("Node and npm are needed to start the terminal")
    env = {k: v for k, v in os.environ.items() if not k.startswith("LIFEBOAT_")}
    env["VENV"] = sys.prefix
    env["LIFEBOAT_DEMO_STATE"] = str(state)  # never the operator's var/demo
    if mode:
        env["LIFEBOAT_CHAIN_MODE"] = mode
    done = subprocess.run(
        [str(ROOT / "scripts" / "demo.sh"), "--check", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def _reported_by_control_plane(tmp_path) -> str:
    app = create_app(db_path=str(tmp_path / "health.sqlite3"), api_token="a" * 32, ui_token="u" * 32)
    with TestClient(app) as client:
        return client.get("/health").json()["settlement_mode"]


def _settlement_lines(banner: str) -> str:
    lines = banner.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("  Settlement"))
    end = next(i for i, line in enumerate(lines) if line.startswith("  Operator token"))
    return "\n".join(lines[start:end])


def test_local_validator_banner_states_what_the_control_plane_reports(tmp_path):
    reason = unavailable_reason()
    if reason:
        _unavailable(reason)
    banner = _banner(tmp_path / "demo", mode="local-validator")
    reported = _reported_by_control_plane(tmp_path)
    settlement = _settlement_lines(banner)

    assert "LOCAL VALIDATOR running at http://127.0.0.1:8899" in banner
    assert "not Devnet" in banner
    assert f"settlement_mode={reported}" in settlement
    if reported == "simulated":
        assert "SIMULATED" in settlement
        assert "NOT connected to the chain above" in settlement
        assert "no transaction exists" in settlement
    else:
        assert reported == "local_validator"
        assert "SIMULATED" not in settlement


def test_offline_banner_is_labelled_and_starts_no_chain(tmp_path):
    banner = _banner(tmp_path / "demo", "--offline")
    settlement = _settlement_lines(banner)

    assert "OFFLINE CONTINGENCY: no chain is running (requested)" in banner
    assert "LOCAL VALIDATOR" not in banner and "DEVNET" not in banner
    assert _reported_by_control_plane(tmp_path) == "simulated"
    assert "SIMULATED" in settlement and "settlement_mode=simulated" in settlement
    assert "no transaction exists" in settlement
