"""Local-validator fixtures. These tests run a real `solana-test-validator`
with the compiled programme; they are skipped, with the reason, when the
toolchain or the build is absent, and fail instead when LIFEBOAT_REQUIRE_CHAIN=1."""

import os

import pytest

solders = pytest.importorskip("solders", reason="install the `chain` extra to run the local-validator tests")

from lifeboat_chain import EscrowClient  # noqa: E402
from lifeboat_chain.localnet import local_validator, unavailable_reason  # noqa: E402
from solders.keypair import Keypair  # noqa: E402

from .harness import make_world  # noqa: E402


@pytest.fixture(scope="session")
def upgrade_authority():
    return Keypair()


@pytest.fixture(scope="session")
def rpc(upgrade_authority):
    reason = unavailable_reason()
    if reason:
        if os.environ.get("LIFEBOAT_REQUIRE_CHAIN") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    with local_validator(upgrade_authority.pubkey()) as node:
        yield node


@pytest.fixture(scope="session")
def world(rpc, upgrade_authority, tmp_path_factory):
    client = EscrowClient(rpc, tmp_path_factory.mktemp("journal") / "intents.sqlite3")
    yield make_world(rpc, client, upgrade_authority)
    client.close()
