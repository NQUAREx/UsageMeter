"""Windows usage meter. Only numeric counters and validated labels leave the parser."""
import argparse, hashlib, json, os, pathlib, re, sqlite3, time, uuid, threading
import device_auth as auth
from datetime import datetime, timezone
from urllib.parse import urlsplit
from collections import Counter
from contextlib import closing
P=pathlib.Path
HOME=P(os.getenv('CODEX_HOME',P.home()/'.codex'))
BASE=P(os.getenv('LOCALAPPDATA',P.home()))/'UsageMeter'
FIELDS='input_tokens cached_input_tokens output_tokens reasoning_output_tokens total_tokens cache_write_input_tokens'.split()
KINDS={'proof','usage','function','custom','image_call','image_file','image_attempt','limit','mcp','command','search','file_change'}
WITHDRAWN='withdrawn'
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
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='drafts'").fetchone():return
    c.executescript("""
    BEGIN IMMEDIATE;
    CREATE TABLE IF NOT EXISTS variants(device TEXT,id TEXT,ts INTEGER,kind TEXT,model TEXT,a INTEGER,b INTEGER,c INTEGER,d INTEGER,e INTEGER,f INTEGER,sent INTEGER DEFAULT 0,PRIMARY KEY(device,id,ts,kind,model,a,b,c,d,e,f));
    CREATE INDEX IF NOT EXISTS pending_variants ON variants(sent);
    CREATE TABLE IF NOT EXISTS more_tasks(turn TEXT,thread TEXT,ms INTEGER,PRIMARY KEY(turn,thread,ms));
    CREATE TABLE IF NOT EXISTS more_links(response TEXT,turn TEXT,PRIMARY KEY(response,turn));
    CREATE INDEX IF NOT EXISTS task_times ON tasks(thread,ms);
    CREATE INDEX IF NOT EXISTS more_task_times ON more_tasks(thread,ms);
    CREATE INDEX IF NOT EXISTS link_turns ON links(turn);
    CREATE TABLE IF NOT EXISTS marks(file TEXT PRIMARY KEY,pos INTEGER,stat TEXT,print TEXT);
    CREATE TABLE IF NOT EXISTS holds(id TEXT,reason TEXT,PRIMARY KEY(id,reason));
    CREATE TABLE IF NOT EXISTS drafts(device TEXT,id TEXT,PRIMARY KEY(device,id));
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
    """Первая версия остаётся в events. Отличающиеся копии расхода и отзыв proof не теряются."""
    row=tuple(row)
    if c.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(*row,sent)).rowcount:return
    if row[3]!='usage' and row[3:5]!=('proof',WITHDRAWN):return
    if c.execute('SELECT * FROM events WHERE device=? AND id=?',row[:2]).fetchone()[:-1]!=row:
        c.execute('INSERT OR IGNORE INTO variants VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(*row,sent))
def relate(c,table,*row):
    """Первая связь остаётся в таблице v0.2.0, остальные попадают в more_*."""
    marks=','.join('?'*len(row))
    if c.execute(f'INSERT OR IGNORE INTO {table} VALUES({marks})',row).rowcount:return
    if c.execute(f'SELECT * FROM {table} WHERE {"turn" if table=="tasks" else "response"}=?',row[:1]).fetchone()!=row:
        c.execute(f'INSERT OR IGNORE INTO more_{table} VALUES({marks})',row)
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
def footprint(stream,pos):
    """Отпечаток начала файла и участка перед позицией. Сам текст не сохраняется."""
    stream.seek(0)
    h=hashlib.sha256(stream.read(min(pos,4096)))
    stream.seek(max(0,pos-4096))
    h.update(stream.read(min(pos,4096)))
    return h.hexdigest()
def changed(c,key,path):
    """Признаки файла на диске. None, если с прошлого чтения они не менялись или файл пуст."""
    st=path.stat()
    now=[st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns]
    mark=c.execute('SELECT m.stat FROM marks m JOIN offsets o USING(file,pos) WHERE file=?',(key,)).fetchone()
    return now if now[2] and not (mark and json.loads(mark[0])==now) else None
def resume(c,key,stream,now):
    """Позиция, ошибки и скорость для продолжения.

    Продолжать можно лишь тот же выросший файл. Иначе читаем с начала, повторы отсеет SQLite.
    """
    row=c.execute('SELECT o.pos,o.errors,o.tier,m.stat,m.print FROM marks m JOIN offsets o USING(file,pos) WHERE file=?',(key,)).fetchone()
    if row:
        old=json.loads(row[3])
        if old[:2]==now[:2] and now[2]>old[2] and footprint(stream,row[0])==row[4]:return row[:3]
    return 0,0,'unknown'
def advance(c,key,stream,now,pos,errors,tier):
    c.execute('INSERT OR REPLACE INTO offsets VALUES(?,?,?,?)',(key,pos,errors,tier))
    c.execute('INSERT OR REPLACE INTO marks VALUES(?,?,?,?)',(key,pos,json.dumps(now),footprint(stream,pos)))
def desktop_logs(base):
    """Папки журналов Desktop. Пакет Windows хранит свою копию LOCALAPPDATA внутри Packages."""
    yield base/'Codex'/'Logs',''
    for package in base.glob('Packages/OpenAI.Codex_*'):
        yield package/'LocalCache'/'Local'/'Codex'/'Logs',package.name+'/'
def local_starts(c,folder,prefix=''):
    # Only the desktop RPC completion log is evidence. Rollouts may be replicated.
    errors=0
    # Маска включает журналы, переименованные при ротации, например desktop.log.1.
    for f in folder.rglob('*.log*'):
        try:
            key=digest('rpc',prefix+f.relative_to(folder).as_posix())
            now=changed(c,key,f)
            if not now:continue
            size=now[2]
            with f.open('rb') as stream,c:
                pos=resume(c,key,stream,now)[0]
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
                advance(c,key,stream,now,pos,0,'rpc')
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
        relate(c,'tasks',digest(p['turn_id']),thread,ms)
    if k=='token_usage_record':
        u=p['usage']
        if not p.get('response_id'):raise ValueError()
        put(c,dev,p['response_id'],ts,'usage',label(p['model'])+'.'+state[0],[u[x] for x in FIELDS[:-1]]+[u.get(FIELDS[-1],0)])
        turn=p.get('root_turn_id') or p.get('turn_id')
        if turn:relate(c,'links',digest('usage',p['response_id']),digest(turn))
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
def attribute(c,dev):
    """Подтверждает ответ, только если локальный старт однозначно указывает на его ход.

    Новые записи могут лишь убрать подтверждение, поэтому итог не зависит от порядка чтения журналов.
    """
    starts={}
    for thread,ms,turn in c.execute(' UNION '.join(f'''SELECT s.thread,s.ms,t.turn FROM starts s
            JOIN {table} t ON t.thread=s.thread AND t.ms BETWEEN s.ms-999 AND s.ms+999''' for table in ('tasks','more_tasks'))):
        starts.setdefault((thread,ms),set()).add(turn)
    unclear={turn for turns in starts.values() if len(turns)>1 for turn in turns}
    c.execute('CREATE TEMP TABLE IF NOT EXISTS matched(turn TEXT PRIMARY KEY,unclear INTEGER)')
    c.execute('DELETE FROM matched')
    c.executemany('INSERT INTO matched VALUES(?,?)',[(t,t in unclear) for t in set().union(*starts.values())])
    c.execute('''CREATE TEMP VIEW IF NOT EXISTS origins AS SELECT l.response,m.unclear FROM matched m
        JOIN (SELECT response,turn FROM links UNION ALL SELECT response,turn FROM more_links) l ON l.turn=m.turn''')
    c.execute("INSERT OR IGNORE INTO holds SELECT response,'several_turns' FROM origins WHERE unclear")
    c.execute("INSERT OR IGNORE INTO holds SELECT response,'several_links' FROM origins WHERE response IN (SELECT response FROM more_links)")
    c.create_function('proofkey',1,lambda x:digest('proof',x),deterministic=True)
    new=c.execute('''SELECT DISTINCT e.device,proofkey(e.id),e.ts FROM origins o JOIN events e ON e.id=o.response
        WHERE e.kind='usage' AND e.device=? AND e.id NOT IN (SELECT id FROM holds)''',(dev,)).fetchall()
    for row in new:
        if c.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,'proof','-',0,0,0,0,0,0,0)",row).rowcount:
            c.execute('INSERT OR IGNORE INTO drafts VALUES(?,?)',row[:2])
    # Точно не покидавшее ПК подтверждение убираем. Любое другое отзываем строкой прежнего формата.
    # Исходный proof уходит ещё раз перед отзывом: сервер мог смениться или восстановиться из копии.
    for ts,key,sent,draft in c.execute('''SELECT e.ts,e.id,e.sent,d.id FROM (SELECT DISTINCT proofkey(id) id FROM holds) h
            JOIN events e ON e.device=? AND e.id=h.id LEFT JOIN drafts d ON d.device=e.device AND d.id=e.id
            WHERE NOT EXISTS (SELECT 1 FROM variants v WHERE v.device=e.device AND v.id=e.id AND v.model=?)''',(dev,WITHDRAWN)).fetchall():
        if draft and not sent:
            for table in ('events','drafts'):c.execute(f'DELETE FROM {table} WHERE device=? AND id=?',(dev,key))
        else:
            store(c,(dev,key,ts,'proof',WITHDRAWN,0,0,0,0,0,0))
            c.execute('UPDATE events SET sent=0 WHERE device=? AND id=?',(dev,key))
def scan(c,home=HOME,logs=None):
    dev=device(c)
    fail=sum(local_starts(c,*x) for x in ([(logs,)] if logs else desktop_logs(BASE.parent)))
    with c:
        if not c.execute("SELECT 1 FROM settings WHERE k='origin_v1'").fetchone():
            c.execute("DELETE FROM offsets WHERE tier!='rpc'")
            c.execute("INSERT INTO settings VALUES('origin_v1','1')")
    files=[path for folder in ('sessions','archived_sessions') for path in (home/folder).rglob('rollout*.jsonl')]
    names=Counter(path.name for path in files)
    for path in files:
        try:
            # Имя сохраняет позицию при переносе в архив. Одноимённые файлы различаем по пути.
            key=digest(path.name) if names[path.name]==1 else digest('rollout',path.relative_to(home).as_posix())
            now=changed(c,key,path)
            if not now:continue
            size=now[2]
            with path.open('rb') as stream:
                pos,errors,tier=resume(c,key,stream,now)
                state=[tier]
                stream.seek(0)
                first=json.loads(stream.readline())
                mid=first.get('payload',{}).get('id') if first.get('type')=='session_meta' else None
                thread=digest(mid) if mid else None
                rest=True
                while rest:
                    # Порции не дают большому файлу надолго закрыть базу для heartbeat и отправки.
                    with c:
                        stream.seek(pos)
                        for _ in range(5000):
                            line=stream.readline() if pos<size else b''
                            rest=line.endswith(b'\n')
                            if not rest:break
                            pos=stream.tell()
                            if not any(v in line[:256] for v in (b'token_usage_record',b'event_msg',b'response_item')):continue
                            try:parse(c,dev,json.loads(line),state,thread)
                            except (KeyError,TypeError,ValueError,AttributeError,OverflowError,RecursionError):errors+=1
                        # Недочитанный файл запоминаем короче настоящего, чтобы следующий проход его продолжил.
                        advance(c,key,stream,[*now[:2],pos,*now[3:]] if rest else now,pos,errors,state[0])
        except (OSError,ValueError,AttributeError,RecursionError):fail+=1
    with c:
        attribute(c,dev)
        for path in (home/'generated_images').rglob('*'):
            if path.suffix.lower() in ('.png','.jpg','.jpeg','.webp'):
                try:
                    st=path.stat()
                    if st.st_size:put(c,dev,path.relative_to(home).as_posix(),int(st.st_mtime),'image_file')
                except OSError:fail+=1
    return fail
def batch(c):
    # Вторые версии уходят после первых. До обращения к сети proof перестаёт быть черновиком.
    with c:
        if not c.in_transaction:c.execute('BEGIN IMMEDIATE')
        for table in ('events','variants'):
            rows=c.execute(f'SELECT rowid,* FROM {table} WHERE sent=0 LIMIT 250').fetchall()
            if rows:break
        if table=='events':c.executemany('DELETE FROM drafts WHERE device=? AND id=?',[r[1:3] for r in rows if r[4]=='proof'])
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
        self.lock=threading.Lock()
        self.stopped=threading.Event()
        self.timer=None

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
        with self.lock:
            if self.clock()>=self.next_beat and auth.setting(db,'protected'):
                self.next_beat=self.clock()+60
                self.start('heartbeat',auth.heartbeat)
            if upload:self.start('sync',sync)

    def pulse(self,every=1):
        """Heartbeat по своему таймеру и соединению. Долгое чтение журналов его не задерживает."""
        def loop():
            while not self.stopped.is_set():
                try:
                    with closing(sqlite3.connect(self.path,timeout=5)) as db:
                        while not self.stopped.wait(every):
                            self.tick(db,upload=False)
                            self.errors.pop('timer',None)
                except Exception as exc:
                    self.errors['timer']=type(exc).__name__
                    self.stopped.wait(every)
        self.timer=threading.Thread(target=loop,daemon=True)
        self.timer.start()

    def close(self):
        self.stopped.set()
        if self.timer:self.timer.join(2)

def write_status(path,c,status):
    """Файл диагностики не влияет на сбор. Возвращает имя ошибки, следующий проход повторит запись."""
    target=path.with_suffix('.status.json')
    draft=target.with_name(f'{target.name}.{os.getpid()}.tmp')
    try:
        status['pending']=auth.pending(c)
        status['parse_errors']=c.execute('SELECT coalesce(sum(errors),0) FROM offsets').fetchone()[0]
        status['held']=c.execute('SELECT count(DISTINCT id) FROM holds').fetchone()[0]
        try:
            draft.write_text(json.dumps(status))
            os.replace(draft,target)
        finally:draft.unlink(missing_ok=True)
    except (OSError,sqlite3.Error) as ex:return type(ex).__name__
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
    withdrawn=set(c.execute(f"SELECT id,device FROM {COPIES} WHERE kind='proof' AND model=?",(WITHDRAWN,)))
    for proof in c.execute("SELECT id,device FROM events WHERE kind='proof'"):
        if proof not in withdrawn:proofs.setdefault(proof[0],set()).add(proof[1])
    withdrawn={key for key,_ in withdrawn}
    holds={}
    for key,reason in c.execute('SELECT id,reason FROM holds'):holds.setdefault(key,[]).append(reason)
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
            if digest('proof',key) in withdrawn:s['withdrawn_proof']+=1
            for reason in holds.get(key,[]):s[reason]+=1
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
def confirm(person,site,installation):
    print(f'Сервер: {site}\nУчастник: {person or "не сообщён"}\nУстановка: {installation}')
    return input('Включить отправку для этого участника? [да/нет] ').strip().lower() in ('да','д','yes','y')
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('mode',choices=['once','watch','report','server','bind','unbind','desktop'])
    ap.add_argument('--db',type=P)
    ap.add_argument('--month',default=datetime.now(timezone.utc).strftime('%Y-%m'))
    ap.add_argument('--port',type=int,default=8765)
    ap.add_argument('--url',default=os.getenv('METER_URL'))
    ap.add_argument('--weights',type=P)
    ap.add_argument('--participant',help='ожидаемый участник для bind')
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
            if args.mode=='bind':
                person=auth.bind(c,args.url,args.participant,None if args.participant else confirm)
                print(f'Отправка включена. Участник: {person}, установка: {device(c)[:8]}')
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
    if args.mode=='watch':network.pulse()
    try:collect(args,path,c,network)
    finally:
        network.close()
        c.close()
def collect(args,path,c,network):
    due=0
    problem=None
    while True:
        status={'utc':int(time.time())}
        if problem:status['status_error']=problem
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
            if args.mode=='once':
                if auth.setting(c,'protected')==auth.LOCAL and not args.url:status['sync']='local'
                else:sync(c,args.url)
            else:
                network.tick(c)
                status.update(network.errors.copy())
        except Exception as ex:status['error']=type(ex).__name__
        problem=write_status(path,c,status)
        if args.mode=='once':
            if problem:status['status_error']=problem
            print(status)
            if 'error' in status:raise SystemExit(1)
            break
        wake=time.monotonic()+max(2,args.interval)
        while time.monotonic()<wake:
            time.sleep(min(1,max(0,wake-time.monotonic())))
            try:network.tick(c,upload=False)
            except sqlite3.Error as ex:network.errors['timer']=type(ex).__name__
if __name__=='__main__':main()
