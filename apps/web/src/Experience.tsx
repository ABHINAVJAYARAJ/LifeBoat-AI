import { useEffect, useRef, useState } from 'react';
import { cashCost, cashSaving, economicSaving, example, recordedEvidence, storySteps, testTokens } from './story.ts';
import { readOperatorHealth } from './demo.ts';
import './experience.css';

function Capacity({ exchanged }: { exchanged: boolean }) {
  return <div className="story-capacity">
    <div className="story-axis"><span>CPU capacity</span><span>Now</span><span>Later</span></div>
    <div className="story-lane"><div><b>Research job</b><small>Flexible timing</small></div>
      <div className={`story-slot ${exchanged ? 'saved' : 'research'}`}>{exchanged ? 'Progress saved' : 'Slot occupied'}</div>
      <div className={`story-slot ${exchanged ? 'research' : 'unassigned'}`}>{exchanged ? 'Resume here' : 'Later capacity'}</div></div>
    <div className="story-lane"><div><b>Urgent analysis</b><small>Needs to start now</small></div>
      <div className={`story-slot ${exchanged ? 'buyer' : 'waiting'}`}>{exchanged ? 'Capacity received' : 'Waiting for access'}</div>
      <div className="story-slot unassigned">{exchanged ? 'Slot exchanged' : 'Can offer later slot'}</div></div>
    <div className="story-diagram-note">{exchanged ? 'Saved checkpoint → safe handover → reserved return' : 'The bottleneck is access, not a lack of useful compute.'}</div>
  </div>;
}

function StageVisual({ step }: { step: number }) {
  if (step === 0 || step === 2) return <Capacity exchanged={step === 2} />;
  if (step === 1) return <div className="story-negotiation">
    <div><span>01 / BUYER</span><b>Start now. Stay within budget.</b><small>Maximum spend: {testTokens(example.budget)} test tokens</small></div>
    <div><span>02 / RESEARCHER</span><b>Compensate the interruption.</b><small>Save progress and reserve a later return.</small></div>
    <div className="story-agreement"><span>03 / AGREEMENT</span><b>A voluntary exchange, within both limits.</b><small>{testTokens(example.researcher)} test tokens for the researcher · policy and consent required</small></div>
  </div>;
  if (step === 3) return <div className="story-verification">
    <span className="story-small-label">ILLUSTRATIVE COMPUTATION</span><div className="story-count">1,000 <span>/ 1,000</span></div>
    <p>accepted risk calculations</p><div className="story-check-track"><span /></div>
    <div className="story-checks"><span>Independent result checks</span><span>Signed receipts</span><span>Duplicate protection</span></div>
    <small>Payment follows accepted work, not a progress animation.</small>
  </div>;
  if (step === 4) return <div className="story-restore">
    <div className="story-restore-top"><span>RESEARCH JOB</span><span>Saved progress preserved</span></div>
    <div className="story-restore-track"><div className="saved-progress">Saved at 40</div><div className="resumed-progress">Resumed → 100</div></div>
    <div className="story-restore-labels"><span>Checkpoint</span><span>Work complete</span></div>
    <div className="story-state-match"><span>Saved state</span><b>=</b><span>Restored state</span></div>
    <p>Illustrative checkpoint match. No worker is running in this tour.</p>
  </div>;
  return <div className="story-settlement">
    <div className="story-waterfall">{[
      ['Provider · checked work', example.provider], ['Researcher · flexibility', example.researcher],
      ['Platform fee', example.fee], ['Returned to buyer', example.refund],
    ].map(([label, value]) => <div key={String(label)}><span>{label as string}</span><b>{testTokens(value as bigint)}</b><i style={{ width: `${Number(value) / Number(example.budget) * 100}%` }} /></div>)}</div>
    <div className="story-total"><span>{testTokens(example.budget)} escrow = {testTokens(cashCost)} spent + {testTokens(example.refund)} returned</span><b>{testTokens(cashSaving)} less cash</b></div>
    <p>Versus a {testTokens(example.alternative)}-token alternative. Economic saving: {testTokens(economicSaving)} after the {testTokens(example.futureSlotValue)}-token value of the later slot.</p>
    <small>Illustrative LBT test tokens. No monetary value, production quote or payment.</small>
  </div>;
}

