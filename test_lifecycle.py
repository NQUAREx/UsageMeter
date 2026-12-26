from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import json
import os
import sqlite3
import subprocess
import sys
import time
import lifecycle
import meter


class Clock:
    def __init__(self):
        self.now = 0

    def sleep(self, seconds):
        self.now += seconds


class LifecycleTests(unittest.TestCase):
    def test_windows_and_tray(self):
        clock = Clock()
        reads, uploads, finishes = [], [], []

        def active():
            # Второе окно закрыто, основное осталось в трее. Затем падение и перезапуск.
            return clock.now < 5 or 10 <= clock.now < 15

        lifecycle.session(active, lambda: reads.append(clock.now),
                          lambda: uploads.append(clock.now), finishes.append,
                          3, lambda: clock.now, clock.sleep)
        self.assertEqual(reads[0], 0)
        self.assertTrue(any(10 <= t < 15 for t in uploads))
        self.assertEqual(finishes, [10])
        self.assertGreaterEqual(reads[-2], 25)
        self.assertGreater(reads[-1], reads[-2])

    def test_cli_and_probe_only(self):
        clock = Clock()
        lifecycle.session(lambda: False, self.fail, self.fail, self.fail,
                          2, lambda: clock.now, clock.sleep)
        self.assertEqual(clock.now, 15)

    def test_detector_failure_during_exit(self):
        clock = Clock()
        reads, finishes = [], []

        def detector():
            if clock.now:
                raise OSError()
            return True

        lifecycle.session(detector, lambda: reads.append(clock.now), lambda: None,
                          finishes.append, 2, lambda: clock.now, clock.sleep)
        self.assertEqual(len(reads), 3)
        self.assertEqual(finishes, [10])

    def test_singleton_and_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'local.db'
            with self.assertRaises(RuntimeError), lifecycle.singleton(path) as first:
                self.assertTrue(first)
                with lifecycle.singleton(path) as second:
                    self.assertFalse(second)
                raise RuntimeError()
            with lifecycle.singleton(path) as again:
                self.assertTrue(again)

    def test_late_line_network_failure_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'sessions').mkdir()
            db = root / 'local.db'
            log = root / 'sessions/rollout-late.jsonl'
            event = dict(type='token_usage_record', timestamp='2026-12-26T17:00:00Z',
                         payload=dict(response_id='fixture', model='demo',
                                      usage=dict(zip(meter.FIELDS, [2, 1, 1, 0, 3, 0]))))
            log.write_text(json.dumps(event))
            clock = Clock()
            with closing(meter.connect(db)) as c:
                dev = meter.device(c)
                reads = []

                def read():
                    reads.append(clock.now)
                    if len(reads) == 3:
                        with log.open('a') as f:
                            f.write('\n')
                    before = meter.auth.pending(c)
                    meter.scan(c, root, root / 'logs')
                    return meter.auth.pending(c) != before

                def finish(budget):
                    with self.assertRaises(TimeoutError), patch.object(meter.auth, 'send', side_effect=TimeoutError()):
                        meter.sync(c, 'http://127.0.0.1/events', meter.time.monotonic() + budget)

                lifecycle.session(lambda: clock.now < 2, read, lambda: None, finish, 2,
                                  lambda: clock.now, clock.sleep)
                self.assertEqual(len(reads), 5)
            with closing(meter.connect(db)) as again:
                self.assertEqual(dev, meter.device(again))
                meter.scan(again, root, root / 'logs')
                self.assertEqual(meter.auth.pending(again), 1)
                self.assertEqual(again.execute('select pos from offsets').fetchone()[0], log.stat().st_size)

    def desktop(self, db, states):
        clock = Clock()
        real = lifecycle.session

        def session(*args):
            real(*args, lambda: clock.now, clock.sleep)

        with patch.object(lifecycle, 'session', session):
            lifecycle.desktop(db, '', 2, active=lambda: states(clock.now))

    def test_desktop_survives_status_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'local.db'
            blocked = db.with_suffix('.status.json')
            blocked.mkdir()
            scans = []

            def scan(conn):
                scans.append(1)
                if len(scans) == 3:
                    blocked.rmdir()
                return 0

            with patch.object(meter, 'scan', scan), patch.object(meter.Network, 'tick') as tick:
                self.desktop(db, lambda now: now < 10)
                self.assertGreater(tick.call_count, 2)
            # После снятия блокировки запись восстановилась, черновиков не осталось.
            self.assertIn('pending', json.loads(blocked.read_text()))
            self.assertFalse(list(Path(tmp).glob('*.tmp')))

    def test_desktop_survives_failed_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'local.db'
            seen = []

            def scan(conn):
                seen.append(json.loads(db.with_suffix('.status.json').read_text()).get('error') if seen else None)
                if len(seen) in (1, 2, 6):
                    raise sqlite3.OperationalError('database is locked')
                return 0

            with patch.object(meter, 'scan', scan):
                self.desktop(db, lambda now: now < 6)
            self.assertEqual(seen[:4], [None, 'OperationalError', 'OperationalError', None])
            self.assertNotIn('error', json.loads(db.with_suffix('.status.json').read_text()))

    def test_heartbeat_waits_for_application(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(meter.Network, 'pulse', autospec=True) as pulse:
            db = Path(tmp) / 'local.db'
            self.desktop(db, lambda now: False)
            pulse.assert_not_called()
            with patch.object(meter, 'scan', return_value=0):
                self.desktop(db, lambda now: now < 4)
            pulse.assert_called()

    def test_watch_survives_status_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'sessions').mkdir()
            db = root / 'local.db'
            status = db.with_suffix('.status.json')
            status.mkdir()
            env = dict(os.environ, CODEX_HOME=tmp, LOCALAPPDATA=tmp, METER_URL='')
            proc = subprocess.Popen([sys.executable, meter.__file__, 'watch', '--interval', '2', '--db', str(db)], env=env)

            def wait(ready):
                end = time.monotonic() + 15
                while not ready():
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), end)
                    time.sleep(.1)

            def count():
                with closing(meter.connect(db)) as c:
                    return meter.auth.pending(c)

            try:
                wait(db.exists)
                time.sleep(1)
                event = dict(type='token_usage_record', timestamp='2026-12-26T17:00:00Z',
                             payload=dict(response_id='late', model='demo', usage=dict(zip(meter.FIELDS, [2, 1, 1, 0, 3, 0]))))
                (root / 'sessions/rollout-late.jsonl').write_text(json.dumps(event) + '\n')
                wait(lambda: count() == 1)
                status.rmdir()
                wait(status.is_file)
                self.assertEqual(json.loads(status.read_text())['pending'], 1)
            finally:
                proc.terminate()
                proc.wait()


if __name__ == '__main__':
    unittest.main()
