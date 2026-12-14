"""Takeone UI kit — стиль «Студийный графит».

Общие цвета, шрифты, иконки и нарисованные виджеты для главного окна и окна телефона.
Всё рисуется на tk.Canvas: на Mac — векторно (Tk там сам сглаживает и рисует чётко на Retina),
на Windows/Linux — сглаженными картинками Pillow. Поэтому скругления и иконки выглядят
одинаково аккуратно на всех системах и не зависят от темы ttk."""
import os
import sys
import tkinter as tk
import tkinter.font as tkfont

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"

# Буква клавиши по её месту на клавиатуре (как на английской раскладке): с русской раскладкой
# Tk сообщает «м» вместо «v», и Cmd+V, Cmd+R… иначе не срабатывали бы.
_MAC_VK = {0x00: "a", 0x0B: "b", 0x08: "c", 0x02: "d", 0x0E: "e", 0x03: "f", 0x05: "g", 0x04: "h", 0x22: "i",
           0x26: "j", 0x28: "k", 0x25: "l", 0x2E: "m", 0x2D: "n", 0x1F: "o", 0x23: "p", 0x0C: "q", 0x0F: "r",
           0x01: "s", 0x11: "t", 0x20: "u", 0x09: "v", 0x0D: "w", 0x07: "x", 0x10: "y", 0x06: "z"}
_X11_KC = {38: "a", 56: "b", 54: "c", 40: "d", 26: "e", 41: "f", 42: "g", 43: "h", 31: "i", 44: "j", 45: "k",
           46: "l", 58: "m", 57: "n", 32: "o", 33: "p", 24: "q", 27: "r", 39: "s", 28: "t", 30: "u", 55: "v",
           25: "w", 53: "x", 29: "y", 52: "z"}


def key_letter(e):
    """Латинская буква нажатой клавиши (по месту на клавиатуре) или None."""
    ks = e.keysym or ""
    if len(ks) == 1 and ks.isascii() and ks.isalpha():
        return ks.lower()
    try:
        code = int(e.keycode)
    except (TypeError, ValueError):
        return None
    if IS_MAC:
        return _MAC_VK.get((code >> 24) & 0xFF)
    if IS_WIN:
        return chr(code).lower() if 65 <= code <= 90 else None
    return _X11_KC.get(code)


def shortcut(e):
    """Буква, если она нажата вместе с Cmd (на Mac — и с Control) или Ctrl (Windows, Linux); иначе None."""
    mods = 0x4 | 0x8 if IS_MAC else 0x4
    if not e.state & mods:
        return None
    return key_letter(e)

# --- токены ---------------------------------------------------------------------------------
C = {
    # поверхности
    "bg": "#0E0F12",          # фон главного окна
    "panel": "#1A1B20",       # карточки, панели окна телефона
    "elev": "#24262D",        # выбранная строка, кнопка-плашка
    "hover": "#2E3039",       # наведение, выбранный сегмент
    "press": "#373A45",
    "line": "#2A2C34",        # границы карточек
    "row_hover": "#202128",
    "field": "#121317",       # фон полей и переключателей-сегментов
    "field_line": "#34363F",
    "field_focus": "#7A7D8C",
    "video": "#0B0B0E",
    "toast": "#24252D",
    "card": "#1F2027",        # карточка сохранения
    "card_line": "#2E3039",
    "mono_bg": "#15161B",
    # текст
    "text": "#ECEDF2", "text2": "#A3A6B4", "muted": "#8A8D9B", "dim": "#5C5F6C", "off": "#3A3C45",
    "on_light": "#141519", "light": "#ECEDF2", "light_hover": "#FFFFFF", "light_press": "#D5D6DD",
    # статусы
    "red": "#E5484D", "rec": "#C8363B", "rec_dim": "#E59A9D",
    "amber": "#F5A524", "amber_text": "#F5B547", "amber_bg": "#3D3220", "amber_hover": "#4A3D27",
    "amber_line": "#5A4A2A", "paused_frame": "#8A6A2A",
    "ok": "#3FB97C", "ok_text": "#6FD3A0",
    "hint_title": "#FFE8B0", "hint_text": "#F3DFB0", "hint_note": "#D9C190",
}
# прежние имена (используются в окне телефона)
C.update(bar=C["panel"], icon=C["text"], pill=C["elev"], pill_hover=C["hover"])


# --- шрифты -----------------------------------------------------------------------------------
_FAM = {}
_FONTS = {}


def _families():
    if not _FAM:
        try:
            fams = set(tkfont.families())
        except Exception:  # noqa — ещё нет корневого окна
            fams = set()
        if IS_WIN:
            _FAM.update(ui="Segoe UI", mono="Consolas",
                        semi="Segoe UI Semibold" if "Segoe UI Semibold" in fams else None)
        else:
            ui = tkfont.nametofont("TkDefaultFont").actual("family")
            mono = "Menlo" if IS_MAC else tkfont.nametofont("TkFixedFont").actual("family")
            _FAM.update(ui=ui, mono=mono, semi=None)
    return _FAM


def font(size, weight="normal", mono=False, underline=False):
    """Шрифт размером в пикселях. weight: normal | semibold | bold."""
    f = _families()
    extra = ("underline",) if underline else ()
    if weight == "semibold" and not mono and f["semi"]:
        return (f["semi"], -size, "normal") + extra
    fam = f["mono"] if mono else f["ui"]
    return (fam, -size, "bold" if weight in ("semibold", "bold") else "normal") + extra


def tkf(spec):
    f = _FONTS.get(spec)
    if f is None:
        f = _FONTS[spec] = tkfont.Font(font=spec)
    return f


def measure(spec, text):
    return tkf(spec).measure(text)


def ellipsize(spec, text, maxw):
    if measure(spec, text) <= maxw:
        return text
    while text and measure(spec, text + "…") > maxw:
        text = text[:-1]
    return text.rstrip() + "…"


def fmt_hms(t):
    t = int(t)
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def plural(n, one, few, many):
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


