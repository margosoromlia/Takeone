"""Журнал падений. Если Takeone закрылся сам, в ~/.takeone/logs/crash.log видно, что случилось:
- падение внутри библиотеки (Tk, PyAV, macOS/Windows) — где в этот момент был каждый поток;
- ошибка Python в любом потоке или в обработчике окна — полный текст ошибки;
- запуск, который не дошёл до обычного выхода, — запись об этом при следующем запуске.
Программа без консоли, поэтому без этого журнала такие ошибки не видно нигде."""
import datetime
import faulthandler
import json
import os
import platform
import sys
import threading
import traceback

_F = None
_MARK = None
MAX_BYTES = 1_000_000


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def write(text):
    if _F is None:
        return
    try:
        _F.write(f"{_now()}  {text}\n")
        _F.flush()
    except Exception:  # noqa
        pass


def _exc_text(et, ev, tb):
    return "".join(traceback.format_exception(et, ev, tb)).rstrip()


def start(log_dir, version):
    """Включить журнал. Вызывать первым делом при запуске."""
    global _F, _MARK
    try:
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, "crash.log")
        if os.path.exists(path) and os.path.getsize(path) > MAX_BYTES:
            os.replace(path, os.path.join(log_dir, "crash.old.log"))
        _F = open(path, "a", encoding="utf-8", buffering=1)
    except Exception:  # noqa
        _F = None
        return
    _MARK = os.path.join(log_dir, "running.json")
    try:  # прошлый запуск не дошёл до обычного выхода — закрылся сам или его сняли
        with open(_MARK, encoding="utf-8") as f:
            prev = json.load(f)
        write(f"!!! прошлый запуск ({prev.get('version')}, с {prev.get('started')}, pid {prev.get('pid')}) "
              "завершился не через выход из программы: упал, снят системой или выключили компьютер")
    except (OSError, ValueError):
        pass
    try:
        with open(_MARK, "w", encoding="utf-8") as f:
            json.dump({"version": version, "started": _now(), "pid": os.getpid()}, f)
    except OSError:
        pass
    write(f"=== запуск Takeone {version} · {platform.platform()} · Python {platform.python_version()} "
          f"· pid {os.getpid()}")
    try:  # падение внутри библиотеки: стек всех потоков Python в этот момент
        faulthandler.enable(file=_F, all_threads=True)
    except Exception:  # noqa
        pass

    def hook(et, ev, tb):
        write("ошибка (главный поток), программа закроется:\n" + _exc_text(et, ev, tb))
        sys.__excepthook__(et, ev, tb)
    sys.excepthook = hook

    def thook(args):
        if args.exc_type is SystemExit:
            return
        name = args.thread.name if args.thread else "?"
        write(f"ошибка в потоке {name}:\n" + _exc_text(args.exc_type, args.exc_value, args.exc_traceback))
    threading.excepthook = thook


def watch_tk(root):
    """Ошибки в обработчиках окон Tk: программа продолжает работать, но ошибку запишем."""
    def report(et, ev, tb):
        write("ошибка в окне (Tk):\n" + _exc_text(et, ev, tb))
        try:
            traceback.print_exception(et, ev, tb)
        except Exception:  # noqa
            pass
    root.report_callback_exception = report
    try:  # окна Toplevel наследуют обработчик от класса Tk
        import tkinter
        tkinter.Tk.report_callback_exception = lambda self, et, ev, tb: report(et, ev, tb)
    except Exception:  # noqa
        pass


def clean_exit():
    """Обычный выход: убрать отметку «программа запущена»."""
    write("=== выход")
    try:
        if _MARK:
            os.remove(_MARK)
    except OSError:
        pass
