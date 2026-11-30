"""Картинка iPhone по Wi-Fi в окне Takeone.

UxPlay принимает «Повтор экрана» с iPhone и с опцией -vrtp пересылает видео (H.264, без перекодирования)
пакетами RTP на 127.0.0.1. Здесь они собираются обратно в кадры H.264 (RFC 6184: одиночные NAL,
STAP-A, FU-A), декодируются и отдаются окну уже нужного размера.
Запись по-прежнему делает сам UxPlay (-mp4), так что запись и картинка друг от друга не зависят.
"""
import socket
import struct
import threading
import time


def free_udp_port(start, tries=40):
    """Первый свободный UDP-порт на 127.0.0.1 начиная с start."""
    for p in range(start, start + tries * 2, 2):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    raise RuntimeError("нет свободного порта для картинки iPhone")


class RtpH264Receiver:
    START = b"\x00\x00\x00\x01"

    def __init__(self, port):
        import av
        self.av = av
        self.port = port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)  # не терять пакеты при нагрузке
        except OSError:
            pass
        self.sock.bind(("127.0.0.1", port))
        self.sock.settimeout(0.5)
        self.ctx = av.CodecContext.create("h264", "r")
        try:
            self.ctx.thread_type = "SLICE"
        except Exception:  # noqa
            pass
        self.lock = threading.Lock()
        self.frame = None          # последний кадр (av.VideoFrame) — для скриншота
        self.image = None          # он же в размере окна (PIL) — для показа
        self.seq = 0
        self.size = None           # размер видео с iPhone (ш, в)
        self.target = None         # размер окна, под который готовить картинку
        self.last_frame = 0.0      # time.monotonic() последнего кадра
        self.packets = 0
        self._au, self._ts, self._fu, self._seq = [], None, None, None
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    # --- приём
    def _loop(self):
        while self.running:
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            self.packets += 1
            try:
                self._rtp(data)
            except Exception:  # noqa — битый пакет не должен ронять приём
                self._au, self._fu = [], None

    def _rtp(self, pkt):
        if len(pkt) < 12 or pkt[0] >> 6 != 2:
            return
        cc, has_ext, has_pad = pkt[0] & 0x0F, pkt[0] & 0x10, pkt[0] & 0x20
        marker = pkt[1] & 0x80
        seq = struct.unpack(">H", pkt[2:4])[0]
        ts = struct.unpack(">I", pkt[4:8])[0]
        off = 12 + 4 * cc
        if has_ext:
            if len(pkt) < off + 4:
                return
            off += 4 + 4 * struct.unpack(">H", pkt[off + 2:off + 4])[0]
        end = len(pkt) - (pkt[-1] if has_pad else 0)
        payload = pkt[off:end]
        if self._seq is not None and seq != (self._seq + 1) & 0xFFFF:
            self._fu = None  # потерялся кусок разрезанного кадра — его не собрать
        self._seq = seq
        if not payload:
            return
        if self._ts is not None and ts != self._ts and self._au:
            self._flush()  # начался новый кадр, а метки конца не было
        self._ts = ts
        nt = payload[0] & 0x1F
        if 1 <= nt <= 23:                      # один NAL
            self._au.append(bytes(payload))
        elif nt == 24:                         # STAP-A: несколько NAL в пакете
            i = 1
            while i + 2 <= len(payload):
                n = struct.unpack(">H", payload[i:i + 2])[0]
                i += 2
                if n:
                    self._au.append(bytes(payload[i:i + n]))
                i += n
        elif nt == 28 and len(payload) >= 2:   # FU-A: NAL, разрезанный на части
            ind, hdr = payload[0], payload[1]
            if hdr & 0x80:
                self._fu = bytearray([(ind & 0xE0) | (hdr & 0x1F)]) + payload[2:]
            elif self._fu is not None:
                self._fu += payload[2:]
            if hdr & 0x40 and self._fu is not None:
                self._au.append(bytes(self._fu))
                self._fu = None
        if marker:
            self._flush()

    def _flush(self):
        nals, self._au = self._au, []
        if not nals:
            return
        data = b"".join(self.START + n for n in nals)
        try:
            frames = self.ctx.decode(self.av.Packet(data))
        except self.av.error.FFmpegError:
            return
        for f in frames:
            target = self.target
            img = None
            if target:
                tw, th = target
                try:
                    img = f.to_image(width=max(2, int(tw)), height=max(2, int(th)))
                except Exception:  # noqa
                    img = None
            with self.lock:
                self.frame, self.image = f, img
                self.size = (f.width, f.height)
                self.seq += 1
                self.last_frame = time.monotonic()

    # --- для окна
    def latest(self):
        with self.lock:
            return self.image, self.seq, self.size

    def snapshot(self):
        """Последний кадр в полном размере (для скриншота) или None."""
        with self.lock:
            f = self.frame
        return f.to_image() if f is not None else None

    def close(self):
        self.running = False
        try:
            self.sock.close()
        except OSError:
            pass
