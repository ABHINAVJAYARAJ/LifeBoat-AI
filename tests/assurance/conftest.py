"""Assurance harness: differential oracles over the Rust and TypeScript references.

The oracles call the reference implementations in packages/schema and hold no logic
of their own. A test that needs an unavailable toolchain is skipped, never passed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ORACLE_DIR = HERE / "rust_oracle"


def finding(identifier: str, summary: str):
    """Mark a test that reproduces an open finding of docs/evidence/assurance-g1.md.

    strict: when the defect is fixed the test passes, the run fails, and the marker
    has to be removed together with closing the finding.
    """
    return pytest.mark.xfail(strict=True, reason=f"{identifier}: {summary}")


@pytest.fixture(scope="session")
def rust_oracle():
    if not shutil.which("cargo"):
        pytest.skip("cargo not available")
    build = subprocess.run(
        ["cargo", "build", "--release", "--locked", "--quiet"], cwd=ORACLE_DIR, capture_output=True, text=True
    )
    assert build.returncode == 0, build.stderr
    binary = ORACLE_DIR / "target" / "release" / "lifeboat-assurance-oracle"

    def ask(requests: list[dict]) -> list[dict]:
        text = "".join(json.dumps(r) + "\n" for r in requests)
        done = subprocess.run([str(binary)], input=text, capture_output=True, text=True, check=True)
        return [json.loads(line) for line in done.stdout.splitlines()]

    return ask


@pytest.fixture(scope="session")
def ts_oracle():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    version = subprocess.run([node, "-v"], capture_output=True, text=True).stdout.strip().lstrip("v").split(".")
    if (int(version[0]), int(version[1])) < (22, 18):
        pytest.skip("node >= 22.18 needed to run TypeScript directly")

    def ask(requests: list[dict]) -> list:
        done = subprocess.run(
            [node, str(HERE / "ts_oracle.ts")], input=json.dumps(requests), capture_output=True, text=True, check=True
        )
        return json.loads(done.stdout)

    return ask
