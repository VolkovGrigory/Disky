import datetime
import os
import re
import subprocess
import time
from pydicom.dataset import Dataset
from pynetdicom import AE
from pynetdicom.sop_class import StudyRootQueryRetrieveInformationModelFind
import config

_TRANSLIT_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya"
}

_AUX_MODALITIES = {"SR", "PR", "KO", "DOC", "AU", "OT", "SC"}
_SERIES_SCANNER_CACHE: dict[str, tuple[str, str, str]] = {}
_LOGGED_SCANNERS_SET: set[str] = set()
_RE_CYR = re.compile(r"[а-яё]")
_RE_NON_DIGIT = re.compile(r"[^0-9]")


def _create_find_ae(pacs_cfg: dict) -> AE:
    timeout = getattr(config, "PACS_TIMEOUT_SEC", 15)
    ae = AE(ae_title=pacs_cfg["local_aet"])
    ae.acse_timeout = min(10, timeout)
    ae.dimse_timeout = timeout + 10
    ae.network_timeout = timeout
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)
    return ae


def format_search_name(text: str) -> str:
    cleaned = text.strip().lower()
    if _RE_CYR.search(cleaned):
        cleaned = "".join(_TRANSLIT_MAP.get(ch, ch) for ch in cleaned)
    return " ".join(w.capitalize() for w in cleaned.split())


def _clean_modality(mod_raw: str) -> tuple[str, list[str]]:
    all_mods = [m.strip().upper() for m in mod_raw.replace("\\", ",").split(",") if m.strip()]
    primary = [m for m in all_mods if m not in _AUX_MODALITIES]
    display_str = "+".join(dict.fromkeys(primary)) if primary else "+".join(dict.fromkeys(all_mods))
    return display_str, all_mods


