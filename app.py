from concurrent.futures import ThreadPoolExecutor
import datetime
import json
import os
import shutil
import threading
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
import config
import dicom_client
import hardware
import worker

app = FastAPI(title="Disky")

if os.path.isdir(config.STATIC_DIR):
    app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")

templates = Jinja2Templates(directory=config.TEMPLATES_DIR)


@app.on_event("startup")
def on_startup():
    worker.cleanup_temp_dir(12)


def _query_multiple_pacs(
    search_name: str,
    study_date_iso: str,
    birth_date_iso: str,
    selected_modalities: list[str],
    pacs_ids: list[str],
) -> tuple[list[dict], list[dict], list[str]]:
    all_studies: list[dict] = []
    scanners_map: dict[str, dict] = {}
    errors: list[str] = []

    def _fetch_one(pid: str):
        st_list, sc_list = dicom_client.find_studies(
            search_name=search_name,
            study_date_iso=study_date_iso,
            birth_date_iso=birth_date_iso,
            selected_modalities=selected_modalities,
            pacs_id=pid,
        )
        return pid, st_list, sc_list

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(pacs_ids)))) as pool:
        futures = {pool.submit(_fetch_one, pid): pid for pid in pacs_ids}
        for fut, pid in futures.items():
            try:
                _pid, st_list, sc_list = fut.result()
                all_studies.extend(st_list)
                for sc in sc_list:
                    sc_key = f"{pid}:{sc['id']}"
                    if sc_key not in scanners_map:
                        sc_copy = dict(sc)
                        sc_copy["id"] = sc_key
                        if len(pacs_ids) > 1:
                            p_lbl = config.get_pacs_config(pid).get("label", pid)
                            sc_copy["label"] = f"{sc['label']} ({p_lbl})"
                        scanners_map[sc_key] = sc_copy
                if len(pacs_ids) > 1:
                    for st in st_list:
                        if st.get("scanner_id"):
                            st["scanner_id"] = f"{pid}:{st['scanner_id']}"
            except Exception as e:
                p_cfg = config.get_pacs_config(pid)
                errors.append(f"{p_cfg.get('label', pid)} ({p_cfg.get('ip', '')}:{p_cfg.get('port', '')}): {e}")

    all_studies.sort(key=lambda x: (x.get("date", ""), x.get("time", "")), reverse=True)
    detected_scanners = sorted(scanners_map.values(), key=lambda x: (x.get("modality", ""), x.get("label", "")))
    return all_studies, detected_scanners, errors
@app.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    q: str = "",
    scan_date: str = "",
    birth_date: str = "",
    mods: list[str] = Query(default=[]),
    pacs_id: str = "",
    pacs_ids: list[str] = Query(default=[]),
    submitted: str = "",
):
    today_iso = datetime.date.today().isoformat()
    effective_date = scan_date if submitted else today_iso
    pacs_list = config.get_pacs_public_list()
    all_pacs_ids = [p["id"] for p in pacs_list]
    default_pacs = next(iter(all_pacs_ids), "main_pacs")

    if config.ENABLE_MULTI_PACS and len(pacs_list) > 1:
        cleaned_pids = [p.strip() for p in pacs_ids if p.strip() in all_pacs_ids]
        active_pacs_ids = cleaned_pids if submitted and cleaned_pids else all_pacs_ids
        active_pacs = next(iter(active_pacs_ids), default_pacs)
    else:
        single_pid = pacs_id.strip() if pacs_id.strip() in all_pacs_ids else default_pacs
        active_pacs = single_pid
        active_pacs_ids = [single_pid]

    if submitted:
        selected_mods = [m.strip().upper() for m in mods if m.strip()]
    else:
        selected_mods = list(config.DEFAULT_MODALITIES)

    studies, detected_scanners, err_list = _query_multiple_pacs(
        search_name=q.strip(),
        study_date_iso=effective_date.strip(),
        birth_date_iso=birth_date.strip(),
        selected_modalities=selected_mods,
        pacs_ids=active_pacs_ids,
    )
    studies = worker.mark_burned_studies(studies)
    pacs_error = ("Нет связи с PACS: " + " | ".join(err_list)) if err_list else ""

    drives = hardware.scan_drives()
    active_viewer = config.get_active_viewer()

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "studies": studies,
            "detected_scanners": detected_scanners,
            "enable_scanner_filter": config.ENABLE_SCANNER_FILTER,
            "enable_multi_pacs": config.ENABLE_MULTI_PACS,
            "enable_zip_encryption": config.ENABLE_ZIP_ENCRYPTION,
            "available_mods": config.AVAILABLE_MODALITIES,
            "active_mods": selected_mods,
            "query": q,
            "scan_date": effective_date,
            "birth_date": birth_date,
            "today_iso": today_iso,
            "refresh_sec": config.AUTO_REFRESH_SECONDS,
            "default_language": config.LANGUAGE,
            "default_theme": config.DEFAULT_THEME,
            "pacs_servers": pacs_list,
            "active_pacs_id": active_pacs,
            "active_pacs_ids": active_pacs_ids,
            "drives": drives,
            "viewer_size_mb": config.get_viewer_size_mb(),
            "viewer_profiles": config.get_viewer_profiles(),
            "active_viewer": active_viewer,
            "enable_sleeve_print": config.ENABLE_SLEEVE_PRINT,
            "sleeve_size_mm": config.SLEEVE_SIZE_MM,
            "sleeve_title": config.SLEEVE_TITLE,
            "sleeve_instruction": config.SLEEVE_INSTRUCTION,
            "pacs_error": pacs_error,
        },
    )
