"""Окно «Сохранить запись» в стиле Takeone: своё название, папка и формат.
Папка и формат запоминаются между запусками (~/.takeone/save_prefs.json)."""
import json
import os
import re
import tkinter as tk
from tkinter import filedialog, messagebox

import ui_kit as ui
from ui_kit import C, IS_MAC

PREFS = os.path.join(os.path.expanduser("~"), ".takeone", "save_prefs.json")
FORMATS = {"android": ("mp4", "mkv"), "airplay": ("mp4", "mkv"), "ios": ("mp4", "mov"), "edit": ("mp4", "mkv", "mov", "gif")}
BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def load_prefs():
    try:
        with open(PREFS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_prefs(p):
    try:
        os.makedirs(os.path.dirname(PREFS), exist_ok=True)
        with open(PREFS, "w", encoding="utf-8") as f:
            json.dump(p, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


def last_dir(default):
    d = load_prefs().get("dir")
    return d if d and os.path.isdir(d) else default


def clean_name(name):
    name = re.sub(r"\s+", " ", BAD.sub(" ", name)).strip(" ._")  # «Баг: магазин/покупка?» → «Баг магазин покупка»
    root, ext = os.path.splitext(name)
    if ext.lower() in (".mp4", ".mkv", ".mov", ".m4v"):
        name = root
    return name[:180]


def short_path(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path.startswith(home) else path


class SaveDialog(tk.Toplevel):
    W = 460

    def __init__(self, parent, app_name, name, kind="android", title="Сохранить запись", info="",
                 can_delete=True, folder=None):
        # у какого окна показать: у окна Takeone, где нажали, — или отдельно, у окна iPhone
        # (его рисует другая программа). Главное окно Takeone ради диалога не открываем.
        top, near, self.source = dialog_spot(parent)
        self.standalone = top is None
        super().__init__(top or tk._default_root, bg=C["bg"])
        self.app_name, self.kind, self.can_delete = app_name, kind, can_delete
        self.result = ("cancel", None)
        prefs = load_prefs()
        self.folder = folder or last_dir(os.path.expanduser("~"))
        fmts = FORMATS.get(kind, ("mp4",))
        ext = prefs.get(f"ext_{kind}", fmts[0])
        self.ext = tk.StringVar(value=ext if ext in fmts else fmts[0])
        self.name = tk.StringVar(value=name)
        self.title(title)
        self.resizable(False, False)
        if top is not None:
            self.transient(top)
        self.protocol("WM_DELETE_WINDOW", self._close)

        W = self.W
        box = tk.Frame(self, bg=C["bg"], padx=22, pady=20)
        box.pack(fill="both")
        tk.Frame(box, bg=C["bg"], width=W - 44, height=0).pack()
        ui.label(box, title, 17, weight="semibold").pack(anchor="w")
        if info:
            ui.label(box, info, 12, C["muted"]).pack(anchor="w", pady=(2, 0))

        ui.label(box, "Название", 12, C["text2"]).pack(anchor="w", pady=(18, 6))
        row = tk.Frame(box, bg=C["bg"])
        row.pack(fill="x")
        self.ext_lbl = ui.label(row, "", 13, C["text2"], mono=True)
        self.ext_lbl.pack(side="right", padx=(8, 0))
        self.f_name = ui.Field(row, self.name, width=300)
        self.f_name.pack(side="left", fill="x", expand=True)
        self.err = ui.label(box, "", 12, C["amber_text"])
        self.err.pack(anchor="w")

        ui.label(box, "Папка", 12, C["text2"]).pack(anchor="w", pady=(8, 6))
        row = tk.Frame(box, bg=C["bg"])
        row.pack(fill="x")
        b = ui.Button(row, "Изменить…", self._pick_folder, kind="secondary", icon="folder", height=36, radius=8,
                      size=13)
        b.pack(side="right", padx=(8, 0))
        self.folder_w = W - 44 - int(b.cget("width")) - 8 - 16 - 8  # ширина под путь — постоянная
        self.folder_card = ui.Card(row, pad=8, radius=6, fill=C["field"], outline=C["field_line"])
        self.folder_card.pack(side="left", fill="x", expand=True)
        self.folder_lbl = ui.label(self.folder_card.body, "", 13, C["text"], anchor="w")
        self.folder_lbl.pack(fill="x", padx=2)
        self._show_folder()

        if len(fmts) > 1:
            ui.label(box, "Формат", 12, C["text2"]).pack(anchor="w", pady=(16, 6))
            labels = {"mp4": "MP4 — для всех", "mkv": "MKV", "mov": "MOV", "gif": "GIF"}
            ui.Segmented(box, [(f, labels.get(f, f.upper())) for f in fmts], self.ext, self._ext_changed,
                         height=36, radius=9).pack(fill="x")

        ui.label(box, "Папка и формат запомнятся для следующих записей.", 12, C["muted"]).pack(anchor="w",
                                                                                              pady=(14, 0))
        btns = tk.Frame(box, bg=C["bg"])
        btns.pack(fill="x", pady=(18, 0))
        ui.Button(btns, "Сохранить", self._save, kind="primary", height=40, radius=10, size=14,
                  width=140).pack(side="right")
        if can_delete:
            ui.Button(btns, "Удалить запись", self._delete, kind="quiet", height=40, radius=10, size=14).pack(
                side="left")
        else:
            ui.Button(btns, "Отмена", self._cancel, kind="secondary", height=40, radius=10, size=14).pack(
                side="right", padx=(0, 8))

        self._ext_changed()
        self.bind("<Return>", lambda e: self._save())
        self.bind("<KP_Enter>", lambda e: self._save())
        self.bind("<Escape>", lambda e: self._close())
        self.update_idletasks()
        self._center(top, near)
        self.f_name.entry.focus_set()
        self.f_name.entry.select_range(0, "end")
        self.f_name.entry.icursor("end")
        try:
            self.grab_set()
        except tk.TclError:
            pass
        # поверх всех окон (и окон iPhone из других программ), чтобы диалог не потерялся
        try:
            self.lift()
            self.attributes("-topmost", True)
            if not (self.standalone and IS_MAC and self._mac_front()):
                self.focus_force()
            self.after(600, self._untop)
        except tk.TclError:
            pass

    def _mac_front(self):
        """Mac: нажали «Стоп» в окне iPhone — это окно другой программы, Takeone неактивен. Обычная
        активация вывела бы вперёд и главное окно Takeone. Сначала делаем главным и ключевым сам
        диалог — тогда вперёд выходит только он."""
        try:
            import AppKit
            import mac_video
            win = mac_video.find_nswindow(self)
            if win is None:
                return False
            win.makeKeyAndOrderFront_(None)
            if win.canBecomeMainWindow():
                win.makeMainWindow()
            AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            return True
        except Exception:  # noqa
            return False

    def _untop(self):
        try:
            self.attributes("-topmost", False)
        except tk.TclError:
            pass

    def _center(self, top, near=None):
        w, h = self.winfo_width(), self.winfo_height()
        try:
            if top is not None:
                near = (top.winfo_rootx(), top.winfo_rooty(), top.winfo_width(), top.winfo_height())
            if near:  # по центру окна, где нажали (окно iPhone может быть и на втором мониторе)
                x = near[0] + (near[2] - w) // 2
                y = near[1] + max(20, (near[3] - h) // 3)
                self.geometry(f"+{x}+{max(0, y)}")
                return
        except (tk.TclError, AttributeError, TypeError, IndexError):
            pass
        x = (self.winfo_screenwidth() - w) // 2
        y = self.winfo_screenheight() // 4
        self.geometry(f"+{max(0, x)}+{max(0, y)}")

    def _show_folder(self):
        self.folder_lbl.configure(text=ui.ellipsize(ui.font(13), short_path(self.folder), self.folder_w))

    def _ext_changed(self):
        self.ext_lbl.configure(text="." + self.ext.get())

    def _pick_folder(self):
        d = filedialog.askdirectory(parent=self, title="Куда сохранять", initialdir=self.folder, mustexist=True)
        if d:
            self.folder = d
            self._show_folder()

    def _save(self):
        name = clean_name(self.name.get())
        if not name:
            self.err.configure(text="Введите название")
            return
        if not os.path.isdir(self.folder):
            self.err.configure(text="Папки нет — выберите другую")
            return
        path = os.path.join(self.folder, f"{name}.{self.ext.get()}")
        if os.path.exists(path) and not messagebox.askyesno(
                self.app_name, f"Файл «{os.path.basename(path)}» уже есть. Заменить его?", parent=self):
            return
        p = load_prefs()
        p["dir"] = self.folder
        p[f"ext_{self.kind}"] = self.ext.get()
        save_prefs(p)
        self.result = ("save", path)
        self.destroy()

    def _delete(self):
        if messagebox.askyesno(self.app_name, "Удалить эту запись без сохранения?", parent=self):
            self.result = ("delete", None)
            self.destroy()

    def _cancel(self):
        self.result = ("cancel", None)
        self.destroy()

    def _close(self):
        if self.can_delete:
            self._delete()
        else:
            self._cancel()


OPEN = [0]  # сколько окон сохранения сейчас открыто (чтобы следующее подождало)


def dialog_spot(parent):
    """Где показать окно сохранения: (окно Takeone, None, окно) — у этого окна, оно на экране;
    (None, (x, y, ш, в) или None, окно) — отдельно: у окна трансляции другой программы (iPhone на Mac,
    UxPlay) или по центру экрана. Главное окно Takeone ради диалога не разворачиваем и вперёд не выводим."""
    try:
        top = parent.winfo_toplevel() if parent is not None else None
    except (tk.TclError, AttributeError):
        top = None
    if top is None:
        return None, None, None
    try:
        if top.winfo_viewable() and top.state() not in ("iconic", "withdrawn"):
            return top, None, top
    except tk.TclError:
        return None, None, None
    near = getattr(top, "dialog_near", None)  # пульт окна iPhone знает, где само окно iPhone
    try:
        near = near() if near is not None else None
    except Exception:  # noqa
        near = None
    return None, near, top


def visible_parent(parent):
    """У какого окна показать диалог. Если окно трансляции свёрнуто или скрыто — у главного окна:
    иначе диалог откроется за всеми окнами, его не найти, а нажатия в программе он уже заблокировал."""
    try:
        top = parent.winfo_toplevel() if parent is not None else None
        if top is not None and top.winfo_viewable() and top.state() not in ("iconic", "withdrawn"):
            return top
        root = top._root() if top is not None else tk._default_root
        if root is not None and root.state() in ("iconic", "withdrawn"):
            root.deiconify()
        return root
    except tk.TclError:
        return parent


def ask(parent, app_name, name, **kw):
    """Показать окно и дождаться ответа: ("save", путь) | ("delete", None) | ("cancel", None)."""
    OPEN[0] += 1
    try:
        d = SaveDialog(parent, app_name, name, **kw)
        d.wait_window()
        back = getattr(d.source, "dialog_done", None) if d.standalone else None
        if back is not None:  # вернуться в окно iPhone, где нажали «Стоп»
            try:
                back()
            except Exception:  # noqa
                pass
        return d.result
    finally:
        OPEN[0] -= 1


def unique_name(folder, name, ext):
    """Имя, которого ещё нет в папке: «имя», «имя (2)», «имя (3)»…"""
    cand, n = name, 2
    while os.path.exists(os.path.join(folder, f"{cand}.{ext}")):
        cand, n = f"{name} ({n})", n + 1
    return cand
