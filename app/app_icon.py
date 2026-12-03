"""Иконка Takeone: телефон с красной точкой записи. badge="usb" / "wifi" — значок в углу
для окон iPhone по кабелю и по Wi-Fi, чтобы в Dock их было видно и не путать с главным окном;
badge="android" — у самой Takeone, пока открыты трансляции Android."""
import os

from PIL import Image, ImageDraw

BG = (28, 32, 44, 255)
LIGHT = (236, 240, 247, 255)
SCREEN = (58, 66, 88, 255)
RED = (235, 64, 52, 255)
INK = (24, 20, 22, 255)
BLUE = (64, 140, 255, 255)
GREEN = (61, 200, 120, 255)


def draw(size=1024, badge=None):
    S = 1024
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # фон — тёмный скруглённый квадрат
    d.rounded_rectangle([40, 40, S - 40, S - 40], radius=220, fill=BG)
    # телефон
    d.rounded_rectangle([300, 170, 724, 854], radius=70, fill=LIGHT)
    d.rounded_rectangle([330, 230, 694, 794], radius=24, fill=SCREEN)
    d.rounded_rectangle([462, 192, 562, 210], radius=9, fill=SCREEN)
    # божья коровка в углу (вместо красной точки записи): красная спинка, чёрная голова, пятнышки
    cx, cy, r = 700, 720, 170
    d.ellipse([cx - r - 22, cy - r - 22, cx + r + 22, cy + r + 22], fill=BG)
    _ladybug(d, cx, cy, r)
    if badge:
        _badge(d, badge)
    return img if size == S else img.resize((size, size), Image.LANCZOS)


def _ladybug(d, cx, cy, r):
    def ell(x, y, rx, ry, fill):
        d.ellipse([cx + x - rx, cy + y - ry, cx + x + rx, cy + y + ry], fill=fill)
    lw = max(2, int(0.045 * r))
    for sx in (-1, 1):                                            # усики
        d.line([cx + sx * 0.16 * r, cy - 0.86 * r, cx + sx * 0.36 * r, cy - 1.08 * r], fill=LIGHT, width=lw)
    d.ellipse([cx - 0.48 * r, cy - 0.98 * r, cx + 0.48 * r, cy - 0.24 * r], fill=INK,
              outline=LIGHT, width=lw)                            # голова (светлый контур — видна на тёмном фоне)
    ell(0, 0.12 * r, 0.86 * r, 0.86 * r, RED)                     # спинка
    d.line([cx, cy - 0.5 * r, cx, cy + 0.98 * r], fill=INK, width=int(0.07 * r))  # между крыльями
    for sx in (-1, 1):                                            # пятнышки
        ell(sx * 0.44 * r, -0.12 * r, 0.16 * r, 0.16 * r, INK)
        ell(sx * 0.5 * r, 0.36 * r, 0.15 * r, 0.15 * r, INK)
        ell(sx * 0.24 * r, 0.72 * r, 0.12 * r, 0.12 * r, INK)
        ell(sx * 0.19 * r, -0.66 * r, 0.075 * r, 0.075 * r, (255, 255, 255, 255))  # глаза
    ell(-0.5 * r, -0.28 * r, 0.12 * r, 0.07 * r, (255, 150, 140, 255))  # блик


def _badge(d, kind):
    # кружок в левом верхнем углу: синий — iPhone, зелёный — Android
    cx, cy, r = 300, 290, 165
    d.ellipse([cx - r - 22, cy - r - 22, cx + r + 22, cy + r + 22], fill=BG)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=GREEN if kind == "android" else BLUE)
    w = (255, 255, 255, 255)
    if kind == "android":  # голова робота Android: полукруг, глаза, антенны
        hy = cy + 50
        d.line([cx - 50, hy - 75, cx - 82, hy - 122], fill=w, width=16)
        d.line([cx + 50, hy - 75, cx + 82, hy - 122], fill=w, width=16)
        d.pieslice([cx - 105, hy - 105, cx + 105, hy + 105], 180, 360, fill=w)
        for ex in (cx - 45, cx + 45):
            d.ellipse([ex - 15, hy - 52, ex + 15, hy - 22], fill=GREEN)
    elif kind == "wifi":
        oy = cy + 70  # центр дуг — внизу кружка
        for rad in (190, 128, 66):
            d.arc([cx - rad, oy - rad, cx + rad, oy + rad], 225, 315, fill=w, width=30)
        d.ellipse([cx - 22, oy - 22, cx + 22, oy + 22], fill=w)
    else:  # usb — штекер с кабелем
        d.rounded_rectangle([cx - 52, cy - 105, cx + 52, cy + 5], radius=16, fill=w)       # корпус
        d.rectangle([cx - 30, cy - 145, cx + 30, cy - 105], fill=w)                         # контакт
        d.rounded_rectangle([cx - 15, cy + 5, cx + 15, cy + 115], radius=12, fill=w)        # кабель


def ensure_png(folder, badge=None, size=512):
    """Нарисовать иконку в PNG (один раз) и вернуть путь."""
    path = os.path.join(folder, f"icon_{badge or 'app'}_v2.png")  # v2 — с божьей коровкой
    if not os.path.exists(path):
        os.makedirs(folder, exist_ok=True)
        draw(size, badge).save(path)
    return path
