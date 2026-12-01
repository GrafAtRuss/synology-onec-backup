#!/usr/bin/env python3
import datetime
import json
import os
import re
import subprocess
import sys
import time

import platform as plats

VAR = "/var/packages/OneCBackup/var"
TARGET = "/var/packages/OneCBackup/target"
TASKS = os.path.join(VAR, "tasks.json")
LOG = os.path.join(VAR, "backup.log")
STATUS = os.path.join(VAR, "status.json")
_log_path = LOG


def task_log_path(task_id):
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id or ""))
    folder = os.path.join(VAR, "logs")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, (safe or "common") + ".log")


def use_log(task_id):
    global _log_path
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
            [binary, "@administrators", "Synology 1C Enterprise Backup", text],
            timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def set_status(**kw):
    data = {
        "running": bool(kw.get("running")),
        "task_id": str(kw.get("task_id") or ""),
        "percent": int(kw.get("percent") or 0),
        "phase": kw.get("phase") or "",
        "message": kw.get("message") or "",
        "updated": time.time(),
    }
    try:
        os.makedirs(VAR, exist_ok=True)
        tmp = STATUS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(tmp, STATUS)
    except Exception:
        pass


def update_task_result(task_id, status, message=""):
    if not task_id or not os.path.isfile(TASKS):
        return
    try:
        with open(TASKS, encoding="utf-8") as handle:
            tasks = json.load(handle)
    except Exception:
        return
    changed = False
    for task in tasks:
        if str(task.get("id")) != str(task_id):
            continue
        task["last_status"] = status
        task["last_message"] = message
        if status in ("ok", "error"):
            task["last_run"] = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
        changed = True
    if not changed:
        return
    tmp = TASKS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(tasks, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, TASKS)


def env_for(binary):
    env = os.environ.copy()
    env["HOME"] = VAR
    env["USERPROFILE"] = VAR
    env["LANG"] = env.get("LANG") or "C.UTF-8"
    folder = os.path.dirname(binary)
    env["LD_LIBRARY_PATH"] = folder + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
    return env


def designer_cmd(task, binary, extra):
    cmd = [binary, "DESIGNER", "/DisableStartupDialogs", "/DisableStartupMessages"]
    kind = task.get("ib_kind") or "server"
    if kind == "file":
        cmd += ["/F", task.get("file_path") or ""]
    else:
        cmd += ["/S", task.get("server") or ""]
    user = task.get("user") or ""
    password = task.get("pass") or ""
    if user:
        cmd += ["/N", user]
    if password != "":
        cmd += ["/P", password]
    cmd += extra
    return cmd


