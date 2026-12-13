# Demonstration runbook

How to start the platform with one command, run the demonstration, recover from a failure, and what the offline contingency mode is. Everything runs on loopback on one machine; nothing here is paid, and no real funds, mainnet or customer data are involved.

## What works at this commit

Update this table in the PR that changes a row. A row that says "not on main" must not be demonstrated as working.

| Step | State on main | Where it is being built |
|---|---|---|
| One-command start of validator, control plane and terminal | Works (`make demo`) | this file's PR |
| Escrow programme on the local validator | On main (PR #13); exercised by `tests/chain`, not by the control plane | - |
| Control plane submits funding, metering and settlement to the chain | Not on main. The control plane ignores the chain settings, `/health` reports `settlement_mode: simulated`, and funding is recorded as declared with `verified_on_chain: false` | Compute's adapter, on PR #26 |
| Lifecycle with real workers, verifier receipts and saga | Test only (`tests/lifecycle.py`, driven by the test, not by the control plane) | PR #26 |
| Run-scoped read token for the terminal | Controller side on main (PR #29); the terminal does not use it yet | PR #30 (terminal) |
| One click in the terminal runs the lifecycle | Not on main; the terminal is read-only and follows a run by id | Frontend |
| Devnet | Not deployed; no funded deployer | Blockchain, after approval |
| Featherless negotiation | Not live; deterministic policy decides | Market, once a key is set |

## 1. Start

Prerequisites: Python 3.10+, Node 22.18+ (24 recommended), `curl`. For a real chain also: Solana CLI 4.4.2 (`sh -c "$(curl -sSfL https://release.anza.xyz/v4.4.2/install)"`), Rust, and the built programme (`make setup-chain build-chain`).

```sh
make demo            # same as scripts/demo.sh
```

The script installs missing Python and Node dependencies on first start, then starts, in order, the local validator (if available), the control plane and the terminal, waits until each one answers, and prints:

```
LifeBoat is running (commit <short hash>)
  Terminal       http://127.0.0.1:5173
  Control plane  http://127.0.0.1:8000/health
  Chain          OFFLINE CONTINGENCY: no chain is running (the escrow programme is not built (make build-chain)).
  Settlement     SIMULATED: the control plane reports settlement_mode=simulated.
                 Any ledger is the control plane's own arithmetic; no transaction exists.
  Operator token var/demo/api-token   (terminal token: var/demo/ui-token)
  Logs           var/demo/logs/
```

Read both lines before presenting. `Chain` says what this script started. `Settlement` is read from the control plane's own `/health` after it started, and is the only statement about what settles. With the toolchain and the built programme the `Chain` line reads `LOCAL VALIDATOR running at http://127.0.0.1:8899, programme ... (throwaway ledger, not Devnet)`, and on main today it is followed by:

```
  Settlement     SIMULATED: the control plane reports settlement_mode=simulated.
                 The control plane is NOT connected to the chain above; a run creates no transaction.
```

| `Chain` line | When | What it means |
|---|---|---|
| `LOCAL VALIDATOR running` | default when the Solana CLI, the built programme and the chain client are present | a throwaway single-node validator with the escrow programme is running on this machine (test mint, throwaway keys). Whether a run settles on it is the `Settlement` line: not on main today |
| `DEVNET reachable` | only with `LIFEBOAT_CHAIN_MODE=devnet` and the settings in section 5 | the RPC endpoint answered healthy and the programme account exists and is executable. Nothing else is checked. Whether a run settles there is the `Settlement` line: not on main today |
| `OFFLINE CONTINGENCY` | `scripts/demo.sh --offline`, or automatically when the chain prerequisites are missing (the reason is printed) | no chain: see section 4 |

The `Settlement` line says `SIMULATED` whenever the control plane reports `simulated`, and `MISMATCH` if it reports anything other than the mode the script started. Only a line reading `the control plane reports settlement_mode=local_validator` (or `devnet`) means runs are submitted to that chain.

Every start is fresh: a new database, a new ledger, new random tokens and a new throwaway key under `var/demo/` (git-ignored, mode 700). Nothing from an earlier start is reused. `Ctrl-C` stops all services; if one service dies the script stops the others and exits non-zero.

`scripts/demo.sh --check` starts everything, confirms each service answers (including the terminal's proxy to the control plane) and stops. Use it before a rehearsal. It exits 0 after an automatic fall-back to offline too, so for a rehearsal that needs the validator run `LIFEBOAT_CHAIN_MODE=local-validator scripts/demo.sh --check`, which refuses to start, with the reason, when a chain prerequisite is missing.

Settings the script passes to the control plane: `LIFEBOAT_CHAIN_MODE` (`offline`, `local-validator` or `devnet`), `LIFEBOAT_RPC_URL`, `LIFEBOAT_PROGRAM_ID`, `LIFEBOAT_PAYER_KEYPAIR` (path to the fee-payer key file), `LIFEBOAT_NETWORK_ID` (0 for the local validator, 1 for Devnet), plus `LIFEBOAT_API_TOKEN`, `LIFEBOAT_UI_TOKEN` and `LIFEBOAT_DB`. On main the control plane does not read the five chain settings yet. The chain client on main reads the programme id as `LIFEBOAT_ESCROW_PROGRAM_ID`; the script exports that name too, with the same value, until PR #32 aligns the client to `LIFEBOAT_PROGRAM_ID`.

## 2. Run the demonstration

Target flow (definition of done): open the terminal, press the one primary action, and the lifecycle runs by itself: consent, future-slot lock, escrow funding, checkpoint at step 40, lease handover, 1,000 risk rows computed and independently verified with one corrupted row rejected, seller resumed to step 100 with exact reference weights, settlement 50 = 12 + 15 + 3 + 20.

Until the rows above marked "not on main" land, the terminal can only follow a run that an operator starts:

```sh
TOKEN=$(cat var/demo/ui-token)   # the terminal token is enough to start a run
RUN=$(curl -fsS -X POST http://127.0.0.1:8000/runs -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"scenario_id":"flex-swap-v1","idempotency_key":"demo-0001"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["run_id"])')
echo "$RUN"
```

In the terminal choose **Development replay**, enter the run id and the terminal token from `var/demo/ui-token`, and choose **Follow run**. Never paste the operator token (`api-token`) into a browser. The run stays in its first state (`OBSERVE`, `ledger: null`, no workers) because nothing on main drives it; the full lifecycle on main exists only as the integrated test in PR #26. Do not present the terminal's default view as live: it is a fixture and is labelled REPLAY.

What to say about provenance, whatever the mode: one host, CPU only; throwaway keys; a test mint, not USDC; amounts are configured illustrative values.

## 3. Recovery

| Symptom | What to do |
|---|---|
| `port 8000/5173/8899 is in use` at start | An earlier start is still running. Stop it (`Ctrl-C` in its terminal) and start again. |
| `<service> exited during start` | The last 20 log lines are printed; the full log is `var/demo/logs/<service>.log`. Fix, then `make demo`. |
| A service dies mid-demonstration | The script stops the rest and says so. Start again; the previous run's database and ledger are discarded, so start a new run. |
| Validator will not start or the programme is missing | `scripts/demo.sh --offline` and say that settlement is simulated (section 4). |
| Terminal shows a stream timeout | The stream resumes from its last event id by itself once the control plane answers; if the control plane was restarted, its runs are gone, so start a new run. |
| Read token expired (5 minutes; only once the terminal uses read tokens, PR #30) | Issue a new one with the operator token (`POST /runs/{run_id}/read-token`) and paste it under **Replace read token** (after expiry the control reads **Change run / token**). Restarting the control plane invalidates all read tokens. |
| Devnet unreachable or the deployer unfunded | Start without `LIFEBOAT_CHAIN_MODE` to use the local validator, and say so. |

A controller restart inside one start is not supported by the script: it always begins from an empty database. That stored state survives a controller restart is covered by a test (`tests/test_control_api.py::test_state_survives_restart_and_uses_wal`), not by this runbook.

## 4. Offline contingency mode

`scripts/demo.sh --offline`, or automatic when the chain prerequisites are missing. The start banner reads `OFFLINE CONTINGENCY: no chain is running (<reason>)`.

In this mode:
- No validator runs and no transaction exists. There is no signature or explorer link to show, and none may be shown.
- Funding and settlement are the control plane's own ledger arithmetic, computed from the evidence the control plane accepted; nothing is enforced by a programme and no token moves. The snapshot records funding with `settlement_mode: simulated` and `verified_on_chain: false`.
- That arithmetic only happens once evidence is submitted, which today only tests do. The started platform runs no worker and nothing submits evidence, so a run started as in section 2 shows no ledger at all.
- "None may be shown" is a procedure, not an enforced rule: the control plane accepts operator-declared funding carrying any `settlement_mode` and an unverified `tx_signature` (always marked `verified_on_chain: false`). Do not declare one.
- The terminal does not show the chain mode; its header reads "G1 / LOCAL DEVELOPMENT". The offline label exists only in the start banner, so say it.

Say "simulated ledger, no chain" out loud when using it. It is a fallback for a machine without the Solana toolchain, not evidence of settlement.

Separately, the terminal's built-in fixture (header: **Development replay**, every panel labelled REPLAY) needs no backend at all. It is a recorded illustration, not an execution, and is the last resort if the control plane cannot start.

## 5. Devnet and Featherless (configuration only, not yet available)

Neither is switched on in this repository today. When Blockchain has deployed the Devnet build and Abhinav has approved it:

```sh
LIFEBOAT_CHAIN_MODE=devnet LIFEBOAT_RPC_URL=https://api.devnet.solana.com \
LIFEBOAT_PROGRAM_ID=<deployed id> LIFEBOAT_PAYER_KEYPAIR=<path outside the repository> make demo
```

`LIFEBOAT_NETWORK_ID` defaults to 1 in this mode. The script refuses to start unless the endpoint answers healthy and the programme account exists and is executable. This path has not been run: nothing is deployed.

The key file stays outside the repository and is never given to the terminal. The Featherless key is likewise an environment setting of the control plane; without it the deterministic policy decides and the terminal must say that negotiation is not live.

## Five-minute script

0:00–0:35 Problem: urgent buyer needs compute but current slots are occupied. A flexible renter may voluntarily sell scheduling flexibility; not all occupied resources are economically inaccessible. Fictional Meridian Bank and Research Lab. Do not quote unverified market statistics.
0:35–1:10 Show live inventory and two reservations, compatible future slot, terms and alternative quote. Label scenario 8 GPU slots as illustrative replay if shown; actual worker hardware as CPU or measured GPU.
1:10–2:10 Run exchange: consent, mandate, exclusive future lock, escrow funding, real checkpoint 40/100, actual process termination and fenced transfer. Show why no capacity is magically created.
2:10–3:05 Execute 1,000 synthetic risk rows, independently verify, reject a deliberately corrupted result, resume lab to 100 and show exact reference match. Show real timestamps and verified count.
3:05–4:00 Financial waterfall: 50 locked, 12 metered provider, 15 lab, 3 fee (0.003 per accepted row, capped at 3), 20 refunded. Real explorer/validator evidence only for actual chain activity; otherwise explicit simulated ledger. 60 configured alternative vs exchange cash cost 30 and economic cost 38 (30 + 8 opportunity cost): cash saving 30, economic saving 22; configured inputs, not an actual market quote.
4:00–4:35 Show denied unsafe exchange or measured recovery. No claim of unconditional completion guarantee. Explain conditional collateral extension only as implemented.
4:35–5:00 Close: unlock liquidity in already committed compute without sacrificing workload integrity; evidence inspector, customer value and next steps.

### Rehearsal and fallback
One screen, one primary run button, demo reset only for synthetic environment. Prepare local live path, chain local-validator fallback if Devnet unavailable, clearly marked replay if services fail. Do not present replay as live. Save actual execution logs, screenshots and commit hash. If GPU or independent host unavailable, say so. Pre-event development is permitted; state clearly which components were built before the event.
