#!/usr/bin/env python3
"""Прокси nginx DSM и пункт справки. Пишет конфиг только от root."""
import json
import os
import pwd
import re
import shutil
import subprocess

TARGET = "/var/packages/OneCBackup/target"
LOG = "/var/packages/OneCBackup/var/nginx.log"
SNIPPET_NAME = "dsm.OneCBackup.conf"
LOCATION = "location ^~ /webman/3rdparty/OneCBackup/api/"


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(str(msg).rstrip() + "\n")
        if os.geteuid() == 0:
            try:
                user = pwd.getpwnam("OneCBackup")
                os.chown(LOG, user.pw_uid, user.pw_gid)
            except Exception:
                pass
    except OSError:
        pass


def nginx_bin():
    for path in ("/usr/sbin/nginx", "/usr/bin/nginx", "/usr/syno/sbin/nginx"):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return "nginx"


def run(cmd):
    try:
        return subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90, cwd="/"
        )
    except Exception as exc:
        log("cmd %s: %s" % (cmd[0] if cmd else "?", exc))
        return None


def master_argv():
    try:
        pids = os.listdir("/proc")
    except OSError:
        return []
    for pid in pids:
        if not pid.isdigit():
            continue
        try:
            raw = open("/proc/%s/cmdline" % pid, "rb").read().split(b"\0")
        except OSError:
            continue
        parts = [part.decode("utf-8", "replace") for part in raw if part]
        blob = " ".join(parts)
        if "nginx" not in blob or "master" not in blob:
            continue
        for index, part in enumerate(parts):
            if part == "nginx" or part.endswith("/nginx"):
                return parts[index:]
    return []


def nginx_prefix(argv):
    if "-p" in argv:
        index = argv.index("-p")
        if index + 1 < len(argv):
            return argv[index + 1]
    proc = run([nginx_bin(), "-V"])
    text = proc.stdout.decode("utf-8", "replace") if proc and proc.stdout else ""
    match = re.search(r"--prefix=(\S+)", text)
    if match:
        return match.group(1)
    if os.path.isdir("/usr/local/etc/nginx"):
        return "/usr/local/etc/nginx"
    return "/etc/nginx"


def nginx_cmd(flag):
    argv = master_argv()
    cmd = [nginx_bin(), flag]
    for opt in ("-c", "-p"):
        if opt in argv:
            index = argv.index(opt)
            if index + 1 < len(argv):
                cmd.extend([opt, argv[index + 1]])
    return cmd, argv


def nginx_dump():
    cmd, argv = nginx_cmd("-T")
    proc = run(cmd)
    text = proc.stdout.decode("utf-8", "replace") if proc and proc.stdout else ""
    if proc is None or proc.returncode != 0 or "server" not in text:
        proc = run([nginx_bin(), "-T"])
        text = proc.stdout.decode("utf-8", "replace") if proc and proc.stdout else text
    return text, argv


def nginx_ok():
    cmd, _argv = nginx_cmd("-t")
    proc = run(cmd)
    if proc and proc.returncode == 0:
        return True
    proc = run([nginx_bin(), "-t"])
    if proc and proc.returncode == 0:
        return True
    out = b""
    if proc and proc.stdout:
        out = proc.stdout
    log("nginx -t failed: %s" % out.decode("utf-8", "replace")[-500:])
    return False


def include_dirs(dump, prefix):
    found = []
    for match in re.finditer(r"include\s+([^;]+);", dump):
        pattern = match.group(1).strip().strip("\"'")
        if "dsm." not in pattern:
            continue
        if not os.path.isabs(pattern):
            pattern = os.path.join(prefix, pattern)
        folder = os.path.dirname(pattern)
        if folder and folder not in found and os.path.isdir(folder):
            found.append(folder)
    return found