# --- иконки ----------------------------------------------------------------------------------
# Сетка 24×24 (в духе Lucide): ("line", точки, толщина) | ("poly", точки) |
# ("circle", cx, cy, r, толщина|None) | ("rrect", x0, y0, x1, y1, r, толщина|None) |
# ("arc", cx, cy, r, нач, длина, толщина) — углы как в Tk: от «3 часов» против часовой стрелки.
_SPEAKER = ("poly", [(3.5, 9.5), (7.5, 9.5), (12, 5.6), (12, 18.4), (7.5, 14.5), (3.5, 14.5)])
ICONS = {
    "pause": [("rrect", 6.5, 5, 10.5, 19, 1.6, None), ("rrect", 13.5, 5, 17.5, 19, 1.6, None)],
    "play": [("poly", [(8, 5.4), (18.8, 12), (8, 18.6)])],
    "zoom": [("circle", 10.5, 10.5, 6.5, 2), ("line", [(15.4, 15.4), (20.5, 20.5)], 2.2)],
    "stop": [("rrect", 6, 6, 18, 18, 3, None)],
    "camera": [("rrect", 3, 7.5, 21, 19.5, 3.2, 2), ("line", [(8.6, 7.5), (10, 5), (14, 5), (15.4, 7.5)], 2),
               ("circle", 12, 13.4, 3.4, 2)],
    "sound": [_SPEAKER, ("arc", 12.5, 12, 4.2, -55, 110, 2), ("arc", 12.5, 12, 8, -55, 110, 2)],
    "muted": [_SPEAKER, ("line", [(15.5, 9.5), (20.5, 14.5)], 2), ("line", [(20.5, 9.5), (15.5, 14.5)], 2)],
    "back": [("line", [(14.5, 5.5), (8, 12), (14.5, 18.5)], 2.4)],
    "home": [("circle", 12, 12, 7, 2.2)],
    "recents": [("rrect", 6, 6, 18, 18, 3.2, 2.2)],
    "refresh": [("arc", 12, 12, 8.5, 50, 310, 2), ("line", [(20.5, 3.5), (20.5, 9), (15, 9)], 2)],
    "history": [("arc", 12, 12, 8.5, 180, 310, 2), ("line", [(3.5, 3.5), (3.5, 9), (9, 9)], 2),
                ("line", [(12, 7.5), (12, 12.3), (15.2, 14.3)], 2)],
    "phone": [("rrect", 6.5, 2.5, 17.5, 21.5, 2.6, 1.6), ("line", [(11, 18), (13, 18)], 1.6)],
    "phones": [("rrect", 2.5, 4, 11, 20, 2.2, 1.7), ("line", [(5.8, 17), (7.7, 17)], 1.6),
               ("rrect", 13, 4, 21.5, 20, 2.2, 1.7), ("line", [(16.3, 17), (18.2, 17)], 1.6)],
    "phone_off": [("rrect", 6.5, 2.5, 17.5, 21.5, 2.6, 1.8), ("line", [(11, 18), (13, 18)], 1.8),
                  ("line", [(3, 3.5), (21, 20.5)], 1.8)],
    "alert": [("line", [(12, 3.5), (21.8, 20), (2.2, 20), (12, 3.5)], 1.9), ("line", [(12, 9.5), (12, 13.6)], 2),
              ("circle", 12, 16.8, 1.15, None)],
    "close": [("line", [(6.5, 6.5), (17.5, 17.5)], 2), ("line", [(17.5, 6.5), (6.5, 17.5)], 2)],
    "check": [("line", [(5, 12.5), (9.5, 17), (19, 7)], 2.6)],
    "trash": [("line", [(4, 7), (20, 7)], 2), ("line", [(9.5, 7), (9.5, 4), (14.5, 4), (14.5, 7)], 2),
              ("line", [(6.5, 7), (7.5, 20), (16.5, 20), (17.5, 7)], 2), ("line", [(10.3, 11), (10.3, 16.5)], 1.8),
              ("line", [(13.7, 11), (13.7, 16.5)], 1.8)],
    "scissors": [("circle", 6.5, 6.5, 3, 2), ("circle", 6.5, 17.5, 3, 2), ("line", [(9, 8.3), (20, 17)], 2),
                 ("line", [(9, 15.7), (20, 7)], 2)],
    "folder": [("line", [(3, 7), (3, 18.5), (21, 18.5), (21, 8.5), (12, 8.5), (10, 5.5), (3, 5.5), (3, 7)], 2)],
    "film": [("rrect", 3, 4, 21, 20, 2.5, 1.8), ("line", [(7.5, 4), (7.5, 20)], 1.6),
             ("line", [(16.5, 4), (16.5, 20)], 1.6), ("line", [(3, 12), (7.5, 12)], 1.6),
             ("line", [(16.5, 12), (21, 12)], 1.6)],
    "frame_prev": [("line", [(6, 5.5), (6, 18.5)], 2.2), ("poly", [(18, 6), (9.5, 12), (18, 18)])],
    "frame_next": [("line", [(18, 5.5), (18, 18.5)], 2.2), ("poly", [(6, 6), (14.5, 12), (6, 18)])],
    "plus": [("line", [(12, 5.5), (12, 18.5)], 2.2), ("line", [(5.5, 12), (18.5, 12)], 2.2)],
    "minus": [("line", [(5.5, 12), (18.5, 12)], 2.2)],
    "expand": [("line", [(4.5, 9.5), (4.5, 4.5), (9.5, 4.5)], 2.2), ("line", [(14.5, 4.5), (19.5, 4.5), (19.5, 9.5)], 2.2),
               ("line", [(19.5, 14.5), (19.5, 19.5), (14.5, 19.5)], 2.2), ("line", [(9.5, 19.5), (4.5, 19.5), (4.5, 14.5)], 2.2)],
    "collapse": [("line", [(4.5, 9.5), (9.5, 9.5), (9.5, 4.5)], 2.2), ("line", [(14.5, 4.5), (14.5, 9.5), (19.5, 9.5)], 2.2),
                 ("line", [(19.5, 14.5), (14.5, 14.5), (14.5, 19.5)], 2.2), ("line", [(9.5, 19.5), (9.5, 14.5), (4.5, 14.5)], 2.2)],
    "mark_in": [("line", [(10, 4), (6, 4), (6, 20), (10, 20)], 2.2), ("poly", [(11, 8), (18, 12), (11, 16)])],
    "mark_out": [("line", [(14, 4), (18, 4), (18, 20), (14, 20)], 2.2), ("poly", [(13, 8), (6, 12), (13, 16)])],
    "undo": [("arc", 13, 13, 7, 270, 230, 2), ("line", [(4.5, 6), (5.5, 11), (10.5, 9.8)], 2)],
    "record": [("circle", 12, 12, 8.4, 1.9), ("circle", 12, 12, 5.0, None)],
    "tile": [("rrect", 2.5, 4.5, 8.5, 19.5, 1.8, 1.8), ("rrect", 10, 4.5, 15.5, 19.5, 1.8, 1.8),
             ("rrect", 17, 4.5, 22, 19.5, 1.8, 1.8)],
}