def _calc_study_age_minutes(study_date_raw: str, study_time_raw: str) -> int:
    try:
        d_clean = study_date_raw.strip()
        t_clean = _RE_NON_DIGIT.sub("", study_time_raw.strip())[:6].ljust(6, "0")
        if len(d_clean) == 8 and len(t_clean) == 6:
            st_dt = datetime.datetime.strptime(f"{d_clean}{t_clean}", "%Y%m%d%H%M%S")
            return max(0, int((datetime.datetime.now() - st_dt).total_seconds() // 60))
    except Exception:
        pass
    return 9999


def _lookup_scanner_alias(key_candidates: list[str]) -> tuple[str, str] | None:
    scanner_map = getattr(config, "SCANNER_MAP", {}) or {}
    for cand in key_candidates:
        c_clean = str(cand or "").strip()
        if not c_clean:
            continue
        c_low = c_clean.lower()
        for map_key, info in scanner_map.items():
            k_clean = str(map_key).strip()
            if not k_clean:
                continue
            if c_clean.startswith(k_clean) or (k_clean.lower() in c_low):
                if isinstance(info, dict):
                    lbl = str(info.get("label", k_clean)).strip()
                    clr = str(info.get("color", "info")).strip() or "info"
                else:
                    lbl, clr = str(info).strip(), "info"
                return lbl, clr
    return None


def _build_hw_fingerprint(uid: str, model: str, station: str, dev_serial: str) -> str:
    st_name = station.strip()
    s_num = dev_serial.strip()
    mod_name = model.strip()
    if st_name:
        return f"st:{st_name}"
    if s_num:
        return f"sn:{s_num}"
    if mod_name:
        return f"md:{mod_name}"
    parts = [p for p in uid.strip().split(".") if p]
    if len(parts) >= 7:
        return "uid:" + ".".join(parts[:7])
    return ""


def _log_unique_scanner(pacs_id: str, ser_mod: str, dev_ser: str, st_name: str, mod_name: str):
    if not getattr(config, "DEBUG_SCANNERS_LOG", False):
        return
    sig = f"[{pacs_id}] {ser_mod} | ST={st_name!r} | MD={mod_name!r} | SN={dev_ser!r}"
    if sig in _LOGGED_SCANNERS_SET:
        return
    _LOGGED_SCANNERS_SET.add(sig)
    try:
        dbg_path = os.path.join(config.LOGS_DIR, "scanners_debug.txt")
        existing = ""
        if os.path.isfile(dbg_path):
            with open(dbg_path, encoding="utf-8") as rf:
                existing = rf.read()
        if sig not in existing:
            with open(dbg_path, "a", encoding="utf-8") as df:
                df.write(sig + "\n")
    except Exception:
        pass


def _resolve_series_scanner(assoc, study_uid: str, pacs_id: str = "") -> tuple[str, str, str]:
    if not assoc.is_established:
        return "", "", ""
    ds = Dataset()
    ds.QueryRetrieveLevel = "SERIES"
    ds.StudyInstanceUID = study_uid
    for tag in ("Modality", "SeriesInstanceUID", "StationName", "DeviceSerialNumber", "ManufacturerModelName"):
        setattr(ds, tag, "")

    best_tomo = ("", "", "")
    fallback_any = ("", "", "")

    for status, ident in assoc.send_c_find(ds, StudyRootQueryRetrieveInformationModelFind):
        if status and status.Status in (0xFF00, 0xFF01) and ident:
            ser_mod = str(getattr(ident, "Modality", "")).strip().upper()
            s_uid = str(getattr(ident, "SeriesInstanceUID", "")).strip()
            dev_ser = str(getattr(ident, "DeviceSerialNumber", "")).strip()
            st_name = str(getattr(ident, "StationName", "")).strip()
            mod_name = str(getattr(ident, "ManufacturerModelName", "")).strip()
            _log_unique_scanner(pacs_id, ser_mod, dev_ser, st_name, mod_name)

            hw_id = _build_hw_fingerprint(s_uid, mod_name, st_name, dev_ser)
            if not hw_id:
                continue

            raw_info = st_name or mod_name or dev_ser or hw_id
            alias = _lookup_scanner_alias([st_name, dev_ser, mod_name, s_uid])
            if alias:
                entry = (f"lbl:{next(iter(alias))}", next(iter(alias)), alias[-1])
            else:
                entry = (f"auto:{hw_id}", raw_info, "info")

            if ser_mod not in _AUX_MODALITIES and not next(iter(best_tomo), ""):
                best_tomo = entry
            elif not next(iter(fallback_any), ""):
                fallback_any = entry

    return best_tomo if next(iter(best_tomo), "") else fallback_any


def _assign_scanners(studies: list[dict], assoc, pacs_id: str) -> list[dict]:
    if not getattr(config, "ENABLE_SCANNER_FILTER", True):
        return []

    unresolved = []
    for st in studies:
        cache_key = f"{pacs_id}:{st['uid']}"
        is_tomo = any(m in st["modality"] for m in ("CT", "MR"))
        if is_tomo:
            if cache_key in _SERIES_SCANNER_CACHE:
                st["scanner_id"], st["scanner_label"], st["scanner_color"] = _SERIES_SCANNER_CACHE[cache_key]
            else:
                unresolved.append((st, cache_key))

    for st, cache_key in unresolved[:250]:
        try:
            res = _resolve_series_scanner(assoc, st["uid"], pacs_id=pacs_id)
            if len(_SERIES_SCANNER_CACHE) >= 3000:
                _SERIES_SCANNER_CACHE.clear()
            _SERIES_SCANNER_CACHE[cache_key] = res
            st["scanner_id"], st["scanner_label"], st["scanner_color"] = res
        except Exception:
            break

    auto_by_mod: dict[str, set[str]] = {}
    for st in studies:
        if st["scanner_id"].startswith("auto:"):
            m_key = st["modality"] or "OT"
            auto_by_mod.setdefault(m_key, set()).add(st["scanner_id"])

    auto_labels: dict[tuple[str, str], tuple[str, str]] = {}
    colors = ("info", "warning", "primary", "success")
    c_idx = 0
    for mod, sc_ids in sorted(auto_by_mod.items()):
        sorted_ids = sorted(sc_ids)
        for num, sc_id in enumerate(sorted_ids, start=1):
            short_lbl = mod if len(sorted_ids) == 1 else f"{mod} {num}"
            alias = _lookup_scanner_alias([short_lbl])
            if alias:
                auto_labels[(mod, sc_id)] = alias
            else:
                auto_labels[(mod, sc_id)] = (short_lbl, colors[c_idx % len(colors)])
                c_idx += 1

    seen: dict[str, dict] = {}
    for st in studies:
        sc_id = st["scanner_id"]
        if not sc_id:
            continue
        m_key = st["modality"] or "OT"
        pair_key = (m_key, sc_id)
        if pair_key in auto_labels:
            st["scanner_label"], st["scanner_color"] = auto_labels[pair_key]
        full_sc_id = f"{m_key}:{sc_id}"
        st["scanner_id"] = full_sc_id
        if full_sc_id not in seen:
            seen[full_sc_id] = {
                "id": full_sc_id,
                "label": st["scanner_label"],
                "color": st["scanner_color"],
                "modality": m_key,
            }

    return sorted(seen.values(), key=lambda x: (x["modality"], x["label"]))
def find_studies(
    search_name: str = "",
    study_date_iso: str = "",
    birth_date_iso: str = "",
    selected_modalities: list[str] = None,
    pacs_id: str = ""
) -> tuple[list[dict], list[dict]]:
    pacs_cfg = config.get_pacs_config(pacs_id)
    ae = _create_find_ae(pacs_cfg)
    norm_selected = {m.strip().upper() for m in (selected_modalities or []) if m.strip()}
    query_str = format_search_name(search_name) if search_name else ""

    ds = Dataset()
    ds.QueryRetrieveLevel = "STUDY"
    ds.StudyDate = study_date_iso.replace("-", "") if study_date_iso else ""
    ds.PatientBirthDate = birth_date_iso.replace("-", "") if birth_date_iso else ""
    ds.PatientName = f"*{query_str}*" if query_str else "*"
    ds.ModalitiesInStudy = next(iter(norm_selected)) if len(norm_selected) == 1 else ""

    for tag in ("PatientID", "StudyInstanceUID", "StudyDescription", "StudyTime",
                "StationName", "DeviceSerialNumber", "ManufacturerModelName",
                "NumberOfStudyRelatedSeries", "NumberOfStudyRelatedInstances"):
        setattr(ds, tag, "")

    try:
        assoc = ae.associate(pacs_cfg["ip"], pacs_cfg["port"], ae_title=pacs_cfg["aet"])
    except Exception as e:
        raise ConnectionError(f"Сервер PACS ({pacs_cfg['ip']}:{pacs_cfg['port']}) недоступен: {e}")

    if not assoc.is_established:
        raise ConnectionError(f"Не удалось подключиться к {pacs_cfg['ip']}:{pacs_cfg['port']} (проверьте сеть или AET).")

    studies = []
    try:
        for status, ident in assoc.send_c_find(ds, StudyRootQueryRetrieveInformationModelFind):
            if status and status.Status in (0xFF00, 0xFF01) and ident:
                mod_display, study_mods = _clean_modality(str(getattr(ident, "ModalitiesInStudy", "")).upper())
                if norm_selected and not (norm_selected & set(study_mods)):
                    continue

                uid_str = str(ident.StudyInstanceUID).strip()
                dev_ser = str(getattr(ident, "DeviceSerialNumber", "")).strip()
                st_name = str(getattr(ident, "StationName", "")).strip()
                mod_name = str(getattr(ident, "ManufacturerModelName", "")).strip()

                sc_id, sc_label, sc_color = ("", "", "")
                if not any(m in ("CT", "MR") for m in study_mods):
                    hw_id = _build_hw_fingerprint(uid_str, mod_name, st_name, dev_ser)
                    if hw_id:
                        sc_id, sc_label, sc_color = (f"auto:{hw_id}", mod_name or st_name or hw_id, "info")

                t_full = str(getattr(ident, "StudyTime", ""))
                t_raw = t_full[:4]
                b_raw = str(getattr(ident, "PatientBirthDate", ""))
                s_raw = str(getattr(ident, "StudyDate", ""))

                studies.append({
                    "uid": uid_str,
                    "pacs_id": pacs_cfg["id"],
                    "pacs_label": pacs_cfg.get("label", pacs_cfg["id"]),
                    "name": str(getattr(ident, "PatientName", "Unknown")).replace("^", " ").strip(),
                    "birth_date": f"{b_raw[6:8]}.{b_raw[4:6]}.{b_raw[:4]}" if len(b_raw) == 8 else b_raw,
                    "modality": mod_display,
                    "scanner_id": sc_id,
                    "scanner_label": sc_label,
                    "scanner_color": sc_color,
                    "description": str(getattr(ident, "StudyDescription", "")),
                    "series": str(getattr(ident, "NumberOfStudyRelatedSeries", "")),
                    "instances": str(getattr(ident, "NumberOfStudyRelatedInstances", "")),
                    "time": f"{t_raw[:2]}:{t_raw[2:]}" if len(t_raw) == 4 else "",
                    "date": s_raw,
                    "date_formatted": f"{s_raw[6:8]}.{s_raw[4:6]}.{s_raw[:4]}" if len(s_raw) == 8 else s_raw,
                    "age_min": _calc_study_age_minutes(s_raw, t_full),
                })

        detected_scanners = _assign_scanners(studies, assoc, pacs_cfg["id"])
    finally:
        if assoc.is_established:
            assoc.release()

    studies.sort(key=lambda x: (x["date"], x["time"]), reverse=True)
    return studies, detected_scanners


def get_current_pacs_stats(study_uid: str, pacs_id: str = "") -> tuple[int, int]:
    """Возвращает (количество_серий, количество_срезов) по запросу уровня SERIES."""
    try:
        pacs_cfg = config.get_pacs_config(pacs_id)
        ae = _create_find_ae(pacs_cfg)
        ds = Dataset()
        ds.QueryRetrieveLevel = "SERIES"
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = ""
        ds.NumberOfSeriesRelatedInstances = ""

        series_count = 0
        total_inst = 0
        assoc = ae.associate(pacs_cfg["ip"], pacs_cfg["port"], ae_title=pacs_cfg["aet"])
        if assoc.is_established:
            for status, ident in assoc.send_c_find(ds, StudyRootQueryRetrieveInformationModelFind):
                if status and status.Status in (0xFF00, 0xFF01) and ident:
                    series_count += 1
                    val = str(getattr(ident, "NumberOfSeriesRelatedInstances", "0")).strip()
                    if val.isdigit():
                        total_inst += int(val)
            if assoc.is_established:
                assoc.release()
        return series_count, total_inst
    except Exception:
        return 0, 0


def _fast_count_files(directory: str) -> int:
    try:
        with os.scandir(directory) as it:
            return sum(1 for entry in it if entry.is_file())
    except Exception:
        return 0


def download_study(study_uid: str, save_dir: str, progress_cb, cancel_check, pacs_id: str = "") -> list[str]:
    if not os.path.isfile(config.GETSCU_PATH):
        raise RuntimeError(f"Не найдена утилита getscu.exe по пути: {config.GETSCU_PATH}")

    pacs_cfg = config.get_pacs_config(pacs_id)
    t_sec = str(getattr(config, "PACS_TIMEOUT_SEC", 15))
    cmd = [
        config.GETSCU_PATH,
        "-aet", pacs_cfg["local_aet"],
        "-aec", pacs_cfg["aet"],
        "-to", t_sec,
        "-ta", t_sec,
        "-td", t_sec,
        "--max-pdu", "131072",
        "-S",
        "-k", "QueryRetrieveLevel=STUDY",
        "-k", f"StudyInstanceUID={study_uid}",
        "-od", save_dir,
        pacs_cfg["ip"],
        str(pacs_cfg["port"])
    ]


    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        startupinfo=startupinfo, text=True, encoding="utf-8", errors="ignore"
    )

    max_count = 0
    while proc.poll() is None:
        if cancel_check():
            proc.terminate()
            raise RuntimeError("Операция отменена пользователем.")
        time.sleep(0.15)
        cnt = _fast_count_files(save_dir)
        if cnt > max_count:
            max_count = cnt
            progress_cb(max_count)

    _, stderr_out = proc.communicate()
    downloaded = [entry.path for entry in os.scandir(save_dir) if entry.is_file()]

    err_lines = [
        line.strip() for line in stderr_out.splitlines()
        if any(tag in line for tag in ("E:", "Failed", "Refused", "Aborted", "Cannot", "Timeout"))
    ]

    if proc.returncode != 0 or err_lines:
        err_detail = " | ".join(err_lines[:2]) if err_lines else (stderr_out.strip()[-200:] or f"код {proc.returncode}")
        raise RuntimeError(f"Обрыв связи с PACS при загрузке ({len(downloaded)} срезов): {err_detail}")

    if not downloaded:
        raise RuntimeError("Сервер PACS не передал ни одного снимка (проверьте сеть).")

    final_cnt = max(max_count, len(downloaded))
    progress_cb(final_cnt)
    return downloaded
