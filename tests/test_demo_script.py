"""`scripts/demo.sh` must never say a chain settles while the control plane reports otherwise
(ASR31-01). These tests run the real script with `--check`: it starts the services on their
fixed ports, prints the start banner and stops. They need Node, the terminal's installed
dependencies and ports 8000 and 5173 free; the local-validator case also needs the Solana CLI,
the built programme and port 8899. A missing prerequisite skips with the reason, and fails
instead when LIFEBOAT_REQUIRE_DEMO=1 (set in CI's escrow job, which runs this file on its own
because the chain tests' validator holds port 8000 while they run)."""

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _unavailable(reason: str):
    if os.environ.get("LIFEBOAT_REQUIRE_DEMO") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


def _banner(state: Path, *args: str, mode: str | None = None, ports=(8000, 5173)) -> str:
    if not shutil.which("node") or not shutil.which("npm"):
        _unavailable("Node and npm are needed to start the terminal")
    if not (ROOT / "apps" / "web" / "node_modules").is_dir():
        _unavailable("the terminal's dependencies are not installed (npm ci in apps/web)")
    for port in ports:
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                _unavailable(f"port {port} is in use")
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
    """The `/health` answer of the control plane the script started, as the script saved it."""
    return json.loads((tmp_path / "demo" / "health.json").read_text())["settlement_mode"]


def _settlement_lines(banner: str) -> str:
    lines = banner.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("  Settlement"))
    end = next(i for i, line in enumerate(lines) if line.startswith("  Operator token"))
    return "\n".join(lines[start:end])


def test_local_validator_banner_states_what_the_control_plane_reports(tmp_path):
    try:
        from lifeboat_chain.localnet import unavailable_reason
    except ImportError:
        _unavailable("the chain client is not installed (pip install -e .[chain])")
    reason = unavailable_reason()
    if reason:
        _unavailable(reason)
    banner = _banner(tmp_path / "demo", mode="local-validator", ports=(8000, 5173, 8899))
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


def test_demo_script_exports_demo_operator():
    """ASR37-05: make demo / scripts/demo.sh must enable the loopback POST /demo/runs route."""
    script = ROOT / "scripts" / "demo.sh"
    text = script.read_text()
    assert 'export LIFEBOAT_DEMO_OPERATOR="${LIFEBOAT_DEMO_OPERATOR:-1}"' in text
    check = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
    assert check.returncode == 0, check.stderr
