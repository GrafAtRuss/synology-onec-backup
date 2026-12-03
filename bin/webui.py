#!/usr/bin/env python3
import datetime
import errno
import fcntl
import glob
import hashlib
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import lic
import platform as plats
import backup as jobs

VAR = "/var/packages/OneCBackup/var"
TARGET = "/var/packages/OneCBackup/target"
TASKS = os.path.join(VAR, "tasks.json")
LOG = os.path.join(VAR, "backup.log")
PORT = 8089
INCOMING = os.path.join(VAR, "incoming")


def files_intact():
    folder = os.path.dirname(os.path.abspath(__file__))
    manifest = os.path.join(folder, "manifest.json")
    try:
        with open(manifest, encoding="utf-8") as handle:
            expected = json.load(handle)
    except Exception:
        return False
    if not isinstance(expected, dict) or not expected:
        return False
    for name, digest in expected.items():
        if "/" in name or name.startswith("."):
            return False
        path = os.path.join(folder, name)
        try:
            data = open(path, "rb").read()
        except OSError:
            return False
        if hashlib.sha256(data).hexdigest() != digest:
            return False
    return True


INTACT = files_intact()


def drop_root():
    if os.geteuid() != 0:
        return
    try:
        user = pwd.getpwnam("OneCBackup")
    except KeyError:
        return
    try:
        os.initgroups(user.pw_name, user.pw_gid)
    except Exception:
        os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    os.environ["HOME"] = VAR
    os.environ["USERPROFILE"] = VAR


