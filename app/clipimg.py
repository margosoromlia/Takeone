"""Картинка и текст в буфер обмена (скриншот — сразу вставить в Slack, YouTrack, Telegram по Cmd/Ctrl+V;
текст, скопированный на телефоне, — сразу вставить на Mac).

Tk умеет класть в буфер только текст, поэтому — напрямую через систему:
macOS — NSPasteboard (PNG и TIFF), Windows — CF_DIB и формат «PNG».
encode() — медленная часть (сжатие), её делаем в фоне; put() — быстрая, в главном потоке.
"""
import io
import sys
import time

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform.startswith("win")


def supported():
    return IS_MAC or IS_WIN


def encode(img):
    """Подготовить картинку (PIL.Image) для буфера. В фоновом потоке."""
    rgb = img.convert("RGB")
    png = io.BytesIO()
    rgb.save(png, "PNG", compress_level=3)
    data = {"png": png.getvalue()}
    if IS_MAC:
        tiff = io.BytesIO()
        rgb.save(tiff, "TIFF")
        data["tiff"] = tiff.getvalue()
    elif IS_WIN:
        bmp = io.BytesIO()
        rgb.save(bmp, "BMP")
        data["dib"] = bmp.getvalue()[14:]  # DIB = BMP без 14-байтового заголовка файла
    return data


def put(data):
    """Положить подготовленную картинку в буфер обмена. True — получилось."""
    try:
        if IS_MAC:
            return _put_mac(data)
        if IS_WIN:
            return _put_win(data)
    except Exception:  # noqa — не получилось: скриншот всё равно сохранён файлом
        return False
    return False


def copy_image(img):
    return put(encode(img))


def put_text(text):
    """Текст — в буфер обмена Mac сразу и надёжно (через NSPasteboard). Буфер Tk на Mac отдаёт текст
    другим программам «по запросу» и не всегда успевает — после закрытия Takeone текст и вовсе пропадает.
    True — получилось; иначе (не Mac, ошибка) — пусть кладёт Tk."""
    if not IS_MAC:
        return False
    try:
        from AppKit import NSPasteboard, NSPasteboardTypeString
        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        return bool(pb.setString_forType_(text, NSPasteboardTypeString))
    except Exception:  # noqa
        return False


def get_text():
    """Текст из буфера обмена Mac (None — не Mac или не вышло: пусть читает Tk)."""
    if not IS_MAC:
        return None
    try:
        from AppKit import NSPasteboard, NSPasteboardTypeString
        text = NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString)
        return str(text) if text is not None else ""
    except Exception:  # noqa
        return None


def _put_mac(data):
    from AppKit import NSPasteboard, NSPasteboardTypePNG, NSPasteboardTypeTIFF
    from Foundation import NSData
    pb = NSPasteboard.generalPasteboard()
    pb.clearContents()
    ok = pb.setData_forType_(NSData.dataWithBytes_length_(data["png"], len(data["png"])), NSPasteboardTypePNG)
    tiff = data.get("tiff")
    if tiff:
        ok = pb.setData_forType_(NSData.dataWithBytes_length_(tiff, len(tiff)), NSPasteboardTypeTIFF) or ok
    return bool(ok)


def _put_win(data):
    import ctypes
    from ctypes import wintypes
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.SetClipboardData.restype = wintypes.HANDLE
    u32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    u32.RegisterClipboardFormatW.restype = wintypes.UINT

    def glob(b):
        h = k32.GlobalAlloc(0x0002, len(b))  # GMEM_MOVEABLE
        if not h:
            return None
        p = k32.GlobalLock(h)
        ctypes.memmove(p, b, len(b))
        k32.GlobalUnlock(h)
        return h

    for _ in range(20):  # буфер может быть ненадолго занят другой программой
        if u32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    try:
        u32.EmptyClipboard()
        ok = False
        h = glob(data["dib"])
        if h and u32.SetClipboardData(8, h):  # CF_DIB — понимают все программы
            ok = True
        elif h:
            k32.GlobalFree(h)
        fmt = u32.RegisterClipboardFormatW("PNG")  # PNG — для Slack, браузеров и т. п.
        h2 = glob(data["png"]) if fmt else None
        if h2 and not u32.SetClipboardData(fmt, h2):
            k32.GlobalFree(h2)
        return ok
    finally:
        u32.CloseClipboard()
