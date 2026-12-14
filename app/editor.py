"""Takeone — вкладка «Монтаж»: обрезать начало и конец видео, вырезать лишние куски, сохранить.

Просмотр кадров — через PyAV в отдельном потоке (окно не подвисает), сохранение — через ffmpeg
(android_view.export_cut): куски режутся точно по кадрам и склеиваются, лимит размера учитывается."""
import os
import shutil
import tempfile
import collections
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox

import ui_kit as ui
from ui_kit import C

VIDEO_EXT = (".mp4", ".mov", ".mkv", ".m4v")
MIN_PART = 0.2  # самый короткий кусок, который имеет смысл оставлять или вырезать, с


def fmt_t(t, prec=1):
    t = max(0.0, t)
    m, s = divmod(t, 60)
    w = 3 + prec
    if m >= 60:
        h, m = divmod(m, 60)
        return f"{int(h)}:{int(m):02d}:{s:0{w}.{prec}f}"
    return f"{int(m):02d}:{s:0{w}.{prec}f}"


def merge(ranges):
    out = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1] + 1e-3:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def keep_segments(tin, tout, cuts):
    """Что останется: [tin, tout] минус вырезанные куски."""
    segs, t = [], tin
    for a, b in merge(cuts):
        a, b = max(a, tin), min(b, tout)
        if b <= a:
            continue
        if a - t > 0.02:
            segs.append((t, a))
        t = max(t, b)
    if tout - t > 0.02:
        segs.append((t, tout))
    return segs


# --- чтение видео ------------------------------------------------------------------------
class Reader:
    def __init__(self, path):
        import av
        self.c = av.open(path)
        if not self.c.streams.video:
            self.c.close()
            raise RuntimeError("В файле нет видео.")
        self.vs = self.c.streams.video[0]
        self.vs.thread_type = "AUTO"
        self.tb = float(self.vs.time_base) if self.vs.time_base else 1 / 90000
        self.t0 = float(self.vs.start_time * self.tb) if self.vs.start_time is not None else 0.0
        if self.c.duration:
            self.duration = self.c.duration / 1_000_000 - max(0.0, self.t0 - (self.c.start_time or 0) / 1e6)
        elif self.vs.duration:
            self.duration = float(self.vs.duration * self.tb)
        else:
            self.duration = self._scan_duration()
        self.fps = float(self.vs.average_rate) if self.vs.average_rate else 30.0
        self.it = None

    def _scan_duration(self):
        last = 0.0
        for p in self.c.demux(self.vs):
            if p.pts is not None:
                last = max(last, p.pts * self.tb - self.t0)
        self.c.seek(0)
        return last

    def close(self):
        try:
            self.c.close()
        except Exception:  # noqa
            pass

    def _seek(self, t):
        self.c.seek(max(0, int((t + self.t0) / self.tb)), stream=self.vs, backward=True)
        self.it = self.c.decode(self.vs)

    def frame_at(self, t, exact=True):
        """Кадр в момент t. exact=False — ближайший опорный кадр (быстро, для перетаскивания)."""
        self._seek(t)
        prev = None
        for f in self.it:
            if f.time is None:
                continue
            ft = f.time - self.t0
            if not exact or ft >= t - 0.5 / self.fps:
                return ft, f
            prev = (ft, f)
        return prev

    def next(self):
        if self.it is None:
            return None
        for f in self.it:
            if f.time is not None:
                return f.time - self.t0, f
        return None


class Preview:
    """Поток, который достаёт кадры: по запросу (перемотка) или подряд (просмотр без звука)."""
    AHEAD = 16  # сколько кадров готовить заранее при просмотре (~¼ с: хватает и на перескок через вырезанное)

    def __init__(self, path, size):
        self.reader = Reader(path)
        self.duration = self.reader.duration
        self.size = size
        self.cv = threading.Condition()
        self.req = self.play = None
        self.out = None
        self.seq = 0
        self.pos = 0.0
        self.alive = True
        self.busy = False
        threading.Thread(target=self._loop, daemon=True).start()

    def request(self, t, exact=True):
        with self.cv:
            self.req, self.play = (t, exact), None
            self.cv.notify()

    def start_play(self, t, cuts, end, speed=1.0):
        with self.cv:
            self.req = None
            self.play = {"t": t, "cuts": list(cuts), "end": end, "new": True, "speed": float(speed) or 1.0}
            self.cv.notify()

    def stop_play(self):
        with self.cv:
            self.play = None

    @property
    def playing(self):
        return self.play is not None

    def close(self):
        with self.cv:
            self.alive = False
            self.cv.notify()

    def latest(self):
        with self.cv:
            return self.out

    def _scaled(self, f):
        """Кадр сразу в размере окна просмотра: уменьшать при переводе в картинку намного быстрее,
        чем делать картинку во весь экран телефона и потом сжимать (из-за этого просмотр дёргался)."""
        tw, th = self.size
        k = min(tw / max(1, f.width), th / max(1, f.height), 1.0)
        return f.to_image(width=max(2, int(f.width * k)) & ~1, height=max(2, int(f.height * k)) & ~1)

    def _emit(self, t, f):
        self._emit_img(t, self._scaled(f))

    def _emit_img(self, t, img):
        with self.cv:
            self.seq += 1
            self.out = (self.seq, t, img)
            self.pos = t

    @staticmethod
    def _o(t, cuts):
        """Время в итоговом видео (без вырезанных кусков) — по нему считается темп просмотра."""
        return t - sum(min(b, t) - a for a, b in cuts if a < t)

    def _loop(self):
        r = self.reader
        while True:
            with self.cv:
                while self.alive and self.req is None and self.play is None:
                    self.cv.wait()
                if not self.alive:
                    break
                req, play = self.req, self.play
                self.req = None
            if req or play["new"]:
                self._join_jump()  # файл читает только один поток за раз: прежний перескок дождаться
            try:
                if req:
                    self.busy = True
                    res = r.frame_at(*req)
                    self.busy = False
                    if res:
                        self._emit(*res)
                    continue
                if play["new"]:
                    play["new"] = False
                    res = r.frame_at(play["t"], True)
                    if not res:
                        self._end_play(play)
                        continue
                    play["wall0"], play["o0"] = time.monotonic(), self._o(res[0], play["cuts"])
                    play["buf"], play["eof"] = collections.deque(), False
                    self._emit(*res)
                    continue
                buf, cuts, speed = play["buf"], play["cuts"], play["speed"]
                jump = self._jump
                if jump and jump["done"]:  # перескок через вырезанное готов
                    self._join_jump()
                    self._take(play, jump["res"])
                    jump = None
                # запас кадров вперёд: тяжёлые опорные кадры (раз в ~2 с) больше не дают рывка
                if not jump and not play["eof"] and len(buf) < self.AHEAD:
                    res = r.next()
                    cut = res and next((c for c in cuts if c[0] <= res[0] < c[1]), None)
                    if cut and cut[1] < play["end"]:
                        # вырезанный кусок пропускаем — видно, как будет в итоге; перемотка идёт
                        # в отдельном потоке, а уже готовые кадры тем временем показываются без паузы
                        jump = self._start_jump(cut[1])
                    else:
                        self._take(play, None if cut else res)
                filling = not jump and not play["eof"] and len(buf) < self.AHEAD
                if not buf:
                    if play["eof"] and not jump:
                        self._end_play(play)
                    elif jump:
                        with self.cv:
                            if not jump["done"]:
                                self.cv.wait(0.05)
                    continue
                ft, img = buf[0]
                due = play["wall0"] + (self._o(ft, cuts) - play["o0"]) / speed
                now = time.monotonic()
                if due > now:
                    if filling:
                        continue  # пока ждём — готовим следующие кадры
                    with self.cv:
                        if not (jump and jump["done"]):
                            self.cv.wait(due - now)
                    if self.play is not play or time.monotonic() < due:
                        continue  # остановили — или проснулись раньше: перемотка закончилась
                buf.popleft()
                if buf and play["wall0"] + (self._o(buf[0][0], cuts) - play["o0"]) / speed <= time.monotonic():
                    with self.cv:  # не успеваем (например, на 2×) — этот кадр пропускаем
                        self.pos = ft
                    continue
                self._emit_img(ft, img)
            except Exception:  # noqa — битый кусок файла: просто остановиться
                self.busy = False
                self._join_jump()
                self._end_play(play)
        self._join_jump()
        r.close()

    _jump = None

    def _take(self, play, res):
        """Следующий кадр просмотра — в запас (или конец просмотра)."""
        if res is None or res[0] >= play["end"]:
            play["eof"] = True
            return
        # на 1,5×/2× больше 60 кадров в секунду экран не покажет — лишние не готовим
        speed = play["speed"]
        slot = int(self._o(res[0], play["cuts"]) * 60 / speed)
        if speed <= 1.0 or slot != play.get("slot"):
            play["slot"] = slot
            play["buf"].append((res[0], self._scaled(res[1])))

    def _start_jump(self, t):
        job = {"done": False, "res": None}

        def work():
            try:
                job["res"] = self.reader.frame_at(t, True)
            except Exception:  # noqa
                job["res"] = None
            with self.cv:
                job["done"] = True
                self.cv.notify_all()
        job["thread"] = threading.Thread(target=work, daemon=True)
        self._jump = job
        job["thread"].start()
        return job

    def _join_jump(self):
        job, self._jump = self._jump, None
        if job:
            job["thread"].join()

    def _end_play(self, play):
        with self.cv:
            if play is not None and self.play is play:
                self.play = None


