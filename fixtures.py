"""Синтетические журналы и отдельные установки для тестов."""
import json
import threading
import meter
from receiver import serve

CHAT = '11111111-1111-4111-8111-111111111111'
MONTH = '2026-12'
A, B, C = (x * 32 for x in 'abc')


def stamp(ms):
    return f'2026-12-01T10:00:{ms // 1000:02}.{ms % 1000:03}Z'


def line(kind, ms, **payload):
    return (json.dumps(dict(timestamp=stamp(ms), type=kind, payload=payload)) + '\n').encode()


def usage(response, ms, n, turn, root=None):
    return line('token_usage_record', ms, turn_id=turn, root_turn_id=root, response_id=response,
                model='gpt-6.2-sol', usage=dict(zip(meter.FIELDS, [n, 0, 0, 0, n, 0])))


def turn(name, ms, n):
    return line('event_msg', ms, type='task_started', turn_id=name) + usage(name, ms, n, name)


def start(ms, chat=CHAT):
    return (f'{stamp(ms)} info [AppServerConnection] response conversationId={chat} '
            'errorCode=null hadPending=true method=turn/start\n').encode()


class PC:
    """Отдельная установка со своей базой, журналом Desktop и копией истории."""

    def __init__(self, test, name, dev=None):
        self.root = test.root / name
        (self.root / 'sessions').mkdir(parents=True)
        (self.root / 'logs').mkdir()
        self.db = meter.connect(self.root / 'local.db')
        test.addCleanup(self.db.close)
        if dev:
            with self.db:
                self.db.execute("UPDATE settings SET v=? WHERE k='device'", (dev,))
        self.dev = meter.device(self.db)

    def history(self, data, chat=CHAT, name='shared'):
        path = self.root / f'sessions/rollout-{name}.jsonl'
        path.write_bytes(line('session_meta', 0, id=chat) + data)

    def log(self, data):
        with (self.root / 'logs/desktop.log').open('ab') as f:
            f.write(data)

    def scan(self):
        assert meter.scan(self.db, self.root, self.root / 'logs') == 0

    def proofs(self):
        return self.db.execute("SELECT count(*) FROM events WHERE kind='proof'").fetchone()[0]

    def totals(self):
        return totals(self.db)


def totals(db):
    return {k: v['total_tokens'] for k, v in meter.report(db, MONTH)['devices'].items()}


def hub(test, name='hub.db'):
    """Штатный Python-приёмник на loopback. Возвращает его базу и адрес."""
    path = test.root / name
    http = serve(path, 0)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    test.addCleanup(http.server_close)
    test.addCleanup(http.shutdown)
    db = meter.connect(path)
    test.addCleanup(db.close)
    return db, f'http://127.0.0.1:{http.server_port}/events'
