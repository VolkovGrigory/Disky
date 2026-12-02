import json
import os
import sys

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    BUNDLE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = BASE_DIR

CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

_DEFAULT_CFG = {
    "PACS_SERVERS": [
        {
            "id": "main_pacs",
            "label": "Основной PACS",
            "ip": "127.0.0.1",
            "port": 104,
            "aet": "DCM4CHEE",
            "local_aet": "DISKY",
        }
    ],
    "ENABLE_MULTI_PACS": False,
    "PACS_TIMEOUT_SEC": 15,
    "AVAILABLE_MODALITIES": ["CT", "MR", "CR", "US"],
    "DEFAULT_MODALITIES": [],
    "ENABLE_SCANNER_FILTER": True,
    "SCANNER_MAP": {},
    "DEBUG_SCANNERS_LOG": False,
    "DCMTK_BIN_DIR": "",
    "VIEWER_PROFILES": [
        {"id": "inobitec", "label": "Инобитек (Inobitec Lite)", "path": "viewer_template"},
        {"id": "weasis", "label": "Weasis Portable", "path": "viewer_weasis"},
        {"id": "none", "label": "Без просмотрщика (только DICOM)", "path": ""},
    ],
    "ACTIVE_VIEWER_ID": "inobitec",
    "SERVER_HOST": "127.0.0.1",
    "SERVER_PORT": 8099,
    "LANGUAGE": "auto",
    "DEFAULT_THEME": "auto",
    "AUTO_REFRESH_SECONDS": 60,
    "DVD_ENGINE": "IMAPI2",
    "IMGBURN_PATH": r"C:\Program Files (x86)\ImgBurn\ImgBurn.exe",
    "IMGBURN_PRIORITY": "BELOW_NORMAL",
    "DVD_MAX_SIZE_MB": 4450,
    "DVD_EST_SPEED_MBS": 8.0,
    "DVD_VOLUME_LABEL": "DICOM_{date}",
    "USB_VOLUME_LABEL": "{patient}_{mod}",
    "USB_BUFFER_KB": 4096,
    "USB_MIN_FREE_GB": 0.5,
    "USB_MIN_SPEED_MBS": 2.0,
    "ZIP_INCLUDE_VIEWER": True,
    "BULK_ZIP_FILENAME": "DICOM_{count}studies_{date}",
    "ENABLE_ZIP_ENCRYPTION": True,
    "ZIP_PASSWORD_LENGTH": 6,
    "LOG_FILE_PATH": "",
    "LOG_RETENTION_DAYS": 90,
    "PROCESS_PRIORITY": "BELOW_NORMAL",
    "TRAY_NOTIFICATIONS": False,
    "ENABLE_SLEEVE_PRINT": False,
    "SLEEVE_SIZE_MM": 120,
    "SLEEVE_TITLE": "ЦЕНТР ЛУЧЕВОЙ ДИАГНОСТИКИ",
    "SLEEVE_INSTRUCTION": "Вставьте диск в привод ПК. Запустите файл автозапуска или откройте папку с просмотрщиком.",
}


def load_config() -> dict:
    cfg = dict(_DEFAULT_CFG)
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                user_cfg = json.load(f)
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except Exception:
            pass
    return cfg


CFG = load_config()


def save_config_updates(updates: dict) -> bool:
    try:
        current = load_config()
        current.update(updates)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False, indent=2)
        CFG.update(current)
        return True
    except Exception:
        return False


def get_pacs_public_list() -> list[dict]:
    servers = CFG.get("PACS_SERVERS")
    if isinstance(servers, list) and servers:
        res = []
        for idx, srv in enumerate(servers):
            if isinstance(srv, dict) and srv.get("ip"):
                sid = str(srv.get("id") or f"pacs_{idx}").strip()
                lbl = str(srv.get("label") or sid).strip()
                res.append({"id": sid, "label": lbl})
        if res:
            return res
    return [{"id": "main_pacs", "label": "Основной PACS"}]
