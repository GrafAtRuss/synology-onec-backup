#!/usr/bin/env python3
import datetime
import binascii
import errno
import fcntl
import glob
import hashlib
import json
import os
import re
import socket
import signal
import subprocess
import sys
import time

import lic
import platform as plats

VAR = "/var/packages/OneCBackup/var"
TARGET = "/var/packages/OneCBackup/target"
TASKS = os.path.join(VAR, "tasks.json")
LOG = os.path.join(VAR, "backup.log")
STATUS = os.path.join(VAR, "status.json")
_log_path = LOG
_job_id = ""
_pause_note = "На паузе"
_paused_total = 0.0
_control_off = False
_designer_link = {"on": False}


def task_log_path(task_id):
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id or ""))
    folder = os.path.join(VAR, "logs")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, (safe or "common") + ".log")


def use_log(task_id):
    global _log_path, _job_id, _paused_total, _pause_note, _control_off
    _job_id = str(task_id or "")
    _paused_total = 0.0
    _pause_note = "На паузе"
    _control_off = False
    _log_path = task_log_path(task_id)


def log(msg):
    line = "%s %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(_log_path), exist_ok=True)
        with open(_log_path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        pass


def notify(text):
    binary = "/usr/syno/bin/synodsmnotify"
    if not os.path.isfile(binary):
        return
    try:
        subprocess.run(
            [binary, "@administrators", "Synology 1C Enterprise Backup & Restore", text],
            timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _safe_id(task_id):
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id or "")) or "x"


def pid_path(task_id):
    return os.path.join(VAR, "run", _safe_id(task_id) + ".pid")


def mark_running(task_id):
    folder = os.path.join(VAR, "run")
    os.makedirs(folder, exist_ok=True)
    path = pid_path(task_id)
    payload = ("%s\n%s\n" % (os.getpid(), task_id)).encode("utf-8")
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            try:
                pid = int(open(path, encoding="utf-8").read().splitlines()[0] or "0")
            except Exception:
                pid = 0
            if _pid_alive(pid) and pid != os.getpid():
                return False
            try:
                os.remove(path)
            except OSError:
                return False
            continue
        else:
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            return True
    return False


def clear_running(task_id):
    path = pid_path(task_id)
    try:
        pid = int(open(path, encoding="utf-8").read().splitlines()[0] or "0")
    except Exception:
        return
    if pid != os.getpid():
        return
    try:
        os.remove(path)
    except OSError:
        pass


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as exc:
        # Процесс есть, но он чужого пользователя: для службы это всё ещё живая выгрузка.
        if getattr(exc, "errno", None) == errno.EPERM:
            return True
        return False
    return True


def _pid_missing(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return getattr(exc, "errno", None) != errno.EPERM
    return False


def alive_ids():
    folder = os.path.join(VAR, "run")
    found = []
    seen = set()
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            if not name.endswith(".pid"):
                continue
            path = os.path.join(folder, name)
            try:
                lines = open(path, encoding="utf-8").read().splitlines()
                pid = int(lines[0] or "0")
                real = lines[1] if len(lines) > 1 else name[:-4]
            except Exception:
                pid, real = 0, name[:-4]
            if _pid_missing(pid):
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            args = _proc_cmdline_args(pid)
            if args and not _is_our_backup(args):
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            found.append(str(real))
            seen.add(str(real))
    for task_id, pid in _scan_workers():
        if task_id in seen:
            continue
        _adopt(task_id, pid)
        found.append(task_id)
        seen.add(task_id)
    return found


def set_status(**kw):
    task_id = str(kw.get("task_id") or "")
    if kw.get("phase") != "pause" and task_id and control_get(task_id) == "pause":
        return
    data = {
        "running": bool(kw.get("running")),
        "task_id": task_id,
        "percent": int(kw.get("percent") or 0),
        "phase": kw.get("phase") or "",
        "message": kw.get("message") or "",
        "updated": time.time(),
    }
    try:
        folder = os.path.join(VAR, "state")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, _safe_id(task_id) + ".json")
        tmp = "%s.%s.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


class JobStopped(Exception):
    pass


def control_path(task_id):
    return os.path.join(VAR, "run", _safe_id(task_id) + ".ctrl")


def clear_control(task_id):
    try:
        os.remove(control_path(task_id))
    except OSError:
        pass


def ignore_control():
    global _control_off
    _control_off = True


def control_get(task_id):
    try:
        text = open(control_path(task_id), encoding="utf-8").read().strip().lower()
    except OSError:
        return ""
    if text in ("pause", "cancel"):
        return text
    return ""


def request_control(task_id, action):
    action = (action or "").strip().lower()
    os.makedirs(os.path.join(VAR, "run"), exist_ok=True)
    path = control_path(task_id)
    if action == "resume":
        clear_control(task_id)
        return True
    if action not in ("pause", "cancel"):
        return False
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(action + "\n")
    os.replace(tmp, path)
    return True

_PKG_TOKEN = "OneCBackup"
_COPY_SUFFIXES = (".dt", ".cf", ".dt.gz", ".cf.gz")


def _proc_cmdline_args(pid):
    try:
        raw = open("/proc/%d/cmdline" % int(pid), "rb").read()
    except (OSError, ValueError):
        return None
    if not raw:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\x00") if part]


def _is_our_backup(args):
    if not args:
        return False
    mine = os.path.abspath(__file__)
    script = False
    for arg in args:
        text = str(arg).replace("\\", "/")
        if os.path.abspath(text) == mine:
            return True
        if os.path.basename(text) in ("backup.py", "backup.sh"):
            script = True
    if not script:
        return False
    return _PKG_TOKEN in " ".join(str(arg) for arg in args)


def _task_from_args(args):
    if not args:
        return ""
    for index, arg in enumerate(args):
        base = os.path.basename(str(arg).replace("\\", "/"))
        if base in ("backup.py", "backup.sh") and index + 1 < len(args):
            nxt = str(args[index + 1])
            if nxt.startswith("-"):
                continue
            if re.match(r"^[A-Za-z0-9_-]{1,80}$", nxt):
                return nxt
        if arg == "--restore" and index + 1 < len(args):
            path = args[index + 1]
            try:
                with open(path, encoding="utf-8") as handle:
                    data = json.load(handle)
            except Exception:
                continue
            if isinstance(data, dict):
                tid = str(data.get("task_id") or data.get("id") or "")
                if re.match(r"^[A-Za-z0-9_-]{1,80}$", tid):
                    return tid
    return ""


def _scan_workers():
    found = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return found
    for name in names:
        if not name.isdigit():
            continue
        args = _proc_cmdline_args(name)
        if not args or not _is_our_backup(args):
            continue
        task_id = _task_from_args(args)
        if not task_id:
            continue
        found.append((task_id, int(name)))
    return found


def _adopt(task_id, pid):
    try:
        os.makedirs(os.path.join(VAR, "run"), exist_ok=True)
        path = pid_path(task_id)
        tmp = path + ".adopt"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write("%s\n%s\n" % (int(pid), task_id))
        os.replace(tmp, path)
    except OSError:
        pass


def find_worker(task_id):
    task_id = str(task_id or "")
    if not task_id:
        return 0
    path = pid_path(task_id)
    try:
        pid = int(open(path, encoding="utf-8").read().splitlines()[0] or "0")
    except Exception:
        pid = 0
    if pid and _pid_alive(pid):
        args = _proc_cmdline_args(pid)
        if args and _is_our_backup(args) and _task_from_args(args) == task_id:
            return pid
    for found_id, found_pid in _scan_workers():
        if found_id == task_id:
            _adopt(task_id, found_pid)
            return found_pid
    return 0


def _boot_time():
    try:
        handle = open("/proc/stat", encoding="utf-8")
    except OSError:
        return 0
    try:
        for line in handle:
            if line.startswith("btime "):
                try:
                    return int(line.split()[1])
                except (IndexError, ValueError):
                    return 0
    finally:
        handle.close()
    return 0


def _proc_started(pid):
    try:
        text = open("/proc/%d/stat" % int(pid), encoding="utf-8").read()
    except (OSError, ValueError):
        return 0.0
    cut = text.rfind(")")
    if cut < 0:
        return 0.0
    fields = text[cut + 2:].split()
    try:
        ticks = int(fields[19])
    except (IndexError, ValueError):
        return 0.0
    try:
        hz = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError, AttributeError):
        hz = 100
    btime = _boot_time()
    if not btime or not hz:
        return 0.0
    return float(btime) + (float(ticks) / float(hz))


def _code_mtime():
    try:
        return os.path.getmtime(os.path.abspath(__file__))
    except OSError:
        return 0.0


def _installed_mark():
    # Сборщик пакета ставит файлам старую дату, поэтому по mtime нельзя понять,
    # успела ли выгрузка загрузиться уже с этим кодом. Ориентир — старт службы.
    # Тест подменяет _code_mtime, и тогда берётся его значение.
    try:
        file_m = os.path.getmtime(os.path.abspath(__file__))
    except OSError:
        file_m = 0.0
    try:
        mark = float(_code_mtime() or 0)
    except Exception:
        mark = 0.0
    if mark and file_m and abs(mark - file_m) > 5:
        return mark
    started = _proc_started(os.getpid())
    parent = _proc_started(os.getppid()) if os.getppid() > 1 else 0.0
    picks = []
    if started > 0:
        picks.append(started)
    if parent > 0 and started > 0 and 0 <= (started - parent) < 86400:
        picks.append(parent)
    if picks:
        return min(picks)
    return mark or file_m or 0.0


def _worker_live(pid):
    # Процесс, запущенный уже этой службой, сам читает команду паузы.
    # Более ранний процесс файл команды не увидит: его нужно остановить снаружи.
    started = _proc_started(pid)
    mark = _installed_mark()
    if started <= 0 or mark <= 0:
        return False
    return started + 2.0 >= mark


def _stat_fields(pid):
    try:
        text = open("/proc/%d/stat" % int(pid), encoding="utf-8").read()
    except (OSError, ValueError):
        return []
    cut = text.rfind(")")
    if cut < 0:
        return []
    return text[cut + 2:].split()


def _children_of(pid):
    kids = []
    try:
        parent = int(pid)
    except (TypeError, ValueError):
        return kids
    try:
        names = os.listdir("/proc")
    except OSError:
        return kids
    for name in names:
        if not name.isdigit():
            continue
        fields = _stat_fields(name)
        try:
            ppid = int(fields[1])
        except (IndexError, ValueError):
            continue
        if ppid == parent:
            kids.append(int(name))
    return kids


def _tree(pid):
    if not pid:
        return []
    order = [int(pid)]
    seen = set(order)
    index = 0
    while index < len(order):
        for kid in _children_of(order[index]):
            if kid not in seen and kid > 1:
                seen.add(kid)
                order.append(kid)
        index += 1
    return order


