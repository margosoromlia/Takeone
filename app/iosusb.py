"""iPhone по кабелю на Windows (бета): без приложения на iPhone, через «Режим разработчика» (iOS 27+).

Как устроено:
  • помощник ios_usb (отдельный процесс, см. iosusb_helper.py) поднимает туннель к iPhone и отдаёт
    поток экрана на http://127.0.0.1:<порт>: кадры HEVC (/stream.bin), звук PCM (/audio.bin);
  • здесь кадры принимаются (StreamReceiver), показываются в окне Takeone и, пока идёт запись,
    складываются как есть (без перекодирования) в MKV-файлы — «куски» (segments);
  • при сохранении ffmpeg собирает из кусков видео H.264: iPhone присылает кадр только когда
    картинка меняется, поэтому между кадрами (и до конца записи) держится последний кадр.

Две особенности потока, которые здесь учтены (их описывает pymobiledevice3 и его просмотрщик):
  • кадр кодируется с запасом до кратного 16 — лишние полосы справа/снизу обрезаются по размеру экрана;
  • при быстром движении iPhone иногда уменьшает картинку в левый верхний угол, а остальное заливает
    серым («схлопывание»). Окно растягивает этот угол обратно; при сохранении такие кадры
    исправляются так же (fix_collapse).
"""
import base64
import collections
import json
import os
import plistlib
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

IS_WIN = sys.platform.startswith("win")
NOWIN = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW: без чёрного окна консоли
MIN_IOS = 27

EXIT_ERROR, EXIT_GONE, EXIT_NEED_MOUNT, EXIT_OLD_IOS, EXIT_NO_USBMUX = 2, 3, 4, 5, 6


# ----------------------------------------------------------------- где помощник
def helper_cmd(bin_dir):
    """Команда запуска помощника или None (в этой сборке его нет).
    Для разработки: TAKEONE_IOSUSB_HELPER='["python", "путь/iosusb_helper.py"]'."""
    env = os.environ.get("TAKEONE_IOSUSB_HELPER")
    if env:
        try:
            cmd = json.loads(env)
            if isinstance(cmd, list) and cmd:
                return [str(c) for c in cmd]
        except ValueError:
            pass
    exe = os.path.join(bin_dir, "ios_usb", "ios_usb.exe" if IS_WIN else "ios_usb")
    return [exe] if os.path.isfile(exe) else None