def get_pacs_config(pacs_id: str = "") -> dict:
    servers = CFG.get("PACS_SERVERS")
    if isinstance(servers, list) and servers:
        target = str(pacs_id or "").strip()
        for idx, srv in enumerate(servers):
            if isinstance(srv, dict) and srv.get("ip"):
                sid = str(srv.get("id") or f"pacs_{idx}").strip()
                if sid == target or not target:
                    return {
                        "id": sid,
                        "label": str(srv.get("label") or sid).strip(),
                        "ip": str(srv.get("ip", "127.0.0.1")).strip(),
                        "port": int(srv.get("port", 104)),
                        "aet": str(srv.get("aet", "DCM4CHEE")).strip(),
                        "local_aet": str(srv.get("local_aet", "DISKY")).strip(),
                    }
    return {
        "id": "main_pacs",
        "label": "Основной PACS",
        "ip": str(CFG.get("PACS_IP", "127.0.0.1")).strip(),
        "port": int(CFG.get("PACS_PORT", 104)),
        "aet": str(CFG.get("PACS_AET", "DCM4CHEE")).strip(),
        "local_aet": str(CFG.get("LOCAL_AET", "DISKY")).strip(),
    }


def _resolve_dcmtk_bin_dir() -> str:
    raw = str(CFG.get("DCMTK_BIN_DIR", "")).strip()
    if raw:
        return raw if os.path.isabs(raw) else os.path.join(BASE_DIR, raw)
    cand_bin = os.path.join(BASE_DIR, "dcmtk", "bin")
    cand_root = os.path.join(BASE_DIR, "dcmtk")
    if os.path.isfile(os.path.join(cand_bin, "getscu.exe")):
        return cand_bin
    if os.path.isfile(os.path.join(cand_root, "getscu.exe")):
        return cand_root
    return cand_bin


def get_viewer_profiles() -> list[dict]:
    profiles = CFG.get("VIEWER_PROFILES")
    if isinstance(profiles, list) and profiles:
        res = []
        for p in profiles:
            if isinstance(p, dict) and p.get("id"):
                res.append({
                    "id": str(p["id"]).strip(),
                    "label": str(p.get("label") or p["id"]).strip(),
                    "path": str(p.get("path") or "").strip(),
                })
        if res:
            return res
    return [{"id": "inobitec", "label": "Inobitec", "path": "viewer_template"}]


def get_active_viewer() -> dict:
    active_id = str(CFG.get("ACTIVE_VIEWER_ID", "inobitec")).strip()
    profiles = get_viewer_profiles()
    for p in profiles:
        if p["id"] == active_id:
            break
    else:
        p = next(iter(profiles))

    raw_path = p["path"]
    if not raw_path:
        abs_path = ""
    elif os.path.isabs(raw_path):
        abs_path = raw_path
    else:
        abs_path = os.path.join(BASE_DIR, raw_path)
    return {"id": p["id"], "label": p["label"], "path": raw_path, "abs_path": abs_path}


def set_active_viewer(viewer_id: str) -> dict:
    profiles = get_viewer_profiles()
    if any(p["id"] == viewer_id for p in profiles):
        save_config_updates({"ACTIVE_VIEWER_ID": viewer_id})
    return get_active_viewer()


def get_viewer_size_mb() -> int:
    v = get_active_viewer()
    v_dir = v.get("abs_path", "")
    if not v_dir or not os.path.isdir(v_dir):
        return 0
    total = 0
    for dp, _, fn in os.walk(v_dir):
        for f in fn:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except Exception:
                pass
    return max(0, round(total / (1024 * 1024)))


ENABLE_MULTI_PACS = bool(CFG.get("ENABLE_MULTI_PACS", False))
PACS_TIMEOUT_SEC = max(5, min(120, int(CFG.get("PACS_TIMEOUT_SEC", 15))))
AVAILABLE_MODALITIES = [str(m).strip().upper() for m in CFG.get("AVAILABLE_MODALITIES", ["CT", "MR", "CR", "US"]) if str(m).strip()]
DEFAULT_MODALITIES = [str(m).strip().upper() for m in CFG.get("DEFAULT_MODALITIES", []) if str(m).strip()]
ENABLE_SCANNER_FILTER = bool(CFG.get("ENABLE_SCANNER_FILTER", True))
DEBUG_SCANNERS_LOG = bool(CFG.get("DEBUG_SCANNERS_LOG", False))
SCANNER_MAP = CFG.get("SCANNER_MAP", {}) if isinstance(CFG.get("SCANNER_MAP"), dict) else {}