def _kill_pid(pid, sig):
    try:
        os.kill(int(pid), sig)
        return True
    except OSError:
        return False


def held_path(task_id):
    return os.path.join(VAR, "run", _safe_id(task_id) + ".held")


def _held_load(task_id):
    try:
        with open(held_path(task_id), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _held_save(task_id, pids, state, phase):
    os.makedirs(os.path.join(VAR, "run"), exist_ok=True)
    payload = {
        "pids": [int(item) for item in pids],
        "phase": phase if phase != "pause" else "",
        "message": (state or {}).get("message") or "",
        "percent": int((state or {}).get("percent") or 0),
        "db": (state or {}).get("db") or "",
    }
    path = held_path(task_id)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    os.replace(tmp, path)


def _held_clear(task_id):
    try:
        os.remove(held_path(task_id))
    except OSError:
        pass


def _append_log(task_id, msg):
    line = "%s %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        path = task_log_path(task_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        pass


def _state_of_disk(task_id):
    path = os.path.join(VAR, "state", _safe_id(task_id) + ".json")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _state_fresh(task_id, limit=180):
    data = _state_of_disk(task_id)
    if not data:
        return False, {}
    phase = data.get("phase") or ""
    if phase in ("done", "error", "cancel"):
        return False, data
    try:
        updated = float(data.get("updated") or 0)
    except (TypeError, ValueError):
        updated = 0
    if not updated or (time.time() - updated) > limit:
        return False, data
    return True, data


def _load_task(task_id):
    try:
        with open(TASKS, encoding="utf-8") as handle:
            tasks = json.load(handle)
    except Exception:
        return {}
    if not isinstance(tasks, list):
        return {}
    for task in tasks:
        if str(task.get("id") or "") != str(task_id):
            continue
        try:
            return open_task(task)
        except Exception:
            return dict(task)
    return {}


def _fd_writable(pid, name):
    try:
        text = open("/proc/%d/fdinfo/%s" % (int(pid), name), encoding="utf-8", errors="replace").read()
    except OSError:
        return False
    for line in text.splitlines():
        if not line.startswith("flags:"):
            continue
        parts = line.split()
        if len(parts) < 2:
            return False
        try:
            flags = int(parts[1], 8)
        except ValueError:
            return False
        return (flags & 3) != 0
    return False


def _open_copies(pids):
    found = []
    for pid in pids:
        folder = "/proc/%d/fd" % int(pid)
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if not str(name).isdigit():
                continue
            try:
                link = os.readlink(os.path.join(folder, name))
            except OSError:
                continue
            if not link.startswith("/volume"):
                continue
            low = link.lower()
            if not low.endswith(_COPY_SUFFIXES):
                continue
            if not _fd_writable(pid, name):
                continue
            if os.path.isfile(link) and link not in found:
                found.append(link)
    return found


def _read_task_log(task_id):
    try:
        return open(task_log_path(task_id), encoding="utf-8", errors="replace").read()
    except OSError:
        return ""


def _pause_text(task_id):
    return "На паузе"


def _legacy_cleanup(task_id, pids, copies):
    for path in copies or []:
        try:
            if os.path.isfile(path):
                os.remove(path)
                _append_log(task_id, "Удалена незаконченная копия: %s" % os.path.basename(path))
        except OSError as exc:
            _append_log(task_id, "Не удалось удалить %s: %s" % (os.path.basename(path), exc))


def _legacy_pause(task_id, pid, state):
    if not pid:
        return False, "Выгрузка ещё идёт, но её процесс сейчас не виден. Повторите через несколько секунд."
    pids = _tree(pid)
    phase = (state or {}).get("phase") or ""
    if phase == "pause":
        phase = ""
    try:
        _held_save(task_id, pids, state, phase)
    except OSError:
        pass
    stopped = 0
    for item in pids:
        if _kill_pid(item, signal.SIGSTOP):
            stopped += 1
    if not stopped:
        return False, "Не удалось поставить выгрузку на паузу."
    set_status(
        running=True,
        task_id=task_id,
        db=(state or {}).get("db") or "",
        percent=int((state or {}).get("percent") or 0),
        phase="pause",
        message=_pause_text(task_id),
    )
    _append_log(task_id, "Пауза")
    return True, ""


def _legacy_resume(task_id, pid, state):
    held = _held_load(task_id)
    pids = []
    for item in held.get("pids") or []:
        try:
            pids.append(int(item))
        except (TypeError, ValueError):
            continue
    if pid:
        for item in _tree(pid):
            if item not in pids:
                pids.append(item)
    for item in pids:
        _kill_pid(item, signal.SIGCONT)
    clear_control(task_id)
    _held_clear(task_id)
    phase = held.get("phase") or ""
    if phase == "pause":
        phase = ""
    message = held.get("message") or "Продолжение"
    set_status(
        running=True,
        task_id=task_id,
        db=held.get("db") or (state or {}).get("db") or "",
        percent=int(held.get("percent") or (state or {}).get("percent") or 0),
        phase=phase,
        message=message,
    )
    _append_log(task_id, "Продолжение")
    return True, ""


def _legacy_cancel(task_id, pid, state):
    pids = _tree(pid) if pid else []
    held = _held_load(task_id)
    for item in held.get("pids") or []:
        try:
            item = int(item)
        except (TypeError, ValueError):
            continue
        if item not in pids:
            pids.append(item)
    if not pids:
        return False, "Выгрузка ещё идёт, но её процесс сейчас не виден. Повторите через несколько секунд."
    copies = _open_copies(pids)
    for item in pids:
        _kill_pid(item, signal.SIGCONT)
    for item in reversed(pids):
        _kill_pid(item, signal.SIGTERM)
    time.sleep(0.2)
    for item in reversed(pids):
        _kill_pid(item, signal.SIGKILL)
    clear_control(task_id)
    try:
        _legacy_cleanup(task_id, pids, copies)
    except Exception as exc:
        _append_log(task_id, "Очистка после отмены: %s" % exc)
    _held_clear(task_id)
    try:
        os.remove(pid_path(task_id))
    except OSError:
        pass
    update_task_result(task_id, "cancel", "Отменено")
    set_status(
        running=False,
        task_id=task_id,
        db=(state or {}).get("db") or "",
        percent=0,
        phase="cancel",
        message="Отменено",
    )
    _append_log(task_id, "Копирование отменено")
    return True, ""


def apply_control(task_id, action):
    action = (action or "").strip().lower()
    task_id = str(task_id or "")
    if action not in ("pause", "resume", "cancel"):
        return False, "Неизвестная команда"
    if not task_id:
        return False, "Задание сейчас не выполняется."
    pid = find_worker(task_id)
    fresh, state = _state_fresh(task_id)
    held = _held_load(task_id)
    if not state:
        state = {}
    if action == "resume" and (pid or held):
        if pid and _worker_live(pid) and not held:
            request_control(task_id, "resume")
            return True, ""
        return _legacy_resume(task_id, pid, state)
    if not pid and not fresh:
        return False, "Задание сейчас не выполняется."
    if not pid:
        return False, "Выгрузка ещё идёт, но её процесс сейчас не виден. Повторите через несколько секунд."
    if _worker_live(pid) and not held:
        request_control(task_id, action)
        return True, ""
    if action == "pause":
        return _legacy_pause(task_id, pid, state)
    return _legacy_cancel(task_id, pid, state)


def signal_tree(proc, sig):
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        try:
            os.kill(proc.pid, sig)
        except OSError:
            pass


def note_pause(task_id):
    path = os.path.join(VAR, "state", _safe_id(task_id) + ".json")
    data = {}
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}
    set_status(
        running=True,
        task_id=task_id,
        db=data.get("db") or "",
        percent=int(data.get("percent") or 0),
        phase="pause",
        message=_pause_note or "На паузе",
    )


def gate(task_id, proc=None):
    global _paused_total
    if _control_off:
        return 0.0
    task_id = str(task_id or "")
    if not task_id:
        return 0.0
    if control_get(task_id) not in ("pause", "cancel"):
        return 0.0
    held = 0.0
    stopped = False
    told = False
    while True:
        action = control_get(task_id)
        if action == "cancel":
            if stopped:
                signal_tree(proc, signal.SIGCONT)
            signal_tree(proc, signal.SIGTERM)
            time.sleep(0.2)
            signal_tree(proc, signal.SIGKILL)
            raise JobStopped("Копирование отменено")
        if action != "pause":
            if stopped:
                signal_tree(proc, signal.SIGCONT)
                log("Продолжение")
            return held
        if not told:
            told = True
            log("Пауза")
            try:
                note_pause(task_id)
            except Exception:
                pass
        if proc is not None and not stopped:
            try:
                alive = proc.poll() is None
            except Exception:
                alive = False
            if alive:
                signal_tree(proc, signal.SIGSTOP)
                stopped = True
        time.sleep(0.5)
        held += 0.5
        _paused_total += 0.5


def update_task_result(task_id, status, message=""):
    if not task_id:
        return
    lock = None
    try:
        os.makedirs(VAR, exist_ok=True)
        lock = open(TASKS + ".lock", "a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(TASKS, encoding="utf-8") as handle:
                tasks = json.load(handle)
        except Exception:
            return
        if not isinstance(tasks, list):
            return
        found = False
        for task in tasks:
            if str(task.get("id")) != str(task_id):
                continue
            task["last_status"] = status
            task["last_message"] = (message or "")[:300]
            if status in ("ok", "error", "run"):
                task["last_run"] = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
            found = True
            break
        if not found:
            return
        tmp = "%s.%s.tmp" % (TASKS, os.getpid())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(tasks, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, TASKS)
    except Exception:
        return
    finally:
        if lock is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
            except Exception:
                pass
            lock.close()


def _syslib_dir():
    machine = os.uname().machine.lower()
    if machine in ("x86_64", "amd64"):
        arch = "x86_64"
    elif machine in ("aarch64", "arm64"):
        arch = "aarch64"
    else:
        return ""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "syslibs", arch)
    if os.path.isfile(os.path.join(path, "libgtk-3.so.0")) and os.path.isfile(os.path.join(path, "Xvfb")):
        return path
    return ""


_UTF8_LOCALE = None


def _utf8_locale():
    global _UTF8_LOCALE
    if _UTF8_LOCALE is not None:
        return _UTF8_LOCALE
    import locale as locale_mod
    found = ""
    try:
        current = locale_mod.setlocale(locale_mod.LC_ALL)
    except locale_mod.Error:
        current = None
    for name in ("C.UTF-8", "C.utf8", "en_US.UTF-8", "en_US.utf8", "ru_RU.UTF-8", "ru_RU.utf8"):
        try:
            locale_mod.setlocale(locale_mod.LC_ALL, name)
        except locale_mod.Error:
            continue
        found = name
        break
    if current:
        try:
            locale_mod.setlocale(locale_mod.LC_ALL, current)
        except locale_mod.Error:
            pass
    _UTF8_LOCALE = found
    return found


