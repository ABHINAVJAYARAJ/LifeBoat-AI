# LifeBoat G1 terminal

One-screen React/TypeScript market terminal. **The default experience is a presentation fixture, not execution evidence.** It does not run workers, verify computation, sign transactions or move funds. All fixture panels, frames and inspection data remain labelled REPLAY. CPU stays CPU; unavailable measurements stay UNKNOWN.

## Start

Node 22.18+ (Node 24 recommended):

```sh
cd apps/web
npm install
npm run dev
```

Open http://127.0.0.1:5173. `npm run build` produces `dist/`; `npm run preview` serves the static production build locally. `npm test` exercises stream parsing, sequence reconciliation, authentication boundaries, integer accounting and contract validation. `npm run typecheck` checks the frontend.

## Controller integration

1. Start the separately managed controller on `127.0.0.1:8000` and create a run from an authorised controller client. The Vite development server proxies `/api` to it without injecting credentials.
2. An **operator outside the browser** calls `POST /runs/{run_id}/read-token` with the controller admin Bearer credential. The response is `{run_id, token, expires_at}`. The terminal never calls this endpoint and never accepts an admin or legacy static UI credential. Copy only the returned `token` field; do not put admin credentials in the terminal, its build environment, URL or browser storage. Backend static-token compatibility is separate and is not removed by this frontend change.
3. Select **Development replay** in the header, enter the run UUID and operator-issued `lbr1` read token, and choose **Follow run**. It authorizes GET of only that run's snapshot and events, not starting runs or signing. The token is memory-only: not in URLs, local/session storage, source, build environment, inspector, error messages or logs. Disconnect/reload forgets it. The browser parses the documented scope/expiry for local gating and guidance; **only the controller verifies the HMAC**.
4. The application uses same-origin `/api/runs/{id}` and `/api/runs/{id}/events`. For a production frontend host, configure an authenticated same-origin reverse proxy/gateway to the backend. A static Vercel build alone does not proxy the API. Forward `Authorization`, `Last-Event-ID`, SSE headers and streaming bodies without buffering; use HTTPS outside localhost. No external deployment is included.
5. Shared JSON Schemas are imported directly from `packages/schema/json/` and validated with Ajv. Payloads are deliberately not used as snapshot patches: the G0 event payload is untyped. Events newer than the canonical snapshot trigger a refresh; persisted backfill already covered by its watermark does not issue a snapshot GET per event. Keepalive frames maintain stream liveness, not worker freshness. Gaps trigger snapshot reconciliation; missing events are never invented. Event tape is bounded to the most recent 200 observed events. Resume uses `Last-Event-ID`; duplicate/out-of-order sequence numbers never replay an effect. Invalid contracts, wrong-run data and backwards snapshots fail closed. Transient failures retry with bounded backoff. Quiet/broken streams time out after 30 seconds.
6. Expiry comes from the operator-issued token, not a hard-coded lifetime. During its final minute the terminal asks for replacement; **the operator must mint a fresh token** and paste it under **Replace read token** before expiry. No automatic issuer/renewal service exists. Same-run replacement aborts the prior reader, obtains a fresh snapshot and resumes SSE with the retained `Last-Event-ID` and observed history. Changing runs starts with empty data/cursor. At expiry, reads stop without retrying the expired credential; the last authorized snapshot stays visibly historical until replacement. A denied replacement clears previous data. A tab suspended through expiry stops when it resumes.

## Display contracts / limitations

