"""Замена, усечение и переименование журналов не теряют и не удваивают события."""
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch
import meter
from fixtures import CHAT, PC, line, start, turn, usage


class RotationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pc = PC(self, 'pc')
        self.file = self.pc.root / 'sessions/rollout-shared.jsonl'

    def replace(self, path, data):
        fresh = path.with_name('fresh.tmp')
        fresh.write_bytes(data)
        os.replace(fresh, path)

    def total(self):
        return sum(self.pc.totals().values())

    def test_replaced_journal(self):
        head = line('session_meta', 0, id=CHAT)
        # Новый файл равной, большей и меньшей длины.
        for i, data in enumerate((turn('B', 0, 20), turn('B', 0, 20) + turn('C', 2000, 5), usage('B', 0, 20, 'B'))):
            with self.subTest(i):
                self.pc = PC(self, f'replace{i}')
                self.file = self.pc.root / 'sessions/rollout-shared.jsonl'
                self.pc.history(turn('A', 0, 10))
                self.pc.scan()
                self.replace(self.file, head + data)
                for _ in range(2):
                    self.pc.scan()
                self.assertEqual(self.total(), 35 if i == 1 else 30)

    def test_rewritten_in_place(self):
        self.pc.history(turn('A', 0, 10))
        self.pc.scan()
        size = self.file.stat().st_size
        self.pc.history(turn('B', 0, 20))
        self.assertEqual(self.file.stat().st_size, size)
        os.utime(self.file, ns=(1, 1))
        self.pc.scan()
        self.assertEqual(self.total(), 30)
        self.pc.history(turn('C', 0, 40) + turn('D', 2000, 5))
        self.pc.scan()
        self.assertEqual(self.total(), 75)

    def test_replaced_file_with_old_mtime(self):
        self.pc.history(turn('A', 0, 10))
        self.pc.scan()
        st = self.file.stat()
        self.replace(self.file, line('session_meta', 0, id=CHAT) + turn('B', 0, 20))
        os.utime(self.file, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.pc.scan()
        self.assertEqual(self.total(), 30)

    def test_replaced_desktop_log(self):
        self.pc.history(turn('A', 0, 10) + turn('B', 5000, 20))
        self.pc.log(start(0))
        self.pc.scan()
        self.assertEqual(self.pc.totals(), {self.pc.dev: 10, 'unattributed': 20})
        self.replace(self.pc.root / 'logs/desktop.log', start(5000))
        self.pc.scan()
        self.assertEqual(self.pc.totals(), {self.pc.dev: 30})

    def test_renamed_desktop_log_with_unread_tail(self):
        self.pc.history(turn('A', 0, 10) + turn('B', 5000, 20) + turn('C', 9000, 5))
        self.pc.log(start(0))
        self.pc.scan()
        self.pc.log(start(5000))
        log = self.pc.root / 'logs/desktop.log'
        log.rename(log.with_name('desktop.log.1'))
        self.pc.log(start(9000))
        self.pc.scan()
        self.assertEqual(self.pc.totals(), {self.pc.dev: 35})

    def test_growth_and_idle_do_not_reread(self):
        self.pc.history(turn('A', 0, 10) + b'x' * 10000 + b'\n')
        self.pc.scan()
        with self.file.open('ab') as f:
            f.write(turn('B', 5000, 20))
        with patch.object(meter, 'parse', wraps=meter.parse) as parse:
            self.pc.scan()
            self.assertEqual(parse.call_count, 2)
            self.pc.scan()
            archive = self.pc.root / 'archived_sessions'
            archive.mkdir()
            self.file.rename(archive / self.file.name)
            if os.name == 'nt':
                self.pc.scan()
                self.assertEqual(parse.call_count, 2)
        self.pc.scan()
        self.assertEqual(self.total(), 30)

    def test_same_name_in_two_folders(self):
        self.pc.history(turn('A', 0, 10))
        archive = self.pc.root / 'archived_sessions'
        archive.mkdir()
        (archive / self.file.name).write_bytes(line('session_meta', 0, id=CHAT) + turn('B', 0, 20))
        self.pc.scan()
        with patch.object(meter, 'parse') as parse:
            self.pc.scan()
            parse.assert_not_called()
        with (archive / self.file.name).open('ab') as f:
            f.write(turn('C', 5000, 5))
        self.pc.scan()
        self.assertEqual(self.total(), 35)

    def test_losses_of_old_version_are_recovered(self):
        # v0.2.0 запомнила только длину. Контрольных отпечатков в её базе нет.
        self.pc.history(turn('A', 0, 10))
        self.pc.scan()
        with self.pc.db:
            self.pc.db.execute('DELETE FROM marks')
            self.pc.db.execute('UPDATE events SET sent=1')
        self.replace(self.file, line('session_meta', 0, id=CHAT) + turn('B', 0, 20))
        self.pc.scan()
        self.assertEqual(self.total(), 30)
        self.assertEqual(meter.auth.pending(self.pc.db), 1)

    def test_old_version_moved_position(self):
        # После временного возврата на v0.2.0 позиция ушла вперёд, отпечаток остался прежним.
        self.pc.history(turn('A', 0, 10))
        self.pc.scan()
        with self.file.open('ab') as f:
            f.write(turn('B', 5000, 20))
        with self.pc.db:
            self.pc.db.execute('UPDATE offsets SET pos=?', (self.file.stat().st_size,))
        self.pc.scan()
        self.assertEqual(self.total(), 30)

    def test_failed_transaction_repeats(self):
        self.pc.history(turn('A', 0, 10))
        self.pc.scan()
        self.replace(self.file, line('session_meta', 0, id=CHAT) + turn('B', 0, 20))
        with patch.object(meter, 'footprint', side_effect=OSError()):
            self.assertEqual(meter.scan(self.pc.db, self.pc.root, self.pc.root / 'logs'), 1)
        self.assertEqual(self.total(), 10)
        self.pc.scan()
        self.assertEqual(self.total(), 30)

    def test_large_file_is_read_in_portions(self):
        data = b''.join(usage(str(i), i, 1, 'x') for i in range(12000))
        self.pc.history(data)
        real, calls = meter.advance, []

        def advance(*args):
            calls.append(args)
            if len(calls) == 2:
                raise OSError()
            real(*args)

        # Сбой на второй порции оставляет первую вместе с её позицией.
        with patch.object(meter, 'advance', advance):
            self.assertEqual(meter.scan(self.pc.db, self.pc.root, self.pc.root / 'logs'), 1)
        self.assertEqual(self.total(), 4999)
        with patch.object(meter, 'parse', wraps=meter.parse) as parse:
            self.pc.scan()
            self.assertEqual(parse.call_count, 7001)
            self.pc.scan()
            self.assertEqual(parse.call_count, 7001)
        self.assertEqual(self.total(), 12000)

    def test_incomplete_and_nested_lines(self):
        whole = turn('A', 0, 10)
        self.pc.history(whole[:-20])
        self.pc.scan()
        self.assertEqual(self.total(), 0)
        with self.file.open('ab') as f:
            f.write(whole[-20:] + b'{"type":"event_msg","payload":' + b'[' * 200000 + b'\n' + turn('B', 5000, 20))
        self.pc.scan()
        self.assertEqual(self.total(), 30)

    def test_text_is_not_stored(self):
        self.pc.history(line('response_item', 0, type='message', text='privateMarker') + turn('A', 0, 10))
        self.pc.log(start(0))
        self.pc.scan()
        for path in self.pc.root.glob('local.db*'):
            data = path.read_bytes()
            for secret in (b'privateMarker', CHAT.encode(), b'rollout-shared'):
                self.assertNotIn(secret, data)


if __name__ == '__main__':
    unittest.main()