def icon_shapes(name, x, y, size, color):
    """Иконка из сетки 24×24 в пиксельные фигуры с левым верхним углом (x, y)."""
    k = size / 24

    def P(px, py):
        return (x + px * k, y + py * k)

    out = []
    for op in ICONS[name]:
        t = op[0]
        if t == "line":
            out.append(("line", [P(*p) for p in op[1]], color, op[2] * k))
        elif t == "poly":
            out.append(("poly", [P(*p) for p in op[1]], color))
        elif t == "circle":
            cx, cy = P(op[1], op[2])
            out.append(("circle", cx, cy, op[3] * k, color, op[4] and op[4] * k))
        elif t == "rrect":
            x0, y0 = P(op[1], op[2])
            x1, y1 = P(op[3], op[4])
            out.append(("rrect", x0, y0, x1, y1, op[5] * k, color, op[6] and op[6] * k))
        elif t == "arc":
            cx, cy = P(op[1], op[2])
            out.append(("arc", cx, cy, op[3] * k, op[4], op[5], color, op[6] * k))
    return out


def box(x0, y0, x1, y1, r, fill=None, outline=None, ow=1):
    """Скруглённый прямоугольник с заливкой и/или рамкой (рамка — внутри границ)."""
    if outline and fill:
        return [("rrect", x0, y0, x1, y1, r, outline, None),
                ("rrect", x0 + ow, y0 + ow, x1 - ow, y1 - ow, max(0, r - ow), fill, None)]
    if outline:
        return [("rrect", x0 + ow / 2, y0 + ow / 2, x1 - ow / 2, y1 - ow / 2, r, outline, ow)]
    if fill:
        return [("rrect", x0, y0, x1, y1, r, fill, None)]
    return []


# --- рисование -------------------------------------------------------------------------------
def _rounded(c, x0, y0, x1, y1, r, **kw):
    r = max(0, min(r, (x1 - x0) / 2, (y1 - y0) / 2))
    pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1, x1 - r, y1,
           x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
    return c.create_polygon(pts, smooth=True, **kw)


def _tk_shape(c, sh):
    t = sh[0]
    if t == "line":
        c.create_line(*[v for p in sh[1] for v in p], fill=sh[2], width=sh[3], capstyle="round",
                      joinstyle="round")
    elif t == "poly":
        c.create_polygon(*[v for p in sh[1] for v in p], fill=sh[2], outline=sh[2], width=1.4,
                         joinstyle="round")
    elif t == "circle":
        _, cx, cy, r, col, w = sh
        if w:
            c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=col, width=w)
        else:
            c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=col, outline="")
    elif t == "rrect":
        _, x0, y0, x1, y1, r, col, w = sh
        if w:
            _rounded(c, x0, y0, x1, y1, r, fill="", outline=col, width=w)
        else:
            _rounded(c, x0, y0, x1, y1, r, fill=col, outline="")
    elif t == "arc":
        _, cx, cy, r, start, ext, col, w = sh
        c.create_arc(cx - r, cy - r, cx + r, cy + r, start=start, extent=ext, style="arc", outline=col,
                     width=w)


def _rgba(hexcol):
    hexcol = hexcol.lstrip("#")
    return tuple(int(hexcol[i:i + 2], 16) for i in (0, 2, 4)) + (255,)


