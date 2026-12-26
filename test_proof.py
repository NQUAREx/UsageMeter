"""Порядок доставки копий не определяет владельца ответа."""
from contextlib import closing
from itertools import permutations
from tempfile import TemporaryDirectory
from pathlib import Path
import meter


def run():
    a, b = 'a' * 32, 'b' * 32
    key = meter.digest('usage', 'fixture')
    ts = 1798329600
    with TemporaryDirectory() as tmp:
        for i, order in enumerate(permutations('APB')):
            with closing(meter.connect(Path(tmp) / f'{i}.db')) as db:
                delivered = set()
                for step in (*order, *order, 'conflict'):
                    delivered.add(step)
                    if step in ('P', 'conflict'):
                        meter.put(db, b if step == 'P' else a, key, ts + 5000000, 'proof')
                    else:
                        meter.put(db, a if step == 'A' else b, 'fixture', ts, 'usage',
                                  'demo.default', (10, 0, 0, 0, 10, 0))
                    devices = meter.report(db, '2026-12', {'demo': [2, 1, 3]})['devices']
                    # 1798329600 попадает в декабрь UTC, поздний proof приходит в следующем месяце.
                    if not delivered.intersection('AB'):
                        assert not devices
                        continue
                    owner = 'ambiguous' if step == 'conflict' else b if 'P' in delivered else 'unattributed'
                    assert list(devices) == [owner]
                    values = devices[owner]
                    assert values['total_tokens'] == 10 and values['units'] == 20
                    assert values['units_pct'] == values['total_tokens_pct'] == 100
    print('PASS 6 proof permutations, replay, late competing proof')


if __name__ == '__main__':
    run()
