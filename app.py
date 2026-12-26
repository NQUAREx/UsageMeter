"""UsageMeter без консоли: один раз спрашивает код, дальше собирает данные, пока открыт ChatGPT."""
import argparse
import ctypes
import filecmp
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path
from urllib import error

import device_auth as auth
import lifecycle
import meter

TITLE = 'UsageMeter'
PATH = auth.BASE / 'local.db'
TARGET = auth.BASE / 'UsageMeterApp.exe'
FIND = "$app = Get-StartApps | Where-Object { $_.AppID -like 'OpenAI.Codex_*!App' } | Select-Object -First 1; if (!$app) { exit 3 }; "
OPEN = FIND + 'Start-Process explorer.exe "shell:AppsFolder\\$($app.AppID)"'
SHORTCUT = r"""
$link = Join-Path ([Environment]::GetFolderPath('Desktop')) 'ChatGPT + UsageMeter.lnk'
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
$s.TargetPath = $env:METER_EXE
$s.WorkingDirectory = Split-Path $env:METER_EXE
$s.Save()
"""


def powershell(script, **env):
    exe = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    return subprocess.run([exe, '-NoProfile', '-NonInteractive', '-Command', "$ErrorActionPreference = 'Stop'; " + script],
                          env={**os.environ, **env}, creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30).returncode == 0


def config():
    """Адрес сервера и имена участников кладутся в EXE при сборке. В репозитории их нет."""
    try:
        path = Path(getattr(sys, '_MEIPASS', Path(__file__).parent)) / 'setup.json'
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'url': os.getenv('METER_URL')}


def explain(exc, number):
    """Текст для окна. Номер нужен там, где новый код без действий на сервере не поможет."""
    help_text = f'Перешлите тому, кто выдал код, номер этого компьютера, он уже скопирован: {number}'
    if isinstance(exc, auth.WrongParticipant):
        return 'Подключение отменено. ' + help_text
    if isinstance(exc, error.HTTPError) and exc.code == 409:
        return 'Этот компьютер уже зарегистрирован. ' + help_text
    if isinstance(exc, auth.AccessDenied) or isinstance(exc, error.HTTPError) and exc.code < 500:
        return 'Код не подошёл или устарел. Попросите новый.'
    if isinstance(exc, error.HTTPError):
        return 'Сервер сейчас не отвечает. Попробуйте позже.'
    if isinstance(exc, auth.WrongOrigin):
        return 'В этой сборке не указан сервер. Попросите другой файл.'
    if isinstance(exc, OSError):
        return 'Нет связи с сервером. Проверьте интернет и попробуйте ещё раз.'
    return f'Не получилось подключиться ({type(exc).__name__}). ' + help_text


def install(source, target=TARGET):
    """Копирует открытый файл в постоянную папку. Возвращает False, если открыта сама копия."""
    source = Path(source).resolve()
    if source == target.resolve():
        return False
    if not (target.exists() and filecmp.cmp(source, target, shallow=False)):
        target.parent.mkdir(parents=True, exist_ok=True)
        draft = target.with_suffix('.new')
        shutil.copyfile(source, draft)
        try:
            os.replace(draft, target)
        finally:
            draft.unlink(missing_ok=True)
    return True