def _pil_render(w, h, shapes):
    from PIL import Image, ImageDraw
    ss = 4 if w * h <= 60000 else 2
    img = Image.new("RGBA", (max(1, w) * ss, max(1, h) * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def S(v):
        return v * ss

    for sh in shapes:
        t = sh[0]
        if t == "line":
            pts = [(S(x), S(y)) for x, y in sh[1]]
            col, wd = _rgba(sh[2]), max(1, round(S(sh[3])))
            d.line(pts, fill=col, width=wd, joint="curve")
            for x, y in pts:
                d.ellipse((x - wd / 2, y - wd / 2, x + wd / 2, y + wd / 2), fill=col)
        elif t == "poly":
            pts = [(S(x), S(y)) for x, y in sh[1]]
            col = _rgba(sh[2])
            d.polygon(pts, fill=col)
            d.line(pts + [pts[0]], fill=col, width=round(S(1.4)), joint="curve")
        elif t == "circle":
            _, cx, cy, r, col, wd = sh
            bx = (S(cx - r), S(cy - r), S(cx + r), S(cy + r))
            if wd:
                d.ellipse(bx, outline=_rgba(col), width=max(1, round(S(wd))))
            else:
                d.ellipse(bx, fill=_rgba(col))
        elif t == "rrect":
            _, x0, y0, x1, y1, r, col, wd = sh
            if x1 - x0 < 0.5 or y1 - y0 < 0.5:
                continue
            bx = (S(x0), S(y0), S(x1), S(y1))
            r = min(r, (x1 - x0) / 2, (y1 - y0) / 2)
            if wd:
                d.rounded_rectangle(bx, radius=S(r), outline=_rgba(col), width=max(1, round(S(wd))))
            else:
                d.rounded_rectangle(bx, radius=S(r), fill=_rgba(col))
        elif t == "arc":
            # Tk считает углы против часовой стрелки, Pillow — по часовой
            _, cx, cy, r, start, ext, col, wd = sh
            d.arc((S(cx - r), S(cy - r), S(cx + r), S(cy + r)), start=-(start + ext), end=-start,
                  fill=_rgba(col), width=max(1, round(S(wd))))
    return img.resize((max(1, w), max(1, h)), Image.LANCZOS)


_IMG_CACHE = {}


def paint(c, w, h, shapes, tag="paint", x=0, y=0, clear=True):
    """Нарисовать фигуры в прямоугольнике w×h с левым верхним углом (x, y)."""
    tags = (tag,) if isinstance(tag, str) else tuple(tag)
    if clear:
        c.delete(tags[0])
    if not shapes:
        return
    if IS_MAC:
        before = set(c.find_all())
        for sh in shapes:
            _tk_shape(c, sh)
        for item in set(c.find_all()) - before:
            for t in tags:
                c.addtag_withtag(t, item)
            if x or y:
                c.move(item, x, y)
        return
    from PIL import ImageTk
    w, h = int(round(w)), int(round(h))
    key = (w, h, repr(shapes))
    img = _IMG_CACHE.get(key)
    if img is None:
        img = _IMG_CACHE[key] = ImageTk.PhotoImage(_pil_render(w, h, shapes), master=c)
    c.create_image(x, y, anchor="nw", image=img, tags=tags)


# --- базовые виджеты ------------------------------------------------------------------------
def bg_of(parent):
    try:
        return parent.cget("bg")
    except tk.TclError:
        return C["bg"]


def label(parent, text="", size=13, color=None, weight="normal", mono=False, bg=None, **kw):
    return tk.Label(parent, text=text, fg=color or C["text"], bg=bg or bg_of(parent),
                    font=font(size, weight, mono), bd=0, padx=0, pady=0, **kw)


def autowrap(lbl, ref=None, pad=0):
    """Перенос строк по ширине ref (по умолчанию — родителя): текст подстраивается под размер окна."""
    ref = ref or lbl.master

    def f(e):
        w = max(80, e.width - pad)
        if int(float(lbl.cget("wraplength") or 0)) != w:
            lbl.configure(wraplength=w)
    ref.bind("<Configure>", f, add="+")
    return lbl


def _wheel_units(e):
    if getattr(e, "num", None) == 4:
        return -1
    if getattr(e, "num", None) == 5:
        return 1
    d = e.delta
    if IS_MAC:
        return -d if abs(d) < 40 else -int(d / 40)
    return -int(d / 120) or (-1 if d > 0 else 1)


class ScrollArea(tk.Frame):
    """Прокручиваемая область: содержимое в .body; тонкая полоса справа появляется, когда не влезает."""

    def __init__(self, parent, bg=None):
        bg = bg or bg_of(parent)
        super().__init__(parent, bg=bg)
        self.cv = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0, width=10, height=10, yscrollincrement=24)
        self.bar = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0, width=10)
        self.bar.pack(side="right", fill="y")
        self.cv.pack(side="left", fill="both", expand=True)
        self.body = tk.Frame(self.cv, bg=bg)
        self.win = self.cv.create_window(0, 0, anchor="nw", window=self.body)
        self.body.bind("<Configure>", lambda e: self._sync())
        self.cv.bind("<Configure>", self._cv_conf)
        self.cv.configure(yscrollcommand=lambda a, b: self._draw_bar())
        self.bar.bind("<ButtonPress-1>", self._bar_press)
        self.bar.bind("<B1-Motion>", self._bar_drag)
        for w in (self, self.cv, self.body):
            w.bind("<Enter>", lambda e: self._wheel(True), add="+")
            w.bind("<Leave>", lambda e: self._leave(e), add="+")
        self._grab = None

    def _cv_conf(self, e):
        self.cv.itemconfigure(self.win, width=e.width)
        self._sync()

    def _sync(self):
        h = self.body.winfo_reqheight()
        self.cv.configure(scrollregion=(0, 0, self.cv.winfo_width(), h))
        if h <= self.cv.winfo_height():
            self.cv.yview_moveto(0)
        self._draw_bar()

    def overflow(self):
        return self.body.winfo_reqheight() > self.cv.winfo_height() + 1

    def _draw_bar(self):
        b = self.bar
        b.delete("all")
        if not self.overflow():
            return
        h = b.winfo_height()
        a, z = self.cv.yview()
        y0, y1 = a * h, max(a * h + 24, z * h)
        paint(b, 10, h, box(3, y0 + 2, 9, y1 - 2, 3, C["hover"]), tag="thumb")

    def _bar_press(self, e):
        a, z = self.cv.yview()
        h = max(1, self.bar.winfo_height())
        if not (a * h <= e.y <= z * h):
            self.cv.yview_moveto(max(0.0, e.y / h - (z - a) / 2))
        self._grab = (e.y, self.cv.yview()[0])

    def _bar_drag(self, e):
        if self._grab:
            y, a = self._grab
            self.cv.yview_moveto(a + (e.y - y) / max(1, self.bar.winfo_height()))

    def _on_wheel(self, e):
        if self.overflow():
            self.cv.yview_scroll(_wheel_units(e), "units")

    def _wheel(self, on):
        root = self.winfo_toplevel()
        if on:
            root.bind_all("<MouseWheel>", self._on_wheel)
            root.bind_all("<Button-4>", self._on_wheel)
            root.bind_all("<Button-5>", self._on_wheel)
        else:
            for s in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                root.unbind_all(s)

    def _leave(self, e):
        x, y = self.winfo_pointerxy()
        w = self.winfo_containing(x, y)
        while w is not None and w is not self:
            w = w.master
        if w is None:
            self._wheel(False)

    def to_top(self):
        self.cv.yview_moveto(0)