@app.get("/studies_json")
async def get_studies_json(
    request: Request,
    q: str = "",
    scan_date: str = "",
    birth_date: str = "",
    pacs_id: str = "",
):
    selected_mods = [m.strip().upper() for m in request.query_params.getlist("mods") if m.strip()]
    pacs_list = config.get_pacs_public_list()
    all_pacs_ids = [p["id"] for p in pacs_list]
    default_pacs = next(iter(all_pacs_ids), "main_pacs")

    raw_pids = [p.strip() for p in request.query_params.getlist("pacs_ids") if p.strip() in all_pacs_ids]
    if config.ENABLE_MULTI_PACS and len(pacs_list) > 1:
        target_pids = raw_pids if raw_pids else all_pacs_ids
    else:
        single_pid = pacs_id.strip() if pacs_id.strip() in all_pacs_ids else default_pacs
        target_pids = [single_pid]

    studies, detected_scanners, err_list = _query_multiple_pacs(
        search_name=q.strip(),
        study_date_iso=scan_date.strip(),
        birth_date_iso=birth_date.strip(),
        selected_modalities=selected_mods,
        pacs_ids=target_pids,
    )
    if err_list and not studies:
        return JSONResponse({"ok": False, "error": "Ошибка запроса к PACS: " + " | ".join(err_list)}, status_code=500)

    studies = worker.mark_burned_studies(studies)
    return JSONResponse({
        "ok": True,
        "studies": studies,
        "scanners": detected_scanners,
        "warning": (" | ".join(err_list)) if err_list else "",
    })


@app.get("/drives")
async def get_drives():
    return JSONResponse(hardware.scan_drives())


@app.post("/set_viewer")
async def set_viewer_profile(request: Request):
    if worker.task_state.get("status") == "working":
        return JSONResponse({"ok": False, "error": "Нельзя менять просмотрщик во время записи!"})
    data = await request.json()
    viewer_id = str(data.get("viewer_id", "")).strip()
    active_v = config.set_active_viewer(viewer_id)
    return JSONResponse({
        "ok": True,
        "active_viewer": active_v,
        "viewer_size_mb": config.get_viewer_size_mb(),
    })


@app.get("/system_info")
async def get_system_info():
    try:
        total, _used, free = shutil.disk_usage(config.BASE_DIR)
        free_gb = round(free / (1024 ** 3), 1)
        total_gb = round(total / (1024 ** 3), 1)
    except Exception:
        free_gb, total_gb = 0.0, 0.0

    drive_letter = next(iter(os.path.splitdrive(config.BASE_DIR)), "") or "DISK:"
    active_v = config.get_active_viewer()
    return JSONResponse({
        "ok": True,
        "drive": drive_letter,
        "free_gb": free_gb,
        "total_gb": total_gb,
        "base_dir": config.BASE_DIR,
        "log_file": config.LOG_FILE,
        "dvd_engine": config.DVD_ENGINE,
        "dvd_label": config.DVD_VOLUME_LABEL,
        "usb_label": config.USB_VOLUME_LABEL,
        "bulk_zip_label": config.BULK_ZIP_FILENAME,
        "zip_viewer": config.ZIP_INCLUDE_VIEWER,
        "zip_encryption": config.ENABLE_ZIP_ENCRYPTION,
        "multi_pacs": config.ENABLE_MULTI_PACS,
        "viewer_size_mb": config.get_viewer_size_mb(),
        "active_viewer": active_v,
        "viewer_profiles": config.get_viewer_profiles(),
        "refresh_sec": config.AUTO_REFRESH_SECONDS,
        "scanner_filter": config.ENABLE_SCANNER_FILTER,
        "getscu_ok": os.path.isfile(config.GETSCU_PATH),
        "dcmmkdir_ok": os.path.isfile(config.DCMMKDIR_PATH),
        "seven_zip_ok": os.path.isfile(config.SEVEN_ZIP_PATH),
    })


