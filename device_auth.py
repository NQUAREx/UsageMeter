"""Привязка установки к одному серверу. SQLite хранит только режим и адрес."""
import ctypes
import getpass
import json
import os
import pathlib
import re
import tempfile
import uuid
import warnings
from ctypes import wintypes
from urllib import error, request
from urllib.parse import urlsplit

VERSION = '0.2.0+device'
# Отвязка по решению пользователя. Значение paused остаётся за отказом сервера и незавершённой регистрацией.
LOCAL = 'local'
BASE = pathlib.Path(os.environ.get('LOCALAPPDATA', pathlib.Path.home())) / 'UsageMeter'


class AccessDenied(Exception):
    pass


class StorageUnavailable(Exception):
    pass


class WrongOrigin(Exception):
    pass


class WrongParticipant(Exception):
    pass


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def origin(url):
    if not url or any(ord(x) <= 32 or ord(x) >= 127 or x in '\\?#@' for x in url):
        raise WrongOrigin()
    u = urlsplit(url)
    if not u.hostname or u.path not in ('', '/', '/events') or '%' in u.netloc:
        raise WrongOrigin()
    if not (u.scheme == 'https' or (u.scheme == 'http' and u.hostname == '127.0.0.1')):
        raise WrongOrigin()
    host = f'[{u.hostname}]' if ':' in u.hostname else u.hostname
    port = u.port
    if port == 0:
        raise WrongOrigin()
    default = 443 if u.scheme == 'https' else 80
    return f'{u.scheme}://{host}' + (f':{port}' if port and port != default else '')


class Blob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.c_void_p)]


def dpapi(data, entropy, protect):
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    free = ctypes.WinDLL('kernel32').LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    func = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    ptr = ctypes.POINTER(Blob)
    func.argtypes = [ptr, ctypes.c_void_p, ptr, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ptr]
    func.restype = wintypes.BOOL
    source = ctypes.create_string_buffer(data)
    salt = ctypes.create_string_buffer(entropy)
    value = Blob(len(data), ctypes.addressof(source))
    extra = Blob(len(entropy), ctypes.addressof(salt))
    out = Blob()
    if not func(value, None, extra, None, None, 1, out):
        raise StorageUnavailable()
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        free(out.data)


def vault(device, site, token=None):
    path = BASE / (uuid.UUID(device).hex + '.dpapi')
    context = (device + '\n' + site).encode()
    try:
        if token is None:
            value = dpapi(path.read_bytes(), context, False).decode('ascii')
            if not value or not all(32 < ord(x) < 127 for x in value):
                raise StorageUnavailable()
            return value
        encrypted = dpapi(token.encode('ascii'), context, True)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(encrypted)
        try:
            os.replace(tmp.name, path)
        finally:
            pathlib.Path(tmp.name).unlink(missing_ok=True)
    except (OSError, AttributeError, UnicodeError) as exc:
        raise StorageUnavailable() from exc


def setting(db, key):
    row = db.execute('SELECT v FROM settings WHERE k=?', (key,)).fetchone()
    return row[0] if row else None


def remember(db, key, value):
    with db:
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, value))


def post(url, data, token=None, timeout=15):
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = request.Request(url, data, headers)
    try:
        with request.build_opener(NoRedirect()).open(req, timeout=timeout) as response:
            return response.status, response.read(8192)
    except error.HTTPError as exc:
        exc.close()
        if exc.code in (401, 403):
            raise AccessDenied() from None
        raise


def bind(db, url, expected=None, confirm=None, code=None):
    """Включает отправку только после проверки участника, которого назначил сервер."""
    if setting(db, 'protected') not in (None, 'paused', LOCAL):
        raise AlreadyBound()
    site = origin(url)
    dev = setting(db, 'device')
    if code is None:
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            code = getpass.getpass('Одноразовый код: ').strip()
    if not code:
        raise ValueError()
    # Потеря ответа регистрации не должна разрешать старую отправку.
    remember(db, 'protected', 'paused')
    body = dict(schemaVersion=1, deviceId=str(uuid.UUID(dev)), pairingCode=code, clientVersion=VERSION)
    status, raw = post(site + '/api/v1/devices/register', json.dumps(body).encode())
    result = json.loads(raw)
    if status != 201 or result['deviceId'] != body['deviceId'] or not result['deviceToken']:
        raise ValueError()
    person = result.get('participantId')
    if not isinstance(person, str) or not re.fullmatch('[a-zA-Z0-9_.-]{1,80}', person):
        person = None
    if (expected and person != expected) or (confirm and not confirm(person, site, dev[:8])):
        raise WrongParticipant()
    vault(dev, site, result['deviceToken'])
    remember(db, 'protected', site)
    return person


class AlreadyBound(Exception):
    pass


def unbind(db):
    remember(db, 'protected', LOCAL)
    (BASE / (uuid.UUID(setting(db, 'device')).hex + '.dpapi')).unlink(missing_ok=True)


def destination(db, url):
    site = setting(db, 'protected')
    if site is None:
        return url, None
    if site == LOCAL and not url:
        return None, None
    if site in ('paused', LOCAL):
        raise AccessDenied()
    if url and origin(url) != site:
        raise WrongOrigin()
    return site + '/events', vault(setting(db, 'device'), site)


def pending(db):
    return db.execute('''SELECT (SELECT count(*) FROM events WHERE sent=0)
        + (SELECT count(*) FROM variants WHERE sent=0)''').fetchone()[0]


def send(db, url, data, token, timeout=15):
    try:
        return post(url, data, token, timeout)
    except AccessDenied:
        if token:
            remember(db, 'protected', 'paused')
        raise


def heartbeat(db, url):
    endpoint, token = destination(db, url)
    if not token:
        return
    body = dict(schemaVersion=1, deviceId=str(uuid.UUID(setting(db, 'device'))),
                clientVersion=VERSION, pendingEvents=pending(db))
    status, raw = send(db, origin(endpoint) + '/api/v1/heartbeat', json.dumps(body).encode(), token)
    if status != 200 or not json.loads(raw).get('serverTime'):
        raise ValueError()
