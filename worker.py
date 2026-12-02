import csv
import datetime
import hashlib
import io
import math
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import time
import uuid
import wave
import winsound
import pydicom
import pythoncom
import win32api
import win32com.client
import win32process
import config
from dicom_client import download_study, format_search_name, get_current_pacs_stats
from hardware import clean_usb_drive_with_progress

task_state = {
    "status": "idle",
    "progress": 0,
    "stage": "",
    "message": "Система готова к работе",
    "patient": "",
    "zip_path": "",
    "zip_name": "",
    "zip_password": "",
}
cancel_flag = False
_active_job_id = ""
_current_max_pct = 0
_current_burn_job_id = ""
_current_burn_patient = ""
tray_notify_cb = None
tray_title_cb = None
_last_tray_tip = ""
_last_tray_state = ""

PRIORITY_MAP = {
    "IDLE": win32process.IDLE_PRIORITY_CLASS,
    "BELOW_NORMAL": win32process.BELOW_NORMAL_PRIORITY_CLASS,
    "NORMAL": win32process.NORMAL_PRIORITY_CLASS,
    "ABOVE_NORMAL": win32process.ABOVE_NORMAL_PRIORITY_CLASS,
}


def _build_melody_wav(notes: list[tuple[int, int]], volume: float = 0.75) -> bytes:
    sample_rate = 22050
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)

        frames = bytearray()
        for freq, dur_ms in notes:
            n_samples = int(sample_rate * (dur_ms / 1000.0))
            fade_len = min(int(sample_rate * 0.01), n_samples // 3)
            for i in range(n_samples):
                env = 1.0
                if i < fade_len:
                    env = i / max(fade_len, 1)
                elif i > n_samples - fade_len:
                    env = (n_samples - i) / max(fade_len, 1)
                val = int(32767 * volume * env * math.sin(2.0 * math.pi * freq * i / sample_rate))
                frames.extend(struct.pack("<h", val))
            frames.extend(b"\x00\x00" * int(sample_rate * 0.015))

        wf.writeframes(bytes(frames))
    return buf.getvalue()
def _init_sound_files() -> tuple[str, str]:
    static_dir = os.path.join(config.BASE_DIR, "static")
    custom_ok = os.path.join(static_dir, "ok.wav")
    custom_err = os.path.join(static_dir, "error.wav")

    os.makedirs(config.TEMP_DIR, exist_ok=True)
    fallback_ok = os.path.join(config.TEMP_DIR, "_snd_ok.wav")
    fallback_err = os.path.join(config.TEMP_DIR, "_snd_err.wav")

    if not os.path.isfile(custom_ok):
        try:
            with open(fallback_ok, "wb") as f:
                f.write(_build_melody_wav([(523, 85), (659, 85), (784, 85), (1047, 160)], volume=0.75))
        except Exception:
            pass

    if not os.path.isfile(custom_err):
        try:
            with open(fallback_err, "wb") as f:
                f.write(_build_melody_wav([(440, 120), (349, 120), (294, 200)], volume=0.75))
        except Exception:
            pass

    return (
        custom_ok if os.path.isfile(custom_ok) else fallback_ok,
        custom_err if os.path.isfile(custom_err) else fallback_err,
    )


_SND_OK_PATH, _SND_ERR_PATH = _init_sound_files()


def _play_sound_async(kind: str):
    try:
        path = _SND_OK_PATH if kind == "success" else _SND_ERR_PATH
        if os.path.isfile(path):
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except Exception:
        pass


def _notify_tray(title: str, message: str):
    if not getattr(config, "TRAY_NOTIFICATIONS", False):
        return
    if callable(tray_notify_cb):
        try:
            tray_notify_cb(title, message)
        except Exception:
            pass


def apply_process_priority():
    try:
        prio_class = PRIORITY_MAP.get(config.PROCESS_PRIORITY, win32process.BELOW_NORMAL_PRIORITY_CLASS)
        win32process.SetPriorityClass(win32api.GetCurrentProcess(), prio_class)
    except Exception:
        pass


def get_cache_disk_status() -> dict:
    """Возвращает состояние свободного места на диске с временным кэшем TEMP_DIR."""
    try:
        total, _used, free = shutil.disk_usage(config.TEMP_DIR)
        free_pct = round((free / max(total, 1)) * 100.0, 1)
        free_gb = round(free / (1024 ** 3), 2)
        drive = next(iter(os.path.splitdrive(config.TEMP_DIR)), "") or "DISK:"
        is_crit = (free_pct < 1.0) or (free < 500 * 1024 * 1024)
        is_warn = (free_pct < 5.0) or (free < 2 * 1024 ** 3)
        return {
            "drive": drive,
            "free_pct": free_pct,
            "free_gb": free_gb,
            "free_bytes": free,
            "warn": is_warn,
            "crit": is_crit,
        }
    except Exception:
        return {"drive": "DISK:", "free_pct": 100.0, "free_gb": 50.0, "free_bytes": 50 * 1024**3, "warn": False, "crit": False}


def cleanup_temp_dir(max_age_hours: float = 0):
    if not os.path.isdir(config.TEMP_DIR):
        return
    cutoff = time.time() - (max_age_hours * 3600)
    for entry in os.listdir(config.TEMP_DIR):
        if entry.startswith("_snd_"):
            continue
        full_path = os.path.join(config.TEMP_DIR, entry)
        try:
            if max_age_hours <= 0 or os.path.getmtime(full_path) < cutoff:
                if os.path.isdir(full_path):
                    shutil.rmtree(full_path, ignore_errors=True)
                else:
                    os.remove(full_path)
        except Exception:
            pass


def _begin_new_job(stage: str, message: str, patient: str = "") -> str:
    global _active_job_id, _current_max_pct, cancel_flag, task_state
    cancel_flag = False
    job_id = uuid.uuid4().hex
    _active_job_id = job_id
    _current_max_pct = 1
    task_state = {
        "status": "working",
        "progress": 1,
        "stage": stage,
        "message": message,
        "patient": patient,
        "zip_path": task_state.get("zip_path", ""),
        "zip_name": task_state.get("zip_name", ""),
        "zip_password": "",
    }
    return job_id


def _update_job_state(job_id: str, status: str, progress: int, stage: str, message: str, patient: str = ""):
    global task_state, _current_max_pct, _last_tray_tip, _last_tray_state
    if job_id != _active_job_id:
        return
    clamped = max(0, min(100, int(progress)))
    if status == "working":
        if clamped < _current_max_pct:
            clamped = _current_max_pct
        else:
            _current_max_pct = clamped
    task_state = {
        "status": status,
        "progress": clamped,
        "stage": stage,
        "message": message,
        "patient": patient,
        "zip_path": task_state.get("zip_path", ""),
        "zip_name": task_state.get("zip_name", ""),
        "zip_password": task_state.get("zip_password", ""),
    }
    if callable(tray_title_cb):
        try:
            t_state = "working" if status == "working" else ("error" if status in ("error", "warning") else "idle")
            if status == "working":
                pat_short = (patient[:28] + "…") if len(patient) > 29 else patient
                tip = f"Disky: {clamped}% — {stage}" + (f" ({pat_short})" if pat_short else "")
            else:
                tip = "Disky"
            tip = tip[:120]
            if tip != _last_tray_tip or t_state != _last_tray_state:
                _last_tray_tip = tip
                _last_tray_state = t_state
                tray_title_cb(tip, t_state)
        except Exception:
            pass


def update_state(status: str, progress: int, stage: str, message: str, patient: str = ""):
    _update_job_state(_active_job_id, status, progress, stage, message, patient)


def request_cancel():
    global cancel_flag
    if task_state["status"] == "working":
        cancel_flag = True
def _norm_study_desc(desc: str) -> str:
    return re.sub(r"\s+", " ", str(desc or "")).strip().upper()


def _get_workstation_label(pacs_id: str = "") -> str:
    pacs_cfg = config.get_pacs_config(pacs_id)
    aet = str(pacs_cfg.get("local_aet", "DISKY")).strip()
    host = socket.gethostname().strip()
    if aet.upper() in ("DISKY", "DICOM_BURNER") and host:
        return f"{aet} ({host})"
    return aet or host or "PC"


def _acquire_log_lock(lock_path: str, timeout_sec: float = 4.0) -> int | None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            if os.path.exists(lock_path) and (time.time() - os.path.getmtime(lock_path) > 15.0):
                os.remove(lock_path)
            return os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            time.sleep(0.08)
        except Exception:
            return None
    return None


def _release_log_lock(fd: int | None, lock_path: str):
    if fd is not None:
        try:
            os.close(fd)
        except Exception:
            pass
    try:
        if os.path.exists(lock_path):
            os.remove(lock_path)
    except Exception:
        pass


def write_log_entries(operator: str, studies_data: list[dict], target: str, status: str, pacs_id: str = "", zip_password: str = ""):
    """Записывает каждое исследование из пачки отдельной строкой с рабочим местом, областью и паролем ZIP."""
    header = ["Дата и время", "Рабочее место", "Администратор", "Пациент", "Область", "Дата иссл.", "Метод", "Носитель", "Статус", "Пароль"]
    cutoff_dt = datetime.datetime.now() - datetime.timedelta(days=config.LOG_RETENTION_DAYS)
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    default_ws = _get_workstation_label(pacs_id)

    new_rows = []
    for st in studies_data:
        ws = _get_workstation_label(st.get("pacs_id") or pacs_id) if st.get("pacs_id") else default_ws
        pat = str(st.get("name", "Unknown")).strip()
        desc = str(st.get("description", "")).strip()
        s_date = str(st.get("date", "")).strip()
        mod = str(st.get("modality", "")).strip()
        new_rows.append([now_str, ws, operator, pat, desc, s_date, mod, target, status, zip_password])

    target_log = config.LOG_FILE
    fallback_log = os.path.join(config.LOGS_DIR, "burn_history.csv")
    try:
        os.makedirs(os.path.dirname(target_log), exist_ok=True)
    except Exception:
        target_log = fallback_log

    lock_path = f"{target_log}.lock"
    lock_fd = _acquire_log_lock(lock_path)
    try:
        kept_rows = []
        if os.path.isfile(target_log):
            try:
                with open(target_log, mode="r", newline="", encoding="utf-8-sig") as f:
                    reader = csv.reader(f, delimiter=";")
                    for idx, row in enumerate(reader):
                        if idx == 0 and row and next(iter(row), "") == "Дата и время":
                            continue
                        if not row:
                            continue
                        try:
                            row_dt = datetime.datetime.strptime(next(iter(row), ""), "%Y-%m-%d %H:%M:%S")
                            if row_dt >= cutoff_dt:
                                kept_rows.append(row)
                        except ValueError:
                            kept_rows.append(row)
            except Exception:
                pass

        kept_rows.extend(new_rows)
        try:
            with open(target_log, mode="w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(header)
                w.writerows(kept_rows)
        except PermissionError:
            with open(target_log, mode="a", newline="", encoding="utf-8-sig") as f:
                csv.writer(f, delimiter=";").writerows(new_rows)
        except Exception:
            if target_log != fallback_log:
                with open(fallback_log, mode="a", newline="", encoding="utf-8-sig") as f:
                    csv.writer(f, delimiter=";").writerows(new_rows)
    finally:
        _release_log_lock(lock_fd, lock_path)


def get_burned_today_map() -> dict[str, dict]:
    """Читает успешные записи за последние 3 дня и накапливает носители (DVD+USB+ZIP) и пароль."""
    result: dict[str, dict] = {}
    log_path = config.LOG_FILE
    if not os.path.isfile(log_path):
        return result

    cutoff_dt = datetime.datetime.now() - datetime.timedelta(days=3)
    try:
        with open(log_path, mode="r", newline="", encoding="utf-8-sig") as f:
            reader = csv.reader(f, delimiter=";")
            for idx, row in enumerate(reader):
                if idx == 0 and row and next(iter(row), "") == "Дата и время":
                    continue
                if len(row) < 7:
                    continue

                it = iter(row)
                pwd_col = ""
                if len(row) >= 9:
                    ts_str = next(it, "").strip()
                    ws_str = next(it, "").strip()
                    operator = next(it, "").strip()
                    patient = next(it, "").strip()
                    desc_col = _norm_study_desc(next(it, ""))
                    s_date = next(it, "").strip()
                    mod = next(it, "").strip().upper()
                    target = next(it, "").strip()
                    status = next(it, "").strip()
                    pwd_col = next(it, "").strip()
                else:
                    ts_str = next(it, "").strip()
                    ws_str = ""
                    operator = next(it, "").strip()
                    patient = next(it, "").strip()
                    s_date = next(it, "").strip()
                    mod = next(it, "").strip().upper()
                    target = next(it, "").strip()
                    status = next(it, "").strip()
                    desc_col = _norm_study_desc(next(it, ""))

                if status != "Успешно":
                    continue
                try:
                    dt_obj = datetime.datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                    if dt_obj < cutoff_dt:
                        continue
                    time_hm = dt_obj.strftime("%d.%m %H:%M")
                except ValueError:
                    time_hm = ts_str

                base_patient = re.sub(r"\s*\(\+\d+\s*иссл\.\)$", "", patient).strip().upper()
                media_short = "ZIP🔒" if (target.startswith("ZIP") and pwd_col) else ("ZIP" if target.startswith("ZIP") else ("DVD" if target.startswith("DVD") else "USB"))
                op_full = f"{operator} [{ws_str}]" if ws_str else operator

                keys = []
                if desc_col:
                    for part_desc in desc_col.split(" | "):
                        if part_desc:
                            keys.append(f"{base_patient}|{s_date}|DESC|{part_desc}")
                else:
                    for m_part in mod.split("+"):
                        if m_part:
                            keys.append(f"{base_patient}|{s_date}|MOD|{m_part}")

                for k in keys:
                    entry = result.setdefault(k, {
                        "media_list": [],
                        "details": [],
                        "time": time_hm,
                        "operator": op_full,
                        "zip_password": "",
                    })
                    if media_short not in entry["media_list"]:
                        entry["media_list"].append(media_short)
                    if pwd_col:
                        entry["zip_password"] = pwd_col
                    entry["details"].append(f"{target} ({time_hm}, {op_full})")
                    entry["media"] = "+".join(entry["media_list"])
                    entry["target"] = " | ".join(entry["details"])
                    entry["time"] = time_hm
                    entry["operator"] = op_full
    except Exception:
        pass
    return result


def mark_burned_studies(studies: list[dict]) -> list[dict]:
    if not studies:
        return studies
    burned_map = get_burned_today_map()
    if not burned_map:
        return studies
    for st in studies:
        pat_up = str(st.get("name", "")).strip().upper()
        s_date = str(st.get("date", "")).strip()
        desc_up = _norm_study_desc(st.get("description", ""))
        mod_up = str(st.get("modality", "")).strip().upper()

        info = None
        if desc_up:
            info = burned_map.get(f"{pat_up}|{s_date}|DESC|{desc_up}")
        if not info and mod_up:
            info = burned_map.get(f"{pat_up}|{s_date}|MOD|{mod_up}")
        if info:
            st["burned_info"] = info
    return studies
def _dcm_str(ds, tag_name: str, default: str = "") -> str:
    val = getattr(ds, tag_name, None)
    return str(val).strip() if val is not None else default


def _xml_esc(val: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", str(val or ""))
    return (
        cleaned
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def build_media_structure(files: list[str], stage_dir: str, job_id: str = ""):
    """Раскладывает DICOM-файлы по PA/ST/SE/IM, создает DICOMDIR и при необходимости dicom.xml для Inobitec."""
    active_viewer = config.get_active_viewer()
    viewer_id = active_viewer.get("id", "inobitec").lower()
    viewer_dir = active_viewer.get("abs_path", "")

    if viewer_dir and os.path.isdir(viewer_dir):
        shutil.copytree(viewer_dir, stage_dir, dirs_exist_ok=True)

    patients = {}

    for src_path in files:
        if cancel_flag or (job_id and job_id != _active_job_id):
            raise RuntimeError("Операция отменена пользователем.")

        ds = pydicom.dcmread(src_path, stop_before_pixels=True)

        full_name = _dcm_str(ds, "PatientName", "Unknown").replace("^", " ").strip()
        pid = _dcm_str(ds, "PatientID", "UNKNOWN_ID")
        sex = _dcm_str(ds, "PatientSex", "")
        birthday = _dcm_str(ds, "PatientBirthDate", "")

        study_uid = _dcm_str(ds, "StudyInstanceUID", uuid.uuid4().hex)
        study_date = _dcm_str(ds, "StudyDate", "")
        study_time = _dcm_str(ds, "StudyTime", "")
        study_desc = _dcm_str(ds, "StudyDescription", "")

        series_uid = _dcm_str(ds, "SeriesInstanceUID", uuid.uuid4().hex)
        s_num_raw = _dcm_str(ds, "SeriesNumber", "0")
        series_num = int(s_num_raw) if s_num_raw.isdigit() else 0
        series_desc = _dcm_str(ds, "SeriesDescription", "")
        series_date = _dcm_str(ds, "SeriesDate", study_date)
        series_time = _dcm_str(ds, "SeriesTime", study_time)
        modality = _dcm_str(ds, "Modality", "OT")

        sop_uid = _dcm_str(ds, "SOPInstanceUID", uuid.uuid4().hex)
        sop_class_uid = _dcm_str(ds, "SOPClassUID", "")
        i_num_raw = _dcm_str(ds, "InstanceNumber", "0")
        inst_num = int(i_num_raw) if i_num_raw.isdigit() else 0

        pat_key = f"{pid}_{full_name}"
        if pat_key not in patients:
            patients[pat_key] = {
                "FullName": full_name,
                "PID": pid,
                "Sex": sex,
                "Birthday": birthday,
                "studies": {}
            }

        studies = patients[pat_key]["studies"]
        if study_uid not in studies:
            studies[study_uid] = {
                "UID": study_uid,
                "Date": study_date,
                "Time": study_time,
                "Description": study_desc,
                "series": {}
            }

        series_map = studies[study_uid]["series"]
        if series_uid not in series_map:
            series_map[series_uid] = {
                "UID": series_uid,
                "Number": series_num,
                "Description": series_desc,
                "Date": series_date,
                "Time": series_time,
                "Modality": modality,
                "images": []
            }

        series_map[series_uid]["images"].append({
            "src_path": src_path,
            "UID": sop_uid,
            "SopClassUID": sop_class_uid,
            "InstanceNumber": inst_num
        })

    generate_inobitec_xml = (viewer_id == "inobitec")
    xml_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<DicomInfo>'
    ]

    for pa_idx, pat_data in enumerate(patients.values(), start=1):
        pa_dir_name = f"PA{pa_idx:06d}"
        pa_abs_dir = os.path.join(stage_dir, pa_dir_name)
        os.makedirs(pa_abs_dir, exist_ok=True)

        if generate_inobitec_xml:
            xml_lines.append('  <PatientInfo>')
            xml_lines.append(f'    <FullName>{_xml_esc(pat_data["FullName"])}</FullName>')
            xml_lines.append(f'    <PID>{_xml_esc(pat_data["PID"])}</PID>')
            xml_lines.append(f'    <Sex>{_xml_esc(pat_data["Sex"])}</Sex>')
            xml_lines.append(f'    <Birthday>{_xml_esc(pat_data["Birthday"])}</Birthday>')

        for st_idx, st_data in enumerate(pat_data["studies"].values(), start=1):
            st_dir_name = f"ST{st_idx:06d}"

            if generate_inobitec_xml:
                xml_lines.append(f'    <Study UID="{_xml_esc(st_data["UID"])}">')
                xml_lines.append(f'      <Date>{_xml_esc(st_data["Date"])}</Date>')
                xml_lines.append(f'      <Time>{_xml_esc(st_data["Time"])}</Time>')
                xml_lines.append(f'      <Description>{_xml_esc(st_data["Description"])}</Description>')

            sorted_series = sorted(st_data["series"].values(), key=lambda x: (x["Number"], x["UID"]))
            for se_idx, se_data in enumerate(sorted_series, start=1):
                se_dir_name = f"SE{se_idx:06d}"
                if generate_inobitec_xml:
                    xml_lines.append(f'      <Series UID="{_xml_esc(se_data["UID"])}">')
                    xml_lines.append(f'        <Description>{_xml_esc(se_data["Description"])}</Description>')
                    xml_lines.append(f'        <Date>{_xml_esc(se_data["Date"])}</Date>')
                    xml_lines.append(f'        <Time>{_xml_esc(se_data["Time"])}</Time>')
                    xml_lines.append(f'        <Modality>{_xml_esc(se_data["Modality"])}</Modality>')

                target_se_dir = os.path.join(pa_abs_dir, st_dir_name, se_dir_name)
                os.makedirs(target_se_dir, exist_ok=True)
                sorted_images = sorted(se_data["images"], key=lambda x: (x["InstanceNumber"], x["UID"]))
                for im_idx, im_data in enumerate(sorted_images, start=1):
                    if cancel_flag or (job_id and job_id != _active_job_id):
                        raise RuntimeError("Операция отменена пользователем.")

                    im_file_name = f"IM{im_idx:06d}"
                    dst_file_path = os.path.join(target_se_dir, im_file_name)
                    os.replace(im_data["src_path"], dst_file_path)

                    if generate_inobitec_xml:
                        fast_hash = hashlib.sha256(im_data["UID"].encode("utf-8")).hexdigest()
                        rel_xml_path = f"\\{pa_dir_name}\\{st_dir_name}\\{se_dir_name}\\{im_file_name}"
                        xml_lines.append(f'        <Image UID="{_xml_esc(im_data["UID"])}">')
                        xml_lines.append(f'          <Path>{rel_xml_path}</Path>')
                        xml_lines.append(f'          <Hash>{fast_hash}</Hash>')
                        xml_lines.append(f'          <SopClassUID>{_xml_esc(im_data["SopClassUID"])}</SopClassUID>')
                        xml_lines.append('        </Image>')

                if generate_inobitec_xml:
                    xml_lines.append('      </Series>')
            if generate_inobitec_xml:
                xml_lines.append('    </Study>')
        if generate_inobitec_xml:
            xml_lines.append('  </PatientInfo>')

    if generate_inobitec_xml:
        xml_lines.append('</DicomInfo>')
        xml_path = os.path.join(stage_dir, "dicom.xml")
        xml_bytes = ("\n".join(xml_lines) + "\n").encode("utf-8")
        with open(xml_path, "wb") as xf:
            xf.write(xml_bytes)

    pa_folders = [f"PA{i:06d}" for i in range(1, len(patients) + 1)]
    if os.path.isfile(config.DCMMKDIR_PATH) and pa_folders:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        cmd = [config.DCMMKDIR_PATH, "+r", "+I"]
        for pf in pa_folders:
            cmd.extend(["+id", pf])
        subprocess.run(cmd, cwd=stage_dir, startupinfo=startupinfo, capture_output=True)


def _build_volume_label(template: str, study_info: dict, max_len: int) -> str:
    raw_date = str(study_info.get("date", "")).strip()
    raw_mod = str(study_info.get("modality", "")).replace("\\", "_").strip()
    raw_desc = format_search_name(str(study_info.get("description", "")))
    name_parts = str(study_info.get("name", "")).split()
    raw_pat = next(iter(name_parts), "")

    filled = (
        (template or "DICOM_DISK")
        .replace("{date}", raw_date)
        .replace("{mod}", raw_mod)
        .replace("{desc}", raw_desc)
        .replace("{patient}", raw_pat)
    )
    clean = re.sub(r"[^A-Za-z0-9_]", "_", filled).upper()
    clean = re.sub(r"_+", "_", clean).strip("_")
    return (clean or "DICOM_DISK")[:max_len]
class _ImapiWriteEvents:
    def __init__(self):
        self.finalize_start = None

    def OnUpdate(self, disc_format_data, progress):
        if cancel_flag or (_current_burn_job_id and _current_burn_job_id != _active_job_id):
            try:
                disc_format_data.CancelWrite()
            except Exception:
                pass
            return

        total_t = getattr(progress, "TotalTime", 0) or 1
        elapsed_t = getattr(progress, "ElapsedTime", 0)

        if elapsed_t < total_t:
            pct = 40 + int((elapsed_t / total_t) * 46)
            _update_job_state(
                _current_burn_job_id, "working", pct, "Прожиг DVD",
                f"Запись данных ({int(elapsed_t)} / {int(total_t)} сек)...",
                _current_burn_patient
            )
        else:
            if self.finalize_start is None:
                self.finalize_start = time.time()
            fin_el = time.time() - self.finalize_start
            pct = min(87 + int(fin_el / 6), 95)
            _update_job_state(
                _current_burn_job_id, "working", pct, "Финализация DVD",
                f"Закрытие сессии диска ({int(fin_el)} сек)...",
                _current_burn_patient
            )


def burn_dvd_imapi2(drive_letter: str, stage_dir: str, patient: str, volume_label: str, job_id: str = ""):
    """Полностью тихая запись ISO9660+Joliet через встроенный Windows IMAPI2 с прогрессом извлечения лотка."""
    global _current_burn_patient, _current_burn_job_id
    _current_burn_patient = patient
    _current_burn_job_id = job_id

    pythoncom.CoInitialize()
    try:
        disc_master = win32com.client.Dispatch("IMAPI2.MsftDiscMaster2")
        target_recorder = None
        for idx in range(disc_master.Count):
            rec_id = disc_master.Item(idx)
            rec = win32com.client.Dispatch("IMAPI2.MsftDiscRecorder2")
            rec.InitializeDiscRecorder(rec_id)
            vol_paths = [p.rstrip("\\").upper() for p in rec.VolumePathNames]
            if drive_letter.upper() in vol_paths:
                target_recorder = rec
                break

        if not target_recorder:
            raise RuntimeError(f"Привод {drive_letter} не найден в системе IMAPI2.")

        fsi = win32com.client.Dispatch("IMAPI2FS.MsftFileSystemImage")
        fsi.FileSystemsToCreate = 3
        fsi.VolumeName = volume_label
        fsi.ChooseImageDefaults(target_recorder)
        fsi.Root.AddTree(stage_dir, False)

        result_image = fsi.CreateResultImage()
        image_stream = result_image.ImageStream

        data_writer = win32com.client.Dispatch("IMAPI2.MsftDiscFormat2Data")
        data_writer.Recorder = target_recorder
        data_writer.ClientName = "Disky"

        win32com.client.WithEvents(data_writer, _ImapiWriteEvents)
        data_writer.Write(image_stream)

        if cancel_flag or (job_id and job_id != _active_job_id):
            raise RuntimeError("Прожиг прерван пользователем!")

        _update_job_state(job_id, "working", 97, "Извлечение диска", f"Открытие лотка привода {drive_letter}...", patient)
        try:
            target_recorder.EjectMedia()
        except Exception:
            pass
    finally:
        pythoncom.CoUninitialize()

def copy_usb_buffered(src_dir: str, dst_dir: str, patient: str, job_id: str = "") -> float:
    files, total_bytes = [], 0
    for root, _, fnames in os.walk(src_dir):
        for fn in fnames:
            sp = os.path.join(root, fn)
            sz = os.path.getsize(sp)
            files.append((sp, os.path.join(dst_dir, os.path.relpath(sp, src_dir)), sz))
            total_bytes += sz

    copied, t0 = 0, time.time()
    avg_speed = 0.0
    for sp, dp, sz in files:
        if cancel_flag or (job_id and job_id != _active_job_id):
            raise RuntimeError("Запись на флешку отменена пользователем.")
        os.makedirs(os.path.dirname(dp), exist_ok=True)
        with open(sp, "rb") as fs, open(dp, "wb") as fd:
            shutil.copyfileobj(fs, fd, length=config.USB_BUFFER_BYTES)
        copied += sz
        elapsed = max(time.time() - t0, 0.1)
        avg_speed = (copied / (1024**2)) / elapsed
        pct = 40 + int((copied / max(total_bytes, 1)) * 58)
        slow_hint = (
            f" — ⚠️ Медленная флешка (< {config.USB_MIN_SPEED_MBS} МБ/с)!"
            if (elapsed >= 20.0 and copied > 15 * 1024 * 1024 and avg_speed < config.USB_MIN_SPEED_MBS)
            else ""
        )
        _update_job_state(
            job_id, "working", pct, "Запись USB",
            f"Записано {copied // (1024**2)} / {total_bytes // (1024**2)} МБ ({avg_speed:.1f} МБ/с){slow_hint}",
            patient
        )
    return round(avg_speed, 1)

def make_unique_folder(drive_root: str, base_name: str) -> str:
    candidate = os.path.join(drive_root, base_name)
    counter = 2
    while os.path.exists(candidate):
        candidate = os.path.join(drive_root, f"{base_name}_{counter}")
        counter += 1
    return candidate


def _estimate_studies_bytes(studies_data: list[dict]) -> int:
    total_mb = config.get_viewer_size_mb()
    for st in studies_data:
        inst = int(st.get("instances") or 0)
        m = str(st.get("modality", "")).upper()
        per_slice = 0.35
        if "CT" in m:
            per_slice = 0.52
        elif "MR" in m:
            per_slice = 0.22
        elif "CR" in m or "DX" in m:
            per_slice = 8.0
        elif "US" in m:
            per_slice = 1.5
        total_mb += int(inst * per_slice)
    return total_mb * 1024 * 1024


def _build_zip_filename(studies_data: list[dict], is_bulk: bool) -> str:
    first_study = next(iter(studies_data))
    main_patient = first_study["name"]
    all_mods = "+".join(sorted(set(s["modality"] for s in studies_data)))
    s_date = first_study["date"]
    today_str = datetime.date.today().strftime("%Y-%m-%d")
    clean_pat = re.sub(r"[^A-Za-zА-Яа-яЁё0-9_-]+", "_", main_patient).strip("_") or "Patient"

    if is_bulk:
        tpl = getattr(config, "BULK_ZIP_FILENAME", "DICOM_{count}studies_{date}") or "DICOM_{count}studies_{date}"
        raw_name = (
            tpl.replace("{count}", str(len(studies_data)))
            .replace("{date}", today_str)
            .replace("{patient}", clean_pat)
            .replace("{mod}", all_mods)
        )
        safe_name = re.sub(r"[^A-Za-zА-Яа-яЁё0-9_+()-]+", "_", raw_name).strip("_") or f"DICOM_{len(studies_data)}studies_{today_str}"
        return f"{safe_name}.zip"

    date_part = f"{s_date[:4]}-{s_date[4:6]}-{s_date[6:8]}" if len(s_date) == 8 else today_str
    return f"{clean_pat}_{date_part}_{all_mods}.zip"


def run_clean_usb_job(drive: str):
    """Фоновая очистка (быстрое форматирование) USB-накопителя с прогресс-баром от 0% до 100%."""
    job_id = _begin_new_job("Очистка USB", f"Подготовка очистки флешки {drive}...", f"USB {drive}")
    apply_process_priority()
    ok, msg = clean_usb_drive_with_progress(
        drive,
        lambda pct, text: _update_job_state(job_id, "working", pct, "Очистка USB", text, f"USB {drive}")
    )
    if ok:
        _update_job_state(job_id, "done", 100, "Готово", msg, f"USB {drive}")
        _play_sound_async("success")
        _notify_tray("Disky", msg)
    else:
        _update_job_state(job_id, "error", 0, "Ошибка", msg, f"USB {drive}")
        _play_sound_async("error")
        _notify_tray("Disky — Ошибка", msg)

def _download_studies_with_retry(studies_data: list[dict], raw_dir: str, job_id: str, label_patient: str, pacs_id: str, p_start: int, p_end: int) -> list[str]:
    all_files = []
    n_studies = max(1, len(studies_data))

    for idx, st in enumerate(studies_data, start=1):
        if cancel_flag or job_id != _active_job_id:
            raise RuntimeError("Операция отменена пользователем.")
        sub_raw = os.path.join(raw_dir, f"study_{idx}")
        os.makedirs(sub_raw, exist_ok=True)
        st_pacs = st.get("pacs_id") or pacs_id

        seg_start = p_start + int(((idx - 1) / n_studies) * (p_end - p_start))
        seg_end = p_start + int((idx / n_studies) * (p_end - p_start))
        exp_i = int(st.get("instances") or 0)
        base_cnt = len(all_files)

        _update_job_state(job_id, "working", seg_start, "Загрузка PACS", f"Исследование {idx} из {n_studies}...", label_patient)

        def _on_study_prog(cnt, _jid=job_id, _b=base_cnt, _s0=seg_start, _s1=seg_end, _ei=exp_i, _idx=idx):
            denom = max(_ei, cnt + 15, 1)
            frac = min(1.0, cnt / denom)
            pct = _s0 + int(frac * max(1, _s1 - _s0))
            _update_job_state(
                _jid, "working", pct, "Загрузка PACS",
                f"Загружено срезов: {_b + cnt} (иссл. {_idx}/{n_studies})",
                label_patient
            )

        part_files = download_study(
            st["uid"], sub_raw,
            _on_study_prog,
            lambda: cancel_flag or (job_id != _active_job_id),
            pacs_id=st_pacs
        )

        # Быстрая сверка (0.2 сек): не догрузил ли томограф новые серии за время скачивания?
        _srv_ser, srv_inst = get_current_pacs_stats(st["uid"], pacs_id=st_pacs)
        if srv_inst > len(part_files):
            _update_job_state(
                job_id, "working", seg_end, "Дозагрузка PACS",
                f"На PACS появились новые срезы ({len(part_files)} -> {srv_inst}), докачиваем...",
                label_patient
            )
            shutil.rmtree(sub_raw, ignore_errors=True)
            os.makedirs(sub_raw, exist_ok=True)
            part_files = download_study(
                st["uid"], sub_raw,
                _on_study_prog,
                lambda: cancel_flag or (job_id != _active_job_id),
                pacs_id=st_pacs
            )

        all_files.extend(part_files)
        _update_job_state(
            job_id, "working", seg_end, "Загрузка PACS",
            f"Загружено срезов: {len(all_files)} (иссл. {idx}/{n_studies})",
            label_patient
        )

    return all_files

def run_media_job(mode: str, drive: str, studies_data: list[dict], operator: str, pacs_id: str = ""):
    first_study = next(iter(studies_data))
    main_patient = first_study["name"]
    label_patient = main_patient if len(studies_data) == 1 else f"{main_patient} (+{len(studies_data)-1} иссл.)"
    job_id = _begin_new_job("Подготовка", f"Подготовка записи на {mode.upper()} ({drive})...", label_patient)
    apply_process_priority()

    tid = uuid.uuid4().hex[:8]
    raw_dir = os.path.join(config.TEMP_DIR, f"{tid}_raw")
    stage_dir = os.path.join(config.TEMP_DIR, f"{tid}_stage")
    log_path = os.path.join(config.TEMP_DIR, f"{tid}_burn.log")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(stage_dir, exist_ok=True)
    target_lbl = f"{mode.upper()} ({drive})"

    all_mods = "+".join(sorted(set(s["modality"] for s in studies_data)))
    s_date = first_study["date"]
    est_bytes = _estimate_studies_bytes(studies_data)
    slow_usb_note = ""

    try:
        disk_st = get_cache_disk_status()
        if disk_st["crit"]:
            raise RuntimeError(
                f"Недостаточно места на диске с кэшем {disk_st['drive']} (свободно {disk_st['free_pct']}% / {disk_st['free_gb']} ГБ)! Освободите место на диске."
            )

        if mode == "usb":
            usb_root_chk = f"{drive}\\"
            if not os.path.exists(usb_root_chk):
                raise RuntimeError(f"Флешка {drive} не найдена или отключена!")
            try:
                _t, _u, usb_free = shutil.disk_usage(usb_root_chk)
                if usb_free < est_bytes:
                    raise RuntimeError(
                        f"Недостаточно места на флешке {drive} (свободно {usb_free // (1024**2)} МБ, требуется ~{est_bytes // (1024**2)} МБ с просмотрщиком)!"
                    )
            except RuntimeError:
                raise
            except Exception:
                pass

        _update_job_state(job_id, "working", 3, "Загрузка PACS", "Запрос метаданных на PACS...", label_patient)
        initial_stats = [
            get_current_pacs_stats(st["uid"], pacs_id=st.get("pacs_id") or pacs_id)
            for st in studies_data
        ]
        initial_series_total = sum(s for s, _i in initial_stats)
        initial_inst_total = sum(i for _s, i in initial_stats)

        all_files = _download_studies_with_retry(studies_data, raw_dir, job_id, label_patient, pacs_id, p_start=5, p_end=35)
        initial_inst_total = max(initial_inst_total, len(all_files))

        if not all_files:
            raise RuntimeError("Сервер не передал снимки.")


        _update_job_state(job_id, "working", 36, "Подготовка", f"Формирование структуры и DICOMDIR ({len(all_files)} файлов)...", label_patient)
        build_media_structure(all_files, stage_dir, job_id=job_id)

        total_sz = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fn in os.walk(stage_dir) for f in fn)
        done_msg = ""
        if mode == "dvd":
            if total_sz > config.DVD_MAX_SIZE_BYTES:
                raise RuntimeError(f"Объем ({total_sz // (1024**2)} МБ) больше DVD ({config.DVD_MAX_SIZE_BYTES // (1024**2)} МБ). Используйте USB!")

            dvd_label = _build_volume_label(config.DVD_VOLUME_LABEL, first_study, max_len=16)

            if getattr(config, "DVD_ENGINE", "IMAPI2") == "IMGBURN":
                _update_job_state(job_id, "working", 40, "Прожиг DVD", f"Запись через ImgBurn на {drive}...", label_patient)
                cmd = [
                    config.IMGBURN_PATH, "/MODE", "BUILD", "/BUILDINPUTMODE", "STANDARD", "/BUILDOUTPUTMODE", "DEVICE",
                    "/SRC", f"{stage_dir}\\", "/DEST", drive, "/VOLUMELABEL", dvd_label,
                    "/FILESYSTEM", "ISO9660 + Joliet", "/PRIORITY", config.IMGBURN_PRIORITY, "/LOG", log_path,
                    "/START", "/EJECT", "/CLOSE", "/NOIMAGEDETAILS"
                ]
                proc = subprocess.Popen(cmd)
                t0, est = time.time(), max(30, (total_sz / (1024**2)) / config.DVD_EST_SPEED_MBS)
                while proc.poll() is None:
                    if cancel_flag or job_id != _active_job_id:
                        proc.terminate()
                        raise RuntimeError("Прожиг прерван пользователем!")
                    time.sleep(1.5)
                    el = time.time() - t0
                    _update_job_state(job_id, "working", 40 + int(min(el / est, 0.95) * 56), "Прожиг DVD", f"Запись диска ({int(el)} сек)...", label_patient)

                ltxt = open(log_path, encoding="utf-8", errors="ignore").read() if os.path.exists(log_path) else ""
                if proc.returncode != 0 or "Operation Successfully Completed" not in ltxt:
                    raise RuntimeError("Ошибка записи DVD через ImgBurn (проверьте болванку или привод)!")
            else:
                _update_job_state(job_id, "working", 40, "Прожиг DVD", f"Подготовка образа и запись на {drive}...", label_patient)
                burn_dvd_imapi2(drive, stage_dir, label_patient, dvd_label, job_id=job_id)

            done_msg = f"DVD успешно записан ({drive}, метка {dvd_label})! Лоток открыт."
        elif mode == "usb":
            usb_root = f"{drive}\\"
            try:
                _t, _u, usb_free_exact = shutil.disk_usage(usb_root)
                if usb_free_exact < (total_sz + 8 * 1024 * 1024):
                    raise RuntimeError(
                        f"Недостаточно места на флешке {drive} (свободно {usb_free_exact // (1024**2)} МБ, итоговый объём с просмотрщиком {total_sz // (1024**2)} МБ)!"
                    )
            except RuntimeError:
                raise
            except Exception:
                pass

            has_existing_dicom = (
                os.path.exists(os.path.join(usb_root, "DICOMDIR"))
                or os.path.exists(os.path.join(usb_root, "dicom.xml"))
                or os.path.exists(os.path.join(usb_root, "PA000001"))
            )

            if not has_existing_dicom:
                actual_speed = copy_usb_buffered(stage_dir, usb_root, label_patient, job_id=job_id)
                if 0 < actual_speed < config.USB_MIN_SPEED_MBS:
                    slow_usb_note = f" [⚠️ Медленная флешка: {actual_speed:.1f} МБ/с]"
                try:
                    vol_info = win32api.GetVolumeInformation(usb_root)
                    it_v = iter(vol_info)
                    next(it_v, None)
                    next(it_v, None)
                    next(it_v, None)
                    next(it_v, None)
                    fs_name = str(next(it_v, "")).upper()
                    usb_max = 32 if fs_name == "NTFS" else 11
                    new_lbl = _build_volume_label(config.USB_VOLUME_LABEL, first_study, max_len=usb_max)
                    win32api.SetVolumeLabel(usb_root, new_lbl)
                except Exception:
                    pass
                done_msg = f"Записано в корень флешки {drive} ({len(studies_data)} иссл., готов автозапуск){slow_usb_note}"
            else:
                if len(studies_data) > 1:
                    tpl = getattr(config, "BULK_ZIP_FILENAME", "DICOM_{count}studies_{date}") or "DICOM_{count}studies_{date}"
                    today_str = datetime.date.today().strftime("%Y-%m-%d")
                    clean_pat = re.sub(r"[^A-Za-z0-9_-]+", "_", format_search_name(main_patient)).strip("_") or "Patient"
                    raw_folder = (
                        tpl.replace("{count}", str(len(studies_data)))
                        .replace("{date}", today_str)
                        .replace("{patient}", clean_pat)
                        .replace("{mod}", all_mods)
                    )
                    base_folder = re.sub(r"[^A-Za-z0-9_+()-]+", "_", raw_folder).strip("_") or f"DICOM_{len(studies_data)}studies_{today_str}"
                else:
                    raw_desc = first_study.get("description") or all_mods
                    translit_desc = format_search_name(raw_desc)
                    safe_pat = re.sub(r"[^A-Za-z0-9_]", "_", main_patient).strip("_")[:20]
                    safe_desc = re.sub(r"[^A-Za-z0-9_]", "_", translit_desc).strip("_")[:25]
                    base_folder = re.sub(r"_+", "_", f"{safe_pat}_{all_mods}_{safe_desc}_{s_date}").strip("_")
                usb_dst = make_unique_folder(usb_root, base_folder)

                actual_speed = copy_usb_buffered(stage_dir, usb_dst, label_patient, job_id=job_id)
                if 0 < actual_speed < config.USB_MIN_SPEED_MBS:
                    slow_usb_note = f" [⚠️ Медленная флешка: {actual_speed:.1f} МБ/с]"
                done_msg = f"Записано на {drive} в папку {os.path.basename(usb_dst)}{slow_usb_note}"

        _update_job_state(job_id, "working", 99, "Сверка PACS", "Проверка целостности серий и срезов на сервере...", label_patient)
        time.sleep(2.5)
        actual_stats = [
            get_current_pacs_stats(st["uid"], pacs_id=st.get("pacs_id") or pacs_id)
            for st in studies_data
        ]
        actual_series_total = sum(s for s, _i in actual_stats)
        actual_inst_total = sum(i for _s, i in actual_stats)
        downloaded_total = len(all_files)

        grew_series = (initial_series_total > 0 and actual_series_total > initial_series_total)
        grew_inst = (initial_inst_total > 0 and actual_inst_total > initial_inst_total)
        missing_vs_initial = (initial_inst_total == 0 and actual_inst_total > downloaded_total)

        if grew_series or grew_inst or missing_vs_initial:
            diff_ser = max(0, actual_series_total - initial_series_total)
            diff_inst = max(0, actual_inst_total - (initial_inst_total if initial_inst_total > 0 else downloaded_total))
            warn_msg = (
                f"Запись завершена ({target_lbl}), НО на PACS догрузились новые данные "
                f"(+{diff_ser} сер. / +{diff_inst} ср., стало {actual_series_total} сер. / {actual_inst_total} ср.)! Повторите запись."
            )
            _update_job_state(job_id, "warning", 100, "Внимание", warn_msg, label_patient)
            _play_sound_async("error")
            _notify_tray("Disky — Внимание", warn_msg)
            write_log_entries(operator, studies_data, target_lbl, f"Предупреждение: догрузилось +{diff_ser} сер. / +{diff_inst} ср.", pacs_id=pacs_id)
        else:
            _update_job_state(job_id, "done", 100, "Готово", done_msg, label_patient)
            _play_sound_async("success")
            _notify_tray("Disky — Готово", done_msg)
            write_log_entries(operator, studies_data, target_lbl, "Успешно", pacs_id=pacs_id)

    except Exception as e:
        _update_job_state(job_id, "error", 0, "Ошибка / Отмена", str(e), label_patient)
        _play_sound_async("error")
        _notify_tray("Disky — Ошибка", str(e))
        write_log_entries(operator, studies_data, target_lbl, str(e), pacs_id=pacs_id)
    finally:
        shutil.rmtree(raw_dir, ignore_errors=True)
        shutil.rmtree(stage_dir, ignore_errors=True)
        if os.path.exists(log_path):
            try:
                os.remove(log_path)
            except Exception:
                pass
        cleanup_temp_dir(max_age_hours=3)
def _generate_zip_password() -> str:
    length = getattr(config, "ZIP_PASSWORD_LENGTH", 6)
    return "".join(secrets.choice("0123456789") for _ in range(length))


def _pack_stage_to_zip(stage_dir: str, zip_out_path: str, zip_pwd: str, job_id: str, patient: str = "", zip_filename: str = ""):
    if not os.path.isfile(config.SEVEN_ZIP_PATH):
        raise RuntimeError(f"Не найден архиватор 7z.exe по пути: {config.SEVEN_ZIP_PATH}")

    if os.path.isfile(zip_out_path):
        try:
            os.remove(zip_out_path)
        except Exception:
            pass

    total_bytes = 0
    for dp, _, fn in os.walk(stage_dir):
        for f in fn:
            try:
                total_bytes += os.path.getsize(os.path.join(dp, f))
            except Exception:
                pass
    total_bytes = max(total_bytes, 1)

    cmd = [
        config.SEVEN_ZIP_PATH,
        "a",
        "-tzip",
        "-mx=0",
        "-y",
    ]
    if zip_pwd:
        cmd.extend(["-mem=ZipCrypto", f"-p{zip_pwd}"])

    cmd.extend([zip_out_path, "*"])

    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE

    proc = subprocess.Popen(
        cmd,
        cwd=stage_dir,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        startupinfo=startupinfo,
        creationflags=subprocess.CREATE_NO_WINDOW,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )

    zip_dir = os.path.dirname(zip_out_path)
    zip_base = os.path.basename(zip_out_path)
    action_lbl = "Шифрование и упаковка" if zip_pwd else "Упаковка"

    while proc.poll() is None:
        if cancel_flag or job_id != _active_job_id:
            proc.terminate()
            raise RuntimeError("Операция отменена пользователем.")
        time.sleep(0.25)

        cur_bytes = 0
        try:
            for entry in os.scandir(zip_dir):
                if entry.name.startswith(zip_base) and entry.is_file():
                    cur_bytes = max(cur_bytes, entry.stat().st_size)
        except Exception:
            pass

        if cur_bytes > 0:
            frac = min(1.0, cur_bytes / total_bytes)
            pct = 80 + int(frac * 18)
            _update_job_state(
                job_id, "working", pct, "Архивация",
                f"{action_lbl} {zip_filename} ({cur_bytes // (1024**2)} / {total_bytes // (1024**2)} МБ)...",
                patient
            )

    _, stderr_out = proc.communicate()
    if proc.returncode != 0:
        err_detail = stderr_out.strip()[-200:] if stderr_out else f"код {proc.returncode}"
        raise RuntimeError(f"Ошибка упаковки ZIP (7-Zip): {err_detail}")




def run_zip_job(studies_data: list[dict], pacs_id: str = "", operator: str = "", is_bulk: bool = False, encrypt: bool = False):
    first_study = next(iter(studies_data))
    main_patient = first_study["name"]
    label_patient = main_patient if len(studies_data) == 1 else f"{main_patient} (+{len(studies_data)-1} иссл.)"
    job_id = _begin_new_job("Подготовка", "Подготовка формирования ZIP-архива...", label_patient)
    apply_process_priority()

    tid = uuid.uuid4().hex[:8]
    raw_dir = os.path.join(config.TEMP_DIR, f"{tid}_raw")
    stage_dir = os.path.join(config.TEMP_DIR, f"{tid}_stage")
    zip_out_path = os.path.join(config.TEMP_DIR, f"export_{tid}.zip")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(stage_dir, exist_ok=True)

    old_zip = task_state.get("zip_path", "")
    if old_zip and os.path.isfile(old_zip):
        try:
            os.remove(old_zip)
        except Exception:
            pass

    zip_pwd = _generate_zip_password() if encrypt else ""

    try:
        disk_st = get_cache_disk_status()
        if disk_st["crit"]:
            raise RuntimeError(
                f"Недостаточно места на диске с кэшем {disk_st['drive']} (свободно {disk_st['free_pct']}% / {disk_st['free_gb']} ГБ)! Освободите место на диске."
            )

        task_state["zip_path"] = ""
        task_state["zip_name"] = ""
        task_state["zip_password"] = ""
        all_files = _download_studies_with_retry(studies_data, raw_dir, job_id, label_patient, pacs_id, p_start=5, p_end=60)

        if not all_files:
            raise RuntimeError("Сервер не передал снимки.")


        _update_job_state(job_id, "working", 65, "Подготовка", f"Формирование структуры и DICOMDIR ({len(all_files)} файлов)...", label_patient)
        build_media_structure(all_files, stage_dir, job_id=job_id)

        if not getattr(config, "ZIP_INCLUDE_VIEWER", True):
            for entry in os.scandir(stage_dir):
                if not (entry.name.upper().startswith("PA") or entry.name.upper() == "DICOMDIR"):
                    if entry.is_dir():
                        shutil.rmtree(entry.path, ignore_errors=True)
                    else:
                        try:
                            os.remove(entry.path)
                        except Exception:
                            pass

        zip_filename = _build_zip_filename(studies_data, is_bulk=is_bulk)
        pack_label = f"Шифрование и упаковка {zip_filename}..." if zip_pwd else f"Упаковка {zip_filename}..."
        _update_job_state(job_id, "working", 80, "Архивация", pack_label, label_patient)
        _pack_stage_to_zip(stage_dir, zip_out_path, zip_pwd, job_id, label_patient, zip_filename)


        task_state["zip_path"] = zip_out_path
        task_state["zip_name"] = zip_filename
        task_state["zip_password"] = zip_pwd

        if zip_pwd:
            done_text = f"Архив {zip_filename} готов! Пароль: {zip_pwd}"
            tray_text = f"Архив {zip_filename} готов (пароль: {zip_pwd})."
            log_target = f"ZIP🔒 ({zip_filename})"
        else:
            done_text = f"Архив {zip_filename} готов — скачивание..."
            tray_text = f"ZIP-архив {zip_filename} готов."
            log_target = f"ZIP ({zip_filename})"

        _update_job_state(job_id, "zip_ready", 100, "Готово", done_text, label_patient)
        _play_sound_async("success")
        _notify_tray("Disky — Готово", tray_text)
        write_log_entries(operator or "Не указан", studies_data, log_target, "Успешно", pacs_id=pacs_id, zip_password=zip_pwd)

    except Exception as e:
        if os.path.isfile(zip_out_path):
            try:
                os.remove(zip_out_path)
            except Exception:
                pass
        _update_job_state(job_id, "error", 0, "Ошибка / Отмена", str(e), label_patient)
        _play_sound_async("error")
        _notify_tray("Disky — Ошибка", str(e))
        write_log_entries(operator or "Не указан", studies_data, "ZIP", str(e), pacs_id=pacs_id)
    finally:
        shutil.rmtree(raw_dir, ignore_errors=True)
        shutil.rmtree(stage_dir, ignore_errors=True)
        cleanup_temp_dir(max_age_hours=3)

import threading

_job_queue: list[dict] = []
_queue_lock = threading.Lock()
_queue_event = threading.Event()
_active_job_meta: dict = {}


def get_queue_info() -> dict:
    with _queue_lock:
        cnt = len(_job_queue)
        next_label = ""
        if cnt > 0:
            nxt = next(iter(_job_queue))
            next_label = f"{nxt['patient']} → {nxt['target']}"
        return {"count": cnt, "next": next_label}


def clear_pending_queue() -> int:
    with _queue_lock:
        removed = len(_job_queue)
        _job_queue.clear()
        return removed


def is_drive_busy(drive: str) -> bool:
    drv = drive.strip().upper()
    if not drv:
        return False
    with _queue_lock:
        if task_state.get("status") == "working" and _active_job_meta.get("drive") == drv:
            return True
        return any(item.get("drive") == drv for item in _job_queue)


def enqueue_job(job_type: str, studies_data: list[dict], **kwargs) -> tuple[bool, str, bool]:
    """Добавляет задачу в очередь с проверкой дублей и занятости DVD. Возвращает (ok, msg, is_queued)."""
    first_study = next(iter(studies_data))
    main_pat = first_study.get("name", "Patient")
    pat_lbl = main_pat if len(studies_data) == 1 else f"{main_pat} (+{len(studies_data)-1})"
    uids_sig = ",".join(sorted(str(s.get("uid", "")) for s in studies_data))

    if job_type == "media":
        mode = kwargs.get("mode", "usb").lower()
        drive = kwargs.get("drive", "").strip().upper()
        target = f"{mode.upper()} ({drive})"
        sig = f"media:{mode}:{drive}:{uids_sig}"
    else:
        mode = "zip"
        drive = ""
        enc = bool(kwargs.get("encrypt", False))
        target = "ZIP🔒" if enc else "ZIP"
        sig = f"zip:{enc}:{uids_sig}"

    with _queue_lock:
        is_working = (task_state.get("status") == "working")
        active_sig = _active_job_meta.get("sig", "") if is_working else ""
        if sig == active_sig or any(x.get("sig") == sig for x in _job_queue):
            return False, "Эта задача уже выполняется или находится в очереди.", False

        if job_type == "media" and mode == "dvd" and drive:
            dvd_in_use = (is_working and _active_job_meta.get("mode") == "dvd" and _active_job_meta.get("drive") == drive)
            dvd_in_q = any(x.get("mode") == "dvd" and x.get("drive") == drive for x in _job_queue)
            if dvd_in_use or dvd_in_q:
                return False, f"Привод {drive} уже занят или стоит в очереди (после прожига нужно сменить диск).", False

        _job_queue.append({
            "type": job_type,
            "mode": mode,
            "drive": drive,
            "patient": pat_lbl,
            "target": target,
            "sig": sig,
            "studies": studies_data,
            "kwargs": kwargs,
        })
        q_len = len(_job_queue)
        queued_now = is_working or (q_len > 1)

    _queue_event.set()
    return True, (f"Добавлено в очередь (#{q_len}): {pat_lbl} → {target}" if queued_now else "Запущено"), queued_now


def _queue_dispatcher_loop():
    global _active_job_meta
    while True:
        _queue_event.wait()
        while True:
            with _queue_lock:
                if not _job_queue:
                    _active_job_meta = {}
                    _queue_event.clear()
                    break
                job = _job_queue.pop(0)
                _active_job_meta = {"sig": job["sig"], "mode": job["mode"], "drive": job["drive"]}

            if job["type"] == "media":
                kw = job["kwargs"]
                run_media_job(kw["mode"], kw["drive"], job["studies"], kw["operator"], kw["pacs_id"])
            elif job["type"] == "zip":
                kw = job["kwargs"]
                run_zip_job(job["studies"], kw["pacs_id"], kw["operator"], kw["is_bulk"], kw["encrypt"])


threading.Thread(target=_queue_dispatcher_loop, daemon=True).start()

