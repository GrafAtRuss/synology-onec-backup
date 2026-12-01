#!/usr/bin/env python3
"""Загрузка дистрибутивов платформы 1С без прав root."""
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile

VAR = "/var/packages/OneCBackup/var"
PLATFORMS = os.path.join(VAR, "platforms")
META = os.path.join(VAR, "platforms.json")
VERSION_RX = re.compile(r"(8\.\d+\.\d+\.\d+)")


def nas_arch():
    machine = os.uname().machine
    if machine in ("aarch64", "arm64"):
        return "aarch64"
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    return machine


def elf_arch(path):
    try:
        with open(path, "rb") as handle:
            hdr = handle.read(20)
    except OSError:
        return ""
    if hdr[:4] != b"\x7fELF" or len(hdr) < 20:
        return ""
    machine = int.from_bytes(hdr[18:20], "little")
    return {62: "x86_64", 183: "aarch64", 40: "arm"}.get(machine, "")


def _read():
    try:
        with open(META, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _write(rows):
    os.makedirs(VAR, exist_ok=True)
    tmp = META + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(rows, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, META)


def public(row):
    return {
        "id": row.get("id") or "",
        "version": row.get("version") or "",
        "arch": row.get("arch") or "",
        "label": row.get("label") or "",
        "compatible": bool(row.get("compatible")),
    }


def list_public():
    rows = []
    for row in _read():
        if row.get("bin") and os.path.isfile(row["bin"]):
            rows.append(public(row))
    return rows


def get(platform_id):
    for row in _read():
        if str(row.get("id")) == str(platform_id or ""):
            return row
    return None


def remove(platform_id):
    row = get(platform_id)
    if not row:
        return False
    folder = row.get("dir") or ""
    root = os.path.realpath(PLATFORMS)
    if folder and os.path.realpath(folder).startswith(root + os.sep):
        shutil.rmtree(folder, ignore_errors=True)
    _write([item for item in _read() if str(item.get("id")) != str(platform_id)])
    return True


def _safe_join(root, name):
    dest = os.path.realpath(os.path.join(root, name))
    root_real = os.path.realpath(root)
    if dest != root_real and not dest.startswith(root_real + os.sep):
        return ""
    return dest


def _extract_tar(path, dest):
    with tarfile.open(path, "r:*") as tar:
        for member in tar.getmembers():
            target = _safe_join(dest, member.name)
            if not target or member.issym() or member.islnk():
                continue
            if member.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            if not member.isfile():
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src = tar.extractfile(member)
            if src is None:
                continue
            with open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            if member.mode & 0o111:
                os.chmod(target, 0o755)


def _extract_zip(path, dest):
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            target = _safe_join(dest, info.filename)
            if not target or info.is_dir():
                if target and info.is_dir():
                    os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


def _extract_deb(path, dest):
    data = open(path, "rb").read()
    if not data.startswith(b"!<arch>\n"):
        raise RuntimeError("Файл .deb повреждён")
    pos = 8
    blobs = {}
    while pos + 60 <= len(data):
        header = data[pos:pos + 60]
        name = header[0:16].decode("ascii", "replace").strip()
        try:
            size = int(header[48:58].decode("ascii").strip() or "0")
        except ValueError:
            break
        pos += 60
        blobs[name] = data[pos:pos + size]
        pos += size + (size % 2)
    payload = None
    payload_name = ""
    for name, blob in blobs.items():
        if name.startswith("data.tar"):
            payload = blob
            payload_name = name
            break
    if payload is None:
        raise RuntimeError("В пакете .deb нет файлов платформы")
    tmp = os.path.join(dest, ".data." + payload_name.replace("/", ""))
    os.makedirs(dest, exist_ok=True)
    with open(tmp, "wb") as handle:
        handle.write(payload)
    try:
        _extract_tar(tmp, dest)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _extract_run(path, dest):
    proc = subprocess.run(
        ["sh", path, "--noexec", "--target", dest],
        capture_output=True, text=True, timeout=900)
    if proc.returncode != 0 and not os.listdir(dest):
        raise RuntimeError("Не удалось раскрыть установщик .run")


def _extract_one(path, dest):
    os.makedirs(dest, exist_ok=True)
    lower = path.lower()
    if lower.endswith(".deb"):
        _extract_deb(path, dest)
    elif lower.endswith(".run"):
        _extract_run(path, dest)
    elif lower.endswith(".zip"):
        _extract_zip(path, dest)
    elif lower.endswith((".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar")):
        _extract_tar(path, dest)
    else:
        raise RuntimeError("Нужен дистрибутив платформы: .run, .deb, .tar.gz или .zip")


def _nested_debs(dest):
    found = []
    for root, _dirs, files in os.walk(dest):
        for name in files:
            if name.lower().endswith(".deb"):
                found.append(os.path.join(root, name))
    for deb in found:
        try:
            _extract_deb(deb, dest)
        except Exception:
            continue


def _find_binary(dest):
    hits = []
    for root, _dirs, files in os.walk(dest):
        if "1cv8" in files:
            path = os.path.join(root, "1cv8")
            if os.path.isfile(path) and os.path.getsize(path) > 1000:
                hits.append(path)
    if not hits:
        return ""
    hits.sort(key=lambda item: (("client" not in item.lower()), len(item)))
    return hits[0]


def _guess_version(binary, original_name):
    for source in (binary, original_name):
        found = VERSION_RX.search(source or "")
        if found:
            return found.group(1)
    return ""


def _find_named(dest, name):
    hits = []
    for root, _dirs, files in os.walk(dest):
        if name in files:
            path = os.path.join(root, name)
            if os.path.isfile(path) and os.path.getsize(path) > 10000:
                hits.append(path)
    return hits


def install(upload_path, original_name):
    stage = tempfile.mkdtemp(prefix="onec-plat-", dir=VAR)
    try:
        try:
            _extract_one(upload_path, stage)
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError("Файл не похож на дистрибутив платформы 1С. Нужен полный setup-full для Linux: .run, .deb, .tar.gz или .zip.")
        binary = _find_binary(stage)
        if not binary:
            _nested_debs(stage)
            binary = _find_binary(stage)
        if not binary:
            raise RuntimeError(
                "В файле нет конфигуратора 1cv8. Тонкий клиент не подходит. "
                "Загрузите полный дистрибутив платформы Linux (setup-full) для этого NAS."
            )
        with open(binary, "rb") as handle:
            magic = handle.read(4)
        if magic[:4] != b"\x7fELF":
            raise RuntimeError("Это не сборка Linux. Нужен полный дистрибутив платформы для Linux, не Windows и не macOS.")
        arch = elf_arch(binary) or ""
        need = nas_arch()
        names = {"x86_64": "64-bit Intel/AMD", "aarch64": "64-bit ARM"}
        if arch != need:
            raise RuntimeError(
                "Эта сборка для %s, а NAS работает на %s. Загрузите полный дистрибутив Linux именно для %s."
                % (names.get(arch, arch or "другой архитектуры"), names.get(need, need), names.get(need, need))
            )
        if os.path.getsize(binary) < 200000:
            raise RuntimeError("Файл 1cv8 слишком мал и не является рабочей платформой.")
        rac_hits = [path for path in _find_named(stage, "rac") if elf_arch(path) == need]
        if not rac_hits:
            raise RuntimeError(
                "Эта сборка не подойдёт: рядом с 1cv8 нет утилиты rac, без неё нельзя показать список баз. "
                "Нужен полный дистрибутив Linux (setup-full), а не тонкий клиент и не отдельная серверная часть."
            )
        version = _guess_version(binary, original_name) or "без-номера"
        ident = "%s-%s" % (version, arch)
        root = os.path.dirname(binary)
        rac_src = rac_hits[0]
        if os.path.dirname(rac_src) != root:
            shutil.copy2(rac_src, os.path.join(root, "rac"))
            os.chmod(os.path.join(root, "rac"), 0o755)
        final = os.path.join(PLATFORMS, ident)
        os.makedirs(PLATFORMS, exist_ok=True)
        if os.path.isdir(final):
            shutil.rmtree(final)
        shutil.move(root, final)
        moved = os.path.join(final, "1cv8")
        rac_final = os.path.join(final, "rac")
        if not os.path.isfile(moved) or not os.path.isfile(rac_final):
            raise RuntimeError("Не удалось подготовить платформу")
        for dirpath, dirnames, filenames in os.walk(final):
            os.chmod(dirpath, 0o755)
            for name in filenames:
                full = os.path.join(dirpath, name)
                if name in ("1cv8", "1cv8c", "1cv8s", "rac") or name.endswith(".so"):
                    try:
                        os.chmod(full, 0o755)
                    except OSError:
                        pass
        arch_name = names.get(arch, arch)
        label = "%s, %s" % (version, arch_name)
        row = {
            "id": ident,
            "version": version,
            "arch": arch,
            "label": label,
            "compatible": True,
            "bin": moved,
            "dir": final,
        }
        rows = [item for item in _read() if item.get("id") != ident]
        rows.append(row)
        rows.sort(key=lambda item: item.get("version") or "")
        _write(rows)
        return row
    finally:
        shutil.rmtree(stage, ignore_errors=True)
