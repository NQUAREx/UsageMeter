import concurrent.futures, tempfile,threading,subprocess,sys
from contextlib import closing
from meter import *
from receiver import serve
def run():
    with tempfile.TemporaryDirectory() as tmp:
        root=P(tmp);db=root/'server.db'
        http=serve(db,0)
        threading.Thread(target=http.serve_forever,daemon=True).start()
        url='http://127.0.0.1:%s/events'%http.server_port
        def client(n):
            with closing(connect(root/(str(n)+'.db'))) as c:
                with c:
                    for i in range(n*300):
                        put(c,device(c),(n,i),1798300000,'usage','model',(90,80,10,5,100,0))
                    put(c,device(c),'duplicate',1798300000,'usage','model',(90,80,10,5,100,0))
                    put(c,device(c),n,1799900000,'usage','model',(1,0,0,0,1,0))
                    for (key,ts) in c.execute("SELECT id,ts FROM events WHERE kind='usage'").fetchall():
                        put(c,device(c),key,ts,'proof')
                sync(c,url)
                with c:c.execute('UPDATE events SET sent=0')
                sync(c,url)
        with concurrent.futures.ThreadPoolExecutor(3) as pool:list(pool.map(client,[1,2,3]))
        http.shutdown();http.server_close()
        with closing(connect(db)) as c:
            assert c.execute('select count(*) from events').fetchone()[0]==3612
            s=report(c,'2026-12',{'*':[1,0.1,2]})['devices']
            assert s['ambiguous']['usage']==1
            assert sorted(x['units'] for x in s.values())==[38,11400,22800,34200]
            assert len(report(c,'2027-01')['devices'])==3
            print('PASS concurrent, replay, weights, month, ambiguous',sorted(x['units_pct'] for x in s.values()))
        folder=root/'sessions';folder.mkdir()
        f=folder/'rollout-test.jsonl'
        rec=dict(type='token_usage_record',timestamp='2026-12-26T10:00:00Z',payload=dict(response_id='privateMarker',usage=dict(zip(FIELDS,[5,4,3,2,8,0])),model='abc'))
        raw=json.dumps(rec).encode()
        f.write_bytes(b'{"type":"response_item","payload":{"type":"message","text":"privateMarker"}}\n'+raw[:90])
        local=root/'watch.db'
        proc=subprocess.Popen([sys.executable,str(P(__file__).with_name('meter.py')),'watch','--interval','2','--db',str(local)],env=dict(os.environ,CODEX_HOME=str(root),LOCALAPPDATA=str(root),METER_URL=""))
        try:
            time.sleep(3)
            with closing(connect(local)) as c:
                assert not report(c,'2026-12')['devices']
                with f.open('ab') as stream:stream.write(raw[90:]+b'\n'+raw+b'\n')
                time.sleep(3)
                assert report(c,'2026-12')['devices']['unattributed']['usage']==1
                assert b'privateMarker' not in local.read_bytes()
        finally:proc.terminate();proc.wait()
        print('PASS background, incomplete line, duplicate, privacy marker')
if __name__=='__main__':run()
