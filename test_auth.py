import json
import os
from pathlib import Path
import tempfile
import threading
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


if __name__ == '__main__':
    unittest.main()
