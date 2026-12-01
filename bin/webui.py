#!/usr/bin/env python3
import datetime
import glob
import hashlib
import json
import os
import pwd
import re
import subprocess
import sys
import threading
import time
import fcntl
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
    with open(lock_path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tmp = TASKS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(tasks, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, TASKS)
        fcntl.flock(lock, fcntl.LOCK_UN)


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
        return val
    src = task_by_id(data.get("task_id"))
    if src and src.get(field):
        return src.get(field)
    return val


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
    rx = re.compile(r"^" + re.escape(safe) + r"_(\d{8})_(\d{6})\.dt$")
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
        label = "%s.%s.%s %s:%s" % (ymd[6:8], ymd[4:6], ymd[0:4], hms[0:2], hms[2:4])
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
                done[key] = True
                changed = True
                subprocess.Popen([os.path.join(TARGET, "bin/backup.sh"), str(task.get("id") or "")], env={"HOME": VAR, "USERPROFILE": VAR, "PATH": os.environ.get("PATH", "")})
            if changed:
                keys = list(done)[-200:]
                done = {key: done[key] for key in keys}
                tmp = last_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(done, handle)
                os.replace(tmp, last_file)
        except Exception as exc:
            log("scheduler: %s" % exc)


def masked(task):
    copy = dict(task)
    if copy.get("pass"):
        copy["pass"] = "********"
    return copy


def import_tasks(data):
    folder = os.path.realpath((data or {}).get("dir") or "")
    found = jobs.read_books(folder)
    if not found:
        return {"ok": False, "msg": "В этой папке нет файла задания. Он создаётся сам рядом с копиями .dt, когда задание сохранено."}
    prev = read_tasks()
    by_key = {}
    for task in prev:
        by_key[(task.get("file_prefix") or "", os.path.realpath(task.get("nas_dir") or ""))] = task
    names = {str(task.get("name") or "") for task in prev}
    added = []
    replaced = []
    ready = 0
    for book in found:
        item = dict(book.get("task") or {})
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
    write_tasks(merged)
    for task in replaced + added:
        try:
            jobs.write_task_book(task)
        except Exception:
            pass
    touched = replaced + added
    if len(touched) == 1:
        msg = "Задание «%s» подключено. Готовых копий в папке: %s. Их можно восстанавливать сразу." % (touched[0].get("name"), ready)
    else:
        msg = "Подключено заданий: %s. Готовых копий: %s." % (len(touched), ready)
    return {"ok": True, "msg": msg, "id": touched[0].get("id"), "count": len(touched), "archives": ready}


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
            self._send(200, {"tasks": [masked(task) for task in read_tasks()], "platforms": plats.list_public()})
            return
        if path == "/api/platforms":
            self._send(200, {"platforms": plats.list_public()})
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
            status = {"running": False, "percent": 0, "message": "", "phase": "", "task_id": ""}
            path_status = os.path.join(VAR, "status.json")
            if os.path.isfile(path_status):
                try:
                    with open(path_status, encoding="utf-8") as handle:
                        status.update(json.load(handle))
                except Exception:
                    pass
            self._send(200, status)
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
        if path == "/api/platform":
            self._upload_platform()
            return
        data = self._body()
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
        if path == "/api/backup":
            subprocess.Popen([os.path.join(TARGET, "bin/backup.sh"), str(data.get("id") or "")], env={"HOME": VAR, "USERPROFILE": VAR, "PATH": os.environ.get("PATH", "")})
            self._send(200, {"ok": True, "msg": "Сохранение базы запущено"})
            return
        if path == "/api/bases":
            self._bases(data)
            return
        if path == "/api/test":
            self._test(data)
            return
        if path == "/api/restore":
            src = os.path.realpath(data.get("cf") or data.get("dt") or "")
            if not src.startswith("/volume") or not src.lower().endswith(".dt") or not os.path.isfile(src):
                self._send(200, {"ok": False, "msg": "Выберите копию базы"})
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
                capture_output=True, text=True, timeout=200,
                env={"HOME": VAR, "USERPROFILE": VAR, "PATH": os.environ.get("PATH", "")})
        except subprocess.TimeoutExpired:
            self._send(200, {"ok": False, "msg": "База не ответила за отведённое время."})
            return
        text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if proc.returncode == 0:
            self._send(200, {"ok": True, "msg": text or "Подключение к базе есть."})
        else:
            self._send(200, {"ok": False, "msg": text or "Не удалось подключиться к базе."})

    def _upload_platform(self):
        ctype = self.headers.get("Content-Type") or ""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype)
        if not match or length <= 0 or length > 2800 * 1024 * 1024:
            self._send(200, {"ok": False, "msg": "Выберите файл дистрибутива платформы 1С. Размер — до 2,5 ГБ."})
            return
        boundary = (match.group(1) or match.group(2) or "").strip().encode()
        delim = b"\r\n--" + boundary
        remaining = length
        buf = b""
        while b"\r\n\r\n" not in buf and remaining > 0 and len(buf) < 1024 * 256:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            buf += chunk
        sep = buf.find(b"\r\n\r\n")
        if sep < 0:
            self._drain(remaining)
            self._send(200, {"ok": False, "msg": "Не удалось принять файл."})
            return
        header = buf[:sep].decode("latin1", "replace")
        found = re.search(r'filename="([^"]*)"', header)
        filename = os.path.basename(found.group(1) if found else "platform.bin") or "platform.bin"
        os.makedirs(INCOMING, exist_ok=True)
        safe = re.sub(r"[^0-9A-Za-z._-]+", "_", filename)[-80:] or "platform.bin"
        dest = os.path.join(INCOMING, "%s-%s" % (int(time.time()), safe))
        data = buf[sep + 4:]
        try:
            with open(dest, "wb") as out:
                while True:
                    idx = data.find(delim)
                    if idx >= 0:
                        out.write(data[:idx])
                        self._drain(remaining)
                        break
                    keep = len(delim) + 8
                    if len(data) > keep:
                        out.write(data[:-keep])
                        data = data[-keep:]
                    if remaining <= 0:
                        out.write(data.split(b"\r\n--")[0])
                        break
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        out.write(data.split(b"\r\n--")[0])
                        break
                    remaining -= len(chunk)
                    data += chunk
            row = plats.install(dest, filename)
        except Exception as exc:
            self._send(200, {"ok": False, "msg": "Не удалось подготовить платформу. %s" % exc})
            return
        finally:
            try:
                os.remove(dest)
            except OSError:
                pass
        if row.get("compatible"):
            msg = "Платформа %s готова. Её можно выбирать в заданиях." % row.get("label")
        else:
            msg = "Эта сборка не подходит для этого NAS."
        self._send(200, {"ok": bool(row.get("compatible")), "msg": msg, "platforms": plats.list_public()})

    def _drain(self, remaining):
        while remaining > 0:
            chunk = self.rfile.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    drop_root()
    os.makedirs(os.path.join(VAR, "logs"), exist_ok=True)
    threading.Thread(target=scheduler_loop, daemon=True).start()
    try:
        ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
    except Exception as exc:
        log("webui: %s" % exc)
        raise
