"""Run the demo settlement contract against the Devnet deployment of
`lifeboat_escrow` and write the transaction signatures and token balances the
cluster reported.

    python scripts/devnet_lifecycle.py DEPLOYER_KEYPAIR.json OUTPUT.json

The deployer keypair is the programme's upgrade authority and pays the fees
(a fraction of one Devnet SOL). It is read from outside the repository and is
never written anywhere. The token is an SPL mint created by this run
("LBT test token"), not USDC. Devnet only: the script refuses any other RPC URL.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("LIFEBOAT_NETWORK_ID", "1")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lifeboat_chain import EscrowClient, Rpc  # noqa: E402
from lifeboat_chain import instructions as ix  # noqa: E402
from solders.keypair import Keypair  # noqa: E402
from solders.pubkey import Pubkey  # noqa: E402
from solders.system_program import TransferParams, transfer  # noqa: E402

os.environ.setdefault("LIFEBOAT_ESCROW_PROGRAM_ID", ix.DEVNET_PROGRAM_ID)
if str(ix.PROGRAM_ID) != ix.DEVNET_PROGRAM_ID:
    # `instructions` read the variable at import; re-point it for this process.
    ix.PROGRAM_ID = Pubkey.from_string(ix.DEVNET_PROGRAM_ID)

from tests.chain.harness import TOKEN, World  # noqa: E402
from tests.chain.test_evidence import _run  # noqa: E402

DEVNET_URL = "https://api.devnet.solana.com"
EXPLORER = "https://explorer.solana.com/tx/{}?cluster=devnet"


class DevnetRpc(Rpc):
    """Spaces requests out to stay under the public endpoint's rate limit."""

    def call(self, method, *params):
        time.sleep(0.25)
        return super().call(method, *params)


def main(deployer_path: str, output: str) -> None:
    deployer = Keypair.from_bytes(bytes(json.loads(Path(deployer_path).read_text())))
    rpc = DevnetRpc(DEVNET_URL, timeout=30.0)
    genesis = rpc.call("getGenesisHash")
    assert genesis == "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG", f"not Devnet: {genesis}"
    with tempfile.TemporaryDirectory() as scratch:
        client = EscrowClient(rpc, Path(scratch) / "intents.sqlite3")
        world = World(
            rpc=rpc,
            client=client,
            payer=deployer,
            mint=Pubkey.default(),
            mint_authority=Keypair(),
            upgrade_authority=deployer,
        )
        lamports_before = rpc.lamports(deployer.pubkey())
        setup = []

        def note(name, intent):
            setup.append({"step": name, "signature": intent.signature, "explorer": EXPLORER.format(intent.signature)})

        # The buyer pays rent for the agreement and vault, the provider for the bond vault.
        for name, wallet in (("buyer", world.buyer), ("provider", world.provider)):
            params = TransferParams(from_pubkey=deployer.pubkey(), to_pubkey=wallet.pubkey(), lamports=30_000_000)
            note(f"fund {name} wallet with 0.03 SOL", world.send(transfer(params)))
        note("configure fee wallet", world.send(ix.configure(deployer.pubkey(), world.fee.pubkey())))
        world.mint = world.new_mint()
        for name, wallet in (
            ("buyer", world.buyer),
            ("seller", world.seller),
            ("provider", world.provider),
            ("fee", world.fee),
        ):
            world.tokens[name] = world.token_account(wallet.pubkey())
        world.mint_to(world.tokens["buyer"], 200 * TOKEN)
        world.mint_to(world.tokens["provider"], 100 * TOKEN)

        runs = {"without_bond": _run(world, False), "with_bond": _run(world, True)}
        for run in runs.values():
            for step in run["steps"]:
                step["explorer"] = EXPLORER.format(step["signature"])
        record = {
            "network": "Solana Devnet",
            "rpc": DEVNET_URL,
            "genesis_hash": genesis,
            "token": "LBT test token (SPL mint created for this run, 6 decimals; not USDC, no value)",
            "program_id": str(ix.PROGRAM_ID),
            "mint": str(world.mint),
            "deployer": str(deployer.pubkey()),
            "deployer_lamports_spent": lamports_before - rpc.lamports(deployer.pubkey()),
            "commit": subprocess.run(
                ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False, cwd=ROOT
            ).stdout.strip(),
            "amounts": "integer base units of the mint",
            "setup": setup,
            "runs": runs,
        }
        client.close()
    Path(output).write_text(json.dumps(record, indent=2) + "\n")
    print(f"wrote {output}")


if __name__ == "__main__":
    main(*sys.argv[1:3])
