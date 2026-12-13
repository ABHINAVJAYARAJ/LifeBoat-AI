"""The whole swap on a simulated ledger: no chain. tests/chain/test_lifecycle.py settles it on a local validator."""

import time

from lifeboat_worker import training
from lifeboat_worker.g1 import RISK_MANIFEST

from .lifecycle import run_swap
from .test_control_api import PROVIDER_KEY
from .test_orchestrator import BUYER, SELLER, VERIFIER, terms_fields


def test_one_swap_from_checkpoint_to_settlement_on_signed_evidence(client, tmp_path):
    f = terms_fields(
        buyer_workload_sha256=RISK_MANIFEST,
        seller_workload_sha256=training.TrainConfig().manifest_sha256(),
    )
    swap = run_swap(
        client, tmp_path / "work", f, buyer=BUYER, seller=SELLER, provider=PROVIDER_KEY, verifier_key=VERIFIER
    )
    assert len(set(swap.pids.values())) == 5
    # Honest labels: nothing here touched a chain.
    ledger = swap.snapshot["ledger"]
    assert ledger["settlement_mode"] == "simulated" and ledger["tx_signature"] is None
    funded = next(e for e in swap.events if e["type"] == "escrow.funded")
    assert funded["payload"]["verified_on_chain"] is False
    assert time.time() < int(f["handover_deadline"])  # the whole run fitted inside the agreed deadlines