class Tooltip:
    def __init__(self, widget, text_fn):
        self.w, self.text_fn = widget, text_fn
        self.win = self.job = None
        widget.bind("<Enter>", self._enter, add="+")
        widget.bind("<Leave>", self._leave, add="+")
        widget.bind("<ButtonPress>", self._leave, add="+")

    def _enter(self, _):
        self.job = self.w.after(650, self._show)

    def _leave(self, _):
        if self.job:
            self.w.after_cancel(self.job)
            self.job = None
        if self.win:
            self.win.destroy()
            self.win = None

    def _show(self):
        self.job = None
        text = self.text_fn()
        if not text:
            return
        try:
            if not self.w.winfo_viewable():
                return
        except tk.TclError:
            return
        self.win = tw = tk.Toplevel(self.w, bg=C["elev"])
        tw.withdraw()
        if sys.platform == "darwin":
            # на Mac overrideredirect-окно обрезается до случайного размера — у системы есть стиль «подсказка»
            try:
                tw.tk.call("::tk::unsupported::MacWindowStyle", "style", tw._w, "help", "noActivates")
            except tk.TclError:
                tw.wm_overrideredirect(True)
        else:
            tw.wm_overrideredirect(True)
        try:
            tw.attributes("-topmost", True)
        except tk.TclError:
            pass
        lbl = tk.Label(tw, text=text, bg=C["elev"], fg=C["text"], padx=10, pady=6, font=font(12),
                       wraplength=300, justify="left", bd=0, highlightthickness=0)
        lbl.pack()
        tw.update_idletasks()
        w, h = lbl.winfo_reqwidth(), lbl.winfo_reqheight()
        top = self.w.winfo_toplevel()
        tx, tw_, ty, th = top.winfo_rootx(), top.winfo_width(), top.winfo_rooty(), top.winfo_height()
        x = self.w.winfo_rootx() + self.w.winfo_width() // 2 - w // 2
        y = self.w.winfo_rooty() + self.w.winfo_height() + 6
        if y + h > ty + th and self.w.winfo_rooty() - h - 6 >= ty:  # снизу за окном — над кнопкой
            y = self.w.winfo_rooty() - h - 6
        # не вылезать за края своего окна (у окна телефона кнопки у самого края)
        x = max(tx + 4, min(x, tx + tw_ - w - 4)) if w + 8 <= tw_ else tx + (tw_ - w) // 2
        tw.wm_geometry(f"{w}x{h}+{x}+{y}")
        tw.deiconify()


class _Canvas(tk.Canvas):
    def __init__(self, parent, w, h, bg=None):
        super().__init__(parent, width=w, height=h, bg=bg or bg_of(parent), highlightthickness=0, bd=0)

    def size(self):
        w, h = self.winfo_width(), self.winfo_height()
        if w <= 1:
            w = int(self.cget("width"))
        if h <= 1:
            h = int(self.cget("height"))
        return w, h


