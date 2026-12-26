"""Three replicas of one thread with independent Desktop logs."""
import tempfile, threading
from contextlib import ExitStack,closing
from meter import *
from receiver import serve

def run():
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        root=P(temp)
        folder=root/'sessions'
        folder.mkdir()
        thread=str(uuid.uuid4())
        events=[dict(type='session_meta',payload={'id':thread})]
        lines=[]
        for i,n in enumerate([10,20,30,40,50]):
            ts=f'2026-12-01T01:00:0{i}.000Z'
            turn=str(uuid.uuid4())
            events.append(dict(type='event_msg',timestamp=ts,payload=dict(type='task_started',turn_id=turn)))
            events.append(dict(type='token_usage_record',timestamp=ts,payload=dict(turn_id=turn,response_id=str(i),model='gpt-6.3-astra',usage=dict(zip(FIELDS,[n,0,0,0,n,0])))))
            lines.append(f'{ts} info [AppServerConnection] response conversationId={thread} errorCode=null hadPending=true method=turn/start\n')
        (folder/'rollout-shared.jsonl').write_text(''.join(json.dumps(e)+'\n' for e in events))
        central=root/'hub.db'
        http=serve(central,0)
        threading.Thread(target=http.serve_forever,daemon=True).start()
        stack.callback(http.server_close)
        stack.callback(http.shutdown)
        url=f'http://127.0.0.1:{http.server_port}/events'
        clients=[]
        for i in range(3):
            logs=root/f'logs{i}'
            logs.mkdir()
            c=stack.enter_context(closing(connect(root/f'{i}.db')))
            clients.append((c,logs))
            scan(c,root,logs)
            sync(c,url)
        db=stack.enter_context(closing(connect(central)))
        assert report(db,'2026-12')['devices']['unattributed']['total_tokens']==150
        for i,(c,logs) in enumerate(clients):
            (logs/'desktop.log').write_text(lines[i]+lines[3]+lines[4].replace('errorCode=null','errorCode=failed'))
            scan(c,root,logs)
            sync(c,url)
        result=report(db,'2026-12')['devices']
        assert [result[device(c)]['total_tokens'] for c,_ in clients]==[10,20,30]
        assert result['ambiguous']['total_tokens']==40
        assert result['unattributed']['total_tokens']==50
        assert sum(x['total_tokens'] for x in result.values())==150
        print('PASS same history, late local logs, conflict, failed RPC, no double counting')
if __name__=='__main__':run()
