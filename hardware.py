import os
import shutil
import stat
import subprocess
import time
import win32api
import win32file
import config

IOCTL_STORAGE_CHECK_VERIFY2 = 0x002D0800


def _check_cdrom_media(drive_letter: str) -> tuple[bool, str]:
    """Мгновенная низкоуровневая проверка наличия диска в приводе без WMI и без прав админа."""
    vol_path = f"\\\\.\\{drive_letter}"
    handle = None
    try:
        handle = win32file.CreateFile(
            vol_path,
            0,
            win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE,
            None,
            win32file.OPEN_EXISTING,
            0,
            None
        )
        win32file.DeviceIoControl(handle, IOCTL_STORAGE_CHECK_VERIFY2, None, 0)
    except Exception:
        return False, f"{drive_letter} (Нет диска / лоток открыт)"
    finally:
        if handle:
            try:
                win32file.CloseHandle(handle)
            except Exception:
                pass

    root_path = f"{drive_letter}\\"
    try:
        sec, b_sec, free_cl, tot_cl = win32api.GetDiskFreeSpace(root_path)
        free_bytes = free_cl * sec * b_sec
        if free_bytes == 0 and tot_cl > 0:
            return False, f"{drive_letter} (Диск уже записан)"
        return True, f"{drive_letter} (Чистый диск готов)"
    except Exception:
        return True, f"{drive_letter} (Чистый диск готов)"


def _is_usb_empty(root_path: str) -> bool:
    skip_names = {"system volume information", "$recycle.bin", "found.000"}
    try:
        for entry in os.scandir(root_path):
            if entry.name.lower() not in skip_names:
                return False
        return True
    except Exception:
        return False


def _on_rm_error(func, path, _exc_info):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        pass


def clean_usb_drive_with_progress(drive_letter: str, progress_cb=None) -> tuple[bool, str]:
    """Быстрое тихое форматирование USB в исходную ФС (FAT32/exFAT/NTFS) с пустой меткой."""
    drv = drive_letter.strip().upper().rstrip("\\")
    if len(drv) != 2 or not drv.endswith(":") or drv in ("A:", "B:", "C:"):
        return False, f"Недопустимый диск для очистки: {drv}"

    root_path = f"{drv}\\"
    if win32file.GetDriveType(root_path) != win32file.DRIVE_REMOVABLE:
        return False, f"Диск {drv} не является съёмным USB-накопителем!"

    fs_name = "FAT32"
    try:
        vol_info = win32api.GetVolumeInformation(root_path)
        if isinstance(vol_info, tuple):
            it = iter(vol_info)
            _cur_lbl = next(it, None)
            _serial = next(it, None)
            _max_len = next(it, None)
            _flags = next(it, None)
            detected_fs = str(next(it, "")).strip().upper()
            if detected_fs in ("FAT32", "EXFAT", "NTFS"):
                fs_name = detected_fs
    except Exception:
        pass

    if progress_cb:
        progress_cb(20, f"Быстрое форматирование {drv} ({fs_name})...")

    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

    cmd = ["format.com", drv, f"/FS:{fs_name}", "/Q", "/Y"]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            startupinfo=startupinfo,
        )
        try:
            if proc.stdin:
                proc.stdin.write(b"\r\n")
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            pass

        pct = 25
        while proc.poll() is None:
            time.sleep(0.3)
            pct = min(pct + 14, 92)
            if progress_cb:
                progress_cb(pct, f"Форматирование {drv} в {fs_name}...")

        if proc.returncode == 0:
            if progress_cb:
                progress_cb(100, f"Флешка {drv} отформатирована ({fs_name}).")
            return True, f"Флешка {drv} быстро отформатирована ({fs_name})."
    except Exception:
        pass

    skip_names = {"system volume information", "$recycle.bin", "found.000"}
    try:
        entries = [e for e in os.scandir(root_path) if e.name.lower() not in skip_names]
        total_items = len(entries)
        for idx, entry in enumerate(entries, start=1):
            pct = 30 + int((idx / max(total_items, 1)) * 68)
            if progress_cb:
                progress_cb(pct, f"Очистка ({idx}/{total_items}): {entry.name}...")
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, onerror=_on_rm_error)
            else:
                try:
                    os.chmod(entry.path, stat.S_IWRITE)
                except Exception:
                    pass
                os.remove(entry.path)
        if progress_cb:
            progress_cb(100, f"Флешка {drv} очищена (удалено объектов: {total_items}).")
        return True, f"Флешка {drv} очищена (удалено объектов: {total_items})."
    except PermissionError:
        return False, f"Флешка {drv} защищена от записи или файл занят другой программой!"
    except Exception as e:
        return False, f"Ошибка очистки {drv}: {str(e)}"


def scan_drives() -> dict:
    dvd_drives, usb_drives = [], []

    bitmask = win32api.GetLogicalDrives()
    for idx in range(26):
        if not (bitmask & (1 << idx)):
            continue
        drive = f"{chr(65 + idx)}:"
        path = f"{drive}\\"
        dtype = win32file.GetDriveType(path)

        if dtype == win32file.DRIVE_CDROM:
            is_ready, label = _check_cdrom_media(drive)
            dvd_drives.append({"letter": drive, "ready": is_ready, "label": label})

        elif dtype == win32file.DRIVE_REMOVABLE and drive not in ("A:", "B:"):
            try:
                vol_info = win32api.GetVolumeInformation(path)
                vol = (next(iter(vol_info), "") if isinstance(vol_info, tuple) else str(vol_info)) or "USB"
                sec, b_sec, free_cl, _ = win32api.GetDiskFreeSpace(path)
                free_gb = round((free_cl * sec * b_sec) / (1024**3), 1)
                is_empty = _is_usb_empty(path)
                star_mark = " ⭐" if is_empty else ""
                usb_drives.append({
                    "letter": drive,
                    "ready": free_gb >= config.USB_MIN_FREE_GB,
                    "free_gb": free_gb,
                    "is_empty": is_empty,
                    "vol": vol,
                    "label": f"{drive} [{vol}]{star_mark} — {free_gb} ГБ свободно"
                })
            except Exception:
                usb_drives.append({"letter": drive, "ready": False, "is_empty": False, "label": f"{drive} [НЕ ЧИТАЕТСЯ]"})

    return {"dvd": dvd_drives, "usb": usb_drives}