def snippet_text():
    path = os.path.join(TARGET, "ui", "dsm.nginx.conf")
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        text = ""
    if "proxy_pass" not in text:
        text = (
            "%s {\n"
            "    proxy_pass http://127.0.0.1:8089/;\n"
            "    proxy_http_version 1.1;\n"
            "    proxy_read_timeout 7200s;\n"
            "    proxy_send_timeout 7200s;\n"
            "    proxy_request_buffering off;\n"
            "    proxy_buffering off;\n"
            "    proxy_max_temp_file_size 0;\n"
            "    client_max_body_size 128m;\n"
            "    client_body_timeout 7200s;\n"
            "    proxy_set_header Host $host;\n"
            "    proxy_set_header X-Real-IP $remote_addr;\n"
            "    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
            "    proxy_set_header X-Forwarded-Proto $scheme;\n"
            "}\n" % LOCATION
        )
    return text if text.endswith("\n") else text + "\n"


def other_snippets(folders):
    found = []
    for folder in folders:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if name == SNIPPET_NAME or not name.startswith("dsm.") or not name.endswith(".conf"):
                continue
            path = os.path.join(folder, name)
            try:
                body = open(path, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            if "OneCBackup/api/" in body:
                found.append(path)
    return found


def remove_ours(folders):
    for folder in folders:
        path = os.path.join(folder, SNIPPET_NAME)
        if os.path.isfile(path):
            try:
                os.remove(path)
                log("removed %s" % path)
            except OSError as exc:
                log("remove %s: %s" % (path, exc))


def reload_nginx():
    binary = nginx_bin()
    for cmd in (
        ["/usr/syno/bin/synow3tool", "--nginx=reload"],
        ["/usr/syno/bin/synosystemctl", "reload", "nginx"],
        ["/bin/systemctl", "reload", "nginx"],
        ["/usr/bin/systemctl", "reload", "nginx"],
        [binary, "-s", "reload"],
    ):
        if cmd[0] != binary and not (os.path.isfile(cmd[0]) and os.access(cmd[0], os.X_OK)):
            continue
        proc = run(cmd)
        if proc is not None and proc.returncode == 0:
            log("reloaded %s" % " ".join(cmd))
            return True
        if proc and proc.stdout:
            log("reload %s: %s" % (" ".join(cmd), proc.stdout.decode("utf-8", "replace")[-200:]))
    log("nginx reload failed")
    return False


def install_nginx():
    if os.geteuid() != 0:
        log("nginx skipped, euid %s (нужен root в privilege)" % os.geteuid())
        return
    text = snippet_text()
    dump, argv = nginx_dump()
    prefix = nginx_prefix(argv)
    folders = include_dirs(dump, prefix)
    log("nginx prefix %s dirs %s" % (prefix, ",".join(folders) or "-"))
    if not folders:
        for folder in (
            "/usr/local/etc/nginx/conf.d",
            "/usr/syno/share/nginx/conf.d",
            "/etc/nginx/conf.d",
        ):
            if os.path.isdir(folder):
                folders.append(folder)
        log("nginx fallback %s" % ",".join(folders))
    others = other_snippets(folders)
    live = LOCATION in dump and "127.0.0.1:8089" in dump
    if others:
        remove_ours(folders)
        log("official nginx %s" % others[0])
        if not live and nginx_ok():
            reload_nginx()
        return
    if live:
        log("location already live")
        return
    placed = ""
    for folder in folders:
        path = os.path.join(folder, SNIPPET_NAME)
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError as exc:
            log("write %s: %s" % (path, exc))
            continue
        if nginx_ok():
            placed = path
            log("snippet %s" % path)
            break
        try:
            os.remove(path)
        except OSError:
            pass
        log("rejected %s" % path)
    if placed:
        reload_nginx()
    else:
        log("snippet was not accepted")


def install_webapi():
    src = os.path.join(TARGET, "webapi", "SYNO.OneCBackup.lib")
    dest = "/usr/syno/synoman/webapi/SYNO.OneCBackup.lib"
    if not os.path.isfile(src):
        return
    try:
        shutil.copyfile(src, dest)
        log("webapi copied")
    except OSError as exc:
        log("webapi: %s" % exc)


def copy_help_files():
    ui = os.path.join(TARGET, "ui", "help")
    for lang in ("rus", "enu"):
        src_dir = os.path.join(ui, lang)
        if not os.path.isdir(src_dir):
            continue
        dest_dir = "/usr/syno/synoman/webman/help/%s/OneCBackup" % lang
        try:
            os.makedirs(dest_dir, exist_ok=True)
            for name in os.listdir(src_dir):
                src = os.path.join(src_dir, name)
                if os.path.isfile(src) and name.endswith(".html"):
                    shutil.copyfile(src, os.path.join(dest_dir, name))
            log("help files %s" % dest_dir)
        except OSError as exc:
            log("help files %s: %s" % (lang, exc))


def hyper_strings(item):
    return [
        value for value in item.values()
        if isinstance(value, str) and ("HyperBackup" in value or "Hyper Backup" in value)
    ]


def find_hyper_list(obj):
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict) and hyper_strings(item):
                return obj, item
        for item in obj:
            found = find_hyper_list(item)
            if found:
                return found
    elif isinstance(obj, dict):
        for value in obj.values():
            found = find_hyper_list(value)
            if found:
                return found
    return None