def make_strip(path, n, tile_h, done):
    """Миниатюры для шкалы (в фоне): done([(время в исходнике, картинка PIL), …]) — n штук равномерно."""
    def work():
        tiles = []
        try:
            r = Reader(path)
            for i in range(n):
                t = (i + 0.5) * r.duration / n
                res = r.frame_at(t, exact=False)
                if not res:
                    break
                img = res[1].to_image()
                k = tile_h / img.height
                tiles.append((t, img.resize((max(1, int(img.width * k)), tile_h))))
            r.close()
        except Exception:  # noqa
            pass
        done(tiles)
    threading.Thread(target=work, daemon=True).start()


# --- шкала времени ---------------------------------------------------------------------------
class Timeline(tk.Canvas):
    """Шкала итогового видео — как в CapCut и iMovie.
    Сверху линейка времени, под ней кадры. Белый бегунок с флажком показывает, где сейчас видео:
    тянуть за него или щёлкнуть в любом месте шкалы. Белые штрихи — разрезы, красные — места,
    где кусок удалён. Щелчок по кадрам выделяет кусок (жёлтая рамка); жёлтые ручки по её краям
    двигают начало и конец куска (вместе с разрезом). Колесо — прокрутка шкалы, Ctrl/Cmd + колесо — масштаб."""
    H, PAD, RY, TY0, TY1 = 108, 12, 24, 32, 96
    MIN_PIECE = 0.5   # ручкой кусок (и соседний) не сделать короче, с
    HW = 12           # ширина ручки
    STEPS = (0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1800)

    def __init__(self, parent, ed):
        super().__init__(parent, height=self.H, width=400, bg=ui.bg_of(parent), highlightthickness=0, bd=0)
        self.ed = ed
        self.tiles = []          # [(время в исходнике, картинка)]
        self._imgs = []
        self._strip_key = self._strip = None
        self.drag = False
        self.edge = None         # тянут ручку края выделенного куска (см. _edge_press)
        self.zoom, self.v0 = 1.0, 0.0   # масштаб и левый край видимой части (итоговое время)
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Motion>", self._hover)
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<Shift-MouseWheel>", self._wheel)
        self.bind("<Button-4>", self._wheel)
        self.bind("<Button-5>", self._wheel)

    # --- видимая часть шкалы (итоговое время, без удалённых кусков)
    def span(self):
        od = self.ed.out_dur() or 1.0
        w = od / self.zoom
        self.v0 = min(max(self.v0, 0.0), max(0.0, od - w))
        return self.v0, self.v0 + w

    def x_of(self, o):
        v0, v1 = self.span()
        return self.PAD + (self.winfo_width() - 2 * self.PAD) * (o - v0) / max(1e-9, v1 - v0)

    def t_of(self, x):
        v0, v1 = self.span()
        o = v0 + (x - self.PAD) / max(1, self.winfo_width() - 2 * self.PAD) * (v1 - v0)
        return min(max(o, 0.0), self.ed.out_dur() or 0.0)

    def set_zoom(self, z, anchor=None):
        """Масштаб шкалы; anchor — итоговое время, которое остаётся на месте (под мышью или бегунок)."""
        od = self.ed.out_dur()
        if not od:
            return
        z = min(max(z, 1.0), max(1.0, od / 0.5))  # не крупнее, чем полсекунды на всю ширину
        if anchor is None:
            anchor = self.ed.s2o(self.ed.pos)
        ax = self.x_of(anchor)
        self.zoom = z
        self.v0 = anchor - (ax - self.PAD) / max(1, self.winfo_width() - 2 * self.PAD) * (od / z)
        self.span()
        self.ed.changed()

    def follow(self, o):
        """Бегунок ушёл за край видимой части — прокрутить к нему."""
        if self.zoom <= 1.0:
            return
        v0, v1 = self.span()
        if not (v0 + 0.03 * (v1 - v0) <= o <= v1 - 0.03 * (v1 - v0)):
            self.v0 = o - 0.3 * (v1 - v0)
            self.span()

    def _veil(self, x0, x1, rgba, y0=None, y1=None):
        from PIL import Image, ImageTk
        y0 = self.TY0 if y0 is None else y0
        y1 = self.TY1 if y1 is None else y1
        x0, x1 = int(round(max(x0, 0))), int(round(min(x1, self.winfo_width())))
        if x1 - x0 < 1:
            return
        img = ImageTk.PhotoImage(Image.new("RGBA", (x1 - x0, y1 - y0), rgba), master=self)
        self._imgs.append(img)
        self.create_image(x0, y0, anchor="nw", image=img)

    def _strip_image(self, sw, th):
        """Полоса кадров видимой части: для каждого места — ближайший кадр исходника."""
        from PIL import Image, ImageDraw
        import bisect
        ed = self.ed
        v0, v1 = self.span()
        key = (sw, th, tuple(ed.cuts), len(self.tiles), round(v0, 3), round(v1, 3))
        if key == self._strip_key:
            return self._strip
        strip = Image.new("RGBA", (sw, th), (36, 38, 45, 255))
        if self.tiles:
            tw = max(8, self.tiles[0][1].width)
            times = [t for t, _ in self.tiles]
            for i in range(int(sw / tw) + 1):
                s = ed.o2s(v0 + (i * tw + tw / 2) / sw * (v1 - v0))
                k = bisect.bisect_left(times, s)
                j = min(range(max(0, k - 1), min(len(times), k + 1)), key=lambda q: abs(times[q] - s))
                strip.paste(self.tiles[j][1], (i * tw, 0))
        mask = Image.new("L", strip.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, sw - 1, th - 1), radius=8, fill=255)
        strip.putalpha(mask)
        self._strip_key, self._strip = key, strip
        return strip

    def _ruler(self, x0, x1):
        v0, v1 = self.span()
        px = (x1 - x0) / max(1e-9, v1 - v0)  # точек на секунду
        step = next((st for st in self.STEPS if st * px >= 64), self.STEPS[-1])
        minor = step / (5 if str(step)[0] in "15" else 4)
        t = int(v0 / minor) * minor
        while t <= v1 + 1e-9:
            x = self.x_of(t)
            if x0 - 1 <= x <= x1 + 1:
                major = abs(t / step - round(t / step)) < 1e-6
                self.create_line(x, self.RY - (8 if major else 4), x, self.RY, fill=C["text2"] if major else C["line"])
                if major and x < x1 - 34:
                    m, sec = divmod(t, 60)
                    lab = f"{int(m)}:{sec:04.1f}" if step < 1 else f"{int(m)}:{int(round(sec)):02d}"
                    self.create_text(x + 3, self.RY - 9, text=lab, anchor="sw", fill=C["muted"], font=ui.font(10))
            t += minor

    def redraw(self):
        from PIL import ImageTk
        self.delete("all")
        self._imgs = []
        ed = self.ed
        w = self.winfo_width()
        if w <= 1:
            return
        x0, x1 = self.PAD, w - self.PAD
        th = self.TY1 - self.TY0
        if not ed.dur:
            ui.paint(self, x1 - x0, th, ui.box(0, 0, x1 - x0, th, 8, C["elev"]), tag="strip", x=x0, y=self.TY0,
                     clear=False)
            return
        self._ruler(x0, x1)
        strip = self._strip_image(int(x1 - x0), th)
        if getattr(self, "_strip_src", None) is not strip:  # полосу кадров не пересоздавать на каждом кадре
            self._strip_src, self._strip_photo = strip, ImageTk.PhotoImage(strip, master=self)
        img = self._strip_photo
        self._imgs.append(img)
        self.create_image(x0, self.TY0, anchor="nw", image=img)
        # выделенный кусок — жёлтая рамка
        if ed.selected:
            xa = max(x0, self.x_of(ed.s2o(ed.selected[0])))
            xb = min(x1, self.x_of(ed.s2o(ed.selected[1])))
            if xb > xa:
                self._veil(xa, xb, (245, 181, 71, 70))
                self.create_rectangle(xa + 1, self.TY0 + 1, xb - 1, self.TY1 - 1, outline=C["amber_text"], width=3)
        # разрезы — белые штрихи, места удалённых кусков — красные
        for o in ed.split_marks():
            x = self.x_of(o)
            if x0 <= x <= x1:
                self.create_line(x, self.TY0 - 2, x, self.TY1 + 2, fill="#FFFFFF", width=2, dash=(4, 2))
        for o in ed.joins():
            x = self.x_of(o)
            if x0 <= x <= x1:
                self.create_line(x, self.TY0 - 3, x, self.TY1 + 3, fill=C["red"], width=3)
        # ручки по краям выделенного куска: тянуть — менять начало и конец куска
        if ed.selected:
            hh = self.TY1 - self.TY0 + 8
            mid = hh / 2
            for side in ("l", "r"):
                hx = self._edge_x(side)
                if hx is None:
                    continue
                active = self.edge is not None and self.edge["side"] == side
                ui.paint(self, self.HW, hh, ui.box(0, 0, self.HW, hh, 4, "#FFFFFF" if active else C["amber"])
                         + [("line", [(4.5, mid - 8), (4.5, mid + 8)], C["amber_bg"], 1.5),
                            ("line", [(7.5, mid - 8), (7.5, mid + 8)], C["amber_bg"], 1.5)],
                         tag="handle", x=hx - self.HW / 2, y=self.TY0 - 4, clear=False)
        # бегунок: линия через всю шкалу и флажок сверху, за который удобно тянуть
        x = self.x_of(ed.s2o(ed.pos))
        if x0 - 2 <= x <= x1 + 2:
            self.create_line(x, self.RY - 2, x, self.TY1 + 6, fill="#FFFFFF", width=2)
            ui.paint(self, 16, 20, ui.box(0, 0, 16, 20, 4, "#FFFFFF")
                     + [("line", [(5.5, 6), (5.5, 14)], C["on_light"], 1.4),
                        ("line", [(10.5, 6), (10.5, 14)], C["on_light"], 1.4)],
                     tag="knob", x=x - 8, y=self.RY - 18, clear=False)
            if self.edge is not None and ed.selected:  # тянут ручку — где край и сколько длится кусок
                a, b = ed.selected
                lab = (f"{'начало' if self.edge['side'] == 'l' else 'конец'} {fmt_t(ed.s2o(ed.pos), 2)}"
                       f" · кусок {fmt_t(b - a, 2)}")
                tx = x + 14 if x + 240 < x1 else x - 14
                tid = self.create_text(tx, self.RY - 8, text=lab, anchor="w" if tx > x else "e", fill="#FFFFFF",
                                       font=ui.font(12, "semibold"))
                bb = self.bbox(tid)  # подложка — чтобы подпись читалась поверх делений линейки
                if bb:
                    self.tag_lower(self.create_rectangle(bb[0] - 6, bb[1] - 2, bb[2] + 6, bb[3] + 2,
                                                         fill=C["elev"], outline=""), tid)
            elif self.drag:  # пока тянут — время рядом с бегунком
                lab = fmt_t(ed.s2o(ed.pos), 2)
                tx = x + 12 if x + 90 < x1 else x - 12
                self.create_text(tx, self.RY - 8, text=lab, anchor="w" if tx > x else "e", fill="#FFFFFF",
                                 font=ui.font(12, "semibold"))

    # --- ручки краёв выделенного куска
    def _edge_x(self, side):
        """x ручки (None — кусок не выделен или край за пределами видимой части)."""
        ed = self.ed
        if not ed.selected:
            return None
        x = self.x_of(ed.s2o(ed.selected[0] if side == "l" else ed.selected[1]))
        return x if self.PAD - 1 <= x <= self.winfo_width() - self.PAD + 1 else None

    def _edge_at(self, x, y):
        if not (self.TY0 - 4 <= y <= self.TY1 + 6):
            return None
        best = None
        for side in ("l", "r"):
            hx = self._edge_x(side)
            if hx is not None and abs(x - hx) <= self.HW / 2 + 3 and (best is None or abs(x - hx) < best[1]):
                best = (side, abs(x - hx))
        return best and best[0]

    def _edge_limits(self, side):
        """Куда можно увести край: не за соседний разрез и не в удалённое (соседний кусок — не короче
        MIN_PIECE), сам кусок — не короче MIN_PIECE. Край без разреза (начало/конец видео, место
        удалённого куска) наружу не двигается; внутрь — появляется новый разрез."""
        ed = self.ed
        a, b = ed.selected
        seg = next(((ka, kb) for ka, kb in ed.kept() if ka - 1e-6 <= a and b <= kb + 1e-6), None)
        if seg is None:
            return None
        ps, m = ed.pieces(), self.MIN_PIECE
        if side == "l":
            split = a > seg[0] + 0.01 and any(abs(x - a) < 0.011 for x in ed.splits)
            if split:
                prev = max((p0 for p0, p1 in ps if p1 <= a + 1e-6 and p0 >= seg[0] - 1e-6), default=seg[0])
                lo = min(a, prev + m)
            else:
                lo = a
            return a, split, lo, max(a, b - m)
        split = b < seg[1] - 0.01 and any(abs(x - b) < 0.011 for x in ed.splits)
        if split:
            nxt = min((p1 for p0, p1 in ps if p0 >= b - 1e-6 and p1 <= seg[1] + 1e-6), default=seg[1])
            hi = max(b, nxt - m)
        else:
            hi = b
        return b, split, min(b, a + m), hi

    def _edge_press(self, side):
        ed = self.ed
        lim = self._edge_limits(side)
        if lim is None:
            return False
        ed.stop_play()
        edge, split, lo, hi = lim
        self.edge = dict(side=side, edge=edge, split=split, lo=lo, hi=hi, sel=ed.selected,
                         splits=list(ed.splits))
        ed._push_undo()
        ed.seek(edge, exact=True)
        ed.changed()
        return True

    def _edge_move(self, x):
        ed, g = self.ed, self.edge
        v = min(max(ed.o2s(self.t_of(x)), g["lo"]), g["hi"])
        fr = 1.0 / ((ed.prev.reader.fps if ed.prev else 0) or 30.0)
        v = min(max(round(v / fr) * fr, g["lo"]), g["hi"])  # по кадрам
        a, b = g["sel"]
        splits = [t for t in g["splits"] if not (g["split"] and abs(t - g["edge"]) < 0.011)]
        if g["split"] or abs(v - g["edge"]) >= 0.1:  # край без разреза: сдвинули внутрь — новый разрез
            splits.append(v)
        else:
            v = g["edge"]
        ed.splits = sorted(splits)
        ed.selected = (v, b) if g["side"] == "l" else (a, v)
        ed.seek(v, exact=True)  # в просмотре — ровно тот кадр, где будет разрез (запрос — только последний)
        ed.changed()

    def _edge_release(self):
        ed, g = self.ed, self.edge
        self.edge = None
        if ed.splits == g["splits"] and ed.undo:  # ничего не поменяли — и отменять нечего
            ed.undo.pop()
        ed.seek(ed.pos, exact=True)
        ed.changed()

    # --- мышь
    def _hover(self, e):
        if self.ed.dur:
            near = (abs(e.x - self.x_of(self.ed.s2o(self.ed.pos))) <= 9
                    or self._edge_at(e.x, e.y) is not None)
            self.configure(cursor="sb_h_double_arrow" if near else "")

    def _press(self, e):
        ed = self.ed
        if not ed.dur or ed.saving:
            return
        side = self._edge_at(e.x, e.y)
        if side is not None and self._edge_press(side):
            return
        ed.stop_play()
        self.drag = True
        o = self.t_of(e.x)
        if e.y >= self.TY0:  # по кадрам — ещё и выделить кусок под мышью
            ed.select_at(ed.o2s(o))
        ed.seek(ed.o2s(o), exact=False)
        ed.changed()

    def _motion(self, e):
        ed = self.ed
        if not (self.drag or self.edge) or not ed.dur:
            return
        if self.zoom > 1.0:  # у края шкалы — прокручивать
            v0, v1 = self.span()
            if e.x < self.PAD + 10:
                self.v0 -= (v1 - v0) * 0.04
            elif e.x > self.winfo_width() - self.PAD - 10:
                self.v0 += (v1 - v0) * 0.04
        if self.edge is not None:
            self._edge_move(e.x)
            return
        ed.seek(ed.o2s(self.t_of(e.x)), exact=False)
        ed.changed()

    def _release(self, e):
        ed = self.ed
        if self.edge is not None:
            self._edge_release()
            return
        if self.drag:
            self.drag = False
            ed.seek(ed.pos, exact=True)
            ed.changed()

    def _wheel(self, e):
        ed = self.ed
        if not ed.dur:
            return "break"
        u = ui._wheel_units(e)
        if e.state & (0x4 | 0x8) and not (e.state & 0x1):  # Ctrl / Cmd — масштаб под мышью
            self.set_zoom(self.zoom * (1.25 ** -u), anchor=self.t_of(e.x))
        elif self.zoom > 1.0:
            v0, v1 = self.span()
            self.v0 += u * (v1 - v0) * 0.08
            ed.changed()
        return "break"


