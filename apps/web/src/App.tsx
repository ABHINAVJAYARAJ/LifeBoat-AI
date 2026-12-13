import { useEffect, useRef, useState } from 'react';
import type { FormEvent, ReactNode } from 'react';
import type { Offer, Provenance, RunEvent } from './contracts.ts';
import { Drawer } from './Drawer.tsx';
import { balance, explorer, money, settlementDescription } from './finance.ts';
import { disputedFixture, fixtureBondTerms, fixtureCollateral, fixtureLedger, fixtureStages, fixtureTime } from './fixtures.ts';
import { collateralView, executionEvidence, negotiationEvidence, receiptEpochs } from './evidence.ts';
import { journey, journeyPhases } from './journey.ts';
import { metricSamples, short, stale, time } from './model.ts';
import { emptyRun, followRun } from './stream.ts';
import type { Connection } from './stream.ts';
import { parseRunReadToken } from './readToken.ts';
import type { RunReadToken } from './readToken.ts';
import { DemoStartError, readOperatorHealth, startDemo } from './demo.ts';
import type { OperatorHealth } from './demo.ts';

const labels: Record<string, string> = {
  OBSERVE: 'Observing capacity', QUOTED: 'Quote received', CONSENTED: 'Consent recorded', FUTURE_LOCKED: 'Future slot held',
  FUNDED: 'Funding recorded', CHECKPOINT_VERIFIED: 'Checkpoint verified', LEASE_REVOKED: 'Lease revoked',
  ISOLATION_CONFIRMED: 'Isolation confirmed', SWAP_COMMITTED: 'Exchange committed', BUYER_RUNNING: 'Buyer running',
  DELIVERY_ACCEPTED: 'Delivery accepted', SELLER_RESUMED: 'Seller resumed', SETTLED: 'Settlement recorded',
  CLOSED: 'Run closed', REJECTED: 'Exchange rejected', ABORTING: 'Aborting safely', RECOVERING: 'Recovery in progress', DISPUTED: 'Dispute open',
};
function Source({ value }: { value: Provenance | string }) { return <span className={`source source-${value.toLowerCase()}`}>{value.replace('_', ' ')}</span>; }
function Panel({ number, title, extra, children, className = '', id }: { number: string; title: string; extra?: ReactNode; children: ReactNode; className?: string; id?: string }) {
  return <section id={id} tabIndex={-1} aria-labelledby={`panel-${number}`} className={`panel ${className}`}><header className="panel-title"><h2 id={`panel-${number}`}><span aria-hidden="true">{number}</span>{title}</h2>{extra}</header>{children}</section>;
}
function Empty({ children }: { children: ReactNode }) { return <div className="empty">{children}</div>; }
function Progress({ value, label }: { value: number | null; label: string }) {
  return <div className="progress" role="img" aria-label={label}><i style={{ width: `${value ?? 0}%` }} /></div>;
}
function Json({ value }: { value: unknown }) { return <pre>{JSON.stringify(value, null, 2)}</pre>; }

