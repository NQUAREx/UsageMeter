"""Короткий сеанс сбора для запущенного пакетного Desktop."""
from contextlib import closing, contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import time

# Командная строка проверяется на стороне WMI. В Python попадают только PID и семейство.
DETECT = r"""
$ErrorActionPreference = 'Stop'
$pkg = Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1
if (!$pkg) { exit 0 }
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$session = [Diagnostics.Process]::GetCurrentProcess().SessionId
Get-CimInstance Win32_Process -Filter "Name='ChatGPT.exe' AND SessionId=$session" |
    Where-Object { $_.CommandLine -and $_.CommandLine -notmatch '(?i)(^|\s)--type[=\s]' } |
    ForEach-Object {
        if ((Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid -ErrorAction SilentlyContinue).Sid -eq $sid) {
            "$($_.ProcessId) $($pkg.PackageFamilyName)"
        }
    }
"""


def package(pid):
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.GetPackageFamilyName.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.UINT), wintypes.LPWSTR]
    handle = api.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.UINT(256)
        family = ctypes.create_unicode_buffer(size.value)
        if api.GetPackageFamilyName(handle, size, family) == 0:
            return family.value
    finally:
        api.CloseHandle(handle)


def running():
    exe = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    output = subprocess.check_output([exe, '-NoProfile', '-NonInteractive', '-Command', DETECT],
                                     creationflags=subprocess.CREATE_NO_WINDOW,
                                     stderr=subprocess.DEVNULL, timeout=6, text=True)
    for line in output.splitlines():
        pid, family = line.split()
        if family.startswith('OpenAI.Codex_') and package(int(pid)) == family:
            return True
    return False


@contextmanager
def singleton(path):
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + '.lock').open('a+b') as handle:
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def session(sensor, read, upload, finish, interval, clock=time.monotonic, sleep=time.sleep):
    def active():
        for attempt in range(2):
            try:
                return sensor()
            except (OSError, ValueError, subprocess.SubprocessError):
                if attempt == 0:
                    sleep(1)
        return False

    start = clock()
    while not active():
        if clock() - start >= 15:
            return
        sleep(1)
    while True:
        read()
        upload()
        due = clock() + max(2, min(interval, 60))
        while True:
            sleep(2)
            if not active():
                gone = clock()
                while clock() - gone < 10:
                    sleep(1)
                    if active():
                        break
                break
            if clock() >= due:
                break
        if active():
            continue
        end = clock() + 15
        quiet = 0
        while clock() < end and quiet < 2:
            quiet = 0 if read() else quiet + 1
            if quiet < 2:
                sleep(1)
        if active():
            continue
        finish(10)
        if not active():
            return


def desktop(path, url, interval, active=running):
    import meter
    with singleton(path) as acquired:
        if not acquired:
            return
        with closing(meter.connect(path)) as db:
            network = meter.Network(path, url)
            status = {}

            def attempt(name, action, default=None):
                """Сбой одного прохода виден в статусе и не завершает сбор."""
                try:
                    result = action()
                    status.pop(name, None)
                    return result
                except Exception as exc:
                    status[name] = type(exc).__name__
                    return default

            def save():
                problem = meter.write_status(path, db, dict(status, utc=int(time.time()), **network.errors.copy()))
                if problem:
                    status['status_error'] = problem
                else:
                    status.pop('status_error', None)

            def positions():
                return db.execute('SELECT file,pos FROM offsets ORDER BY file').fetchall()

            def collect():
                before = positions()
                status['file_errors'] = meter.scan(db)
                return positions() != before

            def read():
                # Heartbeat начинается только после обнаружения приложения.
                if not network.timer:
                    network.pulse()
                # После сбоя проход не считается тихим, иначе при выходе потеряются последние строки.
                changed = attempt('error', collect, True)
                save()
                return changed

            def deliver(seconds):
                end = time.monotonic() + seconds
                previous = network.workers.get('sync')
                if previous:
                    previous.join(max(0, end - time.monotonic()))
                if time.monotonic() < end:
                    network.start('sync', lambda c, u: meter.sync(c, u, deadline=end))
                    network.workers['sync'].join(max(0, end - time.monotonic()))
                if network.workers['sync'].is_alive():
                    raise TimeoutError()

            def finish(seconds):
                attempt('finish', lambda: deliver(seconds))
                save()

            try:
                session(active, read, lambda: attempt('upload', lambda: network.tick(db)), finish, interval)
            finally:
                network.close()