- The browser is a read-only observer, not a signature verifier, scheduler or economic-policy engine. Inspectors expose actual signed fields supplied by the backend, with an explicit independent-verification disclaimer.
- Fixtures illustrate the approved fee gate: proportional fee only after timely seller resume. Seller compensation is independently owed after verified interruption. Backend enforcement belongs to its specialist.
- Fixtures illustrate both no bond and a 25-token funded bond, separately from buyer escrow. 20/5-token claim caps, 1 token per started late minute and zero premium are development parameters, not a guarantee or provider-fault inference. Missing acknowledgements never establish fault in the frontend.
- The replay outcome selector includes a labelled DISPUTED ending. It matches the controller's unallocated disputed ledger: all 50 illustrative tokens stay locked, with zero provider/seller/fee payables and no refund. The optional provider bond stays separate and held; it does not simulate a paid claim. Reset and the completion scenario remain available.
- Collateral status is derived only from the separate collateral ledger and current dispute state. Held and returned balances are shown independently; `CLOSED` never implies the bond was returned. The inspector exposes both claim allocations and exact BigInt conservation. A mismatch overrides the normal status. An absent ledger is UNKNOWN, not an unfunded bond or a guarantee.
- Receipt epoch inspection shows the original seller epoch from signed terms, the latest observed buyer epoch from `swap.committed` / `workload.started`, and the last accepted receipt bound to the same agreement, terms hash and slot. It compares against the lease observed **at acceptance**, not a later failover. Missing, unsafe-number, cross-run and mismatched-commitment fields stay unknown. No buyer epoch is inferred by adding one to the seller epoch. Rejected receipt details are inspectable. This display relies on the controller and does not independently verify signatures, scheduler isolation or the receipt acceptance rule.
- Epoch evidence is limited to the retained event window. After gaps or history eviction, a missing epoch stays unknown even when the snapshot is complete. A previously accepted receipt on an earlier lease remains historical evidence, not authorization for the new epoch.
- Live monetary values remain integer **base units** until a trustworthy mint-decimals/symbol contract exists. The fixture alone uses six-decimal illustrative LBT, never test USDC. No wallet balance is inferred. Accrued payables are not labelled paid. Conservation is checked using BigInt; it does not prove settlement.
- Explorer links appear only for non-replay Devnet ledgers with an actual signature, Devnet network ID, and confirmed/finalized status. Local-validator signatures remain inspectable but receive no public explorer link.
- Worker freshness is timestamp based with the foundation 6-second TTL; an expired heartbeat does not establish freed capacity. Offer expiry is explicit. Mixed CPU/GPU counts are not aggregated as interchangeable hardware.
- The v1 snapshot does not carry typed per-workload progress, market route rankings, offer provenance or verified mint metadata. Live views therefore leave those unknown rather than inferring them from saga state. Live slot owners come only from offers matching the agreed slot IDs. Raw snapshots remain inspectable.
- Optional self-described `metrics` display requires `{name, value: finite number, unit, occurred_at: ISO datetime, source, provenance}`. This is a display convention, **not** a shared-schema change. Other metric shapes are available in the inspector and shown as UNKNOWN in the overview until a typed contract is approved.
- Replay controls affect fixtures only; there is no pause/reset endpoint or destructive failure injection. Reduced motion respects the OS preference and can also be selected in the footer. The inspector uses native modal focus containment, Escape dismissal and focus restoration.

## Operator surface and offline contingency

The terminal opens disconnected, never in a fixture run. The operator can follow an existing run using its scoped read token. One-click execution requires the integration lane's approved server-side runner; the frontend does not invent a start endpoint, accept privileged credentials or call a stored-run creation endpoint and label it execution.

The footer offers an explicit **Offline contingency replay** only while disconnected. Its play/pause, scenario and illustrative-bond controls never enter the controller view. Returning to the operator clears the replay; disconnecting a live observer never starts a replay or cancels backend work.

Controller mode removes unimplemented route comparisons, decorative depth bars and empty p95/throughput/queue tiles. Only self-described `MEASURED` telemetry is rendered. Simulated settlement amounts remain available in the raw snapshot but are not shown as operator money flows; the signed agreement's configured authorisation cap is not a funded balance. Chain-backed allocations keep their exact base units and confirmation labels. Actual returned signatures open a transaction inspector; only confirmed Devnet transactions get public explorer links.

Accepted-unit progress comes from retained `MEASURED`, verifier-sourced receipts bound to the current agreement, terms and slot, not from saga position. Unsafe, mismatched or over-cap counts stay unknown. Measured worker checkpoint/restore acknowledgements expose their signed `subject_sha256` and raw event, without claiming independent browser verification or reference-weight equality. Bounded history can leave either observation unknown.

## Product clarity and accessibility

- The live five-phase lifecycle highlights only the phase of the reported state; it never checks off earlier phases or infers missing events. Disputes, recovery, aborts and rejections have no active normal phase. Plain-language state guidance explains what is known and what still needs evidence. Replay retains its separate frame controls rather than duplicating the live rail.
- Live workload summaries use only reported interruption/resumption flags and observed buyer lease evidence. Completion counts stay unknown without measured progress. Allocated payables are explicitly distinct from confirmed payments; the exact waterfall is also a definition list with units.
- Keyboard skip links focus the terminal, continuity, settlement or evidence region. Dialogs have names and descriptions, start at the connection field or evidence heading, contain keyboard focus, dismiss with Escape and restore the invoking control.
- One polite live region announces connection/state changes, not the per-second age clock, sequence cursor or every event. The complete evidence history stays available on demand. Snapshot age is clamped at zero during updates.

## Integration handoff

Buyer lease absence is never inferred from the bounded event tape. With no observed lease, the card says **Buyer lease unknown** until retained events form a contiguous history from sequence 1 through the snapshot watermark. This covers loading snapshots and running/closed runs whose lease event has left the 200-event window. Positive retained lease evidence remains visible even when other history is partial.

No backend or shared-contract files are changed. Merge/reconcile the Principal's read-token work separately. CI for this module is isolated in `.github/workflows/web.yml`; it installs the lockfile, checks types, runs Node tests and builds the production bundle. Full real-worker / on-chain acceptance remains a cross-specialist integration gate, not something fixtures establish.
