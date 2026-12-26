import json
from http.server import BaseHTTPRequestHandler,HTTPServer
from contextlib import closing
from meter import connect,valid,digest
def serve(path,port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            self.connection.settimeout(10)
            try:
                n=int(self.headers.get('Content-Length','0'))
                if self.path!='/events' or not 0<n<=100000:raise ValueError()
                body=self.rfile.read(n).decode('ascii')
                rows=json.loads(body)
                if not isinstance(rows,list) or not 1<=len(rows)<=250 or not all(isinstance(r,list) and valid(r) for r in rows):raise ValueError()
                with closing(connect(path)) as c,c:
                    c.executemany('INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,1)',rows)
            except Exception:
                self.send_error(400);return
            self.send_response(200);self.end_headers()
            self.wfile.write(digest(body).encode())
    return HTTPServer(('127.0.0.1',port),Handler)