def _built_locale():
    root = os.path.join(VAR, "locale")
    name = "en_US.utf8"
    dest = os.path.join(root, name)
    if os.path.isdir(dest) and os.listdir(dest):
        return name, root
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        return "", ""
    try:
        proc = subprocess.run(
            ["localedef", "-c", "-f", "UTF-8", "-i", "en_US", dest],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return "", ""
    if proc.returncode == 0 and os.path.isdir(dest):
        return name, root
    return "", ""


def _ensure_utf8_locale():
    name = _utf8_locale()
    if name:
        return name, ""
    return _built_locale()


def _drop_locale_noise(text):
    kept = []
    for line in (text or "").splitlines():
        low = line.lower()
        if "cannot change locale" in low or "setlocale:" in low:
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def env_for(binary, task_id=""):
    env = os.environ.copy()
    home = VAR
    tmp = os.path.join(VAR, "tmp")
    if task_id:
        home = os.path.join(VAR, "runhome", _safe_id(task_id))
        tmp = os.path.join(home, "tmp")
    try:
        os.makedirs(tmp, exist_ok=True)
    except OSError:
        home = VAR
        tmp = VAR
    env["HOME"] = home
    env["USERPROFILE"] = home
    env["TMPDIR"] = tmp
    env["TMP"] = tmp
    env["TEMP"] = tmp
    name, locpath = _ensure_utf8_locale()
    if name:
        env["LANG"] = name
        env["LC_ALL"] = name
        if locpath:
            env["LOCPATH"] = locpath
    else:
        env.pop("LANG", None)
        env.pop("LC_ALL", None)
        env.pop("LANGUAGE", None)
    folder = os.path.dirname(binary)
    parts = []
    extra = _syslib_dir()
    if extra:
        parts.append(extra)
        fonts = os.path.join(tmp, "fonts.conf")
        try:
            with open(fonts, "w", encoding="utf-8") as handle:
                handle.write(
                    "<?xml version=\"1.0\"?>\n<fontconfig>\n"
                    "<dir>/usr/share/fonts</dir>\n<dir>/usr/local/share/fonts</dir>\n"
                    "<cachedir>%s</cachedir>\n</fontconfig>\n" % tmp
                )
            env["FONTCONFIG_FILE"] = fonts
        except OSError:
            shipped = os.path.join(extra, "fonts.conf")
            if os.path.isfile(shipped):
                env["FONTCONFIG_FILE"] = shipped
        env["GDK_BACKEND"] = "x11"
        env["NO_AT_BRIDGE"] = "1"
        stub = os.path.join(extra, "ldconfig")
        if os.path.isfile(stub):
            env["ONEC_LDCONFIG"] = stub
        shim = os.path.join(extra, "libsyno-glibc.so")
        if os.path.isfile(shim):
            prev = env.get("LD_PRELOAD") or ""
            env["LD_PRELOAD"] = shim if not prev else shim + " " + prev
    parts.append(folder)
    if env.get("LD_LIBRARY_PATH"):
        parts.append(env["LD_LIBRARY_PATH"])
    env["LD_LIBRARY_PATH"] = ":".join(parts)
    return env


def server_ref(task):
    host = (task.get("server_host") or "").strip()
    base = (task.get("ib_name") or "").strip()
    port = str(task.get("server_port") or "1541").strip()
    if host and base:
        if port and port not in ("1541", "0"):
            return "%s:%s\\%s" % (host, port, base)
        return "%s\\%s" % (host, base)
    return (task.get("server") or "").strip()


def _param_dir():
    folder = os.path.join(VAR, "tmp")
    try:
        os.makedirs(folder, exist_ok=True)
        return folder
    except OSError:
        return "/tmp"


def _param_text(value, always_quote=False):
    text = str(value)
    if always_quote or text == "" or any(ch in text for ch in ' "\t#'):
        return '"' + text.replace('"', '""') + '"'
    return text


def _write_designer_file(lines, bom=False):
    path = os.path.join(_param_dir(), "designer-%s-%s.par" % (os.getpid(), binascii.hexlify(os.urandom(8)).decode()))
    with open(path, "w", encoding="utf-8-sig" if bom else "utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _param_paths(argv):
    paths = []
    for item in argv or []:
        text = str(item).strip()
        path = ""
        if text.startswith("/@"):
            path = text[2:]
        elif text.startswith("@/"):
            path = text[1:]
        if path:
            paths.append(path)
    return paths


def _cmd_items(cmd):
    items = []
    for item in cmd:
        text = str(item).strip()
        paths = _param_paths([text])
        if not paths:
            items.append(text)
            continue
        try:
            with open(paths[0], encoding="utf-8-sig", errors="replace") as handle:
                items.extend(line.strip() for line in handle if line.strip() and not line.lstrip().startswith("#"))
        except OSError:
            items.append(text)
    return items


def _ib_password(task):
    task = open_task(task)
    password = task.get("pass") or ""
    if password == "":
        password = task.get("cluster_pass") or ""
    return password


def _quote_1c(value):
    return '"' + str(value).replace('"', '""') + '"'


def _designer_base(task, binary):
    kind = task.get("ib_kind") or "server"
    if kind == "file":
        target = "/F" + _param_text(task.get("file_path") or "")
    else:
        target = "/S" + _param_text(server_ref(task))
    return [
        binary,
        "DESIGNER",
        "/DisableStartupDialogs",
        "/DisableStartupMessages",
        "/AppAutoCheckVersion-",
        "/WA-",
        target,
    ]


def _designer_tail(extra):
    args = []
    for item in extra:
        text = str(item)
        args.append(_param_text(text) if any(ch in text for ch in " \t") else text)
    return args


def _login_rejected(text):
    low = (text or "").lower()
    return (
        "not authenticated" in low
        or "не аутентифицирован" in low
        or "идентификац" in low
        or "неверное имя" in low
        or "user name or password" in low
        or "authentication failed" in low
        or "не подошли" in low
    )


def _dump_output(extra):
    for index, item in enumerate(extra):
        if str(item) in ("/DumpDBCfg", "/DumpIB", "/DumpCfg") and index + 1 < len(extra):
            return extra[index + 1]
    return ""


def _batch_lines(task, extra, quote):
    lines = []
    kind = task.get("ib_kind") or "server"
    if kind == "file":
        lines.append("/F" + _param_text(task.get("file_path") or "", True))
    else:
        lines.append("/S" + _param_text(server_ref(task), True))
    user = (task.get("user") or "").strip()
    password = _ib_password(task)
    if user:
        lines.append("/N" + (_quote_1c(user) if quote else user))
    if password != "":
        lines.append("/P" + (_quote_1c(password) if quote else password))
    lines.extend(["/DisableStartupDialogs", "/DisableStartupMessages", "/AppAutoCheckVersion-", "/WA-"])
    glued = {"/DumpIB", "/RestoreIB", "/DumpDBCfg", "/DumpCfg", "/LoadCfg", "/Out"}
    items = [str(item) for item in extra]
    index = 0
    while index < len(items):
        item = items[index]
        if item in glued and index + 1 < len(items):
            lines.append(item + _param_text(items[index + 1], True))
            index += 2
            continue
        lines.append(item)
        index += 1
    return lines


def iter_designer_cmds(task, binary, extra):
    quoted = _batch_lines(task, extra, True)
    plain = _batch_lines(task, extra, False)
    # Documented form: /@file, one parameter per line, password quoted so # is not a comment.
    yield [binary, "DESIGNER", "/@" + _write_designer_file(quoted, True)]
    yield [binary, "/@" + _write_designer_file(["DESIGNER"] + quoted, True)]
    yield [binary, "DESIGNER", "/@" + _write_designer_file(plain, True)]
    yield [binary, "DESIGNER", "@" + _write_designer_file(quoted, False)]


def _retryable_designer(code, text):
    if code in (125,):
        if "не открыл сеанс" in (text or ""):
            return False
        return True
    if _login_rejected(text):
        return True
    low = (text or "").lower()
    if "parsing" in low or "разбора параметра" in low or "неизвестный параметр" in low or "unknown parameter" in low:
        return True
    return not (text or "").strip() and code != 0


def _brief_1c(text):
    raw = _drop_locale_noise(text or "")
    raw = re.sub(r"(/P)\S*", r"\1***", raw)
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    return (lines[-1] if lines else "нет ответа")[:180]


def open_designer(task, binary, extra, out_path, timeout, on_tick=None, task_id=""):
    last_code, last_text = 1, ""
    dump = _dump_output(extra)
    for index, cmd in enumerate(iter_designer_cmds(task, binary, extra)):
        if index:
            for path in (out_path, dump):
                if path and os.path.isfile(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            log("Повторный вход в конфигуратор")
        code, text = run_designer(cmd, binary, out_path, timeout, on_tick, task_id, dump)
        last_code, last_text = code, text
        ready = (not dump) or (os.path.isfile(dump) and os.path.getsize(dump) >= 64)
        if code == 0 and ready:
            return code, text
        if _retryable_designer(code, text):
            log("Конфигуратор не вошёл: %s" % _brief_1c(text))
            continue
        return code, text
    return last_code, last_text


def designer_cmd(task, binary, extra):
    return next(iter_designer_cmds(task, binary, extra))


def run_designer(cmd, binary, out_path, timeout, on_tick=None, task_id="", progress_path=""):
    started = time.time()
    try:
        host = _server_from_cmd(cmd)
        ip = _ipv4_of(host)
        code, text = _designer_once(cmd, binary, out_path, timeout, on_tick, task_id, None, ip, progress_path)
        if code == 0 or time.time() - started > 120:
            return code, text
        names = _unresolved(text, host)
        if not ip or not names:
            return code, text
        log("Имя %s без записи в DNS, платформа идёт на адрес %s" % (names[0], ip))
        return _designer_once(cmd, binary, out_path, timeout, on_tick, task_id, {name: ip for name in names}, ip, progress_path)
    finally:
        for path in _param_paths(cmd):
            try:
                os.remove(path)
            except OSError:
                pass


def _xvfb_log_tail(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            data = handle.read().strip()
    except OSError:
        return ""
    return data[-500:]


def _start_xvfb(env):
    if env.get("DISPLAY"):
        return env, None
    folder = _syslib_dir()
    xvfb = os.path.join(folder, "Xvfb") if folder else ""
    if not xvfb or not os.access(xvfb, os.X_OK):
        return env, None
    number = None
    for candidate in range(80, 130):
        probe = socket.socket()
        try:
            probe.bind(("127.0.0.1", 6000 + candidate))
        except OSError:
            continue
        else:
            number = candidate
            break
        finally:
            probe.close()
    if number is None:
        failed = dict(env)
        failed["ONEC_XVFB_ERROR"] = "нет свободного номера экрана"
        return failed, None
    display = ":%d" % number
    log_path = os.path.join(env.get("TMPDIR") or "/tmp", "xvfb-%s.log" % number)
    try:
        log_handle = open(log_path, "wb")
    except OSError:
        log_handle = subprocess.DEVNULL
        log_path = ""
    xvfb_env = dict(env)
    shim = os.path.join(folder, "libsyno-bind.so")
    if os.path.isfile(shim):
        prev = xvfb_env.get("LD_PRELOAD") or ""
        xvfb_env["LD_PRELOAD"] = shim if not prev else shim + " " + prev
    xkb_base = os.path.join(folder, "xkb")
    argv = [xvfb, display, "-screen", "0", "1024x768x24", "-listen", "tcp", "-nolisten", "unix", "-ac", "-nolock"]
    if os.path.isfile(os.path.join(folder, "xkbcomp")) and os.path.isdir(xkb_base):
        xvfb_env["ONEC_XKB_BIN"] = folder
        xvfb_env["ONEC_XKB_BASE"] = xkb_base
        argv[2:2] = ["-xkbdir", xkb_base]
    proc = subprocess.Popen(argv, env=xvfb_env, stdout=log_handle, stderr=subprocess.STDOUT)
    ready = False
    port = 6000 + number
    deadline = time.time() + 8
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        check = socket.socket()
        check.settimeout(0.2)
        try:
            check.connect(("127.0.0.1", port))
            ready = True
            break
        except OSError:
            time.sleep(0.1)
        finally:
            check.close()
    if not ready:
        if proc.poll() is None:
            proc.terminate()
        if log_handle not in (None, subprocess.DEVNULL):
            log_handle.close()
        failed = dict(env)
        failed["ONEC_XVFB_ERROR"] = _xvfb_log_tail(log_path) if log_path else ""
        return failed, None
    ready_env = dict(env)
    ready_env["DISPLAY"] = "127.0.0.1:%d" % number
    return ready_env, (proc, log_handle)


def _stop_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass


def _mem_mb():
    total = avail = 0
    try:
        handle = open("/proc/meminfo", encoding="utf-8", errors="replace")
    except OSError:
        return 0, 0
    try:
        for line in handle:
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                kb = int(parts[1])
            except ValueError:
                continue
            if parts[0] == "MemTotal:":
                total = kb // 1024
            elif parts[0] == "MemAvailable:":
                avail = kb // 1024
    finally:
        handle.close()
    return total, avail


def _low_memory_note():
    total, avail = _mem_mb()
    if not total or avail >= 1536:
        return ""
    return (
        " На NAS свободно %d МБ из %d МБ. Конфигуратор работает на NAS и для чтения базы нужно около 2 ГБ свободных, лучше 4 ГБ."
        % (avail, total)
    )


def _proc_tree(pid):
    try:
        root = int(pid)
    except (TypeError, ValueError):
        return []
    found = {root}
    for _round in range(6):
        grew = False
        try:
            names = os.listdir("/proc")
        except OSError:
            break
        for name in names:
            if not name.isdigit():
                continue
            item = int(name)
            if item in found:
                continue
            try:
                raw = open("/proc/%s/stat" % name, "rb").read()
            except OSError:
                continue
            cut = raw.rfind(b")")
            if cut < 0:
                continue
            fields = raw[cut + 2:].split()
            if len(fields) < 2:
                continue
            try:
                ppid = int(fields[1])
            except ValueError:
                continue
            if ppid in found:
                found.add(item)
                grew = True
        if not grew:
            break
    return list(found)


def _socket_inodes(pid):
    inodes = set()
    folder = "/proc/%s/fd" % pid
    try:
        names = os.listdir(folder)
    except OSError:
        return inodes
    for name in names:
        try:
            target = os.readlink("%s/%s" % (folder, name))
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            inodes.add(target[8:-1])
    return inodes


def _tcp_rows(text):
    rows = []
    for line in (text or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) < 10 or ":" not in parts[2]:
            continue
        rows.append((parts[3], parts[2].split(":", 1)[0], parts[9]))
    return rows


def _v4_of_hex(ip_hex):
    if len(ip_hex) != 8:
        return ""
    try:
        raw = binascii.unhexlify(ip_hex)
    except (binascii.Error, ValueError):
        return ""
    return "%d.%d.%d.%d" % (raw[3], raw[2], raw[1], raw[0])


def _remote_is_peer(ip_hex, peer, v6=False):
    if not v6:
        if ip_hex in ("00000000", "0100007F"):
            return False
        if not peer:
            return True
        return _v4_of_hex(ip_hex) == peer
    low = (ip_hex or "").lower()
    if low in (
        "00000000000000000000000000000000",
        "00000000000000000000000001000000",
        "0000000000000000ffff00000100007f",
    ):
        return False
    mapped = _v4_of_hex(low[-8:]) if len(low) == 32 else ""
    if mapped in ("", "0.0.0.0", "127.0.0.1"):
        return not peer
    if not peer:
        return True
    return mapped == peer


def _talking(pid, peer=""):
    """Сокеты этого процесса и его детей, не вся таблица соединений NAS.

    /proc/<pid>/net/tcp — сетевое пространство целиком. Браузер DSM и шары
    тоже в состоянии ESTABLISHED, поэтому прежняя проверка не останавливала
    зависший конфигуратор сутками.
    """
    inodes = set()
    for item in _proc_tree(pid):
        inodes.update(_socket_inodes(item))
    if not inodes:
        return False
    peer = (peer or "").strip()
    for name, v6 in (("tcp", False), ("tcp6", True)):
        try:
            raw = open("/proc/net/%s" % name, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for state, ip_hex, inode in _tcp_rows(raw):
            if state != "01" or inode not in inodes:
                continue
            if _remote_is_peer(ip_hex, peer, v6):
                return True
    return False


# Большая база читается на сервере много часов, файл .dt появляется только в конце,
# и всё это время в кластере виден сеанс «Конфигуратор». Нет сеанса и файл не растёт —
# это не чтение базы. Ждать семь суток в таком состоянии нельзя: на NAS почти всегда
# есть чужие TCP-соединения, и по ним нельзя решать, что платформа работает.
_DESIGNER_LIMIT = 7 * 24 * 3600
_QUIET_LIMIT = 180


def _designer_once(cmd, binary, out_path, timeout, on_tick, task_id, host_map, fallback="", progress_path=""):
    try:
        os.remove(out_path)
    except OSError:
        pass
    err_path = out_path + ".err"
    err_handle = open(err_path, "wb")
    argv, env = _launch(cmd, env_for(binary, task_id), host_map, fallback)
    env, screen = _start_xvfb(env)
    if not env.get("DISPLAY"):
        reason = (env.get("ONEC_XVFB_ERROR") or "").strip()
        return 1, "Платформа 1С не открыла экран на NAS." + ((" " + reason) if reason else "")
    hosts = _hosts_arg(argv)
    try:
        proc = subprocess.Popen(
            argv, cwd=os.path.dirname(binary), env=env,
            stdout=err_handle, stderr=subprocess.STDOUT, start_new_session=True)
        started = time.time()
        quiet = 0
        seen_out = 0
        seen_prog = 0
        _designer_link["on"] = False
        while True:
            held = gate(task_id, proc)
            if held:
                quiet = 0
                started += held
            code = proc.poll()
            if on_tick:
                on_tick(tail_text(out_path))
            if code is not None:
                err_handle.flush()
                return code, combined_text(out_path, err_path)
            out_size = os.path.getsize(out_path) if os.path.isfile(out_path) else 0
            prog_size = os.path.getsize(progress_path) if progress_path and os.path.isfile(progress_path) else 0
            growing = out_size > seen_out or prog_size > seen_prog
            if out_size > seen_out:
                seen_out = out_size
                started = time.time()
            if prog_size > seen_prog:
                seen_prog = prog_size
                started = time.time()
            linked = _talking(proc.pid, fallback)
            _designer_link["on"] = bool(linked)
            # Файловая база читается локально и сокета к серверу не имеет.
            # Для серверной молчание — это отсутствие сокета именно к серверу 1С.
            if growing or linked or not fallback:
                quiet = 0
            else:
                quiet += 2
            if fallback and quiet >= _QUIET_LIMIT:
                log("Конфигуратор не открыл сеанс на сервере 1С, файл копии не растёт. Останавливаю.")
                _stop_group(proc)
                err_handle.flush()
                return 125, "Конфигуратор не открыл сеанс на сервере 1С, файл копии не создан." + _low_memory_note()
            if time.time() - started > timeout:
                log("Платформа 1С работает дольше %d ч, а файл копии не растёт. Останавливаю." % max(1, int(timeout // 3600)))
                _stop_group(proc)
                err_handle.flush()
                return 124, combined_text(out_path, err_path) or "Превышено время ожидания платформы 1С"
            time.sleep(2)
    finally:
        err_handle.close()
        if screen:
            proc, log_handle = screen
            if proc.poll() is None:
                proc.terminate()
            if log_handle not in (None, subprocess.DEVNULL):
                log_handle.close()
        if hosts:
            try:
                os.remove(hosts)
            except OSError:
                pass


def combined_text(out_path, err_path):
    parts = [tail_text(out_path), tail_text(err_path)]
    return "\n".join(part for part in parts if part).strip()


def tail_text(path, limit=4000):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            data = handle.read()
    except OSError:
        return ""
    return data[-limit:]


def human_1c(text, code):
    raw = _drop_locale_noise(text)
    low = raw.lower()
    lib = re.search(r"(lib[\w.+-]+\.so(?:\.[\d]+)*)", raw)
    if "cannot open display" in low or "не удалось открыть дисплей" in low or "unable to initialize gtk" in low or "is display set properly" in low or "virtual core keyboard" in low:
        return "Платформа 1С не открыла экран на NAS. Повторите запуск."
    if "/sbin/ldconfig" in low or "ldconfig:" in low:
        return "Платформа 1С не обновила список библиотек на NAS. Повторите запуск."
    if "loading shared libraries" in low or "cannot open shared object" in low or "error while loading" in low:
        name = lib.group(1) if lib else "системной библиотеки"
        return "Платформа 1С не запустилась: на NAS нет библиотеки %s." % name
    if "занят" in low or "уже открыт" in low or "exclusive" in low or ("конфигуратор" in low and "запущен" in low):
        return "База уже открыта другим заданием или конфигуратором. Дождитесь его окончания."
    if "not authenticated" in low or "не аутентифицирован" in low or "идентификац" in low or "неверное имя или пароль" in low or "authentication failed" in low or "user name or password" in low:
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        tail = lines[-1][:240] if lines else ""
        msg = "Пользователь или пароль базы не подошли. Нужен пользователь информационной базы, не администратор кластера."
        if tail and tail not in msg:
            return "%s %s" % (msg, tail)
        return msg
    if "информационная база не обнаружена" in low or "infobase not found" in low:
        return "База с таким именем на сервере не найдена."
    if "сервер недоступ" in low or "connection refused" in low or "could not connect" in low or "не удалось соединиться" in low:
        return "Сервер 1С не отвечает. Проверьте адрес и порт информационной базы (обычно 1541)."
    if "name or service not known" in low or "unknown host" in low or "no address associated" in low or "хост неизвест" in low or "не удалось разрешить" in low:
        names = _unresolved(raw, "")
        if names:
            return "Сервер 1С представляется именем %s, а такой записи в DNS нет." % names[0]
        return "Не удалось разрешить имя сервера 1С. Укажите его IP-адрес."
    if code == 125:
        specific = (raw or "").strip()
        if "не открыл сеанс" in specific:
            lines = [line.strip() for line in specific.splitlines() if line.strip()]
            return lines[-1][:400]
        return "Конфигуратор не начал выгрузку базы. Повторите запуск."
    if code == 124:
        return "Платформа 1С работала дольше семи суток без готового файла и была остановлена. Запустите задание ещё раз."
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if lines:
        return lines[-1][:400]
    return "Платформа 1С завершилась с кодом %s и не записала причину." % code


def prefix_of(task):
    raw = task.get("file_prefix") or ("ib_" + re.sub(r"[^A-Za-z0-9_-]", "", str(task.get("id") or ""))[:24])
    return raw or "ib"


def rotate(task, folder):
    if task.get("rot_on") is False or not os.path.isdir(folder):
        return
    prefix = prefix_of(task) + "_"
    files = []
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if name.startswith(prefix) and _is_copy(name) and os.path.isfile(path):
            files.append(path)
    files.sort(key=lambda item: os.path.getmtime(item), reverse=True)
    mode = task.get("rot_mode")
    if mode == "smart":
        chosen = smart_keep(files)
        n = int(task.get("keep") or 256)
        if n > 0:
            chosen = sorted(chosen, key=lambda item: os.path.getmtime(item), reverse=True)[:n]
        keep = set(chosen)
    else:
        n = int(task.get("keep") or 30)
        if n <= 0:
            return
        keep = set(files[:n])
    for path in files:
        if path not in keep:
            os.remove(path)
            log("Удалена старая копия: %s" % os.path.basename(path))


def smart_keep(files):
    now = datetime.datetime.now()
    chosen = []
    seen_day = set()
    seen_week = set()
    for path in files:
        moment = datetime.datetime.fromtimestamp(os.path.getmtime(path))
        age = now - moment
        if age.total_seconds() <= 86400:
            chosen.append(path)
            continue
        if age.days <= 31:
            key = moment.strftime("%Y-%m-%d")
            if key not in seen_day:
                seen_day.add(key)
                chosen.append(path)
            continue
        year, week, _ = moment.isocalendar()
        key = (year, week)
        if key not in seen_week:
            seen_week.add(key)
            chosen.append(path)
    return chosen


def require_platform(task):
    row = plats.get(task.get("platform_id"))
    if not row or not os.path.isfile(row.get("bin") or ""):
        raise RuntimeError("Платформа 1С не найдена. Откройте «Платформы» и загрузите полный дистрибутив Linux.")
    if not row.get("compatible"):
        raise RuntimeError("Выбранная платформа собрана для другого процессора и на этом NAS не запускается.")
    return row["bin"]


def rac_binary(v8):
    path = os.path.join(os.path.dirname(v8), "rac")
    if os.path.isfile(path) and os.path.getsize(path) > 1000:
        return path
    return ""


def parse_rac(text):
    blocks = []
    current = {}
    for line in (text or "").splitlines():
        if not line.strip():
            if current:
                blocks.append(current)
                current = {}
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        current[key.strip().lower()] = val.strip().strip('"')
    if current:
        blocks.append(current)
    return blocks


_HOST_RE = re.compile(
    r"(?:tcp://|(?:сервер(?:а|у|ом|е)?|хост(?:а|у|ом|е)?|host)\s+['\"]?)"
    r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,62})(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}))*)",
    re.IGNORECASE,
)
_NS_HOSTS = r"""
import ctypes, os, sys
libc = ctypes.CDLL("libc.so.6", use_errno=True)
CLONE_NEWUSER = 0x10000000
CLONE_NEWNS = 0x00020000
MS_BIND = 4096
MS_REC = 16384
MS_PRIVATE = 1 << 18
libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p]
libc.mount.restype = ctypes.c_int
hosts = sys.argv[1]
cmd = sys.argv[2:]
uid, gid = os.geteuid(), os.getegid()
if libc.unshare(CLONE_NEWUSER) != 0:
    os._exit(40)
try:
    open("/proc/self/setgroups", "w").write("deny")
    open("/proc/self/uid_map", "w").write("0 %d 1\n" % uid)
    open("/proc/self/gid_map", "w").write("0 %d 1\n" % gid)
except OSError:
    os._exit(41)
if libc.unshare(CLONE_NEWNS) != 0:
    os._exit(43)
if libc.mount(None, b"/", None, MS_REC | MS_PRIVATE, None) != 0:
    os._exit(44)
if libc.mount(hosts.encode(), b"/etc/hosts", None, MS_BIND, None) != 0:
    os._exit(45)
os.execvpe(cmd[0], cmd, os.environ)
"""


def _is_ipv4(text):
    parts = (text or "").split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not part.isdigit():
            return False
        number = int(part)
        if number > 255 or str(number) != part:
            return False
    return True


def _safe_name(name):
    return bool(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,62})(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}))*", name or ""))


