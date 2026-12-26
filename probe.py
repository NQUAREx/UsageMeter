import json,subprocess,shutil,threading
def limits():
 p=subprocess.Popen([shutil.which('codex.exe'),'app-server','--stdio'],stdin=-1,stdout=-1,stderr=-3,creationflags=0x08000000)
 timer=threading.Timer(25,p.kill);timer.start()
 try:
  def send(**v):
   p.stdin.write(json.dumps(v).encode()+b'\n');p.stdin.flush()
  send(id=1,method='initialize',params={'clientInfo':{'name':'local_meter','version':'0.1'}})
  for line in p.stdout:
   r=json.loads(line)
   if 'error' in r:raise ValueError(r['error']['code'])
   if r.get('id')==1:
    send(method='initialized')
    send(id=2,method='account/rateLimits/read',params={})
   elif r.get('id')==2:
    return r['result']['rateLimits']
  raise TimeoutError()
 finally:
  timer.cancel();p.stdin.close()
  try:p.wait(timeout=2)
  except subprocess.TimeoutExpired:p.kill();p.wait()
if __name__=='__main__':
 r=limits();print(r.keys())
 for k in ['primary','secondary']:print({a:b for a,b in (r.get(k) or {}).items() if a in ['usedPercent','windowDurationMins','resetsAt']})
