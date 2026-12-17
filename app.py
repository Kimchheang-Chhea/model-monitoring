#!/usr/bin/env python3
import os, time, json, math, sqlite3, threading, subprocess, re, csv, io, argparse, random
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlparse, parse_qs
from concurrent.futures import ThreadPoolExecutor
ROOT=Path(__file__).resolve().parent
CONFIG=json.loads((ROOT/'config.json').read_text())
DATA=Path(os.environ.get('OBS_DATA',str(ROOT/'data')))
INTERVAL=max(5,int(CONFIG['interval_seconds']))
LOCK=threading.Lock(); LATEST={}; DEMO=False

def number(x):
    try:
        n=float(x); return n if math.isfinite(n) else None
    except (ValueError,TypeError): return None

def fetch(url, key=None):
    headers={'Authorization':'Bearer '+key} if key else {}
    with urlopen(Request(url,headers=headers),timeout=3) as r:
        return r.read(2_000_000).decode()

def parse_prom(raw):
    result={}
    for line in raw.splitlines():
        if not line or line.startswith('#'): continue
        m=re.match(r'^([\w:]+)(?:\{(.*)\})?\s+(\S+)(?:\s+\S+)?$',line)
        if not m: continue
        name,labels,val=m.groups(); val=number(val)
        if val is not None:
            result.setdefault(name,[]).append((dict(re.findall(r'(\w+)="((?:\\.|[^"\\])*)"',labels or '')),val))
    return result

def sum_metric(p,n,reason=None):
    a=[v for l,v in p.get('vllm:'+n,[]) if reason is None or l.get('finished_reason')==reason]
    return sum(a) if a else None

def avg(p,n):
    s,c=sum_metric(p,n+'_sum'),sum_metric(p,n+'_count')
    return s/c if s is not None and s>=0 and c else None

def quantile(p,n,q):
    bins={}
    for l,v in p.get('vllm:'+n+'_bucket',[]):
        try: b=float(l['le']); bins[b]=bins.get(b,0)+v
        except (KeyError,ValueError): pass
    total=bins.get(float('inf'),0)
    if not total: return None
    prev=0; lo=0
    for b,c in sorted(bins.items()):
        if c<prev: return None
        if c>=q*total:
            if not math.isfinite(b): return None
            return lo+(b-lo)*(q*total-prev)/(c-prev) if c>prev else b
        lo,prev=b,c
    return None

def llm(raw):
    p=parse_prom(raw)
    if not any(k.startswith('vllm:') for k in p): raise ValueError('No vLLM metrics')
    g=lambda n:sum_metric(p,n)
    d={'requests':g('request_success_total'),'input_tokens':g('prompt_tokens_total'),'output_tokens':g('generation_tokens_total'),'running':g('num_requests_running'),'waiting':g('num_requests_waiting'),'kv_pct':None,'cache_hit_pct':None}
    kv=[v for _,v in p.get('vllm:kv_cache_usage_perc',[])]; d['kv_pct']=100*sum(kv)/len(kv) if kv else None
    hits,queries=g('prefix_cache_hits_total'),g('prefix_cache_queries_total')
    if hits is not None and queries: d['cache_hit_pct']=100*hits/queries
    for reason in ('stop','length','abort','error','repetition'):
        d[reason]=sum_metric(p,'request_success_total',reason)
    for short,n in [('ttft','time_to_first_token_seconds'),('latency','e2e_request_latency_seconds'),('itl','inter_token_latency_seconds')]:
        d[short+'_mean_s']=avg(p,n)
        for q in (50,95,99): d[f'{short}_p{q}_s']=quantile(p,n,q/100)
    d['decode_tps']=1/d['itl_mean_s'] if d['itl_mean_s'] else None
    d['timing_warning']=any((g(n+'_sum') or 0)<0 for n in ['request_queue_time_seconds','request_inference_time_seconds','request_prefill_time_seconds'])
    d['start']=next((v for _,v in p.get('process_start_time_seconds',[])),None)
    return d