def run_designer(cmd, binary, out_path, timeout, on_tick=None):
    try:
        os.remove(out_path)
    except OSError:
        pass
    proc = subprocess.Popen(
        cmd, cwd=os.path.dirname(binary), env=env_for(binary),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    started = time.time()
    while True:
        code = proc.poll()
        if on_tick:
            on_tick(tail_text(out_path))
        if code is not None:
            return code, tail_text(out_path)
        if time.time() - started > timeout:
            proc.kill()
            return 124, "Превышено время ожидания платформы 1С"
        time.sleep(2)


def tail_text(path, limit=4000):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            data = handle.read()
    except OSError:
        return ""
    return data[-limit:]


def bad_log(text):
    low = (text or "").lower()
    marks = (
        "ошибка", "недостаточно прав", "неверное имя", "аутентификац",
        "не обнаружен", "сервер недоступ", "error", "failed",
    )
    return any(mark in low for mark in marks)


def prefix_of(task):
    raw = task.get("file_prefix") or ("cfg_" + re.sub(r"[^A-Za-z0-9_-]", "", str(task.get("id") or ""))[:24])
    return raw or "cfg"


def rotate(task, folder):
    if task.get("rot_on") is False or not os.path.isdir(folder):
        return
    prefix = prefix_of(task) + "_"
    files = []
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if name.startswith(prefix) and name.endswith(".cf") and os.path.isfile(path):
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
        raise RuntimeError("Платформа 1С не найдена. Откройте «Платформы» и загрузите дистрибутив.")
    if not row.get("compatible"):
        raise RuntimeError("Выбранная платформа собрана для другого процессора и на этом NAS не запускается.")
    return row["bin"]


def backup_task(task):
    binary = require_platform(task)
    folder = task.get("nas_dir") or ""
    if not folder.startswith("/volume"):
        raise RuntimeError("Не выбрана папка на NAS")
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = "%s_%s.cf" % (prefix_of(task), stamp)
    dest = os.path.join(folder, filename)
    out_path = os.path.join(VAR, "designer-%s.out" % re.sub(r"[^A-Za-z0-9_-]", "_", str(task.get("id") or "x")))
    name = task.get("name") or "Задание"
    set_status(running=True, task_id=task.get("id"), percent=8, phase="start", message="Запуск платформы 1С")
    log("Выгрузка конфигурации «%s»" % name)

    def tick(_text):
        set_status(running=True, task_id=task.get("id"), percent=45, phase="dump", message="Выгрузка конфигурации «%s»" % name)

    cmd = designer_cmd(task, binary, ["/DumpCfg", dest, "/Out", out_path])
    code, text = run_designer(cmd, binary, out_path, 14400, tick)
    if code != 0 or not os.path.isfile(dest) or os.path.getsize(dest) < 64:
        if os.path.isfile(dest) and os.path.getsize(dest) < 64:
            os.remove(dest)
        detail = (text or "").strip().splitlines()
        last = detail[-1] if detail else ""
        raise RuntimeError(last or "Платформа 1С не смогла выгрузить конфигурацию")
    log("Копия сохранена: %s" % dest)
    rotate(task, folder)
    set_status(running=False, task_id=task.get("id"), percent=100, phase="done", message="Конфигурация сохранена")


def restore_job(job):
    task_id = job.get("task_id") or ""
    use_log(task_id)
    binary = require_platform(job)
    cf = os.path.realpath(job.get("cf") or "")
    if not cf.startswith("/volume") or not cf.lower().endswith(".cf") or not os.path.isfile(cf):
        raise RuntimeError("Выберите файл конфигурации .cf на томе NAS")
    out_path = os.path.join(VAR, "restore-%s.out" % re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id or "x")))
    name = job.get("name") or "база"
    set_status(running=True, task_id=task_id, percent=10, phase="restore", message="Загрузка конфигурации «%s»" % name)
    log("Загрузка конфигурации из %s" % os.path.basename(cf))

    def tick(_text):
        set_status(running=True, task_id=task_id, percent=55, phase="restore", message="Загрузка конфигурации «%s»" % name)

    cmd = designer_cmd(job, binary, ["/LoadCfg", cf, "/UpdateDBCfg", "/Out", out_path])
    code, text = run_designer(cmd, binary, out_path, 14400, tick)
    if code != 0:
        detail = (text or "").strip().splitlines()
        last = detail[-1] if detail else ""
        raise RuntimeError(last or "Платформа 1С не смогла загрузить конфигурацию")
    log("Конфигурация загружена")
    notify("Конфигурация «%s» загружена" % name)
    set_status(running=False, task_id=task_id, percent=100, phase="done", message="Конфигурация загружена")
    update_task_result(task_id, "ok", "Конфигурация загружена")


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--restore":
        req = sys.argv[2]
        task_id = ""
        try:
            with open(req, encoding="utf-8") as handle:
                job = json.load(handle)
            task_id = job.get("task_id") or ""
            use_log(task_id)
            restore_job(job)
            return 0
        except Exception as exc:
            log("Ошибка загрузки конфигурации: %s" % exc)
            notify("Не удалось загрузить конфигурацию: %s" % exc)
            update_task_result(task_id, "error", "Не удалось загрузить конфигурацию")
            set_status(running=False, task_id=task_id, percent=0, phase="error", message="Не удалось загрузить конфигурацию")
            return 1
        finally:
            try:
                os.remove(req)
            except OSError:
                pass
    if len(sys.argv) > 2 and sys.argv[1] == "--test":
        req = sys.argv[2]
        try:
            with open(req, encoding="utf-8") as handle:
                task = json.load(handle)
            binary = require_platform(task)
            out_path = os.path.join(VAR, "test-connection.out")
            cmd = designer_cmd(task, binary, ["/DumpDBCfg", "/Out", out_path])
            code, text = run_designer(cmd, binary, out_path, 180)
            if code != 0:
                detail = (text or "").strip().splitlines()
                raise RuntimeError(detail[-1] if detail else "Нет подключения к базе")
            line = ""
            for row in (text or "").splitlines():
                if row.strip():
                    line = row.strip()
            print(line or "Подключение есть")
            return 0
        except Exception as exc:
            print(str(exc))
            return 1
        finally:
            try:
                os.remove(req)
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
        log("=== %s ===" % name)
        update_task_result(task.get("id"), "run", "Выполняется")
        try:
            backup_task(task)
        except Exception as exc:
            rc = 1
            log("Ошибка: %s" % exc)
            notify("Задание «%s»: не удалось сохранить конфигурацию" % name)
            update_task_result(task.get("id"), "error", "Готово с ошибками")
            set_status(running=False, task_id=task.get("id"), percent=100, phase="error", message="Не удалось сохранить конфигурацию")
            continue
        notify("Задание «%s»: конфигурация сохранена" % name)
        update_task_result(task.get("id"), "ok", "Готово без ошибок")
    return rc


if __name__ == "__main__":
    sys.exit(main())
