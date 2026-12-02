import datetime
import os
import sys
import threading
import time
import urllib.request
import webbrowser

if getattr(sys, "frozen", False):
    _APP_DIR = os.path.dirname(sys.executable)
else:
    _APP_DIR = os.path.dirname(os.path.abspath(__file__))

_LOG_DIR = os.path.join(_APP_DIR, "logs")
_ERR_LOG_PATH = os.path.join(_LOG_DIR, "startup_error.log")


def _write_crash_log(context: str, exc_text: str):
    try:
        os.makedirs(_LOG_DIR, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(_ERR_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {context}\n{exc_text}\n{'-' * 60}\n")
    except Exception:
        pass


if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    try:
        os.makedirs(_LOG_DIR, exist_ok=True)
        sys.stderr = open(_ERR_LOG_PATH, "a", encoding="utf-8", buffering=1)
    except Exception:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

from PIL import Image, ImageDraw
import pystray
import uvicorn
import config
from app import app
import worker

APP_URL = f"http://{config.SERVER_HOST}:{config.SERVER_PORT}"
_tray_icon_ref = None
_TRAY_ICONS_CACHE: dict[str, Image.Image] = {}


def _is_already_running() -> bool:
    try:
        with urllib.request.urlopen(f"{APP_URL}/status", timeout=1.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def _get_tray_icon_by_state(state: str = "idle") -> Image.Image:
    if state in _TRAY_ICONS_CACHE:
        return _TRAY_ICONS_CACHE[state]

    palette = {
        "idle": (13, 202, 240, 255),
        "working": (255, 193, 7, 255),
        "error": (220, 53, 69, 255),
    }
    fill_color = palette.get(state, palette["idle"])

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=fill_color, outline=(255, 255, 255, 255), width=4)
    draw.ellipse((22, 22, 42, 42), fill=(16, 18, 20, 255), outline=(255, 255, 255, 255), width=2)
    _TRAY_ICONS_CACHE[state] = img
    return img


def _send_tray_notification(title: str, message: str):
    if _tray_icon_ref is not None:
        try:
            _tray_icon_ref.notify(message, title)
        except Exception:
            pass


def _set_tray_status(title_text: str, state: str = "idle"):
    if _tray_icon_ref is not None:
        try:
            _tray_icon_ref.title = title_text[:120]
            _tray_icon_ref.icon = _get_tray_icon_by_state(state)
        except Exception:
            pass


worker.tray_notify_cb = _send_tray_notification
worker.tray_title_cb = _set_tray_status


def _open_browser(_icon=None, _item=None):
    webbrowser.open(APP_URL)


def _exit_app(icon, _item):
    icon.stop()
    os._exit(0)


def _run_uvicorn():
    uvicorn.run(app, host=config.SERVER_HOST, port=config.SERVER_PORT, log_config=None)


if __name__ == "__main__":
    if _is_already_running():
        webbrowser.open(APP_URL)
        sys.exit(0)

    server_thread = threading.Thread(target=_run_uvicorn, daemon=True)
    server_thread.start()

    time.sleep(0.9)
    webbrowser.open(APP_URL)

    menu = pystray.Menu(
        pystray.MenuItem("Открыть Disky (Браузер)", _open_browser, default=True),
        pystray.MenuItem("Выход", _exit_app),
    )
    _tray_icon_ref = pystray.Icon("Disky", _get_tray_icon_by_state("idle"), "Disky", menu)
    _tray_icon_ref.run()