def mt(raw):
    p=json.loads(raw)
    if not isinstance(p,dict) or 'requests' not in p: raise ValueError('Unexpected translation metrics')
    return {k:number(p.get(k)) for k in ('requests','batches','queue_size','gpu_allocated_gib','gpu_reserved_gib','gpu_peak_gib')}

def command(args): return subprocess.check_output(args,timeout=5,text=True,stderr=subprocess.DEVNULL)

def gpu():
    raw=command(['nvidia-smi','--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw','--format=csv,noheader,nounits'])
    out=[]
    for row in csv.reader(raw.splitlines(),skipinitialspace=True):
        if len(row)==6: out.append(dict(zip(['name','util_pct','used_mib','total_mib','temp_c','power_w'],[row[0]]+[number(x) for x in row[1:]])))
    try:
        processes=[]
        for row in csv.reader(command(['nvidia-smi','--query-compute-apps=pid,process_name,used_memory','--format=csv,noheader,nounits']).splitlines(),skipinitialspace=True):
            if len(row)==3: processes.append({'pid':row[0],'name':row[1],'memory_mib':number(row[2])})
    except Exception: processes=[]
    return {'devices':out,'processes':processes}

def containers():
    return {'items':[json.loads(x) for x in command(['docker','stats','--no-stream','--format','{{json .}}']).splitlines() if x.strip()]}

def system():
    m={}
    for line in Path('/proc/meminfo').read_text().splitlines():
        a,b=line.split(':',1); m[a]=int(b.split()[0])
    return {'ram_total_mib':m['MemTotal']/1024,'ram_used_mib':(m['MemTotal']-m['MemAvailable'])/1024,'load_1m':os.getloadavg()[0],'cpu_cores':os.cpu_count()}

def safe(fn):
    try:return {'status':'online',**fn()}
    except HTTPError as e:return {'status':'restricted' if e.code in (401,403) else 'unavailable','detail':f'HTTP {e.code}'}
    except Exception as e:return {'status':'unavailable','detail':type(e).__name__}

def health(url):
    fetch(url); return {}

def collect():
    if DEMO:
        t=int(time.time()); r=t//INTERVAL
        return {'ts':t,'demo':True,'mt':{'status':'online','requests':r*2,'batches':r*2,'queue_size':0,'gpu_reserved_gib':4.25},'llm':{'status':'online','requests':r,'input_tokens':r*3000,'output_tokens':r*230,'ttft_mean_s':.266,'latency_mean_s':2.19,'decode_tps':113.7,'cache_hit_pct':50.7,'kv_pct':random.uniform(0,35),'running':1,'waiting':0,'stop':r-53,'length':50,'error':3,'abort':0,'repetition':0},'gpu':{'status':'online','devices':[{'name':'RTX 5090 (demo)','util_pct':random.uniform(5,80),'used_mib':23608,'total_mib':32607,'temp_c':45,'power_w':90}],'processes':[]},'system':{'status':'online','ram_used_mib':10000,'ram_total_mib':32768,'load_1m':.4},'docker':{'status':'online','items':[]},'chatbot':{'status':'online'},'gateway':{'status':'restricted'}}
    urls=CONFIG['endpoints']
    jobs={'mt':lambda:mt(fetch(urls['mt'])),'llm':lambda:llm(fetch(urls['llm'])),'gpu':gpu,'system':system,'docker':containers,'chatbot':lambda:health(urls['chatbot_health']),'gateway':lambda:health(urls['gateway_metrics']) if not os.environ.get('LITELLM_API_KEY') else (fetch(urls['gateway_metrics'],os.environ['LITELLM_API_KEY']) and {})}
    with ThreadPoolExecutor(max_workers=7) as pool:
        futures={k:pool.submit(safe,f) for k,f in jobs.items()}
        return {'ts':int(time.time()),'demo':False,**{k:f.result() for k,f in futures.items()}}

from contextlib import contextmanager