# --- вкладка ---------------------------------------------------------------------------------
class EditorPanel(tk.Frame):

    def __init__(self, parent, app, width, foot_parent=None):
        super().__init__(parent, bg=C["bg"])
        self.app, self.W = app, width
        self.foot_parent = foot_parent or parent
        self.path = None
        self.prev = None
        self.dur = 0.0
        self.tin = self.tout = self.pos = 0.0
        self.cuts = []
        self.sel_a = self.sel_b = None
        self.saving = False
        self.shown_seq = 0
        self._photo = None
        self._last_dest = None
        self._strip_imgs = None
        self.marked = None   # (прежняя схема, не используется)
        self.splits = []     # разрезы — моменты исходника, где видео поделено на куски
        self.selected = None  # выделенный кусок исходника (a, b) — его удалит Delete
        self.undo = []       # прежние (удалённые, разрезы) — для «Отменить»
        self.zoom = 1.0      # лупа в окне просмотра
        self.zc = [0.5, 0.5]  # центр лупы (доли кадра)
        self._pan = None
        self.big_geom = None  # геометрия окна до «Крупно»
        self._build()
        self._tick()

    # --- интерфейс
    def _build(self):
        bg = C["bg"]
        head = tk.Frame(self, bg=bg)
        head.pack(side="top", fill="x")
        self.b_close = ui.IconButton(head, "close", self.close_video, "Закрыть видео (без сохранения)", bg=bg,
                                     size=32, glyph=18)
        self.b_close.pack(side="left", padx=(0, 6))
        self.title = ui.label(head, "Монтаж", 15, weight="semibold")
        self.title.pack(side="left")
        self.b_open = ui.Button(head, "Открыть…", self.open_dialog, kind="secondary", icon="folder", height=32,
                                radius=8, size=13)
        self.b_open.pack(side="right")
        self.b_last = ui.Button(head, "Последняя запись", self.open_last, kind="secondary", icon="film", height=32,
                                radius=8, size=13)
        self.b_last.pack(side="right", padx=(0, 8))
        self.b_big = ui.IconButton(head, "expand", self.toggle_big, "Крупно: окно на весь экран", bg=bg,
                                   size=32, glyph=18)
        self.b_big.pack(side="right", padx=(0, 8))

        # управление (снизу вверх: подсказка, кнопки разреза, шкала, кнопки просмотра) — в своей рамке:
        # в узком окне она под видео, в широком (вертикальное видео) — справа, а видео во всю высоту слева
        self.ctrl = ctrl = tk.Frame(self, bg=bg)
        self.help = ui.autowrap(ui.label(ctrl, "", 12, C["muted"], wraplength=self.W, justify="left"))
        self.help.pack(side="bottom", anchor="w", pady=(8, 0))

        row = tk.Frame(ctrl, bg=bg)
        row.pack(side="bottom", fill="x", pady=(6, 0))
        self.b_cut = ui.Button(row, "Разрезать здесь", self.split_here, kind="quiet", icon="scissors", height=34,
                               radius=8, size=13, tip="Разрезать видео там, где бегунок  (S или Cmd/Ctrl+B)")
        self.b_cut.pack(side="left")
        self.b_del = ui.Button(row, "Удалить кусок", self.delete_selected, kind="quiet", icon="trash", height=34,
                               radius=8, size=13, tip="Убрать выделенный (в жёлтой рамке) кусок  (Delete)")
        self.b_del.pack(side="left", padx=(8, 0))
        self.b_undo = ui.IconButton(row, "undo", self.undo_delete, "Отменить последнее действие  (Cmd/Ctrl+Z)", bg=bg)
        self.b_undo.pack(side="left", padx=(8, 0))
        self.b_reset = ui.IconButton(row, "refresh", self.reset, "Начать заново: убрать все разрезы и вернуть удалённое",
                                     bg=bg)
        self.b_reset.pack(side="right")

        self.tl = Timeline(ctrl, self)
        self.tl.pack(side="bottom", fill="x", pady=(4, 0))

        row = tk.Frame(ctrl, bg=bg)
        row.pack(side="bottom", fill="x", pady=(10, 0))
        self.b_play = ui.IconButton(row, "play", self.toggle_play, "Смотреть без звука  (Пробел)", bg=bg)
        self.b_play.pack(side="left")
        self.b_fprev = ui.IconButton(row, "frame_prev", lambda: self.step_frames(-1),
                                     "Кадр назад  (←, с Shift — секунда)", bg=bg)
        self.b_fprev.pack(side="left", padx=(4, 0))
        self.b_fnext = ui.IconButton(row, "frame_next", lambda: self.step_frames(1),
                                     "Кадр вперёд  (→, с Shift — секунда)", bg=bg)
        self.b_fnext.pack(side="left")
        self.time_lbl = ui.label(row, "00:00.00 / 00:00.00", 13, C["text2"], mono=True)
        self.time_lbl.pack(side="left", padx=(8, 0))
        # скорость: и для просмотра, и для сохранения
        sp = str(getattr(self.app, "edit_speed", "1"))
        self.speed = tk.StringVar(value=sp if sp in ("1", "1.5", "2") else "1")  # скорость — с прошлого раза
        self.speed_lbl = ui.label(row, "Скорость", 12, C["muted"])
        self.speed_lbl.pack(side="left", padx=(14, 0))
        self.seg_speed = ui.Segmented(row, [("1", "1×"), ("1.5", "1,5×"), ("2", "2×")], self.speed,
                                      self._speed_changed, height=28, radius=7, size=12)
        self.seg_speed.configure(width=132)
        self.seg_speed.pack(side="left", padx=(6, 0))
        ui.Tooltip(self.seg_speed, lambda: "Скорость видео: так и смотрится, и сохраняется")
        self.b_zin = ui.IconButton(row, "plus", lambda: self.tl.set_zoom(self.tl.zoom * 2),
                                   "Крупнее шкала  (+, Cmd/Ctrl + колесо)", bg=bg)
        self.b_zin.pack(side="right")
        self.zoom_lbl = ui.label(row, "×1", 12, C["muted"], mono=True)
        self.zoom_lbl.pack(side="right", padx=4)
        self.b_zout = ui.IconButton(row, "minus", lambda: self.tl.set_zoom(self.tl.zoom / 2), "Мельче шкала  (−)",
                                    bg=bg)
        self.b_zout.pack(side="right")
        # подпись: это масштаб шкалы, а не скорость
        self.zoom_cap = tk.Frame(row, bg=bg)
        self.zoom_cap.pack(side="right", padx=(0, 2))
        zi = tk.Canvas(self.zoom_cap, width=16, height=16, bg=bg, highlightthickness=0, bd=0)
        ui.paint(zi, 16, 16, ui.icon_shapes("zoom", 0, 0, 16, C["muted"]))
        zi.pack(side="left", padx=(0, 4))
        ui.label(self.zoom_cap, "Масштаб шкалы", 12, C["muted"]).pack(side="left")
        self._ctrl_row = row
        row.bind("<Configure>", lambda e: self.after_idle(self._fit_ctrl_labels), add="+")

        self.card = card = ui.Card(self, pad=6, fill=C["panel"])
        self.side = None
        self._place_parts(False)
        self.bind("<Configure>", lambda e: self.after_idle(self._relayout), add="+")
        self.pc = tk.Canvas(card.body, bg=C["video"], height=160, width=200, highlightthickness=0, bd=0)
        self.pc.pack(fill="both", expand=True)
        self.pc.bind("<Configure>", self._pc_conf)
        self.pc.bind("<ButtonPress-1>", self._pc_press)
        self.pc.bind("<B1-Motion>", self._pc_drag)
        self.pc.bind("<ButtonRelease-1>", self._pc_release)
        self.pc.bind("<Double-Button-1>", lambda e: self.set_zoom(1.0))
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.pc.bind(ev, self._pc_wheel)

        # низ окна: итог, лимит, «Сохранить» — всегда на виду
        self.foot = ft = tk.Frame(self.foot_parent, bg=bg)
        sr = tk.Frame(ft, bg=bg)
        sr.pack(fill="x")
        ui.label(sr, "Итог", 14, weight="semibold").pack(side="left")
        self.total_lbl = ui.label(sr, "—", 14, weight="semibold", mono=True)
        self.total_lbl.pack(side="left", padx=(8, 0))
        ui.label(sr, "МБ", 13, C["text2"]).pack(side="right", padx=(8, 0))
        self.f_limit = ui.Field(sr, self.app.limit_mb, width=60, height=32, justify="right")
        self.f_limit.pack(side="right")
        ui.label(sr, "Не больше", 13, C["text2"]).pack(side="right", padx=(0, 8))
        self.sum_lbl = ui.autowrap(ui.label(ft, "", 12, C["muted"], justify="left", wraplength=self.W))
        self.sum_lbl.pack(anchor="w", pady=(2, 0))
        self.b_save = ui.Button(ft, "Сохранить видео…", self.save, kind="primary", height=44, radius=10, size=15)
        self.b_save.pack(fill="x", pady=(10, 0))
        self.status = ui.autowrap(ui.label(ft, "", 12, C["muted"], wraplength=self.W, justify="center"))
        self.status.pack(fill="x", pady=(8, 0))
        self.status.bind("<ButtonRelease-1>", lambda e: self._open_folder())
        self.changed()

    def _fit_ctrl_labels(self):
        """Узкое окно — подписи «Скорость» и «Масштаб шкалы» прячем, кнопкам хватает места."""
        row = self._ctrl_row
        try:
            need = sum(w.winfo_reqwidth() for w in row.pack_slaves()
                       if w not in (self.speed_lbl, self.zoom_cap)) + 60
            extra = self.speed_lbl.winfo_reqwidth() + self.zoom_cap.winfo_reqwidth() + 30
            show = row.winfo_width() >= need + extra
            shown = bool(self.zoom_cap.winfo_manager())
            if show and not shown:
                self.speed_lbl.pack(side="left", padx=(14, 0), before=self.seg_speed)
                self.seg_speed.pack_configure(padx=(6, 0))
                self.zoom_cap.pack(side="right", padx=(0, 2), after=self.b_zout)
            elif not show and shown:
                self.speed_lbl.pack_forget()
                self.zoom_cap.pack_forget()
                self.seg_speed.pack_configure(padx=(10, 0))
        except tk.TclError:
            pass

    def _place_parts(self, side):
        """side=True: видео слева во всю высоту, управление справа. False: видео сверху, управление под ним."""
        if side == self.side:
            return
        self.side = side
        self.card.pack_forget()
        self.ctrl.pack_forget()
        if side:
            self.card.pack(side="left", fill="y", pady=(10, 0))
            self.ctrl.pack(side="left", fill="both", expand=True, padx=(16, 0), pady=(10, 0))
        else:
            self.ctrl.pack(side="bottom", fill="x")
            self.card.pack(side="top", fill="both", expand=True, pady=(10, 0))
            self.card.configure(width=1)

    def _relayout(self):
        """Широкое окно и вертикальное видео (запись телефона) — видео слева во всю высоту."""
        w, h = self.winfo_width(), self.winfo_height()
        vw, vh = getattr(self, "vsize", (0, 0))
        side = bool(self.prev) and vh > vw > 0 and w >= 820
        if side:
            ph = max(200, h - 50)
            cw = int(min(w * 0.5, max(260, ph * vw / vh + 16)))
            self.card.pack_propagate(False)
            if int(self.card.cget("width")) != cw:
                self.card.configure(width=cw)
        else:
            self.card.pack_propagate(True)
        self._place_parts(side)
        try:
            self.help.configure(wraplength=max(200, (self.ctrl.winfo_width() or self.W) - 8))
        except tk.TclError:
            pass

    def _pc_conf(self, e):
        self._apply_size()
        self._draw_preview()

    def _apply_size(self):
        """Кадры для просмотра — по размеру окна просмотра (с лупой — крупнее, потом обрезаются)."""
        if self.prev:
            w, h = max(40, self.pc.winfo_width()), max(40, self.pc.winfo_height())
            self.prev.size = (int(w * self.zoom), int(h * self.zoom))
            if not self.prev.playing:
                self.prev.request(self.pos, exact=True)

    # --- лупа: колесо над видео — крупнее/мельче, потянуть — двигать, двойной щелчок — как было
    def set_zoom(self, z, at=None):
        z = min(max(z, 1.0), 4.0)
        if at is not None and self._photo is not None:
            self.zc = list(at)
        if z == 1.0:
            self.zc = [0.5, 0.5]
        if z != self.zoom:
            self.zoom = z
            self._apply_size()
        self._recrop()

    def _pc_point(self, e):
        """Точка кадра под мышью (доли 0..1) с учётом лупы."""
        w, h = max(1, self.pc.winfo_width()), max(1, self.pc.winfo_height())
        fx = self.zc[0] + (e.x / w - 0.5) / self.zoom
        fy = self.zc[1] + (e.y / h - 0.5) / self.zoom
        return min(max(fx, 0.0), 1.0), min(max(fy, 0.0), 1.0)

    def _pc_wheel(self, e):
        if not self.prev:
            return "break"
        u = ui._wheel_units(e)
        self.set_zoom(self.zoom * (1.25 ** -u), at=self._pc_point(e))
        return "break"

    def _pc_press(self, e):
        self._pan = (e.x, e.y, list(self.zc), False)

    def _pc_drag(self, e):
        if not self._pan or self.zoom <= 1.0:
            return
        x, y, zc, _ = self._pan
        w, h = max(1, self.pc.winfo_width()), max(1, self.pc.winfo_height())
        self.zc = [zc[0] - (e.x - x) / w / self.zoom, zc[1] - (e.y - y) / h / self.zoom]
        self._pan = (x, y, zc, True)
        self._recrop()

    def _recrop(self):
        raw = getattr(self, "_raw", None)
        if raw is not None:
            from PIL import ImageTk
            self._photo = ImageTk.PhotoImage(self._crop(raw), master=self.pc)
        self._draw_preview()

    def _pc_release(self, e):
        moved = self._pan and self._pan[3]
        self._pan = None
        if moved:
            return
        if self.dur:
            self.toggle_play()
        else:
            self.open_dialog()

    # --- «Крупно»: главное окно на весь экран и обратно
    def toggle_big(self):
        top = self.winfo_toplevel()
        try:
            if self.big_geom:
                top.geometry(self.big_geom)
                self.big_geom = None
            else:
                import android_view
                self.big_geom = top.geometry()
                ax, ay, aw, ah = android_view.work_area(top)
                top.geometry(f"{aw - 16}x{ah - android_view.TITLE_H - 12}+{ax + 8}+{ay + 4}")
        except tk.TclError:
            self.big_geom = None
        self.changed()

    # --- файлы
    def _video_dir(self):
        return self.app.video_dir()

    def open_dialog(self):
        if self.saving:
            return
        path = filedialog.askopenfilename(parent=self, title="Открыть видео", initialdir=self._video_dir(),
                                          filetypes=[("Видео", " ".join("*" + e for e in VIDEO_EXT)),
                                                     ("Все файлы", "*")])
        if path:
            self.load(path)

    def last_recording(self):
        import android_view
        p = android_view.last_video()
        if p:
            return p
        d = self._video_dir()
        try:
            files = [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(VIDEO_EXT)]
        except OSError:
            return None
        return max(files, key=os.path.getmtime) if files else None

    def open_last(self):
        if self.saving:
            return
        p = self.last_recording()
        if not p:
            messagebox.showinfo(self.app.app_name, f"В папке {self._video_dir()} пока нет видео.", parent=self)
            return
        self.load(p)

    def load(self, path):
        self.stop_play()
        try:
            prev = Preview(path, (max(40, self.pc.winfo_width()), max(40, self.pc.winfo_height())))
        except Exception as e:  # noqa
            messagebox.showerror(self.app.app_name, f"Не получилось открыть видео:\n{e}", parent=self)
            return
        if prev.duration <= 0:
            prev.close()
            messagebox.showerror(self.app.app_name, "Не удалось узнать длительность видео.", parent=self)
            return
        if self.prev:
            self.prev.close()
        self.prev, self.path = prev, path
        try:
            cc = prev.reader.vs.codec_context
            self.vsize = (cc.width, cc.height)
        except Exception:  # noqa
            self.vsize = (0, 0)
        self.after_idle(self._relayout)
        self.dur = prev.duration
        self.tin, self.tout, self.pos = 0.0, self.dur, 0.0
        self.cuts, self.sel_a, self.sel_b, self.marked, self.undo = [], None, None, None, []
        self.splits, self.selected = [], None
        self.zoom, self.zc = 1.0, [0.5, 0.5]
        self.tl.zoom, self.tl.v0 = 1.0, 0.0
        self._photo = self._raw = None
        self.shown_seq = 0
        self.tl.tiles = []
        self.status.configure(text="", cursor="")
        self._last_dest = None
        prev.request(0.0)
        make_strip(path, 120, Timeline.TY1 - Timeline.TY0, lambda tiles: setattr(self, "_strip_imgs", (path, tiles)))
        self.changed()

    def edited(self):
        return (bool(self.cuts) or bool(self.splits) or self.tin > 0.05 or (self.dur and self.tout < self.dur - 0.05)
                or self.speed_k() != 1.0)

    def close_video(self, ask=True):
        """Убрать видео из монтажа (крестик или после сохранения)."""
        if not self.prev or self.saving:
            return
        if ask and self.edited() and not messagebox.askyesno(
                self.app.app_name, "Закрыть видео? Изменения не сохранены.", parent=self):
            return
        self.stop_play()
        self.prev.close()
        self.prev, self.path = None, None
        self.dur = self.tin = self.tout = self.pos = 0.0
        self.cuts, self.sel_a, self.sel_b, self.marked, self.undo = [], None, None, None, []
        self.splits, self.selected = [], None
        self.zoom, self.zc = 1.0, [0.5, 0.5]
        self.tl.zoom, self.tl.v0 = 1.0, 0.0
        self._photo = self._raw = None
        self.shown_seq = 0
        self.tl.tiles = []
        self.changed()
        self._draw_preview()
        self.after_idle(self._relayout)

    # --- действия
    def seek(self, t, exact=True):
        if not self.prev:
            return
        self.pos = min(max(t, 0.0), self.dur)
        self.prev.request(self.pos, exact)

    def speed_k(self):
        try:
            return float(self.speed.get())
        except (ValueError, tk.TclError):
            return 1.0

    def _speed_changed(self):
        """Скорость поменяли во время просмотра — продолжить с новой скоростью."""
        if self.prev and self.prev.playing:
            self.prev.start_play(self.pos, merge(self.cuts), self.tout, self.speed_k())
        self.changed()
        try:
            self.app.save_settings()  # запомнить скорость до следующего раза
        except Exception:  # noqa
            pass

    def toggle_play(self):
        if not self.prev or self.saving:
            return
        if self.prev.playing:
            self.stop_play()
            return
        start = self.pos
        if start < self.tin or start >= self.tout - 0.05:
            start = self.tin
        self.prev.start_play(start, merge(self.cuts), self.tout, self.speed_k())
        self.changed()

    def stop_play(self):
        if self.prev and self.prev.playing:
            self.prev.stop_play()
            self.seek(self.prev.pos, exact=True)
        self.changed()

    def step(self, dt):
        if self.prev:
            self.stop_play()
            self.seek(self.o2s(self.s2o(self.pos) + dt))
            self.tl.follow(self.s2o(self.pos))
            self.changed()

    def step_frames(self, n):
        """На n кадров вперёд/назад (по частоте кадров видео)."""
        if self.prev:
            fps = self.prev.reader.fps or 30.0
            self.step(n / fps)

    # итоговое время (без удалённых кусков) ↔ время в исходнике
    def kept(self):
        return keep_segments(0.0, self.dur, self.cuts) if self.dur else []

    def out_dur(self):
        return sum(b - a for a, b in self.kept())

    def s2o(self, s):
        o = 0.0
        for a, b in self.kept():
            if s < a:
                return o
            if s <= b:
                return o + (s - a)
            o += b - a
        return o

    def o2s(self, o):
        k = self.kept()
        for a, b in k:
            if o <= b - a:
                return a + max(0.0, o)
            o -= b - a
        return k[-1][1] if k else 0.0

    def joins(self):
        """Места склейки на итоговой шкале."""
        out, o, k = [], 0.0, self.kept()
        for i, (a, b) in enumerate(k):
            if i and a - k[i - 1][1] > 0.01:
                out.append(o)
            o += b - a
        if k and k[0][0] > 0.01:
            out.insert(0, 0.0)
        if k and self.dur - k[-1][1] > 0.01:
            out.append(o)
        return out

    # --- куски: видео делится разрезами; выделенный кусок удаляется целиком
    def pieces(self):
        """Куски итогового видео в исходном времени: оставшиеся части, поделённые разрезами."""
        out = []
        for a, b in self.kept():
            pts = [a] + [x for x in self.splits if a + 0.01 < x < b - 0.01] + [b]
            out += [(pts[i], pts[i + 1]) for i in range(len(pts) - 1) if pts[i + 1] - pts[i] > 0.005]
        return out

    def piece_at(self, s):
        ps = self.pieces()
        for a, b in ps:
            if a - 1e-6 <= s < b:
                return (a, b)
        return ps[-1] if ps else None

    def split_marks(self):
        """Разрезы на итоговой шкале (без мест удалённых кусков)."""
        out = []
        for a, b in self.kept():
            out += [self.s2o(x) for x in self.splits if a + 0.01 < x < b - 0.01]
        return out

    def _push_undo(self):
        self.undo.append((list(self.cuts), list(self.splits)))

    def split_here(self):
        """«Разрезать здесь»: видео делится на два куска там, где бегунок."""
        if not self.prev or self.saving:
            return
        self.stop_play()
        s = self.pos
        p = self.piece_at(s)
        if not p:
            return
        fr = 1.0 / (self.prev.reader.fps or 30.0)
        if s - p[0] < fr or p[1] - s < fr:  # у самого края куска резать нечего
            self._hint_once("Бегунок на краю куска — передвиньте его внутрь куска и разрежьте.")
            return
        self._push_undo()
        self.splits = sorted(self.splits + [s])
        self.selected = None
        self.changed()

    def select_at(self, s):
        self.selected = self.piece_at(s)

    def delete_selected(self):
        """«Удалить кусок»: выделенный кусок исчезает из шкалы, просмотра и итогового видео."""
        if not self.selected or self.saving:
            return
        if len(self.pieces()) < 2:
            self._hint_once("Сначала разрежьте видео: поставьте бегунок и нажмите «Разрезать здесь».")
            return
        self.stop_play()
        a, b = self.selected
        self._push_undo()
        self.cuts = merge(self.cuts + [(a, b)])  # разрезы остаются: на краях удалённого куска их не видно
        self.selected = None
        self.seek(min(b, self.dur))
        self.changed()

    def _hint_once(self, text):
        self._hint_override = text
        self.changed()

    def _sel(self, raw=False):
        """Выделенный кусок на шкале (итоговое время); raw — как нарисован."""
        if self.sel_a is None or self.sel_b is None:
            return None
        a, b = sorted((self.sel_a, self.sel_b))
        if raw:
            return (a, b)
        return (a, b) if b - a >= 0.05 else None

    def clear_sel(self):
        if self.sel_a is not None or self.marked:
            self.sel_a = self.sel_b = None
            self.marked = None
            self.changed()

    def cut(self):
        """«Вырезать выделенное»: кусок отмечается красным, кнопка «Удалить» становится активной."""
        s = self._sel()
        if not s:
            return
        self.stop_play()
        a, b = max(self.o2s(s[0]), self.tin), min(self.o2s(s[1]), self.tout)
        if b - a < 0.05:
            return
        self.marked = (a, b)
        self.sel_a = self.sel_b = None
        self.changed()

    def delete_marked(self):
        """«Удалить»: отмеченный кусок исчезает из шкалы, просмотра и итогового видео."""
        if not self.marked:
            return
        self.stop_play()
        a, b = self.marked
        self.undo.append(list(self.cuts))
        self.cuts = merge(self.cuts + [(a, b)])
        self.marked = None
        self.seek(min(b, self.tout))
        self.changed()

    def undo_delete(self):
        if not self.undo:
            return
        self.stop_play()
        prev = self.undo.pop()
        if isinstance(prev, tuple):
            self.cuts, self.splits = prev
        else:
            self.cuts = prev
        self.marked = self.selected = None
        self.changed()

    def reset(self):
        if not self.prev:
            return
        self.stop_play()
        if self.cuts or self.splits:
            self._push_undo()
        self.tin, self.tout, self.cuts, self.sel_a, self.sel_b, self.marked = 0.0, self.dur, [], None, None, None
        self.splits, self.selected = [], None
        self.changed()

    def segments(self):
        return keep_segments(self.tin, self.tout, self.cuts)

    # --- состояние кнопок и подписей
    def changed(self):
        loaded = self.prev is not None
        idle = not self.saving
        playing = loaded and self.prev.playing
        self.b_play.set("pause" if playing else "play", loaded and idle,
                        "Пауза  (Пробел)" if playing else "Смотреть без звука  (Пробел)")
        self.b_cut.set(enabled=loaded and idle)
        self.b_del.set(enabled=loaded and idle and self.selected is not None)
        self.b_undo.set(enabled=loaded and idle and bool(self.undo))
        self.b_reset.set(enabled=loaded and idle and (bool(self.cuts) or bool(self.splits)))
        for b in (self.b_fprev, self.b_fnext, self.b_zin, self.b_zout):
            b.set(enabled=loaded and idle)
        self.zoom_lbl.configure(text=f"×{self.tl.zoom:.0f}" if self.tl.zoom >= 1.95 else "×1")
        self.b_big.set("collapse" if self.big_geom else "expand", True,
                       "Обычный размер окна" if self.big_geom else "Крупно: окно на весь экран")
        self.b_open.set(enabled=idle)
        self.b_close.set(enabled=loaded and idle)
        if loaded and not self.b_close.winfo_ismapped():
            self.b_close.pack(side="left", padx=(0, 6), before=self.title)
        elif not loaded and self.b_close.winfo_ismapped():
            self.b_close.pack_forget()
        self.b_last.set(enabled=idle)
        self.f_limit.set_enabled(idle)
        segs = self.segments() if loaded else []
        total = sum(b - a for a, b in segs)
        if not self.saving:
            self.b_save.set(text="Сохранить видео…", enabled=loaded and total > 0.05)
        self.time_lbl.configure(text=f"{fmt_t(self.s2o(self.pos), 2)} / {fmt_t(self.out_dur(), 2)}")
        if loaded:
            tw = max(120, self.winfo_width() - self.b_open.winfo_width() - self.b_last.winfo_width() - 80)
            self.title.configure(text=ui.ellipsize(ui.font(15, "semibold"), os.path.basename(self.path), tw))
            k = self.speed_k()
            self.total_lbl.configure(text=fmt_t(total / k))
            parts = [f"из {fmt_t(self.dur)}"]
            if k != 1.0:
                parts.append(f"скорость {self.speed.get().replace('.', ',')}× (сохранится так же)")
            if self.tin > 0.05:
                parts.append(f"начало обрезано на {fmt_t(self.tin)}")
            if self.tout < self.dur - 0.05:
                parts.append(f"конец — на {fmt_t(self.dur - self.tout)}")
            n = len([c for c in merge(self.cuts) if min(c[1], self.tout) > max(c[0], self.tin)])
            if n:
                parts.append(f"удалено {n} {ui.plural(n, 'кусок', 'куска', 'кусков')}")
            self.sum_lbl.configure(text=" · ".join(parts))
        else:
            self.title.configure(text="Монтаж")
            self.total_lbl.configure(text="—")
            self.sum_lbl.configure(text="Откройте видео, чтобы обрезать его или вырезать лишнее.")
        override = getattr(self, "_hint_override", None)
        self._hint_override = None
        if not loaded:
            hint = ""
        elif override:
            hint = override
        elif self.selected:
            d = self.selected[1] - self.selected[0]
            hint = (f"Выделен кусок {fmt_t(d, 2)} (жёлтая рамка). Края двигаются жёлтыми ручками. "
                    "«Удалить кусок» или Delete — убрать его из видео."
                    if len(self.pieces()) > 1 else
                    "Видео пока целое. Тяните жёлтые ручки по краям — так отделите начало или конец. "
                    "Или поставьте бегунок на начало лишнего и нажмите «Разрезать здесь» (S), потом — на конец.")
        elif self.splits or self.cuts:
            hint = ("Щёлкните по куску на шкале — он выделится жёлтой рамкой, Delete — удалить. "
                    "Белый штрих — разрез, красный — место удалённого куска. Cmd/Ctrl+Z — отменить.")
        else:
            hint = ("Как вырезать кусок: 1) тяните белый бегунок (или ← → по кадру) на начало лишнего — «Разрезать здесь» (S); "
                    "2) на конец — ещё раз «Разрезать здесь»; 3) щёлкните по куску между разрезами и нажмите Delete. "
                    "Колесо над видео — лупа, над шкалой с Cmd/Ctrl — масштаб.")
        self.help.configure(text=hint)
        self.tl.redraw()

    # --- просмотр
    def _draw_preview(self):
        c = self.pc
        c.delete("all")
        w, h = max(c.winfo_width(), 10), max(c.winfo_height(), 10)
        if self._photo is not None:
            c.create_image(w / 2, h / 2, image=self._photo)
            if self.zoom > 1.0:
                c.create_text(10, 10, anchor="nw", fill="#FFFFFF", font=ui.font(12, "semibold"),
                              text=f"Лупа ×{self.zoom:.1f} · двойной щелчок — как было")
        elif not self.prev:
            ui.paint(c, 56, 56, ui.box(0, 0, 56, 56, 16, C["panel"], C["line"])
                     + ui.icon_shapes("film", 14, 14, 28, C["text2"]), tag="empty", x=w / 2 - 28, y=h / 2 - 70,
                     clear=False)
            c.create_text(w / 2, h / 2 + 6, text="Откройте видео", fill=C["text"], font=ui.font(16, "semibold"))
            c.create_text(w / 2, h / 2 + 34, text="Запись Takeone или любой MP4 / MOV / MKV.\n"
                                                   "Нажмите сюда или «Последняя запись».",
                          fill=C["text2"], font=ui.font(12), justify="center")
        if self.prev and self.prev.busy:
            c.create_text(w - 12, 12, text="…", fill=C["text2"], anchor="ne", font=ui.font(14, "semibold"))

    def _crop(self, img):
        """С лупой кадр приходит крупнее окна — показать его часть вокруг центра лупы."""
        if self.zoom <= 1.0:
            return img
        w, h = max(40, self.pc.winfo_width()), max(40, self.pc.winfo_height())
        cw, ch = min(w, img.width), min(h, img.height)
        cx = min(max(self.zc[0] * img.width, cw / 2), img.width - cw / 2)
        cy = min(max(self.zc[1] * img.height, ch / 2), img.height - ch / 2)
        self.zc = [cx / img.width, cy / img.height]
        x0, y0 = int(cx - cw / 2), int(cy - ch / 2)
        return img.crop((x0, y0, x0 + int(cw), y0 + int(ch)))

    def _tick(self):
        p = self.prev
        if p:
            out = p.latest()
            if out and out[0] != self.shown_seq:
                from PIL import ImageTk
                self.shown_seq = out[0]
                self._raw = out[2]
                self._photo = ImageTk.PhotoImage(self._crop(out[2]), master=self.pc)
                if p.playing:
                    self.pos = out[1]
                    self.tl.follow(self.s2o(self.pos))
                self._draw_preview()
                self.time_lbl.configure(text=f"{fmt_t(self.s2o(self.pos), 2)} / {fmt_t(self.out_dur(), 2)}")
                self.tl.redraw()
            was = getattr(self, "_was_playing", False)
            if was and not p.playing:  # просмотр дошёл до конца
                self.pos = p.pos
                self.changed()
            self._was_playing = p.playing
        si = self._strip_imgs
        if si is not None:
            self._strip_imgs = None
            if self.path == si[0]:
                self.tl.tiles = si[1]
                self.tl.redraw()
        self.after(30 if (p and p.playing) else 60, self._tick)

    # --- сохранение
    def save(self):
        if not self.prev or self.saving:
            return
        self.stop_play()
        segs = self.segments()
        if not segs:
            return
        import save_dialog
        base, _ = os.path.splitext(os.path.basename(self.path))
        folder = save_dialog.last_dir(os.path.dirname(self.path))
        ext = save_dialog.load_prefs().get("ext_edit", "mp4")
        n = len(segs)
        res, dest = save_dialog.ask(
            self, self.app.app_name, save_dialog.unique_name(folder, f"{base}_монтаж", ext), kind="edit",
            title="Сохранить видео", can_delete=False, folder=folder,
            info=f"Длительность {fmt_t(sum(b - a for a, b in segs) / self.speed_k())} · "
                 + (f"скорость {self.speed.get().replace('.', ',')}× · " if self.speed_k() != 1.0 else "") +
                 f"{n} {ui.plural(n, 'кусок', 'куска', 'кусков')} из {os.path.basename(self.path)}")
        if res != "save":
            return
        if os.path.abspath(dest) == os.path.abspath(self.path):
            messagebox.showwarning(self.app.app_name, "Сохраните под другим именем — исходное видео сейчас открыто.",
                                   parent=self)
            return
        import android_view
        ffmpeg = self.app.ffmpeg()
        if not ffmpeg:
            messagebox.showerror(self.app.app_name, "Не найден ffmpeg. Переустановите Takeone.", parent=self)
            return
        limit = self.app.limit()
        speed = self.speed_k()
        src = self.path
        self.saving = True
        self.status.configure(text="", cursor="")
        self.changed()
        state = {"f": 0.0}
        self.b_save.set(text="Сохраняю… 0%", enabled=False)

        def progress(f, *_):
            state["f"] = f

        def work():
            tmp = tempfile.mkdtemp(prefix="takeone_edit_")
            err = None
            try:
                export = android_view.export_gif if dest.lower().endswith(".gif") else android_view.export_cut
                export(ffmpeg, src, dest, segs, limit, progress, tmp, speed=speed)
            except Exception as e:  # noqa
                err = str(e).strip().splitlines()[-1][:300] if str(e).strip() else repr(e)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            state["done"] = (err,)

        threading.Thread(target=work, daemon=True).start()

        def poll():
            if "done" in state:
                self.saving = False
                err = state["done"][0]
                self.changed()
                if err:
                    self.status.configure(text=f"Не сохранилось: {err}", cursor="", fg=C["amber_text"])
                else:
                    mb = os.path.getsize(dest) / 1_000_000
                    self._last_dest = dest
                    self.close_video(ask=False)  # готово — монтаж очищается
                    self.status.configure(text=f"Сохранено: {os.path.basename(dest)} · {mb:.1f} МБ — показать в папке",
                                          cursor="", fg=C["text2"])
                return
            self.b_save.set(text=f"Сохраняю… {int(state['f'] * 100)}%", enabled=False)
            self.after(200, poll)
        poll()

    def _open_folder(self):
        if not self._last_dest:
            return
        import android_view
        android_view.open_folder(os.path.dirname(self._last_dest))

    # --- вкладка показана / скрыта
    def on_hide(self):
        self.stop_play()

    def key(self, e):
        """Клавиши, когда открыта вкладка «Монтаж» (фокус не в поле ввода). Как в CapCut/iMovie/Shotcut:
        Пробел — смотреть, ← → — кадр (с Shift — секунда), S или Cmd/Ctrl+B — разрезать, Delete — удалить
        выделенный кусок, Cmd/Ctrl+Z — отменить, + / − — масштаб шкалы, Esc — снять выделение."""
        if isinstance(e.widget, tk.Entry) or not self.prev:
            return None
        k = e.keysym
        sc = ui.shortcut(e)
        if sc is not None:
            if sc == "z":
                self.undo_delete()
            elif sc == "b":
                self.split_here()
            else:
                return None
            return "break"
        if k == "space":
            self.toggle_play()
        elif k in ("Left", "Right"):
            sign = -1 if k == "Left" else 1
            if e.state & 0x1:
                self.step(sign * 1.0)
            else:
                self.step_frames(sign)
        elif k in ("Delete", "BackSpace"):
            self.delete_selected()
        elif k == "Escape":
            if self.selected:
                self.selected = None
                self.changed()
        elif k in ("plus", "equal", "KP_Add"):
            self.tl.set_zoom(self.tl.zoom * 2)
        elif k in ("minus", "KP_Subtract", "underscore"):
            self.tl.set_zoom(self.tl.zoom / 2)
        elif ui.key_letter(e) == "s":
            self.split_here()
        else:
            return None
        return "break"
