"""Помощник «iPhone по кабелю на Windows» (бета). Отдельный процесс: Takeone запускает его сам.

С iOS 27 iPhone в «Режиме разработчика» сам отдаёт по кабелю видео экрана (HEVC) и звук —
это та же функция, через которую Xcode показывает экран телефона. Приложение на iPhone не нужно.
Всю работу с iPhone делает открытая библиотека pymobiledevice3 (туннель к телефону без прав
администратора, образ разработчика, поток экрана). Помощник собирается в отдельную папку
bin/ios_usb со своими зависимостями: если с ним что-то не так, сам Takeone это не затрагивает.

Команды (ответ — строки в stdout):
  list                       → {"devices": [{udid, name, model, version, devmode, trusted}]}
  mount --udid U             → «status …», в конце «mounted» / «already»; ошибка — «error …»
  serve --udid U --port P --password W
                             → поток экрана на http://127.0.0.1:P (как «display serve-web»),
                               пока не закроется stdin. «need-mount» — сначала нужен mount.
                               Звук (/audio.bin) — пакеты AAC-ELD как есть: декодирует Takeone.
  selftest                   → «selftest ok»: проверка собранного помощника
Коды выхода: 0 — хорошо, 2 — ошибка, 3 — iPhone отключился, 4 — нужен образ разработчика,
5 — iOS старше 27, 6 — нет службы Apple Mobile Device (не установлен Apple Mobile Device Support).
"""
import argparse
import asyncio
import contextlib
import json
import logging
import os
import sys
import threading

EXIT_ERROR, EXIT_GONE, EXIT_NEED_MOUNT, EXIT_OLD_IOS, EXIT_NO_USBMUX = 2, 3, 4, 5, 6
MIN_IOS = 27


