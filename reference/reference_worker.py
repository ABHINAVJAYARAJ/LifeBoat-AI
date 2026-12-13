import os
os.environ['OPENBLAS_NUM_THREADS']='1'; os.environ['OMP_NUM_THREADS']='1'; os.environ['MKL_NUM_THREADS']='1'
import numpy as np, time, json, sys, subprocess, tempfile, pathlib, sqlite3, hashlib
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from functools import partial
ROOT=pathlib.Path(__file__).resolve().parent

def sha(p): return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()
def train(path, end):
    rng=np.random.default_rng(17); x=rng.normal(size=(12000,32)); y=(x@rng.normal(size=32)>0).astype(float)
    if path.exists():
        with np.load(path) as z: w=z['w']; start=int(z['step'])
    else: w=np.zeros(32); start=0
    for i in range(start,end):
        idx=(np.arange(512)+i*512)%len(x); b=x[idx]; pred=1/(1+np.exp(-b@w)); w-=.09*(b.T@(pred-y[idx]))/len(idx)
    tmp=path.with_suffix('.tmp.npz'); np.savez(tmp,w=w,step=end); os.replace(tmp,path)
    return {'step':end,'loss':float(np.mean(np.logaddexp(0,x@w)-y*(x@w))), 'pid':os.getpid(),'checkpoint':sha(path)}

def risk(path):
    rng=np.random.default_rng(23); exposure=rng.integers(-500,501,size=(1000,64),dtype=np.int64); shocks=rng.integers(-20,21,size=(64,64),dtype=np.int64); out=exposure@shocks
    np.savez(path,exposure=exposure,shocks=shocks,out=out)
    return {'jobs':len(out),'pid':os.getpid(),'output':sha(path)}

def run(pay=15, consent=True, compatible=True):
    if not consent or not compatible or not 10<=pay<=56: return {'rejected':True,'reason':'Consent, compatible resumption slot and economic limits required.'}
    events=[]; t=time.perf_counter(); timings={}
    def event(name, **kw): events.append({'event':name,'elapsed_ms':round((time.perf_counter()-t)*1000,2),**kw})
    def worker(mode,path,end=None):
        a=[sys.executable,__file__,mode,str(path)]+([] if end is None else [str(end)])
        start=time.perf_counter(); p=subprocess.run(a,capture_output=True,text=True,check=True); return json.loads(p.stdout),round((time.perf_counter()-start)*1000,2)
    with tempfile.TemporaryDirectory() as d:
        d=pathlib.Path(d); ck=d/'research.npz'; ref=d/'ref.npz'; res=d/'risk.npz'
        ledger=sqlite3.connect(d/'ledger.db'); ledger.execute('CREATE TABLE slots (id TEXT PRIMARY KEY, owner TEXT)'); ledger.executemany('INSERT INTO slots VALUES (?,?)',[('now','research'),('later','bank')]); ledger.execute('CREATE TABLE payments (id TEXT PRIMARY KEY, amount INTEGER, recipient TEXT)'); ledger.execute('CREATE TABLE escrow (balance INTEGER)'); ledger.execute('INSERT INTO escrow VALUES (?)',((pay+3)*100,)); ledger.commit()
        first,ms=worker('train',ck,40); timings['train_first_ms']=ms; event('Research checkpoint saved; worker exited',**first)
        ledger.execute('BEGIN IMMEDIATE'); ledger.execute("UPDATE slots SET owner=CASE id WHEN 'now' THEN 'bank' ELSE 'research' END"); ledger.commit(); event('Two reservation owners exchanged atomically in local ledger',slots=dict(ledger.execute('SELECT * FROM slots')))
        r,ms=worker('risk',res); timings['bank_ms']=ms; event('Bank risk workload executed',**r)
        with np.load(res) as z:
            A,B,C=z['exposure'],z['shocks'],z['out']; valid=bool(np.array_equal(A@B,C)); bad=C.copy();bad[0,0]+=1; rejects_bad=not np.array_equal(A@B,bad)
        assert valid and rejects_bad; event('Independent full recomputation accepted valid output; rejected corrupted copy',valid=valid)
        second,ms=worker('train',ck,100); timings['resume_ms']=ms; event('Research workload resumed in a new process',**second)
        baseline,ms=worker('train',ref,100); timings['baseline_ms']=ms
        with np.load(ck) as a,np.load(ref) as b: exact=bool(np.array_equal(a['w'],b['w']))
        assert exact; event('Resumed model exactly matched uninterrupted reference',exact=exact)
        with ledger:
            ledger.executemany('INSERT INTO payments VALUES (?,?,?)',[('seller',pay*100,'research'),('fee',300,'provider/platform')]); ledger.execute('UPDATE escrow SET balance=balance-?',((pay+3)*100,))
        try:
            with ledger: ledger.execute('INSERT INTO payments VALUES (?,?,?)',('seller',pay*100,'research'))
        except sqlite3.IntegrityError: replay=True
        else: replay=False
        assert replay and ledger.execute('SELECT balance FROM escrow').fetchone()[0]==0
        event('Local settlement completed; duplicate payment rejected',payments=[list(x) for x in ledger.execute('SELECT * FROM payments')],replay_rejected=replay)
        ledger.close()
    return {'rejected':False,'events':events,'timings':timings,'exact':exact,'risk_jobs':r['jobs'],'initial_step':40,'final_step':100,'loss':second['loss'],'buyer_cash':pay+3,'seller_compensation':pay,'alternative_cash':60,'fee':3,'cash_saved':60-pay-3,'replay_rejected':replay,'scope':'CPU subprocesses, logical single slot, synthetic financial calculations, simulated USDC ledger; no blockchain or GPU.'}

if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='train': print(json.dumps(train(pathlib.Path(sys.argv[2]),int(sys.argv[3]))))
    elif len(sys.argv)>1 and sys.argv[1]=='risk': print(json.dumps(risk(pathlib.Path(sys.argv[2]))))
    elif len(sys.argv)>1 and sys.argv[1]=='serve':
        class Handler(SimpleHTTPRequestHandler):
            def do_POST(self):
                if self.path!='/run': self.send_error(404);return
                try:
                    v=json.loads(self.rfile.read(int(self.headers['Content-Length']))); p=v.get('pay',15); assert isinstance(p,int); data=json.dumps(run(p,v.get('consent') is True,v.get('compatible') is True)).encode(); self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(data)
                except Exception as e: self.send_error(500,str(e))
        print('Open http://127.0.0.1:8766',flush=True); ThreadingHTTPServer(('127.0.0.1',8766),partial(Handler,directory=str(ROOT))).serve_forever()
    else:
        runs=[run() for _ in range(5)]; assert all(r['exact'] and r['replay_rejected'] for r in runs); assert run(5)['rejected'] and run(15,False)['rejected'] and run(15,True,False)['rejected']; (ROOT/'results.json').write_text(json.dumps(runs,indent=2)); print(json.dumps(runs[0],indent=2))