os.makedirs(VAR, exist_ok=True)


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write("%s %s\n" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def read_tasks():
    if not os.path.exists(TASKS):
        return []
    try:
        with open(TASKS, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def write_tasks(tasks):
    lock_path = TASKS + ".lock"
    lock = open(lock_path, "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            alive = set(str(item) for item in jobs.alive_ids())
        except Exception:
            alive = set()
        current = {str(task.get("id")): task for task in read_tasks()}
        for task in tasks:
            old = current.get(str(task.get("id") or "")) or {}
            fresh = old.get("last_status")
            if fresh in ("ok", "error", "cancel") and task.get("last_status") in ("run", "", None) and str(task.get("id") or "") not in alive:
                task["last_status"] = fresh
                if old.get("last_message"):
                    task["last_message"] = old.get("last_message")
                if old.get("last_run"):
                    task["last_run"] = old.get("last_run")
        tmp = "%s.%s.tmp" % (TASKS, os.getpid())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(tasks, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, TASKS)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def task_log_path(task_id):
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id or ""))
    return os.path.join(VAR, "logs", (safe or "common") + ".log")


def task_by_id(task_id):
    for task in read_tasks():
        if str(task.get("id")) == str(task_id or ""):
            return task
    return None


def fill_secret(data, field):
    val = data.get(field) or ""
    if val and val != "********":
        if str(val).startswith("enc1."):
            return jobs.open_task({field: val}).get(field) or ""
        return val
    src = task_by_id(data.get("task_id"))
    if src and src.get(field):
        return jobs.open_task(src).get(field) or ""
    return "" if val == "********" else val


def browse(path):
    path = path or "/"
    if path in ("", "/"):
        items = []
        for vol in sorted(glob.glob("/volume*")):
            if os.path.isdir(vol) and not os.path.islink(vol):
                items.append({"name": os.path.basename(vol), "path": vol})
        return {"path": "/", "parent": "", "items": items}
    path = os.path.realpath(path)
    if not path.startswith("/volume"):
        return {"path": "/", "parent": "", "items": [], "error": "Можно выбирать только папки на томах"}
    parent = os.path.dirname(path)
    if not parent.startswith("/volume"):
        parent = "/"
    if not os.path.isdir(path):
        return {"path": path, "parent": parent, "items": [], "error": "Папка не найдена"}
    try:
        names = sorted(os.listdir(path), key=str.lower)
    except OSError:
        return {
            "path": path, "parent": parent, "items": [],
            "error": "Нет доступа к %s. Пользователю пакета OneCBackup нужны права чтения и записи." % path,
        }
    items = []
    for name in names:
        if name.startswith(("@", ".", "#")) or name == "lost+found":
            continue
        full = os.path.join(path, name)
        if os.path.isdir(full) and not os.path.islink(full):
            items.append({"name": name, "path": full})
    return {"path": path, "parent": parent, "items": items}


def make_dir(parent, name):
    parent = os.path.realpath(parent or "")
    if not parent.startswith("/volume") or not os.path.isdir(parent):
        return {"ok": False, "msg": "Сначала откройте папку на томе"}
    name = (name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name or len(name) > 64:
        return {"ok": False, "msg": "Недопустимое имя папки"}
    dest = os.path.join(parent, name)
    try:
        os.makedirs(dest, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "msg": "Не удалось создать папку: %s" % exc}
    return {"ok": True, "path": dest}


def list_versions(directory, prefix):
    directory = os.path.realpath(directory or "")
    if not directory.startswith("/volume") or not os.path.isdir(directory):
        return {"versions": [], "error": "Папка задания недоступна"}
    safe = re.sub(r"[^A-Za-z0-9_-]", "", prefix or "")
    rx = re.compile(r"^" + re.escape(safe) + r"_(\d{8})_(\d{6})\.(dt|cf)(\.gz)?$")
    versions = []
    try:
        names = os.listdir(directory)
    except OSError as exc:
        return {"versions": [], "error": "Нет доступа: %s" % exc}
    for name in names:
        match = rx.match(name)
        if not match:
            continue
        full = os.path.join(directory, name)
        if not os.path.isfile(full):
            continue
        ymd, hms = match.group(1), match.group(2)
        kind = "конфигурация" if match.group(3) == "cf" else "база"
        label = "%s.%s.%s %s:%s, %s" % (ymd[6:8], ymd[4:6], ymd[0:4], hms[0:2], hms[2:4], kind)
        versions.append({"path": full, "label": label, "size": os.path.getsize(full), "stamp": ymd + hms})
    versions.sort(key=lambda item: item["stamp"], reverse=True)
    return {"versions": versions}


def js_day(now):
    return (now.weekday() + 1) % 7


def task_due(task, now):
    if task.get("sched_on") is False:
        return False
    days = task.get("days")
    if not isinstance(days, list) or not days:
        days = [0, 1, 2, 3, 4, 5, 6]
    if js_day(now) not in [int(day) for day in days]:
        return False
    hour = int(task.get("hour") or 0)
    minute = int(task.get("min") or 0)
    repeat = int(task.get("repeat") or 0)
    if repeat <= 0:
        return now.hour == hour and now.minute == minute
    until_h = int(task.get("until_hour") if task.get("until_hour") is not None else 23)
    until_m = int(task.get("until_min") or 0)
    if now.minute != minute:
        return False
    if now.hour < hour or now.hour > until_h:
        return False
    if now.hour == until_h and now.minute > until_m:
        return False
    return (now.hour - hour) % repeat == 0


def task_busy(task_id):
    try:
        alive = set(str(item) for item in jobs.alive_ids())
    except Exception:
        return False
    return str(task_id or "") in alive


def start_backup(task_id):
    if task_busy(task_id):
        return False
    subprocess.Popen(
        [os.path.join(TARGET, "bin/backup.sh"), str(task_id or "")],
        env={"HOME": VAR, "USERPROFILE": VAR, "PATH": os.environ.get("PATH", "")})
    return True


def _state_of(task_id):
    path = os.path.join(VAR, "state", jobs._safe_id(task_id) + ".json")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def heal_stuck():
    try:
        alive = set(str(item) for item in jobs.alive_ids())
    except Exception:
        return
    now = time.time()
    lock = open(TASKS + ".lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tasks = read_tasks()
        changed = False
        for task in tasks:
            if task.get("last_status") != "run":
                continue
            tid = str(task.get("id") or "")
            if tid in alive:
                continue
            state = _state_of(tid)
            phase = state.get("phase") or ""
            try:
                updated = float(state.get("updated") or 0)
            except (TypeError, ValueError):
                updated = 0
            if phase == "done":
                task["last_status"] = "ok"
                task["last_message"] = state.get("message") or "Готово без ошибок"
                changed = True
                continue
            if phase == "cancel":
                task["last_status"] = "cancel"
                task["last_message"] = "Отменено"
                changed = True
                continue
            if not updated or now - updated < 120:
                continue
            task["last_status"] = "error"
            task["last_message"] = state.get("message") or "Задание прервалось. Если копия уже лежит в папке, её можно восстановить."
            changed = True
        if not changed:
            return
        tmp = "%s.%s.tmp" % (TASKS, os.getpid())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(tasks, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, TASKS)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def collect_status():
    try:
        alive = set(str(item) for item in jobs.alive_ids())
    except Exception:
        alive = set()
    folder = os.path.join(VAR, "state")
    rows = []
    if os.path.isdir(folder):
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(folder, name), encoding="utf-8") as handle:
                    row = json.load(handle)
            except Exception:
                continue
            if not isinstance(row, dict):
                continue
            tid = str(row.get("task_id") or "")
            phase = row.get("phase") or ""
            row["running"] = tid in alive and phase not in ("done", "error", "cancel")
            rows.append(row)
    active = [row for row in rows if row.get("running")]
    primary = {}
    if active:
        primary = max(active, key=lambda row: row.get("updated") or 0)
    elif rows:
        primary = max(rows, key=lambda row: row.get("updated") or 0)
    return {
        "running": bool(active),
        "jobs": rows,
        "task_id": primary.get("task_id") or "",
        "percent": int(primary.get("percent") or 0),
        "phase": primary.get("phase") or "",
        "message": primary.get("message") or "",
        "updated": primary.get("updated") or 0,
    }


def scheduler_loop():
    last_file = os.path.join(VAR, "lastrun.json")
    next_license = 0
    while True:
        time.sleep(20)
        try:
            if time.time() >= next_license:
                lic.refresh(True)
                next_license = time.time() + 3600
        except Exception as exc:
            log("license: %s" % exc)
            next_license = time.time() + 3600
        try:
            now = datetime.datetime.now()
            slot = now.strftime("%Y%m%d%H%M")
            try:
                with open(last_file, encoding="utf-8") as handle:
                    done = json.load(handle)
            except Exception:
                done = {}
            changed = False
            for task in read_tasks():
                if not task_due(task, now):
                    continue
                key = "%s:%s" % (task.get("id"), slot)
                if done.get(key):
                    continue
                if task_busy(task.get("id")):
                    done[key] = True
                    changed = True
                    continue
                done[key] = True
                changed = True
                start_backup(task.get("id"))
            if changed:
                keys = list(done)[-200:]
                done = {key: done[key] for key in keys}
                tmp = "%s.%s.tmp" % (last_file, os.getpid())
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(done, handle)
                os.replace(tmp, last_file)
        except Exception as exc:
            log("scheduler: %s" % exc)


def masked(task):
    copy = dict(task)
    for field in ("pass", "cluster_pass", "smb_pass"):
        if copy.get(field):
            copy[field] = "********"
    return copy


def import_tasks(data):
    folder = os.path.realpath((data or {}).get("dir") or "")
    found = jobs.read_books(folder)
    if not found:
        return {"ok": False, "msg": "В этой папке нет файла задания. Он создаётся сам рядом с копиями .dt или .cf, когда задание сохранено."}
    prev = read_tasks()
    by_key = {}
    for task in prev:
        by_key[(task.get("file_prefix") or "", os.path.realpath(task.get("nas_dir") or ""))] = task
    names = {str(task.get("name") or "") for task in prev}
    added = []
    replaced = []
    ready = 0
    locked = False
    for book in found:
        raw = dict(book.get("task") or {})
        item = jobs.open_task(raw)
        item["_secrets_ok"] = jobs.secrets_opened(raw, item)
        if not item.get("nas_dir") or not item.get("platform_id"):
            return {"ok": False, "msg": "В файле задания нет платформы или папки назначения. Сначала загрузите ту же платформу 1С."}
        item["nas_dir"] = folder
        key = (item.get("file_prefix") or "", folder)
        old = by_key.get(key)
        if old:
            item["id"] = old.get("id")
            item["name"] = old.get("name") or item.get("name")
            replaced.append(item)
        else:
            item["id"] = "%s-%s" % (int(time.time() * 1000), len(added))
            if not item.get("file_prefix"):
                item["file_prefix"] = "ib_" + re.sub(r"[^A-Za-z0-9_-]", "", item["id"])[:24]
            name = (item.get("name") or "Задание").strip() or "Задание"
            if name in names:
                base = name
                name = base + " (копия)"
                n = 2
                while name in names:
                    name = "%s (копия %s)" % (base, n)
                    n += 1
            names.add(name)
            item["name"] = name
            item["last_status"] = ""
            item["last_run"] = ""
            item["last_message"] = ""
            added.append(item)
        for row in book.get("archives") or []:
            if os.path.isfile(os.path.join(folder, row.get("file") or "")):
                ready += 1
    replaced_ids = {str(task.get("id")) for task in replaced}
    merged = [task for task in prev if str(task.get("id")) not in replaced_ids]
    merged.extend(replaced)
    merged.extend(added)
    allowed, why = lic.allows_task_list(merged, prev)
    if not allowed:
        return {"ok": False, "msg": why}
    skip_book = set()
    for task in replaced + added:
        if task.pop("_secrets_ok", True) is False:
            locked = True
            skip_book.add(id(task))
    write_tasks(merged)
    for task in replaced + added:
        if id(task) in skip_book:
            continue
        try:
            jobs.write_task_book(task)
        except Exception:
            pass
    touched = replaced + added
    if len(touched) == 1:
        msg = "Задание «%s» подключено. Готовых копий в папке: %s. Их можно восстанавливать сразу." % (touched[0].get("name"), ready)
    else:
        msg = "Подключено заданий: %s. Готовых копий: %s." % (len(touched), ready)
    if locked:
        msg += " Логины и пароли в файле задания не прочитались."
    return {"ok": True, "msg": msg, "id": touched[0].get("id"), "count": len(touched), "archives": ready}


CHUNK = 8 * 1024 * 1024
MAX_PLATFORM = 8 * 1024 * 1024 * 1024
PLATFORM_JOB = os.path.join(VAR, "platform-job.json")


def _fmt_bytes(n):
    n = float(n or 0)
    if n >= 1024 ** 3:
        return "%.2f ГБ" % (n / 1024 ** 3)
    return "%.0f МБ" % (n / 1024 ** 2)


def _free_bytes(path):
    probe = path if os.path.isdir(path) else os.path.dirname(path) or "/"
    st = os.statvfs(probe)
    return st.f_bavail * st.f_frsize


def _job_read():
    try:
        with open(PLATFORM_JOB, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _job_write(data):
    os.makedirs(VAR, exist_ok=True)
    data["updated"] = time.time()
    tmp = "%s.%s.tmp" % (PLATFORM_JOB, os.getpid())
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    os.replace(tmp, PLATFORM_JOB)


def _job_busy(current):
    phase = current.get("phase")
    if phase not in ("upload", "extract"):
        return False
    age = time.time() - float(current.get("updated") or 0)
    limit = 21600 if phase == "extract" else 900
    return age < limit


def begin_upload(name, size):
    try:
        size = int(size or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0 or size > MAX_PLATFORM:
        return {"ok": False, "msg": "Нужен файл дистрибутива не больше 8 ГБ."}
    os.makedirs(VAR, exist_ok=True)
    try:
        free = _free_bytes(VAR)
    except OSError:
        free = 0
    need = int(size * 1.4) + 256 * 1024 * 1024
    if free < need:
        return {
            "ok": False,
            "msg": "На томе, куда установлен пакет, свободно %s, а для этого дистрибутива нужно около %s. Перенесите пакет на том с запасом места." % (_fmt_bytes(free), _fmt_bytes(need)),
        }
    current = _job_read()
    if _job_busy(current):
        return {"ok": False, "msg": "Уже идёт загрузка или распаковка другой платформы. Дождитесь окончания."}
    ident = str(int(time.time() * 1000))
    os.makedirs(INCOMING, exist_ok=True)
    safe = re.sub(r"[^0-9A-Za-z._-]+", "_", os.path.basename(name or "platform.bin"))[-80:] or "platform.bin"
    dest = os.path.join(INCOMING, "%s-%s" % (ident, safe))
    fd = os.open(dest, os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o644)
    nospace = False
    try:
        allocated = False
        if hasattr(os, "posix_fallocate"):
            try:
                os.posix_fallocate(fd, 0, size)
                allocated = True
            except OSError as exc:
                if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                    nospace = True
                elif exc.errno not in (errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS):
                    raise
        if not allocated and not nospace:
            os.ftruncate(fd, size)
    finally:
        os.close(fd)
    if nospace:
        try:
            os.remove(dest)
        except OSError:
            pass
        return {
            "ok": False,
            "msg": "На томе, куда установлен пакет, не хватает места для файла %s. Освободите место или перенесите пакет на том больше. Готовые копии баз при этом не трогаются." % _fmt_bytes(size),
        }
    _job_write({
        "id": ident,
        "phase": "upload",
        "name": safe,
        "original": os.path.basename(name or safe),
        "size": size,
        "received": 0,
        "path": dest,
        "percent": 0,
        "message": "Загрузка",
        "ok": None,
    })
    return {"ok": True, "id": ident, "chunk": CHUNK}


def write_chunk(ident, offset, blob):
    job = _job_read()
    if str(job.get("id")) != str(ident) or job.get("phase") != "upload":
        return {"ok": False, "msg": "Загрузка уже не идёт. Начните её ещё раз."}
    path = job.get("path") or ""
    incoming = os.path.realpath(INCOMING)
    if not path or os.path.dirname(os.path.realpath(path)) != incoming:
        return {"ok": False, "msg": "Файл загрузки не найден."}
    size = int(job.get("size") or 0)
    if offset < 0 or offset > size or offset + len(blob) > size:
        return {"ok": False, "msg": "Сбой передачи файла. Начните загрузку ещё раз."}
    fd = os.open(path, os.O_RDWR)
    try:
        os.lseek(fd, offset, os.SEEK_SET)
        view = memoryview(blob)
        done = 0
        while done < len(view):
            wrote = os.write(fd, view[done:])
            if wrote <= 0:
                raise OSError(errno.EIO, "короткая запись")
            done += wrote
        if hasattr(os, "posix_fadvise"):
            try:
                os.posix_fadvise(fd, offset, len(blob), os.POSIX_FADV_DONTNEED)
            except OSError:
                pass
    finally:
        os.close(fd)
    received = max(int(job.get("received") or 0), offset + len(blob))
    job["received"] = received
    job["percent"] = int(received * 100 / size) if size else 0
    job["message"] = "Загрузка"
    _job_write(job)
    return {"ok": True, "received": received}


def _install_worker(job):
    path = job.get("path") or ""

    def progress(pct, message):
        current = _job_read()
        if str(current.get("id")) != str(job.get("id")):
            return
        current["phase"] = "extract"
        current["percent"] = max(0, min(100, int(pct)))
        current["message"] = message
        _job_write(current)

    try:
        row = plats.install(path, job.get("original") or "", progress)
        current = _job_read()
        ready = bool(row.get("compatible"))
        current["phase"] = "done" if ready else "error"
        current["percent"] = 100
        current["ok"] = ready
        current["message"] = ("Платформа %s готова. Её можно выбирать в заданиях." % row.get("label")) if ready else "Эта сборка не подходит для этого NAS."
        current["platforms"] = plats.list_public()
        _job_write(current)
    except Exception as exc:
        current = _job_read()
        current["phase"] = "error"
        current["percent"] = 100
        current["ok"] = False
        current["message"] = str(exc) or "Не удалось подготовить платформу."
        _job_write(current)
    finally:
        try:
            if path:
                os.remove(path)
        except OSError:
            pass


def finish_upload(ident):
    job = _job_read()
    if str(job.get("id")) != str(ident):
        return {"ok": False, "msg": "Загрузка не найдена. Начните её ещё раз."}
    if job.get("phase") == "extract":
        return {"ok": True, "msg": "Распаковка уже идёт."}
    path = job.get("path") or ""
    size = int(job.get("size") or 0)
    if not os.path.isfile(path) or int(job.get("received") or 0) < size:
        return {"ok": False, "msg": "Файл загружен не полностью. Повторите загрузку."}
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "platform.py")
    proc = subprocess.Popen(
        [sys.executable, script, "--install", path, job.get("original") or "", str(ident)],
        cwd=os.path.dirname(script),
        start_new_session=True,
        env={
            "HOME": VAR,
            "USERPROFILE": VAR,
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": os.path.dirname(script),
        },
    )
    job["phase"] = "extract"
    job["percent"] = 2
    job["message"] = "Проверка сборки и распаковка"
    job["ok"] = None
    job["pid"] = proc.pid
    _job_write(job)
    return {"ok": True, "msg": "Файл принят. Идёт распаковка, окно можно не закрывать."}


def platform_status():
    job = _job_read()
    phase = job.get("phase") or ""
    if phase == "extract":
        try:
            pid = int(job.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        alive = False
        if pid > 0:
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
        age = time.time() - float(job.get("updated") or 0)
        if not alive and job.get("ok") is None and age > 8:
            job = _job_read()
            phase = job.get("phase") or ""
            if phase == "extract":
                phase = "error"
                job["phase"] = "error"
                job["ok"] = False
                job["message"] = "Распаковка прервалась. Служба пакета при этом работает. Начните загрузку ещё раз."
                _job_write(job)
    if phase in ("upload", "extract") and not _job_busy(job):
        phase = "error"
        job["phase"] = "error"
        job["ok"] = False
        job["message"] = "Загрузка прервалась. Запустите её ещё раз."
        _job_write(job)
    return {
        "ok": job.get("ok"),
        "phase": phase,
        "percent": int(job.get("percent") or 0),
        "message": job.get("message") or "",
        "received": int(job.get("received") or 0),
        "size": int(job.get("size") or 0),
        "platforms": plats.list_public() if phase in ("done", "error") else None,
    }


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def do_GET(self):
        if not INTACT:
            self._send(503, {"ok": False, "error": "Файлы пакета изменены. Установите пакет заново из Центра пакетов."})
            return
        path = urlparse(self.path).path
        if path == "/api/tasks":
            heal_stuck()
            try:
                jobs.prepare_store()
            except Exception:
                pass
            self._send(200, {"tasks": [masked(task) for task in read_tasks()], "platforms": plats.list_public()})
            return
        if path == "/api/platforms":
            self._send(200, {"platforms": plats.list_public()})
            return
        if path == "/api/platform/status":
            self._send(200, platform_status())
            return
        if path == "/api/logs":
            q = parse_qs(urlparse(self.path).query)
            tid = (q.get("id") or [""])[0]
            target = task_log_path(tid) if tid else LOG
            text = ""
            if os.path.exists(target):
                with open(target, encoding="utf-8", errors="replace") as handle:
                    text = handle.read()[-30000:]
            self._send(200, {"logs": text})
            return
        if path == "/api/status":
            heal_stuck()
            self._send(200, collect_status())
            return
        if path == "/api/browse":
            q = parse_qs(urlparse(self.path).query)
            self._send(200, browse((q.get("path") or ["/"])[0]))
            return
        if path == "/api/versions":
            q = parse_qs(urlparse(self.path).query)
            self._send(200, list_versions((q.get("dir") or [""])[0], (q.get("prefix") or [""])[0]))
            return
        if path == "/api/license":
            self._send(200, lic.refresh(False))
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not INTACT:
            self._send(503, {"ok": False, "error": "Файлы пакета изменены. Установите пакет заново из Центра пакетов."})
            return
        path = urlparse(self.path).path
        if path == "/api/platform/chunk":
            self._chunk()
            return
        if path == "/api/platform":
            self._upload_platform()
            return
        data = self._body()
        if path == "/api/platform/begin":
            try:
                size = int(data.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            self._send(200, begin_upload(data.get("name") or "", size))
            return
        if path == "/api/platform/finish":
            self._send(200, finish_upload(data.get("id") or ""))
            return
        if path == "/api/license":
            secret = (data.get("secret") or "").strip()
            hinted = (data.get("serial") or "").strip()
            if secret:
                self._send(200, lic.activate_offline(secret, hinted, data.get("key") or ""))
                return
            self._send(200, lic.refresh(True, data.get("key"), hinted))
            return
        if path == "/api/tasks":
            tasks = data.get("tasks")
            if not isinstance(tasks, list):
                self._send(400, {"error": "tasks required"})
                return
            prev = {str(task.get("id")): task for task in read_tasks()}
            allowed, why = lic.allows_task_list(tasks, list(prev.values()))
            if not allowed:
                self._send(200, {"ok": False, "msg": why})
                return
            cleaned = []
            for task in tasks:
                old = prev.get(str(task.get("id") or "")) or {}
                if task.get("pass") == "********" and old:
                    task["pass"] = old.get("pass", "")
                if not task.get("file_prefix"):
                    task["file_prefix"] = old.get("file_prefix") or ("ib_" + re.sub(r"[^A-Za-z0-9_-]", "", str(task.get("id") or ""))[:24])
                if task.get("cluster_pass") == "********" and old:
                    task["cluster_pass"] = old.get("cluster_pass", "")
                if task.get("server_host") and task.get("ib_name"):
                    port = str(task.get("server_port") or "1541")
                    if port and port not in ("1541", "0"):
                        task["server"] = "%s:%s\\%s" % (task.get("server_host"), port, task.get("ib_name"))
                    else:
                        task["server"] = "%s\\%s" % (task.get("server_host"), task.get("ib_name"))
                for key in ("last_status", "last_run", "last_message"):
                    if not task.get(key) and old.get(key):
                        task[key] = old.get(key)
                cleaned.append(task)
            write_tasks(cleaned)
            for task in cleaned:
                try:
                    jobs.write_task_book(task)
                except Exception as exc:
                    log("book: %s" % exc)
            self._send(200, {"ok": True})
            return
        if path == "/api/import":
            self._send(200, import_tasks(data))
            return
        if path == "/api/control":
            action = (data.get("action") or "").strip().lower()
            tid = data.get("id") or ""
            if action not in ("pause", "resume", "cancel"):
                self._send(200, {"ok": False, "msg": "Неизвестная команда"})
                return
            ok, msg = ask_control(tid, action)
            if not ok:
                self._send(200, {"ok": False, "msg": msg or "Задание сейчас не выполняется."})
                return
            self._send(200, {"ok": True})
            return
        if path == "/api/backup":
            if not start_backup(data.get("id") or ""):
                self._send(200, {"ok": False, "msg": "Это задание уже выполняется."})
                return
            self._send(200, {"ok": True, "msg": "Сохранение базы запущено"})
            return
        if path == "/api/bases":
            self._bases(data)
            return
        if path == "/api/test":
            self._test(data)
            return
        if path == "/api/restore":
            if task_busy(data.get("task_id")):
                self._send(200, {"ok": False, "msg": "Это задание уже выполняется."})
                return
            src = os.path.realpath(data.get("cf") or data.get("dt") or "")
            low = src.lower()
            if not src.startswith("/volume") or not (low.endswith(".dt") or low.endswith(".dt.gz") or low.endswith(".cf") or low.endswith(".cf.gz")) or not os.path.isfile(src):
                self._send(200, {"ok": False, "msg": "Выберите архив .dt.gz или .cf.gz"})
                return
            data["pass"] = fill_secret(data, "pass")
            data["cf"] = src
            if not data.get("platform_id"):
                self._send(200, {"ok": False, "msg": "Выберите платформу 1С"})
                return
            req = os.path.join(VAR, "restore-%s.json" % int(time.time()))
            with open(req, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False)
            subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "backup.py"), "--restore", req], env={"HOME": VAR, "USERPROFILE": VAR, "PATH": os.environ.get("PATH", "")})
            self._send(200, {"ok": True, "msg": "Восстановление запущено. Ход виден в журнале задания."})
            return
        if path == "/api/mkdir":
            self._send(200, make_dir(data.get("path") or "", data.get("name") or ""))
            return
        if path == "/api/platform/delete":
            pid = data.get("id") or ""
            used = [task.get("name") or "Задание" for task in read_tasks() if str(task.get("platform_id")) == str(pid)]
            if used:
                self._send(200, {"ok": False, "msg": "Эта платформа выбрана в задании «%s». Сначала измените задание." % used[0]})
                return
            if not plats.remove(pid):
                self._send(200, {"ok": False, "msg": "Платформа уже удалена"})
                return
            self._send(200, {"ok": True, "msg": "Платформа удалена", "platforms": plats.list_public()})
            return
        self._send(404, {"error": "not found"})

    def _bases(self, data):
        data = dict(data)
        data["pass"] = fill_secret(data, "pass")
        if data.get("cluster_user"):
            data["cluster_pass"] = fill_secret(data, "cluster_pass")
        else:
            data["cluster_pass"] = ""
        req = os.path.join(VAR, "bases-%s.json" % int(time.time() * 1000))
        with open(req, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backup.py")
        try:
            proc = subprocess.run(
                [sys.executable, script, "--bases", req],
                capture_output=True, text=True, timeout=70,
                env={"HOME": VAR, "USERPROFILE": VAR, "PATH": os.environ.get("PATH", "")})
        except subprocess.TimeoutExpired:
            self._send(200, {"ok": False, "msg": "Сервер 1С не ответил за отведённое время.", "bases": []})
            return
        raw = (proc.stdout or "").strip().splitlines()
        parsed = {}
        if raw:
            try:
                parsed = json.loads(raw[-1])
            except Exception:
                parsed = {}
        if not parsed:
            text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
            self._send(200, {"ok": False, "msg": text or "Не удалось получить список баз.", "bases": []})
            return
        self._send(200, parsed)

    def _test(self, data):
        data = dict(data)
        data["pass"] = fill_secret(data, "pass")
        req = os.path.join(VAR, "test-%s.json" % int(time.time()))
        with open(req, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        try:
            proc = subprocess.run(
                [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "backup.py"), "--test", req],
                capture_output=True, text=True, timeout=540,
                env={"HOME": VAR, "USERPROFILE": VAR, "PATH": os.environ.get("PATH", "")})
        except subprocess.TimeoutExpired:
            self._send(200, {"ok": False, "msg": "База не ответила за отведённое время."})
            return
        text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if proc.returncode == 0:
            self._send(200, {"ok": True, "msg": text or "Подключение к базе есть."})
        else:
            self._send(200, {"ok": False, "msg": text or "Не удалось подключиться к базе."})

    def _read_exact(self, count):
        buf = b""
        while len(buf) < count:
            chunk = self.rfile.read(min(1024 * 1024, count - len(buf)))
            if not chunk:
                break
            buf += chunk
        return buf

    def _chunk(self):
        self.close_connection = True
        q = parse_qs(urlparse(self.path).query)
        ident = (q.get("id") or [""])[0]
        try:
            offset = int((q.get("offset") or ["0"])[0])
        except ValueError:
            offset = -1
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        try:
            if length <= 0 or length > CHUNK + 1024:
                self._drain(max(0, length))
                self._send(200, {"ok": False, "msg": "Слишком большая часть файла."})
                return
            blob = self._read_exact(length)
            if len(blob) != length:
                self._send(200, {"ok": False, "msg": "Часть файла оборвалась. Повторите загрузку."})
                return
            self._send(200, write_chunk(ident, offset, blob))
        except OSError as exc:
            if getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT):
                msg = "На томе пакета закончилось место во время записи. Освободите место и начните загрузку ещё раз. Готовые копии баз не удаляются."
            else:
                msg = "Не удалось записать часть файла на том пакета. Начните загрузку ещё раз."
            try:
                self._send(200, {"ok": False, "msg": msg})
            except Exception:
                pass
        except Exception:
            try:
                self._send(200, {"ok": False, "msg": "Сбой приёма файла. Служба продолжает работать, начните загрузку ещё раз."})
            except Exception:
                pass

    def setup(self):
        BaseHTTPRequestHandler.setup(self)
        try:
            self.connection.settimeout(7200)
        except Exception:
            pass

    def _upload_platform(self):
        self.close_connection = True
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        try:
            self.connection.shutdown(socket.SHUT_RD)
        except Exception:
            self._drain(length)
        self._send(200, {"ok": False, "msg": "Обновите окно пакета и загрузите дистрибутив ещё раз: файл передаётся частями и не останавливает службу."})

    def _drain(self, remaining):
        while remaining > 0:
            chunk = self.rfile.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def log_message(self, fmt, *args):
        return


def spawn_steer(user_name):
    if os.geteuid() != 0:
        return
    import signal as signal_mod
    folder = os.path.join(VAR, "run")
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return
    pidfile = os.path.join(folder, "steer.pid")
    try:
        old = int(open(pidfile, encoding="utf-8").read().strip() or "0")
    except Exception:
        old = 0
    if old > 1 and old != os.getpid():
        try:
            os.kill(old, signal_mod.SIGTERM)
        except OSError:
            pass
    try:
        pid = os.fork()
    except OSError:
        return
    if pid != 0:
        sock = os.path.join(folder, "steer.sock")
        for _ in range(50):
            if os.path.exists(sock):
                break
            time.sleep(0.02)
        return
    try:
        os.setsid()
    except OSError:
        pass
    try:
        with open(pidfile, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
    except OSError:
        pass
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, int(signal_mod.SIGTERM))
    except Exception:
        pass
    try:
        _steer_loop(user_name)
    finally:
        os._exit(0)


def _steer_loop(user_name):
    path = os.path.join(VAR, "run", "steer.sock")
    try:
        os.remove(path)
    except OSError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(path)
    except OSError:
        return
    try:
        user = pwd.getpwnam(user_name)
        os.chown(path, 0, user.pw_gid)
        os.chmod(path, 0o660)
    except Exception:
        try:
            os.chmod(path, 0o666)
        except OSError:
            pass
    srv.listen(4)
    srv.settimeout(1.0)
    while True:
        if os.getppid() == 1:
            break
        try:
            conn, _addr = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        try:
            conn.settimeout(30)
            raw = b""
            while b"\n" not in raw and len(raw) < 8000:
                chunk = conn.recv(1024)
                if not chunk:
                    break
                raw += chunk
            try:
                data = json.loads(raw.decode("utf-8").split("\n", 1)[0] or "{}")
            except Exception:
                data = {}
            try:
                ok, msg = jobs.apply_control(data.get("id") or "", data.get("action") or "")
            except Exception as exc:
                ok, msg = False, str(exc)
            try:
                conn.sendall(json.dumps({"ok": bool(ok), "msg": msg or ""}, ensure_ascii=False).encode("utf-8"))
            except OSError:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
    try:
        os.remove(path)
    except OSError:
        pass


def ask_control(task_id, action):
    path = os.path.join(VAR, "run", "steer.sock")
    if os.path.exists(path):
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(7200 if action == "cancel" else 60)
            client.connect(path)
            client.sendall(json.dumps({"id": task_id, "action": action}, ensure_ascii=False).encode("utf-8") + b"\n")
            raw = b""
            while len(raw) < 16000:
                chunk = client.recv(1024)
                if not chunk:
                    break
                raw += chunk
            client.close()
            data = json.loads(raw.decode("utf-8") or "{}")
            return bool(data.get("ok")), data.get("msg") or ""
        except Exception:
            pass
    try:
        return jobs.apply_control(task_id, action)
    except Exception as exc:
        return False, str(exc)


if __name__ == "__main__":
    spawn_steer("OneCBackup")
    drop_root()
    os.makedirs(os.path.join(VAR, "logs"), exist_ok=True)
    threading.Thread(target=scheduler_loop, daemon=True).start()
    try:
        ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
    except Exception as exc:
        log("webui: %s" % exc)
        raise