export default function App() {
  const [mode, setMode] = useState<'replay' | 'live'>('live');
  const [stage, setStage] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [bond, setBond] = useState(false);
  const [outcome, setOutcome] = useState('complete');
  const [reduced, setReduced] = useState(() => matchMedia('(prefers-reduced-motion: reduce)').matches);
  const [run, setRun] = useState(emptyRun);
  const [connection, setConnection] = useState<Connection>('closed');
  const [error, setError] = useState('');
  const [runId, setRunId] = useState('');
  const [session, setSession] = useState<RunReadToken | null>(null);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState<DemoStartError | null>(null);
  const [operatorHealth, setOperatorHealth] = useState<OperatorHealth | null>(null);
  const [formError, setFormError] = useState('');
  const [drawer, setDrawer] = useState<{ title: string; data?: unknown; connect?: boolean } | null>(null);
  const [filter, setFilter] = useState<'all' | 'cpu' | 'gpu'>('all');
  const [now, setNow] = useState(Date.now());
  const [lastRefresh, setLastRefresh] = useState<number | null>(null);
  const tokenRef = useRef<HTMLInputElement>(null);
  const runRef = useRef(run);
  const marketQuote = useRef<RunEvent | null>(null);
  const activeRead = useRef<AbortController | null>(null);
  const startRequest = useRef<AbortController | null>(null);
  const startInFlight = useRef(false);
  const retryRef = useRef(0);
  const [retry, setRetry] = useState(0);
  const snapshot = mode === 'live' ? run.snapshot : null;
  const replay = mode === 'replay';
  const tokenExpired = !!session && connection !== 'error' && now >= session.expiresAt;
  const renewSoon = !!session && connection !== 'error' && session.expiresAt - now <= 60_000;
  const frames = fixtureStages.map((frame, index) => index === 7 && outcome === 'disputed' ? disputedFixture : frame);
  const fixture = frames[stage];
  const simulatedLedger = !replay && snapshot?.ledger?.settlement_mode === 'simulated';
  const ledger = replay ? fixtureLedger(stage, outcome === 'disputed' && stage === 7) : simulatedLedger ? null : snapshot?.ledger ?? null;
  const terms = snapshot?.agreement?.terms;
  const state = replay ? fixture.state : snapshot?.state;
  const canStart = !session || state === 'CLOSED' || state === 'REJECTED';
  const chainMode = replay ? 'OFFLINE REPLAY · NO CHAIN PAYMENTS' : !operatorHealth ? 'CHAIN MODE · CHECKING' : !operatorHealth.available ? 'CONTROLLER UNREACHABLE · CHAIN UNKNOWN' : operatorHealth.settlementMode === 'simulated' ? 'SIMULATED · NO CHAIN PAYMENTS' : operatorHealth.settlementMode === 'local_validator' ? 'CHAIN · LOCAL VALIDATOR' : operatorHealth.settlementMode === 'devnet' ? 'CHAIN · DEVNET' : 'CHAIN MODE UNKNOWN';
  const guidance = state ? journey[state] : null;
  const dangerous = !!state && ['REJECTED', 'ABORTING', 'RECOVERING', 'DISPUTED'].includes(state);
  const source = replay ? 'REPLAY' : 'UNKNOWN';
  const unit = replay ? 'LBT' : 'base units';
  const amount = (value: string | null | undefined) => replay ? money(value) : value == null ? '—' : BigInt(value).toLocaleString('en-US');
  const offers = snapshot?.offers.filter(offer => filter === 'all' || offer.resource_class === filter) ?? [];
  const metrics = metricSamples(snapshot).filter(metric => metric.provenance === 'MEASURED');
  const explorerUrl = explorer(ledger, replay, operatorHealth?.available ? operatorHealth.settlementMode : null);
  const allocations = ledger ? [ledger.provider_payable_base_units, ledger.seller_payable_base_units,
    ledger.fee_payable_base_units, ledger.refund_base_units, ledger.remaining_locked_base_units] : [];
  const escrow = ledger?.escrow_base_units ?? terms?.escrow_base_units ?? (replay ? '50000000' : null);
  const conserved = ledger ? balance(ledger) : null;
  const collateral = replay ? fixtureCollateral(bond) : simulatedLedger ? null : snapshot?.collateral ?? null;
  const collateralState = collateralView(collateral, state === 'DISPUTED');
  const epochEvidence = receiptEpochs(snapshot, run.events);
  const execution = executionEvidence(snapshot, run.events);
  const checkpointLabel = execution.checkpoint?.event.type === 'workload.resumed' ? 'Restore acknowledgement' : 'Checkpoint acknowledgement';
  const negotiation = negotiationEvidence(snapshot, [...(marketQuote.current ? [marketQuote.current] : []), ...run.events]);
  const epochs = replay ? { seller: 1, buyer: stage >= 4 ? 2 : null, accepted: stage >= 5 ? 2 : null, matches: null } : epochEvidence;
  const epochLabel = (value: number | null) => value === null ? '—' : String(value);
  const open = (title: string, data: unknown) => setDrawer({ title, data });
  const openConnection = () => { if (startInFlight.current) return; setFormError(''); setDrawer({ title: session ? 'Replace token or change run' : 'Connect to a controller run', connect: true }); };

  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 1_000); return () => clearInterval(timer); }, []);
  useEffect(() => () => startRequest.current?.abort(), []);
  useEffect(() => {
    const abort = new AbortController();
    void readOperatorHealth(abort.signal).then(health => { if (!abort.signal.aborted) setOperatorHealth(health); });
    return () => abort.abort();
  }, []);
  useEffect(() => {
    if (!playing || !replay) return;
    if (stage === fixtureStages.length - 1) { setPlaying(false); return; }
    const timer = setTimeout(() => setStage(value => value + 1), reduced ? 1_800 : 1_250);
    return () => clearTimeout(timer);
  }, [stage, playing, replay, reduced]);
  useEffect(() => {
    if (!session || mode !== 'live') return;
    const abort = new AbortController();
    activeRead.current = abort;
    setError('');
    void followRun({ ...session, initialState: runRef.current, signal: abort.signal,
      onData: data => { if (!abort.signal.aborted) {
        if (!data.snapshot) marketQuote.current = null;
        else { const observed = negotiationEvidence(data.snapshot, data.events); if (observed) marketQuote.current = observed.event; }
        runRef.current = data; setRun(data); setLastRefresh(data.snapshot ? Date.now() : null);
      } },
      onConnection: (value, message) => { if (!abort.signal.aborted) { setConnection(value); setError(message ?? ''); } },
    });
    return () => abort.abort();
  }, [session, mode, retry]);

  function follow(credential: RunReadToken) {
    activeRead.current?.abort();
    if (session?.runId !== credential.runId) { marketQuote.current = null; runRef.current = emptyRun(); setRun(runRef.current); setLastRefresh(null); }
    setRunId(credential.runId); setSession(credential); setPlaying(false); setMode('live'); setDrawer(null); setFormError(''); setStartError(null);
  }
  async function beginDemo() {
    if (startInFlight.current) return;
    startInFlight.current = true;
    const abort = new AbortController();
    startRequest.current = abort;
    setStarting(true); setStartError(null);
    try {
      const health = await readOperatorHealth(abort.signal);
      if (abort.signal.aborted) return;
      setOperatorHealth(health);
      if (!health.available) throw new DemoStartError('Controller unavailable. No start request was sent. Restore the local platform or follow an existing run.', 'retry');
      if (!health.settlementMode) throw new DemoStartError('Chain mode is unknown. No start request was sent. Check the local operator configuration or follow an existing run.', 'retry');
      const credential = await startDemo(abort.signal);
      if (!abort.signal.aborted) follow(credential);
    } catch (error) {
      if (!abort.signal.aborted) setStartError(error instanceof DemoStartError ? error : new DemoStartError('Start result unknown. Follow the existing run; do not retry automatically.', 'observe'));
    } finally {
      startInFlight.current = false;
      if (!abort.signal.aborted) setStarting(false);
    }
  }
  function connect(event: FormEvent) {
    event.preventDefault();
    const token = tokenRef.current?.value.trim() ?? '';
    try {
      const next = parseRunReadToken(token, runId);
      if (tokenRef.current) tokenRef.current.value = '';
      follow(next);
    } catch (error) { if (tokenRef.current) tokenRef.current.value = ''; setFormError((error as Error).message); }
  }
  function disconnect() { activeRead.current?.abort(); marketQuote.current = null; runRef.current = emptyRun(); setSession(null); setConnection('closed'); setMode('live'); setRun(runRef.current); setLastRefresh(null); setPlaying(false); setStage(0); setError(''); }
  function inspectOffer(offer: Offer) { open('Capacity offer · signed fields', { received_in_snapshot: lastRefresh && new Date(lastRefresh).toISOString(), offer }); }

  return <div className={`app ${reduced ? 'reduced-motion' : ''}`}>
    <a className="skip" href="#terminal">Skip to terminal</a>
    <a className="skip" href="#continuity">Skip to workload continuity</a>
    <a className="skip" href="#settlement">Skip to settlement balances</a>
    <a className="skip" href="#events">Skip to execution evidence</a>
    <p className="sr-only" role="status" aria-atomic="true">{replay ? `Offline replay. ${playing ? 'Playing.' : 'Paused.'} ${labels[state!]}.` : starting ? 'Requesting one real demonstration run.' : startError?.message ?? (!session ? 'Ready to start a demonstration or follow an existing run.' : tokenExpired ? 'Read token expired. Replace it to resume updates.' : error || `${connection}. ${state ? labels[state] : 'Waiting for controller state'}.${renewSoon ? ' Read token expires soon. Ask the operator for a replacement.' : ''}`)}</p>
    <header className="topbar"><a className="brand" href="#terminal" aria-label="LifeBoat compute exchange">
      <svg width="25" height="25" viewBox="0 0 28 28" fill="none" aria-hidden="true"><path d="M4 9h20l-5 13H9L4 9Z" stroke="currentColor" strokeWidth="1.6"/><path d="M9 9 14 3l5 6M9 15h10" stroke="currentColor" strokeWidth="1.6"/></svg>
      LifeBoat<span className="brand-rule" /> <span className="brand-sub">COMPUTE EXCHANGE</span></a>
      <div className="header-controls"><a href="?" target="_blank" rel="noopener noreferrer">Product story <span aria-hidden="true">↗</span><span className="sr-only"> (opens a new tab; this observer stays connected)</span></a><span className="environment">{replay ? 'OFFLINE CONTINGENCY' : 'OPERATOR TERMINAL'}</span>
        <button className="connection-button" onClick={openConnection} disabled={starting}>
          <span className={`dot ${replay ? 'purple-dot' : connection === 'following' ? 'neutral-dot' : 'amber-dot'}`} />
          {replay ? 'Offline replay' : !session ? 'Connect observer' : tokenExpired ? 'Read token expired' : connection === 'following' ? 'Controller connected' : connection === 'closed' ? 'Stream complete' : connection}</button>
      </div></header>

    <main id="terminal" tabIndex={-1}><section className="intro"><div><div className="eyebrow">{!replay && snapshot ? <>Run <span className="mono">{snapshot.run_id}</span> · {snapshot.scenario_id}</> : 'A market for scheduling flexibility'}</div>
      <h1>{replay ? fixture.title : guidance?.title ?? 'Compute continuity, without the guesswork.'}</h1>
      <p>{replay ? fixture.detail : guidance?.detail ?? 'Start one autonomous CPU run. Follow signed receipts, workload recovery and settlement in the configured chain mode.'}</p>
    </div><div className="primary-controls">{replay ? <><button className="primary" onClick={() => {
      if (stage === 7) setStage(0); setPlaying(value => !value);
    }}>{playing ? 'Pause offline replay' : stage > 0 && stage < 7 ? 'Continue offline replay' : 'Play offline replay'}<span aria-hidden="true">{playing ? 'Ⅱ' : '↗'}</span></button>
      <button className="text-button" onClick={disconnect}>Return to operator</button></> : starting ? <button className="primary" disabled aria-busy="true">Starting run…</button> : <><button className="primary" onClick={canStart && startError?.recovery !== 'observe' ? beginDemo : openConnection}>{canStart && startError?.recovery !== 'observe' ? session ? 'Start another demonstration' : 'Start demonstration' : !session ? 'Follow existing run' : renewSoon ? 'Replace read token' : 'Change run / token'} <span aria-hidden="true">↗</span></button>
      {session ? <button className="text-button" onClick={disconnect}>Disconnect</button> : canStart && startError?.recovery !== 'observe' && <button className="text-button" onClick={openConnection}>Follow existing run</button>}</>}</div></section>

    <div className={`truth-strip ${!replay && (error || startError || renewSoon) ? 'warning-strip' : ''}`}>
      <div><Source value={replay ? 'REPLAY' : !snapshot || error || startError || starting || tokenExpired || snapshot.error ? 'UNKNOWN' : 'MEASURED'} /><span>{replay ? 'Presentation fixtures only. No workers, verifier, provider or blockchain connected.' : starting ? 'Requesting the local autonomous lifecycle. Waiting for the controller; no progress is assumed.' : startError?.message ?? (tokenExpired ? `Read token expired. ${snapshot ? 'Snapshot retained; replace' : 'Replace'} the token to resume updates.` : error || snapshot?.error || (!snapshot ? 'Local operator start only. No admin or signing credential enters the browser.' : renewSoon ? 'Read token expires soon. Ask the operator for a replacement.' : 'Controller-reported evidence. The run token permits observation only.'))}</span></div>
      {replay ? <div className="replay-options"><label className="sr-only" htmlFor="replay-outcome">Replay outcome</label><select id="replay-outcome" value={outcome} onChange={event => { setOutcome(event.target.value); setStage(0); setPlaying(false); }}><option value="complete">Completion scenario</option><option value="disputed">Disputed scenario</option></select><label className="bond-toggle"><input type="checkbox" checked={bond} onChange={event => setBond(event.target.checked)} />Illustrate funded bond</label></div> :
        <span className="mono"><span aria-label="Configured chain mode">{chainMode}</span> · {session && connection !== 'error' && <span title={`Token expiry reported in its scope; controller verifies it: ${new Date(session.expiresAt).toISOString()}`}>{tokenExpired ? 'Expired' : `Token ${Math.max(0, Math.ceil((session.expiresAt - now) / 1_000))}s`} · </span>}{lastRefresh ? `Snapshot ${Math.max(0, Math.floor((now - lastRefresh) / 1_000))}s ago · seq ${snapshot?.latest_seq}` : 'No snapshot yet'}{connection === 'stale' && !tokenExpired ? <button onClick={() => setRetry(++retryRef.current)}>Retry</button> : null}</span>}
    </div>

    <section className="summary" aria-label="Exchange summary"><div><span className="eyebrow">Current state</span><strong className={dangerous ? 'amber' : 'accent'}>{state ? labels[state] : 'Not connected'}</strong><small>{replay ? 'Illustrative saga' : tokenExpired ? 'Retained controller snapshot' : 'Controller-confirmed state'}</small></div>
      <div><span className="eyebrow">Buyer authorisation</span><strong>{amount(escrow)}<em> {unit}</em></strong><small>{escrow ? 'Configured cap · not a wallet balance' : 'UNKNOWN · no agreement'}</small></div>
      <div><span className="eyebrow">Provider accrued</span><strong>{amount(ledger?.provider_payable_base_units)}<em> {unit}</em></strong><small>{ledger ? `${ledger.provenance} · ${ledger.settlement_mode.replace('_', ' ')}` : 'UNKNOWN · awaiting ledger'}</small></div>
      <div><span className="eyebrow">Seller compensation</span><strong>{amount(ledger?.seller_payable_base_units)}<em> {unit}</em></strong><small>Owed after verified interruption</small></div>
    </section>

    <div className="terminal-grid"><Panel number="01" title="Capacity market" extra={<Source value={source} />}>
      <div className="section-heading"><h3>Eligible supply</h3>{(replay || snapshot?.offers.length) ? <label className="select-label"><span className="sr-only">Filter resource class</span><select value={filter} onChange={event => setFilter(event.target.value as typeof filter)}><option value="all">All assets</option><option value="cpu">CPU</option><option value="gpu">GPU</option></select></label> : null}</div>
      <div className="depth"><div><span>Offered units</span><b>{replay ? (filter === 'gpu' ? '0' : '1 CPU') : offers.length ? ['cpu', 'gpu'].map(resource => `${offers.filter(offer => offer.resource_class === resource && Date.parse(offer.expires_at) > now).reduce((sum, offer) => sum + BigInt(offer.quantity), 0n)} ${resource.toUpperCase()}`).join(' / ') : '—'}</b></div>
        {replay && <div className="depth-track"><i style={{ width: filter !== 'gpu' ? '100%' : '0%' }} /></div>}
        <small>{replay ? 'One illustrative CPU entitlement · not measured capacity' : 'Unexpired offers only · an offer is not proof of hardware'}</small></div>
      <div className="table-wrap"><table className="market-table"><thead><tr><th>Resource / owner</th><th>Rate¹</th><th>Eligibility</th></tr></thead><tbody>
        {replay && filter !== 'gpu' ? <tr className="selected-row"><td><button onClick={() => open('Illustrative capacity offer', { provenance: 'REPLAY', resource: 'CPU', quantity: 1, billing_unit: 'accepted risk calculation', rate_base_units: '12000', lease_epoch: 1, signed: false })}>CPU · local lab <span>Research renter · epoch 1</span></button></td><td>0.012</td><td><span className="accent">Illustrative</span></td></tr> :
          offers.map(offer => <tr key={offer.offer_id}><td><button onClick={() => inspectOffer(offer)}>{offer.quantity} {offer.resource_class.toUpperCase()} · {short(offer.provider_id)}<span>{short(offer.owner_id)} · epoch {offer.lease_epoch}</span></button></td><td>{amount(offer.rate_base_units)}</td><td className={Date.parse(offer.expires_at) <= now ? 'amber' : ''}>{Date.parse(offer.expires_at) <= now ? 'Expired' : offer.transfer_allowed ? 'Transfer allowed' : 'Restricted'}<span className="row-time">Until {time(offer.expires_at)}</span></td></tr>)}
      </tbody></table></div>
      {(!replay && !offers.length) || (replay && filter === 'gpu') ? <Empty>No {filter === 'all' ? '' : filter.toUpperCase() + ' '}offers reported. No capacity is assumed.</Empty> : null}
      <p className="table-note">{replay ? '¹ LBT per accepted unit · six-decimal G1 display' : '¹ Integer base units / accepted unit · mint metadata unverified'}</p>
      {replay && <><div className="section-heading ruled"><h3>Acquisition paths</h3><span className="tiny muted">Incremental cash</span></div>
      <div className="route"><span>Existing / reserve</span><span className="muted">{replay ? 'Unavailable in fixture' : 'Not reported'}</span></div>
      <div className="route"><span>External spot</span><span>{replay ? '60.00 LBT' : 'Unknown'}</span></div>
      <div className="route route-active"><span>Compensated exchange</span><span>{replay ? '30.00 LBT' : 'Inspect market output'}</span></div>
      <p className="table-note">REPLAY · configured comparison, not a provider quote</p></>}
      {!replay && negotiation && <><div className="section-heading ruled"><h3>Negotiation outcome</h3><Source value="CONFIGURED" /></div>
        <p className="allocation-note">{negotiation.live ? 'Controller reports live model negotiation' : negotiation.fallback ? 'NOT LIVE · deterministic fallback' : 'Negotiation mode unknown'}</p>
        {negotiation.mode && <p className="table-note">{negotiation.mode}</p>}
        {negotiation.currentOfferId && negotiation.futureOfferId && <button className="evidence-link" aria-label={`Inspect selected current offer ${negotiation.currentOfferId} and future offer ${negotiation.futureOfferId}`} onClick={() => open('Selected offers · agreement binding', { current_offer_id: negotiation.currentOfferId, future_offer_id: negotiation.futureOfferId, event: negotiation.event, agreement: snapshot?.agreement, note: 'Controller-reported selection, not independent proof of capacity reservation or payment.' })}>Current {short(negotiation.currentOfferId)} → future {short(negotiation.futureOfferId)} <span>↗</span></button>}
        <p className="table-note mono">Bound terms · {short(snapshot?.agreement?.terms_hash)}</p>
        <dl className="payouts" aria-label="Quoted economics in integer base units">{[
          ['Quoted cash', negotiation.cash], ['Economic cost estimate', negotiation.economic],
          ['Seller compensation', negotiation.sellerCompensation], ['Seller net estimate', negotiation.sellerNet],
        ].filter(([, value]) => value !== null).map(([label, value]) => <div className="payout" key={label}><dt>{label}</dt><dd><strong>{amount(value)}</strong></dd></div>)}</dl>
        <button className="evidence-link" onClick={() => open('Negotiation result · controller-reported evidence', { event: negotiation.event, agreement: snapshot?.agreement, note: 'Quoted integer base units, not funds paid. Model selection cannot override signed terms or deterministic policy.' })}>Inspect decision & agreement <span>↗</span></button>
      </>}
      {(replay || Boolean(snapshot?.workers.length)) && <><div className="section-heading ruled"><h3>Worker inventory</h3><span className="tiny muted">Heartbeat / UTC</span></div>
      {replay ? <div className="inventory-row"><div><b>CPU · single-host scenario</b><small>No physical worker connected</small></div><Source value="REPLAY" /></div> : snapshot?.workers.map(worker =>
        <button className="inventory-row" key={worker.worker_id} onClick={() => open('Worker registration & telemetry', { capacity_provenance: 'CONFIGURED', note: 'Declared capacity is not independent proof of hardware ownership or provider authority.', worker })}><div><b>{worker.capacity} {worker.resource_class.toUpperCase()} · {short(worker.worker_id)}</b><small>{time(worker.last_seen_at)} · epoch {worker.lease_epoch} · CONFIGURED capacity</small></div><span className={stale(worker.last_seen_at, now) ? 'amber' : 'muted'}>{stale(worker.last_seen_at, now) ? 'Stale' : worker.status}</span></button>)}</>}
      <div className="market-footer"><span className="dot purple-dot" />{replay ? 'Reference scenario · fictional counterparties' : snapshot?.workers.length ? 'Provider authority is checked by the controller' : 'No authenticated workers reported.'}</div>
    </Panel>

    <Panel id="continuity" number="02" title="Workload continuity" extra={<span className={`state-label ${dangerous ? 'amber' : ''}`}>{state ?? 'UNKNOWN'}</span>} className="continuity">
      {!replay && <ol className="journey" aria-label="Run lifecycle; highlighted phase is current, other phases are not verified complete">{journeyPhases.map((phase, index) => <li key={phase} aria-current={guidance?.phase === index ? 'step' : undefined}><span aria-hidden="true">{index + 1}</span>{phase}</li>)}</ol>}
      <div className="workload-pair">{['Urgent buyer', 'Flexible seller'].map((role, index) => {
        const tenant = index === 0 ? terms?.buyer_id : terms?.seller_id;
        const workload = snapshot?.workloads.find(item => item.tenant_id === tenant);
        const progress = replay ? index === 0 ? stage >= 5 ? 100 : 0 : stage >= 6 ? 100 : 40 : null;
        return <div className={`workload ${index ? 'seller' : 'buyer'}`} key={role}><div className="eyebrow">{role}</div><h3>{replay ? index ? 'Research lab' : 'Meridian · risk desk' : short(tenant)}</h3>
          <p>{replay ? index ? 'Deterministic training · CPU' : 'Synthetic risk calculations · CPU' : workload ? `${workload.resource_class.toUpperCase()} · ${workload.verification_policy}` : 'Workload not reported'}</p>
          {replay ? <><div className="workload-value">{index ? stage >= 6 ? '100' : '40' : stage >= 5 ? '1,000' : '0'}<span>{index ? ' / 100 steps' : ' / 1,000 accepted'}</span></div>
          <Progress value={progress} label={`${role}: ${progress}% illustrative progress`} /></> : <div className="workload-observation"><b>{index ? snapshot?.resumed ? 'Resumption reported' : snapshot?.interrupted ? 'Interruption reported' : 'Awaiting interruption evidence' : execution.acceptedUnits !== null ? `${execution.acceptedUnits.toLocaleString()}${execution.limit !== null ? ` / ${execution.limit.toLocaleString()}` : ''} accepted units` : epochEvidence.buyerObservation}</b><small>{index ? execution.checkpoint ? `Checkpoint ${short(execution.checkpoint.digest)}` : 'Checkpoint not yet observed' : execution.receipt ? `Verifier receipt · ${time(execution.receipt.occurred_at)} UTC` : 'Awaiting accepted receipt'}</small></div>}
          <small>{replay ? index ? stage >= 6 ? 'Fixture resumed within deadline' : stage >= 3 ? 'Fixture checkpoint preserved' : 'Fixture running in current slot' : stage >= 5 ? 'Fixture delivery accepted' : stage >= 4 ? 'Fixture workload started' : 'Awaiting immediate capacity' : workload ? `Deadline ${time(workload.deadline_at)} UTC` : 'UNKNOWN · awaiting workload evidence'}</small>
          {workload && <button className="inline-button" aria-label={`Inspect commitment for ${role.toLowerCase()} workload`} aria-haspopup="dialog" onClick={() => open(`${role} workload commitment`, workload)}>Inspect commitment ↗</button>}
        </div>;
      })}</div>
      <div className="section-heading ruled"><h3>Reservation ownership</h3><span className="tiny muted">Entitlements, not utilisation</span></div>
      <div className="ownership"><div className="timeline-axis"><span>Capacity window</span><span>NOW</span><span>LATER</span></div>
        <div className="timeline-row"><span>{replay ? 'Original' : 'Slot owner'}</span><div className="slot seller-slot">{replay ? 'Research lab' : short(snapshot?.offers.find(offer => offer.slot_id === terms?.current_slot_id)?.owner_id)}<small>{replay ? 'CPU · epoch 1' : terms ? short(terms.current_slot_id) : 'Current slot unknown'}</small></div><div className="slot buyer-slot">{replay ? 'Meridian' : short(snapshot?.offers.find(offer => offer.slot_id === terms?.future_slot_id)?.owner_id)}<small>{replay ? 'CPU · epoch 1' : terms ? short(terms.future_slot_id) : 'Future slot unknown'}</small></div></div>
        {replay && <div className="timeline-row"><span>Exchanged</span><div className={`slot ${stage >= 4 ? 'buyer-slot' : 'pending-slot'}`}>{stage >= 4 ? 'Meridian' : 'Awaiting transfer'}<small>{stage >= 4 ? 'Current entitlement · epoch 2' : 'Not committed'}</small></div><div className={`slot ${stage >= 4 ? 'seller-slot' : 'pending-slot'}`}>{stage >= 4 ? 'Research lab' : 'Later slot held'}<small>{stage >= 4 ? 'Future entitlement · epoch 2' : 'Requires compatible capacity'}</small></div></div>}
      </div>
      <div className="handover-note"><span aria-hidden="true">↳</span>{replay ? 'REPLAY · illustrative ownership, not a physical transfer' : 'Owners shown only from snapshot offers; missing owners remain unknown.'}</div>
      <div className="section-heading ruled"><h3>Execution evidence</h3>{(replay || snapshot) && <button className="inline-button" onClick={() => open('Raw snapshot & metric provenance', replay ? { provenance: 'REPLAY', measured_execution: false, note: 'Presentation fixture; no execution timings or signatures are fabricated.' } : snapshot)}>Inspect ↗</button>}</div>
      {!!metrics.length && <div className="telemetry">{metrics.slice(0, 3).map((metric, index) => <button key={index} onClick={() => open(metric.name, metric)}><span className="eyebrow">{metric.name}</span><b>{metric.value.toLocaleString()} <small>{metric.unit}</small></b><small>{metric.provenance} · {time(metric.occurred_at)} UTC{stale(metric.occurred_at, now) ? ' · stale' : ''}</small></button>)}</div>}
      {!replay && execution.checkpoint && <button className="evidence-link" onClick={() => open(`${checkpointLabel} · controller evidence`, execution.checkpoint!.event)}>{checkpointLabel} · {short(execution.checkpoint.digest)} <span>↗</span></button>}
      <button className={`epoch-strip ${epochs.matches === false ? 'epoch-mismatch' : ''}`} onClick={() => open('Receipt epoch handover', replay ? { provenance: 'REPLAY', ...epochs, signature_verified: false } : { ...epochEvidence, retained_events: run.events.length, note: 'Controller evidence only. Not an independent signature or physical-isolation verification. Missing history stays unknown.' })}>
        <span className="eyebrow">Receipt epoch handover <span aria-hidden="true">↗</span></span>
        <span className="epoch-values"><span>Seller <b>{epochLabel(epochs.seller)}</b></span><span aria-hidden="true">→</span><span>Buyer <b>{epochLabel(epochs.buyer)}</b></span><span>Receipt <b>{epochLabel(epochs.accepted)}</b></span></span>
        <small>{replay ? 'REPLAY · illustrative fencing, not signed evidence' : epochs.matches === false ? 'Receipt / lease mismatch · inspect evidence' : epochEvidence.rejectionIsLatest ? 'Rejected receipt recorded · inspect reason' : epochs.buyer !== null ? 'Last observed epochs · inspect controller evidence' : 'UNKNOWN · awaiting lease and receipt evidence'}</small>
      </button>
    </Panel>

    <Panel id="settlement" number="03" title="Metered settlement" extra={<Source value={ledger?.provenance ?? source} />}>
      <div className="escrow-heading"><span className="eyebrow">{ledger ? 'Agreement escrow' : 'Maximum authorisation'}</span><div className="escrow-value">{amount(escrow)}<span> {unit}</span></div><p>{replay ? 'Illustrative test token · no funds moved' : ledger ? `${ledger.settlement_mode.replace('_', ' ')} · chain ${ledger.chain_status}` : simulatedLedger ? 'Configured cap · simulated balances withheld' : 'No chain-backed ledger reported'}</p></div>
      <p id="settlement-context" className="allocation-note">{simulatedLedger ? 'Controller uses simulated settlement. No payment amounts are shown.' : settlementDescription(ledger, replay)}</p>
      {ledger && <><div className="waterfall" aria-hidden="true">{allocations.map((amount, index) => <i key={index} className={`allocation-${index}`} style={{ flex: BigInt(ledger.escrow_base_units) > 0n ? Number(BigInt(amount) * 100_000n / BigInt(ledger.escrow_base_units)) : 0 }} />)}</div>
      <dl className="payouts" aria-label={`Escrow allocation in ${unit}`} aria-describedby="settlement-context">{['Provider accrued', 'Seller allocated', 'Fee allocated', 'Refund allocated', 'Still locked'].map((label, index) => <div className="payout" key={label}><dt><i className={`allocation-${index}`} aria-hidden="true" />{label}</dt><dd><strong>{amount(allocations[index])}</strong></dd></div>)}</dl>
      <div className="ledger-check"><span>{conserved ? 'Allocation conserves escrow' : 'Ledger mismatch · do not trust totals'}</span><span className={conserved === false ? 'red' : 'muted'}>{conserved ? '=' : '≠'}</span></div></>}
      <div className="settlement-terms"><p><b>Meter</b>{replay ? '0.012 LBT / accepted risk calculation' : terms ? `${amount(terms.rate_base_units)} base units / accepted unit` : 'UNKNOWN · no signed terms'}</p><p><b>Fee gate</b>Seller resumes within agreed deadline</p><p><b>Fee cap</b>{replay ? '0.003 / accepted unit · 3.00 LBT cap' : terms ? `${amount(terms.fee_rate_base_units)} / unit · ${amount(terms.fee_cap_base_units)} base units cap` : 'UNKNOWN'}</p></div>
      <div className="section-heading ruled"><h3>Provider collateral</h3><span className="tiny muted">Separate from buyer escrow</span></div>
      <div className="collateral"><div className="collateral-head"><strong>{amount(collateral?.bond_base_units)}<span> {unit}</span></strong><span className={collateralState.status === 'Ledger mismatch' ? 'red' : 'amber'}>{collateralState.status}</span></div>
        <div className="bond-balances"><span>Held <b>{amount(collateral?.remaining_locked_base_units)}</b></span><span>Returned <b>{amount(collateral?.returned_base_units)}</b></span></div>
        <small>{state === 'DISPUTED' ? 'Dispute is not a fault verdict. No automatic bond release.' : collateralState.held && BigInt(collateralState.held) > 0n ? 'Bond remains locked, even if the run is closed.' : collateral ? 'Claims and allocation are separate from buyer escrow.' : 'UNKNOWN · no collateral ledger'}</small>
      </div>
      <button className="evidence-link" onClick={() => open('Terms, consents & separate ledgers', { provenance: replay ? 'REPLAY' : collateral?.provenance ?? 'UNKNOWN', agreement: snapshot?.agreement, ledger, collateral, replay_bond_terms: replay && bond ? fixtureBondTerms : null, collateral_conserves_bond: collateralState.conserved, bond_state: collateralState.status })}>Inspect agreement & ledgers <span>↗</span></button>
      <div className="chain-note"><span className="eyebrow">Chain evidence</span>{!replay && ledger?.tx_signature ? <><button className="evidence-link" onClick={() => open('Chain transaction · controller-reported confirmation', { signature: ledger.tx_signature, status: ledger.chain_status, network_id: ledger.network_id, settlement_mode: ledger.settlement_mode, provenance: ledger.provenance })}>{short(ledger.tx_signature)} · {ledger.chain_status} <span>↗</span></button>{explorerUrl && <a href={explorerUrl} target="_blank" rel="noreferrer">View confirmed Devnet transaction ↗</a>}</> : <p>{replay ? 'Not submitted · fixture ledger only' : 'No transaction signature reported'}</p>}</div>
    </Panel></div>

    <section id="events" tabIndex={-1} className="event-panel" aria-labelledby="event-heading"><header className="panel-title"><h2 id="event-heading"><span aria-hidden="true">04</span>Execution tape</h2><div className="event-tools"><span className="tiny muted">{replay ? `Fixture frame ${stage + 1} / ${fixtureStages.length}` : `${run.events.length} recent events · cursor ${run.cursor}`}</span><button className="inline-button" onClick={() => open('Event envelope & history', replay ? { provenance: 'REPLAY', frames: frames.slice(0, stage + 1), source_timestamp: fixtureTime } : run.events)}>Full evidence ↗</button></div></header>
      <div className="event-tape" role="region" aria-label="Recent execution events, newest first">{replay ? frames.slice(Math.max(0, stage - 2), stage + 1).reverse().map((frame, index) => <button className="event-row" key={frame.state} onClick={() => open('Development replay frame', { ...frame, provenance: 'REPLAY', occurred_at: fixtureTime, simulated: true })}><time>{time(fixtureTime)}</time><Source value="REPLAY" /><span className={index === 0 ? 'accent mono' : 'mono'}>{frame.event}</span><span>{frame.detail}</span><span aria-hidden="true">↗</span></button>) : run.events.length ? run.events.slice(-3).reverse().map(event => <button className="event-row" key={event.seq} onClick={() => open(`Event #${event.seq} · ${event.type}`, event)}><time>{time(event.occurred_at)}</time><Source value={event.provenance} /><span className="mono">{event.type}</span><span>#{event.seq} · {event.source}</span><span aria-hidden="true">↗</span></button>) : <Empty>{session ? 'Waiting for persisted events. Keepalive traffic does not imply execution.' : 'Connect a run to see persisted controller events.'}</Empty>}</div></section>
    <footer className="footer"><span>{replay ? 'OFFLINE REPLAY · NO LIVE EXECUTION' : 'CONTROLLER EVIDENCE'}<span className="footer-separator">/</span>CPU is CPU. No connected-provider or production claims.</span>{!session && !replay && !starting && <button className="text-button" onClick={() => { setFilter('all'); setMode('replay'); }}>Offline contingency replay</button>}<label><input type="checkbox" checked={reduced} onChange={event => setReduced(event.target.checked)} />Reduced motion</label><span className="mono">UTC</span></footer>
    </main>
    {drawer && <Drawer title={drawer.title} connection={!!drawer.connect} close={() => setDrawer(null)}>{drawer.connect ? <form className="connect-form" onSubmit={connect}>
      <p id="drawer-description">An operator mints a read token outside this browser. It reads only the selected run and expires. This terminal cannot mint or automatically renew credentials.</p>
      <label>Run identifier<input required name="run_id" placeholder="00000000-0000-0000-0000-000000000000" pattern="[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}" value={runId} onChange={event => setRunId(event.target.value)} autoComplete="off" spellCheck={false} /></label>
      <label>Run read token · read-only<input required ref={tokenRef} type="password" name="read_token" aria-describedby="read-token-policy" autoComplete="off" placeholder="lbr1… · runtime only" /></label>
      <p id="read-token-policy" className="form-note">Paste only the token field, never an admin, legacy UI, worker or signing credential. Sent only to this origin’s /api gateway; held in memory until disconnect or reload. Before expiry, ask the operator for a fresh token and replace it here. Same-run replacement preserves observed history and resumes from its event cursor.</p>
      {session && connection !== 'error' && <p className="form-note">Current token expires {new Date(session.expiresAt).toISOString()}. The controller verifies scope and expiry.</p>}
      {formError && <p role="alert" className="amber">{formError}</p>}
      <button className="primary" type="submit">{session ? 'Apply read token' : 'Follow run'} <span aria-hidden="true">↗</span></button>{session && <button type="button" onClick={() => { disconnect(); setDrawer(null); }}>Disconnect & forget token</button>}
    </form> : <><p id="drawer-description" className="inspector-note">{replay ? 'REPLAY · presentation fixture, not signed evidence.' : 'Raw fields from the controller. The browser does not independently verify signatures.'} Amounts are integer base units. No private keys are present.</p><Json value={drawer.data} /></>}</Drawer>}
  </div>;
}