def say(*parts):
    """Строка для Takeone (читает stdout построчно)."""
    try:
        sys.stdout.write(" ".join(str(p) for p in parts).replace("\n", " ") + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def setup_logging(path):
    handlers = []
    if path:
        try:
            handlers.append(logging.FileHandler(path, encoding="utf-8"))
        except OSError:
            pass
    if not handlers:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def use_system_certificates():
    """Скачать образ разработчика (GitHub) и подписать его у Apple — через HTTPS. В офисных сетях
    антивирус или прокси подменяет сертификаты своим корневым — он есть в Windows, но не в наборе
    Python. truststore заставляет Python доверять тем же сертификатам, что и Windows."""
    try:
        import truststore
        truststore.inject_into_ssl()
    except Exception:  # noqa
        logging.getLogger("takeone").info("truststore недоступен — сертификаты из набора Python")


def short(e):
    text = str(e).strip() or type(e).__name__
    return text.splitlines()[0][:300]


def version_tuple(v):
    out = []
    for p in str(v or "0").split("."):
        try:
            out.append(int(p))
        except ValueError:
            break
    return tuple(out) or (0,)


# --- звук ---------------------------------------------------------------------------------------
class PassThroughEld:
    """Звук iPhone — AAC-ELD. pymobiledevice3 умеет декодировать его только на macOS (AudioToolbox),
    поэтому здесь «декодер» отдаёт каждый пакет как есть, а декодирует уже Takeone (в нём есть FFmpeg).
    Так помощнику не нужен свой FFmpeg — он меньше на ~120 МБ."""

    def __init__(self, magic_cookie=None):
        pass

    def decode(self, payload):
        return bytes(payload)


def patch_audio():
    try:
        from pymobiledevice3.remote.core_device import screen_stream
        screen_stream.AACELDDecoder = PassThroughEld
        screen_stream.ScreenStreamServer._missing_audio_deps = staticmethod(lambda: [])
    except Exception as e:  # noqa — без звука, но картинка будет
        logging.getLogger("takeone").warning("звук не подключён: %s", e)


# --- list --------------------------------------------------------------------------------------
async def cmd_list():
    from pymobiledevice3 import usbmux
    from pymobiledevice3.lockdown import create_using_usbmux
    out = []
    for d in await usbmux.list_devices():
        if getattr(d, "connection_type", "USB") != "USB":
            continue
        item = {"udid": d.serial, "trusted": False}
        try:
            ld = await asyncio.wait_for(create_using_usbmux(serial=d.serial, autopair=False), 10)
        except Exception as e:  # noqa — не нажали «Доверять» или телефон заблокирован
            item["error"] = type(e).__name__
            out.append(item)
            continue
        try:
            info = ld.short_info
            item.update(trusted=True, name=info.get("DeviceName"), version=info.get("ProductVersion"),
                        model=ld.display_name or info.get("ProductType"),
                        cls=info.get("DeviceClass"))
            try:
                item["devmode"] = bool(await asyncio.wait_for(ld.get_developer_mode_status(), 6))
            except Exception:  # noqa
                item["devmode"] = None
        finally:
            with contextlib.suppress(Exception):
                await ld.close()
        out.append(item)
    say(json.dumps({"devices": out}, ensure_ascii=False))
    return 0


# --- mount -------------------------------------------------------------------------------------
async def cmd_mount(udid):
    from pymobiledevice3.exceptions import AlreadyMountedError
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
    from pymobiledevice3.services.mobile_image_mounter import auto_mount
    use_system_certificates()
    say("status tunnel")
    async with UserspaceRsdTunnel(serial=udid) as rsd:
        if version_tuple(rsd.product_version) < (MIN_IOS,):
            say("old-ios", rsd.product_version)
            return EXIT_OLD_IOS
        say("status mounting")
        try:
            await auto_mount(rsd)
            say("mounted")
        except AlreadyMountedError:
            say("already")
    return 0


# --- serve -------------------------------------------------------------------------------------
def watch_stdin(loop, stop):
    """Takeone закрыл трубу (окно закрыли или Takeone вышел) — аккуратно остановиться:
    iPhone должен узнать, что показ экрана закончен, иначе камера и микрофон останутся занятыми."""
    def run():
        try:
            for line in sys.stdin:
                if line.strip() == "quit":
                    break
        except (OSError, ValueError):
            pass
        loop.call_soon_threadsafe(stop)
        # не смогли остановиться за 15 с (iPhone не отвечает) — выйти всё равно, не висеть в фоне
        threading.Timer(15.0, lambda: os._exit(0)).start()
    threading.Thread(target=run, daemon=True).start()


async def cmd_serve(udid, port, password, ltrp):
    patch_audio()
    from pymobiledevice3.exceptions import ConnectionTerminatedError, DeveloperDiskImageServiceError
    from pymobiledevice3.remote.core_device.display_service import DisplayService
    from pymobiledevice3.remote.core_device.screen_stream import ScreenStreamServer
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
    from pymobiledevice3.exceptions import InvalidServiceError
    log = logging.getLogger("takeone")
    say("status tunnel")
    loop = asyncio.get_running_loop()
    async with UserspaceRsdTunnel(serial=udid) as rsd:
        if version_tuple(rsd.product_version) < (MIN_IOS,):
            say("old-ios", rsd.product_version)
            return EXIT_OLD_IOS
        try:
            rsd.get_service_port(DisplayService.SERVICE_NAME)
        except InvalidServiceError:
            say("need-mount")
            return EXIT_NEED_MOUNT
        # прошлый раз помощник могли закрыть принудительно — освободить то, что осталось на iPhone
        with contextlib.suppress(Exception):
            await asyncio.wait_for(DisplayService.stop_all_streams(rsd), 6)
        server = ScreenStreamServer(rsd, bind="127.0.0.1", http_port=port, password=password,
                                    ltrp_enabled=ltrp)
        task = asyncio.ensure_future(server.serve())
        watch_stdin(loop, task.cancel)
        say("status serving", port)
        gone = False
        try:
            await task
        except asyncio.CancelledError:
            pass
        except ConnectionTerminatedError:
            gone = True
        except DeveloperDiskImageServiceError:
            say("need-mount")
            return EXIT_NEED_MOUNT
        gone = gone or bool(getattr(server, "_device_disconnected", None) and server._device_disconnected.is_set())
        if gone:
            say("gone")
            return EXIT_GONE
        # остановили до того, как сервер успел всё поднять, — всё равно сказать iPhone «показ окончен»
        with contextlib.suppress(Exception):
            await asyncio.wait_for(DisplayService.stop_all_streams(rsd), 6)
        log.info("serve: остановлено")
    return 0


def cmd_selftest():
    """Проверка собранного помощника (в сборке на GitHub): всё нужное импортируется и работает."""
    patch_audio()
    from pymobiledevice3.remote.core_device.display_service import DisplayService  # noqa: F401
    from pymobiledevice3.remote.core_device.screen_stream import ScreenStreamServer, AACELDDecoder
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel  # noqa: F401
    from pymobiledevice3.services.mobile_image_mounter import auto_mount  # noqa: F401
    from pymobiledevice3.lockdown import create_using_usbmux  # noqa: F401
    from pymobiledevice3 import usbmux  # noqa: F401
    dec = AACELDDecoder(b"\xF8\xE6\x40\x00")
    assert isinstance(dec, PassThroughEld) and dec.decode(b"ab") == b"ab"
    assert ScreenStreamServer._missing_audio_deps() == []
    try:
        import truststore  # noqa: F401
        ts = "truststore"
    except ImportError:
        ts = "no-truststore"
    say("selftest ok", ts)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ios_usb")
    ap.add_argument("command", choices=["list", "mount", "serve", "version", "selftest"])
    ap.add_argument("--udid")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--password")
    ap.add_argument("--ltrp", action="store_true")
    ap.add_argument("--log")
    a = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Takeone читает ответы как UTF-8 (имя iPhone бывает по-русски)
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    setup_logging(a.log)
    if a.command == "version":
        try:
            from pymobiledevice3._version import __version__ as v
        except Exception:  # noqa
            v = "?"
        say("pymobiledevice3", v)
        return 0
    try:
        if a.command == "selftest":
            return cmd_selftest()
        if a.command == "list":
            return asyncio.run(cmd_list())
        if not a.udid:
            say("error нет --udid")
            return EXIT_ERROR
        if a.command == "mount":
            return asyncio.run(cmd_mount(a.udid))
        return asyncio.run(cmd_serve(a.udid, a.port, a.password, a.ltrp))
    except KeyboardInterrupt:
        return 0
    except Exception as e:  # noqa
        logging.getLogger("takeone").exception("%s", a.command)
        name = type(e).__name__
        if name == "ConnectionFailedToUsbmuxdError":
            say("no-usbmux")
            return EXIT_NO_USBMUX
        if name in ("DeviceNotFoundError", "ConnectionTerminatedError", "NoDeviceConnectedError"):
            say("gone", short(e))
            return EXIT_GONE
        if name in ("DeviceVersionNotSupportedError",):
            say("old-ios", short(e))
            return EXIT_OLD_IOS
        if name in ("DeveloperDiskImageServiceError",):
            say("need-mount", short(e))
            return EXIT_NEED_MOUNT
        say("error", f"{name}: {short(e)}")
        return EXIT_ERROR


if __name__ == "__main__":
    code = main()
    # потоки библиотеки (туннель) не должны держать процесс после конца работы
    try:
        sys.stdout.flush()
    except Exception:  # noqa
        pass
    os._exit(code)
