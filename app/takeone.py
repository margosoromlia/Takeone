#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Takeone — трансляция и запись экрана Android / iOS по USB с паузой.

Android: через scrcpy (Windows / macOS / Linux).
iOS:     только macOS, через нативный AVFoundation (Swift-хелпер ios_capture.swift,
         собирается автоматически при первом запуске).
"""
import datetime
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import messagebox

import crashlog
import ui_kit as ui
from ui_kit import C

APP = "Takeone"
VERSION = "1.9.0"
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
HERE = os.path.dirname(os.path.abspath(__file__))
FROZEN = getattr(sys, "frozen", False)
BUNDLE = getattr(sys, "_MEIPASS", HERE)       # в собранном приложении — папка с ресурсами
BIN = os.path.join(BUNDLE, "bin")              # встроенные scrcpy / adb / ffmpeg / uxplay / ios_capture
# «iPhone по кабелю на Windows (бета)»: помощник ios_usb (bin/ios_usb). Выключено — ничего из этого не запускается.
IOSUSB_PLATFORM = IS_WIN or bool(os.environ.get("TAKEONE_IOSUSB_HELPER"))
IOSUSB_WATCH = [False]  # следить за iPhone на кабеле (usbmux) — только когда бета включена
DATA_DIR = os.path.join(os.path.expanduser("~"), ".takeone")
LOG_DIR = os.path.join(DATA_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)


def _setup_path():
    """Сначала ищем встроенные программы, потом системные (Homebrew и т.п.).
    Приложение, запущенное из Finder, не видит PATH терминала — добавляем папки Homebrew сами."""
    dirs = [os.path.join(BIN, d) for d in ("scrcpy", "ffmpeg", "uxplay")] + [BIN]
    if not IS_WIN:
        dirs += ["/opt/homebrew/bin", "/usr/local/bin"]
    dirs = [d for d in dirs if os.path.isdir(d)]
    os.environ["PATH"] = os.pathsep.join(dirs + [os.environ.get("PATH", "")])
    # Встроенному scrcpy явно показываем его сервер и adb: внутри .app файлы могут лежать в разных папках
    sdir = os.path.join(BIN, "scrcpy")
    server = os.path.join(sdir, "scrcpy-server")
    adb = os.path.join(sdir, "adb.exe" if IS_WIN else "adb")
    if os.path.exists(server):
        os.environ.setdefault("SCRCPY_SERVER_PATH", server)
    if os.path.exists(adb):
        os.environ.setdefault("ADB", adb)


_setup_path()

NOWIN = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW: без всплывающих консолей на Windows
DEVNULL = subprocess.DEVNULL
PIPE = subprocess.PIPE


# ----------------------------------------------------------------- утилиты
def tool(name):
    """Ищет исполняемый файл в PATH (adb ещё и рядом с scrcpy)."""
    p = shutil.which(name)
    if p:
        return p
    if name == "adb":
        s = shutil.which("scrcpy")
        if s:
            cand = os.path.join(os.path.dirname(os.path.realpath(s)), "adb.exe" if IS_WIN else "adb")
            if os.path.exists(cand):
                return cand
    return None


def run(cmd, timeout=60):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, creationflags=NOWIN)


def popen(cmd, **kw):
    return subprocess.Popen(cmd, creationflags=NOWIN, **kw)


def stop_proc(p, timeout=6.0):
    """Мягко останавливает процесс (SIGINT — scrcpy корректно закрывает файл), иначе убивает."""
    if p is None or p.poll() is not None:
        return
    try:
        if IS_WIN:
            p.terminate()  # MKV переживает резкое завершение
        else:
            p.send_signal(signal.SIGINT)
        p.wait(timeout)
    except Exception:
        try:
            p.kill()
            p.wait(3)
        except Exception:
            pass


def uxplay_diagnose(uxplay, log):
    """UxPlay не нашёл плагин GStreamer — дописать в его журнал, почему плагин не загрузился
    (gst-inspect называет причину: нет библиотеки или она не та). Для разбора по журналу."""
    if not IS_WIN or "plugin" not in tail(log, 4000).lower():
        return
    root = os.path.dirname(uxplay)
    inspect = os.path.join(root, "gst-inspect-1.0.exe")
    plugin = os.path.join(root, "lib", "gstreamer-1.0", "libgstlibav.dll")
    if not (os.path.exists(inspect) and os.path.exists(plugin)):
        return
    try:
        env = uxplay_env(uxplay)
        env["GST_DEBUG"] = "GST_PLUGIN_LOADING:4"
        env["GST_REGISTRY"] = os.path.join(DATA_DIR, "gst-registry-diagnose.bin")
        r = subprocess.run([inspect, plugin], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=env, timeout=60, creationflags=NOWIN)
        out = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
        with open(log, "a", encoding="utf-8") as f:
            f.write("\n--- Takeone: проверка плагина libav (gst-inspect) ---\n")
            f.write("\n".join(out[:15] + (["…"] if len(out) > 40 else []) + out[-25:]) + "\n")
    except Exception as e:  # noqa
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write(f"\n--- Takeone: проверка плагина не удалась: {e}\n")
        except OSError:
            pass


def uxplay_failure(log, code):
    """Короткая причина, почему UxPlay закрылся сразу, — для первой строки сообщения об ошибке
    (полный хвост журнала идёт ниже, но окно ошибки показывает только первую строку)."""
    text = tail(log, 6000)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    low = text.lower()
    if code in (3221225781, -1073741515):  # 0xC0000135: Windows не нашла DLL
        return "не хватает файла библиотеки (DLL) — переустановите Takeone"
    if "plugin 'libav' not found" in low or "plugin \"libav\" not found" in low:
        return ("в приёмнике не загрузился модуль видео (libav) — пришлите журнал airplay_uxplay.log "
                "из папки .takeone\\logs")
    if "address already in use" in low or "10048" in low or "bind" in low and "fail" in low:
        return ("порт занят другой программой — закройте другие приёмники AirPlay (Vysor, LonelyScreen, "
                "AirServer) и перезапустите Takeone")
    for ln in reversed(lines):
        if any(w in ln.lower() for w in ("error", "fail", "could not", "cannot", "unable", "invalid")):
            return ln[:200]
    return (lines[-1][:200] if lines else f"код {code}, журнал пуст") + \
        f" (журнал: {os.path.basename(log)})"


def tail(path, n=1500):
    try:
        with open(path, "rb") as f:
            data = f.read()
        return data[-n:].decode("utf-8", "replace")
    except OSError:
        return ""


def fmt_time(sec):
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def default_video_dir():
    for d in ("Movies", "Videos", "Desktop"):
        p = os.path.join(os.path.expanduser("~"), d)
        if os.path.isdir(p):
            return p
    return os.path.expanduser("~")


# ----------------------------------------------------------------- Android
SCRCPY_SERVER_VERSION = "5.0.1"  # должна совпадать с версией scrcpy в скриптах сборки


def find_scrcpy_server():
    """scrcpy-server и его версия: встроенный в сборку или от установленного scrcpy (запуск из исходников)."""
    bundled = os.path.join(BIN, "scrcpy", "scrcpy-server")
    if os.path.exists(bundled):
        return bundled, SCRCPY_SERVER_VERSION
    s = shutil.which("scrcpy")
    if not s:
        return None, None
    m = re.search(r"scrcpy\s+v?(\d+\.\d+(?:\.\d+)?)", run([s, "--version"]).stdout)
    ver = m.group(1) if m else None
    real = os.path.dirname(os.path.realpath(s))
    for c in (os.environ.get("SCRCPY_SERVER_PATH"), os.path.join(real, "scrcpy-server"),
              os.path.join(real, "..", "share", "scrcpy", "scrcpy-server"),
              "/usr/local/share/scrcpy/scrcpy-server", "/usr/share/scrcpy/scrcpy-server"):
        if c and os.path.exists(c):
            return os.path.abspath(c), ver
    return None, ver


# доля свободной высоты экрана (без строки меню и Dock): «Большой» — во всю высоту
WIN_SIZES = {"Маленький": 0.68, "Средний": 0.84, "Большой": 1.0}
SETTINGS = os.path.join(DATA_DIR, "settings.json")


def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(cfg):
    try:
        with open(SETTINGS, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


def default_shots_dir():
    return os.path.join(os.path.expanduser("~"), "Pictures", APP)


def list_android():
    """[(serial, название, подпись, готов ли)]"""
    adb = tool("adb")
    if not adb:
        raise RuntimeError("adb не найден. Установите scrcpy (в нём есть adb) или Android platform-tools.")
    out = run([adb, "devices", "-l"], timeout=20).stdout
    devs = []
    lines = out.splitlines()
    start = next((i + 1 for i, ln in enumerate(lines) if ln.startswith("List of devices")), 0)
    for line in lines[start:]:
        parts = line.split()
        if len(parts) < 2 or line.startswith("*"):
            continue
        serial, state = parts[0], parts[1]
        model = next((x.split(":", 1)[1] for x in parts if x.startswith("model:")), "")
        title = model.replace("_", " ") or serial
        wifi = ":" in serial or serial.startswith("adb-")
        if state == "device":
            rel = market = ""
            try:
                props = run([adb, "-s", serial, "shell",
                             "getprop ro.build.version.release; getprop ro.product.marketname; "
                             "getprop ro.config.marketing_name"], timeout=6).stdout.splitlines()
                props = [p.strip() for p in props] + ["", "", ""]
                rel, market = props[0], props[1] or props[2]
            except Exception:  # noqa — подпись не главное
                pass
            if market and len(market) <= 40:
                title = market
            sub = (f"Android {rel}" if rel else "Android") + (" · Wi-Fi" if wifi else " · USB")
            devs.append((serial, title, sub, True))
        else:
            if "no permissions" in line or state == "no":
                sub = "Нет доступа к USB-устройству (проверьте права udev)"
            else:
                sub = {"unauthorized": "Разрешите отладку по USB на телефоне",
                       "offline": "Телефон не отвечает — переподключите кабель",
                       "authorizing": "Подтвердите доступ на телефоне"}.get(state, f"Недоступен: {state}")
            devs.append((serial, title, sub, False))
    return devs


# ----------------------------------------------------------------- iOS (macOS)
SWIFT_SRC = os.path.join(HERE, "ios_capture.swift")
# Имя файла хелпера macOS показывает в Dock, поэтому оно человеческое (раньше было ios_capture → «exec»)
HELPER_NAME = "Takeone iPhone"
BUNDLED_HELPER = next((p for p in (os.path.join(BIN, HELPER_NAME), os.path.join(BIN, "ios_capture"))
                       if os.path.exists(p)), os.path.join(BIN, HELPER_NAME))
HELPER = BUNDLED_HELPER if os.path.exists(BUNDLED_HELPER) else os.path.join(DATA_DIR, HELPER_NAME)
ICON_DIR = os.path.join(DATA_DIR, "icons")


def badge_icon(kind):
    """PNG-иконка Takeone со значком «кабель»/«Wi-Fi» для окон iPhone в Dock (или None)."""
    try:
        import app_icon
        return app_icon.ensure_png(ICON_DIR, kind)
    except Exception:  # noqa — без иконки тоже работает
        return None


class CameraDenied(RuntimeError):
    """macOS не даёт доступ к «камере» — так система называет экран iPhone по кабелю."""

    TEXT = {
        "denied": "macOS запретила Takeone доступ к камере (так macOS называет iPhone по кабелю). "
                  "Обычно это разрешение осталось от прошлой версии Takeone: после обновления macOS "
                  "считает его чужим и молча отказывает.",
        "refused": "В вопросе macOS про доступ к камере выбрали «Не разрешать».",
        "restricted": "Доступ к камере запрещён настройками этого Mac — так бывает на рабочих компьютерах, "
                      "которыми управляет IT-отдел. Разрешить его может только администратор.",
    }

    def __init__(self, status):
        self.status = status
        super().__init__(self.TEXT.get(status, self.TEXT["denied"]))


def mac_bundle_id():
    """Идентификатор собранного приложения (для сброса разрешений) или None при запуске из исходников."""
    if not (IS_MAC and getattr(sys, "frozen", False)):
        return None
    try:
        from Foundation import NSBundle
        b = NSBundle.mainBundle().bundleIdentifier()
        return str(b) if b else "app.takeone"
    except Exception:  # noqa
        return "app.takeone"


def reset_camera_access():
    bid = mac_bundle_id()
    if not bid:
        return False
    ok = True
    for svc in ("Camera", "Microphone"):
        try:
            ok = run(["tccutil", "reset", svc, bid], timeout=20).returncode == 0 and ok
        except (OSError, subprocess.SubprocessError):
            ok = False
    return ok


def ensure_ios_helper():
    if not IS_MAC:
        raise RuntimeError("Запись экрана iPhone/iPad по USB возможна только на macOS.")
    if HELPER == BUNDLED_HELPER:
        return HELPER  # собранное приложение: хелпер уже скомпилирован
    if not os.path.exists(SWIFT_SRC):
        raise RuntimeError(f"Не найден файл {SWIFT_SRC} — положите его рядом с takeone.py.")
    if os.path.exists(HELPER) and os.path.getmtime(HELPER) >= os.path.getmtime(SWIFT_SRC):
        return HELPER
    swiftc = tool("swiftc")
    cmd = [swiftc] if swiftc else ["xcrun", "swiftc"]
    import platform
    r = run([*cmd, "-O", "-target", f"{platform.machine()}-apple-macos11.0", SWIFT_SRC, "-o", HELPER], timeout=600)
    if r.returncode:
        raise RuntimeError("Не удалось собрать iOS-хелпер (нужны Xcode Command Line Tools: "
                           "xcode-select --install).\n\n" + r.stderr[-1500:])
    return HELPER


class DockIcon:
    """macOS: своя иконка в Dock у каждого окна Android (как у окна iPhone). Окна Android — часть Takeone,
    а у программы одна иконка, поэтому иконку показывает хелпер iPhone в режиме --dock (без окна).
    Имя иконки в Dock — имя файла, поэтому хелпер копируется под именем окна («SM-A546E — Takeone»).
    events — очередь, в которую кладём ("show"|"close", ключ); главное окно разбирает её в tick()."""

    def __init__(self, title, key, events):
        self.p, self.key, self.events = None, key, events
        try:
            helper = ensure_ios_helper()
            safe = re.sub(r'[\\/:*?"<>|]+', "_", title).strip() or "Android — Takeone"
            folder = os.path.join(DATA_DIR, "dock")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, safe[:60])
            if not os.path.exists(path) or os.path.getmtime(path) < os.path.getmtime(helper):
                shutil.copy2(helper, path)
            env = os.environ.copy()
            icon = badge_icon("android")
            if icon:
                env["TAKEONE_ICON"] = icon
            self.p = subprocess.Popen([path, "--dock"], stdin=PIPE, stdout=PIPE, stderr=subprocess.DEVNULL,
                                      text=True, bufsize=1, env=env)
            threading.Thread(target=self._reader, daemon=True).start()
        except Exception:  # noqa — без своей иконки окно Android всё равно работает
            self.p = None

    def _reader(self):
        p = self.p
        for line in p.stdout:
            word = line.strip()
            if word == "show":
                self.events.put(("show", self.key))
            elif word == "close_request":
                self.events.put(("close", self.key))

    def close(self):
        p, self.p = self.p, None
        if p is None:
            return
        try:
            p.stdin.write("quit\n")
            p.stdin.flush()
        except (OSError, ValueError):
            pass

        def wait():
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()
        threading.Thread(target=wait, daemon=True).start()


def list_ios():
    helper = ensure_ios_helper()
    r = run([helper, "--list"], timeout=30)
    devs = []
    for line in r.stdout.splitlines():
        if "\t" in line:
            uid, name = line.split("\t", 1)
            devs.append((uid, name))
    return devs


class IOSEngine:
    """Хелпер показывает окно трансляции и пишет файл .mov через AVCaptureMovieFileOutput,
    у которого есть нативные pause/resume — получается один цельный файл."""

    def __init__(self, uid):
        self.uid = uid
        self.p = None
        self.q = queue.Queue()
        self.tmpdir = self.file = None
        self.close_requested = False  # нажали красную кнопку окна трансляции
        self.ui_events = []           # кнопки записи в окне хелпера: "record" | "pause" | "stop"
        self.no_frames = False
        self._state_sent = self._mode_sent = None
        self.win_frac, self.win_index = 0.84, 0  # размер окна (доля высоты экрана) и какое оно по счёту
        self.video_size = None                    # размер экрана iPhone/iPad (присылает хелпер)
        self.lost, self.lost_since = False, None  # кабель вынули (хелпер ждёт, когда устройство вернётся)
        self._wlock = threading.Lock()
        safe = re.sub(r"[^A-Za-z0-9]", "", uid)[-12:] or "dev"
        self.log = os.path.join(LOG_DIR, f"ios_helper_{safe}.log")  # у каждого iPhone/iPad свой лог

    def connect(self):
        helper = ensure_ios_helper()
        self._logf = open(self.log, "wb")
        env = os.environ.copy()
        icon = badge_icon("usb")
        if icon:
            env["TAKEONE_ICON"] = icon
        env["TAKEONE_WIN_FRAC"] = f"{self.win_frac:.2f}"
        env["TAKEONE_WIN_INDEX"] = str(self.win_index)
        self.p = subprocess.Popen([helper, "--device", self.uid], stdin=PIPE, stdout=PIPE,
                                  stderr=self._logf, text=True, bufsize=1, env=env)
        threading.Thread(target=self._reader, daemon=True).start()
        self._expect("ready", 40)

    def _reader(self):
        for line in self.p.stdout:
            line = line.strip()
            if line == "close_request":
                self.close_requested = True
                continue
            if line.startswith("ui "):  # нажали кнопку записи (или переключатель «Все ×N») в окне iPhone
                if line[3:] == "together":
                    self._mode_sent = None  # переключатель уже щёлкнул сам — прислать ему настоящее положение
                self.ui_events.append(line[3:])
                continue
            if line in ("noframes", "frames"):  # картинки с iPhone нет / снова есть
                self.no_frames = line == "noframes"
                continue
            if line in ("lost", "back"):  # вынули кабель / вставили снова
                self.lost = line == "lost"
                self.lost_since = time.monotonic() if self.lost else None
                continue
            if line.startswith("size "):  # размер экрана устройства (для «Разложить окна»)
                try:
                    w, h = (int(v) for v in line.split()[1:3])
                    self.video_size = (w, h) if w > 0 and h > 0 else self.video_size
                except ValueError:
                    pass
                continue
            self.q.put(line)
        self.q.put("__eof__")

    def _expect(self, word, timeout):
        end = time.time() + timeout
        while True:
            left = end - time.time()
            if left <= 0:
                raise RuntimeError(f"iOS-хелпер не ответил ({word}).\n\n" + tail(self.log))
            try:
                line = self.q.get(timeout=left)
            except queue.Empty:
                continue
            if line == "__eof__":
                raise RuntimeError("iOS-хелпер завершился.\n\n" + tail(self.log))
            if line.startswith("error"):
                msg = line[5:].strip() or "Неизвестная ошибка iOS-хелпера"
                if msg.startswith("camera_denied"):
                    raise CameraDenied(msg.split()[-1])
                raise RuntimeError(msg)
            if line.startswith(word):
                return line

    def _write(self, cmd):
        with self._wlock:
            self.p.stdin.write(cmd + "\n")
            self.p.stdin.flush()

    def _send(self, cmd, expect, timeout=20):
        self._write(cmd)
        return self._expect(expect, timeout)

    def send_state(self, kind, enabled, title):
        """Как показать кнопки записи в окне хелпера (шлётся, только когда поменялось)."""
        st = f"state {kind} {1 if enabled else 0} {title}"
        if st == self._state_sent:
            return
        try:
            if self.p is not None and self.p.poll() is None:
                self._write(st)
                self._state_sent = st
        except (OSError, ValueError):
            pass

    def send_mode(self, n, together, can):
        """Переключатель «Все ×N» в окне хелпера: сколько открыто, вместе ли, можно ли переключить."""
        st = f"mode {n} {1 if together else 0} {1 if can else 0}"
        if st == self._mode_sent:
            return
        try:
            if self.p is not None and self.p.poll() is None:
                self._write(st)
                self._mode_sent = st
        except (OSError, ValueError):
            pass

    def place(self, x, y, w, h):
        """Поставить окно хелпера: рамка окна в координатах Tk (от левого верхнего угла главного экрана)."""
        try:
            if self.p is not None and self.p.poll() is None:
                self._write(f"place {int(x)} {int(y)} {int(w)} {int(h)}")
        except (OSError, ValueError):
            pass

    def pop_ui(self):
        ev, self.ui_events = self.ui_events, []
        return ev

    def show(self):
        """Вернуть окно хелпера на экран (развернуть из Dock)."""
        try:
            if self.p is not None and self.p.poll() is None:
                self._write("show")
        except (OSError, ValueError):
            pass

    def start(self):
        self.tmpdir = tempfile.mkdtemp(prefix="takeone_")
        self.file = os.path.join(self.tmpdir, "record.mov")
        self._send(f"start {self.file}", "started")

    def pause(self):
        self._send("pause", "paused")

    def resume(self):
        self._send("resume", "resumed")

    def stop(self):
        self._send("stop", "stopped", 120)

    def save(self, dest):
        if not self.file or not os.path.exists(self.file):
            raise RuntimeError("Файл записи не найден.")
        ext = os.path.splitext(dest)[1].lower()
        ff = tool("ffmpeg")
        if ext == ".mov" or not ff:
            dest = os.path.splitext(dest)[0] + ".mov"
            shutil.move(self.file, dest)
        else:
            r = run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", self.file,
                     "-map", "0", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                     "-movflags", "+faststart", dest], timeout=3600)
            if r.returncode:
                raise RuntimeError("ffmpeg: " + r.stderr[-1500:] + f"\n\nИсходник: {self.file}")
        self.cleanup()
        return dest

    def cleanup(self):
        if self.tmpdir:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            self.tmpdir = None

    def disconnect(self):
        if self.p and self.p.poll() is None:
            try:
                self.p.stdin.write("quit\n")
                self.p.stdin.flush()
                self.p.wait(3)
            except Exception:
                self.p.kill()
        self.p = None

    def alive(self):
        return self.p is not None and self.p.poll() is None

    rec_alive = alive


# ----------------------------------------------------------------- iOS по AirPlay (Windows / macOS / Linux)
MSYS_BINS = [r"C:\msys64\ucrt64\bin", r"C:\msys64\mingw64\bin"]


UXPLAY_DIR = os.path.join(BIN, "uxplay")      # встроенный UxPlay (Windows) со своим GStreamer


def find_uxplay():
    exe = "uxplay.exe" if IS_WIN else "uxplay"
    bundled = os.path.join(UXPLAY_DIR, exe)
    if os.path.exists(bundled):
        return bundled
    p = tool("uxplay")
    if p:
        return p
    cands = [os.path.join(d, exe) for d in MSYS_BINS] if IS_WIN else []
    return next((c for c in cands if os.path.exists(c)), None)


def usb_signature(adb):
    """Что сейчас подключено кабелем: телефоны Android (serial + состояние) и число iPhone/iPad.
    Дёшево — можно спрашивать раз в пару секунд."""
    sig = []
    if adb:
        try:
            r = run([adb, "devices"], timeout=8)
            started = False
            for line in r.stdout.splitlines():
                if line.startswith("List of devices"):
                    started = True
                elif started and "\t" in line:
                    sig.append(tuple(line.split("\t")[:2]))
        except (OSError, subprocess.SubprocessError):
            pass
    if IS_MAC:
        try:
            r = run(["ioreg", "-p", "IOUSB", "-w0"], timeout=8)
            sig.append(("ios", len(re.findall(r"\biP(?:hone|ad)\b", r.stdout))))
        except (OSError, subprocess.SubprocessError):
            pass
    if IOSUSB_WATCH[0]:
        try:
            import iosusb
            sig.append(("iosusb", ",".join(sorted(iosusb.usbmux_udids() or []))))
        except Exception:  # noqa
            pass
    return tuple(sorted(sig))


def cleanup_old_uxplay():
    """Один раз за запуск: убрать то, что могло остаться от прошлых запусков.
    • приёмники uxplay, которые Takeone не закрыл (вылетел или был закрыт принудительно): они держат
      имя «Takeone» и порты, и iPhone видит «мёртвый» приёмник или не видит новый;
    • копию uxplay в «Takeone Wi-Fi.app» из 1.6.4 — macOS не пускала её в локальную сеть."""
    global _UX_CLEANED
    if _UX_CLEANED:
        return
    _UX_CLEANED = True
    if not IS_WIN:
        try:
            run(["pkill", "-f", "takeone_airplay_"], timeout=10)  # наши приёмники: -mp4 …/takeone_airplay_…
            time.sleep(0.5)
        except (OSError, subprocess.SubprocessError):
            pass
    import shutil
    shutil.rmtree(os.path.join(DATA_DIR, "Takeone Wi-Fi.app"), ignore_errors=True)


_UX_CLEANED = False


def uxplay_env(uxplay):
    """UxPlay нужны его DLL и плагины GStreamer. Для встроенной копии явно указываем,
    где лежат плагины, чтобы не подхватить чужой GStreamer из системы."""
    env = os.environ.copy()
    root = os.path.dirname(uxplay)
    if IS_WIN:
        extra = [root] + [d for d in MSYS_BINS if os.path.isdir(d)]
        env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    if os.path.normcase(root) == os.path.normcase(UXPLAY_DIR):
        plugins = os.path.join(root, "lib", "gstreamer-1.0")
        scanner = os.path.join(root, "libexec", "gstreamer-1.0",
                               "gst-plugin-scanner.exe" if IS_WIN else "gst-plugin-scanner")
        env["GST_PLUGIN_SYSTEM_PATH"] = plugins
        env["GST_PLUGIN_PATH"] = plugins
        if os.path.exists(scanner):
            env["GST_PLUGIN_SCANNER"] = scanner
        env["GST_REGISTRY"] = os.path.join(DATA_DIR, f"gst-registry-{VERSION}.bin")
        if IS_WIN:
            # Плагины GStreamer — искать в самом uxplay.exe, а не отдельной программой-сканером из подпапки:
            # Windows ищет библиотеки сначала рядом с программой, потом в System32. Сканер лежит не рядом
            # с библиотеками UxPlay, и если в System32 есть чужая библиотека с тем же именем (zlib, OpenSSL…),
            # плагин libav не загружается — «Required gstreamer plugin 'libav' not found».
            env["GST_REGISTRY_FORK"] = "no"
    return env


def check_airplay_tools():
    if not find_uxplay():
        raise RuntimeError("Не найден UxPlay — AirPlay-приёмник. На macOS установите его командой "
                           "«brew install uxplay» (или пользуйтесь режимом «iPhone (USB)»), "
                           "затем нажмите «Обновить».")
    if not tool("ffmpeg"):
        raise RuntimeError("Для режима AirPlay нужен ffmpeg. Установите его (см. README).")


def list_airplay(name):
    check_airplay_tools()
    return [("airplay", f"AirPlay-приёмник «{name}» — на iPhone: Пункт управления → Повтор экрана")]


def probe_size(path):
    """Размер кадра из вывода «ffmpeg -i» (ffprobe не нужен)."""
    r = run([tool("ffmpeg"), "-hide_banner", "-i", path])
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", r.stderr)
    if not m:
        return 1080, 1920
    w, h = int(m.group(1)), int(m.group(2))
    return w - w % 2, h - h % 2


class AirPlayEngine:
    """UxPlay принимает «Повтор экрана» с iPhone, показывает его в окне и пишет весь сеанс
    во фрагментированный MP4 (читается прямо во время записи и не ломается при обрыве).
    Кнопки «Запись/Пауза/Стоп» отмечают интервалы времени; при сохранении ffmpeg
    вырезает ровно эти куски и склеивает их в один файл."""

    FPS = 30

    def __init__(self, name, port=None, slot=1, in_window=True):
        self.name = (name or "Takeone").strip()
        self.port = port      # для 2-го и 3-го приёмника — свои порты, чтобы не мешать первому
        self.slot = slot
        self.in_window = in_window  # картинку показывает окно Takeone (UxPlay пересылает видео по RTP)
        self.rtp = None             # приёмник картинки (airplay_rtp.RtpH264Receiver)
        self.p = None
        self.tmpdir = None
        self.files = {}          # путь -> момент (time.time()), соответствующий t=0 файла
        self.intervals = []      # [(начало, конец)] в time.time()
        self.rec_from = None
        self.log = os.path.join(LOG_DIR, "airplay_uxplay.log" if slot == 1 else f"airplay_uxplay_{slot}.log")
        self._mon_stop = threading.Event()
        self.close_requested = False

    def connect(self):
        check_airplay_tools()
        ux = find_uxplay()
        self.tmpdir = tempfile.mkdtemp(prefix="takeone_airplay_", dir=uxplay_tmp_root())
        args = ["-n", self.name, "-nh", "-mp4", uxplay_path(os.path.join(self.tmpdir, "session"))]
        if self.port:
            args += ["-p", str(self.port)]
        cleanup_old_uxplay()
        if self.in_window:  # своего окна у UxPlay нет: видео пересылается в окно Takeone
            import airplay_rtp
            port = airplay_rtp.free_udp_port(5600 + 20 * self.slot)
            self.rtp = airplay_rtp.RtpH264Receiver(port)
            args += ["-vrtp", f"config-interval=1 ! udpsink host=127.0.0.1 port={port}"]
        self._logf = open(self.log, "wb")
        self.p = popen([ux, *args], stdout=self._logf, stderr=subprocess.STDOUT, env=uxplay_env(ux))
        time.sleep(2.5)
        if self.p.poll() is not None:
            self._logf.flush()
            uxplay_diagnose(ux, self.log)
            raise RuntimeError(f"AirPlay-приёмник не запустился: {uxplay_failure(self.log, self.p.returncode)}"
                               "\n\n" + tail(self.log) +
                               "\n\nНа macOS отключите «Приёмник AirPlay» в Настройки → Основные → "
                               "AirDrop и Handoff, если он занимает порты.")
        threading.Thread(target=self._monitor, daemon=True).start()

    def _monitor(self):
        """Засекаем момент, когда в новом файле сеанса появились первые данные = t=0 файла."""
        while not self._mon_stop.is_set():
            try:
                for fn in os.listdir(self.tmpdir):
                    path = os.path.join(self.tmpdir, fn)
                    if fn.endswith(".mp4") and path not in self.files and os.path.getsize(path) > 0:
                        self.files[path] = time.time() - 0.05
            except OSError:
                pass
            time.sleep(0.05)

    def client_name(self):
        """Имя подключившегося iPhone из лога приёмника (если UxPlay его пишет)."""
        try:
            text = tail(self.log, 20000)
        except Exception:  # noqa
            return None
        found = None
        for rx in (r"connection request from (.+?) \(", r"[Cc]lient (?:device )?name\s*[=:]\s*\"?([^\"\n]+)",
                   r"DeviceName\W+([^\"\n<]+)"):
            for m in re.finditer(rx, text):
                found = m.group(1).strip()
        return found[:40] if found else None

    def client_connected(self):
        """iPhone сейчас транслирует: последний файл сеанса с видео недавно пополнялся.
        Если экран iPhone долго не меняется, данных приходит мало — поэтому запас в 30 с."""
        now = time.time()
        for f in self.files:
            if ".H26" in os.path.basename(f):
                try:
                    if now - os.path.getmtime(f) < 30:
                        return True
                except OSError:
                    pass
        rtp = self.rtp  # картинка в окне идёт, а файла записи нет — записать в журнал, почему
        if rtp is not None and time.monotonic() - rtp.last_frame < 3 and not getattr(self, "_no_file_noted", False):
            first = getattr(self, "_rtp_seen", None)
            if first is None:
                self._rtp_seen = time.monotonic()
            elif time.monotonic() - first > 10:
                self._no_file_noted = True
                try:
                    lines = [ln for ln in tail(self.log, 20000).splitlines()
                             if "ecording" in ln or "Mux" in ln or "rror" in ln][-5:]
                except Exception:  # noqa
                    lines = []
                crashlog.write(f"iPhone по Wi-Fi: картинка есть, а файла записи нет в {self.tmpdir} — "
                               "запись не пишется. UxPlay: " + " | ".join(lines))
        return False

    def start(self):
        self.intervals = []
        self.rec_from = time.time()

    def pause(self):
        if self.rec_from is not None:
            self.intervals.append((self.rec_from, time.time()))
            self.rec_from = None

    def resume(self):
        self.rec_from = time.time()

    def stop(self):
        self.pause()
        time.sleep(2.5)  # UxPlay сбрасывает фрагменты раз в 2 с — ждём последний

    def _pieces(self, fill=False, intervals=None):
        """Куски видео внутри интервалов записи: (файл, начало, конец, есть звук, сколько держать последний кадр).
        fill=True (общая запись): там, где iPhone не транслировал (заблокировали, остановили «Повтор экрана»),
        держится его последний кадр — как у остальных устройств; чёрное — только пока он ещё ни разу
        не показал экран (подключился позже). Так видео идёт в такт с остальными экранами."""
        pieces = []

        def gap(d):
            if d < 0.05:
                return
            if pieces and pieces[-1][0]:
                pieces[-1][4] += d          # сразу после картинки — держим её последний кадр
            elif pieces:
                pieces[-1][2] += d          # продолжаем чёрную вставку
            else:
                pieces.append([None, 0.0, d, False, 0.0])

        for a, b in (intervals if intervals is not None else self.intervals):
            cur = a
            for f, t0 in sorted(self.files.items(), key=lambda x: x[1]):
                if ".H26" not in os.path.basename(f):
                    continue  # аудио-only сеанс (музыка без повтора экрана)
                try:
                    t_end = os.path.getmtime(f)
                except OSError:
                    continue
                s, e = max(a, t0, cur), min(b, t_end)
                if e - s >= 0.3:
                    if fill:
                        gap(s - cur)
                    pieces.append([f, s - t0, e - t0, ".AAC." in os.path.basename(f), 0.0])
                    cur = e
            if fill:
                gap(b - cur)
        if not any(p[0] for p in pieces):
            return []
        return [tuple(p) for p in pieces]

    def save(self, dest, fill=False, intervals=None):
        pieces = self._pieces(fill, intervals)
        if not pieces:
            raise RuntimeError("пока шла запись, iPhone не транслировал экран. Включите на iPhone «Повтор экрана» "
                               f"→ «{self.name}» до нажатия «Запись».")
        W, H = probe_size(next(p[0] for p in pieces if p[0]))
        # Каждый файл декодируется один раз целиком (перемотка во фрагментированном MP4 неточная),
        # затем split раздаёт кадры на его куски. Куски идут по времени, поэтому буферизации нет.
        cmd = [tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error"]
        order = []
        for p in pieces:
            if p[0] and p[0] not in order:
                order.append(p[0])
        for f in order:
            cmd += ["-reinit_filter", "0", "-i", f]
        filters, labels = [], []
        for fi, f in enumerate(order):
            mine = [(i, p) for i, p in enumerate(pieces) if p[0] == f]
            n, has_audio = len(mine), mine[0][1][3]
            filters.append(f"[{fi}:v]fps={self.FPS},scale={W}:{H}:force_original_aspect_ratio=decrease,"
                           f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,"
                           f"split={n}" + "".join(f"[sv{i}]" for i, _ in mine))
            if has_audio:
                filters.append(f"[{fi}:a]aresample=async=1,aformat=sample_rates=44100:channel_layouts=stereo,"
                               f"asplit={n}" + "".join(f"[sa{i}]" for i, _ in mine))
            for i, (_, a, b, _, hold) in mine:
                d = b - a + hold  # hold — сколько ещё держать последний кадр (iPhone не транслировал)
                filters.append(f"[sv{i}]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS,"
                               f"tpad=stop_mode=clone:stop_duration={d:.3f},trim=end={d:.3f},"
                               f"setpts=PTS-STARTPTS[v{i}]")
                src = (f"[sa{i}]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS," if has_audio
                       else "anullsrc=r=44100:cl=stereo,")
                filters.append(src + f"apad,atrim=end={d:.3f},asetpts=PTS-STARTPTS[a{i}]")
        for i, (f, _, d, _, _) in enumerate(pieces):
            if f is None:  # iPhone ещё ни разу не показал экран — чёрный кадр
                filters.append(f"color=c=black:s={W}x{H}:r={self.FPS}:d={d:.3f},format=yuv420p,setsar=1[v{i}]")
                filters.append(f"anullsrc=r=44100:cl=stereo,atrim=end={d:.3f},asetpts=PTS-STARTPTS[a{i}]")
        labels = "".join(f"[v{i}][a{i}]" for i in range(len(pieces)))
        filters.append(labels + f"concat=n={len(pieces)}:v=1:a=1[v][a]")
        cmd += ["-filter_complex", ";".join(filters), "-map", "[v]", "-map", "[a]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "160k"]
        if os.path.splitext(dest)[1].lower() in (".mp4", ".mov"):
            cmd += ["-movflags", "+faststart"]
        cmd.append(dest)
        r = run(cmd, timeout=6 * 3600)
        if r.returncode:
            raise RuntimeError("ffmpeg не смог собрать файл:\n" + r.stderr[-1500:])
        self.intervals = []
        return dest

    def cleanup(self):
        self.intervals = []
        self.rec_from = None

    def disconnect(self):
        self._mon_stop.set()
        stop_proc(self.p)
        self.p = None
        if self.rtp is not None:
            self.rtp.close()
            self.rtp = None
        try:
            self._logf.close()
        except Exception:
            pass
        if self.tmpdir:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            self.tmpdir = None

    def alive(self):
        return self.p is not None and self.p.poll() is None

    rec_alive = alive


# ----------------------------------------------------------------- iPhone / iPad в общем списке
AP_MAX = 3            # сколько приёмников «iPhone по Wi-Fi» можно открыть сразу
AP_PORTS = {2: 7200, 3: 7300}


def _uxplay_safe(path):
    return path.isascii() and " " not in path


def uxplay_path(path):
    """Путь файла записи для UxPlay. UxPlay вставляет его в строку конвейера GStreamer без кавычек:
    там «\\» — знак экранирования (C:\\Users\\… превращался в «C:Users…», и запись уходила неизвестно
    куда — картинка была, а видео не сохранялось), пробел обрывает путь, а русские буквы на Windows
    доходят в другой кодировке. Поэтому на Windows — прямые слэши и, если нужно, короткое имя (8.3)."""
    if not IS_WIN:
        return path
    p = path
    if not _uxplay_safe(p):
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(1024)
            if ctypes.windll.kernel32.GetShortPathNameW(p, buf, 1024):
                p = buf.value
        except Exception:  # noqa
            pass
    return p.replace("\\", "/")


def uxplay_tmp_root():
    """Где UxPlay пишет запись. Обычно — временная папка; на Windows, если её путь с пробелами или
    русскими буквами и короткого имени нет, — C:\\ProgramData\\Takeone\\tmp."""
    if not IS_WIN:
        return None
    base = tempfile.gettempdir()
    if _uxplay_safe(uxplay_path(base)):
        return None
    alt = os.path.join(os.environ.get("ProgramData") or "C:\\ProgramData", "Takeone", "tmp")
    try:
        os.makedirs(alt, exist_ok=True)
        return alt
    except OSError:
        return None


def ap_receiver_name(base, slot):
    base = (base or APP).strip() or APP
    return base if slot == 1 else f"{base} {slot}"


def ext_save(eng, dest, limit):
    """Сохранить запись iPhone/iPad в dest; если больше лимита — сжать."""
    path = eng.save(dest)
    ff = tool("ffmpeg")
    if limit and ff and os.path.getsize(path) > limit * 1_000_000:
        import android_view
        tmpdir = tempfile.mkdtemp(prefix="takeone_fit_")
        src = os.path.join(tmpdir, "orig" + os.path.splitext(path)[1])
        shutil.move(path, src)
        try:
            android_view.fit_file(ff, src, path, limit, None, tmpdir)
        finally:
            if os.path.exists(path):
                shutil.rmtree(tmpdir, ignore_errors=True)
    return path


class ExtDevice:
    """iPhone или iPad: по кабелю (Mac, окно показывает хелпер) или по Wi-Fi (окно AirPlay-приёмника).
    Запись управляется из главного окна: сама по себе (свой файл со звуком) или в общей записи
    (через RecordGroup.extras — тогда видео встаёт рядом с остальными экранами)."""

    def __init__(self, app, dev):
        self.app, self.id, self.kind = app, dev["id"], dev["kind"]
        self.base_title = dev["title"]
        if self.kind == "ios":
            self.engine = IOSEngine(dev["uid"])
        elif self.kind == "iosusb":
            import iosusb
            self.engine = iosusb.IOSUSBEngine(dev["uid"], dev["title"], iosusb.helper_cmd(BIN), LOG_DIR,
                                              tool("ffmpeg"))
        else:
            slot = dev["slot"]
            self.engine = AirPlayEngine(ap_receiver_name(app.ap_name.get(), slot), AP_PORTS.get(slot), slot,
                                        in_window=bool(app.ap_window.get()))
        self.state = "idle"      # idle | recording | paused | saving (когда пишет сам по себе)
        self.elapsed, self.since = 0.0, None
        self.ext_error = None
        self.jobs = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()

    # команды хелперу/приёмнику идут по очереди в отдельном потоке — окно не подвисает
    def _worker(self):
        while True:
            fn = self.jobs.get()
            try:
                if fn is None:
                    return
                fn()
            except Exception as e:  # noqa
                self.ext_error = str(e)
            finally:
                self.jobs.task_done()

    def _do(self, fn):
        self.jobs.put(fn)

    def _wait(self):
        self.jobs.join()

    # --- состояние
    def connect(self):
        self.engine.connect()

    def alive(self):
        return self.engine.alive()

    def present(self):
        """Устройство на месте: у iPhone по кабелю — кабель не вынут (или уже вставлен снова)."""
        return self.alive() and not (self.kind in ("ios", "iosusb") and getattr(self.engine, "lost", False))

    def ready(self):
        return self.present() and (self.kind == "ios" or self.engine.client_connected())

    def joinable(self):
        """Брать ли в общую запись. Приёмник Wi-Fi берём, даже если iPhone ещё не включил «Повтор экрана»
        или картинка давно не менялась: где видео не было — будет чёрный кадр, а если не было вовсе —
        после сохранения появится предупреждение. iPhone, у которого вынули кабель, — нет."""
        return self.present()

    @property
    def label(self):
        if self.kind == "airplay":
            return self.engine.client_name() or f"iPhone «{self.engine.name}»"
        return self.base_title

    def time(self):
        return self.elapsed + (time.monotonic() - self.since if self.since else 0.0)

    def row(self):
        """(название, подпись, статус) для строки списка."""
        if self.kind == "ios":
            return self.base_title, "по кабелю · окно iPhone/iPad открыто", ("live", "В окне")
        if self.kind == "iosusb":
            if getattr(self.engine, "fatal", None):
                return self.base_title, self.engine.fatal.split("\n")[0], ("wait", "Ошибка")
            if self.engine.lost:
                return self.base_title, "кабель отключён — подключите снова", ("wait", "Ждёт")
            if not self.engine.client_connected():
                return self.base_title, "по кабелю (бета) · подключаюсь…", ("wait", "Подключаю")
            return self.base_title, "по кабелю (бета) · окно открыто", ("live", "В окне")
        name = self.engine.name
        if self.engine.client_connected():
            client = self.engine.client_name()
            return ((f"{client} · по Wi-Fi" if client else f"iPhone по Wi-Fi · «{name}»"),
                    f"через приёмник «{name}» · окно открыто", ("live", "В окне"))
        return f"iPhone по Wi-Fi · «{name}»", f"Включите на iPhone: Повтор экрана → «{name}»", ("wait", "Ждёт iPhone")

    # --- для общей записи (RecordGroup)
    def ext_start(self):
        self.ext_error = None
        self._do(self.engine.start)

    def ext_pause(self):
        self._do(self.engine.pause)

    def ext_resume(self):
        self._do(self.engine.resume)

    def ext_finish(self, tmp):
        self._wait()
        self.engine.stop()
        if self.kind == "ios":
            path = self.engine.file
        else:
            path = os.path.join(tmp, f"airplay_{self.engine.slot}.mp4")
            self.engine.save(path, fill=True)
        if not path or not os.path.exists(path):
            raise RuntimeError("файл записи не найден")
        return path, probe_size(path)

    def ext_cleanup(self):
        try:
            self.engine.cleanup()
        except Exception:  # noqa
            pass

    # --- своя запись (раздельный режим)
    def start(self):
        if self.state != "idle" or not self.ready():
            return
        self.ext_start()
        self.state, self.elapsed, self.since = "recording", 0.0, time.monotonic()
        crashlog.write(f"{self.label}: своя запись началась (не общая)")

    def toggle_pause(self):
        if self.state == "recording":
            self.ext_pause()
            self.elapsed += time.monotonic() - self.since
            self.state, self.since = "paused", None
        elif self.state == "paused":
            self.ext_resume()
            self.state, self.since = "recording", time.monotonic()

    def stop(self, parent=None):
        if self.state not in ("recording", "paused"):
            return
        if self.since:
            self.elapsed += time.monotonic() - self.since
            self.since = None
        self.state = "saving"
        dur = self.elapsed
        app = self.app

        def stop_then_ask():
            err = None
            try:
                self._wait()
                self.engine.stop()
            except Exception as e:  # noqa
                err = str(e)
            app.root.after(0, lambda: ask(err))

        def ask(err):
            import save_dialog
            if err:
                self._finish(f"{self.label}: запись не остановилась — {err}")
                return
            if save_dialog.OPEN[0]:  # уже открыто другое окно сохранения — подождём своей очереди
                app.root.after(400, lambda: ask(None))
                return
            kind = "ios" if self.kind == "ios" else "airplay"  # iPhone по кабелю на Windows — как по Wi-Fi: mp4/mkv
            slug = re.sub(r"[^\w-]+", "_", self.label).strip("_")[:30] or "iPhone"
            name = f"{APP}_{slug}_" + datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            folder = save_dialog.last_dir(default_video_dir())
            ext = save_dialog.load_prefs().get(f"ext_{kind}", "mp4")
            res, dest = save_dialog.ask(parent or app.root, APP, save_dialog.unique_name(folder, name, ext), kind=kind,
                                        folder=folder, info=f"Длительность {ui.fmt_hms(dur)} · {self.label}")
            if res != "save":
                crashlog.write(f"{self.label}: в окне сохранения выбрали «{res}»")
                self.ext_cleanup()
                self._finish(f"{self.label}: запись удалена")
                return
            limit = app.limit()
            app.status.set(f"{self.label}: сохраняю…")

            def work():
                try:
                    path = ext_save(self.engine, dest, limit)
                    import android_view
                    android_view.remember_video(path)
                    msg = f"Сохранено: {os.path.basename(path)} · {os.path.getsize(path) / 1_000_000:.1f} МБ"
                except Exception as e:  # noqa
                    msg = f"{self.label}: не сохранилось — {str(e).splitlines()[0][:200]}"
                app.root.after(0, lambda: self._finish(msg))
            threading.Thread(target=work, daemon=True).start()

        threading.Thread(target=stop_then_ask, daemon=True).start()

    def _finish(self, msg):
        self.state, self.elapsed, self.since = "idle", 0.0, None
        self.app.status.set(msg)
        self.app.update_buttons()

    def pid(self):
        return getattr(self.engine.p, "pid", None)

    @property
    def ext_replay(self):
        """«Последние N секунд» умеет только iPhone по Wi-Fi (у iPhone по кабелю нет записи вне «● Запись»)."""
        if self.kind != "airplay":
            raise AttributeError("ext_replay")
        return self._ext_replay

    def _ext_replay(self, tmp, a, b):
        path = os.path.join(tmp, f"airplay_replay_{self.engine.slot}.mp4")
        self.engine.save(path, fill=True, intervals=[(a, b)])
        return path, probe_size(path)

    def show_window(self):
        if self.kind == "ios":
            self.engine.show()
        else:
            activate_pid(self.pid())

    def close(self):
        def work():
            try:
                self.engine.disconnect()
            except Exception:  # noqa
                pass
            self.jobs.put(None)
        t = threading.Thread(target=work, daemon=True)
        t.start()
        return t


def activate_pid(pid):
    """Вывести на передний план окно чужого процесса (приёмник UxPlay)."""
    if not pid:
        return
    try:
        if IS_MAC:
            from AppKit import NSRunningApplication
            a = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if a is not None:
                a.unhide()
                a.activateWithOptions_(1 << 1)  # NSApplicationActivateIgnoringOtherApps
        elif IS_WIN:
            import ctypes
            from ctypes import wintypes
            u32 = ctypes.windll.user32
            found = []

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def cb(hwnd, _):
                owner = wintypes.DWORD()
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value == pid and (u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd)) \
                        and not u32.GetWindow(hwnd, 4):  # 4 = GW_OWNER: только главные окна
                    found.append(hwnd)
                return True
            u32.EnumWindows(cb, 0)
            for h in found:
                u32.ShowWindow(h, 9)  # SW_RESTORE
                u32.SetForegroundWindow(h)
    except Exception:  # noqa
        pass


def window_rect(pid):
    """Где на экране окно процесса (хелпер iPhone или UxPlay): (x, y, ширина, высота) или None."""
    if not pid:
        return None
    try:
        if IS_MAC:
            import Quartz
            info = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID) or []
            best = None
            for w in info:
                if int(w.get("kCGWindowOwnerPID", -1)) != pid or int(w.get("kCGWindowLayer", 0)) != 0:
                    continue
                b = w.get("kCGWindowBounds") or {}
                r = (int(b.get("X", 0)), int(b.get("Y", 0)), int(b.get("Width", 0)), int(b.get("Height", 0)))
                if r[2] >= 150 and r[3] >= 150 and (best is None or r[2] * r[3] > best[2] * best[3]):
                    best = r
            return best
        if IS_WIN:
            import ctypes
            from ctypes import wintypes
            u32 = ctypes.windll.user32
            found = []

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def cb(hwnd, _):
                if u32.IsWindowVisible(hwnd) and not u32.IsIconic(hwnd):
                    owner = wintypes.DWORD()
                    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                    if owner.value == pid:
                        rc = wintypes.RECT()
                        u32.GetWindowRect(hwnd, ctypes.byref(rc))
                        found.append((rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top))
                return True
            u32.EnumWindows(cb, 0)
            found = [r for r in found if r[2] >= 150 and r[3] >= 150]
            return max(found, key=lambda r: r[2] * r[3]) if found else None
    except Exception:  # noqa
        return None
    return None


class ExtPanel(tk.Toplevel):
    """Пульт записи у окна iPhone/iPad. Окно трансляции рисует не Takeone (хелпер или UxPlay),
    своих кнопок в нём нет — поэтому рядом держится этот маленький пульт: запись, пауза, стоп, закрыть."""

    GAP = 8

    def __init__(self, app, x, index=0):
        super().__init__(app.root, bg=C["panel"])
        self.app, self.x, self.index = app, x, index
        # iPhone по кабелю: кнопки записи — прямо в его окне, отдельный пульт не нужен
        self.embedded = x.kind == "ios" and hasattr(x.engine, "send_state")
        if self.embedded:
            self.withdraw()
        # iPhone по Wi-Fi с картинкой в Takeone: это уже не пульт, а окно трансляции, как у Android
        self.rx = getattr(x.engine, "rtp", None) if x.kind in ("airplay", "iosusb") else None
        self.video = self.rx is not None
        self.title(f"{x.label} — {APP}" if self.video else "Пульт записи iPhone")
        self.resizable(False, False)
        if not self.video:
            try:
                self.attributes("-topmost", True)
                if IS_WIN:
                    self.attributes("-toolwindow", True)
            except tk.TclError:
                pass
        self.protocol("WM_DELETE_WINDOW", self._close)
        bar = C["panel"]
        box = tk.Frame(self, bg=bar, padx=10, pady=8)
        box.pack(fill="both")
        self.pill = ui.RecPill(box, self._pill, bg=bar)
        self.pill.pack(side="left")
        self.b_pause = ui.IconButton(box, "pause", self._pause, "Пауза  (Ctrl+P)", bg=bar)
        self.b_pause.pack(side="left", padx=(4, 0))
        self.b_stop = ui.IconButton(box, "stop", self._stop, "Остановить и сохранить  (Ctrl+S)", bg=bar)
        self.b_stop.pack(side="left", padx=(4, 0))
        self.b_close = ui.IconButton(box, "close", self._close, "Закрыть трансляцию", bg=bar)
        self.b_close.pack(side="right", padx=(10, 0))
        self.sw_mode = ui.ModeSwitch(box, self._mode_click, bg=bar)  # «Все ×N»: все вместе / только этот
        self.b_replay = None
        if x.kind == "airplay":  # «последние N секунд» (UxPlay и так пишет весь сеанс)
            self.b_replay = ui.IconButton(box, "history", self._replay, "", bg=bar)
            self.b_replay.pack(side="right", padx=(6, 0))
        self.b_shot = None
        if self.video:
            self.b_shot = ui.IconButton(box, "camera", self.screenshot, "Скриншот  (Ctrl+Shift+S)", bg=bar)
            self.b_shot.pack(side="right", padx=(6, 0))
        self.name = ui.label(box, "", 12, C["text2"])
        if not self.video:
            self.name.pack(side="left", padx=(12, 0))
        self.name.bind("<ButtonRelease-1>", lambda e: self.x.show_window())  # клик по имени — показать окно
        self.bind("<KeyPress>", self._key)
        self._rect = None
        self._placed = False
        self._n = 0
        self.sized_for = None
        if self.video:
            self._build_video(bar)
        self.update_state()
        if self.video:
            self._fit((886, 1920))  # пока iPhone не подключился — размер как у типичного iPhone
            self._render()
            return
        self.withdraw()  # покажем, когда поставим на место
        if not self.embedded:
            self.after(50, self.follow)

    # --- окно с картинкой iPhone по Wi-Fi
    WAIT_TEXT = ("Ждёт iPhone\n\nНа iPhone: Пункт управления → Повтор экрана → «{name}»\n\n"
                 "iPhone и этот компьютер — в одной сети Wi-Fi")

    def _build_video(self, bar):
        tk.Frame(self, bg=C["line"], height=1).pack(fill="x")
        self.cv = tk.Canvas(self, bg=C["video"], highlightthickness=0, bd=0, width=360, height=640)
        self.cv.pack(fill="both", expand=True)
        self.img_item = self.cv.create_image(180, 320, anchor="center")
        self.msg_item = self.cv.create_text(180, 320, text="", fill=C["muted"], font=ui.font(14), justify="center",
                                            width=300)
        self._photo = None
        self._seq = 0
        self.layout = self.app.android_layout
        self.layout.add(self)
        self.bind("<Destroy>", self._on_destroy, add="+")

    def _on_destroy(self, e):
        if e.widget is self and self.video:
            self.layout.remove(self)

    def _fit(self, size):
        """Размер окна под картинку iPhone: как у окон Android (доля свободной высоты экрана)."""
        import android_view
        vw, vh = size
        self.update_idletasks()
        ax, ay, aw, ah = android_view.work_area(self)
        n = max(1, len(self.layout.windows))
        frac = WIN_SIZES.get(self.app.win_size.get(), 1.0)
        bar_h = self.winfo_reqheight() - int(self.cv.cget("height")) or 56
        max_vh = int((ah - android_view.TITLE_H - 10) * frac) - bar_h - 2
        max_vw = int(aw * 0.96 / n) - 14
        k = min(max_vh / vh, max_vw / vw)
        iw, ih = max(2, int(vw * k)), max(2, int(vh * k))
        cw = max(iw, 430)  # уже нельзя: не влезут кнопки и переключатель «Все ×N»
        self.cv.configure(width=cw, height=ih)
        self.cv.coords(self.img_item, cw / 2, ih / 2)
        self.cv.coords(self.msg_item, cw / 2, ih / 2)
        self.cv.itemconfigure(self.msg_item, width=cw - 40)
        self.rx.target = (iw, ih)
        first = self.sized_for is None
        self.sized_for = size
        if first:
            self.after(60, self.layout.arrange)

    def place_video(self, vh, x, y):
        """«Разложить окна»: картинка iPhone высотой vh, левый верхний угол окна — x, y."""
        if not self.video or not self.sized_for:
            return
        vw0, vh0 = self.sized_for
        ih = int(vh)
        iw = max(2, int(round(vw0 * ih / vh0)))
        cw = max(iw, 430)
        try:
            if self.state() in ("iconic", "withdrawn"):
                self.deiconify()
        except tk.TclError:
            pass
        self.cv.configure(width=cw, height=ih)
        self.cv.coords(self.img_item, cw / 2, ih / 2)
        self.cv.coords(self.msg_item, cw / 2, ih / 2)
        self.cv.itemconfigure(self.msg_item, width=cw - 40)
        self.rx.target = (iw, ih)
        self.geometry(f"+{int(x)}+{int(y)}")
        self.lift()

    def bar_height(self):
        try:
            return max(40, self.winfo_reqheight() - int(self.cv.cget("height")))
        except (tk.TclError, AttributeError, ValueError):
            return 56

    def _render(self):
        """Показ картинки: ~50 раз в секунду берём последний кадр от приёмника."""
        if not self.video or self.rx is None:
            return
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        img, seq, size = self.rx.latest()
        if size and size != self.sized_for and seq:
            self._fit(size)
        if seq != self._seq and img is not None:
            self._seq = seq
            from PIL import ImageTk
            if (img.width, img.height) == tuple(self.rx.target or ()):
                self._photo = ImageTk.PhotoImage(img, master=self.cv)
                self.cv.itemconfigure(self.img_item, image=self._photo)
        if hasattr(self.x.engine, "view_message"):  # iPhone по кабелю на Windows — текст знает движок
            msg = self.x.engine.view_message(seq)
        elif not seq:
            msg = self.WAIT_TEXT.format(name=self.x.engine.name)
        elif time.monotonic() - self.rx.last_frame > 10 and not self.x.engine.client_connected():
            msg = "iPhone перестал транслировать.\n\nВключите снова: Пункт управления → Повтор экрана → " \
                  f"«{self.x.engine.name}»"
        else:
            msg = ""
        if self.cv.itemcget(self.msg_item, "text") != msg:
            self.cv.itemconfigure(self.msg_item, text=msg)
        self.after(20, self._render)

    def screenshot(self):
        if not self.video:
            return
        img = self.rx.snapshot()
        if img is None:
            self.app.status.set("Скриншот: картинки с iPhone пока нет")
            return
        folder = default_shots_dir()
        os.makedirs(folder, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        name = "".join(ch if ch.isalnum() or ch in "-" else "_" for ch in self.x.label).strip("_")[:30] or "iPhone"
        path = os.path.join(folder, f"{APP}_{name}_{stamp}.png")
        img.save(path)
        import clipimg
        copied = clipimg.supported() and clipimg.copy_image(img)
        self.app.status.set(f"Скриншот сохранён: {os.path.basename(path)}" +
                            (f" и скопирован — вставьте {'Cmd' if IS_MAC else 'Ctrl'}+V" if copied else ""))

    def _replay(self):
        """«Последние N секунд»: при общей записи — все устройства вместе, иначе — только этот iPhone."""
        if self._together() and self.app.shared is not None:
            self.app.shared.save_replay(parent=self)
        else:
            g = self.app._new_group()
            g.extras = [self.x]
            g.save_replay(parent=self)

    # кто управляет записью: при «Общей записи» — общая группа (все устройства сразу), иначе — само устройство
    def _together(self):
        return self.app.together.get()

    def _ctl(self):
        if self._together():
            return self.app.shared
        return self.x

    def _pill(self):
        if self._together():
            self.app._pill_click()
        elif self.x.state == "idle":
            self.x.start()
        else:
            self.x.toggle_pause()
        self.app.update_buttons()

    def _pause(self):
        if self._together():
            self.app.toggle_pause()
        else:
            self.x.toggle_pause()
            self.app.update_buttons()

    def _stop(self):
        # окно сохранения — у окна iPhone, где нажали, а не у главного окна Takeone
        if self._together():
            self.app.stop_rec(parent=self)
        else:
            self.x.stop(parent=self)
            self.app.update_buttons()

    def dialog_near(self):
        """Где окно трансляции (его рисует хелпер или UxPlay) — у него показать окно сохранения."""
        return window_rect(self.x.pid())

    def dialog_done(self):
        """Окно сохранения закрыли — вернуться в окно iPhone (на Mac это другая программа)."""
        if IS_MAC and (self.embedded or not self.video):
            activate_pid(self.x.pid())

    def _close(self):
        self.app.close_ext(self.x.id, parent=self)

    def _mode_click(self):
        if self.app._rec_active():
            self.app.status.set("Переключить «Все вместе» можно после остановки записи")
        else:
            self.app.toggle_together()
        self.update_state()

    def _key(self, e):
        letter = ui.shortcut(e)
        if letter == "s" and e.state & 0x1:
            letter = "S"
        act = {"r": self._pill, "p": self._pause, "s": self._stop, "S": self.screenshot,
               "l": self._replay if self.b_replay else None}.get(letter)
        if act:
            act()
            return "break"
        return None

    def update_state(self):
        c = self._ctl()
        s = c.state if c is not None else "idle"
        t = c.time() if c is not None else 0.0
        if s == "recording":
            self.pill.set("recording", ui.fmt_hms(t), blink=int(time.monotonic() * 2) % 2 == 0)
        elif s == "paused":
            self.pill.set("paused", ui.fmt_hms(t))
        elif s == "saving":
            self.pill.set("saving", "Сохранение", enabled=False, spin=int(time.monotonic() * 12) % 12 * 30)
        else:
            if self._together():
                n = len(self.app._open_ids())
                ready = any(k.ready() for k in self.app._controllers())
                self.pill.set("idle", f"Запись ×{n}" if n > 1 else "Запись", enabled=ready)
            else:
                self.pill.set("idle", "Запись", enabled=self.x.ready())
        active = s in ("recording", "paused")
        self.b_pause.set("play" if s == "paused" else "pause", active,
                         "Продолжить  (Ctrl+P)" if s == "paused" else "Пауза  (Ctrl+P)")
        self.b_stop.set(enabled=active, tone="raised" if active else "")
        self.b_close.set(enabled=not self.app._rec_active())
        n, together, rec = self.app.mode_state()
        if n < 2:
            if self.sw_mode.winfo_ismapped():
                self.sw_mode.pack_forget()
        else:
            if not self.sw_mode.winfo_ismapped():
                self.sw_mode.pack(side="right", padx=(6, 4), after=self.b_close)
            self.sw_mode.set(n, together, not rec, "iPhone")
        label = (self.x.label if self.x.kind in ("ios", "iosusb") or self.x.ready()
                 else f"Ждёт iPhone · «{self.x.engine.name}»")
        if self.name.cget("text") != label:
            self.name.configure(text=label)
            if self.video:
                self.title(f"{label} — {APP}")
        if self.b_replay is not None:
            sec = self.app.replay_sec.get()
            self.b_replay.set(enabled=True, tip=f"Сохранить последние {sec} с — даже если запись не включали  "
                                                "(Ctrl+L)")
        if self.embedded:  # то же — значкам записи и переключателю «Все ×N» в окне iPhone
            k = len(self.app._open_ids()) if self._together() else 1
            if s == "recording":
                title, en = ui.fmt_hms(t) + (f" · все {k}" if k > 1 else ""), False
            elif s == "paused":
                title, en = f"Пауза · {ui.fmt_hms(t)}", True
            elif s == "saving":
                title, en = "Сохранение…", False
            else:
                title = f"Запись · все {k}" if k > 1 else "Запись"
                en = (any(c.ready() for c in self.app._controllers()) if self._together() else self.x.ready())
            self.x.engine.send_state(s, en, title)
            self.x.engine.send_mode(n, together, not rec)
            for ev in self.x.engine.pop_ui():  # нажатия кнопок в окне iPhone
                crashlog.write(f"окно {self.x.label}: нажали {ev} (вместе={self._together()})")
                {"record": self._pill, "pause": self._pause, "stop": self._stop,
                 "together": self._mode_click}.get(ev, lambda: None)()

    def follow(self):
        if self.embedded or self.video:
            return
        self._follow()

    def _follow(self):
        """Держаться у окна трансляции: под ним, справа или слева — где помещается."""
        self._n += 1
        r = window_rect(self.x.pid())
        if r is not None and r != self._rect:
            self._rect = r
            self._place_near(r)
        elif r is None and not self._placed and self._n > 5:  # окно не нашлось — поставить у главного
            self._place_default()

    def _show(self):
        if not self._placed:
            self._placed = True
            self.deiconify()

    def _place_near(self, r):
        self.update_idletasks()
        pw, ph = self.winfo_reqwidth(), self.winfo_reqheight() + (28 if IS_MAC else 32)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        wx, wy, ww, wh = r
        g = self.GAP
        cx = wx + (ww - pw) // 2
        if wy + wh + g + ph <= sh - 8:          # под окном
            x, y = cx, wy + wh + g
        elif wx + ww + g + pw <= sw:            # справа, по нижнему краю
            x, y = wx + ww + g, wy + wh - ph
        elif wx - g - pw >= 0:                  # слева
            x, y = wx - g - pw, wy + wh - ph
        else:                                   # поверх нижней части окна
            x, y = cx, wy + wh - ph - 16
        x = max(0, min(x, sw - pw))
        y = max(0, min(y, sh - ph))
        self.geometry(f"+{x}+{y}")
        self._show()

    def _place_default(self):
        self.update_idletasks()
        root = self.app.root
        try:
            x = root.winfo_rootx() + root.winfo_width() + 14
            y = root.winfo_rooty() + 40 + self.index * (self.winfo_reqheight() + 44)
            if x + self.winfo_reqwidth() > self.winfo_screenwidth():
                x = max(0, root.winfo_rootx() - self.winfo_reqwidth() - 14)
        except tk.TclError:
            x, y = 40, 40
        self.geometry(f"+{x}+{y}")
        self._show()


# ----------------------------------------------------------------- GUI
class App:
    W = 512  # ширина содержимого главного окна (по умолчанию)
    app_name = APP

    def __init__(self, root):
        self.root = root
        root.title(f"{APP} {VERSION}")
        root.resizable(True, True)  # можно растянуть или развернуть на весь экран
        root.minsize(560, 600)
        root.configure(bg=C["bg"])
        self.busy = False
        self.searching = False
        self.dev_android = []   # [{id, kind, title, sub, ready}]
        self.dev_ios = []
        self.ios_error = None
        self.dev_iosusb = []    # iPhone по кабелю на Windows (бета)
        self.iosusb_error = None
        self.selected = []      # id отмеченных устройств
        self.rows = []
        self.android_wins = []
        self.android_layout = None
        self.ext = {}           # id -> ExtDevice (открытые iPhone/iPad)
        self.panels = {}        # id -> ExtPanel (пульт записи у окна iPhone/iPad)
        self.shared = None      # общая запись (RecordGroup) — когда включена «Общая запись»
        self._sig = None
        self._quitting = False
        self.status = tk.StringVar(value="")
        self._status_logged = ""

        def log_status(*_):  # что происходило перед падением — видно в crash.log
            text = self.status.get()
            if text and text != self._status_logged:
                self._status_logged = text
                crashlog.write("статус: " + text)
        self.status.trace_add("write", log_status)

        cfg = load_settings()
        self.platform = tk.StringVar(value="Edit" if cfg.get("platform") == "Edit" else "Phones")
        self.max_size = tk.StringVar(value=cfg.get("max_size", "1920"))
        self.bitrate = tk.StringVar(value=cfg.get("bitrate", "8"))
        self.audio = tk.BooleanVar(value=cfg.get("audio", True))
        self.together = tk.BooleanVar(value=cfg.get("together", True))
        self.sharp = tk.BooleanVar(value=cfg.get("sharp", True))
        self.ap_name = tk.StringVar(value=cfg.get("ap_name", "Takeone"))
        # приёмник Wi-Fi при запуске всегда один: «Takeone 2/3» добавляются кнопкой «Ещё iPhone по Wi-Fi»
        # и не запоминаются (иначе один iPhone выглядел в списке двумя строками)
        self.ap_slots = 1
        self.limit_mb = tk.StringVar(value=cfg.get("limit_mb", "50"))
        win_size = cfg.get("win_size", "Большой")
        self.win_size = tk.StringVar(value=win_size if win_size in WIN_SIZES else "Большой")
        self.ap_window = tk.BooleanVar(value=bool(cfg.get("ap_window", True)))
        # «iPhone по Wi-Fi» в списке устройств — только когда включено в «Ещё ▾» (по умолчанию выключено)
        self.ap_enabled = tk.BooleanVar(value=bool(cfg.get("ap_enabled", False)))
        self.show_touches = tk.BooleanVar(value=bool(cfg.get("show_touches", False)))
        self.iosusb_beta = tk.BooleanVar(value=bool(cfg.get("iosusb_beta", False)) and IOSUSB_PLATFORM)
        IOSUSB_WATCH[0] = self._iosusb_on()
        self.dock_events = queue.Queue()  # клики по иконкам окон Android в Dock (см. DockIcon)
        self._seen_devs = {}              # что было подключено при прошлом поиске (по видам) — найти новое
        self._pending_open, self._pending_note = [], None  # новые устройства, ждущие открытия
        self.edit_speed = str(cfg.get("edit_speed", "1"))  # скорость в «Монтаже» — с прошлого раза
        rs = str(cfg.get("replay_sec", "30"))
        self.replay_sec = tk.StringVar(value=rs if rs in ("15", "30", "60") else "30")
        self.more_open = bool(cfg.get("more_open", False))

        self._build_ui()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        if IS_MAC:
            # клик по иконке в Dock возвращает свёрнутое главное окно
            try:
                root.createcommand("::tk::mac::ReopenApplication", self.show_main)
            except tk.TclError:
                pass
            self._build_menu()
            try:  # Cmd+Q и «Завершить» в меню — как закрытие главного окна (с вопросом, если идёт запись)
                root.createcommand("::tk::mac::Quit", self.on_close)
            except tk.TclError:
                pass
        root.bind("<KeyPress>", self._key)

        self._layout()
        self._restore_geometry(cfg.get("geom"))
        self.update_buttons()
        self.refresh()
        self._usb_pending = False
        threading.Thread(target=self._usb_watch, daemon=True).start()
        self.tick()

    def _key(self, e):
        """Клавиши главного окна. Cmd/Ctrl+R/P/S — запись (работают на любой раскладке)."""
        letter = ui.shortcut(e)
        if letter in ("r", "p", "s") and not isinstance(e.widget, tk.Entry):
            {"r": self.start_rec, "p": self.toggle_pause, "s": self.stop_rec}[letter]()
            return "break"
        if self.platform.get() == "Edit":
            return self.editor.key(e)
        return None

    def show_main(self):
        """Клик по иконке Takeone в Dock. Свёрнуты окна телефонов — вернуть их (главное окно не
        выдвигать поверх). Свёрнуто главное окно или трансляций нет — вернуть главное."""
        phones = self.show_all_phones(only_minimized=True)
        r = self.root
        try:
            if r.state() in ("iconic", "withdrawn") or not phones:
                r.deiconify()
                r.lift()
                r.focus_force()
        except tk.TclError:
            pass

    def show_all_phones(self, only_minimized=False):
        """Вернуть на экран окна трансляций (и пульты iPhone). Возвращает, сколько окон вернули."""
        n = 0
        for w in list(self.android_wins):
            try:
                if not w.winfo_exists():
                    continue
                if only_minimized and w.state() not in ("iconic", "withdrawn"):
                    continue
                w.bring_front()
                n += 1
            except tk.TclError:
                pass
        for uid, x in list(self.ext.items()):
            p = self.panels.get(uid)
            try:
                if p is not None and p.state() == "iconic":
                    p.deiconify()
            except tk.TclError:
                pass
            if not only_minimized:
                x.show_window()
                n += 1
        return n

    def _build_menu(self):
        """macOS: меню «Окно» в строке меню — список всех окон Takeone (система ведёт его сама,
        он же появляется в меню иконки в Dock) и «Показать все трансляции»."""
        if not IS_MAC:
            return
        try:
            bar = tk.Menu(self.root)
            win = tk.Menu(bar, name="window")
            bar.add_cascade(menu=win, label="Окно")
            win.add_command(label="Показать все трансляции", accelerator="Command-Shift-A",
                            command=self.show_all_phones)
            win.add_command(label="Разложить окна", accelerator="Command-Shift-L", command=self.arrange_windows)
            win.add_command(label="Главное окно Takeone", command=self.show_main_window)
            win.add_separator()
            self.root.config(menu=bar)
            self.root.bind_all("<Command-Shift-A>", lambda e: self.show_all_phones())
            self.root.bind_all("<Command-Shift-a>", lambda e: self.show_all_phones())
            self.root.bind_all("<Command-Shift-L>", lambda e: self.arrange_windows())
            self.root.bind_all("<Command-Shift-l>", lambda e: self.arrange_windows())
        except tk.TclError:
            pass

    def arrange_windows(self):
        """«Разложить окна»: все окна трансляций — в ряд справа от главного окна, без наложения;
        свёрнутые возвращаются. Не помещаются — окна уменьшаются (одинаковой высоты)."""
        import android_view as av
        items = []  # (пропорция экрана, высота кнопок окна, высота заголовка, мин. ширина, как поставить)
        for w in self.android_wins:
            if w.ended is None and w.dev_size:
                dw, dh = w.dev_size
                items.append((dw / dh, av.TOP_H + av.BOT_H + 2, av.TITLE_H, av.MIN_W,
                              lambda vh, x, y, ow, oh, w=w: w.place_video(vh, x, y)))
        for uid, p in self.panels.items():
            x = self.ext.get(uid)
            if x is None or not x.alive():
                continue
            if getattr(p, "video", False) and p.sized_for:  # iPhone по Wi-Fi в окне Takeone
                sw, sh = p.sized_for
                items.append((sw / sh, p.bar_height(), av.TITLE_H, 430,
                              lambda vh, X, Y, ow, oh, p=p: p.place_video(vh, X, Y)))
            elif x.kind == "ios" and getattr(x.engine, "video_size", None):  # iPhone/iPad по кабелю — окно хелпера
                sw, sh = x.engine.video_size
                items.append((sw / sh, 46, 28, 380, lambda vh, X, Y, ow, oh, x=x: x.engine.place(X, Y, ow, oh)))
        if not items:
            self.status.set("Нет открытых окон трансляций — разложить нечего")
            return
        ax, ay, aw, ah = av.work_area(self.root)
        gap, top, n = 12, ay + 4, len(items)
        frac = WIN_SIZES.get(self.win_size.get(), 1.0)
        hmax = max(80, min(int((ah - 10 - t) * frac) - e for a, e, t, m, f in items))

        def widths(vh):
            return [max(m, int(round(a * vh))) for a, e, t, m, f in items]

        def fit(room):  # самая большая высота картинки, при которой все окна помещаются в ширину room
            if sum(widths(hmax)) + gap * (n - 1) <= room:
                return hmax
            lo, hi = 80, hmax
            while hi - lo > 1:
                mid = (lo + hi) // 2
                if sum(widths(mid)) + gap * (n - 1) <= room:
                    lo = mid
                else:
                    hi = mid
            return lo
        x0, vh = ax + 4, fit(aw - 8)
        try:
            main_shown = self.root.winfo_viewable() and self.root.state() not in ("iconic", "withdrawn")
        except tk.TclError:
            main_shown = False
        if main_shown:  # главное окно — слева, телефоны справа (если от этого они не станут сильно меньше)
            mw = self.root.winfo_width()
            vh_side = fit(aw - 8 - mw - gap)
            if vh_side >= 0.7 * vh:
                self.root.geometry(f"+{ax + 4}+{top}")
                x0, vh = ax + 4 + mw + gap, vh_side
        plan, x = [], x0
        for (a, e, t, m, place), wd in zip(items, widths(vh)):
            plan.append((place, (vh, x, top, wd, vh + e + t)))
            x += wd + gap
        if self.android_layout is not None:
            self.android_layout.arranged = True

        def apply():
            for place, args in plan:
                try:
                    place(*args)
                except tk.TclError:
                    pass
        apply()
        self.root.after(250, apply)  # ещё раз: только что открытые окна могут сами подвинуться при первой раскладке

    def show_main_window(self):
        r = self.root
        try:
            r.deiconify()
            r.lift()
            r.focus_force()
        except tk.TclError:
            pass

    def show_device(self, uid):
        """Показать окно трансляции устройства (клик по его строке в списке)."""
        for w in self.android_wins:
            if w.link.serial == uid:
                w.bring_front()
                return True
        if uid in self.ext:
            p = self.panels.get(uid)
            if p is not None and p.video:  # iPhone по Wi-Fi в окне Takeone
                try:
                    if p.state() in ("iconic", "withdrawn"):
                        p.deiconify()
                    p.lift()
                    p.focus_force()
                except tk.TclError:
                    pass
            else:
                self.ext[uid].show_window()
            return True
        return False

    # --- интерфейс
    def _build_ui(self):
        bg, W = C["bg"], self.W
        outer = self.outer = tk.Frame(self.root, bg=bg, padx=24)
        outer.pack(fill="both", expand=True)

        hd = tk.Frame(outer, bg=bg)
        hd.pack(fill="x", pady=(20, 16))
        ui.LogoTile(hd).pack(side="left")
        tt = tk.Frame(hd, bg=bg)
        tt.pack(side="left", padx=(12, 0))
        ui.label(tt, APP, 17, weight="bold").pack(anchor="w")
        ui.label(tt, "Запись экрана телефона", 12, C["muted"]).pack(anchor="w")
        ui.label(hd, VERSION, 12, C["muted"], mono=True).pack(side="right")

        self.tabs = ui.Segmented(outer, [("Phones", "Телефоны"), ("Edit", "Монтаж")], self.platform,
                                 self._platform_changed)
        self.tabs.pack(fill="x")

        self.mid = tk.Frame(outer, bg=bg)
        self.scroll = ui.ScrollArea(self.mid, bg=bg)
        sc = self.scroll.body

        import editor
        self.editor = editor.EditorPanel(self.mid, self, W, foot_parent=outer)

        # устройства
        self.dev_sec = sec = tk.Frame(sc, bg=bg)
        sec.pack(fill="x", pady=(4, 0))
        head = tk.Frame(sec, bg=bg)
        head.pack(fill="x")
        ui.label(head, "Устройства", 15, weight="semibold").pack(side="left")
        self.btn_refresh = ui.Button(head, "Обновить", self.refresh, kind="secondary", icon="refresh",
                                     height=32, radius=8, size=13)
        self.btn_refresh.pack(side="right")
        # «Разложить окна» — видна, когда открыто хоть одно окно трансляции (см. update_buttons)
        self.btn_arrange = ui.Button(head, "Разложить окна", self.arrange_windows, kind="secondary", icon="tile",
                                     height=32, radius=8, size=13)
        self.dev_card = ui.Card(sec, pad=6)
        self.dev_card.pack(fill="x", pady=(10, 0))
        row = self.ap_row = tk.Frame(sec, bg=bg)  # «Ещё iPhone по Wi-Fi» — только когда Wi-Fi включён
        self.btn_more_ap = ui.Button(row, "Ещё iPhone по Wi-Fi", self._add_slot, kind="secondary", icon="phone",
                                     height=32, radius=8, size=13,
                                     tip="Ещё один приёмник: «Takeone 2», «Takeone 3» — для второго и третьего iPhone")
        self.btn_more_ap.pack(side="left")
        self.btn_less_ap = ui.IconButton(row, "close", self._remove_slot, "Убрать последний приёмник Wi-Fi", bg=bg,
                                         size=32, glyph=16)
        self.ap_note = ui.label(row, f"до {AP_MAX} приёмников", 12, C["muted"])
        self.ap_note.pack(side="left", padx=(10, 0))
        self.dev_hint = ui.autowrap(ui.label(sec, "", 12, C["text2"], wraplength=W, justify="left"), pad=12)
        self.dev_hint.pack(anchor="w", pady=(10, 0))
        self._show_ap_row()

        # настройки: главное сверху, остальное — под «Ещё»
        self.set_card = ui.Card(sc, pad=16)
        self.set_card.pack(fill="x", pady=(20, 4))
        sb = self.set_card.body
        ui.label(sb, "Настройки", 15, weight="semibold").pack(anchor="w")
        self.tg_together, self.tg_together_sub = self._toggle_row(sb, "Общая запись телефонов", "", self.together,
                                                                  self._together_changed)
        self._together_text()
        self._toggle_row(sb, "Показывать касания (Android)",
                         "Белые точки там, где нажимают, — видны в трансляции и в записи. "
                         "При закрытии окна телефон возвращается как было", self.show_touches, self._touches_changed)
        lr = tk.Frame(sb, bg=C["panel"])
        lr.pack(fill="x", pady=(16, 0))
        right = tk.Frame(lr, bg=C["panel"])
        right.pack(side="right")
        self.f_limit = ui.Field(right, self.limit_mb, width=64, justify="right")
        self.f_limit.pack(side="left")
        ui.label(right, "МБ", 13, C["text2"]).pack(side="left", padx=(8, 0))
        lab = tk.Frame(lr, bg=C["panel"])
        lab.pack(side="left", fill="x", expand=True)
        ui.label(lab, "Видео не больше", 14, weight="semibold").pack(anchor="w")
        ui.label(lab, "Больше — сожмётся при сохранении · 0 без лимита", 12, C["muted"]).pack(anchor="w", pady=(2, 0))

        self.btn_more = ui.Button(sb, "", self._toggle_more, kind="quiet", height=30, radius=8, size=12)
        self.btn_more.pack(anchor="w", pady=(16, 0))
        self.more = mo = tk.Frame(sb, bg=C["panel"])
        grid = tk.Frame(mo, bg=C["panel"])
        grid.pack(fill="x", pady=(12, 0))
        grid.columnconfigure(0, weight=1, uniform="c")
        grid.columnconfigure(1, weight=1, uniform="c")
        self.f_size = self._num_field(grid, 0, "Макс. сторона видео (Android)", self.max_size, "px", (0, 6))
        self.f_rate = self._num_field(grid, 1, "Битрейт (Android)", self.bitrate, "Мбит/с", (6, 0))
        ui.label(mo, "Размер окна телефона", 12, C["text2"]).pack(anchor="w", pady=(16, 6))
        self.seg_size = ui.Segmented(mo, [(k, k) for k in WIN_SIZES], self.win_size, height=36, radius=9)
        self.seg_size.pack(fill="x")
        ui.label(mo, "«Последние секунды» — сколько сохранять (кнопка внизу окна телефона, Cmd/Ctrl+L)", 12,
                 C["text2"]).pack(anchor="w", pady=(16, 6))
        ui.Segmented(mo, [("15", "15 с"), ("30", "30 с"), ("60", "60 с")], self.replay_sec, self._replay_changed,
                     height=36, radius=9).pack(fill="x")
        self.tg_audio, _ = self._toggle_row(mo, "Звук телефона", "Android 11+. Пока включён, динамик телефона молчит",
                                            self.audio, None)
        self.tg_sharp = None
        if IS_MAC:
            self.tg_sharp, _ = self._toggle_row(mo, "Чёткая картинка (Retina)",
                                                "Видео Android через видеочип Mac — резко и плавно", self.sharp,
                                                self.save_settings)
        self._toggle_row(mo, "iPhone по Wi-Fi (AirPlay)",
                         "Строки «iPhone по Wi-Fi · «Takeone»» в списке устройств. Выключено — их нет, "
                         "приёмник не запускается", self.ap_enabled, self._ap_changed)
        self._toggle_row(mo, "iPhone по Wi-Fi — в окне Takeone",
                         "Кнопки записи прямо в окне, как у Android. Выключите, если картинки нет: "
                         "тогда её покажет окно UxPlay с отдельным пультом", self.ap_window, self.save_settings)
        if IOSUSB_PLATFORM:
            self._toggle_row(mo, "iPhone по кабелю (бета)",
                             "Без приложения на iPhone: нужны iOS 27 или новее, «Режим разработчика» и Apple Mobile "
                             "Device Support. Выключено — Takeone работает как раньше", self.iosusb_beta,
                             self._iosusb_changed)
        ui.label(mo, "Имя приёмника для iPhone по Wi-Fi", 12, C["text2"]).pack(anchor="w", pady=(16, 6))
        self.f_ap = ui.Field(mo, self.ap_name, width=240)
        self.f_ap.pack(anchor="w")
        self.ap_name.trace_add("write", lambda *a: self._render_rows())
        self._show_more()

        # низ: главная кнопка / панель записи / подсказка
        self.footer = ft = tk.Frame(outer, bg=bg)
        self.btn_main = ui.Button(ft, "Открыть трансляцию", self.open_devices, kind="primary", height=44,
                                  radius=10, size=15)
        self.recbar = ui.Card(ft, pad=8)
        rb = self.recbar.body
        self.pill = ui.RecPill(rb, self._pill_click, bg=C["panel"])
        self.pill.pack(side="left", padx=(2, 0))
        self.b_pause = ui.IconButton(rb, "pause", self.toggle_pause, "Пауза  (Ctrl+P)", bg=C["panel"])
        self.b_pause.pack(side="left", padx=(4, 0))
        self.b_stop = ui.IconButton(rb, "stop", self.stop_rec, "Остановить и сохранить  (Ctrl+S)", bg=C["panel"])
        self.b_stop.pack(side="left", padx=(4, 0))
        self.btn_disc = ui.Button(rb, "Закрыть окна", self.close_all, kind="secondary", height=32, radius=8, size=13)
        self.btn_disc.pack(side="right", padx=(0, 2))
        self.status_lbl = ui.autowrap(ui.label(ft, "", 12, C["muted"], wraplength=W, justify="center"))
        self.status.trace_add("write", lambda *a: self.status_lbl.configure(text=self._status_text()))

    def _toggle_row(self, parent, title, sub, var, command):
        row = tk.Frame(parent, bg=C["panel"])
        row.pack(fill="x", pady=(16, 0))
        tg = ui.Toggle(row, var, command)
        tg.pack(side="right")
        lab = tk.Frame(row, bg=C["panel"])
        lab.pack(side="left", fill="x", expand=True)
        t1 = ui.label(lab, title, 14, weight="semibold")
        t1.pack(anchor="w")
        t2 = ui.label(lab, sub, 12, C["muted"], wraplength=self.W - 110, justify="left")
        ui.autowrap(t2, ref=row, pad=64)
        t2.pack(anchor="w", pady=(2, 0))
        for w in (t1, t2, lab):
            w.bind("<ButtonRelease-1>", lambda e: tg.toggle())
        return tg, t2

    def _num_field(self, grid, col, title, var, unit, padx):
        box = tk.Frame(grid, bg=C["panel"])
        box.grid(row=0, column=col, sticky="we", padx=padx)
        ui.label(box, title, 12, C["text2"]).pack(anchor="w")
        row = tk.Frame(box, bg=C["panel"])
        row.pack(fill="x", pady=(6, 0))
        ui.label(row, unit, 13, C["text2"]).pack(side="right", padx=(8, 0))
        f = ui.Field(row, var, width=80)
        f.pack(side="left", fill="x", expand=True)
        return f

    def _toggle_more(self):
        self.more_open = not self.more_open
        self._show_more()
        self.save_settings()

    def _show_more(self):
        if self.more_open:
            self.more.pack(fill="x")
            self.btn_more.set(text="Скрыть дополнительные настройки ▴")
        else:
            self.more.pack_forget()
            self.btn_more.set(text="Ещё: размер видео, битрейт, окна, звук, приёмник Wi-Fi ▾")

    def _together_text(self):
        self.tg_together_sub.configure(
            text="Все экраны — одно видео рядом, без звука" if self.together.get() else
            "Каждое устройство — свой файл со звуком")

    def _layout(self):
        plat = self.platform.get()
        for w in (self.footer, self.editor, self.editor.foot, self.scroll, self.mid):
            w.pack_forget()
        if plat == "Edit":
            self.editor.foot.pack(side="bottom", fill="x", pady=(12, 18))
            self.mid.pack(fill="both", expand=True, pady=(16, 0))
            self.editor.pack(fill="both", expand=True)
            return
        self.footer.pack(side="bottom", fill="x", pady=(12, 18))
        self.mid.pack(fill="both", expand=True, pady=(16, 0))
        self.scroll.pack(fill="both", expand=True)

    def _platform_changed(self):
        if self.platform.get() != "Edit":
            self.editor.on_hide()
        self._layout()
        self.update_buttons()
        self.save_settings()

    # --- список устройств
    def _airplay_ok(self):
        return bool(find_uxplay()) and bool(tool("ffmpeg"))

    def devices(self):
        """Все строки списка: Android, iPhone/iPad по кабелю, приёмники Wi-Fi."""
        out = list(self.dev_android) + list(self.dev_ios) + (list(self.dev_iosusb) if self._iosusb_on() else [])
        ok = self._airplay_ok()
        for k in range(1, self.ap_slots + 1):
            if not self.ap_enabled.get() and f"airplay:{k}" not in self.ext:
                continue  # Wi-Fi выключен — строки нет (если окно этого приёмника открыто — строка остаётся)
            name = ap_receiver_name(self.ap_name.get(), k)
            out.append({"id": f"airplay:{k}", "kind": "airplay", "slot": k, "ready": ok,
                        "title": f"iPhone по Wi-Fi · «{name}»",
                        "sub": (f"На iPhone: Пункт управления → Повтор экрана → «{name}»" if ok else
                                ("Нужен приёмник: в Терминале «brew install uxplay», затем «Обновить»" if IS_MAC
                                 else "Не найден AirPlay-приёмник — переустановите Takeone"))})
        return out

    def _open_ids(self):
        return {w.link.serial for w in self.android_wins} | set(self.ext)

    def _render_rows(self):
        body = self.dev_card.body
        for w in body.winfo_children():
            w.destroy()
        self.rows = []
        live = self._open_ids()
        if not self.dev_android:
            box = tk.Frame(body, bg=C["panel"])
            box.pack(fill="x", pady=(8, 10), padx=12)
            if self.searching:
                ui.label(box, "Ищу телефоны…", 13, C["text2"]).pack(anchor="w")
            else:
                ui.label(box, "Android-телефоны не найдены", 13, weight="semibold").pack(anchor="w")
                ui.label(box, "Подключите кабелем и включите «Отладку по USB» — телефон появится сам.", 12,
                         C["muted"]).pack(anchor="w", pady=(2, 0))
        for i, d in enumerate(self.devices()):
            uid = d["id"]
            title, sub = d["title"], d["sub"]
            if uid in self.ext:
                title, sub, st = self.ext[uid].row()
            elif uid in live:
                st = ("live", "В окне")
            else:
                st = ("ok", "Готов") if d["ready"] else ("wait", "Ждёт")
            r = ui.DeviceRow(body, title, sub, st, self._row_click, checked=uid in self.selected or uid in live,
                             enabled=d["ready"] and uid not in live)
            r.uid, r.ready, r.live = uid, d["ready"] and uid not in live, uid in live
            r.pack(fill="x", pady=(0 if (i == 0 and self.dev_android) else 4, 0))
            self.rows.append(r)
        if IS_MAC and self.ios_error and not self.dev_ios:
            ui.label(body, f"iPhone по кабелю: {self.ios_error}", 12, C["muted"], wraplength=self.W - 40,
                     justify="left").pack(anchor="w", padx=12, pady=(8, 4))
        if self._iosusb_on() and self.iosusb_error and not self.dev_iosusb:
            ui.label(body, f"iPhone по кабелю (бета): {self.iosusb_error}", 12, C["muted"], wraplength=self.W - 40,
                     justify="left").pack(anchor="w", padx=12, pady=(8, 4))
        self._sig = self._row_sig()

    def _row_sig(self):
        return tuple((uid, x.row()) for uid, x in self.ext.items())

    def _row_click(self, row):
        if row.uid in self._open_ids():  # устройство уже в окне — показать это окно
            self.show_device(row.uid)
            return
        if self.busy or any(c.state == "saving" for c in self._controllers()):
            return
        if row.uid in self.selected:
            self.selected.remove(row.uid)
        else:
            self.selected.append(row.uid)
        for r in self.rows:
            r.set(checked=r.uid in self.selected or r.uid in self._open_ids())
        self.update_buttons()

    def _show_ap_row(self):
        """Строка «Ещё iPhone по Wi-Fi» — только когда Wi-Fi включён."""
        if self.ap_enabled.get():
            if not self.ap_row.winfo_ismapped():
                self.ap_row.pack(fill="x", pady=(10, 0), before=self.dev_hint)
        elif self.ap_row.winfo_ismapped():
            self.ap_row.pack_forget()

    def _ap_changed(self):
        """Переключатель «iPhone по Wi-Fi (AirPlay)»: строки приёмников появляются / пропадают из списка."""
        if not self.ap_enabled.get():
            open_slots = [int(u.split(":")[1]) for u in self.ext if u.startswith("airplay:")]
            self.ap_slots = max([1] + open_slots)
            self.selected = [u for u in self.selected if not u.startswith("airplay:")]
        self._show_ap_row()
        self.save_settings()
        self._render_rows()
        self.update_buttons()

    def _add_slot(self):
        if self.ap_slots < AP_MAX:
            self.ap_slots += 1
            self.selected.append(f"airplay:{self.ap_slots}")
            self._render_rows()
            self.update_buttons()
            self.save_settings()

    def _remove_slot(self):
        uid = f"airplay:{self.ap_slots}"
        if self.ap_slots > 1 and uid not in self.ext:
            self.ap_slots -= 1
            if uid in self.selected:
                self.selected.remove(uid)
            self._render_rows()
            self.update_buttons()
            self.save_settings()

    def refresh(self):
        if self.busy or self.searching:
            return
        self.searching = True
        self._render_rows()
        self.update_buttons()

        want_iosusb = self._iosusb_on()  # переменные Tk — читать только здесь, в главном потоке

        def work():
            res = {}
            try:
                res["android"] = list_android()
            except Exception as e:  # noqa
                res["android_err"] = str(e)
            self.root.after(0, lambda: self._android_found(res))
            if want_iosusb:
                self._iosusb_search(res)
            if IS_MAC:
                try:
                    res["ios"] = list_ios()
                except Exception as e:  # noqa
                    res["ios_err"] = str(e).splitlines()[0][:160]
                self.root.after(0, lambda: self._ios_found(res))
        threading.Thread(target=work, daemon=True).start()

    def _usb_watch(self):
        """Подключили или отключили телефон кабелем — список обновится сам, без кнопки «Обновить»."""
        adb = tool("adb")
        last = usb_signature(adb)
        while True:
            time.sleep(2)
            sig = usb_signature(adb)
            if sig != last:
                last = sig
                try:
                    self.root.after(0, self._usb_changed)
                    if IS_MAC:  # новый iPhone видно не сразу (пока не нажали «Доверять») — ещё раз позже
                        self.root.after(7000, self._usb_changed)
                except (RuntimeError, tk.TclError):
                    return  # окно закрыто

    def _usb_changed(self):
        if self.busy or self.searching:
            if not self._usb_pending:  # идёт поиск — повторить, когда закончится
                self._usb_pending = True
                self.root.after(1500, self._usb_retry)
            return
        self.refresh()

    def _usb_retry(self):
        self._usb_pending = False
        self._usb_changed()

    def _android_found(self, res):
        if not IS_MAC:
            self.searching = False
        prev = list(self.selected)
        devs = []
        for d in res.get("android", []):
            if len(d) >= 4:
                uid, title, sub, ready = d[:4]
            else:
                uid, title = d[0], d[1].split("  (")[0]
                sub, ready = d[1], "—" not in d[1]
            devs.append({"id": uid, "kind": "android", "title": title, "sub": sub, "ready": ready})
        self.dev_android = devs
        ready = [d["id"] for d in devs if d["ready"]]
        self._resume_android(set(ready))
        self._auto_open_new("android", [d["id"] for d in devs], ready)
        if not any(u in ready for u in prev) and not self._open_ids() and ready and \
                not any(u.startswith(("airplay:", "ios:", "iosusb:")) for u in prev):
            self.selected = prev + ready[:1]  # по умолчанию — первый готовый телефон
        if res.get("android_err"):
            self.status.set("Android: " + res["android_err"].splitlines()[0])
        self._render_rows()
        self.update_buttons()

    # --- iPhone по кабелю на Windows (бета)
    def _iosusb_on(self):
        return IOSUSB_PLATFORM and bool(self.iosusb_beta.get())

    def _iosusb_changed(self):
        IOSUSB_WATCH[0] = self._iosusb_on()
        self.save_settings()
        if not self._iosusb_on():
            self.dev_iosusb, self.iosusb_error = [], None
            self.selected = [u for u in self.selected if not u.startswith("iosusb:")]
            self._render_rows()
            self.update_buttons()
        else:
            self.refresh()

    def _iosusb_search(self, res):
        """Из потока поиска: спросить помощника, какие iPhone подключены кабелем."""
        import iosusb
        helper = iosusb.helper_cmd(BIN)
        if not helper:
            res["iosusb_err"] = "в этой сборке нет помощника — скачайте сборку с ним"
        else:
            try:
                res["iosusb"] = iosusb.list_devices(helper, os.path.join(LOG_DIR, "iosusb_list.log"))
            except Exception as e:  # noqa
                res["iosusb_err"] = str(e).splitlines()[0][:200] if str(e) else type(e).__name__
        try:
            self.root.after(0, lambda: self._iosusb_found(res))
        except (RuntimeError, tk.TclError):
            pass

    def _iosusb_found(self, res):
        if not self._iosusb_on():
            return
        import iosusb
        self.iosusb_error = res.get("iosusb_err")
        devs = []
        for d in res.get("iosusb", []) or []:
            ready, sub = iosusb.device_row(d)
            devs.append({"id": f"iosusb:{d['udid']}", "uid": d["udid"], "kind": "iosusb",
                         "title": d.get("name") or d.get("model") or "iPhone", "sub": sub, "ready": ready})
        self.dev_iosusb = devs
        if not self.iosusb_error:
            self._auto_open_new("iosusb", [d["id"] for d in devs], [d["id"] for d in devs if d["ready"]])
        self._render_rows()
        self.update_buttons()

    def _ios_found(self, res):
        self.searching = False
        self.ios_error = res.get("ios_err")
        self.dev_ios = [{"id": f"ios:{uid}", "uid": uid, "kind": "ios", "title": name,
                         "sub": "iPhone/iPad · по кабелю", "ready": True} for uid, name in res.get("ios", [])]
        if not res.get("ios_err"):
            ios_ids = [d["id"] for d in self.dev_ios]
            self._auto_open_new("ios", ios_ids, ios_ids)
        self._render_rows()
        self.update_buttons()

    # --- группы записи
    def _replay_changed(self):
        """Длительность «последних секунд» поменяли — сразу во всех открытых окнах."""
        sec = int(self.replay_sec.get())
        for g in self._groups() + ([self.shared] if self.shared is not None else []):
            g.replay_sec = sec
        for w in self.android_wins:
            w.replay.seconds = sec
            w.b_replay.set(text=f"{sec} с")
        for p in self.panels.values():
            p.update_state()
        self.save_settings()

    def _new_group(self):
        import android_view
        g = android_view.RecordGroup(tool("ffmpeg"), default_video_dir(), None, self.limit(), APP)
        g.replay_sec = int(self.replay_sec.get())
        g.dialog_parent = self.root
        g.on_done = lambda msg, folder: (self.status.set(msg), self.update_buttons())
        return g

    def _groups(self):
        out = []
        for w in self.android_wins:
            if w.group not in out:
                out.append(w.group)
        if self.shared is not None and self.shared not in out and self.shared.extras:
            out.append(self.shared)
        return out

    def _controllers(self):
        """Что управляет записью: общая группа или (раздельно) группы Android + каждое iPhone/iPad."""
        if self.together.get():
            return self._groups()
        return self._groups() + list(self.ext.values())

    def _rec_active(self):
        return any(c.state != "idle" for c in self._controllers())

    def _sync_extras(self):
        if self.together.get():
            if self.shared is None:
                self.shared = self._new_group()
            self.shared.set_extras(list(self.ext.values()))  # новые во время записи присоединяются к ней
        elif self.shared is not None:
            self.shared.extras = []

    def _together_changed(self):
        self._together_text()
        if not self._rec_active():
            if self.together.get():
                self.shared = self._new_group()
                for w in self.android_wins:
                    w.set_group(self.shared)
            else:
                for w in self.android_wins:
                    w.set_group(self._new_group())
                self.shared = None
            self._sync_extras()
        self.save_settings()
        self.update_buttons()

    def mode_state(self):
        """Для «Все ×N» в окнах: (сколько устройств подключено сейчас, вместе?, идёт запись?).
        Отключённые кабелем (окно ещё открыто, ждёт) не считаются."""
        n = sum(1 for w in self.android_wins if w.ended is None) + sum(1 for x in self.ext.values() if x.present())
        return n, bool(self.together.get()), self._rec_active()

    def toggle_together(self):
        """То же, что переключатель «Общая запись телефонов», — из окна трансляции."""
        if self._rec_active():
            return
        self.together.set(not self.together.get())
        self._together_changed()

    # --- открыть трансляции
    def open_devices(self):
        """Открывает окна отмеченных устройств. Если трансляция уже идёт — добавляет новые к ней."""
        if self.busy:
            return
        if any(c.state == "saving" for c in self._controllers()):
            messagebox.showinfo(APP, "Сейчас сохраняется видео. Подождите немного — потом можно добавить устройство.")
            return
        live = self._open_ids()
        devs = {d["id"]: d for d in self.devices()}
        chosen = [devs[u] for u in self.selected if u in devs and devs[u]["ready"] and u not in live]
        if not chosen:
            messagebox.showwarning(APP, "Отметьте устройство в списке.")
            return
        android = [d for d in chosen if d["kind"] == "android"]
        ext = [ExtDevice(self, d) for d in chosen if d["kind"] != "android"]
        k = sum(1 for x in self.ext.values() if x.kind == "ios")
        for x in ext:  # окна iPhone/iPad: размер как у окон Android и не друг на друге
            if x.kind == "ios":
                x.engine.win_frac, x.engine.win_index = WIN_SIZES.get(self.win_size.get(), 1.0), k
                k += 1
        links = []
        if android:
            try:
                ms = int(self.max_size.get() or 0)
                br = max(1.0, float(self.bitrate.get() or 8))
            except ValueError:
                messagebox.showwarning(APP, "Проверьте числа в настройках (размер видео и битрейт).")
                return
            server, ver = find_scrcpy_server()
            if not server:
                messagebox.showerror(APP, "Не найден scrcpy-server. Переустановите Takeone.")
                return
            if not ver or int(ver.split(".")[0]) < 5:
                messagebox.showerror(APP, f"Нужен scrcpy 5.x (найден {ver or 'неизвестной версии'}).")
                return
            try:
                import android_view
            except ImportError as e:
                messagebox.showerror(APP, f"Не хватает компонента для трансляции: {e}")
                return
            links = [android_view.AndroidLink(tool("adb"), d["id"], server, ver, ms, br, self.audio.get(), LOG_DIR)
                     for d in android]
        self.save_settings()

        camera = []  # iPhone по кабелю, которым macOS не дала доступ к камере: (название, статус)

        def start_all():
            errors = []
            ok_links = []
            for ln in links:
                try:
                    ln.start()
                    ok_links.append(ln)
                except Exception as e:  # noqa
                    errors.append(f"{ln.serial}: {str(e).splitlines()[0]}")
            ok_ext = []
            for x in ext:
                try:
                    x.connect()
                    ok_ext.append(x)
                except CameraDenied as e:
                    camera.append((x.base_title, e.status))
                    x.close()
                except Exception as e:  # noqa
                    errors.append(f"{x.base_title}: {str(e).splitlines()[0][:300]}")
                    x.close()
            return ok_links, ok_ext, errors

        def done(res):
            ok_links, ok_ext, errors = res
            import android_view
            if self.android_layout is None or not self._phone_windows():
                self.android_layout = android_view.WindowLayout()  # окна телефонов (и iPhone по Wi-Fi) — рядом
            self.android_layout.arranged = False
            if ok_links:
                if self.together.get() and self.shared is None:
                    self.shared = self._new_group()
                frac = WIN_SIZES.get(self.win_size.get(), 1.0)
                for ln in ok_links:
                    group = self.shared if self.together.get() else self._new_group()
                    w = android_view.DeviceWindow(
                        self.root, ln, group, default_shots_dir(), self._android_closed, frac, APP,
                        layout=self.android_layout, sharp=self.sharp.get())
                    w.mode_hook = (self.mode_state, self.toggle_together)
                    if self.show_touches.get():
                        w.apply_touches(True)
                    if IS_MAC:  # своя иконка в Dock — клик по ней возвращает это окно
                        w.dock = DockIcon(w.title() or f"{ln.device_name} — {APP}", id(w), self.dock_events)
                    self.android_wins.append(w)
                self.android_layout.arranged = False
                for w in self.android_wins:
                    if w.dev_size:
                        w._fit_window()
            for x in ok_ext:
                self.ext[x.id] = x
                self.panels[x.id] = ExtPanel(self, x, len(self.panels))
            self._sync_extras()
            for g in self._groups():
                g.limit_mb = self.limit()
                g.refresh()
            self.selected = [u for u in self.selected if u not in self._open_ids()]
            self.status.set("")
            self._render_rows()
            if errors:
                messagebox.showerror(APP, "Не все устройства подключились:\n\n" + "\n\n".join(errors))
            if camera:
                self._camera_denied(camera)

        n = len(chosen)
        self.bg(start_all, done, None, f"Подключаю {n} {ui.plural(n, 'устройство', 'устройства', 'устройств')}…")

    def _camera_denied(self, items):
        names = ", ".join(t for t, _ in items)
        status = items[0][1]
        text = f"{names}: не открылся.\n\n{CameraDenied.TEXT.get(status, CameraDenied.TEXT['denied'])}"
        manual = ("\n\nВручную: Системные настройки → Конфиденциальность и безопасность → Камера → "
                  "включите Takeone (если он уже включён — выключите и включите снова), затем перезапустите Takeone.")
        if status == "restricted" or not mac_bundle_id():
            messagebox.showerror(APP, text + ("" if status == "restricted" else manual))
            return
        if messagebox.askyesno(APP, text + "\n\nСбросить разрешение и попробовать снова? macOS заново спросит "
                                           "про доступ к камере — нажмите «Разрешить»." + manual, icon="warning"):
            if not reset_camera_access():
                messagebox.showerror(APP, "Не получилось сбросить разрешение." + manual)
                return
            self.root.after(400, self.open_devices)  # iPhone остался отмеченным — откроется только он

    def _android_closed(self, win):
        if win in self.android_wins:
            self.android_wins.remove(win)
        dock = getattr(win, "dock", None)
        if dock is not None:
            dock.close()
        self._after_close()

    def _dock_event(self, kind, key):
        """Клик по иконке окна Android в Dock: показать это окно (и сделать Takeone активной программой)."""
        w = next((w for w in self.android_wins if id(w) == key), None)
        if w is None:
            return
        if kind == "show":
            w.bring_front()
            activate_pid(os.getpid())
        elif kind == "close":  # «Завершить» в меню иконки — закрыть это окно (спросит про запись, если идёт)
            try:
                w.close()
            except tk.TclError:
                pass

    def _phone_windows(self):
        """Открытые окна с картинкой: Android и iPhone по Wi-Fi в окне Takeone."""
        return list(self.android_wins) + [p for p in self.panels.values() if getattr(p, "video", False)]

    def _after_close(self):
        if not self._phone_windows():
            self.android_layout = None
        if not self.android_wins and not self.ext:
            self.shared = None
            if self._quitting:
                self.shutdown()
                return
        self._render_rows()
        self.update_buttons()

    def _drop_ext(self, uid):
        x = self.ext.pop(uid, None)
        p = self.panels.pop(uid, None)
        if p is not None:
            try:
                p.destroy()
            except tk.TclError:
                pass
        if x is not None:
            x.close()

    def close_ext(self, uid, parent=None):
        """Закрыть трансляцию одного iPhone/iPad (кнопка ✕ на пульте или красная кнопка окна)."""
        if uid not in self.ext:
            return
        if self._rec_active():
            messagebox.showinfo(APP, "Идёт запись. Остановите и сохраните её — потом можно закрыть окно iPhone.",
                                parent=parent or self.root)
            return
        self._drop_ext(uid)
        self._sync_extras()
        self._after_close()

    def close_all(self):
        if self._rec_active():
            return
        for uid in list(self.ext):
            self._drop_ext(uid)
        self._sync_extras()
        for w in list(self.android_wins):
            w.close()
        self._after_close()

    # --- запись (кнопки главного окна управляют всеми устройствами)
    def start_rec(self):
        if self.platform.get() == "Edit":
            return
        for c in self._controllers():
            c.start()
        self.update_buttons()

    def toggle_pause(self):
        if self.platform.get() == "Edit":
            return
        cs = self._controllers()
        want = "recording" if any(c.state == "recording" for c in cs) else "paused"
        for c in cs:
            if c.state == want:
                c.toggle_pause()
        self.update_buttons()

    def stop_rec(self, parent=None):
        """parent — окно, где нажали «Стоп»: там и спросить. Без него — главное окно (нажали в нём;
        окна трансляций могут быть свёрнуты)."""
        if self.platform.get() == "Edit":
            return
        for c in list(self._controllers()):
            if c.state in ("recording", "paused"):
                c.stop(parent=parent or self.root)
        self.update_buttons()

    def _pill_click(self):
        cs = self._controllers()
        if any(c.state == "paused" for c in cs) and not any(c.state == "recording" for c in cs):
            self.toggle_pause()
        else:
            self.start_rec()

    # --- фоновые операции, чтобы окно не зависало
    def bg(self, fn, done=None, fail=None, text=None):
        if text:
            self.status.set(text)
        self.busy = True
        self.update_buttons()

        def work():
            try:
                res, err = fn(), None
            except Exception as e:  # noqa
                res, err = None, e
            self.root.after(0, lambda: self._bg_done(res, err, done, fail))

        threading.Thread(target=work, daemon=True).start()

    def _bg_done(self, res, err, done, fail):
        self.busy = False
        if err:
            self.status.set("Ошибка: " + str(err).splitlines()[0])
            if fail:
                fail()
            messagebox.showerror(APP, str(err))
        elif done:
            done(res)
        self.update_buttons()

    def _status_text(self):
        if self.status.get():
            return self.status.get()
        if self._open_ids():
            return "● Запись, пауза и стоп — здесь, сразу для всех устройств. Звук и скриншот — в окне Android."
        return "Отметьте устройства и нажмите «Открыть трансляцию», потом «● Запись»."

    def update_buttons(self):
        b = self.busy
        plat = self.platform.get()
        live = self._open_ids()
        rec = self._rec_active()
        saving = any(c.state == "saving" for c in self._controllers())  # пока сохраняется — не добавлять
        self.tabs.set_enabled(True)
        self.tabs.set_disabled({})
        if plat == "Edit":
            self.editor.changed()
            return
        self.btn_refresh.set(enabled=not b and not self.searching)
        if bool(live) != self.btn_arrange.winfo_ismapped():
            if live:
                self.btn_arrange.pack(side="right", padx=(0, 8), before=self.btn_refresh)
            else:
                self.btn_arrange.pack_forget()
        for r in self.rows:
            r.set(enabled=not b and not saving and r.ready)
        for f in (self.f_size, self.f_rate, self.f_ap):
            f.set_enabled(not b)
        self.f_limit.set_enabled(not rec)
        self.seg_size.set_enabled(not b)
        self.tg_audio.set_enabled(not b)
        self.tg_together.set_enabled(not b and not rec)
        if self.tg_sharp:
            self.tg_sharp.set_enabled(not b)
        self.btn_more_ap.set(enabled=self.ap_slots < AP_MAX and not saving)
        if self.ap_slots > 1:
            if not self.btn_less_ap.winfo_ismapped():
                self.btn_less_ap.pack(side="left", padx=(6, 0), before=self.ap_note)
            self.btn_less_ap.set(enabled=f"airplay:{self.ap_slots}" not in self.ext and not rec)
        elif self.btn_less_ap.winfo_ismapped():
            self.btn_less_ap.pack_forget()

        devs = {d["id"]: d for d in self.devices()}
        sel = [u for u in self.selected if u in devs and devs[u]["ready"] and u not in live]
        n, k = len(sel), len(live)
        many = "запись пойдёт в одно видео без звука." if self.together.get() else "у каждого — свой файл со звуком."
        if live:
            if saving:
                hint = "Сохраняется видео — добавить устройство можно, когда сохранение закончится."
            elif n == 0:
                hint = (f"Открыто: {k}. Можно добавить ещё устройство — даже во время записи или паузы."
                        if rec else f"Открыто: {k}. Отметьте ещё устройство, чтобы добавить его.")
            elif rec and self.together.get():
                hint = (f"Добавится {n} — присоединится к идущей записи с этого момента: до него на его месте "
                        "в видео будет чёрный экран. Общая запись — без звука.")
            elif rec:
                hint = f"Добавится {n} — запись у него своя: «● Запись» в его окне."
            else:
                hint = f"Добавится {n} — всего станет {k + n}, {many}"
        else:
            hint = ("Отметьте устройства, которые нужно показать и записать." if n == 0 else
                    "Окно откроется с панелью записи." if n == 1 else
                    f"Отмечено {n} — окна откроются рядом, {many}")
        if any(u.startswith("airplay:") for u in sel):
            hint += " iPhone по Wi-Fi появится, когда вы включите на нём «Повтор экрана»."
        self.dev_hint.configure(text=hint)

        layout = ("live", bool(n)) if live else ("idle",)
        if layout != getattr(self, "_foot_layout", None):  # перекладываем, только когда вид поменялся
            self._foot_layout = layout
            for w in (self.btn_main, self.recbar, self.status_lbl):
                w.pack_forget()
            if live:
                self.recbar.pack(fill="x")
                if n:
                    self.btn_main.pack(fill="x", pady=(8, 0))
            else:
                self.btn_main.pack(fill="x")
            self.status_lbl.pack(fill="x", pady=(10, 0))
        if live:
            self._update_bar()
            if n:
                self.btn_main.set(text=(f"Добавить {n} в запись" if rec and self.together.get() else
                                        f"Добавить {n} {ui.plural(n, 'трансляцию', 'трансляции', 'трансляций')}"),
                                  enabled=not saving and not b)
        else:
            text = ("Открыть трансляцию" if n <= 1 else
                    f"Открыть {n} {ui.plural(n, 'трансляцию', 'трансляции', 'трансляций')}")
            self.btn_main.set(text=text, enabled=n > 0 and not b)
        st = self._status_text()
        if self.status_lbl.cget("text") != st:
            self.status_lbl.configure(text=st)

    def _update_bar(self):
        cs = self._controllers()
        st = [c.state for c in cs]
        t = max((c.time() for c in cs), default=0.0)
        n = len(self._open_ids())
        if "saving" in st and not any(x in ("recording", "paused") for x in st):
            self.pill.set("saving", "Сохранение", enabled=False, spin=int(time.monotonic() * 12) % 12 * 30)
        elif "recording" in st:
            self.pill.set("recording", ui.fmt_hms(t) + (f" ×{n}" if n > 1 and self.together.get() else ""),
                          blink=int(time.monotonic() * 2) % 2 == 0)
        elif "paused" in st:
            self.pill.set("paused", ui.fmt_hms(t))
        else:
            ready = any(c.ready() for c in cs)
            self.pill.set("idle", f"Запись ×{n}" if n > 1 and self.together.get() else "Запись", enabled=ready)
        active = any(x in ("recording", "paused") for x in st)
        self.b_pause.set("play" if ("paused" in st and "recording" not in st) else "pause", active,
                         "Продолжить  (Ctrl+P)" if "paused" in st else "Пауза  (Ctrl+P)")
        self.b_stop.set(enabled=active, tone="raised" if active else "")
        self.btn_disc.set(enabled=not active and "saving" not in st and not self.busy)

    def limit(self):
        try:
            return max(0.0, float(self.limit_mb.get().replace(",", ".") or 0))
        except ValueError:
            return 0.0

    def video_dir(self):
        return default_video_dir()

    def ffmpeg(self):
        return tool("ffmpeg")

    def _restore_geometry(self, geom):
        """Размер окна — как в прошлый раз (но не больше экрана); иначе — по высоте экрана."""
        r = self.root
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        w, h, x, y = 560, min(860, sh - 90), None, None
        m = re.match(r"(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)", geom or "")
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            x, y = int(m.group(3)), int(m.group(4))
        w, h = max(560, min(w, sw)), max(600, min(h, sh - 60))
        if x is None or not (0 <= x <= sw - 120 and 0 <= y <= sh - 120):
            x, y = max(0, (sw - w) // 2), max(0, min(40, sh - h - 60))
        r.geometry(f"{w}x{h}+{x}+{y}")

    def _geometry(self):
        try:
            if self.root.state() == "zoomed" or self.root.attributes("-fullscreen"):
                return None
        except tk.TclError:
            pass
        return self.root.geometry()

    def _touches_changed(self):
        """«Показывать касания»: сразу во всех открытых окнах Android."""
        on = self.show_touches.get()
        for w in self.android_wins:
            if w.ended is None:
                w.apply_touches(on)
        self.save_settings()

    def save_settings(self):
        save_settings({"geom": self._geometry() or load_settings().get("geom"), "platform": self.platform.get(),
                       "max_size": self.max_size.get(), "bitrate": self.bitrate.get(), "audio": self.audio.get(),
                       "ap_name": self.ap_name.get(), "limit_mb": self.limit_mb.get(),
                       "win_size": self.win_size.get(), "together": self.together.get(),
                       "sharp": self.sharp.get(), "more_open": self.more_open,
                       "replay_sec": self.replay_sec.get(), "ap_window": self.ap_window.get(),
                       "show_touches": self.show_touches.get(), "iosusb_beta": self.iosusb_beta.get(),
                       "ap_enabled": self.ap_enabled.get(),
                       "edit_speed": self.editor.speed.get() if getattr(self, "editor", None) else self.edit_speed})

    # --- таймер
    UNPLUG_CLOSE_SEC = 10

    def _watch_unplugged(self):
        """Вынули кабель и не вернули за 10 с — окно этого устройства закрывается само
        (пока идёт запись с ним — ждём её конца: его кусок ещё нужен)."""
        now = time.monotonic()
        rec = self._rec_active() or any(c.state == "saving" for c in self._controllers())
        for w in list(self.android_wins):
            if w.ended is None or getattr(w, "_reconnecting", False):
                w._gone_since = None
                continue
            since = getattr(w, "_gone_since", None) or now
            w._gone_since = since
            if now - since >= self.UNPLUG_CLOSE_SEC and w.group.state == "idle":
                self.status.set(f"{w.link.device_name} отключён — окно закрыто")
                w.close()
        for uid, x in list(self.ext.items()):
            ls = getattr(x.engine, "lost_since", None)
            if x.kind in ("ios", "iosusb") and getattr(x.engine, "lost", False) and ls and \
                    now - ls >= self.UNPLUG_CLOSE_SEC and not rec:
                self.status.set(f"{x.label} отключён — окно закрыто")
                self._drop_ext(uid)

    def _resume_android(self, ready_ids):
        """Тот же телефон снова подключили кабелем — трансляция сама продолжается в том же окне."""
        for w in self.android_wins:
            if w.ended is not None and not getattr(w, "_reconnecting", False) and w.link.serial in ready_ids:
                w.reconnect(note="Телефон снова подключён — трансляция продолжается")

    def _auto_open_new(self, kind, all_ids, ready_ids):
        """Новое устройство подключили кабелем, пока открыты трансляции, — открыть его трансляцию сразу.
        Во время записи — не открывать посреди неё: подсказка, а откроется, когда запись закончится."""
        seen = self._seen_devs.get(kind)
        self._seen_devs[kind] = set(all_ids)
        if seen is None:
            return  # первый поиск после запуска — просто запомнить, что подключено
        new = [u for u in ready_ids if u not in seen and u not in self._open_ids()]
        prefixes = ("ios:", "iosusb:")
        if kind in ("ios", "iosusb"):
            same = (lambda u, p=kind + ":": u.startswith(p))
        else:
            same = (lambda u: not u.startswith(prefixes))
        # из ожидающих убрать только вынутые снова устройства этого же вида (поиск iPhone не трогает Android)
        self._pending_open = [u for u in self._pending_open if not same(u) or u in all_ids] + \
            [u for u in new if u not in self._pending_open]
        self._open_pending()

    def _open_pending(self):
        if not self._pending_open or not (self.android_wins or self.ext):
            return
        live = self._open_ids()
        todo = [u for u in self._pending_open if u not in live]
        if not todo:
            self._pending_open = []
            return
        names = ", ".join(d["title"] for d in self.devices() if d["id"] in todo) or "Новое устройство"
        if any(c.state == "saving" for c in self._controllers()):
            # пока сохраняется видео, окна не открываются — откроется сразу после сохранения
            if self._pending_note != tuple(todo):
                self._pending_note = tuple(todo)
                self.status.set(f"Подключено: {names}. Откроется, как только сохранится видео")
            return
        if self.busy:
            return  # откроем на следующем тике
        # идёт запись — открыть сразу: при общей записи устройство присоединяется к ней с этого момента
        # (до него на его месте — чёрный экран), при раздельной — открывается со своей кнопкой записи
        joins = self._rec_active() and self.together.get()
        self._pending_open, self._pending_note = [], None
        self.selected = list(dict.fromkeys(list(self.selected) + todo))
        self.status.set(f"Подключено: {names} — " + ("открываю и добавляю в запись" if joins else "открываю трансляцию"))
        self.open_devices()

    def tick(self):
        self._watch_unplugged()
        self._open_pending()
        while True:  # клики по иконкам окон Android в Dock
            try:
                kind, key = self.dock_events.get_nowait()
            except queue.Empty:
                break
            self._dock_event(kind, key)
        # окна iPhone/iPad, закрытые пользователем (хелпер или приёмник завершился).
        # Пока идёт запись или сохранение, не трогаем: их файлы ещё нужны.
        if not self._rec_active():
            gone = [uid for uid, x in self.ext.items() if not x.alive()]
            for uid in gone:
                self._drop_ext(uid)
            if gone:
                self._sync_extras()
                self._after_close()
        for uid, x in list(self.ext.items()):
            if getattr(x.engine, "close_requested", False):  # красная кнопка окна iPhone
                x.engine.close_requested = False
                self.close_ext(uid, parent=self.panels.get(uid))
        self._ticks = getattr(self, "_ticks", 0) + 1
        for p in list(self.panels.values()):
            try:
                p.update_state()
                if self._ticks % 2 == 0:
                    p.follow()
            except tk.TclError:
                pass
        if self.ext and self._row_sig() != self._sig:
            self._render_rows()  # iPhone подключился по Wi-Fi — показать его имя
        cs = self._controllers()
        gs = tuple(c.state for c in cs)
        if gs != getattr(self, "_states", None):
            self._states = gs
            self.update_buttons()
        elif self._open_ids() and self.platform.get() == "Phones":
            self._update_bar()
        for g in self._groups():
            if g.state == "idle":
                g.limit_mb = self.limit()
        self.root.after(300, self.tick)

    def on_close(self):
        if self.busy:
            return
        if self._rec_active():
            messagebox.showinfo(APP, "Идёт запись. Остановите и сохраните её, потом закройте Takeone.")
            return
        for uid in list(self.ext):
            self._drop_ext(uid)
        if self.android_wins:
            self._quitting = True
            for w in list(self.android_wins):
                w.close()
            return
        self.shutdown()

    def shutdown(self):
        try:
            self.save_settings()
        except Exception:  # noqa
            pass
        closing = [(x, x.close()) for x in list(self.ext.values())]
        import android_view
        end = time.monotonic() + 6
        for x, t in closing:
            if x.kind == "iosusb" and t is not None:
                t.join(max(0.1, end - time.monotonic()))
        for t in android_view.STOPPING:  # вернуть телефонам их настройки (показ касаний) до выхода
            t.join(max(0.1, end - time.monotonic()))
        self.root.destroy()


_MAC_ACTIVITY = []  # пока Takeone открыт, macOS не «усыпляет» его (App Nap)


def no_app_nap():
    """macOS усыпляет приложение, чьи окна свёрнуты или закрыты другими (App Nap): таймеры и приём
    данных замедляются, и после долго свёрнутого окна трансляция зависает. Отключаем это на всё время
    работы Takeone. Сон самого Mac при простое не запрещаем."""
    try:
        import Foundation
        info = Foundation.NSProcessInfo.processInfo()
        opts = getattr(Foundation, "NSActivityUserInitiatedAllowingIdleSystemSleep", 0x00FFFFFF & ~(1 << 20))
        _MAC_ACTIVITY.append(info.beginActivityWithOptions_reason_(
            opts, "Takeone показывает и записывает экран телефона"))
    except Exception:  # noqa
        pass


def main():
    crashlog.start(LOG_DIR, VERSION)  # первым делом: если Takeone закроется сам — будет видно почему
    if IS_WIN:  # свёрнутое надолго окно — Windows не должна притормаживать приём кадров
        try:
            import iosusb
            iosusb.no_power_throttling()
        except Exception:  # noqa
            pass
    if IS_MAC:
        no_app_nap()
    root = tk.Tk()
    crashlog.watch_tk(root)
    App(root)
    root.mainloop()
    crashlog.clean_exit()


if __name__ == "__main__":
    main()