@app.post("/clean_usb")
async def clean_usb(request: Request):
    data = await request.json()
    drive = str(data.get("drive", "")).strip()
    if not drive:
        return JSONResponse({"ok": False, "error": "USB-накопитель не выбран."})
    if worker.task_state.get("status") == "working" or worker.is_drive_busy(drive):
        return JSONResponse({"ok": False, "error": f"Нельзя форматировать {drive}, пока идёт запись или диск стоит в очереди!"})

    t = threading.Thread(target=worker.run_clean_usb_job, args=(drive,), daemon=True)
    t.start()
    return JSONResponse({"ok": True})


@app.get("/status")
async def get_status():
    st = dict(worker.task_state)
    st["disk"] = worker.get_cache_disk_status()
    st["queue"] = worker.get_queue_info()
    return JSONResponse(st)


@app.post("/clear_queue")
async def clear_queue():
    removed = worker.clear_pending_queue()
    return JSONResponse({"ok": True, "removed": removed})


@app.post("/write")
async def start_write(
    mode: str = Form(...),
    drive: str = Form(""),
    pacs_id: str = Form(""),
    studies_json: str = Form("[]"),
    operator: str = Form(""),
):
    media_mode = mode.strip().lower()
    if media_mode not in ("dvd", "usb"):
        return JSONResponse({"ok": False, "error": "Неверный тип носителя."})
    if not drive.strip():
        return JSONResponse({"ok": False, "error": f"Не выбран носитель ({media_mode.upper()})."})

    try:
        studies = json.loads(studies_json)
    except Exception:
        studies = []

    if not studies:
        return JSONResponse({"ok": False, "error": "Не выбраны исследования."})

    ok, msg, is_queued = worker.enqueue_job(
        "media",
        studies,
        mode=media_mode,
        drive=drive.strip(),
        operator=operator.strip() or "Не указан",
        pacs_id=pacs_id.strip(),
    )
    if not ok:
        return JSONResponse({"ok": False, "error": msg})
    return JSONResponse({"ok": True, "queued": is_queued, "message": msg})


@app.post("/export_zip")
async def start_export_zip(request: Request):
    data = await request.json()
    studies = data.get("studies", [])
    pacs_id = str(data.get("pacs_id", "")).strip()
    operator = str(data.get("operator", "")).strip() or "Не указан"
    is_bulk = bool(data.get("is_bulk", False))
    encrypt = bool(data.get("encrypt", False)) and config.ENABLE_ZIP_ENCRYPTION

    if not studies:
        return JSONResponse({"ok": False, "error": "Не выбраны исследования."})

    ok, msg, is_queued = worker.enqueue_job(
        "zip",
        studies,
        pacs_id=pacs_id,
        operator=operator,
        is_bulk=is_bulk,
        encrypt=encrypt,
    )
    if not ok:
        return JSONResponse({"ok": False, "error": msg})
    return JSONResponse({"ok": True, "queued": is_queued, "message": msg})


def _cleanup_downloaded_zip(zip_path: str):
    try:
        if zip_path and os.path.isfile(zip_path):
            os.remove(zip_path)
        if worker.task_state.get("zip_path") == zip_path:
            worker.task_state["zip_path"] = ""
            worker.task_state["zip_name"] = ""
    except Exception:
        pass


@app.get("/download_zip")
async def download_zip():
    zip_path = worker.task_state.get("zip_path", "")
    zip_name = worker.task_state.get("zip_name", "Disky_export.zip")
    if not zip_path or not os.path.isfile(zip_path):
        return JSONResponse({"ok": False, "error": "ZIP-архив не найден или уже был скачан."}, status_code=404)

    worker.update_state("done", 100, "Готово", f"Архив {zip_name} передан в браузер.")
    return FileResponse(
        path=zip_path,
        filename=zip_name,
        media_type="application/zip",
        background=BackgroundTask(_cleanup_downloaded_zip, zip_path),
    )


@app.post("/cancel")
async def cancel_job():
    worker.request_cancel()
    return JSONResponse({"ok": True})