SERVER_HOST = str(CFG.get("SERVER_HOST", "127.0.0.1")).strip()
SERVER_PORT = int(CFG.get("SERVER_PORT", 8099))
LANGUAGE = str(CFG.get("LANGUAGE", "auto")).strip().lower()
DEFAULT_THEME = str(CFG.get("DEFAULT_THEME", "auto")).strip().lower()
AUTO_REFRESH_SECONDS = max(15, int(CFG.get("AUTO_REFRESH_SECONDS", 60)))

DVD_ENGINE = str(CFG.get("DVD_ENGINE", "IMAPI2")).strip().upper()
IMGBURN_PATH = str(CFG.get("IMGBURN_PATH", r"C:\Program Files (x86)\ImgBurn\ImgBurn.exe")).strip()
IMGBURN_PRIORITY = str(CFG.get("IMGBURN_PRIORITY", "BELOW_NORMAL")).strip().upper()
DVD_MAX_SIZE_BYTES = int(float(CFG.get("DVD_MAX_SIZE_MB", 4450)) * 1024 * 1024)
DVD_EST_SPEED_MBS = max(1.0, float(CFG.get("DVD_EST_SPEED_MBS", 8.0)))
DVD_VOLUME_LABEL = str(CFG.get("DVD_VOLUME_LABEL", "DICOM_{date}")).strip()

USB_VOLUME_LABEL = str(CFG.get("USB_VOLUME_LABEL", "{patient}_{mod}")).strip()
USB_BUFFER_BYTES = max(64, int(CFG.get("USB_BUFFER_KB", 4096))) * 1024
USB_MIN_FREE_GB = max(0.1, float(CFG.get("USB_MIN_FREE_GB", 0.5)))
USB_MIN_SPEED_MBS = max(0.1, float(CFG.get("USB_MIN_SPEED_MBS", 2.0)))

ZIP_INCLUDE_VIEWER = bool(CFG.get("ZIP_INCLUDE_VIEWER", True))
BULK_ZIP_FILENAME = str(CFG.get("BULK_ZIP_FILENAME", "DICOM_{count}studies_{date}")).strip()
ENABLE_ZIP_ENCRYPTION = bool(CFG.get("ENABLE_ZIP_ENCRYPTION", True))
ZIP_PASSWORD_LENGTH = max(4, min(16, int(CFG.get("ZIP_PASSWORD_LENGTH", 6))))

TEMP_DIR = os.path.join(BASE_DIR, "temp_burn")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
_custom_log = str(CFG.get("LOG_FILE_PATH", "")).strip()
LOG_FILE = _custom_log if _custom_log else os.path.join(LOGS_DIR, "burn_history.csv")
LOG_RETENTION_DAYS = max(1, int(CFG.get("LOG_RETENTION_DAYS", 90)))
PROCESS_PRIORITY = str(CFG.get("PROCESS_PRIORITY", "BELOW_NORMAL")).strip().upper()

TRAY_NOTIFICATIONS = bool(CFG.get("TRAY_NOTIFICATIONS", False))
ENABLE_SLEEVE_PRINT = bool(CFG.get("ENABLE_SLEEVE_PRINT", False))
SLEEVE_SIZE_MM = max(80, min(200, int(CFG.get("SLEEVE_SIZE_MM", 120))))
SLEEVE_TITLE = str(CFG.get("SLEEVE_TITLE", "ЦЕНТР ЛУЧЕВОЙ ДИАГНОСТИКИ")).strip()
SLEEVE_INSTRUCTION = str(CFG.get("SLEEVE_INSTRUCTION", "")).strip()

DCMTK_BIN_DIR = _resolve_dcmtk_bin_dir()
GETSCU_PATH = os.path.join(DCMTK_BIN_DIR, "getscu.exe")
DCMMKDIR_PATH = os.path.join(DCMTK_BIN_DIR, "dcmmkdir.exe")
SEVEN_ZIP_PATH = os.path.join(BASE_DIR, "7z", "7z.exe")
TEMPLATES_DIR = os.path.join(BUNDLE_DIR, "templates")
STATIC_DIR = os.path.join(BUNDLE_DIR, "static")

os.makedirs(TEMP_DIR, exist_ok=True)
if not _custom_log:
    os.makedirs(LOGS_DIR, exist_ok=True)
