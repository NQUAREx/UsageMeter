"""Windows usage meter. Only numeric counters and validated labels leave the parser."""
import argparse, hashlib, json, os, pathlib, re, sqlite3, time, uuid, threading
import device_auth as auth
from datetime import datetime, timezone
from urllib.parse import urlsplit
from collections import Counter
P=pathlib.Path
HOME=P(os.getenv('CODEX_HOME',P.home()/'.codex'))
BASE=P(os.getenv('LOCALAPPDATA',P.home()))/'UsageMeter'
FIELDS='input_tokens cached_input_tokens output_tokens reasoning_output_tokens total_tokens cache_write_input_tokens'.split()
KINDS={'proof','usage','function','custom','image_call','image_file','image_attempt','limit','mcp','command','search','file_change'}
COPIES='''(SELECT device,id,ts,kind,model,a,b,c,d,e,f FROM events
    UNION ALL SELECT device,id,ts,kind,model,a,b,c,d,e,f FROM variants)'''
def digest(*args):
    return hashlib.sha256(json.dumps(args,separators=(',',':')).encode()).hexdigest()
def connect(path):
    path=P(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(path,timeout=30)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS events(device TEXT,id TEXT,ts INTEGER,kind TEXT,model TEXT,a INTEGER,b INTEGER,c INTEGER,d INTEGER,e INTEGER,f INTEGER,sent INTEGER DEFAULT 0,PRIMARY KEY(device,id));
    CREATE INDEX IF NOT EXISTS pending ON events(sent);
    CREATE INDEX IF NOT EXISTS months ON events(ts);
    CREATE TABLE IF NOT EXISTS offsets(file TEXT PRIMARY KEY,pos INTEGER,errors INTEGER,tier TEXT);
    CREATE TABLE IF NOT EXISTS starts(thread TEXT,ms INTEGER,PRIMARY KEY(thread,ms));
    CREATE TABLE IF NOT EXISTS tasks(turn TEXT PRIMARY KEY,thread TEXT,ms INTEGER);
    CREATE TABLE IF NOT EXISTS links(response TEXT PRIMARY KEY,turn TEXT);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT);
    """)
    extend(c)
    c.execute("INSERT OR IGNORE INTO settings VALUES('device',?)",(uuid.uuid4().hex,))
    c.commit()
    return c
def extend(c):
    """Таблицы v0.2.0 остаются прежними. Всё, что в них не помещается, хранится рядом."""
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='variants'").fetchone():return
    c.executescript("""
    BEGIN IMMEDIATE;
    CREATE TABLE IF NOT EXISTS variants(device TEXT,id TEXT,ts INTEGER,kind TEXT,model TEXT,a INTEGER,b INTEGER,c INTEGER,d INTEGER,e INTEGER,f INTEGER,sent INTEGER DEFAULT 0,PRIMARY KEY(device,id,ts,kind,model,a,b,c,d,e,f));
    CREATE INDEX IF NOT EXISTS pending_variants ON variants(sent);
    COMMIT;
    """)
def device(c):
    return c.execute("SELECT v FROM settings WHERE k='device'").fetchone()[0]
def label(v):
    return v if isinstance(v,str) and re.fullmatch('[a-zA-Z0-9_.-]{1,80}',v) else 'unknown'
def valid(row):
    return (len(row)==11 and all(isinstance(x,str) and re.fullmatch('[0-9a-f]{%d}'%n,x) for x,n in zip(row,[32,64]))
            and type(row[2]) is int and 1500000000<row[2]<4102444800 and row[3] in KINDS and label(row[4])==row[4]
            and all(type(x) is int and 0<=x<2**50 for x in row[5:]))
def put(c,dev,key,ts,kind,model='-',values=()):
    row=(dev,digest(kind,key),ts,kind,label(model),*values,*([0]*(6-len(values))))
    if not valid(row):raise ValueError()
    store(c,row)
def store(c,row,sent=0):
    """Первая версия остаётся в events. Отличающиеся копии расхода не теряются."""
    row=tuple(row)
    if c.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(*row,sent)).rowcount:return
    if row[3]!='usage':return
    if c.execute('SELECT * FROM events WHERE device=? AND id=?',row[:2]).fetchone()[:-1]!=row:
        c.execute('INSERT OR IGNORE INTO variants VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(*row,sent))
def snapshot(c,dev,ts,r):
    for slot in ['primary','secondary']:
        w=r.get(slot) or {}
        length=w.get('window_minutes',w.get('windowDurationMins'))
        pct=w.get('used_percent',w.get('usedPercent'))
        reset=w.get('resets_at',w.get('resetsAt'))
        if length and reset and pct is not None:
            pool=label(r.get('limit_id',r.get('limitId','codex')))
            nums=(length,round(pct*100),reset)
            put(c,dev,(pool,ts,nums),ts,'limit',pool,nums)
def local_starts(c,folder):
    # Only the desktop RPC completion log is evidence. Rollouts may be replicated.
    errors=0
    for f in folder.rglob('*.log'):
        try:
            key=digest('rpc',f.relative_to(folder).as_posix())
            pos=(c.execute('SELECT pos FROM offsets WHERE file=?',(key,)).fetchone() or (0,))[0]
            size=f.stat().st_size
            if size==pos:continue
            if size<pos:pos=0
            with f.open('rb') as stream,c:
                stream.seek(pos)
                while stream.tell()<size:
                    line=stream.readline()
                    if not line.endswith(b'\n'):break
                    pos=stream.tell()
                    if b'method=turn/start' not in line:continue
                    if not line[24:].startswith(b' info [AppServerConnection] '):continue
                    if not {b'method=turn/start',b'errorCode=null',b'hadPending=true'}<=set(line.split()):continue
                    m=re.search(rb' conversationId=([0-9a-f-]{36}) ',line)
                    if not m:continue
                    try:ms=round(datetime.fromisoformat(line[:24].decode('ascii')).timestamp()*1000)
                    except ValueError:errors+=1;continue
                    c.execute('INSERT OR IGNORE INTO starts VALUES(?,?)',(digest(m[1].decode()),ms))
                c.execute("INSERT OR REPLACE INTO offsets VALUES(?,?,0,'rpc')",(key,pos))
        except OSError:errors+=1
    return errors

def parse(c,dev,r,state,thread):
    k=r['type']
    if k not in ('token_usage_record','event_msg','response_item'):return
    p=r['payload'];t=p.get('type')
    ts=int(datetime.fromisoformat(r['timestamp'].replace('Z','+00:00')).timestamp())
    if k=='event_msg' and t=='thread_settings_applied':
        tier=p['thread_settings'].get('service_tier')
        state[0]=tier if tier in ('priority','default') else 'unknown'
    if k=='event_msg' and t=='task_started' and p.get('turn_id') and thread:
        ms=round(datetime.fromisoformat(r['timestamp']).timestamp()*1000)
        c.execute('INSERT OR IGNORE INTO tasks VALUES(?,?,?)',(digest(p['turn_id']),thread,ms))
    if k=='token_usage_record':
        u=p['usage']
        if not p.get('response_id'):raise ValueError()
        put(c,dev,p['response_id'],ts,'usage',label(p['model'])+'.'+state[0],[u[x] for x in FIELDS[:-1]]+[u.get(FIELDS[-1],0)])
        turn=p.get('root_turn_id') or p.get('turn_id')
        if turn:c.execute('INSERT OR IGNORE INTO links VALUES(?,?)',(digest('usage',p['response_id']),digest(turn)))
    elif k=='event_msg' and t=='token_count':
        snapshot(c,dev,ts,p.get('rate_limits') or {})
    elif k=='event_msg' and t=='item_completed':
        i=p['item']
        kind={'CommandExecution':'command','McpToolCall':'mcp','FileChange':'file_change','WebSearch':'search','ImageGeneration':'image_call'}.get(i['type'])
        if i.get('kind') in ('web_search','web_search_call'):kind='search'
        if kind and i.get('id'):put(c,dev,i['id'],ts,kind)
    elif k=='response_item' and t in ('function_call','custom_tool_call','image_generation_call'):
        key=p.get('call_id') or p.get('id')
        if not key:raise ValueError()
        put(c,dev,key,ts,{'function_call':'function','custom_tool_call':'custom','image_generation_call':'image_call'}[t])
        if p.get('name') in ('imagegen','image_gen__imagegen') or (p.get('name')=='exec' and re.search(r'\btools\.image_gen__imagegen\s*\(',p.get('input',''))):
            put(c,dev,key,ts,'image_attempt')
def scan(c,home=HOME,logs=BASE.parent/"Codex"/"Logs"):
    dev=device(c);fail=local_starts(c,logs)
    with c:
        if not c.execute("SELECT 1 FROM settings WHERE k='origin_v1'").fetchone():
            c.execute("DELETE FROM offsets WHERE tier!='rpc'")
            c.execute("INSERT INTO settings VALUES('origin_v1','1')")
    for folder in ['sessions','archived_sessions']:
        for path in (home/folder).rglob('rollout*.jsonl'):
            try:
                key=digest(path.name)
                pos,errors,tier=c.execute('SELECT pos,errors,tier FROM offsets WHERE file=?',(key,)).fetchone() or (0,0,'unknown')
                size=path.stat().st_size
                if size==pos:continue
                if size<pos:pos=errors=0;tier='unknown'
                state=[tier]
                with path.open('rb') as stream,c:
                    first=json.loads(stream.readline())
                    mid=first.get('payload',{}).get('id') if first.get('type')=='session_meta' else None
                    thread=digest(mid) if mid else None
                    stream.seek(pos)
                    while stream.tell()<size:
                        line=stream.readline()
                        if not line.endswith(b'\n'):break
                        pos=stream.tell()
                        if not any(v in line[:256] for v in (b'token_usage_record',b'event_msg',b'response_item')):continue
                        try:parse(c,dev,json.loads(line),state,thread)
                        except (KeyError,TypeError,ValueError,AttributeError,OverflowError):errors+=1
                    c.execute('INSERT OR REPLACE INTO offsets VALUES(?,?,?,?)',(key,pos,errors,state[0]))
            except (OSError,ValueError,AttributeError):fail+=1
    with c:
        c.create_function('proofkey',1,lambda x:digest('proof',x))
        c.execute('''INSERT OR IGNORE INTO events
            SELECT e.device,proofkey(e.id),e.ts,'proof','-',0,0,0,0,0,0,0 FROM events e
            JOIN links l ON l.response=e.id JOIN tasks t ON t.turn=l.turn
            JOIN starts s ON s.thread=t.thread AND s.ms BETWEEN t.ms-999 AND t.ms+999
            WHERE e.kind='usage' AND e.device=?''',(dev,))
        for path in (home/'generated_images').rglob('*'):
            if path.suffix.lower() in ('.png','.jpg','.jpeg','.webp'):
                try:
                    st=path.stat()
                    if st.st_size:put(c,dev,path.relative_to(home).as_posix(),int(st.st_mtime),'image_file')
                except OSError:fail+=1
    return fail
def batch(c):
    # Вторые версии уходят после первых.
    with c:
        if not c.in_transaction:c.execute('BEGIN IMMEDIATE')
        for table in ('events','variants'):
            rows=c.execute(f'SELECT rowid,* FROM {table} WHERE sent=0 LIMIT 250').fetchall()
            if rows:break
    return table,rows
def sync(c,url,deadline=None):
    while True:
        endpoint, token = auth.destination(c, url)
        if not endpoint:return
        auth.origin(endpoint)
        if urlsplit(endpoint).path!='/events':raise ValueError()
        table,rows=batch(c)
        if not rows:return
        if token and any(r[1]!=device(c) for r in rows):raise auth.AccessDenied()
        data=json.dumps([r[1:-1] for r in rows]).encode()
        timeout=15 if deadline is None else min(15,deadline-time.monotonic())
        if timeout<=0:raise TimeoutError()
        status,ack=auth.send(c,endpoint,data,token,timeout)
        if status!=200 or ack!=digest(data.decode()).encode():raise ValueError()
        with c:c.executemany(f'UPDATE {table} SET sent=1 WHERE rowid=?',[r[:1] for r in rows])

class Network:
    def __init__(self,path,url,clock=time.monotonic):
        self.path,self.url,self.clock=path,url,clock
        self.next_beat=0
        self.workers={}
        self.errors={}

    def run(self,name,action):
        try:
            with sqlite3.connect(self.path,timeout=5) as db:
                action(db,self.url)
            self.errors.pop(name,None)
        except Exception as exc:
            self.errors[name]=type(exc).__name__
        finally:
            if 'db' in locals():db.close()

    def start(self,name,action):
        if name not in self.workers or not self.workers[name].is_alive():
            worker=threading.Thread(target=self.run,args=(name,action),daemon=True)
            self.workers[name]=worker
            worker.start()

    def tick(self,db,upload=True):
        if self.clock()>=self.next_beat and auth.setting(db,'protected'):
            self.next_beat=self.clock()+60
            self.start('heartbeat',auth.heartbeat)
        if upload:self.start('sync',sync)

def write_status(path,c,status):
    status['pending']=auth.pending(c)
    status['parse_errors']=c.execute('SELECT coalesce(sum(errors),0) FROM offsets').fetchone()[0]
    path.with_suffix('.status.json').write_text(json.dumps(status))
def report(c,month,weights=None):
    start=datetime.strptime(month,'%Y-%m').replace(tzinfo=timezone.utc)
    end=start.replace(year=start.year+(start.month==12),month=start.month%12+1)
    extend(c)

    if weights is None:weights=json.loads(P(__file__).with_name('weights.json').read_text(encoding='utf-8-sig'))
    out={};limits={};models={};seen=set()
    shared={r[0] for r in c.execute("SELECT id FROM events WHERE kind!='limit' GROUP BY id HAVING count(*)>1")}
    proofs={}
    conflicts = dict(c.execute(f'''SELECT id, MIN(ts) FROM {COPIES} WHERE kind='usage'
        GROUP BY id HAVING MIN(ts)!=MAX(ts) OR MIN(model)!=MAX(model)
        OR MIN(a)!=MAX(a) OR MIN(b)!=MAX(b) OR MIN(c)!=MAX(c)
        OR MIN(d)!=MAX(d) OR MIN(e)!=MAX(e) OR MIN(f)!=MAX(f)'''))
    for key,owner in c.execute("SELECT id,device FROM events WHERE kind='proof'"):
        proofs.setdefault(key,set()).add(owner)
    for dev,key,ts,k,m,a,b,x,d,e,f in c.execute(f'SELECT * FROM {COPIES} WHERE ts>=? AND ts<? ORDER BY ts,id,device,model,a,b,c,d,e,f',(start.timestamp(),end.timestamp())):
        if k=='proof':continue
        if k=='limit':
            pool=f'{dev}/{m}/{a}min'
            prev=limits.get(pool)
            limits[pool]=dict(utc=datetime.fromtimestamp(ts,timezone.utc).isoformat(),used_pct=b/100,reset_epoch=x,
                change_pp=round(b/100-prev['used_pct'],2) if prev and prev['reset_epoch']==x and b/100!=prev['used_pct'] else
                (prev['change_pp'] if prev and prev['reset_epoch']==x else None))
            continue
        if key in seen:continue
        seen.add(key)
        if k=='usage':
            owners=proofs.get(digest('proof',key),set())
            if key in conflicts:
                if ts!=conflicts[key]:continue
                dev='ambiguous'
            elif len(owners)==1:
                dev=next(iter(owners))
            else:dev='ambiguous' if owners else 'unattributed'
        elif key in shared:dev='ambiguous'
        s=out.setdefault(dev,Counter())
        if k=='usage':
            if key in conflicts:s['conflicting_usage']+=1
        s[k]+=1
        if k=='usage':
            s.update(dict(zip(FIELDS,[a,b,x,d,e,f])))
            model,_,tier=m.rpartition('.')
            if tier not in ('priority','default','unknown'):model,tier=m,'unknown'
            rates=weights.get(m,weights.get(model,weights.get('*')))
            if rates is None:s['unpriced_tokens']+=e
            else:
                wi,wc,wo=rates
                mult=weights.get('_priority',1) if tier=='priority' and m not in weights else 1
                s['units']+=((a-b)*wi+b*wc+x*wo)*mult
                if tier=='unknown':s['assumed_standard_tokens']+=e
            models.setdefault(dev,Counter())[m]+=e
    for metric in ['total_tokens','units']:
        total=sum(v[metric] for v in out.values())
        for v in out.values():v[metric+'_pct']=round(v[metric]*100/total,5) if total else None
    return dict(month_utc=month,installation=device(c),devices=out,model_tokens=models,limits=limits,
                parse_errors=c.execute('SELECT coalesce(sum(errors),0) FROM offsets').fetchone()[0])
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('mode',choices=['once','watch','report','server','bind','unbind','desktop'])
    ap.add_argument('--db',type=P)
    ap.add_argument('--month',default=datetime.now(timezone.utc).strftime('%Y-%m'))
    ap.add_argument('--port',type=int,default=8765)
    ap.add_argument('--url',default=os.getenv('METER_URL'))
    ap.add_argument('--weights',type=P)
    ap.add_argument('--probe',action='store_true')
    ap.add_argument('--interval',type=int,default=30)
    args=ap.parse_args()
    path=args.db or BASE/('server.db' if args.mode=='server' else 'local.db')
    if args.mode=='desktop':
        if args.probe:ap.error('--probe доступен в once и watch')
        from lifecycle import desktop
        desktop(path,args.url,args.interval)
        return
    c=connect(path)
    if args.mode in ('bind','unbind'):
        try:
            if args.mode=='bind':auth.bind(c,args.url)
            else:auth.unbind(c)
        except Exception as ex:
            raise SystemExit(type(ex).__name__) from None
        return
    if args.mode=='server':
        from receiver import serve
        serve(path,args.port).serve_forever()
    if args.mode=='report':
        print(json.dumps(report(c,args.month,json.loads(args.weights.read_text(encoding='utf-8-sig')) if args.weights else None),indent=2))
        return
    network=Network(path,args.url)
    due=0
    while True:
        status={'utc':int(time.time())}
        try:
            status['file_errors']=scan(c)
            if args.probe and time.time()>=due:
                due=time.time()+900
                try:
                    from probe import limits
                    r=limits()
                    with c:snapshot(c,device(c),int(time.time()),r)
                    status['probe']='ok'
                except Exception as ex:status['probe']=type(ex).__name__
            if args.mode=='once':sync(c,args.url)
            else:
                network.tick(c)
                status.update(network.errors)
        except Exception as ex:status['error']=type(ex).__name__
        write_status(path,c,status)
        if args.mode=='once':
            print(status)
            if 'error' in status:raise SystemExit(1)
            break
        wake=time.monotonic()+max(2,args.interval)
        while time.monotonic()<wake:
            time.sleep(min(1,max(0,wake-time.monotonic())))
            network.tick(c,upload=False)
if __name__=='__main__':main()