def _helper_env():
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def no_power_throttling():
    """Windows: не притормаживать этот процесс, когда его окно свёрнуто или он «в фоне» (EcoQoS /
    Power Throttling на ноутбуке). Иначе за долгое время свёрнутого окна приём кадров и туннель к iPhone
    замедляются настолько, что iPhone прекращает показ."""
    if not IS_WIN:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class _State(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetProcessInformation.restype = wintypes.BOOL
        for mask in (0x1 | 0x4, 0x1):  # скорость выполнения (+ точность таймеров — с Windows 11)
            st = _State(1, mask, 0)
            if k32.SetProcessInformation(k32.GetCurrentProcess(), 4, ctypes.byref(st), ctypes.sizeof(st)):
                return True
    except Exception:  # noqa
        pass
    return False


def norm_udid(u):
    return (u or "").replace("-", "").upper()


# ----------------------------------------------------------------- usbmux: что подключено кабелем
def _recv_all(s, n):
    buf = b""
    while len(buf) < n:
        part = s.recv(n - len(buf))
        if not part:
            raise OSError("usbmuxd закрыл соединение")
        buf += part
    return buf


def usbmux_udids(timeout=2.0):
    """UDID iPhone/iPad, подключённых кабелем, — напрямую у службы Apple Mobile Device (дёшево, без
    помощника: можно спрашивать каждую секунду). None — службы нет или она не ответила."""
    try:
        if IS_WIN or not hasattr(socket, "AF_UNIX"):
            s = socket.create_connection(("127.0.0.1", 27015), timeout=timeout)
        else:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect("/var/run/usbmuxd")
    except OSError:
        return None
    try:
        body = plistlib.dumps({"MessageType": "ListDevices", "ClientVersionString": "Takeone",
                               "ProgName": "Takeone", "kLibUSBMuxVersion": 3})
        s.sendall(struct.pack("<IIII", 16 + len(body), 1, 8, 1) + body)
        size = struct.unpack("<I", _recv_all(s, 16)[:4])[0]
        resp = plistlib.loads(_recv_all(s, size - 16))
        out = []
        for d in resp.get("DeviceList", []) or []:
            p = d.get("Properties", {}) or {}
            if p.get("ConnectionType") == "USB" and p.get("SerialNumber"):
                out.append(str(p["SerialNumber"]))
        return out
    except Exception:  # noqa — служба ответила не так — считаем, что не знаем
        return None
    finally:
        try:
            s.close()
        except OSError:
            pass


def list_devices(helper, log_path=None, timeout=40):
    """Подключённые кабелем iPhone/iPad с именем, версией iOS и «Режимом разработчика».
    [{udid, name, model, version, devmode, trusted}] или RuntimeError с понятной причиной."""
    cmd = list(helper) + ["list"] + (["--log", log_path] if log_path else [])
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, creationflags=NOWIN, stdin=subprocess.DEVNULL, env=_helper_env())
    for line in reversed((r.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line).get("devices", [])
        if line == "no-usbmux":
            raise RuntimeError("не запущена служба Apple Mobile Device — установите Apple Mobile Device Support")
        if line.startswith("error"):
            raise RuntimeError(line[5:].strip()[:200])
    raise RuntimeError(f"помощник не ответил (код {r.returncode})")


def device_row(d):
    """(готов ли, подпись) для строки списка."""
    v = d.get("version") or ""
    model = d.get("model") or "iPhone"
    if not d.get("trusted"):
        return True, "по кабелю (бета) · разблокируйте iPhone и нажмите «Доверять», если спросит"
    major = 0
    try:
        major = int(v.split(".")[0])
    except ValueError:
        pass
    if major and major < MIN_IOS:
        return False, f"{model} · iOS {v} — нужна iOS {MIN_IOS} или новее"
    if d.get("devmode") is False:
        return False, f"{model} · включите «Режим разработчика»: Настройки → Конфиденциальность и безопасность"
    return True, f"{model} · iOS {v} · по кабелю (бета)"


# ----------------------------------------------------------------- MKV: HEVC + PCM как есть
def _el(eid, payload):
    return eid + b"\x01" + len(payload).to_bytes(7, "big") + payload


def _uint(eid, v):
    return _el(eid, int(v).to_bytes(max(1, (int(v).bit_length() + 7) // 8), "big"))


def _str(eid, s):
    return _el(eid, s.encode())


class HevcMkv:
    """Потоковый Matroska: дорожка 1 — HEVC (кадры длина+NAL, как прислал iPhone), дорожка 2 — PCM
    48 кГц стерео. Кластеры раз в секунду — при сбое теряется не больше секунды."""

    def __init__(self, path, hvcc, width, height):
        self.f = open(path, "wb")
        self.lock = threading.Lock()
        self.f.write(_el(b"\x1A\x45\xDF\xA3",
                         _uint(b"\x42\x86", 1) + _uint(b"\x42\xF7", 1) + _uint(b"\x42\xF2", 4) +
                         _uint(b"\x42\xF3", 8) + _str(b"\x42\x82", "matroska") +
                         _uint(b"\x42\x87", 4) + _uint(b"\x42\x85", 2)))
        self.f.write(b"\x18\x53\x80\x67\x01\xFF\xFF\xFF\xFF\xFF\xFF\xFF")  # Segment неизвестной длины
        self.f.write(_el(b"\x15\x49\xA9\x66", _uint(b"\x2A\xD7\xB1", 1_000_000) +
                         _str(b"\x4D\x80", "Takeone") + _str(b"\x57\x41", "Takeone")))
        video = _el(b"\xAE", _uint(b"\xD7", 1) + _uint(b"\x73\xC5", 1) + _uint(b"\x83", 1) +
                    _uint(b"\x9C", 0) + _str(b"\x86", "V_MPEGH/ISO/HEVC") + _el(b"\x63\xA2", hvcc) +
                    _el(b"\xE0", _uint(b"\xB0", width) + _uint(b"\xBA", height)))
        audio = _el(b"\xAE", _uint(b"\xD7", 2) + _uint(b"\x73\xC5", 2) + _uint(b"\x83", 2) +
                    _uint(b"\x9C", 0) + _str(b"\x86", "A_PCM/INT/LIT") +
                    _el(b"\xE1", _el(b"\xB5", struct.pack(">d", 48000.0)) + _uint(b"\x9F", 2) +
                        _uint(b"\x62\x64", 16)))
        self.f.write(_el(b"\x16\x54\xAE\x6B", video + audio))
        self.cluster_ts = None
        self.blocks = []
        self.frames = 0
        self.audio_blocks = 0
        self.closed = False

    def _flush(self):
        if self.blocks:
            self.f.write(_el(b"\x1F\x43\xB6\x75", _uint(b"\xE7", self.cluster_ts) + b"".join(self.blocks)))
            self.f.flush()
        self.blocks = []
        self.cluster_ts = None

    def _block(self, track, ts_ms, key, payload):
        ts_ms = max(0, int(ts_ms))
        if self.cluster_ts is not None:
            rel = ts_ms - self.cluster_ts
            if rel > 1000 or rel < -30000 or (key and track == 1 and rel > 0):
                self._flush()
        if self.cluster_ts is None:
            self.cluster_ts = ts_ms
        rel = max(-32768, min(32767, ts_ms - self.cluster_ts))
        self.blocks.append(_el(b"\xA3", bytes([0x80 | track]) + struct.pack(">hB", rel, 0x80 if key else 0)
                               + payload))

    def video(self, ts_ms, key, au):
        with self.lock:
            if not self.closed:
                self._block(1, ts_ms, key, au)
                self.frames += 1

    def audio(self, ts_ms, pcm):
        with self.lock:
            if not self.closed and self.frames:
                self._block(2, ts_ms, True, pcm)
                self.audio_blocks += 1

    def close(self):
        with self.lock:
            if not self.closed:
                self.closed = True
                self._flush()
                self.f.close()


# ----------------------------------------------------------------- картинка: обрезка, «схлопывание», поворот
DET_H = 344  # высота уменьшенной копии кадра для поиска «схлопывания» (как в просмотрщике pymobiledevice3)


def content_size(fw, fh, disp):
    """Размер картинки экрана внутри кадра: кодировщик добавляет полосы до кратного 16."""
    if not disp:
        return fw, fh
    dw, dh = disp
    if dw <= 0 or dh <= 0:
        return fw, fh
    k = min(1.0, fw / dw)
    return min(fw, int(round(dw * k))), min(fh, int(round(dh * k)))


def collapse_rect(frame, np):
    """Схлопнутый кадр: (ширина, высота) угла с картинкой; обычный кадр — None.
    Признак — серая заливка (около 128,128,128) справа и снизу больше чем на 8% кадра."""
    fw, fh = frame.width, frame.height
    if not fw or not fh:
        return None
    dw = max(8, int(round(DET_H * fw / fh)))
    try:
        a = frame.reformat(width=dw, height=DET_H, format="rgb24").to_ndarray().astype(np.int16)
    except Exception:  # noqa
        return None
    gray = (np.abs(a - 128) < 6).all(axis=2)
    cols = np.nonzero(gray[::4, :].mean(axis=0) < 0.6)[0]
    rows = np.nonzero(gray[:, ::4].mean(axis=1) < 0.6)[0]
    cr = int(cols[-1]) if len(cols) else 0
    cb = int(rows[-1]) if len(rows) else 0
    cw, ch = int(round(cr / dw * fw)), int(round(cb / DET_H * fh))
    if fw * 0.2 < cw < fw * 0.92 and fh * 0.2 < ch < fh * 0.92:
        return cw, ch
    return None


def effective_rotation(fw, fh, disp, rot):
    """Поворот по часовой (0/90/180/270), который ставит кадр прямо. Как в просмотрщике: только пока
    кадры идут в «родной» ориентации экрана (iPhone сам перерисовывает — тогда поворачивать не надо)."""
    if not rot or not disp:
        return 0
    dw, dh = disp
    if (fw > fh) != (dw > dh):
        return 0
    return int(rot) % 360


def render(frame, target, disp, rot, np):
    """Кадр → PIL-картинка размера target (уже в повёрнутом виде) или полного размера (target=None)."""
    from PIL import Image
    fw, fh = frame.width, frame.height
    cw, ch = content_size(fw, fh, disp)
    col = collapse_rect(frame, np) if np is not None else None
    sw, sh = col if col else (cw, ch)
    r = effective_rotation(fw, fh, disp, rot)
    if target is None:
        uw, uh = cw, ch
    else:
        tw, th = target
        uw, uh = (th, tw) if r in (90, 270) else (tw, th)
    uw, uh = max(2, int(uw)), max(2, int(uh))
    full_w = max(2, int(round(fw * uw / max(1, sw))))
    full_h = max(2, int(round(fh * uh / max(1, sh))))
    img = frame.to_image(width=full_w, height=full_h)
    if (full_w, full_h) != (uw, uh):
        img = img.crop((0, 0, uw, uh))
    if r == 90:
        img = img.transpose(Image.Transpose.ROTATE_270)
    elif r == 180:
        img = img.transpose(Image.Transpose.ROTATE_180)
    elif r == 270:
        img = img.transpose(Image.Transpose.ROTATE_90)
    return img, col is not None


# ----------------------------------------------------------------- приём потока от помощника
class _Http:
    @staticmethod
    def open(port, path, password, timeout=8.0):
        s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        auth = base64.b64encode(f"takeone:{password}".encode()).decode()
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Basic {auth}\r\n"
                   "Connection: close\r\n\r\n").encode())
        f = s.makefile("rb")
        status = f.readline()
        parts = status.split()
        code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        headers = {}
        while True:
            line = f.readline()
            if line in (b"\r\n", b"\n", b""):
                break
            k, _, v = line.decode("latin-1").partition(":")
            headers[k.strip().lower()] = v.strip()
        return s, f, code, headers

    @staticmethod
    def chunks(f):
        while True:
            line = f.readline()
            if not line:
                return
            try:
                n = int(line.split(b";")[0].strip() or b"0", 16)
            except ValueError:
                return
            if n == 0:
                return
            data = f.read(n)
            f.readline()
            if len(data) < n:
                return
            yield data

    @classmethod
    def get(cls, port, path, password, timeout=8.0):
        s, f, code, headers = cls.open(port, path, password, timeout)
        try:
            if headers.get("transfer-encoding", "").lower() == "chunked":
                body = b"".join(cls.chunks(f))
            else:
                n = int(headers.get("content-length", "0") or 0)
                body = f.read(n) if n else f.read()
            return code, body
        finally:
            try:
                s.close()
            except OSError:
                pass


class StreamReceiver:
    """Приём потока экрана: показ в окне (API как у airplay_rtp.RtpH264Receiver: latest, snapshot,
    target, size, last_frame) и запись кусков MKV, пока идёт запись."""

    def __init__(self, tmpdir, log=None):
        import av
        try:
            import numpy as np
        except ImportError:  # без numpy — без поиска «схлопывания» в окне
            np = None
        self.av, self.np = av, np
        self.tmpdir = tmpdir
        self.log = log or (lambda *a: None)
        self.lock = threading.Lock()
        self.frame = None
        self.image = None
        self.seq = 0
        self.size = None            # (ш, в) картинки экрана — уже с учётом поворота
        self.target = None          # размер окна, под который готовить картинку
        self.last_frame = 0.0
        self.online = False         # поток идёт (помощник отдаёт кадры)
        self.device_silent = False  # iPhone перестал отвечать (не путать со статичным экраном)
        self.collapsed_frames = 0
        self.port = self.password = None
        self._gen = 0               # номер подключения: старые потоки сами заканчиваются
        self.config = None          # {"hvcc": bytes, "display": (w, h), "rotation": deg}
        self.rotation = 0
        self._dec_q = collections.deque()
        self._dec_ev = threading.Event()
        self._need_key = True
        # запись
        self.rec_on = False
        self.seg = None             # открытый кусок: dict(path, mkv, t0, end, rot, disp, collapse)
        self.segments = []          # закрытые куски
        self._seg_lock = threading.Lock()
        self._last_pli = 0.0
        self._audio_t = None        # время следующего отсчёта звука (для ровных меток)
        self.audio_player = None
        # метки времени iPhone (RTP): по ним запись идёт ровно, даже если кадры доходят неравномерно
        self.ts_port = None
        self.rate = None            # частота меток (кадров за секунду считается по ней), узнаётся сама
        self._ts_raw = self._ts_ext = None
        self._rate_ref = None
        # показ: декодируются все кадры, а картинка для окна готовится только для последнего
        self._render_ev = threading.Event()
        self._st = {"au": 0, "dec": 0, "ren": 0, "dec_s": 0.0, "ren_s": 0.0, "qmax": 0, "skips": 0,
                    "t": time.monotonic()}
        self.running = True
        threading.Thread(target=self._decode_loop, daemon=True).start()
        threading.Thread(target=self._render_loop, daemon=True).start()

    # --- подключение
    def attach(self, port, password, ts_port=None):
        """Помощник поднял сервер — начать приём (видео и звук)."""
        with self.lock:
            self._gen += 1
            gen = self._gen
            self.port, self.password, self.ts_port = port, password, ts_port
            self._ts_raw = self._ts_ext = None  # у нового сеанса — свой отсчёт меток
            self._rate_ref = None
            self.device_silent = False
        threading.Thread(target=self._video_loop, args=(gen,), daemon=True).start()
        threading.Thread(target=self._audio_loop, args=(gen,), daemon=True).start()

    def detach(self):
        """Помощник закрылся (кабель вынули, iPhone заблокировали надолго и т. п.)."""
        with self.lock:
            self._gen += 1
            self.online = False
        self._close_segment()

    def request_key(self, force=False):
        """Попросить у iPhone опорный кадр (с него можно начать кусок записи)."""
        now = time.monotonic()
        if not force and now - self._last_pli < 1.0:
            return
        self._last_pli = now
        port, pw = self.port, self.password
        if not port:
            return

        def go():
            try:
                _Http.get(port, "/pli", pw, timeout=3)
            except Exception:  # noqa
                pass
        threading.Thread(target=go, daemon=True).start()

    def _fetch_config(self, gen):
        """/codec: hvcC и размер экрана. Сервер отвечает 503, пока поток не поднялся."""
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and gen == self._gen and self.running:
            try:
                code, body = _Http.get(self.port, "/codec", self.password, timeout=10)
                if code == 200 and body:
                    return json.loads(body)
            except (OSError, ValueError):
                pass
            time.sleep(0.5)
        return None

    def _apply_config(self, cfg):
        hvcc = base64.b64decode(cfg.get("description") or "")
        d = cfg.get("display") or {}
        disp = (int(d.get("width") or 0), int(d.get("height") or 0)) if d else None
        rot = d.get("rotation") if isinstance(d, dict) else None
        old = self.config
        self.config = {"hvcc": hvcc, "display": disp if disp and disp[0] > 0 else None}
        if rot is not None:
            self.rotation = int(rot) % 360
        changed = old is None or old["hvcc"] != hvcc or old["display"] != self.config["display"]
        if changed:
            self._close_segment()  # новый формат — новый кусок записи
            self._dec_q.append(("config", hvcc))
            self._dec_ev.set()

    def _video_loop(self, gen):
        cfg = self._fetch_config(gen)
        if cfg is None:
            if gen == self._gen:
                self.log("iosusb: /codec не ответил")
            return
        self._apply_config(cfg)
        if self.ts_port:
            got = self._ts_stream(gen)
            if got or gen != self._gen or not self.running:
                return
            self.log("iosusb: поток с метками времени не пошёл — беру кадры по HTTP")
        try:
            s, f, code, headers = _Http.open(self.port, "/stream.bin", self.password, timeout=15)
        except OSError as e:
            self.log(f"iosusb: /stream.bin: {e}")
            return
        if code != 200:
            self.log(f"iosusb: /stream.bin ответил {code}")
            s.close()
            return
        s.settimeout(None)
        self._stream_started(gen)
        buf = bytearray()
        try:
            for chunk in _Http.chunks(f):
                if gen != self._gen or not self.running:
                    break
                buf += chunk
                while len(buf) >= 5:
                    n = int.from_bytes(buf[:4], "big")
                    if len(buf) < 4 + n:
                        break
                    kind, payload = buf[4], bytes(buf[5:4 + n])
                    del buf[:4 + n]
                    self._message(kind, payload)
        except OSError:
            pass
        finally:
            try:
                s.close()
            except OSError:
                pass
            if gen == self._gen:
                self.online = False
                self._close_segment()

    def _ts_stream(self, gen):
        """Кадры с метками времени iPhone (отдельный порт помощника). Возвращает, пришло ли хоть что-то."""
        try:
            s = socket.create_connection(("127.0.0.1", self.ts_port), timeout=10)
        except OSError as e:
            self.log(f"iosusb: ts-поток: {e}")
            return False
        got = False
        try:
            s.sendall((self.password + "\n").encode())
            s.settimeout(None)
            f = s.makefile("rb")
            self._stream_started(gen)
            while gen == self._gen and self.running:
                head = f.read(9)
                if len(head) < 9:
                    break
                ts = int.from_bytes(head[:4], "big")
                n = int.from_bytes(head[4:8], "big")
                body = f.read(n - 1) if n > 1 else b""
                if n > 1 and len(body) < n - 1:
                    break
                got = True
                self._message(head[8], body, ts)
        except OSError:
            pass
        finally:
            try:
                s.close()
            except OSError:
                pass
            if gen == self._gen and got:
                self.online = False
                self._close_segment()
        return got

    def _stream_started(self, gen):
        self.online = True
        if self.rec_on:
            self.request_key(force=True)
        seq0 = self.seq

        def nudge():  # картинки нет 2 с после подключения — ещё раз попросить опорный кадр
            for _ in range(3):
                time.sleep(2.0)
                if gen != self._gen or self.seq != seq0:
                    return
                self.request_key(force=True)
        threading.Thread(target=nudge, daemon=True).start()

    def _extend_ts(self, ts):
        """32-битная метка → непрерывная (переход через ноль) + оценка частоты меток."""
        if self._ts_raw is None:
            ext = ts
        else:
            d = (ts - self._ts_raw) & 0xFFFFFFFF
            if d >= 0x80000000:
                d -= 0x100000000
            ext = self._ts_ext + d
        self._ts_raw, self._ts_ext = ts, ext
        now = time.monotonic()
        ref = self._rate_ref
        if ref is None or ext < ref[0]:
            self._rate_ref = (ext, now)
        elif self.rate is None and now - ref[1] >= 3.0:
            r = (ext - ref[0]) / (now - ref[1])
            for cand in (24000, 48000, 90000, 30000, 60000, 1000):
                if abs(r - cand) <= cand * 0.08:
                    self.rate = cand
                    self.log(f"iosusb: частота меток {cand} (измерено {r:.0f})")
                    break
            else:
                self._rate_ref = (ext, now)  # не похоже ни на что — мерить заново
        return ext

    def _message(self, kind, payload, ts=None):
        if kind in (0, 1, 2):
            key = kind != 1
            ext = self._extend_ts(ts) if ts is not None else None
            self._st["au"] += 1
            self._record(key, payload, ext)
            if kind == 2:
                self._dec_q.append(("reset", None))
            q = len(self._dec_q)
            self._st["qmax"] = max(self._st["qmax"], q)
            if q > 30:  # не успеваем декодировать (>0,5 с отставания) — догнать с ближайшего опорного кадра
                self._dec_q.clear()
                self._need_key = True
                self._st["skips"] += 1
                self.request_key()
            self._dec_q.append(("au", (key, payload)))
            self._dec_ev.set()
        elif kind == 3:
            try:
                self._apply_config(json.loads(payload))
            except ValueError:
                pass
        elif kind == 4:
            try:
                rot = int(json.loads(payload).get("rotation") or 0) % 360
            except (ValueError, AttributeError):
                return
            if rot != self.rotation:
                self.rotation = rot
                self._close_segment()  # кусок записи — в одной ориентации
                if self.rec_on:
                    self.request_key(force=True)
        elif kind == 5:
            try:
                st = json.loads(payload)
            except ValueError:
                return
            self.device_silent = not st.get("online", True)

    # --- показ
    def _decode_loop(self):
        ctx = None
        while self.running:
            if not self._dec_q:
                self._dec_ev.wait(0.5)
                self._dec_ev.clear()
                continue
            item, data = self._dec_q.popleft()
            if item in ("config", "reset"):
                hvcc = data if item == "config" else (self.config or {}).get("hvcc")
                ctx = None
                if hvcc:
                    try:
                        ctx = self.av.CodecContext.create("hevc", "r")
                        ctx.extradata = hvcc
                        try:
                            ctx.thread_type = "SLICE"  # без задержки на кадр
                        except Exception:  # noqa
                            pass
                    except Exception as e:  # noqa
                        self.log(f"iosusb: декодер: {e}")
                        ctx = None
                self._need_key = True
                continue
            key, au = data
            if ctx is None:
                continue
            if self._need_key and not key:
                continue
            self._need_key = False
            t0 = time.perf_counter()
            try:
                frames = ctx.decode(self.av.Packet(au))
            except self.av.error.FFmpegError:
                self._need_key = True
                continue
            self._st["dec_s"] += time.perf_counter() - t0
            for f in frames:
                self._st["dec"] += 1
                self._show(f)
            self._stats()

    def _stats(self):
        """Раз в 10 с — в журнал: сколько кадров пришло, декодировано, показано и сколько это стоит.
        По этим строкам видно, где тормозит: в помощнике (мало «пришло») или в Takeone."""
        st = self._st
        dt = time.monotonic() - st["t"]
        if dt < 10:
            return
        if st["au"]:
            self.log(f"поток: пришло {st['au'] / dt:.0f} к/с, декод {st['dec'] / dt:.0f} к/с "
                     f"({st['dec_s'] * 1000 / max(1, st['dec']):.1f} мс), показано {st['ren'] / dt:.0f} к/с "
                     f"({st['ren_s'] * 1000 / max(1, st['ren']):.1f} мс), очередь до {st['qmax']}, "
                     f"пропусков {st['skips']}, метки {'да' if self.rate else 'нет'}")
        self._st = {"au": 0, "dec": 0, "ren": 0, "dec_s": 0.0, "ren_s": 0.0, "qmax": 0, "skips": 0,
                    "t": time.monotonic()}

    def _show(self, f):
        """Из потока декодирования: запомнить последний кадр (картинку для окна готовит _render_loop)."""
        cfg = self.config or {}
        disp, rot = cfg.get("display"), self.rotation
        cw, ch = content_size(f.width, f.height, disp)
        r = effective_rotation(f.width, f.height, disp, rot)
        size = (ch, cw) if r in (90, 270) else (cw, ch)
        with self.lock:
            self.frame, self.size = f, size
            self.last_frame = time.monotonic()
        self._render_ev.set()

    def _render_loop(self):
        """Картинка для окна — только из последнего кадра: если кадры идут быстрее, чем их успевают
        уменьшить и показать, промежуточные пропускаются (в запись они всё равно попадают)."""
        last_f, last_target = None, None
        while self.running:
            self._render_ev.wait(0.1)
            self._render_ev.clear()
            with self.lock:
                f = self.frame
            target = self.target
            if f is None or (f is last_f and target == last_target):
                continue
            last_f, last_target = f, target
            cfg = self.config or {}
            img, collapsed = None, False
            if target:
                t0 = time.perf_counter()
                try:
                    img, collapsed = render(f, target, cfg.get("display"), self.rotation, self.np)
                except Exception:  # noqa
                    img = None
                self._st["ren_s"] += time.perf_counter() - t0
                self._st["ren"] += 1
            if collapsed:
                self.collapsed_frames += 1
                with self._seg_lock:
                    if self.seg is not None:
                        self.seg["collapse"] += 1
            with self.lock:
                self.image = img
                self.seq += 1

    def latest(self):
        with self.lock:
            return self.image, self.seq, self.size

    def snapshot(self):
        with self.lock:
            f = self.frame
        if f is None:
            return None
        cfg = self.config or {}
        try:
            return render(f, None, cfg.get("display"), self.rotation, self.np)[0]
        except Exception:  # noqa
            return f.to_image()

    # --- звук
    def _audio_loop(self, gen):
        time.sleep(1.0)
        try:
            dec = EldDecoder()
        except Exception as e:  # noqa
            self.log(f"iosusb: звук: декодер не создан: {e}")
            return
        errors, sample = 0, []
        while gen == self._gen and self.running:
            try:
                s, f, code, _ = _Http.open(self.port, "/audio.bin", self.password, timeout=15)
            except OSError:
                time.sleep(2)
                continue
            if code != 200:
                s.close()
                self.log(f"iosusb: звук недоступен ({code})")
                return
            s.settimeout(None)
            buf = bytearray()
            try:
                for chunk in _Http.chunks(f):
                    if gen != self._gen or not self.running:
                        break
                    buf += chunk
                    while len(buf) >= 4:
                        n = int.from_bytes(buf[:4], "big")
                        if len(buf) < 4 + n:
                            break
                        au = bytes(buf[4:4 + n])
                        del buf[:4 + n]
                        if len(sample) < 300:  # первые пакеты — в журнал: если звук «битый», по ним видно почему
                            sample.append(au)
                            if len(sample) == 300:
                                self._save_audio_sample(sample)
                        try:
                            pcm = dec.decode(au)
                            errors = 0
                        except Exception as e:  # noqa
                            errors += 1
                            if errors in (1, 50):
                                self.log(f"iosusb: звук не декодируется: {e}")
                            if errors >= 200:
                                self.log("iosusb: звук отключён — пакеты не декодируются")
                                return
                            continue
                        self._audio(pcm)
            except OSError:
                pass
            finally:
                try:
                    s.close()
                except OSError:
                    pass
            return

    def _save_audio_sample(self, aus):
        path = getattr(self, "audio_sample_path", None)
        if not path:
            return
        try:
            with open(path, "wb") as f:
                for au in aus:
                    f.write(len(au).to_bytes(4, "big") + au)
        except OSError:
            pass

    def _audio(self, pcm):
        if not pcm:
            return
        p = self.audio_player
        if p is not None:
            try:
                p.push_pcm(pcm)
            except Exception:  # noqa
                pass
        with self._seg_lock:
            seg = self.seg
            if seg is None:
                self._audio_t = None
                return
            now = time.time()
            t = self._audio_t
            if t is None or abs(now - t) > 0.15:  # первый кусок или сбой — по часам компьютера
                t = now
            seg["mkv"].audio((t - seg["t0"]) * 1000, pcm)
            seg["audio"] = True
            self._audio_t = t + len(pcm) / 4 / 48000

    # --- запись
    def set_recording(self, on):
        self.rec_on = on
        if on:
            self.request_key(force=True)
        else:
            self._close_segment()

    def _record(self, key, au, ts=None):
        if not self.rec_on:
            return
        with self._seg_lock:
            seg = self.seg
            now = time.time()
            if seg is None:
                if not key:
                    self.request_key()
                    return
                cfg = self.config or {}
                if not cfg.get("hvcc"):
                    return
                disp = cfg.get("display")
                path = os.path.join(self.tmpdir, f"seg_{len(self.segments) + 1:03d}_{int(now * 1000)}.mkv")
                w, h = disp or (0, 0)
                try:
                    mkv = HevcMkv(path, cfg["hvcc"], w or 16, h or 16)
                except OSError as e:
                    self.log(f"iosusb: запись: {e}")
                    return
                seg = self.seg = {"path": path, "mkv": mkv, "t0": now, "end": now, "rot": self.rotation,
                                  "disp": disp, "collapse": 0, "audio": False, "ts0": None, "last": now}
                self._audio_t = None
            t = now
            if ts is not None and self.rate:
                # время кадра — по метке iPhone (когда снят), привязанное к первому кадру куска
                if seg["ts0"] is None:
                    seg["ts0"], seg["a0"] = ts, now
                t = seg["a0"] + (ts - seg["ts0"]) / self.rate
                if abs(t - now) > 0.4:  # метки разошлись с часами (новый сеанс, долгая задержка) — заново
                    seg["a0"] += now - t
                    t = now
            t = max(t, seg["last"] + 0.001) if seg["mkv"].frames else t
            seg["last"] = t
            seg["mkv"].video((t - seg["t0"]) * 1000, key, au)
            seg["end"] = now

    def _close_segment(self):
        with self._seg_lock:
            seg, self.seg = self.seg, None
            if seg is None:
                return
            seg["end"] = time.time()
            seg["mkv"].close()
            if seg["mkv"].frames:
                self.segments.append(seg)
            else:
                try:
                    os.remove(seg["path"])
                except OSError:
                    pass

    def all_segments(self):
        """Куски записи; открытый — с концом «сейчас»."""
        with self._seg_lock:
            out = list(self.segments)
            if self.seg is not None:
                cur = dict(self.seg)
                cur["end"] = time.time()
                out.append(cur)
            return out

    def drop_segments(self):
        with self._seg_lock:
            segs, self.segments = self.segments, []
        for s in segs:
            for p in (s["path"], s.get("fixed")):
                if p:
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def close(self):
        self.running = False
        self.detach()
        self._dec_ev.set()


# ----------------------------------------------------------------- звук: AAC-ELD → PCM
ELD_ASC = b"\xF8\xE6\x40\x00"  # AudioSpecificConfig, который присылает iPhone (из pymobiledevice3)


class EldDecoder:
    """AAC-ELD (48 кГц, стерео) → PCM s16le. Кадр у iPhone — 480 отсчётов (так выяснил pymobiledevice3),
    а флаг длины кадра в конфиге не выставлен — выставляем (frameLengthFlag, 20-й бит).
    TAKEONE_ELD_FRAME=512 — оставить как в конфиге (на случай, если звук окажется «битым»)."""

    def __init__(self):
        import av
        self.av = av
        asc = bytearray(ELD_ASC)
        if os.environ.get("TAKEONE_ELD_FRAME", "480") == "480":
            asc[2] |= 0x10
        if os.environ.get("TAKEONE_ELD_ASC"):  # для проверок без iPhone
            asc = bytearray(bytes.fromhex(os.environ["TAKEONE_ELD_ASC"]))
        self.ctx = av.CodecContext.create("aac", "r")
        self.ctx.extradata = bytes(asc)
        # FFmpeg для ELD нужны частота и каналы явно — без них на настоящем звуке iPhone он падает
        # с «Internal bug … avcodec_receive_frame()» (так же делает MirrOS, у которого звук на Windows работает)
        self.ctx.sample_rate = 48000
        try:
            self.ctx.layout = "stereo"
        except Exception:  # noqa — старый PyAV
            pass
        try:
            self.ctx.open()
        except Exception:  # noqa — откроется сам при первом пакете
            pass
        self.res = av.AudioResampler(format="s16", layout="stereo", rate=48000)

    def decode(self, au):
        out = bytearray()
        for f in self.ctx.decode(self.av.Packet(au)):
            for rf in self.res.resample(f):
                out += bytes(rf.planes[0])[: rf.samples * 4]
        return bytes(out)


# ----------------------------------------------------------------- звук в динамики компьютера
class PcmPlayer:
    """PCM 48 кГц стерео → динамики. Буфер не больше ~0,3 с (как у Android)."""
    RATE = 48000

    def __init__(self):
        import numpy as np
        import sounddevice as sd
        self.np = np
        self.buf = collections.deque()
        self.avail = 0
        self.lock = threading.Lock()
        self.muted = False
        self.priming = True
        self.stream = sd.OutputStream(samplerate=self.RATE, channels=2, dtype="int16", callback=self._cb,
                                      latency="low")
        self.stream.start()

    def push_pcm(self, pcm):
        if self.muted:
            return
        arr = self.np.frombuffer(pcm, dtype=self.np.int16).reshape(-1, 2)
        with self.lock:
            self.buf.append(arr)
            self.avail += len(arr)
            while self.avail > self.RATE * 0.3 and len(self.buf) > 1:
                self.avail -= len(self.buf.popleft())

    def _cb(self, out, frames, time_info, status):
        with self.lock:
            if self.muted:
                self.buf.clear()
                self.avail = 0
            if self.priming and self.avail < self.RATE * 0.06:
                out.fill(0)
                return
            self.priming = False
            pos = 0
            while pos < frames and self.buf:
                chunk = self.buf[0]
                n = min(frames - pos, len(chunk))
                out[pos:pos + n] = chunk[:n]
                pos += n
                if n == len(chunk):
                    self.buf.popleft()
                else:
                    self.buf[0] = chunk[n:]
                self.avail -= n
            if pos < frames:
                out[pos:].fill(0)
                self.priming = True

    def close(self):
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:  # noqa
            pass


# ----------------------------------------------------------------- исправление «схлопнутых» кадров
def fix_collapse(src, dst, disp, progress=None):
    """Перекодировать кусок: «схлопнутые» кадры растянуть обратно (как в окне), остальные — как есть.
    Метки времени и звук сохраняются. Возвращает число исправленных кадров."""
    import av
    import numpy as np
    from PIL import Image
    inp = av.open(src)
    out = av.open(dst, "w", format="matroska")
    try:
        vin = inp.streams.video[0]
        ain = inp.streams.audio[0] if inp.streams.audio else None
        vout = out.add_stream("libx264", rate=60)
        vout.width, vout.height = vin.codec_context.width, vin.codec_context.height
        vout.pix_fmt = "yuv420p"
        vout.time_base = vin.time_base
        vout.codec_context.time_base = vin.time_base
        vout.options = {"preset": "ultrafast", "crf": "14"}
        aout = out.add_stream_from_template(ain) if ain is not None else None
        fixed = 0
        streams = [vin] + ([ain] if ain is not None else [])
        for packet in inp.demux(*streams):
            if packet.stream.type == "audio":
                if packet.dts is None or aout is None:
                    continue
                packet.stream = aout
                out.mux(packet)
                continue
            for f in packet.decode():
                col = collapse_rect(f, np)
                if col:
                    cw, ch = content_size(f.width, f.height, disp)
                    img = f.to_image()
                    part = img.crop((0, 0, col[0], col[1])).resize((cw, ch), Image.Resampling.BILINEAR)
                    img.paste(part, (0, 0))
                    nf = av.VideoFrame.from_image(img).reformat(format="yuv420p")
                    nf.pts, nf.time_base = f.pts, f.time_base
                    f = nf
                    fixed += 1
                else:
                    f = f.reformat(format="yuv420p")
                try:
                    f.pict_type = av.video.frame.PictureType.NONE  # не навязывать кодировщику тип кадра
                except Exception:  # noqa
                    pass
                for p in vout.encode(f):
                    out.mux(p)
        for p in vout.encode():
            out.mux(p)
        return fixed
    finally:
        out.close()
        inp.close()


# ----------------------------------------------------------------- движок для окна Takeone
class IOSUSBEngine:
    """iPhone по кабелю на Windows: помощник + приём + запись. Интерфейс — как у AirPlayEngine
    (окно ExtPanel показывает картинку из self.rtp, кнопки записи отмечают интервалы времени,
    при сохранении ffmpeg вырезает и склеивает ровно эти куски)."""

    FPS = 60        # своя запись: iPhone присылает до ~60 к/с — сохраняем плавно
    FPS_TOGETHER = 30  # общая запись всё равно собирается в 30 к/с
    MAX_SIDE = 1920    # как «Макс. сторона» у Android: чётко и файл разумного размера

    def __init__(self, udid, title, helper, log_dir, ffmpeg, audio=True):
        self.udid, self.name = udid, title
        self.slot = "usb_" + norm_udid(udid)[-6:]
        self.helper, self.log_dir, self.ffmpeg = helper, log_dir, ffmpeg
        self.want_audio = audio
        self.rtp = None
        self.p = None
        self.tmpdir = tempfile.mkdtemp(prefix="takeone_iosusb_")
        self.intervals = []
        self.rec_from = None
        self.lost, self.lost_since = False, None
        self.fatal = None               # ошибка, после которой ждать нечего (старая iOS и т. п.)
        self.state_text = "Подключаюсь к iPhone…"
        self.close_requested = False
        self.closing = threading.Event()
        self._thread = None
        self._bad_since = None
        self._stall_restarts = 0
        self.helper_log = os.path.join(log_dir, f"iosusb_{norm_udid(udid)[-8:]}.log")
        self.events_log = os.path.join(log_dir, f"iosusb_takeone_{norm_udid(udid)[-8:]}.log")

    # --- журнал (для разбора, если что-то не так)
    def log(self, msg):
        try:
            os.makedirs(self.log_dir, exist_ok=True)
            with open(self.events_log, "a", encoding="utf-8") as f:
                f.write(time.strftime("%H:%M:%S ") + str(msg) + "\n")
        except OSError:
            pass

    # --- жизненный цикл
    def connect(self):
        if not self.helper:
            raise RuntimeError("в этой сборке Takeone нет помощника для iPhone по кабелю")
        self.rtp = StreamReceiver(self.tmpdir, log=self.log)
        self.rtp.audio_sample_path = os.path.join(self.log_dir, f"iosusb_audio_{norm_udid(self.udid)[-8:]}.bin")
        if self.want_audio:
            try:
                self.rtp.audio_player = PcmPlayer()
            except Exception as e:  # noqa — нет звуковой карты/библиотеки: без звука в динамиках
                self.log(f"звук в динамики недоступен: {e}")
        self.log(f"открываю {self.name} ({self.udid})")
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def alive(self):
        return self._thread is not None and self._thread.is_alive() and not self.closing.is_set()

    rec_alive = alive

    def client_connected(self):
        return bool(self.rtp and self.rtp.online and not self.lost)

    def client_name(self):
        return self.name

    def view_message(self, seq):
        """Текст поверх окна (пусто — показывать картинку)."""
        if self.fatal:
            return self.fatal
        if self.lost:
            return "iPhone отключён.\n\nПодключите кабель снова — трансляция продолжится в этом окне"
        rx = self.rtp
        if not seq:
            return self.state_text
        if rx is not None and rx.device_silent:
            return ("iPhone не отвечает…\n\nРазблокируйте его — Takeone переподключится сам, "
                    "закрывать окно не нужно")
        if rx is not None and not rx.online:
            return self.state_text
        return ""

    def _present(self):
        ids = usbmux_udids()
        if ids is None:
            return None
        return norm_udid(self.udid) in {norm_udid(u) for u in ids}

    def _set_lost(self, lost):
        if lost and not self.lost:
            self.lost, self.lost_since = True, time.monotonic()
            self.log("iPhone отключён")
        elif not lost and self.lost:
            self.lost, self.lost_since = False, None
            self.log("iPhone снова подключён")

    def _spawn(self, args):
        cmd = list(self.helper) + args + ["--log", self.helper_log]
        # помощник — с приоритетом выше обычного: туннель к iPhone работает на Python, и если процессор
        # занят (игра в эмуляторе, браузер), кадры начинают приходить рывками
        flags = NOWIN | (0x00008000 if IS_WIN else 0)  # ABOVE_NORMAL_PRIORITY_CLASS
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             creationflags=flags, text=True, encoding="utf-8", errors="replace", bufsize=1,
                             env=_helper_env())
        lines = collections.deque()

        def reader():
            try:
                for line in p.stdout:
                    lines.append(line.strip())
            except (OSError, ValueError):
                pass
        threading.Thread(target=reader, daemon=True).start()
        return p, lines

    def _stop_helper(self, p, timeout=8.0):
        if p is None or p.poll() is not None:
            return
        try:
            p.stdin.write("quit\n")
            p.stdin.flush()
            p.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            p.wait(timeout)  # помощник говорит iPhone «показ окончен» — иначе камера останется занятой
        except subprocess.TimeoutExpired:
            try:
                p.kill()
                p.wait(3)
            except Exception:  # noqa
                pass

    # --- поток «умер», хотя кабель на месте (iPhone уснул/заблокировался, Windows придержала процесс)
    STALL_FIRST = 20.0   # сек тишины до первого перезапуска (свои 1–3 попытки сервер делает раньше)
    STALL_MAX = 120.0    # дальше — реже, но без конца: как только iPhone разблокируют, картинка вернётся сама

    def _stalled(self):
        """Пора перезапустить помощника: iPhone ничего не присылает (даже служебных пакетов — это не
        «экран стоит», тот присылает их раз в секунду) или поток до Takeone оборвался.
        Так же делает пользователь вручную «закрыть и открыть окно» — теперь это происходит само."""
        rx = self.rtp
        now = time.monotonic()
        bad = rx.device_silent or not rx.online
        if not bad:
            if self._bad_since is not None:
                self.log("поток снова идёт")
            self._bad_since = None
            if rx.last_frame and now - rx.last_frame < 5:
                self._stall_restarts = 0
            return False
        if self._bad_since is None:
            self._bad_since = now
            self.log("iPhone молчит (ни кадров, ни служебных пакетов)" if rx.device_silent else "поток до Takeone не идёт")
        limit = min(self.STALL_MAX, self.STALL_FIRST * (2 ** self._stall_restarts))
        if now - self._bad_since < limit:
            return False
        self._stall_restarts += 1
        self.log(f"нет потока {now - self._bad_since:.0f} с — переподключаюсь к iPhone "
                 f"(попытка {self._stall_restarts})")
        self._bad_since = None
        self.state_text = ("Переподключаюсь к iPhone…\n\nЕсли он заблокирован — разблокируйте, "
                           "картинка вернётся сама")
        return True

    def _wait_present(self):
        """Ждать, пока iPhone снова подключат кабелем (или окно закроют)."""
        while not self.closing.is_set():
            pres = self._present()
            if pres or pres is None:
                self._set_lost(False)
                return True
            self._set_lost(True)
            self.closing.wait(1.0)
        return False

    def _mount(self):
        self.state_text = ("Готовлю iPhone: ставлю образ разработчика Apple.\n\n"
                           "Первый раз — до пары минут, нужен интернет")
        p, lines = self._spawn(["mount", "--udid", self.udid])
        last = ""
        while p.poll() is None and not self.closing.is_set():
            while lines:
                last = lines.popleft() or last
            time.sleep(0.2)
        if self.closing.is_set():
            self._stop_helper(p, 3)
            return False
        while lines:
            last = lines.popleft() or last
        code = p.returncode
        self.log(f"mount: код {code}, {last}")
        if code == 0:
            return True
        if code == EXIT_OLD_IOS:
            self.fatal = (f"На этом iPhone iOS {last.split()[-1] if last else 'старше 27'}.\n\n"
                          f"Показ по кабелю без приложения работает с iOS {MIN_IOS}")
        elif code == EXIT_NO_USBMUX:
            self.fatal = ("Не запущена служба Apple Mobile Device.\n\n"
                          "Установите Apple Mobile Device Support и откройте окно снова")
        else:
            err = last[5:].strip() if last.startswith("error") else last
            self.state_text = ("Не получилось поставить образ разработчика на iPhone.\n\n"
                               "Проверьте интернет. Если не поможет — откройте этот iPhone один раз в Vysor "
                               "(он поставит образ), затем снова здесь.\n\n" + (err[:200] if err else ""))
        return False

    def _run(self):
        failures = 0
        need_mount = False
        while not self.closing.is_set() and not self.fatal:
            if not self._wait_present():
                break
            if need_mount:
                if not self._mount():
                    if self.fatal:
                        break
                    failures += 1
                    self.closing.wait(min(60, 10 * failures))
                    continue
                need_mount = False
            port = _free_port()
            pw = secrets.token_urlsafe(18)
            args = ["serve", "--udid", self.udid, "--port", str(port), "--password", pw]
            if os.environ.get("TAKEONE_IOSUSB_LTRP") == "1":
                args.append("--ltrp")
            self.state_text = ("Подключаюсь к iPhone…\n\nЕсли iPhone спросит «Доверять этому компьютеру?» — "
                               "нажмите «Доверять»")
            self.log(f"serve: порт {port}")
            p, lines = self._spawn(args)
            self.p = p
            attached = False
            gone_since = None
            last = ""
            while p.poll() is None and not self.closing.is_set():
                while lines:
                    line = lines.popleft()
                    last = line or last
                    if line.startswith("status serving") and not attached:
                        attached = True
                        self.state_text = "Жду картинку с iPhone…"
                        parts = line.split()
                        ts_port = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else None
                        self.rtp.attach(port, pw, ts_port)
                        if self.rec_from is not None or self.rtp.rec_on:
                            self.rtp.request_key(force=True)
                pres = self._present()
                if pres is False:  # кабель вынули: туннель к iPhone уже не живой — начать заново, когда вернут
                    gone_since = gone_since or time.monotonic()
                    if time.monotonic() - gone_since > 1.0:
                        self._set_lost(True)
                        self.rtp.detach()
                        self._stop_helper(p, 4)
                        break
                else:
                    gone_since = None
                if attached and self._stalled():
                    self.rtp.detach()
                    self._stop_helper(p, 6)
                    break
                time.sleep(0.25)
            if self.closing.is_set():
                self.rtp.detach()
                self._stop_helper(p)
                break
            while lines:
                last = lines.popleft() or last
            code = p.returncode
            self.rtp.detach()
            self.p = None
            self.log(f"serve: код {code}, {last}")
            if code == EXIT_NEED_MOUNT:
                need_mount = True
                continue
            if code == EXIT_OLD_IOS:
                self.fatal = (f"На этом iPhone iOS {last.split()[-1] if last else 'старше 27'}.\n\n"
                              f"Показ по кабелю без приложения работает с iOS {MIN_IOS}")
                break
            if code == EXIT_NO_USBMUX:
                self.fatal = ("Не запущена служба Apple Mobile Device.\n\n"
                              "Установите Apple Mobile Device Support и откройте окно снова")
                break
            if code == EXIT_GONE or self._present() is False:
                self._set_lost(True)
                continue
            if code == 0:
                failures = 0
                self.closing.wait(1.0)
                continue
            failures += 1
            err = last[5:].strip() if last.startswith("error") else last
            if "camera or microphone" in err.lower() or "camera" in err.lower():
                self.state_text = ("На iPhone открыто приложение с камерой или микрофоном — закройте его.\n\n"
                                   "Показ экрана начнётся сам")
            else:
                self.state_text = "Не получилось подключиться к iPhone, пробую снова…\n\n" + err[:200]
            self.closing.wait(min(30, 3 * failures))
        # ошибка, после которой ждать нечего (старая iOS и т. п.): окно остаётся открытым с объяснением,
        # пока его не закроют, — иначе Takeone счёл бы его закрытым и убрал молча
        while not self.closing.is_set():
            self.closing.wait(1.0)
        self.log("движок остановлен")

    def disconnect(self):
        self.closing.set()
        p = self.p
        if p is not None:
            self._stop_helper(p)
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(12)
        if self.rtp is not None:
            if self.rtp.audio_player is not None:
                self.rtp.audio_player.close()
            self.rtp.close()
        if self.tmpdir:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            self.tmpdir = None

    # --- запись: интервалы по часам компьютера
    def start(self):
        self.intervals = []
        self.rec_from = time.time()
        if self.rtp is not None:
            self.rtp.drop_segments()
            self.rtp.set_recording(True)

    def pause(self):
        if self.rec_from is not None:
            self.intervals.append((self.rec_from, time.time()))
            self.rec_from = None

    def resume(self):
        self.rec_from = time.time()
        if self.rtp is not None:
            self.rtp.request_key(force=True)

    def stop(self):
        self.pause()
        if self.rtp is not None:
            self.rtp.set_recording(False)

    def cleanup(self):
        self.intervals = []
        self.rec_from = None
        if self.rtp is not None:
            self.rtp.drop_segments()

    def _pieces(self, fill=False, intervals=None):
        """(кусок, начало, конец, держать последний кадр) внутри интервалов записи; кусок None — чёрное
        (iPhone ещё ни разу не показал экран). fill=True (общая запись): где iPhone не транслировал —
        держится его последний кадр, чтобы видео шло в такт с остальными экранами."""
        segs = sorted(self.rtp.all_segments() if self.rtp else [], key=lambda s: s["t0"])
        pieces = []

        def gap(d):
            if d < 0.05:
                return
            if pieces and pieces[-1][0]:
                pieces[-1][3] += d
            elif pieces:
                pieces[-1][2] += d
            else:
                pieces.append([None, 0.0, d, 0.0])

        for a, b in (intervals if intervals is not None else self.intervals):
            cur = a
            for s in segs:
                st, en = max(a, s["t0"], cur), min(b, s["end"])
                if en - st >= 0.05:
                    if fill:
                        gap(st - cur)
                    elif st - cur >= 0.05 and pieces and pieces[-1][0]:
                        pieces[-1][3] += st - cur  # обрыв внутри записи — держать кадр, а не выкидывать время
                    pieces.append([s, st - s["t0"], en - s["t0"], 0.0])
                    cur = en
            if fill:
                gap(b - cur)
            elif b - cur >= 0.05 and pieces and pieces[-1][0]:
                pieces[-1][3] += b - cur
        if not any(p[0] for p in pieces):
            return []
        return [tuple(p) for p in pieces]

    def save(self, dest, fill=False, intervals=None, progress=None):
        pieces = self._pieces(fill, intervals)
        if not pieces:
            raise RuntimeError("пока шла запись, картинки с iPhone не было")
        ff = self.ffmpeg
        # «схлопнутые» кадры — сначала исправить (только в тех кусках, где они были)
        for s in {id(p[0]): p[0] for p in pieces if p[0]}.values():
            if s.get("collapse") and not s.get("fixed"):
                fixed_path = s["path"][:-4] + "_fix.mkv"
                try:
                    n = fix_collapse(s["path"], fixed_path, s.get("disp"))
                    s["fixed"] = fixed_path
                    self.log(f"исправлено схлопнутых кадров: {n} ({os.path.basename(s['path'])})")
                except Exception as e:  # noqa — не получилось — сохраняем как есть
                    self.log(f"исправление кадров не удалось: {e}")
        for s in {id(p[0]): p[0] for p in pieces if p[0]}.values():
            fw, fh = _frame_size(s.get("fixed") or s["path"])
            cw, ch = content_size(fw, fh, s.get("disp")) if fw and fh else (0, 0)
            s["crop"] = (cw, ch) if cw and ch and (cw, ch) != (fw, fh) else None
            s["rot_eff"] = effective_rotation(fw, fh, s.get("disp"), s.get("rot", 0)) if fw and fh else 0
            w, h = (cw, ch) if cw and ch else (fw or 1170, fh or 2532)
            s["out"] = (h, w) if s["rot_eff"] in (90, 270) else (w, h)
        first = next(p[0] for p in pieces if p[0])
        dw, dh = first["out"]
        k = min(1.0, self.MAX_SIDE / max(dw, dh))
        W, H = max(2, int(dw * k) & ~1), max(2, int(dh * k) & ~1)
        fps = self.FPS_TOGETHER if fill else self.FPS
        cmd = [ff, "-y", "-hide_banner", "-loglevel", "error"]
        order = []
        for p in pieces:
            if p[0] and p[0]["path"] not in [o["path"] for o in order]:
                order.append(p[0])
        for s in order:
            cmd += ["-i", s.get("fixed") or s["path"]]
        filters = []
        for fi, s in enumerate(order):
            mine = [(i, p) for i, p in enumerate(pieces) if p[0] is s]
            n = len(mine)
            crop = f"crop={s['crop'][0]}:{s['crop'][1]}:0:0," if s.get("crop") else ""
            rot = _transpose(s.get("rot_eff", 0))
            filters.append(f"[{fi}:v]{crop}{rot}fps={fps},scale={W}:{H}:force_original_aspect_ratio=decrease,"
                           f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,"
                           f"split={n}" + "".join(f"[sv{i}]" for i, _ in mine))
            if s.get("audio"):
                filters.append(f"[{fi}:a]aresample=async=1,aformat=sample_rates=48000:channel_layouts=stereo,"
                               f"asplit={n}" + "".join(f"[sa{i}]" for i, _ in mine))
            for i, (_, a, b, hold) in mine:
                d = b - a + hold
                filters.append(f"[sv{i}]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS,"
                               f"tpad=stop_mode=clone:stop_duration={d:.3f},trim=end={d:.3f},"
                               f"setpts=PTS-STARTPTS[v{i}]")
                src = (f"[sa{i}]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS," if s.get("audio")
                       else "anullsrc=r=48000:cl=stereo,")
                filters.append(src + f"apad,atrim=end={d:.3f},asetpts=PTS-STARTPTS[a{i}]")
        for i, (s, _, d, _) in enumerate(pieces):
            if s is None:
                filters.append(f"color=c=black:s={W}x{H}:r={fps}:d={d:.3f},format=yuv420p,setsar=1[v{i}]")
                filters.append(f"anullsrc=r=48000:cl=stereo,atrim=end={d:.3f},asetpts=PTS-STARTPTS[a{i}]")
        labels = "".join(f"[v{i}][a{i}]" for i in range(len(pieces)))
        filters.append(labels + f"concat=n={len(pieces)}:v=1:a=1[v][a]")
        cmd += ["-filter_complex", ";".join(filters), "-map", "[v]", "-map", "[a]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "160k"]
        if os.path.splitext(dest)[1].lower() in (".mp4", ".mov"):
            cmd += ["-movflags", "+faststart"]
        cmd.append(dest)
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           creationflags=NOWIN, timeout=6 * 3600)
        if r.returncode:
            raise RuntimeError("ffmpeg не смог собрать файл:\n" + (r.stderr or "")[-1500:])
        self.intervals = []
        return dest


def _frame_size(path):
    """Размер кадра в куске (с полосами кодировщика) или (0, 0)."""
    try:
        import av
        with av.open(path) as c:
            cc = c.streams.video[0].codec_context
            return int(cc.width or 0), int(cc.height or 0)
    except Exception:  # noqa
        return 0, 0


def _transpose(r):
    return {90: "transpose=1,", 180: "hflip,vflip,", 270: "transpose=2,"}.get(int(r or 0) % 360, "")


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()