export default function Experience() {
  const [step, setStep] = useState(0);
  const [started, setStarted] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [offline, setOffline] = useState(false);
  const [reduced, setReduced] = useState(() => matchMedia('(prefers-reduced-motion: reduce)').matches);
  const heading = useRef<HTMLHeadingElement>(null);
  const current = storySteps[step];

  useEffect(() => {
    const abort = new AbortController();
    void readOperatorHealth(abort.signal).then(health => { if (!abort.signal.aborted) setOffline(!health.available); });
    return () => abort.abort();
  }, []);
  useEffect(() => {
    const media = matchMedia('(prefers-reduced-motion: reduce)');
    const change = () => { setReduced(media.matches); if (media.matches) setPlaying(false); };
    media.addEventListener('change', change);
    return () => media.removeEventListener('change', change);
  }, []);
  useEffect(() => {
    if (!started || !playing) return;
    if (step === storySteps.length - 1) { setPlaying(false); return; }
    const timer = setTimeout(() => setStep(value => value + 1), 7_000);
    return () => clearTimeout(timer);
  }, [started, playing, step]);

  function begin() { setStep(0); setStarted(true); setPlaying(!reduced); heading.current?.focus(); }
  function select(index: number) { setStarted(true); setPlaying(false); setStep(index); }

  return <div className={`experience ${reduced ? 'experience-reduced' : ''}`}>
    <a className="skip" href="#story">Skip to LifeBoat demonstration</a>
    <header className="experience-header"><a href="?" className="experience-brand" aria-label="LifeBoat home"><svg width="27" height="27" viewBox="0 0 28 28" fill="none" aria-hidden="true"><path d="M4 9h20l-5 13H9L4 9Z M9 9 14 3l5 6 M9 15h10" stroke="currentColor" strokeWidth="1.5" /></svg>LifeBoat<span>COMPUTE EXCHANGE</span></a>
      <nav aria-label="Main"><a href="#recorded-evidence">Real Devnet evidence <span aria-hidden="true">↗</span></a><a className="story-operator" href="?mode=operator">Live operator <span aria-hidden="true">↗</span></a></nav></header>

    <main className="experience-main"><div className="experience-hero">
      <section className="experience-intro" aria-labelledby="experience-title"><p className="story-eyebrow">MAKE ROOM FOR WHAT’S URGENT</p>
        <h1 id="experience-title">Urgent compute.<br /><em>Without lost progress.</em></h1>
        <p className="experience-lead">The capacity you need is already in use. LifeBoat negotiates a compensated exchange, so urgent work can start and existing work can carry on.</p>
        <button className="experience-primary" onClick={begin}>{started ? 'Restart experience' : 'Experience LifeBoat'}<span aria-hidden="true">→</span></button>
        <p className="experience-duration">Six moments. Under a minute. No wallet or setup.</p>
        <div className="story-benefits"><div><span>01</span><b>Lower procurement cost</b><p>Buy scheduling flexibility, not just more capacity.</p></div><div><span>02</span><b>Workload continuity</b><p>Save, exchange and resume without losing progress.</p></div><div><span>03</span><b>Verifiable settlement</b><p>Check the evidence behind each allocation.</p></div></div>
      </section>

      <section className="story-stage" id="story" aria-labelledby="story-stage-title" aria-describedby="story-caption story-provenance">
        <div className="story-stage-top"><span className="story-mode">INTERACTIVE DEMONSTRATION</span><span>{String(step + 1).padStart(2, '0')} / 06</span></div>
        <div className="story-stage-copy"><p className="story-eyebrow">{step === 0 ? 'THE PROBLEM' : step === 5 ? 'THE OUTCOME' : 'THE EXCHANGE'}</p><h2 id="story-stage-title" ref={heading} tabIndex={-1}>{current.title}</h2><p id="story-caption">{current.caption}</p></div>
        <div className={`story-visual story-visual-${step}`}><StageVisual step={step} /></div>
        <div className="story-stage-controls"><span>{offline ? 'Demo ready · no connection needed' : 'Illustrative scenario · explore at your pace'}</span><div>
          {started && <button onClick={() => { if (step === 5) { setStep(0); setPlaying(true); } else setPlaying(value => !value); }}>{step === 5 ? 'Replay tour' : playing ? 'Pause tour' : 'Continue tour'}</button>}
          <button onClick={() => select(step === 5 ? 0 : step + 1)} aria-label={step === 5 ? 'Return to the first stage' : `Next stage: ${storySteps[step + 1].label}`}>{step === 5 ? 'Start again' : 'Next'} <span aria-hidden="true">→</span></button></div></div>
        <p className="story-provenance" id="story-provenance">Illustrative replay, not live execution. No AI calls, workers or payments run in this tour.</p>
      </section>
    </div>

    <nav className="story-navigation" aria-label="Demonstration stages"><ol>{storySteps.map((item, index) => <li key={item.label}><button onClick={() => select(index)} aria-current={step === index ? 'step' : undefined} aria-label={`Stage ${index + 1}: ${item.label}`}><span>{String(index + 1).padStart(2, '0')}</span><b>{item.label}</b><i aria-hidden="true" /></button></li>)}</ol></nav>
    <p className="sr-only" role="status" aria-atomic="true">{started ? `Stage ${step + 1} of 6. ${current.title} ${current.caption}` : 'Experience LifeBoat through six interactive stages.'}</p>

    <section className="story-evidence" id="recorded-evidence" aria-labelledby="evidence-heading"><div><p className="story-eyebrow">BEYOND THE TOUR</p><h2 id="evidence-heading">Real runs. Public evidence.</h2><p>Recorded Solana Devnet transactions, separate from this illustrative tour.<br />Devnet uses test tokens with no monetary value.</p></div><div className="story-evidence-links">{recordedEvidence.map(item => <a key={item.url} href={item.url} target="_blank" rel="noopener noreferrer"><span><b>{item.label}</b><small>{item.detail}</small></span><span aria-hidden="true">↗</span><span className="sr-only">Opens Solana Explorer in a new tab</span></a>)}</div></section>
    </main><footer className="experience-footer"><span>LifeBoat · Make flexibility valuable.</span><a href="?mode=operator">Presenting live? Open the operator terminal <span aria-hidden="true">↗</span></a></footer>
  </div>;
}