def _ipv4_of(host):
    host = (host or "").strip()
    if _is_ipv4(host):
        return host
    if not host:
        return ""
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET)
    except OSError:
        return ""
    if not infos:
        return ""
    return infos[0][4][0]


def _resolves(name):
    if not name or _is_ipv4(name):
        return True
    try:
        socket.getaddrinfo(name, None)
    except OSError:
        return False
    return True


def _names_in(text):
    found = []
    for match in _HOST_RE.finditer(text or ""):
        name = match.group(1).strip(".")
        if not _safe_name(name) or _is_ipv4(name) or name.lower() in ("tcp", "localhost", "host", "server"):
            continue
        if name not in found:
            found.append(name)
    for block in parse_rac(text):
        name = (block.get("host") or "").strip().strip('"')
        if _safe_name(name) and not _is_ipv4(name) and name not in found and name.lower() not in ("localhost", "host"):
            found.append(name)
    return found


def _unresolved(text, skip=""):
    out = []
    skip = (skip or "").strip().lower()
    for name in _names_in(text):
        if skip and name.lower() == skip:
            continue
        if _resolves(name):
            continue
        out.append(name)
    return out


def _dns_text(text):
    low = (text or "").lower()
    return (
        "name or service not known" in low
        or "no address associated" in low
        or "temporary failure in name resolution" in low
        or "unknown host" in low
        or "хост неизвест" in low
        or "не удалось разрешить" in low
        or "name resolution" in low
    )