class Window:
    def __init__(self):
        import tkinter
        from tkinter import messagebox
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
        self.box = messagebox
        self.root = tkinter.Tk()
        self.root.title(TITLE)
        self.root.withdraw()
        # Сообщения скрытого окна иначе остаются под другими программами.
        self.root.attributes('-topmost', True)

    def close(self):
        self.root.destroy()

    def say(self, text):
        self.box.showinfo(TITLE, text, parent=self.root)

    def copy(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update_idletasks()

    def confirm(self, person):
        return self.box.askyesno(TITLE, f'Подключить этот компьютер как «{person}»?', parent=self.root)

    def ask(self, connect, again=False):
        """Держит окно открытым, пока код не подойдёт. Возвращает False, если окно закрыли.

        connect возвращает текст ошибки или None. Повторное подключение можно отложить и собирать данные без отправки.
        """
        from tkinter import ttk
        self.done = False
        frame = ttk.Frame(self.root, padding=20)
        frame.pack()
        width = self.root.winfo_fpixels('11c')
        ttk.Label(frame, wraplength=width, text=('Подключение к серверу не завершено или отозвано. Введите новый код.'
                  if again else 'Введите одноразовый код. Он нужен только в первый раз.') + '\n\n'
                  'На сервер уйдут время ответов, модели, число токенов и хеши, в том числе за прошлые дни. '
                  'Тексты переписок не отправляются.').grid(columnspan=2, sticky='w')
        self.code = ttk.Entry(frame, width=44)
        self.code.grid(row=1, column=0, pady=12, sticky='we')
        ttk.Button(frame, text='Вставить', command=self.paste).grid(row=1, column=1, padx=(8, 0))
        self.status = ttk.Label(frame, wraplength=width)
        self.status.grid(row=2, columnspan=2, sticky='w')
        self.button = ttk.Button(frame, text='Подключить', command=lambda: self.submit(connect))
        self.button.grid(row=3, columnspan=2, sticky='e', pady=(8, 0))
        if again:
            ttk.Button(frame, text='Открыть без отправки', command=self.finish).grid(row=3, column=0, sticky='w', pady=(8, 0))
        self.code.bind('<Return>', lambda event: self.submit(connect))
        self.code.bind('<Control-KeyPress>', self.shortcut)
        self.root.protocol('WM_DELETE_WINDOW', self.root.quit)
        self.root.resizable(False, False)
        self.root.deiconify()
        self.code.focus_force()
        self.root.mainloop()
        self.root.withdraw()
        return self.done

    def paste(self):
        import tkinter
        try:
            text = self.root.clipboard_get().strip()
        except tkinter.TclError:
            return 'break'
        self.code.delete(0, 'end')
        self.code.insert(0, text)
        return 'break'

    def shortcut(self, event):
        # Tk узнаёт Ctrl+V по букве, поэтому в русской раскладке вставка сама не работает.
        if event.keycode == 86:
            return self.paste()

    def submit(self, connect):
        code = self.code.get().strip()
        if not code or str(self.button['state']) == 'disabled':
            return
        self.button['state'] = 'disabled'
        self.status['text'] = 'Подключаю…'
        self.root.update_idletasks()
        problem = connect(code)
        self.button['state'] = 'normal'
        self.status['text'] = problem or ''
        if not problem:
            self.finish()

    def finish(self):
        self.done = True
        self.root.quit()


def prepare(db, window, settings, source):
    """Привязка и ярлык. Возвращает False, если собирать данные пока нельзя."""
    state = auth.setting(db, 'protected')
    number = str(uuid.UUID(meter.device(db)))
    if state in (None, 'paused'):
        names = settings.get('names', {})

        def connect(code):
            try:
                auth.bind(db, settings.get('url'), None, lambda person, *rest: window.confirm(names.get(person, person or 'не сообщён')), code)
            except Exception as exc:
                text = explain(exc, number)
                if number in text:
                    window.copy(number)
                return text
        if not window.ask(connect, state == 'paused'):
            return False
    elif state != auth.LOCAL:
        try:
            auth.destination(db, settings.get('url'))
        except (auth.StorageUnavailable, auth.WrongOrigin) as exc:
            window.copy(number)
            window.say(f'Данные собираются, но не отправляются ({type(exc).__name__}). '
                       f'Перешлите тому, кто выдал код, номер этого компьютера, он уже скопирован: {number}')
    if source:
        try:
            fresh = install(source)
        except PermissionError:
            window.say('UsageMeter уже работает. Выйдите из ChatGPT через значок возле часов, подождите полминуты и откройте этот файл ещё раз.')
            return False
        if fresh:
            work = 'UsageMeter работает без окна и закрывается вместе с ChatGPT. Автозапуска нет.'
            if powershell(SHORTCUT, METER_EXE=str(TARGET)):
                window.say('Готово. На рабочем столе появился ярлык «ChatGPT + UsageMeter».\n\nОткрывайте ChatGPT этим ярлыком. ' + work)
            else:
                window.say(f'Готово, но ярлык на рабочем столе создать не удалось.\n\nОткрывайте ChatGPT этим файлом: {TARGET}\n\n' + work)
    return True


def wait_for_desktop(seconds=60):
    """Режим desktop ждёт приложение 15 секунд, холодный запуск ChatGPT бывает дольше."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if lifecycle.running():
                return
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        time.sleep(1)


def check(path):
    """Проверка сборки без окон и сети."""
    window = Window()
    window.close()
    report = dict(server=bool(config().get('url')), desktop=powershell(FIND), running=lifecycle.running())
    Path(path).write_text(json.dumps(report), encoding='utf-8')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--collect', action='store_true', help='только сбор, без настройки и открытия ChatGPT')
    ap.add_argument('--check', metavar='FILE', help='записать результат проверки сборки')
    args = ap.parse_args()
    if args.check:
        return check(args.check)
    if not args.collect:
        window = Window()
        try:
            with closing(meter.connect(PATH)) as db:
                if not prepare(db, window, config(), sys.executable if getattr(sys, 'frozen', False) else None):
                    return
            if not powershell(OPEN):
                window.say('Не нашёл приложение ChatGPT на этом компьютере.')
                return
        except Exception as exc:
            window.say(f'UsageMeter не запустился ({type(exc).__name__}).')
            return
        finally:
            window.close()
        wait_for_desktop()
    lifecycle.desktop(PATH, None, 30)


if __name__ == '__main__':
    main()