def help_node(sample):
    node = {}
    for key, value in sample.items():
        if isinstance(value, (dict, list)):
            node[key] = [] if key in ("children", "nodes", "toc", "items", "leaf") else value
        else:
            node[key] = value
    title = "Synology 1C Enterprise Backup"
    href = "OneCBackup/index.html"
    for key, value in list(node.items()):
        if not isinstance(value, str):
            continue
        if "HyperBackup" in value or "Hyper Backup" in value:
            if value.endswith(".html") or "/" in value:
                node[key] = href
            else:
                node[key] = title
    node["app"] = "SYNO.SDS._ThirdParty.App.OneCBackup"
    return node


def patch_help_trees():
    roots = (
        "/usr/syno/synoman/webman/help",
        "/usr/syno/synoman/webman/modules/HelpBrowser",
    )
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if not name.endswith((".conf", ".json")):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    size = os.path.getsize(path)
                    if size > 4000000 or size < 20:
                        continue
                    text = open(path, encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                if "OneCBackup/index.html" in text:
                    continue
                if "HyperBackup" not in text and "Hyper Backup" not in text:
                    continue
                try:
                    data = json.loads(text)
                except Exception:
                    continue
                found = find_hyper_list(data)
                if not found:
                    continue
                items, sample = found
                items.append(help_node(sample))
                backup = path + ".onecbak"
                try:
                    if not os.path.exists(backup):
                        shutil.copy2(path, backup)
                    with open(path, "w", encoding="utf-8") as handle:
                        json.dump(data, handle, ensure_ascii=False, indent=2)
                        handle.write("\n")
                    json.loads(open(path, encoding="utf-8").read())
                    log("help toc patched %s" % path)
                except Exception as exc:
                    log("help toc write %s: %s" % (path, exc))
                    if os.path.exists(backup):
                        shutil.copy2(backup, path)


def install_help():
    if os.geteuid() != 0:
        log("help skipped, euid %s" % os.geteuid())
        return
    copy_help_files()
    helptoc = os.path.join(TARGET, "ui", "helptoc.conf")
    index = os.path.join(TARGET, "indexdb", "helpindexdb")
    try:
        os.makedirs(index, exist_ok=True)
    except OSError as exc:
        log("indexdb: %s" % exc)
    for binary in ("/usr/syno/bin/pkgindexer_add", "/usr/syno/sbin/pkgindexer_add"):
        if os.path.isfile(binary) and os.access(binary, os.X_OK) and os.path.isfile(helptoc):
            proc = run([binary, helptoc, index])
            out = proc.stdout.decode("utf-8", "replace")[-300:] if proc and proc.stdout else ""
            log("indexer %s -> %s %s" % (binary, None if proc is None else proc.returncode, out))
            if proc and proc.returncode != 0:
                proc = run([binary, helptoc])
                out = proc.stdout.decode("utf-8", "replace")[-300:] if proc and proc.stdout else ""
                log("indexer one-arg -> %s %s" % (None if proc is None else proc.returncode, out))
            break
    else:
        log("pkgindexer_add missing")
    patch_help_trees()


def main():
    log("hooks euid=%s" % os.geteuid())
    install_help()
    install_nginx()
    install_webapi()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log("hook error: %s" % exc)
        raise