def _hosts_so():
    machine = os.uname().machine.lower()
    if machine not in ("x86_64", "amd64"):
        return ""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hosts-x86_64.so")
    if os.path.isfile(path) and os.path.getsize(path) > 1000:
        return path
    return ""


def _write_hosts(host_map):
    try:
        base = open("/etc/hosts", encoding="utf-8", errors="replace").read()
    except OSError:
        base = "127.0.0.1 localhost\n"
    lines = [base.rstrip(), ""]
    for name, ip in host_map.items():
        if _safe_name(name) and _is_ipv4(ip):
            lines.append("%s %s" % (ip, name))
    folder = os.path.join(VAR, "tmp")
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        folder = "/tmp"
    path = os.path.join(folder, "hosts-%s-%s" % (os.getpid(), int(time.time() * 1000)))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return path


def _launch(cmd, env, host_map=None, fallback="", fallback_any=False):
    clean = {}
    for name, ip in (host_map or {}).items():
        if _safe_name(name) and _is_ipv4(ip):
            clean[name] = ip
    fallback = fallback if _is_ipv4(fallback) else ""
    if not clean and not fallback:
        return list(cmd), env
    so = _hosts_so()
    if so and (clean or fallback):
        env = dict(env)
        if clean:
            env["ONEC_HOST_MAP"] = ",".join("%s=%s" % item for item in clean.items())
        if fallback:
            env["ONEC_HOST_FALLBACK"] = fallback
            if fallback_any:
                env["ONEC_HOST_FALLBACK_ANY"] = "1"
        prev = env.get("LD_PRELOAD") or ""
        env["LD_PRELOAD"] = so if not prev else so + " " + prev
        return list(cmd), env
    if clean:
        return [sys.executable, "-c", _NS_HOSTS, _write_hosts(clean)] + list(cmd), env
    return list(cmd), env


def _server_from_cmd(cmd):
    pending = False
    for item in _cmd_items(cmd):
        text = str(item).strip()
        if pending:
            return text.strip('"').split("\\")[0].split(":")[0]
        if text == "/S":
            pending = True
            continue
        if text.startswith("/S"):
            return text[2:].strip().strip('"').split("\\")[0].split(":")[0]
    return ""


def _hosts_arg(argv):
    if len(argv) > 3 and argv[1] == "-c" and os.path.basename(argv[3]).startswith("hosts-"):
        return argv[3]
    return ""


def run_rac(rac, args, env, host_map=None, fallback=""):
    argv, run_env = _launch([rac] + list(args), env, host_map, fallback, True)
    hosts = _hosts_arg(argv)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, env=run_env)
    except subprocess.TimeoutExpired:
        return 124, "Сервер 1С не ответил."
    except OSError as exc:
        return 1, str(exc)
    finally:
        if hosts:
            try:
                os.remove(hosts)
            except OSError:
                pass
    if proc.returncode in (40, 41, 43, 44, 45) and not ((proc.stdout or "") + (proc.stderr or "")).strip():
        try:
            proc = subprocess.run([rac] + list(args), capture_output=True, text=True, timeout=30, env=env)
        except subprocess.TimeoutExpired:
            return 124, "Сервер 1С не ответил."
        except OSError as exc:
            return 1, str(exc)
    return proc.returncode, ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()


