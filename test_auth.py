import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, HTTPServer
import device_auth as auth
import meter


class DeviceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'local.db'
        self.db = meter.connect(self.path)
        self.addCleanup(self.db.close)
        self.dev = meter.device(self.db)
        self.url = 'http://127.0.0.1:5080/events'
        override = patch.object(auth, 'BASE', self.root)
        override.start()
        self.addCleanup(override.stop)

    def test_origin(self):
        for url in ('http://localhost/events', 'http://example.org', 'https://x@evil', 'https://a/b',
                    'https://a?token', 'https://a#x', 'https://a\\@b', 'https://a\t'):
            with self.assertRaises(auth.WrongOrigin):
                auth.origin(url)
        auth.remember(self.db, 'protected', 'https://example.org')
        with self.assertRaises(auth.WrongOrigin):
            meter.sync(self.db, self.url)

    @unittest.skipUnless(os.name == 'nt', 'DPAPI')
    def test_dpapi(self):
        secret = 'fixture-only-unknown-to-sqlite'
        auth.vault(self.dev, self.url, secret)
        self.assertEqual(auth.vault(self.dev, self.url), secret)
        with self.assertRaises(auth.StorageUnavailable):
            auth.vault(self.dev, 'https://example.org')
        for path in self.root.iterdir():
            self.assertNotIn(secret.encode(), path.read_bytes())
        auth.unbind(self.db)
        self.assertFalse(list(self.root.glob('*.dpapi')))

    def test_redirect(self):
        calls = []

        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                calls.append(self.path)
                self.send_response(307)
                self.send_header('Location', '/elsewhere')
                self.end_headers()

        with HTTPServer(('127.0.0.1', 0), Redirect) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with self.assertRaises(auth.error.HTTPError):
                    auth.post(f'http://127.0.0.1:{server.server_port}/events', b'[]', 'test')
            finally:
                server.shutdown()
        self.assertEqual(calls, ['/events'])

    def test_watch(self):
        auth.remember(self.db, 'protected', auth.origin(self.url))
        meter.put(self.db, self.dev, 'initial', 1798300000, 'command')
        self.db.commit()
        now = [0]
        net = meter.Network(self.path, self.url, lambda: now[0])
        with patch.object(auth, 'vault', return_value='test'), patch.object(auth, 'post') as post:
            post.return_value = (200, b'{"serverTime":"2026-12-26T17:00:10Z"}')
            for t in (0, 59, 60, 300):
                now[0] = t
                net.tick(self.db, upload=False)
                net.workers['heartbeat'].join(2)
            self.assertEqual(post.call_count, 3)
            self.assertEqual(json.loads(post.call_args.args[1])['pendingEvents'], 1)
            for problem in (TimeoutError(), auth.AccessDenied()):
                post.side_effect = problem
                with self.assertRaises(type(problem)):
                    meter.sync(self.db, self.url)
            self.assertEqual(auth.pending(self.db), 1)
            post.reset_mock()
            with self.assertRaises(auth.AccessDenied):
                meter.sync(self.db, self.url)
            post.assert_not_called()

    def test_missing_storage(self):
        auth.remember(self.db, 'protected', auth.origin(self.url))
        with self.assertRaises(auth.StorageUnavailable):
            meter.sync(self.db, self.url)
        meter.put(self.db, self.dev, 'offline', 1798300000, 'command')
        self.assertEqual(auth.pending(self.db), 1)

    def test_bind_preserves_registration(self):
        auth.remember(self.db, 'protected', auth.origin(self.url))
        with self.assertRaises(auth.AlreadyBound):
            auth.bind(self.db, self.url)
        self.assertEqual(auth.setting(self.db, 'protected'), auth.origin(self.url))

    def test_unbind_is_local_mode(self):
        auth.remember(self.db, 'protected', auth.origin(self.url))
        auth.unbind(self.db)
        meter.put(self.db, self.dev, 'local', 1798300000, 'command')
        self.db.commit()
        with patch.object(auth, 'post') as post:
            for url in (None, ''):
                meter.sync(self.db, url)
                auth.heartbeat(self.db, url)
            # Явно заданный адрес не включает старый транспорт в обход привязки.
            with self.assertRaises(auth.AccessDenied):
                meter.sync(self.db, self.url)
            # Отказ сервера остаётся ошибкой и без адреса.
            auth.remember(self.db, 'protected', 'paused')
            with self.assertRaises(auth.AccessDenied):
                meter.sync(self.db, '')
            post.assert_not_called()
        self.assertEqual(auth.pending(self.db), 1)

    def test_once_after_unbind(self):
        auth.unbind(self.db)
        program = [sys.executable, str(Path(meter.__file__)), 'once', '--db', str(self.path)]
        env = dict(os.environ, CODEX_HOME=str(self.root), LOCALAPPDATA=str(self.root), METER_URL='')
        done = subprocess.run(program, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(json.loads(self.path.with_suffix('.status.json').read_text())['sync'], 'local')
        self.assertEqual(subprocess.run(program + ['--url', self.url], env=env, capture_output=True, timeout=30).returncode, 1)

    def test_participant_is_checked_before_sending(self):
        reply = dict(deviceId=str(auth.uuid.UUID(self.dev)), deviceToken='synthetic', participantId='samir')
        answer = lambda *args: (201, json.dumps(reply).encode())
        with patch('getpass.getpass', return_value='code'), patch.object(auth, 'post', side_effect=answer), \
                patch.object(auth, 'vault') as vault:
            seen = []
            for expected, confirm in (('zhenya', None), (None, lambda *args: seen.append(args))):
                with self.assertRaises(auth.WrongParticipant):
                    auth.bind(self.db, self.url, expected, confirm)
                self.assertEqual(auth.setting(self.db, 'protected'), 'paused')
            vault.assert_not_called()
            self.assertEqual(seen, [('samir', auth.origin(self.url), self.dev[:8])])
            # Управляющие символы из ответа не попадают в консоль.
            reply['participantId'] = '\x1b[2Jsamir'
            with self.assertRaises(auth.WrongParticipant):
                auth.bind(self.db, self.url, None, lambda *args: seen.append(args))
            self.assertIsNone(seen[-1][0])
            reply['participantId'] = 'samir'
            self.assertEqual(auth.bind(self.db, self.url, 'samir'), 'samir')
            self.assertEqual(auth.setting(self.db, 'protected'), auth.origin(self.url))

    def test_heartbeat_during_long_scan(self):
        # Чтение журналов стоит, часы идут. Таймер работает на своём соединении.
        auth.remember(self.db, 'protected', auth.origin(self.url))
        now, beats, reading, release = [0], [], threading.Event(), threading.Event()

        def scan(db):
            reading.set()
            release.wait(20)
            raise KeyboardInterrupt()

        def post(url, *args):
            beats.append(now[0])
            return 200, b'{"serverTime":"2026-12-26T17:00:10Z"}'

        def drive():
            reading.wait(10)
            for t in (0, 60, 120, 1000):
                now[0] = t
                end = time.monotonic() + 4
                while t not in beats and time.monotonic() < end:
                    time.sleep(.02)
            release.set()

        net = meter.Network(self.path, None, lambda: now[0])
        driver = threading.Thread(target=drive)
        driver.start()
        with patch.object(meter, 'scan', scan), patch.object(meter, 'Network', return_value=net), \
                patch.object(auth, 'vault', return_value='test'), patch.object(auth, 'post', side_effect=post), \
                patch.object(sys, 'argv', ['meter.py', 'watch', '--db', str(self.path)]):
            started = time.monotonic()
            with self.assertRaises(KeyboardInterrupt):
                meter.main()
            driver.join()
            net.workers['heartbeat'].join(2)
        # За пропущенные минуты уходит один heartbeat, выход не ждёт таймер.
        self.assertEqual(beats, [0, 60, 120, 1000])
        self.assertLess(time.monotonic() - started, 18)
        self.assertFalse(net.timer.is_alive())


if __name__ == '__main__':
    unittest.main()
