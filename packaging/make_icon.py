"""Рисует иконку Takeone (телефон с красной точкой записи) в icon.png / icon.ico / icon.icns.
Сам рисунок — в app/app_icon.py (им же приложение рисует иконки окон iPhone).
Использование: python make_icon.py <папка-вывода>"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import app_icon  # noqa: E402

out = sys.argv[1] if len(sys.argv) > 1 else "."
os.makedirs(out, exist_ok=True)

img = app_icon.draw()
img.save(os.path.join(out, "icon.png"))
img.save(os.path.join(out, "icon.ico"), sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
img.save(os.path.join(out, "icon.icns"))
print("icon written to", out)