def _bases_from(text):
    bases = []
    seen = set()
    for block in parse_rac(text):
        name = block.get("name") or block.get("infobase-name") or ""
        if not name:
            continue
        if "infobase" not in block and not any(key in block for key in ("descr", "description", "dbms", "db-name")):
            continue
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        bases.append({
            "name": name,
            "descr": block.get("descr") or block.get("description") or "",
            "path": "",
            "id": block.get("infobase") or "",
        })
    return bases


def _rac_help(text):
    low = (text or "").lower()
    return (
        "использование:" in low
        or "usage:" in low
        or "дополнительные команды" in low
        or "\ncommands:" in low
        or low.strip().startswith("commands:")
        or _option_rejected(text)
    )


def _rac_tail(text):
    clean = re.sub(r"(--(?:cluster|agent|infobase)-pwd=)\S*", r"\1***", text or "")
    lines = [line.strip() for line in clean.splitlines() if line.strip()]
    if not lines:
        return ""
    line = lines[-1]
    if len(line) > 220:
        line = line[:220] + "…"
    return line


def _option_rejected(text):
    low = (text or "").lower()
    return "parsing option" in low or "разбора параметра" in low


def _auth_failed(text):
    low = (text or "").lower()
    return (
        "not authenticated" in low
        or "не аутентифицирован" in low
        or "authentication failed" in low
        or "ошибка аутентификации" in low
    )


def _cluster_error(text, host):
    low = (text or "").lower()
    names = _unresolved(text, host)
    tail = _rac_tail(text)
    if names:
        msg = (
            "Сервер 1С представляется именем %s, а такой записи в DNS нет. "
            "Проверьте адрес %s и порт агента кластера (обычно 1540)."
        ) % (names[0], host)
    elif "refused" in low or "недоступ" in low or "отверг" in low or not text:
        msg = "Сервер 1С не отвечает. Проверьте адрес и порт агента кластера (обычно 1540)."
    elif _auth_failed(text):
        msg = "Администратор кластера не принят. Укажите его логин и пароль или оставьте поля пустыми, если администратор не задан."
    elif _option_rejected(text):
        msg = "Утилита rac не приняла параметр администратора кластера."
    else:
        msg = "Не удалось получить список баз. Проверьте адрес сервера."
    if tail and tail not in msg:
        msg = "%s %s" % (msg, tail)
    return msg


def _port_open(ip, port):
    if not _is_ipv4(ip):
        return True
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(4)
    try:
        sock.connect((ip, int(port)))
        return True
    except (OSError, ValueError):
        return False
    finally:
        sock.close()


def _note_cluster_hosts(clusters, host, ip, host_map):
    if not ip:
        return
    for block in clusters:
        name = (block.get("host") or "").strip().strip('"')
        if not _safe_name(name) or _is_ipv4(name):
            continue
        if name.lower() == (host or "").lower() or _resolves(name):
            continue
        host_map[name] = ip


def list_server_bases(task, binary):
    rac = rac_binary(binary)
    if not rac:
        raise RuntimeError("В этой платформе нет утилиты rac. Загрузите полный дистрибутив Linux (setup-full), а не тонкий клиент.")
    host = (task.get("server_host") or "").strip()
    if not host and task.get("server"):
        host = str(task.get("server")).split("\\")[0].split(":")[0]
    if not host:
        raise RuntimeError("Укажите адрес сервера 1С.")
    ip = _ipv4_of(host)
    agent = str(task.get("cluster_port") or "1540").strip() or "1540"
    ports = []
    for port in (agent, "1540", "1545"):
        if port and port not in ports:
            ports.append(port)
    auth = []
    user = (task.get("cluster_user") or "").strip()
    if user:
        auth = ["--cluster-user=%s" % user, "--cluster-pwd=%s" % (task.get("cluster_pass") or "")]
        agent_auth = ["--agent-user=%s" % user, "--agent-pwd=%s" % (task.get("cluster_pass") or "")]
    else:
        agent_auth = []
    env = env_for(binary, task.get("id") or "list")
    if ip:
        open_ports = [port for port in ports if _port_open(ip, port)]
        if not open_ports:
            raise RuntimeError(
                "Нет связи с %s. Проверьте адрес и порт агента кластера (обычно 1540): с NAS порт не открывается."
                % host
            )
        ports = open_ports
    host_map = {}
    found = []
    seen = set()
    last = ""
    for port in ports:
        addr = "%s:%s" % (host, port)
        _code, text = run_rac(rac, ["cluster", "list", addr], env, host_map, ip)
        if not [block for block in parse_rac(text) if block.get("cluster")] and agent_auth and _auth_failed(text):
            _code, text = run_rac(rac, ["cluster", "list"] + agent_auth + [addr], env, host_map, ip)
        last = text
        clusters = [block for block in parse_rac(text) if block.get("cluster")]
        fresh = _unresolved(text, host)
        if not clusters and fresh and ip:
            for name in fresh:
                host_map[name] = ip
            _code, text = run_rac(rac, ["cluster", "list", addr], env, host_map, ip)
            if not [block for block in parse_rac(text) if block.get("cluster")] and agent_auth and _auth_failed(text):
                _code, text = run_rac(rac, ["cluster", "list"] + agent_auth + [addr], env, host_map, ip)
            last = text
            clusters = [block for block in parse_rac(text) if block.get("cluster")]
        _note_cluster_hosts(clusters, host, ip, host_map)
        for block in clusters:
            uid = block.get("cluster")
            if uid and (port, uid) not in seen:
                seen.add((port, uid))
                found.append((port, uid))
    if not found:
        raise RuntimeError(_cluster_error(last, host))
    bases = []
    known = set()
    last_err = ""
    for port, cluster in found:
        addr = "%s:%s" % (host, port)
        opt = ["--cluster=%s" % cluster] + auth
        forms = [
            ["infobase", "summary", "list"] + opt + [addr],
            [addr, "infobase", "summary", "list"] + opt,
            ["infobase"] + opt + ["summary", "list", addr],
            ["infobase", "summary"] + opt + [addr],
            ["infobase"] + opt + ["summary", addr],
        ]
        for args in forms:
            _code, text = run_rac(rac, args, env, host_map, ip)
            if not _bases_from(text) and ip:
                fresh = _unresolved(text, host)
                if fresh:
                    for name in fresh:
                        host_map[name] = ip
                    _code, text = run_rac(rac, args, env, host_map, ip)
            got = _bases_from(text)
            if got:
                for item in got:
                    if item["name"].lower() not in known:
                        known.add(item["name"].lower())
                        item["cluster"] = cluster
                        item["port"] = port
                        bases.append(item)
                break
            if _auth_failed(text):
                raise RuntimeError(_cluster_error(text, host))
            if text.strip() and not _rac_help(text):
                last_err = text
        if bases:
            break
    if not bases:
        if last_err or _dns_text(last):
            names = _unresolved(last_err or last, host)
            if names or _dns_text(last_err or last):
                shown = names[0] if names else (next(iter(host_map), "") or "сервера")
                raise RuntimeError(
                    "Сервер 1С представляется именем %s, а такой записи в DNS нет. Адрес %s подставлен, но список баз не получен."
                    % (shown, host)
                )
            raise RuntimeError(_cluster_error(last_err, host))
        raise RuntimeError("Сервер ответил, но информационных баз в кластере нет.")
    bases.sort(key=lambda item: item["name"].lower())
    return bases


def release_sessions(task, binary):
    if (task.get("ib_kind") or "server") == "file":
        return
    name = (task.get("ib_name") or "").strip().lower()
    if not name:
        return
    try:
        rows = list_server_bases(task, binary)
    except Exception as exc:
        log("Сеансы не проверены: %s" % exc)
        return
    match = None
    for item in rows:
        if item["name"].lower() == name:
            match = item
            break
    if not match or not match.get("id") or not match.get("cluster"):
        return
    rac = rac_binary(binary)
    if not rac:
        return
    host = (task.get("server_host") or "").strip()
    if not host and task.get("server"):
        host = str(task.get("server")).split("\\")[0].split(":")[0]
    ip = _ipv4_of(host)
    addr = "%s:%s" % (host, match.get("port") or task.get("cluster_port") or "1540")
    user = (task.get("cluster_user") or "").strip()
    args = ["session", "list", "--cluster=%s" % match["cluster"], "--infobase=%s" % match["id"]]
    if user:
        args.append("--cluster-user=%s" % user)
        args.append("--cluster-pwd=%s" % (task.get("cluster_pass") or ""))
    args.append(addr)
    env = env_for(binary, task.get("id") or "dump")
    _code, text = run_rac(rac, args, env, None, ip)
    sessions = []
    for block in parse_rac(text):
        sid = block.get("session")
        if sid and sid not in sessions:
            sessions.append(sid)
    for sid in sessions:
        term = ["session", "terminate", "--cluster=%s" % match["cluster"], "--session=%s" % sid]
        if user:
            term.append("--cluster-user=%s" % user)
            term.append("--cluster-pwd=%s" % (task.get("cluster_pass") or ""))
        term.append(addr)
        run_rac(rac, term, env, None, ip)
    if sessions:
        log("Закрыто сеансов базы: %s" % len(sessions))


def prove_server_user(task, binary):
    name = (task.get("ib_name") or "").strip()
    if not name:
        raise RuntimeError("Выберите базу из списка.")
    rows = list_server_bases(task, binary)
    match = None
    for item in rows:
        if item["name"].lower() == name.lower():
            match = item
            break
    if not match:
        raise RuntimeError("База «%s» не найдена в кластере." % name)
    if not match.get("id") or not match.get("cluster"):
        raise RuntimeError("Сервер не сообщил идентификатор базы «%s»." % name)
    rac = rac_binary(binary)
    host = (task.get("server_host") or "").strip()
    if not host and task.get("server"):
        host = str(task.get("server")).split("\\")[0].split(":")[0]
    ip = _ipv4_of(host)
    user = (task.get("user") or "").strip()
    password = _ib_password(task)
    addr = "%s:%s" % (host, match.get("port") or task.get("cluster_port") or "1540")
    args = ["infobase", "info", "--cluster=%s" % match["cluster"], "--infobase=%s" % match["id"]]
    cluster_user = (task.get("cluster_user") or "").strip()
    if cluster_user:
        args.append("--cluster-user=%s" % cluster_user)
        args.append("--cluster-pwd=%s" % (task.get("cluster_pass") or ""))
    if user:
        args.append("--infobase-user=%s" % user)
        args.append("--infobase-pwd=%s" % password)
    args.append(addr)
    env = env_for(binary, task.get("id") or "test")
    _code, text = run_rac(rac, args, env, None, ip)
    if _auth_failed(text) or _login_rejected(text):
        raise RuntimeError("Пользователь или пароль базы не подошли. Нужен пользователь информационной базы, не администратор кластера.")
    blocks = [block for block in parse_rac(text) if block.get("infobase") or block.get("name")]
    if not blocks:
        raise RuntimeError(_rac_tail(text) or "Не удалось войти в базу.")
    return True


