"""Start a throwaway `solana-test-validator` with the escrow programme loaded."""

from __future__ import annotations

import contextlib
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from solders.pubkey import Pubkey

from .instructions import PROGRAM_ID
from .rpc import Rpc

REPO_ROOT = Path(__file__).resolve().parents[4]
PROGRAM_SO = REPO_ROOT / "target" / "deploy" / "lifeboat_escrow.so"


def validator_binary() -> str | None:
    found = shutil.which("solana-test-validator")
    if found:
        return found
    default = Path.home() / ".local/share/solana/install/active_release/bin/solana-test-validator"
    return str(default) if default.exists() else None


def unavailable_reason() -> str | None:
    if validator_binary() is None:
        return "solana-test-validator is not installed"
    if not PROGRAM_SO.exists():
        return f"{PROGRAM_SO.relative_to(REPO_ROOT)} is not built (run `make build-chain`)"
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def local_validator(upgrade_authority: Pubkey, *, startup_secs: float = 60.0) -> Iterator[Rpc]:
    """A real single-node validator on loopback with the programme deployed as
    upgradeable under `upgrade_authority`. Its ledger is deleted on exit."""
    reason = unavailable_reason()
    if reason:
        raise RuntimeError(reason)
    rpc_port = _free_port()
    with tempfile.TemporaryDirectory(prefix="lifeboat-ledger-") as ledger:
        log = open(Path(ledger) / "validator.out", "w")  # noqa: SIM115
        process = subprocess.Popen(
            [
                validator_binary(),
                "--ledger",
                str(Path(ledger) / "ledger"),
                "--reset",
                "--quiet",
                "--bind-address",
                "127.0.0.1",
                "--rpc-port",
                str(rpc_port),
                "--faucet-port",
                str(_free_port()),
                "--upgradeable-program",
                str(PROGRAM_ID),
                str(PROGRAM_SO),
                str(upgrade_authority),
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        rpc = Rpc(f"http://127.0.0.1:{rpc_port}")
        try:
            deadline = time.monotonic() + startup_secs
            while not rpc.healthy():
                if process.poll() is not None or time.monotonic() > deadline:
                    log.flush()
                    raise RuntimeError(
                        "solana-test-validator did not start:\n" + (Path(ledger) / "validator.out").read_text()[-2000:]
                    )
                time.sleep(0.25)
            yield rpc
        finally:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
            log.close()
