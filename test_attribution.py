"""Один локальный старт подтверждает не больше одного хода. Сомнение не превращается во владельца."""
from contextlib import closing
from itertools import permutations
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import meter
from fixtures import A, B, C, CHAT, MONTH, PC, hub as serve_hub, line, stamp, start, totals, turn, usage

FORK = CHAT.replace('1', '2')
# Таблицы v0.2.0 без изменений. Так выглядит база до обновления.
OLD_SCHEMA = '''
CREATE TABLE events(device TEXT,id TEXT,ts INTEGER,kind TEXT,model TEXT,a INTEGER,b INTEGER,c INTEGER,d INTEGER,e INTEGER,f INTEGER,sent INTEGER DEFAULT 0,PRIMARY KEY(device,id));
CREATE TABLE offsets(file TEXT PRIMARY KEY,pos INTEGER,errors INTEGER,tier TEXT);
CREATE TABLE starts(thread TEXT,ms INTEGER,PRIMARY KEY(thread,ms));
CREATE TABLE tasks(turn TEXT PRIMARY KEY,thread TEXT,ms INTEGER);
CREATE TABLE links(response TEXT PRIMARY KEY,turn TEXT);
CREATE TABLE settings(k TEXT PRIMARY KEY,v TEXT);
'''


class AttributionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_close_turns_have_no_owner(self):
        # Истина: ход A на 10 токенов, ход B на 20. C только читает общую историю.
        hub, url = serve_hub(self)
        for delta in (0, 500, 999, 1000):
            with self.subTest(delta=delta):
                with hub:
                    hub.execute('DELETE FROM events')
                pcs = [PC(self, f'{delta}-{dev[0]}', dev) for dev in (A, B, C)]
                for pc in pcs:
                    pc.history(turn('A', 0, 10) + turn('B', delta, 20))
                pcs[0].log(start(0))
                for pc in pcs:
                    pc.scan()
                    meter.sync(pc.db, url)
                close = delta < 1000
                self.assertEqual(totals(hub), {'unattributed': 30} if close else {A: 10, 'unattributed': 20})
                pcs[1].log(start(delta))
                pcs[1].scan()
                meter.sync(pcs[1].db, url)
                self.assertEqual(totals(hub), {'unattributed': 30} if close else {A: 10, B: 20})
                if close:
                    held = meter.report(pcs[0].db, MONTH)['devices']['unattributed']
                    self.assertEqual(held['several_turns'], 2)

    def test_one_turn_with_many_responses(self):
        pc = PC(self, 'pc')
        pc.history(turn('parent', 0, 10) + usage('second', 400, 5, 'parent')
                   + usage('child', 900, 20, 'agent', 'parent') + turn('next', 5000, 30))
        pc.log(start(0) + start(5000))
        pc.scan()
        self.assertEqual(pc.totals(), {pc.dev: 65})

    def test_logs_inside_windows_package(self):
        pc = PC(self, 'pc')
        pc.history(turn('A', 0, 10) + turn('B', 5000, 20) + turn('C', 9000, 40))
        base = pc.root / 'local'
        package = base / 'Packages/OpenAI.Codex_test/LocalCache/Local/Codex/Logs/2026'
        # Одинаковые имена в двух папках не должны делить одну позицию чтения.
        logs = ((base / 'Codex/Logs/2026', 0), (package, 5000),
                (base / 'Packages/Other_test/LocalCache/Local/Codex/Logs', 9000))
        with patch.object(meter, 'BASE', base / 'UsageMeter'):
            meter.scan(pc.db, pc.root)
            self.assertEqual(pc.totals(), {'unattributed': 70})
            for folder, ms in logs:
                folder.mkdir(parents=True)
                (folder / 'desktop.log').write_bytes(start(ms))
            for _ in range(2):
                self.assertEqual(meter.scan(pc.db, pc.root), 0)
        self.assertEqual(pc.totals(), {pc.dev: 30, 'unattributed': 40})

    def test_two_local_starts_are_not_paired_by_guess(self):
        pc = PC(self, 'pc')
        pc.history(turn('one', 0, 10) + turn('two', 700, 20))
        pc.log(start(0) + start(700))
        pc.scan()
        self.assertEqual(pc.totals(), {'unattributed': 30})

    def test_order_of_evidence(self):
        # Старт и оба хода приходят в любом порядке, итог один.
        steps = {'log': lambda pc: pc.log(start(300)),
                 'one': lambda pc: pc.history(turn('one', 0, 10), name='one'),
                 'two': lambda pc: pc.history(turn('two', 900, 20), name='two')}
        for i, order in enumerate(permutations(steps)):
            pc = PC(self, str(i))
            for step in order:
                steps[step](pc)
                pc.scan()
            self.assertEqual(pc.totals(), {'unattributed': 30}, order)
            self.assertEqual(pc.proofs(), 0, order)

    def test_sent_proof_is_withdrawn_when_history_arrives(self):
        hub, url = serve_hub(self)
        pc = PC(self, 'pc', A)
        pc.history(turn('A', 0, 10))
        pc.log(start(0))
        pc.scan()
        meter.sync(pc.db, url)
        self.assertEqual(totals(hub), {A: 10})
        pc.history(turn('A', 0, 10) + turn('B', 500, 20))
        pc.scan()
        # Расход B, повтор исходного proof и отзыв.
        self.assertEqual(meter.auth.pending(pc.db), 3)
        meter.sync(pc.db, url)
        for db in (hub, pc.db):
            self.assertEqual(totals(db), {'unattributed': 30})
            self.assertEqual(meter.report(db, MONTH)['devices']['unattributed']['withdrawn_proof'], 1)
        with pc.db:
            pc.db.execute('UPDATE events SET sent=0')
            pc.db.execute('UPDATE variants SET sent=0')
        meter.sync(pc.db, url)
        self.assertEqual(totals(hub), {'unattributed': 30})
        self.assertEqual(hub.execute('SELECT count(*) FROM variants').fetchone(), (1,))
        # Подтверждение другого ПК по-прежнему даёт владельца.
        self.assertEqual(hub.execute('SELECT count(*) FROM events').fetchone(), (3,))
        meter.put(hub, B, meter.digest('usage', 'A'), 1798329600, 'proof')
        self.assertEqual(totals(hub), {B: 10, 'unattributed': 20})

    def test_unsent_proof_never_leaves(self):
        hub, url = serve_hub(self)
        pc = PC(self, 'pc')
        pc.history(turn('A', 0, 10))
        pc.log(start(0))
        pc.scan()
        self.assertEqual(pc.proofs(), 1)
        pc.history(turn('A', 0, 10) + turn('B', 500, 20))
        pc.scan()
        self.assertEqual(pc.db.execute('SELECT count(*) FROM drafts').fetchone(), (0,))
        meter.sync(pc.db, url)
        self.assertEqual(hub.execute("SELECT count(*) FROM events WHERE kind='proof'").fetchone(), (0,))
        self.assertEqual(hub.execute('SELECT count(*) FROM variants').fetchone(), (0,))

    def test_proof_with_lost_ack_is_withdrawn(self):
        hub, url = serve_hub(self)
        pc = PC(self, 'pc')
        pc.history(turn('A', 0, 10))
        pc.log(start(0))
        pc.scan()
        real = meter.auth.send

        def lost(*args):
            real(*args)
            raise TimeoutError()

        with patch.object(meter.auth, 'send', lost), self.assertRaises(TimeoutError):
            meter.sync(pc.db, url)
        self.assertEqual(totals(hub), {pc.dev: 10})
        pc.history(turn('A', 0, 10) + turn('B', 500, 20))
        pc.scan()
        meter.sync(pc.db, url)
        self.assertEqual(totals(hub), {'unattributed': 30})
        self.assertEqual(meter.auth.pending(pc.db), 0)

    def test_withdrawal_reaches_replaced_server(self):
        # Новый или восстановленный сервер не видел исходного proof. Одинокий отзыв выглядел бы как подтверждение.
        first, url = serve_hub(self, 'first.db')
        second, moved = serve_hub(self, 'second.db')
        pc = PC(self, 'pc', A)
        pc.history(turn('A', 0, 10))
        pc.log(start(0))
        pc.scan()
        meter.sync(pc.db, url)
        pc.history(turn('A', 0, 10) + turn('B', 500, 20))
        pc.scan()
        meter.sync(pc.db, moved)
        proofs = second.execute("SELECT model FROM events WHERE kind='proof' UNION ALL SELECT model FROM variants").fetchall()
        self.assertEqual(proofs, [('-',), ('withdrawn',)])
        meter.put(second, B, 'A', 1796119200, 'usage', 'gpt-6.2-sol.unknown', (10, 0, 0, 0, 10, 0))
        self.assertEqual(totals(second), {'unattributed': 30})
        pc.scan()
        self.assertEqual(meter.auth.pending(pc.db), 0)

    def test_proof_of_old_version_with_lost_ack(self):
        # База уже открывалась новой версией, потом v0.2.0 создала proof и потеряла ACK.
        hub, url = serve_hub(self)
        pc = PC(self, 'pc', A)
        pc.history(turn('A', 0, 10))
        pc.log(start(0))
        pc.scan()
        meter.sync(pc.db, url)
        with pc.db:
            pc.db.execute('UPDATE events SET sent=0')
        pc.history(turn('A', 0, 10) + turn('B', 500, 20))
        pc.scan()
        meter.sync(pc.db, url)
        self.assertEqual(totals(hub), {'unattributed': 30})

    def test_fork_order(self):
        # Копия истории повторяет turn_id под другим чатом.
        for i, order in enumerate(permutations(('original', 'fork', 'log'))):
            pc = PC(self, str(i))
            for step in order:
                if step == 'log':
                    pc.log(start(0))
                else:
                    pc.history(turn('shared', 0, 10), CHAT if step == 'original' else FORK, step)
                pc.scan()
            self.assertEqual(pc.totals(), {pc.dev: 10}, order)

    def test_response_linked_to_two_turns(self):
        parts = [turn('mine', 0, 1) + usage('R', 100, 10, 'mine'), turn('other', 9000, 2) + usage('R', 100, 10, 'other')]
        for i, order in enumerate(permutations(range(2))):
            pc = PC(self, str(i))
            pc.log(start(0))
            for n in order:
                pc.history(parts[n], name=str(n))
                pc.scan()
            self.assertEqual(pc.totals(), {pc.dev: 1, 'unattributed': 12}, order)
            self.assertEqual(meter.report(pc.db, MONTH)['devices']['unattributed']['several_links'], 1)

    def test_upgrade_reviews_old_proofs(self):
        # v0.2.0 успела отправить ложный proof и оставила второй в очереди.
        root = self.root / 'old'
        (root / 'sessions').mkdir(parents=True)
        log = root / 'sessions/rollout-shared.jsonl'
        log.write_bytes(line('session_meta', 0, id=CHAT) + turn('A', 0, 10) + turn('B', 500, 20))
        thread = meter.digest(CHAT)
        at = round(meter.datetime.fromisoformat(stamp(0)).timestamp() * 1000)
        with closing(sqlite3.connect(root / 'local.db')) as db, db:
            db.executescript(OLD_SCHEMA)
            db.executemany('INSERT INTO settings VALUES(?,?)', [('device', A), ('origin_v1', '1')])
            db.execute('INSERT INTO starts VALUES(?,?)', (thread, at))
            db.execute('INSERT INTO offsets VALUES(?,?,0,?)', (meter.digest(log.name), log.stat().st_size, 'unknown'))
            for name, ms, n, sent in (('A', 0, 10, 1), ('B', 500, 20, 0)):
                key = meter.digest('usage', name)
                db.execute('INSERT INTO tasks VALUES(?,?,?)', (meter.digest(name), thread, at + ms))
                db.execute('INSERT INTO links VALUES(?,?)', (key, meter.digest(name)))
                db.execute('INSERT INTO events VALUES(?,?,?,?,?,?,0,0,0,?,0,?)',
                           (A, key, 1796119200, 'usage', 'gpt-6.2-sol.unknown', n, n, sent))
                db.execute('INSERT INTO events VALUES(?,?,?,?,?,0,0,0,0,0,0,?)',
                           (A, meter.digest('proof', key), 1796119200, 'proof', '-', sent))
        with closing(sqlite3.connect(root / 'local.db')) as db:
            before = db.execute('SELECT * FROM events ORDER BY id').fetchall()
        with closing(meter.connect(root / 'local.db')) as db:
            for _ in range(2):
                meter.scan(db, root, root / 'logs')
                self.assertEqual(totals(db), {'unattributed': 30})
                # Два отзыва и повтор отправленного proof добавились к прежним двум строкам.
                self.assertEqual(meter.auth.pending(db), 5)
                self.assertEqual([x[:-1] for x in db.execute('SELECT * FROM events ORDER BY id')], [x[:-1] for x in before])
                self.assertEqual(meter.device(db), A)


if __name__ == '__main__':
    unittest.main()