def scan_file_bases(root):
    skip = {"@eadir", "#recycle", "@tmp", "lost+found", "#snapshot"}
    if not root or root in ("/", ""):
        roots = [path for path in sorted(glob.glob("/volume*")) if os.path.isdir(path) and not os.path.islink(path)]
    else:
        roots = [os.path.realpath(root)]
    found = []
    for base in roots:
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [name for name in dirnames if name.lower() not in skip and not name.startswith(".")]
            rel = os.path.relpath(dirpath, base)
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            if depth > 6:
                dirnames[:] = []
                continue
            if "1Cv8.1CD" in filenames:
                found.append({
                    "name": os.path.basename(dirpath) or dirpath,
                    "descr": dirpath,
                    "path": dirpath,
                })
                dirnames[:] = []
                if len(found) >= 300:
                    break
        if len(found) >= 300:
            break
    found.sort(key=lambda item: item["name"].lower())
    return found


def list_bases(task):
    binary = require_platform(task)
    if (task.get("ib_kind") or "server") == "file":
        rows = scan_file_bases(task.get("file_root") or "")
        if not rows:
            raise RuntimeError("На томах NAS нет файловых баз. Нужна папка с файлом 1Cv8.1CD.")
        return rows
    return list_server_bases(task, binary)


def backup_task(task):
    task = open_task(task)
    binary = require_platform(task)
    folder = task.get("nas_dir") or ""
    if not folder.startswith("/volume"):
        raise RuntimeError("Не выбрана папка на NAS")
    os.makedirs(folder, exist_ok=True)
    probe = os.path.join(folder, ".onec-write")
    try:
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write("ok")
        os.remove(probe)
    except OSError:
        raise RuntimeError("Нет права записать копию в %s. Выдайте пользователю OneCBackup запись в эту папку." % folder)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    config = (task.get("object") or "base") == "config"
    filename = "%s_%s.%s" % (prefix_of(task), stamp, "cf" if config else "dt")
    dest = os.path.join(folder, filename)
    out_path = os.path.join(VAR, "designer-%s.out" % re.sub(r"[^A-Za-z0-9_-]", "_", str(task.get("id") or "x")))
    name = task.get("name") or "Задание"
    set_status(running=True, task_id=task.get("id"), percent=8, phase="start", message="Закрытие сеансов базы")
    log("Выгрузка %s «%s»" % ("конфигурации" if config else "базы", name))
    release_sessions(task, binary)
    begun = time.time()
    noted = [-1]
    total_mb, avail_mb = _mem_mb()
    if total_mb and avail_mb < 1536:
        log(
            "Свободно %d МБ из %d МБ. Конфигуратор запускается на NAS. Чтобы читать базу, нужно около 2 ГБ свободных, лучше 4 ГБ. Пока в кластере нет сеанса «Конфигуратор», файл копии не появится."
            % (avail_mb, total_mb)
        )
    if total_mb and avail_mb < 400:
        raise RuntimeError(
            "На NAS свободно %d МБ из %d МБ. Этого мало, чтобы конфигуратор прочитал базу: нужно около 2 ГБ свободных. Задание остановлено до запуска, файл копии не создавался."
            % (avail_mb, total_mb)
        )

    def _amount(size):
        if size >= 1024 ** 3:
            return "%.1f ГБ" % (size / float(1024 ** 3))
        if size >= 1024 ** 2:
            return "%d МБ" % (size // (1024 ** 2))
        if size >= 1024:
            return "%d КБ" % (size // 1024)
        return ""

    def tick(_text):
        elapsed = max(0, int(time.time() - begun - _paused_total))
        clock = "%d с" % elapsed if elapsed < 60 else "%d мин" % (elapsed // 60)
        size = os.path.getsize(dest) if os.path.isfile(dest) else 0
        amount = _amount(size)
        server = (task.get("ib_kind") or "server") != "file"
        if amount:
            message = "Выгрузка идёт %s. Файл копии уже %s и растёт." % (clock, amount)
            percent = min(90, 45 + min(40, size // (64 * 1024 * 1024)))
        elif server and not _designer_link.get("on"):
            message = "Выгрузка идёт %s. Сеанса «Конфигуратор» на сервере ещё нет, база не читается." % clock
            percent = 12
        elif server:
            message = "Выгрузка идёт %s. Сеанс на сервере есть, файл копии появится ближе к концу." % clock
            percent = 22
        else:
            message = "Выгрузка идёт %s. Платформа читает базу, файл копии появится ближе к концу." % clock
            percent = min(40, 15 + elapsed // 120)
        set_status(running=True, task_id=task.get("id"), percent=percent, phase="dump", message=message)
        if noted[0] < 0 or elapsed - noted[0] >= 30:
            noted[0] = elapsed
            log(message)

    log("Конфигуратор выгружает базу. Это может занять долго: файл появится ближе к концу, ход пишется каждые 30 секунд.")
    set_status(running=True, task_id=task.get("id"), percent=10, phase="dump", message="Выгрузка началась. Файл копии появится ближе к концу.")
    try:
        code, text = open_designer(task, binary, ["/DumpCfg" if config else "/DumpIB", dest, "/Out", out_path], out_path, _DESIGNER_LIMIT, tick, task.get("id"))
        if code != 0 or not os.path.isfile(dest) or os.path.getsize(dest) < 64:
            if os.path.isfile(dest) and os.path.getsize(dest) < 64:
                os.remove(dest)
            raw = (text or "").strip()
            if raw:
                raw = re.sub(r"(/P)\S*", r"\1***", raw)
                raw = re.sub(r"(--(?:cluster|infobase|agent)-pwd=)\S*", r"\1***", raw)
                log(raw[-1200:])
            raise RuntimeError(human_1c(text, code) if text or code else ("Платформа 1С не смогла выгрузить конфигурацию" if config else "Платформа 1С не смогла выгрузить базу"))
        log("Копия сохранена: %s" % dest)
        set_status(running=True, task_id=task.get("id"), percent=94, phase="archive", message="Архивация копии")
        dest = archive_file(dest, task.get("id"))
    except JobStopped:
        _drop_copy(dest)
        raise
    rotate(task, folder)
    set_status(running=False, task_id=task.get("id"), percent=100, phase="done", message="Конфигурация сохранена в архиве" if config else "База сохранена в архиве")


def _amount(size):
    if size >= 1024 ** 3:
        return "%.1f ГБ" % (size / float(1024 ** 3))
    if size >= 1024 ** 2:
        return "%d МБ" % (size // (1024 ** 2))
    if size >= 1024:
        return "%d КБ" % (size // 1024)
    return "0"


def _drop_copy(path):
    if not path:
        return
    for item in (path, path + ".gz"):
        try:
            if os.path.isfile(item):
                os.remove(item)
                log("Удалена незаконченная копия: %s" % os.path.basename(item))
        except OSError as exc:
            log("Не удалось удалить %s: %s" % (item, exc))


def archive_file(dest, task_id=""):
    import gzip
    gz = dest + ".gz"
    log("Архивация %s" % os.path.basename(dest))
    total = os.path.getsize(dest) if os.path.isfile(dest) else 0
    read = 0
    noted = 0
    try:
        with open(dest, "rb") as src, gzip.open(gz, "wb", compresslevel=6) as out:
            while True:
                gate(task_id or _job_id)
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                read += len(chunk)
                if read - noted >= 64 * 1024 * 1024:
                    noted = read
                    message = "Архивация: %s из %s" % (_amount(read), _amount(total))
                    set_status(running=True, task_id=task_id, percent=94, phase="archive", message=message)
                    log(message)
    except JobStopped:
        _drop_copy(dest)
        raise
    if not os.path.isfile(gz) or os.path.getsize(gz) < 32:
        try:
            os.remove(gz)
        except OSError:
            pass
        raise RuntimeError("Не удалось заархивировать копию")
    os.remove(dest)
    log("Архив на NAS: %s" % os.path.basename(gz))
    return gz


def unpack_gz(path):
    import gzip
    low = str(path).lower()
    if not (low.endswith(".dt.gz") or low.endswith(".cf.gz")):
        return path, False
    inner = ".cf" if low.endswith(".cf.gz") else ".dt"
    folder = os.path.join(VAR, "tmp")
    os.makedirs(folder, exist_ok=True)
    raw = os.path.join(folder, "restore-%s%s" % (os.getpid(), inner))
    try:
        with gzip.open(path, "rb") as src, open(raw, "wb") as out:
            while True:
                gate(_job_id)
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
    except JobStopped:
        try:
            os.remove(raw)
        except OSError:
            pass
        raise
    if not os.path.isfile(raw) or os.path.getsize(raw) < 64:
        try:
            os.remove(raw)
        except OSError:
            pass
        raise RuntimeError("Архив пуст или повреждён")
    return raw, True


def _is_copy(name):
    low = str(name).lower()
    return low.endswith(".dt") or low.endswith(".dt.gz") or low.endswith(".cf") or low.endswith(".cf.gz")


def restore_job(job):
    job = open_task(job)
    task_id = job.get("task_id") or ""
    use_log(task_id)
    binary = require_platform(job)
    src = os.path.realpath(job.get("cf") or job.get("dt") or "")
    low = src.lower()
    config = low.endswith(".cf") or low.endswith(".cf.gz")
    if not src.startswith("/volume") or not _is_copy(os.path.basename(src)) or not os.path.isfile(src):
        raise RuntimeError("Выберите архив .dt.gz или .cf.gz на томе NAS")
    out_path = os.path.join(VAR, "restore-%s.out" % re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id or "x")))
    name = job.get("name") or ("конфигурация" if config else "база")
    where = job.get("ib_name") or job.get("server") or job.get("file_path") or name
    set_status(running=True, task_id=task_id, percent=10, phase="restore", message="Восстановление в «%s»" % where)
    update_task_result(task_id, "run", "Восстановление")
    log("Восстановление %s из %s в %s" % ("конфигурации" if config else "базы", os.path.basename(src), where))
    unpacked = ""
    begun = time.time()
    noted = [-1]
    try:
        load = src
        if low.endswith(".dt.gz") or low.endswith(".cf.gz"):
            set_status(running=True, task_id=task_id, percent=20, phase="restore", message="Распаковка архива")
            log("Распаковка %s" % os.path.basename(src))
            load, _temp = unpack_gz(src)
            unpacked = load

        def tick(_text):
            elapsed = max(0, int(time.time() - begun - _paused_total))
            clock = "%d с" % elapsed if elapsed < 60 else "%d мин" % (elapsed // 60)
            message = "Восстановление идёт %s. Платформа записывает данные в базу." % clock
            set_status(running=True, task_id=task_id, percent=min(90, 15 + elapsed // 60), phase="restore", message=message)
            if noted[0] < 0 or elapsed - noted[0] >= 30:
                noted[0] = elapsed
                log(message)

        log("Платформа записывает данные в базу. Это может занять долго, ход пишется каждые 30 секунд.")
        set_status(running=True, task_id=task_id, percent=25, phase="restore", message="Восстановление началось. Ход пишется в журнал.")
        extra = ["/LoadCfg", load, "/UpdateDBCfg", "/Out", out_path] if config else ["/RestoreIB", load, "/Out", out_path]
        code, text = open_designer(job, binary, extra, out_path, _DESIGNER_LIMIT, tick, task_id)
        if code != 0:
            raise RuntimeError(human_1c(text, code))
        log("Восстановление завершено")
        notify("«%s» восстановлено в %s" % (name, where))
        set_status(running=False, task_id=task_id, percent=100, phase="done", message="Восстановление завершено")
        update_task_result(task_id, "ok", "Восстановление завершено")
    finally:
        if unpacked:
            try:
                os.remove(unpacked)
            except OSError:
                pass


def book_name(task):
    safe = re.sub(r"[^A-Za-z0-9_-]", "", prefix_of(task))[:40] or "ib"
    return safe + ".onecbackup.json"


def collect_archives(folder, task):
    rows = []
    if not folder or not os.path.isdir(folder):
        return rows
    prefix = prefix_of(task) + "_"
    try:
        names = os.listdir(folder)
    except OSError:
        return rows
    for name in names:
        if not (name.startswith(prefix) and _is_copy(name)):
            continue
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        found = re.search(r"_(\d{8})_(\d{6})\.(dt|cf)(?:\.gz)?$", name)
        stamp = ""
        label = name
        if found:
            ymd, hms = found.group(1), found.group(2)
            stamp = ymd + hms
            label = "%s.%s.%s %s:%s" % (ymd[6:8], ymd[4:6], ymd[0:4], hms[0:2], hms[2:4])
        rows.append({"file": name, "label": label, "size": os.path.getsize(path), "stamp": stamp})
    rows.sort(key=lambda item: item.get("stamp") or "", reverse=True)
    return rows


def _task_from_disk(task):
    tid = str(task.get("id") or "")
    try:
        with open(TASKS, encoding="utf-8") as handle:
            tasks = json.load(handle)
    except Exception:
        return dict(task)
    for item in tasks:
        if str(item.get("id")) == tid:
            return item
    return dict(task)


_SECRET = ("user", "pass", "cluster_user", "cluster_pass", "smb_user", "smb_pass")
_prepared = False
# Один ключ во всех копиях пакета: файл не читается блокнотом, но открывается на любом NAS.
_BOOK_SECRET = b"ip-ermakov.onec-task-book.v1"


def book_key():
    return hashlib.sha256(_BOOK_SECRET).digest()


def _key_candidates():
    keys = [book_key()]
    path = os.path.join(VAR, "book.key")
    try:
        if os.path.isfile(path) and os.path.getsize(path) >= 32:
            local = open(path, "rb").read()[:32]
            if local not in keys:
                keys.append(local)
    except OSError:
        pass
    return keys


def seal_task(task):
    out = dict(task or {})
    key = book_key()
    for name in _SECRET:
        value = out.get(name)
        if value in (None, "", "********"):
            continue
        text = str(value)
        if text.startswith("enc1."):
            continue
        try:
            out[name] = "enc1." + lic.aes_seal(text, key)
        except Exception:
            pass
    return out


def open_task(task):
    out = dict(task or {})
    keys = None
    for name in _SECRET:
        value = str(out.get(name) or "")
        if not value.startswith("enc1."):
            continue
        if keys is None:
            keys = _key_candidates()
        plain = None
        token = value[5:]
        for key in keys:
            try:
                plain = lic.aes_open(token, key)
            except Exception:
                plain = None
            if plain is not None:
                break
        out[name] = plain if plain is not None else ""
    return out


def secrets_opened(raw, opened):
    for name in _SECRET:
        token = str((raw or {}).get(name) or "")
        if token.startswith("enc1.") and not str((opened or {}).get(name) or ""):
            return False
    return True


def prepare_store():
    global _prepared
    if _prepared:
        return
    try:
        with open(TASKS, encoding="utf-8") as handle:
            tasks = json.load(handle)
    except Exception:
        _prepared = True
        return
    if not isinstance(tasks, list):
        _prepared = True
        return
    for task in tasks:
        try:
            write_task_book(open_task(task))
        except Exception:
            pass
    _prepared = True


def write_task_book(task):
    folder = os.path.realpath(task.get("nas_dir") or "")
    if not folder.startswith("/volume"):
        return ""
    fresh = _task_from_disk(task)
    if not fresh.get("file_prefix"):
        fresh["file_prefix"] = task.get("file_prefix") or prefix_of(task)
    if not fresh.get("server") and fresh.get("server_host") and fresh.get("ib_name"):
        fresh["server"] = server_ref(fresh)
    os.makedirs(folder, exist_ok=True)
    payload = {
        "kind": "synology-onec-backup-task",
        "version": 3,
        "task": seal_task(fresh),
        "archives": collect_archives(folder, fresh),
    }
    dest = os.path.join(folder, book_name(fresh))
    tmp = dest + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, dest)
    log("Файл задания записан рядом с копиями: %s (%s)" % (os.path.basename(dest), len(payload["archives"])))
    return dest


def read_books(folder):
    folder = os.path.realpath(folder or "")
    if not folder.startswith("/volume") or not os.path.isdir(folder):
        return []
    found = []
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    for name in names:
        if not name.endswith(".onecbackup.json"):
            continue
        path = os.path.join(folder, name)
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            continue
        if isinstance(data, dict) and data.get("kind") == "synology-onec-backup-task" and isinstance(data.get("task"), dict):
            found.append(data)
    return found


def _print_json(obj):
    print(json.dumps(obj, ensure_ascii=False))


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--restore":
        req = sys.argv[2]
        task_id = ""
        try:
            with open(req, encoding="utf-8") as handle:
                job = json.load(handle)
            task_id = job.get("task_id") or ""
            use_log(task_id)
            if not mark_running(task_id):
                log("Задание уже выполняется, восстановление не запущено")
                return 1
            clear_control(task_id)
            try:
                restore_job(job)
                return 0
            except JobStopped:
                log("Копирование отменено")
                notify("Восстановление отменено")
                update_task_result(task_id, "cancel", "Отменено")
                set_status(running=False, task_id=task_id, percent=0, phase="cancel", message="Отменено")
                return 0
            finally:
                clear_control(task_id)
                clear_running(task_id)
        except Exception as exc:
            log("Ошибка восстановления: %s" % exc)
            notify("Не удалось восстановить базу: %s" % exc)
            update_task_result(task_id, "error", "Не удалось восстановить базу")
            set_status(running=False, task_id=task_id, percent=0, phase="error", message="Не удалось восстановить базу")
            return 1
        finally:
            try:
                os.remove(req)
            except OSError:
                pass
    if len(sys.argv) > 2 and sys.argv[1] == "--bases":
        req = sys.argv[2]
        try:
            with open(req, encoding="utf-8") as handle:
                task = json.load(handle)
            rows = list_bases(task)
            _print_json({"ok": True, "bases": rows})
            return 0
        except Exception as exc:
            _print_json({"ok": False, "msg": str(exc), "bases": []})
            return 1
        finally:
            try:
                os.remove(req)
            except OSError:
                pass
    if len(sys.argv) > 2 and sys.argv[1] == "--test":
        req = sys.argv[2]
        cfg = os.path.join(VAR, "test-dbcfg.cf")
        try:
            with open(req, encoding="utf-8") as handle:
                task = json.load(handle)
            binary = require_platform(task)
            if (task.get("ib_kind") or "server") != "file":
                prove_server_user(task, binary)
                print("Подключение к базе есть.")
                return 0
            out_path = os.path.join(VAR, "test-connection.out")
            code, text = open_designer(task, binary, ["/DumpDBCfg", cfg, "/Out", out_path], out_path, 480, None, task.get("id") or "test")
            ready = os.path.isfile(cfg) and os.path.getsize(cfg) > 32
            if code != 0 or not ready:
                raise RuntimeError(human_1c(text, code))
            print("Подключение к базе есть.")
            return 0
        except Exception as exc:
            print(str(exc))
            return 1
        finally:
            for path in (req, cfg):
                try:
                    os.remove(path)
                except OSError:
                    pass
    only = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        with open(TASKS, encoding="utf-8") as handle:
            tasks = json.load(handle)
    except Exception as exc:
        log("Нет заданий: %s" % exc)
        return 1
    rc = 0
    for task in tasks:
        if only and str(task.get("id")) != only:
            continue
        name = task.get("name") or "Задание"
        use_log(task.get("id"))
        if not mark_running(task.get("id")):
            log("Задание «%s» уже выполняется, повторный запуск пропущен" % name)
            continue
        try:
            clear_control(task.get("id"))
            log("=== %s ===" % name)
            update_task_result(task.get("id"), "run", "Выполняется")
            try:
                backup_task(task)
            except JobStopped:
                log("Копирование отменено")
                notify("Задание «%s» отменено" % name)
                update_task_result(task.get("id"), "cancel", "Отменено")
                set_status(running=False, task_id=task.get("id"), percent=0, phase="cancel", message="Отменено")
                continue
            except Exception as exc:
                rc = 1
                detail = str(exc).strip() or "Не удалось сохранить базу"
                if len(detail) > 280:
                    detail = detail[:280] + "…"
                log("Ошибка: %s" % detail)
                notify("Задание «%s»: %s" % (name, detail))
                update_task_result(task.get("id"), "error", "Готово с ошибками")
                set_status(running=False, task_id=task.get("id"), percent=100, phase="error", message=detail)
                try:
                    write_task_book(task)
                except Exception:
                    pass
                continue
            notify("Задание «%s»: база сохранена" % name)
            update_task_result(task.get("id"), "ok", "Готово без ошибок")
            try:
                write_task_book(task)
            except Exception as exc:
                log("Не удалось записать файл задания рядом с копиями: %s" % exc)
        finally:
            clear_control(task.get("id"))
            clear_running(task.get("id"))
    return rc


if __name__ == "__main__":
    sys.exit(main())
