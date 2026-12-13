# Acceptance and evidence matrix

| ID | Required behaviour | Evidence |
|---|---|---|
| T01 | Consent + compatible later slot + funded cap; exclusive transfer only after checkpoint and confirmed stop | durable events, lease rows and epochs |
| T02 | Actual CPU process stops at step 40, new process resumes to 100, exact reference weights | PIDs, checkpoint hash, comparison and timing |
| T03 | 1,000 unique integer risk rows independently verified; corrupt row rejected | input/output hashes, accepted IDs, rejected receipt |
| T04 | Full settlement 50=12+15+3+20; 700 rows 50=8.4+15+2.1+24.5; interrupted with 0 rows 50=0+15+0+35; abort before interruption refunds 50 | integer ledger, actual pre/post chain balances if validator |
| T05 | Duplicate/expired/wrong epoch/wrong provider/forged signature/wrong mint/over-cap rejected | negative test logs, unchanged balances |
| T06 | Missing consent/slot, negative surplus, expired offer, competing lock denied before the seller is interrupted | unchanged ownership, appropriate refunds |
| T07 | Controller restart at each durable state; worker crash after partial progress; preserve accepted IDs | restart logs, no duplicate payment/lease; explicit shortfall if no recovery |
| T08 | Real SPL test token escrow, funded PDA, correct authorised payout/refund, settle/refund race rejected | actual validator transaction signatures, account balances, network label |
| T09 | Snapshot/SSE reconnect, sequence dedupe, stale/error UI, no fake success | browser recordings and integration logs |
| T10 | 1440×900 / 1280×800 / 390px viewport, keyboard, reduced motion | rendered screenshots, Playwright logs |

P0/P1 defects block release; distinguish local ledger vs actual escrow. Core gates T01–T06, T09 plus T08 for any on-chain claim. T07 supports continuity claims only to measured scenarios. Report P1 limitations honestly if not complete. Repeat integrated demo at least five times if time permits, report raw timings, sample size, median and p95 with method. Compare against no-exchange rejection, configured external procurement, uninterrupted workload reference and greedy matching under identical synthetic inputs. No real market validation or competitive superiority claims from synthetic results.

## Existing evidence boundary
`reference/reference_results.json` records five earlier CPU subprocess runs with logical reservation ownership, exact weight recovery, verified risk output and simulated *legacy* settlement. `reference/meter_model.py` is separate integer accounting reference. Re-run both independently; neither establishes integrated metered delivery, GPU allocation or chain execution. Preserve earlier results and add timestamped new logs. Publish evidence manifest with commit SHA, environment, command, observed output, limitations and data provenance. Do not fabricate counts, signatures or benchmarks.