@contextmanager
def connect():
    c = sqlite3.connect(DATA / 'metrics.db', timeout=30)
    try:
        c.execute('PRAGMA busy_timeout=30000')
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()

def init():
    DATA.mkdir(parents=True,exist_ok=True)
    with connect() as c:c.execute('CREATE TABLE IF NOT EXISTS snapshots(ts INTEGER PRIMARY KEY, payload TEXT NOT NULL)')

def delta(a,b,key):
    x,y=a.get(key),b.get(key)
    if a.get('status')!='online' or b.get('status')!='online' or x is None or y is None or y<x or (a.get('start') is not None and b.get('start')!=a.get('start')):return None
    return y-x

def loop():
    global LATEST
    previous=None; last_cleanup=0
    while True:
        started=time.monotonic()
        try:
            s=collect()
            if previous:
                dt=s['ts']-previous['ts']
                for service,keys in [('mt',['requests']),('llm',['requests','input_tokens','output_tokens'])]:
                    for k in keys:
                        d=delta(previous[service],s[service],k); s[service][k+'_rate']=d/dt if d is not None and dt>0 else None
            previous=s
            with connect() as c:
                c.execute('INSERT OR REPLACE INTO snapshots VALUES(?,?)',(s['ts'],json.dumps(s,allow_nan=False)))
                if s['ts']-last_cleanup>3600:
                    c.execute('DELETE FROM snapshots WHERE ts<?',(s['ts']-CONFIG['retention_days']*86400,)); last_cleanup=s['ts']
            with LOCK:LATEST=s
        except Exception as e: print('Collector:',type(e).__name__,str(e),flush=True)
        time.sleep(max(.2,INTERVAL-(time.monotonic()-started)))

def history(hours):
    start=int(time.time()-hours*3600); step=max(INTERVAL,math.ceil(hours*3600/720))
    with connect() as c:
        rows=c.execute('SELECT payload FROM snapshots WHERE ts IN (SELECT MAX(ts) FROM snapshots WHERE ts>=? GROUP BY CAST(ts/? AS INTEGER)) ORDER BY ts',(start,step)).fetchall()
    return [json.loads(r[0]) for r in rows]

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        p=urlparse(self.path)
        try:
            if p.path=='/': body=(ROOT/'index.html').read_bytes(); mime='text/html; charset=utf-8'
            elif p.path=='/api/latest':
                with LOCK:body=json.dumps(LATEST).encode()
                mime='application/json'
            elif p.path in ('/api/history','/api/export'):
                hours=min(2160,max(1,int(parse_qs(p.query).get('hours',['24'])[0]))); h=history(hours)
                if p.path.endswith('export'):
                    f=io.StringIO(); w=csv.writer(f); w.writerow(['timestamp_utc_epoch','mt_requests','llm_requests','input_tokens','output_tokens','ttft_s','latency_s','gpu_util_pct'])
                    for s in h:w.writerow([s['ts'],s['mt'].get('requests'),s['llm'].get('requests'),s['llm'].get('input_tokens'),s['llm'].get('output_tokens'),s['llm'].get('ttft_mean_s'),s['llm'].get('latency_mean_s'),(s['gpu'].get('devices') or [{}])[0].get('util_pct')])
                    body=f.getvalue().encode();mime='text/csv'
                else:body=json.dumps(h).encode();mime='application/json'
            else:self.send_error(404);return
            self.send_response(200);self.send_header('Content-Type',mime);self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        except (ValueError,TypeError):self.send_error(400)
        except (BrokenPipeError,ConnectionResetError):pass
    def log_message(self,*args):pass

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--demo',action='store_true');parser.add_argument('--port',type=int,default=CONFIG['port']);args=parser.parse_args();DEMO=args.demo
    if DEMO: DATA=DATA/'demo'
    init(); threading.Thread(target=loop,daemon=True).start(); print(f'Model Monitoring: http://127.0.0.1:{args.port}',flush=True);ThreadingHTTPServer(('127.0.0.1',args.port),Handler).serve_forever()
