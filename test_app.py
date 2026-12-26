"""Окно настройки: код, ярлык и повторный запуск. Настоящие окна, рабочий стол и ChatGPT не используются."""
from contextlib import closing
from pathlib import Path
import io
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib import error
import app
import device_auth as auth
import lifecycle
import meter

URL = 'https://meter.example.org/events'
SITE = 'https://meter.example.org'


class Fake:
    """Вместо окна: вводит коды по очереди и запоминает сообщения."""

    def __init__(self, codes=(), agree=True, skip=False):
        self.codes, self.agree, self.said, self.names, self.closed = codes, agree, [], [], False
        self.skip, self.copied = skip, None

    def ask(self, connect, again=False):
        self.again = again
        for code in self.codes:
            problem = connect(code)
            if not problem:
                return True
            self.said.append(problem)
        return self.skip and again

    def copy(self, text):
        self.copied = text

    def confirm(self, person):
        self.names.append(person)
        return self.agree

    def say(self, text):
        self.said.append(text)

    def close(self):
        self.closed = True


class AppTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path, self.target = self.root / 'local.db', self.root / 'data/UsageMeterApp.exe'
        self.file = self.root / 'download.exe'
        self.file.write_bytes(b'v1')
        self.db = meter.connect(self.path)
        self.addCleanup(self.db.close)
        self.number = str(auth.uuid.UUID(meter.device(self.db)))
        self.shell = []
        self.shell_ok = True
        for name, value in dict(PATH=self.path, TARGET=self.target, powershell=self.powershell).items():
            patcher = patch.object(app, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        original = app.install
        patcher = patch.object(app, 'install', lambda source: original(source, self.target))
        patcher.start()
        self.addCleanup(patcher.stop)

    def powershell(self, script, **env):
        self.shell.append((script, env))
        return self.shell_ok

    def server(self, *answers):
        """Ответ None означает успешную регистрацию."""
        answers = iter(answers)

        def post(url, data, *rest):
            answer = next(answers)
            if answer:
                raise answer
            return 201, json.dumps(dict(deviceId=json.loads(data)['deviceId'], deviceToken='synthetic', participantId='samir')).encode()
        return patch.object(auth, 'post', side_effect=post)

    def prepare(self, window, source=None):
        with patch.object(auth, 'vault', return_value='synthetic'):
            return app.prepare(self.db, window, dict(url=URL, names=dict(samir='Самир')), source)

    def test_first_run(self):
        window = Fake(['code'])
        with self.server(None) as post:
            self.assertTrue(self.prepare(window, self.file))
        self.assertEqual(json.loads(post.call_args.args[1])['pairingCode'], 'code')
        self.assertEqual(window.names, ['Самир'])
        self.assertEqual(auth.setting(self.db, 'protected'), SITE)
        self.assertEqual(self.target.read_bytes(), b'v1')
        self.assertEqual(self.shell, [(app.SHORTCUT, dict(METER_EXE=str(self.target)))])
        self.assertIn('Готово', window.said[-1])

    def test_shortcut_run_is_silent(self):
        auth.remember(self.db, 'protected', SITE)
        self.target.parent.mkdir()
        self.target.write_bytes(b'v1')
        window = Fake()
        self.assertTrue(self.prepare(window, self.target))
        self.assertEqual((window.said, self.shell), ([], []))

    def test_new_file_replaces_old_copy(self):
        auth.remember(self.db, 'protected', SITE)
        self.target.parent.mkdir()
        self.target.write_bytes(b'v0')
        self.assertTrue(self.prepare(Fake(), self.file))
        self.assertEqual(self.target.read_bytes(), b'v1')
        # Работающую копию Windows заменить не даёт.
        self.file.write_bytes(b'v2')
        window = Fake()
        with patch('os.replace', side_effect=PermissionError()):
            self.assertFalse(self.prepare(window, self.file))
        self.assertIn('уже работает', window.said[0])
        self.assertEqual([x.name for x in self.target.parent.iterdir()], [self.target.name])

    def test_bad_codes_can_be_retried(self):
        gone = error.HTTPError(URL, 400, '', {}, io.BytesIO())
        window = Fake(['old', 'denied', 'offline', 'good'])
        with self.server(gone, auth.AccessDenied(), error.URLError('down'), None):
            self.assertTrue(self.prepare(window))
        self.assertEqual([x.split()[0] for x in window.said], ['Код', 'Код', 'Нет'])
        self.assertEqual(auth.setting(self.db, 'protected'), SITE)

    def test_wrong_person_sends_nothing(self):
        window = Fake(['code'], agree=False)
        with self.server(None):
            self.assertFalse(self.prepare(window, self.file))
        self.assertEqual(auth.setting(self.db, 'protected'), 'paused')
        self.assertFalse(self.target.exists())
        self.assertEqual(self.shell, [])
        # Сервер уже записал владельца, новый код без помощи не подойдёт.
        self.assertEqual(window.copied, self.number)
        self.assertIn(self.number, window.said[0])

    def test_registered_computer_gets_number(self):
        window = Fake(['lost', 'lost', 'new'])
        taken = error.HTTPError(URL, 409, '', {}, io.BytesIO())
        self.addCleanup(taken.close)
        with self.server(TimeoutError(), auth.AccessDenied(), taken):
            self.assertFalse(self.prepare(window))
        self.assertEqual([self.number in x for x in window.said], [False, False, True])
        self.assertEqual(window.copied, self.number)

    def test_revoked_computer_can_work_without_sending(self):
        auth.remember(self.db, 'protected', 'paused')
        window = Fake(skip=True)
        self.assertTrue(self.prepare(window))
        self.assertTrue(window.again)
        with self.assertRaises(auth.AccessDenied):
            auth.destination(self.db, None)

    def test_broken_binding_is_reported(self):
        for site, key in ((SITE, auth.StorageUnavailable()), ('https://old.example.org', None)):
            auth.remember(self.db, 'protected', site)
            window = Fake()
            with patch.object(auth, 'vault', side_effect=key, return_value='synthetic'):
                self.assertTrue(app.prepare(self.db, window, dict(url=URL), None))
            self.assertIn('не отправляются', window.said[0])
            self.assertEqual(auth.setting(self.db, 'protected'), site)

    def test_collects_without_shortcut(self):
        auth.remember(self.db, 'protected', SITE)
        self.shell_ok = False
        window = Fake()
        self.assertTrue(self.prepare(window, self.file))
        self.assertIn(str(self.target), window.said[0])

    def test_local_mode_is_not_asked_again(self):
        auth.unbind(self.db)
        self.assertTrue(self.prepare(Fake()))

    def run_main(self, window, *args):
        with patch.object(app, 'Window', return_value=window), patch('sys.argv', ['app.py', *args]), \
                patch.object(lifecycle, 'running', side_effect=[OSError(), False, True]), patch.object(app.time, 'sleep'), \
                patch.object(auth, 'vault', return_value='synthetic'), patch.object(app, 'config', return_value=dict(url=URL)), \
                patch.object(lifecycle, 'desktop') as desktop:
            app.main()
        return desktop.call_count

    def test_collects_only_after_setup(self):
        window = Fake()
        self.assertEqual(self.run_main(window), 0)
        self.assertEqual((self.shell, window.closed), ([], True))
        auth.remember(self.db, 'protected', SITE)
        self.assertEqual(self.run_main(Fake()), 1)
        self.assertEqual(self.shell, [(app.OPEN, {})])
        self.shell_ok = False
        window = Fake()
        self.assertEqual(self.run_main(window), 0)
        self.assertIn('Не нашёл', window.said[0])

    def test_failure_is_shown(self):
        window = Fake()
        with patch.object(meter, 'connect', side_effect=OSError()):
            self.assertEqual(self.run_main(window), 0)
        self.assertIn('OSError', window.said[0])
        self.assertTrue(window.closed)


class WindowTests(unittest.TestCase):
    """Настоящий Tk за пределами экрана. Клавиатура и мышь не используются."""

    def test_code_window(self):
        window = app.Window()
        window.root.geometry('+-4000+-4000')
        tried = []

        def connect(code):
            tried.append(code)
            if len(tried) == 1:
                return 'Код не подошёл'

        def drive():
            window.submit(connect)
            window.code.insert(0, ' first ')
            window.submit(connect)
            texts.append(window.status['text'])
            with patch.object(window.root, 'clipboard_get', return_value='second\n'):
                window.shortcut(type('Event', (), dict(keycode=86))())
            window.submit(connect)
        texts = []
        window.root.after(50, drive)
        window.root.after(5000, window.root.quit)
        copied = []
        with patch.object(window.root, 'clipboard_append', copied.append), patch.object(window.root, 'clipboard_clear'):
            window.copy('id')
        self.assertEqual(copied, ['id'])
        # Тест не забирает фокус у того, кто работает за компьютером.
        with patch('tkinter.Misc.focus_force'):
            self.assertTrue(window.ask(connect))
        window.close()
        window = app.Window()
        window.root.geometry('+-4000+-4000')
        window.root.after(50, lambda: window.root.nametowidget('.!frame.!button3').invoke())
        window.root.after(5000, window.root.quit)
        with patch('tkinter.Misc.focus_force'):
            self.assertTrue(window.ask(self.fail, True))
        window.close()
        self.assertEqual(tried, ['first', 'second'])
        self.assertIn('Код не подошёл', texts[0])


if __name__ == '__main__':
    unittest.main()
