"""Runs the demo contract end to end and, when LIFEBOAT_EVIDENCE_FILE is set,
records the transaction signatures and token balances the validator reported.
The validator is local and its ledger is deleted afterwards, so the signatures
cannot be looked up in any explorer."""

import json
import os
import subprocess

from lifeboat_chain import instructions as ix

from .harness import BONDED, TOKEN, Deal


def _run(world, bonded: bool) -> dict:
    deal = Deal.build(world, **(BONDED if bonded else {}))
    steps = []

    def step(name, intent):
        status = world.rpc.signature_status(intent.signature)
        steps.append(
            {
                "step": name,
                "signature": intent.signature,
                "status": status["confirmationStatus"],
                "slot": status["slot"],
                "balances_after": world.balances(deal) if name != "open" else world.balances(),
            }
        )

    before = world.balances()
    step("open", world.send(deal.open_ix()))
    step("bind_parties (controller-signed)", world.send(deal.parties_ixs()))
    step("confirm_party seller consent", world.send(deal.seller_consent_ixs()))
    step("confirm_party provider consent", world.send(deal.provider_consent_ixs()))
    step("confirm_party enrolment grant", world.send(deal.enrolment_ixs()))
    if bonded:
        step("fund_bond", deal.fund_bond())
    step("fund", deal.fund())
    step("accept_release", world.send(deal.release_ixs()))
    # One receipt per job: 999 receipts in batches, then the last one recorded as its own step.
    metered = deal.meter_to(999)
    step("accept_meter 1000 (last of 1000 receipts)", world.send(deal.meter_ixs(1000)))
    step("confirm_resume", world.send(deal.resume_ixs()))
    step("settle", world.send(ix.settle(deal.address)))
    for recipient in ix.Recipient:
        step(f"payout {recipient.name.lower()}", world.send(deal.payout_ix(recipient)))
    if bonded:
        step("return_bond", world.send(ix.return_bond(deal.address, world.tokens["provider"], world.mint)))
    after = world.balances(deal)
    assert after["vault"] == 0 and after.get("bond_vault", 0) == 0
    assert {k: after[k] - before[k] for k in before} == {
        "buyer": -30 * TOKEN,
        "provider": 12 * TOKEN,
        "seller": 15 * TOKEN,
        "fee": 3 * TOKEN,
    }
    return {
        "agreement": str(deal.address),
        "terms_sha256": deal.terms_hash,
        "bond_base_units": int(deal.terms["bond_base_units"]),
        "balances_before": before,
        "balances_after": after,
        "steps": steps,
        "meter_batch_transactions": metered,
    }


def test_demo_contract_with_and_without_collateral(world):
    record = {
        "network": "local solana-test-validator (ephemeral ledger, deleted after the run)",
        "explorer": None,
        "token": "LBT test token (SPL mint created for this run, 6 decimals; not USDC)",
        "validator": world.rpc.call("getVersion")["solana-core"],
        "program_id": str(ix.PROGRAM_ID),
        "mint": str(world.mint),
        "commit": subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False
        ).stdout.strip(),
        "amounts": "integer base units of the mint",
        "runs": {"without_bond": _run(world, False), "with_bond": _run(world, True)},
    }
    target = os.environ.get("LIFEBOAT_EVIDENCE_FILE")
    if target:
        with open(target, "w") as handle:
            json.dump(record, handle, indent=2)
            handle.write("\n")
