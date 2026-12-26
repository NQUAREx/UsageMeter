from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import json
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


if __name__ == '__main__':
    unittest.main()
