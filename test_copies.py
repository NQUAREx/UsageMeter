"""Расходящиеся копии ответа дают один и тот же итог при любом порядке."""
from contextlib import closing
from itertools import permutations
from pathlib import Path
import tempfile
import unittest
import meter
from fixtures import A, B, MONTH, PC, hub as serve_hub, totals, turn, usage

KEY = meter.digest('usage', 'R')
WHEN = 1798329600


def row(dev, n, ts=WHEN, model='gpt-6.2-sol.default'):
    return [dev, KEY, ts, 'usage', model, n, 0, 0, 0, n, 0]


class CopyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_same_device_any_order(self):
        rows = [row(A, 10), row(A, 20), row(A, 10, WHEN + 1), [A, meter.digest('proof', KEY), WHEN, 'proof', '-'] + [0] * 6]
        results = []
        for i, order in enumerate(permutations(rows)):
            with closing(meter.connect(self.root / f'{i}.db')) as db:
                for item in order + order:
                    meter.store(db, item)
                results.append(meter.report(db, MONTH)['devices'])
                self.assertEqual(meter.auth.pending(db), 4)
        self.assertTrue(all(x == results[0] for x in results))
        self.assertEqual(list(results[0]), ['ambiguous'])
        self.assertEqual(results[0]['ambiguous']['total_tokens'], 10)
        self.assertEqual(results[0]['ambiguous']['conflicting_usage'], 1)

    def test_same_time_on_two_devices(self):
        for rows in permutations([row(A, 20), row(A, 10), row(B, 15)]):
            with closing(meter.connect(self.root / f'{rows[0][5]}-{rows[1][5]}.db')) as db:
                for item in rows:
                    meter.store(db, item)
                self.assertEqual(totals(db), {'ambiguous': 10})

    def test_model_and_month(self):
        late = 1799000000
        with closing(meter.connect(self.root / 'x.db')) as db:
            meter.store(db, row(A, 10, late))
            meter.store(db, row(A, 10))
            self.assertEqual(totals(db), {'ambiguous': 10})
            self.assertFalse(meter.report(db, '2027-01')['devices'])
        with closing(meter.connect(self.root / 'y.db')) as db:
            for model in ('gpt-6.2-sol.priority', 'gpt-6.2-sol.default'):
                meter.store(db, row(A, 10, model=model))
            self.assertEqual(meter.report(db, MONTH)['devices']['ambiguous']['units'], 500)

    def test_identical_replay(self):
        with closing(meter.connect(self.root / 'x.db')) as db:
            for _ in range(3):
                meter.store(db, row(A, 10))
            self.assertEqual(totals(db), {'unattributed': 10})
            self.assertEqual(db.execute('SELECT count(*) FROM variants').fetchone(), (0,))

    def test_journal_to_server(self):
        # Вторая версия доходит до сервера тем же форматом и не начисляется дважды.
        hub, url = serve_hub(self)
        for i, order in enumerate(((10, 20), (20, 10))):
            pc = PC(self, str(i), A)
            pc.history(turn('other', 0, 1) + b''.join(usage('R', 100, n, 'other') for n in order))
            pc.scan()
            self.assertEqual(meter.auth.pending(pc.db), 3)
            for _ in range(2):
                meter.sync(pc.db, url)
                self.assertEqual(totals(hub), {'unattributed': 1, 'ambiguous': 10})
                self.assertEqual(totals(pc.db), totals(hub))
                self.assertEqual(hub.execute('SELECT count(*) FROM variants').fetchone(), (1,))
                with pc.db:
                    pc.db.execute('UPDATE variants SET sent=0')


if __name__ == '__main__':
    unittest.main()