class IconButton(_Canvas):
    """Квадратная кнопка с иконкой. tone: "" — обычная, "raised" — с подложкой, "warn" — янтарная,
    "rec" — с подложкой и красной иконкой (кнопка записи)."""
    SIZE = 36
    GLYPH = 20

    def __init__(self, parent, icon, command, tip="", bg=None, size=None, glyph=None):
        self.s, self.g = size or self.SIZE, glyph or self.GLYPH
        super().__init__(parent, self.s, self.s, bg)
        self.icon, self.command, self.tip, self.tone = icon, command, tip, ""
        self.enabled = True
        self.hover = self.pressed = False
        self.bind("<Enter>", lambda e: self._set(hover=True))
        self.bind("<Leave>", lambda e: self._set(hover=False, pressed=False))
        self.bind("<ButtonPress-1>", lambda e: self._set(pressed=True))
        self.bind("<ButtonRelease-1>", self._release)
        Tooltip(self, lambda: self.tip)
        self._draw()

    def set(self, icon=None, enabled=None, tip=None, tone=None):
        changed = False
        for k, v in (("icon", icon), ("enabled", enabled), ("tip", tip), ("tone", tone)):
            if v is not None and getattr(self, k) != v:
                setattr(self, k, v)
                changed = True
        if changed:
            self._draw()

    def _set(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self._draw()

    def _draw(self):
        s, g = self.s, self.g
        fill, color = None, C["text"]
        if self.enabled:
            raised = self.tone in ("raised", "warn", "rec")
            if self.pressed:
                fill = C["press"]
            elif self.hover:
                fill = C["press"] if raised else C["hover"]
            elif raised:
                fill = C["hover"]
            if self.tone == "warn":
                color = C["amber_text"]
            elif self.tone == "rec":
                color = C["red"]
        else:
            color = C["dim"]
        shapes = box(0, 0, s, s, 9, fill) + icon_shapes(self.icon, (s - g) / 2, (s - g) / 2, g, color)
        self.configure(cursor="")
        paint(self, s, s, shapes)

    def _release(self, e):
        self._set(pressed=False)
        if self.enabled and 0 <= e.x < self.s and 0 <= e.y < self.s:
            self.command()


class RecPill(_Canvas):
    """Плашка записи: «● Запись» → красная с таймером → янтарная «Пауза» → «Сохранение»."""
    H = 32

    def __init__(self, parent, command, bg=None):
        super().__init__(parent, 84, self.H, bg)
        self.command = command
        self.state, self.text, self.enabled, self.hover, self.blink, self.spin = "idle", "Запись", True, False, True, 0
        self.bind("<Enter>", lambda e: self._h(True))
        self.bind("<Leave>", lambda e: self._h(False))
        self.bind("<ButtonRelease-1>", lambda e: self.clickable() and self.command())
        Tooltip(self, lambda: {"idle": "Начать запись  (Ctrl+R)", "paused": "Продолжить запись  (Ctrl+P)"}
                .get(self.state, "") if self.clickable() else "")
        self._draw()

    def clickable(self):
        return self.enabled and self.state in ("idle", "paused")

    def _h(self, v):
        self.hover = v
        self._draw()

    def set(self, state, text, enabled=True, blink=True, spin=0):
        new = (state, text, enabled, blink, spin)
        if new != (self.state, self.text, self.enabled, self.blink, self.spin):
            self.state, self.text, self.enabled, self.blink, self.spin = new
            self._draw()

    def _font(self):
        if self.state in ("recording", "paused"):
            return font(14, "semibold", mono=True)
        return font(13, "semibold")

    def _draw(self):
        H, st = self.H, self.state
        tx = 34 if st == "saving" else 28
        W = max(84, int(tx + measure(self._font(), self.text) + 14))
        if int(self.cget("width")) != W:
            self.configure(width=W)
        cy = H / 2
        icon = []
        if st == "recording":
            bg, fg = C["rec"], "#FFFFFF"
            icon = [("circle", 15, cy, 5, "#FFFFFF" if self.blink else C["rec_dim"], None)]
        elif st == "paused":
            bg = C["amber_hover"] if (self.hover and self.enabled) else C["amber_bg"]
            fg = C["amber_text"]
            icon = [("rrect", 11.5, cy - 5, 14.5, cy + 5, 1, fg, None), ("rrect", 17.5, cy - 5, 20.5, cy + 5, 1, fg, None)]
        elif st == "saving":
            bg, fg = C["elev"], C["text2"]
            icon = [("circle", 19, cy, 6, "#4A4D58", 2), ("arc", 19, cy, 6, self.spin, 100, C["text"], 2)]
        elif self.enabled:
            bg, fg = (C["hover"] if self.hover else C["elev"]), C["text"]
            icon = [("circle", 15, cy, 5, C["red"], None)]
        else:
            bg, fg = "#1F2026", C["dim"]
            icon = [("circle", 15, cy, 5, C["off"], None)]
        paint(self, W, H, box(0, 0, W, H, H / 2, bg) + icon)
        self.delete("txt")
        self.create_text(tx, cy, text=self.text, anchor="w", fill=fg, tags=("txt",), font=self._font())
        self.configure(cursor="")


class Button(_Canvas):
    """Кнопка: primary — светлая, secondary — с рамкой, quiet — тёмная плашка."""
    STYLES = {
        "primary": dict(bg=C["light"], hover=C["light_hover"], press=C["light_press"], fg=C["on_light"], line=None),
        "secondary": dict(bg=None, hover=C["elev"], press=C["hover"], fg=C["text"], line=C["field_line"]),
        "quiet": dict(bg=C["elev"], hover=C["hover"], press=C["press"], fg=C["text"], line=None),
    }

    def __init__(self, parent, text, command, kind="primary", icon=None, height=40, radius=10, size=14,
                 width=None, bg=None, tip=None):
        self.text, self.command, self.kind, self.icon = text, command, kind, icon
        self.r, self.fs, self.fixed_w = radius, size, width
        self.enabled, self.hover, self.pressed = True, False, False
        self.tip = tip
        super().__init__(parent, width or self._natural(), height, bg)
        self.bind("<Enter>", lambda e: self._set(hover=True))
        self.bind("<Leave>", lambda e: self._set(hover=False, pressed=False))
        self.bind("<ButtonPress-1>", lambda e: self._set(pressed=True))
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Configure>", lambda e: self._draw())
        if tip:
            Tooltip(self, lambda: self.tip)
        self._draw()

    def _font(self):
        return font(self.fs, "semibold")

    def _natural(self):
        w = measure(self._font(), self.text) + (2 * 16 if self.fs >= 14 else 2 * 12)
        return int(w + (self.fs + 4 + 6 if self.icon else 0))

    def set(self, text=None, enabled=None, tip=None):
        changed = False
        for k, v in (("text", text), ("enabled", enabled), ("tip", tip)):
            if v is not None and getattr(self, k) != v:
                setattr(self, k, v)
                changed = True
        if changed:
            if not self.fixed_w:
                self.configure(width=self._natural())
            self._draw()

    def _set(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self._draw()

    def _draw(self):
        w, h = self.size()
        st = self.STYLES[self.kind]
        if self.enabled:
            fill = st["press"] if self.pressed else (st["hover"] if self.hover else st["bg"])
            line, fg = st["line"], st["fg"]
        else:
            fill = C["elev"] if self.kind != "secondary" else None
            line = C["line"] if self.kind == "secondary" else None
            fg = C["dim"]
        shapes = box(0, 0, w, h, self.r, fill, line)
        tw = measure(self._font(), self.text)
        isz = self.fs + 4
        total = tw + (isz + 6 if self.icon else 0)
        x = (w - total) / 2
        if self.icon:
            shapes += icon_shapes(self.icon, x, (h - isz) / 2, isz, fg)
            x += isz + 6
        paint(self, w, h, shapes)
        self.delete("txt")
        self.create_text(x, h / 2, text=self.text, anchor="w", fill=fg, font=self._font(), tags=("txt",))
        self.configure(cursor="")

    def _release(self, e):
        self._set(pressed=False)
        w, h = self.size()
        if self.enabled and 0 <= e.x < w and 0 <= e.y < h:
            self.command()


class Segmented(_Canvas):
    """Переключатель-сегменты (вкладки режимов, размер окна)."""

    def __init__(self, parent, options, variable, command=None, height=40, radius=10, size=13, bg=None):
        super().__init__(parent, 240, height, bg)
        self.options, self.var, self.command = options, variable, command
        self.r, self.fs = radius, size
        self.disabled, self.tips = set(), {}
        self.enabled, self.hover = True, None
        variable.trace_add("write", lambda *a: self._draw())
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Motion>", self._motion)
        self.bind("<Leave>", lambda e: self._hover(None))
        self.bind("<ButtonPress-1>", self._click)  # переключаем сразу по нажатию
        Tooltip(self, lambda: self.tips.get(self.hover, ""))
        self._draw()

    def disable(self, value, tip=""):
        self.disabled.add(value)
        self.tips[value] = tip
        self._draw()

    def set_enabled(self, on):
        if on != self.enabled:
            self.enabled = on
            self._draw()

    def set_disabled(self, tips):
        """Недоступные сейчас вкладки: {значение: подсказка}."""
        if tips != self.tips or set(tips) != self.disabled:
            self.tips, self.disabled = dict(tips), set(tips)
            self._draw()

    def _segments(self):
        w, h = self.size()
        n, pad, gap = len(self.options), 3, 2
        sw = (w - 2 * pad - gap * (n - 1)) / n
        return [(pad + i * (sw + gap), pad + i * (sw + gap) + sw) for i in range(n)], pad

    def _at(self, x):
        segs, _ = self._segments()
        for (x0, x1), (val, _) in zip(segs, self.options):
            if x0 <= x <= x1:
                return val
        return None

    def _hover(self, v):
        if v != self.hover:
            self.hover = v
            self._draw()

    def _motion(self, e):
        self._hover(self._at(e.x))

    def _click(self, e):
        v = self._at(e.x)
        if v is None or not self.enabled or v in self.disabled or v == self.var.get():
            return
        self.var.set(v)
        if self.command:
            self.command()

    def _draw(self):
        w, h = self.size()
        segs, pad = self._segments()
        cur = self.var.get()
        shapes = box(0, 0, w, h, self.r, C["field"], C["line"])
        for (x0, x1), (val, _) in zip(segs, self.options):
            if val == cur:
                shapes += box(x0, pad, x1, h - pad, self.r - 2, C["hover"] if self.enabled else C["elev"])
            elif val == self.hover and self.enabled and val not in self.disabled:
                shapes += box(x0, pad, x1, h - pad, self.r - 2, C["row_hover"])  # подсветка под мышью
        paint(self, w, h, shapes)
        self.delete("txt")
        for (x0, x1), (val, text) in zip(segs, self.options):
            sel = val == cur
            if val in self.disabled:
                fg = C["dim"]
            elif not self.enabled:
                fg = C["text2"] if sel else C["dim"]
            else:
                fg = C["text"] if (sel or self.hover == val) else C["text2"]
            f = font(self.fs, "semibold" if sel else "normal")
            self.create_text((x0 + x1) / 2, h / 2, text=ellipsize(f, text, x1 - x0 - 8), fill=fg, font=f,
                             tags=("txt",))
        self.configure(cursor="")


class Toggle(_Canvas):
    W, H = 40, 24

    def __init__(self, parent, variable, command=None, bg=None, style=None):
        super().__init__(parent, self.W, self.H, bg)
        self.var, self.command, self.enabled, self.style = variable, command, True, style
        variable.trace_add("write", lambda *a: self._draw())
        self.bind("<ButtonRelease-1>", lambda e: self.toggle())
        self._draw()

    def toggle(self):
        if not self.enabled:
            return
        self.var.set(not self.var.get())
        if self.command:
            self.command()

    def set_enabled(self, on):
        if on != self.enabled:
            self.enabled = on
            self._draw()

    def _draw(self):
        W, H = self.W, self.H
        on = bool(self.var.get())
        if self.style == "mac":  # как переключатель macOS в тёмной теме — в окнах трансляций
            if not self.enabled:
                track, knob = C["elev"], C["dim"]
            elif on:
                track, knob = "#6A6D7A", "#FFFFFF"
            else:
                track, knob = C["field_line"], "#B9BCC8"
        elif not self.enabled:
            track, knob = C["elev"], C["dim"]
        elif on:
            track, knob = C["light"], C["on_light"]
        else:
            track, knob = C["field_line"], C["muted"]
        kx = W - 3 - 9 if on else 3 + 9
        r = H / 2  # полоса — два круга и прямоугольник между ними: края всегда круглые
        paint(self, W, H, [("circle", r, r, r, track, None), ("circle", W - r, r, r, track, None)]
              + box(r, 0, W - r, H, 0, track) + [("circle", kx, H / 2, 9, knob, None)])
        self.configure(cursor="")


class ModeSwitch(tk.Frame):
    """«Все ×N» с переключателем в окне трансляции: включено — «Запись» пишет все открытые устройства
    в одно видео, выключено — только это. Положение задаёт окно через set() — по тому, что получилось."""

    def __init__(self, parent, command, bg=None):
        bg = bg or bg_of(parent)
        super().__init__(parent, bg=bg)
        self.command, self.tip, self.state = command, "", None
        self.var = tk.BooleanVar(value=False)
        self.lbl = label(self, "Все", 12, C["text2"], weight="semibold", bg=bg)
        self.lbl.pack(side="left", padx=(0, 6))
        self.tg = Toggle(self, self.var, self._flip, bg=bg, style="mac")
        self.tg.pack(side="left")
        self.lbl.bind("<ButtonRelease-1>", lambda e: self.tg.toggle())
        for w in (self.lbl, self.tg):
            Tooltip(w, lambda: self.tip)

    def _flip(self):
        self.var.set(not self.var.get())  # Toggle уже щёлкнул — вернуть; настоящее положение придёт в set()
        self.command()

    def set(self, n, on, can, what="телефон"):
        st = (n, on, can, what)
        if st == self.state:
            return
        self.state = st
        self.lbl.configure(text=f"Все ×{n}", fg=C["text"] if (on and can) else (C["text2"] if can else C["dim"]))
        if self.var.get() != on:
            self.var.set(on)
        self.tg.set_enabled(can)
        self.tip = (f"Включено: «Запись» пишет все {n} устройства в одно видео. Выключите — будет писаться "
                    f"только этот {what}" if on else
                    f"Выключено: «Запись» пишет только этот {what}. Включите — все {n} в одно видео")
        if not can:
            self.tip += " (переключить можно после остановки записи)"


class Field(_Canvas):
    """Поле ввода в рамке со скруглением."""

    def __init__(self, parent, variable, width=120, height=36, justify="left", size=14, bg=None):
        super().__init__(parent, width, height, bg)
        self.focus = False
        self.enabled = True
        self.entry = tk.Entry(self, textvariable=variable, bg=C["field"], fg=C["text"], insertbackground=C["text"],
                              disabledbackground=C["field"], disabledforeground=C["dim"], relief="flat", bd=0,
                              highlightthickness=0, font=font(size), justify=justify,
                              selectbackground="#3A3D48", selectforeground=C["text"], insertwidth=1)
        self.win = self.create_window(10, height / 2, anchor="w", window=self.entry, width=width - 20)
        self.entry.bind("<FocusIn>", lambda e: self._f(True))
        self.entry.bind("<FocusOut>", lambda e: self._f(False))
        self.bind("<Button-1>", lambda e: self.enabled and self.entry.focus_set())
        self.bind("<Configure>", self._conf)
        self._draw()

    def _f(self, v):
        self.focus = v
        self._draw()

    def _conf(self, e):
        self.itemconfigure(self.win, width=max(10, e.width - 20))
        self.coords(self.win, 10, e.height / 2)
        self._draw()

    def set_enabled(self, on):
        if on != self.enabled:
            self.enabled = on
            self.entry.configure(state="normal" if on else "disabled")
            self._draw()

    def _draw(self):
        w, h = self.size()
        line = C["field_focus"] if (self.focus and self.enabled) else (C["field_line"] if self.enabled else C["line"])
        paint(self, w, h, box(0, 0, w, h, 6, C["field"], line))
        self.tag_lower("paint")


class Card(tk.Frame):
    """Скруглённая карточка. Содержимое кладётся в .body (обычный Frame с фоном карточки);
    скругление рисуется на холсте позади него, размер карточки — по содержимому."""

    def __init__(self, parent, fill=None, outline=None, radius=12, pad=16):
        super().__init__(parent, bg=bg_of(parent))
        self.fill, self.outline = fill or C["panel"], outline if outline is not None else C["line"]
        self.r = radius
        self.bgc = tk.Canvas(self, bg=bg_of(parent), highlightthickness=0, bd=0, width=1, height=1)
        self.bgc.place(x=0, y=0, relwidth=1, relheight=1)
        self.bgc.tk.call("lower", self.bgc._w)
        self.body = tk.Frame(self, bg=self.fill)
        self.body.pack(fill="both", expand=True, padx=pad, pady=pad)
        self.bind("<Configure>", lambda e: self._draw(e.width, e.height))

    def _draw(self, w, h):
        if w > 1 and h > 1:
            paint(self.bgc, w, h, box(0, 0, w, h, self.r, self.fill, self.outline or None))


class DeviceRow(_Canvas):
    """Строка устройства с галочкой (или «радио»), названием, подписью и статусом."""
    H = 56

    def __init__(self, parent, title, subtitle, status, command, checked=False, enabled=True, radio=False,
                 bg=None):
        super().__init__(parent, 300, self.H, bg)
        self.title, self.subtitle, self.status = title, subtitle, status  # status: ("ok"|"wait", текст)
        self.command, self.checked, self.enabled, self.radio = command, checked, enabled, radio
        self.hover = False
        self.bind("<Enter>", lambda e: self._h(True))
        self.bind("<Leave>", lambda e: self._h(False))
        self.live = False  # устройство уже в окне: клик показывает окно, даже если строка неактивна
        self.bind("<ButtonRelease-1>", lambda e: (self.enabled or self.live) and self.command(self))
        Tooltip(self, lambda: "Нажмите, чтобы показать окно трансляции" if self.live else "")
        self.bind("<Configure>", lambda e: self._draw())
        self._draw()

    def _h(self, v):
        self.hover = v
        self._draw()

    def set(self, checked=None, enabled=None):
        changed = False
        for k, v in (("checked", checked), ("enabled", enabled)):
            if v is not None and getattr(self, k) != v:
                setattr(self, k, v)
                changed = True
        if changed:
            self._draw()

    def _draw(self):
        w, h = self.size()
        cy = h / 2
        fill = C["elev"] if self.checked else (C["row_hover"] if self.hover and self.enabled else None)
        shapes = box(0, 0, w, h, 8, fill)
        x, s = 12, 18
        y = cy - s / 2
        if self.radio:
            if self.checked:
                shapes += [("circle", x + 9, cy, 9, C["light"], None), ("circle", x + 9, cy, 3.6, C["on_light"], None)]
            else:
                shapes += [("circle", x + 9, cy, 8.25, C["dim"] if self.enabled else C["off"], 1.5)]
        elif self.checked:
            shapes += box(x, y, x + s, y + s, 4, C["light"] if self.enabled else C["dim"])
            shapes += icon_shapes("check", x + 1.5, y + 1.5, s - 3, C["on_light"])
        else:
            shapes += box(x, y, x + s, y + s, 4, None, C["dim"] if self.enabled else C["off"], 1.5)
        chip_w = 0
        if self.status:
            kind, text = self.status
            cf = font(12)
            chip_w = measure(cf, text) + 14
            dot = {"ok": C["ok"], "wait": C["amber"], "live": C["text"]}.get(kind, C["dim"])
            shapes.append(("circle", w - 12 - chip_w + 4, cy, 4, dot, None))
        paint(self, w, h, shapes)
        self.delete("txt")
        tx = x + s + 12
        maxw = w - tx - 12 - (chip_w + 12 if chip_w else 0)
        tf, sf = font(14, "semibold"), font(12)
        self.create_text(tx, cy - 9, text=ellipsize(tf, self.title, maxw), anchor="w", font=tf, tags=("txt",),
                         fill=C["text"] if self.enabled else C["text2"])
        self.create_text(tx, cy + 10, text=ellipsize(sf, self.subtitle, maxw), anchor="w", font=sf,
                         fill=C["muted"], tags=("txt",))
        if self.status:
            kind, text = self.status
            col = {"ok": C["ok_text"], "wait": C["amber_text"], "live": C["text2"]}.get(kind, C["muted"])
            self.create_text(w - 12, cy, text=text, anchor="e", font=font(12), fill=col, tags=("txt",))
        self.configure(cursor="")


class LogoTile(_Canvas):
    def __init__(self, parent, size=32, bg=None):
        super().__init__(parent, size, size, bg)
        paint(self, size, size, box(0, 0, size, size, 9, C["panel"], C["line"])
              + [("circle", size / 2, size / 2, 5.5, C["red"], None)])


def divider(parent, color=None):
    return tk.Frame(parent, bg=color or C["line"], height=1)
