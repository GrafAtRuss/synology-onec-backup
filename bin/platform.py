#!/usr/bin/env python3
"""Загрузка дистрибутивов платформы 1С без прав root.

Официальный файл с сайта 1С — это zip, внутри которого установщик
setup-full-….run (InstallBuilder), а не готовая папка с 1cv8.
Старые поставки — набор .deb/.rpm в tar.gz. Пакет раскрывает все эти виды сам.
"""
import ctypes
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile

VAR = "/var/packages/OneCBackup/var"
PLATFORMS = os.path.join(VAR, "platforms")
META = os.path.join(VAR, "platforms.json")
VERSION_RX = re.compile(r"(8\.\d+\.\d+\.\d+)")
NAMES = {"x86_64": "64-bit Intel/AMD", "aarch64": "64-bit ARM", "i386": "32-bit Intel"}


def nas_arch():
    machine = os.uname().machine
    if machine in ("aarch64", "arm64"):
        return "aarch64"
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    if machine in ("i386", "i686"):
        return "i386"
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
    return {62: "x86_64", 183: "aarch64", 3: "i386", 40: "arm"}.get(machine, "")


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
    name = (name or "").replace("\\", "/").lstrip("/")
    if not name or name.startswith("../") or "/../" in ("/" + name):
        return ""
    dest = os.path.normpath(os.path.join(root, name))
    root_real = os.path.realpath(root)
    dest_parent = os.path.realpath(os.path.dirname(dest))
    if dest_parent != root_real and not dest_parent.startswith(root_real + os.sep):
        if os.path.realpath(dest) != root_real:
            return ""
    return dest


def _tick(progress, pct, message):
    if not progress:
        return
    try:
        progress(int(pct), message)
    except Exception:
        pass


def _drop_cache(path):
    if not hasattr(os, "posix_fadvise"):
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except OSError:
        pass
    finally:
        os.close(fd)


def _place_link(dest, target, linkname):
    if not linkname or linkname.startswith("/") or linkname.startswith("\\"):
        return
    parts = linkname.replace("\\", "/").split("/")
    if any(part == ".." for part in parts):
        return
    try:
        if os.path.lexists(target):
            os.remove(target)
        os.symlink(linkname, target)
    except OSError:
        pass


def _write_file(target, src, mode):
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as out:
        shutil.copyfileobj(src, out, 1024 * 1024)
    _drop_cache(target)
    if mode & 0o111:
        os.chmod(target, 0o755)


def _extract_tar(path, dest, progress=None):
    with tarfile.open(path, "r:*") as tar:
        members = []
        for member in tar.getmembers():
            target = _safe_join(dest, member.name)
            if not target:
                continue
            members.append((member, target))
        files = [item for item in members if item[0].isfile()]
        total = sum(member.size for member, _target in files) or 1
        done = 0
        last = -1
        for member, target in members:
            if member.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            if member.isfile():
                src = tar.extractfile(member)
                if src is None:
                    continue
                _write_file(target, src, member.mode)
                done += member.size
                pct = 8 + int(42 * done / total)
                if pct != last:
                    last = pct
                    _tick(progress, pct, "Распаковка дистрибутива")
        for member, target in members:
            if member.issym():
                os.makedirs(os.path.dirname(target), exist_ok=True)
                _place_link(dest, target, member.linkname or "")
            elif member.islnk():
                source = _safe_join(dest, member.linkname or "")
                if source and os.path.isfile(source):
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    shutil.copy2(source, target)


def _extract_zip(path, dest, progress=None):
    with zipfile.ZipFile(path) as archive:
        infos = [info for info in archive.infolist() if _safe_join(dest, info.filename)]
        total = sum(info.file_size for info in infos if not info.is_dir()) or 1
        done = 0
        last = -1
        for info in infos:
            target = _safe_join(dest, info.filename)
            if not target:
                continue
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            _drop_cache(target)
            unix = (info.external_attr >> 16) & 0o777
            if unix & 0o111:
                os.chmod(target, 0o755)
            done += info.file_size
            pct = 8 + int(42 * done / total)
            if pct != last:
                last = pct
                _tick(progress, pct, "Распаковка дистрибутива")


def _zstd_to_file(src_path, dst_path):
    import ctypes
    lib = ctypes.CDLL("libzstd.so.1")
    lib.ZSTD_createDCtx.restype = ctypes.c_void_p
    lib.ZSTD_freeDCtx.argtypes = [ctypes.c_void_p]
    lib.ZSTD_freeDCtx.restype = ctypes.c_size_t
    lib.ZSTD_decompressStream.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    lib.ZSTD_decompressStream.restype = ctypes.c_size_t
    lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
    lib.ZSTD_isError.restype = ctypes.c_uint
    lib.ZSTD_DStreamInSize.restype = ctypes.c_size_t
    lib.ZSTD_DStreamOutSize.restype = ctypes.c_size_t

    class InBuf(ctypes.Structure):
        _fields_ = [("src", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]

    class OutBuf(ctypes.Structure):
        _fields_ = [("dst", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]

    ctx = lib.ZSTD_createDCtx()
    if not ctx:
        raise RuntimeError("На NAS нет распаковки zstd")
    try:
        in_size = max(int(lib.ZSTD_DStreamInSize() or 0), 1024 * 128)
        out_size = max(int(lib.ZSTD_DStreamOutSize() or 0), 1024 * 256)
        in_buf = ctypes.create_string_buffer(in_size)
        out_buf = ctypes.create_string_buffer(out_size)
        with open(src_path, "rb") as src, open(dst_path, "wb") as dst:
            while True:
                blob = src.read(in_size)
                if not blob:
                    break
                in_buf.value = blob
                inn = InBuf(ctypes.addressof(in_buf), len(blob), 0)
                while inn.pos < inn.size:
                    out = OutBuf(ctypes.addressof(out_buf), out_size, 0)
                    code = lib.ZSTD_decompressStream(ctx, ctypes.byref(out), ctypes.byref(inn))
                    if lib.ZSTD_isError(code):
                        raise RuntimeError("Архив zstd повреждён")
                    if out.pos:
                        dst.write(out_buf.raw[:out.pos])
    finally:
        lib.ZSTD_freeDCtx(ctx)


def _open_tar_stream(path):
    lower = path.lower()
    if lower.endswith(".zst"):
        raw = path + ".tar"
        _zstd_to_file(path, raw)
        return tarfile.open(raw, "r:*"), raw
    return tarfile.open(path, "r:*"), ""


def _extract_deb(path, dest, progress=None):
    with open(path, "rb") as handle:
        magic = handle.read(8)
        if magic != b"!<arch>\n":
            raise RuntimeError("Файл .deb повреждён")
        payload_name = ""
        payload_pos = 0
        payload_size = 0
        while True:
            header = handle.read(60)
            if len(header) < 60:
                break
            name = header[0:16].decode("ascii", "replace").strip()
            try:
                size = int(header[48:58].decode("ascii").strip() or "0")
            except ValueError:
                break
            start = handle.tell()
            if name.startswith("data.tar"):
                payload_name = name
                payload_pos = start
                payload_size = size
                break
            handle.seek(size + (size % 2), os.SEEK_CUR)
        if not payload_name:
            raise RuntimeError("В пакете .deb нет файлов платформы")
        tmp = os.path.join(dest, ".data." + re.sub(r"[^0-9A-Za-z.]+", "_", payload_name))
        os.makedirs(dest, exist_ok=True)
        handle.seek(payload_pos)
        left = payload_size
        with open(tmp, "wb") as out:
            while left > 0:
                blob = handle.read(min(1024 * 1024, left))
                if not blob:
                    break
                out.write(blob)
                left -= len(blob)
    tar = None
    extra = ""
    try:
        tar, extra = _open_tar_stream(tmp)
        _extract_open_tar(tar, dest, progress)
    finally:
        if tar is not None:
            tar.close()
        for item in (tmp, extra):
            if item:
                try:
                    os.remove(item)
                except OSError:
                    pass


def _extract_open_tar(tar, dest, progress=None):
    members = []
    for member in tar.getmembers():
        target = _safe_join(dest, member.name)
        if target:
            members.append((member, target))
    files = [item for item in members if item[0].isfile()]
    total = sum(member.size for member, _target in files) or 1
    done = 0
    last = -1
    for member, target in members:
        if member.isdir():
            os.makedirs(target, exist_ok=True)
        elif member.isfile():
            src = tar.extractfile(member)
            if src is None:
                continue
            _write_file(target, src, member.mode)
            done += member.size
            pct = 20 + int(40 * done / total)
            if pct != last:
                last = pct
                _tick(progress, pct, "Распаковка пакетов платформы")
    for member, target in members:
        if member.issym():
            os.makedirs(os.path.dirname(target), exist_ok=True)
            _place_link(dest, target, member.linkname or "")
        elif member.islnk():
            source = _safe_join(dest, member.linkname or "")
            if source and os.path.isfile(source):
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(source, target)


def _read_rpm_header(handle):
    start = handle.tell()
    magic = handle.read(8)
    if magic != b"\x8e\xad\xe8\x01\x00\x00\x00\x00":
        raise RuntimeError("Пакет .rpm повреждён")
    nindex, hsize = struct.unpack(">II", handle.read(8))
    if nindex > 100000 or hsize > 64 * 1024 * 1024:
        raise RuntimeError("Пакет .rpm повреждён")
    index = handle.read(nindex * 16)
    store = handle.read(hsize)
    end = handle.tell()
    handle.seek((8 - ((end - start) % 8)) % 8, os.SEEK_CUR)
    found = {}
    for i in range(nindex):
        tag, typ, offset, _count = struct.unpack(">IIII", index[i * 16:(i + 1) * 16])
        if typ in (6, 8, 9) and offset < len(store):
            found[tag] = store[offset:].split(b"\x00", 1)[0].decode("utf-8", "replace")
    return found


def _extract_cpio(path, dest):
    with open(path, "rb") as handle:
        while True:
            magic = handle.read(6)
            if not magic:
                break
            if magic not in (b"070701", b"070702"):
                raise RuntimeError("В пакете .rpm нестандартный архив")
            fields = [int(handle.read(8), 16) for _ in range(13)]
            mode, filesize, namesize = fields[1], fields[6], fields[11]
            name = handle.read(namesize).split(b"\x00", 1)[0].decode("utf-8", "replace")
            handle.read((4 - ((110 + namesize) % 4)) % 4)
            data = handle.read(filesize)
            handle.read((4 - (filesize % 4)) % 4)
            if name in ("TRAILER!!!", "TRAILER!!"):
                break
            target = _safe_join(dest, name)
            if not target or name in (".", "./"):
                if target:
                    os.makedirs(target, exist_ok=True)
                continue
            kind = mode & 0o170000
            if kind == 0o040000:
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if kind == 0o120000:
                _place_link(dest, target, data.split(b"\x00", 1)[0].decode("utf-8", "replace"))
                continue
            with open(target, "wb") as out:
                out.write(data)
            if mode & 0o111:
                os.chmod(target, 0o755)


def _extract_rpm(path, dest, progress=None):
    _tick(progress, 18, "Распаковка пакета rpm")
    tmp_payload = os.path.join(dest, ".rpm-payload")
    tmp_cpio = os.path.join(dest, ".rpm-cpio")
    os.makedirs(dest, exist_ok=True)
    try:
        with open(path, "rb") as handle:
            lead = handle.read(96)
            if lead[:4] != b"\xed\xab\xee\xdb":
                raise RuntimeError("Файл .rpm повреждён")
            _read_rpm_header(handle)
            main = _read_rpm_header(handle)
            comp = (main.get(1125) or "gzip").lower()
            with open(tmp_payload, "wb") as out:
                shutil.copyfileobj(handle, out, 1024 * 1024)
        if comp in ("gzip", "gz"):
            import gzip
            with gzip.open(tmp_payload, "rb") as src, open(tmp_cpio, "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
        elif comp in ("xz", "lzma"):
            import lzma
            with lzma.open(tmp_payload, "rb") as src, open(tmp_cpio, "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
        elif comp in ("zstd", "zst"):
            _zstd_to_file(tmp_payload, tmp_cpio)
        else:
            shutil.copyfile(tmp_payload, tmp_cpio)
        _extract_cpio(tmp_cpio, dest)
    finally:
        for item in (tmp_payload, tmp_cpio):
            try:
                os.remove(item)
            except OSError:
                pass


def _arch_from_name(path):
    name = os.path.basename(path).lower()
    if "aarch64" in name or "arm64" in name:
        return "aarch64"
    if "x86_64" in name or "amd64" in name:
        return "x86_64"
    if re.search(r"(^|[^a-z0-9])(i[3-6]86|x86)([^a-z0-9]|$)", name) and "x86_64" not in name:
        return "i386"
    return ""


def _head(path, size=400000):
    try:
        with open(path, "rb") as handle:
            return handle.read(size)
    except OSError:
        return b""


def _run_kind(path):
    head = _head(path)
    if b"Makeself" in head or b"MAKESELF" in head:
        return "makeself"
    return "installbuilder"


def _reject_arch(found):
    need = nas_arch()
    if not found or found == need:
        return
    raise RuntimeError(
        "Эта сборка для %s, а NAS работает на %s. Загрузите полный дистрибутив Linux именно для %s."
        % (NAMES.get(found, found), NAMES.get(need, need), NAMES.get(need, need))
    )


def _extract_makeself(path, dest, progress=None):
    _tick(progress, 12, "Распаковка установщика")
    os.chmod(path, 0o755)
    proc = subprocess.run(
        ["/bin/sh", path, "--noexec", "--target", dest],
        capture_output=True, text=True, timeout=1800)
    if proc.returncode != 0 and not os.listdir(dest):
        raise RuntimeError("Не удалось раскрыть установщик .run")


def _unshare_bin():
    for cand in ("/usr/bin/unshare", "/bin/unshare", shutil.which("unshare") or ""):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def _fakeroot_so():
    name = "fakeroot-%s.so" % nas_arch()
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
    if os.path.isfile(path):
        return path
    return ""


def _watch_growth(folder, progress, stop):
    while not stop.wait(1.2):
        total = 0
        for root, _dirs, files in os.walk(folder):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
        pct = 22 + min(48, int(total / (20 * 1024 * 1024)))
        _tick(progress, pct, "Распаковка платформы")


_NS_HELPER = r"""
import ctypes, os, sys
libc = ctypes.CDLL("libc.so.6", use_errno=True)
CLONE_NEWUSER = 0x10000000
CLONE_NEWNS = 0x00020000
MS_BIND = 4096
MS_REC = 16384
MS_PRIVATE = 1 << 18

def die(code, msg):
    err = ctypes.get_errno()
    sys.stderr.write("%s: %s\n" % (msg, os.strerror(err) if err else "ошибка"))
    os._exit(code)

def under(path, root):
    path = os.path.abspath(path)
    root = os.path.abspath(root)
    return path == root or path.startswith(root + os.sep)

def bind(src, dst):
    os.makedirs(src, exist_ok=True)
    if not os.path.isdir(dst):
        return
    if libc.mount(src.encode(), dst.encode(), None, MS_BIND, None) != 0:
        sys.stderr.write("mount %s: %s\n" % (dst, os.strerror(ctypes.get_errno())))

dest, script, inst, so = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
uid, gid = os.geteuid(), os.getegid()
if libc.unshare(CLONE_NEWUSER) != 0:
    die(40, "unshare-user")
try:
    open("/proc/self/setgroups", "w").write("deny")
except OSError as exc:
    sys.stderr.write("setgroups: %s\n" % exc)
    os._exit(41)
try:
    open("/proc/self/uid_map", "w").write("0 %d 1\n" % uid)
    open("/proc/self/gid_map", "w").write("0 %d 1\n" % gid)
except OSError as exc:
    sys.stderr.write("uid_map: %s\n" % exc)
    os._exit(42)
if libc.unshare(CLONE_NEWNS) != 0:
    die(43, "unshare-mount")
libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p]
libc.mount.restype = ctypes.c_int
if libc.mount(None, b"/", None, MS_REC | MS_PRIVATE, None) != 0:
    die(44, "mount-private")
opt = os.path.join(dest, "rootopt")
os.makedirs(opt, exist_ok=True)
if libc.mount(opt.encode(), b"/opt", None, MS_BIND, None) != 0:
    die(44, "mount-opt")
keeps = (script, inst, dest)
if not any(under(item, "/tmp") for item in keeps):
    bind(os.path.join(dest, "faketmp"), "/tmp")
if not any(under(item, "/usr/local") for item in keeps):
    bind(os.path.join(dest, "fakeusr"), "/usr/local")
os.environ["HOME"] = dest
os.environ["TMPDIR"] = os.path.join(dest, "work")
os.environ["TEMP"] = os.environ["TMPDIR"]
os.environ["TMP"] = os.environ["TMPDIR"]
if so:
    os.environ["ONEC_FAKE_ROOT"] = dest
    os.environ["ONEC_KEEP"] = inst
    os.environ["LD_PRELOAD"] = so
os.chdir(os.path.join(dest, "work"))
try:
    os.execv("/bin/sh", ["/bin/sh", script, dest, inst])
except OSError as exc:
    sys.stderr.write("exec: %s\n" % exc)
    os._exit(45)
"""


def _installer_script(dest):
    script = os.path.join(dest, "run-install.sh")
    with open(script, "w", encoding="utf-8") as handle:
        handle.write("""#!/bin/sh
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
DEST="$1"
INST="$2"
mkdir -p "$DEST/rootopt" "$DEST/etc-copy" "$DEST/work" "$DEST/logs"
cd "$DEST/work" || exit 44
chmod 755 "$INST" 2>/dev/null || true
run() {
  "$INST" "$@" >>"$DEST/logs/installer.log" 2>&1
  echo "exit:$?" >>"$DEST/logs/installer.log"
}
run --mode unattended --unattendedmodeui none \
  --enable-components client_full,server,server_admin,ru
if ! find "$DEST" -type f -name 1cv8 2>/dev/null | grep -q .; then
  run --mode unattended --unattendedmodeui none --enable-components client_full,server_admin,ru
fi
exit 0
""")
    os.chmod(script, 0o755)
    return script


def _note(dest, text):
    try:
        os.makedirs(os.path.join(dest, "logs"), exist_ok=True)
        with open(os.path.join(dest, "logs", "wrapper.log"), "a", encoding="utf-8") as handle:
            handle.write(text)
            if not text.endswith("\n"):
                handle.write("\n")
    except OSError:
        pass


def _isolate_env(dest, keep=""):
    env = os.environ.copy()
    env["HOME"] = dest
    env["TMPDIR"] = os.path.join(dest, "work")
    env["TEMP"] = env["TMPDIR"]
    env["TMP"] = env["TMPDIR"]
    so = _fakeroot_so()
    if so:
        env["ONEC_FAKE_ROOT"] = dest
        env["LD_PRELOAD"] = so
        if keep:
            env["ONEC_KEEP"] = keep
    return env


def _run_logged(cmd, dest, env, progress):
    stop = threading.Event()
    watcher = threading.Thread(target=_watch_growth, args=(dest, progress, stop), daemon=True)
    watcher.start()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=3600, env=env,
            cwd=os.path.join(dest, "work"))
    finally:
        stop.set()
    _note(dest, "cmd:%s\n%s\n%s\ncode:%s" % (
        " ".join(cmd[:6]), (proc.stdout or "")[-2000:], (proc.stderr or "")[-2000:], proc.returncode))
    return proc.returncode


def _launch_namespace(dest, script, inst, progress):
    py = sys.executable or "python3"
    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    env.pop("ONEC_FAKE_ROOT", None)
    env.pop("ONEC_KEEP", None)
    env["HOME"] = dest
    env["TMPDIR"] = os.path.join(dest, "work")
    so = _fakeroot_so() or ""
    return _run_logged([py, "-c", _NS_HELPER, dest, script, inst, so], dest, env, progress)


def _launch_unshare_bin(dest, script, inst, progress):
    unshare = _unshare_bin()
    if not unshare:
        return 40
    so = _fakeroot_so() or ""
    shell = (
        "mount --bind \"$DEST/rootopt\" /opt || exit 44; "
        "hide=1; "
        "for item in \"$SCRIPT\" \"$INST\" \"$DEST\"; do "
        "case \"$item\" in /tmp|/tmp/*) hide=0 ;; esac; "
        "done; "
        "if [ \"$hide\" = 1 ]; then mkdir -p \"$DEST/faketmp\" && mount --bind \"$DEST/faketmp\" /tmp; fi; "
        "if [ -n \"$SO\" ]; then export ONEC_FAKE_ROOT=\"$DEST\" ONEC_KEEP=\"$INST\" LD_PRELOAD=\"$SO\"; fi; "
        "exec /bin/sh \"$SCRIPT\" \"$DEST\" \"$INST\""
    )
    cmd = [
        unshare, "--user", "--map-root-user", "--mount", "--propagation", "private",
        "/bin/sh", "-c", shell, "sh",
    ]
    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    env.pop("ONEC_FAKE_ROOT", None)
    env.pop("ONEC_KEEP", None)
    env["HOME"] = dest
    env["TMPDIR"] = os.path.join(dest, "work")
    env["DEST"] = dest
    env["SCRIPT"] = script
    env["INST"] = inst
    env["SO"] = so
    return _run_logged(cmd, dest, env, progress)


def _launch_preload(dest, script, inst, progress):
    so = _fakeroot_so()
    if not so:
        return 45
    env = _isolate_env(dest, inst)
    return _run_logged(["/bin/sh", script, dest, inst], dest, env, progress)


def _launch_prefix(dest, inst, progress):
    os.makedirs(os.path.join(dest, "rootopt"), exist_ok=True)
    env = _isolate_env(dest, inst)
    log = os.path.join(dest, "logs", "installer.log")
    cmd = [
        "/bin/sh", "-c",
        "\"$1\" --mode unattended --unattendedmodeui none "
        "--enable-components client_full,server,server_admin,ru "
        ">>\"$2\" 2>&1; echo exit:$? >>\"$2\"",
        "sh", inst, log,
    ]
    return _run_logged(cmd, dest, env, progress)


def _prepare_fake_etc(dest):
    rootopt = os.path.join(dest, "rootopt")
    etcopy = os.path.join(dest, "etc-copy")
    work = os.path.join(dest, "work")
    logs = os.path.join(dest, "logs")
    for folder in (rootopt, etcopy, work, logs):
        os.makedirs(folder, exist_ok=True)
    for name in ("os-release", "passwd", "group", "nsswitch.conf", "ld.so.cache", "ld.so.conf"):
        src = os.path.join("/etc", name)
        if os.path.isfile(src):
            try:
                shutil.copy2(src, os.path.join(etcopy, name))
            except OSError:
                pass


def _extract_installbuilder(path, dest, progress=None):
    found = elf_arch(path) or _arch_from_name(path)
    _reject_arch(found)
    _tick(progress, 16, "Распаковка установщика платформы")
    try:
        os.chmod(path, 0o755)
    except OSError:
        pass
    _prepare_fake_etc(dest)
    script = _installer_script(dest)
    inst = os.path.abspath(path)
    code = _launch_namespace(dest, script, inst, progress)
    if _find_binary(dest):
        return
    _note(dest, "namespace-python:%s\n" % code)
    if code != 0:
        code = _launch_unshare_bin(dest, script, inst, progress)
        if _find_binary(dest):
            return
    _note(dest, "try-preload\n")
    _launch_preload(dest, script, inst, progress)
    if not _find_binary(dest) and os.geteuid() != 0:
        _launch_prefix(dest, inst, progress)



def _kind_of(path):
    lower = os.path.basename(path).lower()
    if lower.endswith(".deb"):
        return "deb"
    if lower.endswith(".rpm"):
        return "rpm"
    if lower.endswith(".run"):
        return "run"
    if lower.endswith(".zip"):
        return "zip"
    if lower.endswith((".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2", ".tar")):
        return "tar"
    head = _head(path, 8)
    if head.startswith(b"!<arch>"):
        return "deb"
    if head[:4] == b"\xed\xab\xee\xdb":
        return "rpm"
    if head[:4] == b"PK\x03\x04":
        return "zip"
    if head[:4] == b"\x7fELF" or head.startswith(b"#!"):
        return "run"
    if head[:2] == b"\x1f\x8b" or head[:6] == b"\xfd7zXZ\x00":
        return "tar"
    return ""


def _extract_one(path, dest, progress=None):
    os.makedirs(dest, exist_ok=True)
    kind = _kind_of(path)
    if kind == "deb":
        _extract_deb(path, dest, progress)
    elif kind == "rpm":
        _extract_rpm(path, dest, progress)
    elif kind == "run":
        _extract_run(path, dest, progress)
    elif kind == "zip":
        _extract_zip(path, dest, progress)
    elif kind == "tar":
        _extract_tar(path, dest, progress)
    else:
        raise RuntimeError(
            "Нужен полный дистрибутив платформы Linux: setup-full в виде .zip или .run, "
            "либо пакеты .deb, .rpm или .tar.gz. Тонкий клиент и сборка Windows не подходят."
        )


def _extract_run(path, dest, progress=None):
    if _run_kind(path) == "makeself":
        _extract_makeself(path, dest, progress)
        if _find_binary(dest) or _nested_candidates(dest):
            return
    _extract_installbuilder(path, dest, progress)


def _nested_candidates(dest):
    found = []
    for root, _dirs, files in os.walk(dest):
        if "/logs" in root or root.endswith("/logs"):
            continue
        for name in files:
            lower = name.lower()
            if "installasroot" in lower or "setup-thin" in lower:
                continue
            if lower.endswith((".deb", ".rpm", ".run", ".zip", ".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2", ".tar")):
                path = os.path.join(root, name)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
                if size < 100000 and not lower.endswith((".deb", ".rpm")):
                    continue
                found.append(path)
    found.sort(key=lambda item: os.path.getsize(item), reverse=True)
    return found


def _unpack_nested(dest, progress, depth=0, seen=None):
    if depth > 3 or _find_binary(dest):
        return
    seen = seen if seen is not None else set()
    for path in _nested_candidates(dest):
        if _find_binary(dest):
            return
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        sub = os.path.join(dest, ".unpack-%d" % len(seen))
        os.makedirs(sub, exist_ok=True)
        _tick(progress, min(74, 30 + depth * 8), "Распаковка вложенного дистрибутива")
        try:
            _extract_one(path, sub, progress)
        except RuntimeError:
            raise
        except Exception:
            continue
        if not _find_binary(sub):
            _unpack_nested(sub, progress, depth + 1, seen)


def _find_binary(dest):
    hits = []
    for root, _dirs, files in os.walk(dest):
        if "1cv8" in files:
            path = os.path.join(root, "1cv8")
            if os.path.isfile(path) and not os.path.islink(path) and os.path.getsize(path) > 1000:
                hits.append(path)
            elif os.path.isfile(path) and os.path.islink(path):
                try:
                    if os.path.getsize(path) > 1000:
                        hits.append(path)
                except OSError:
                    pass
    if not hits:
        return ""
    hits.sort(key=lambda item: (("client" in item.lower()), len(item)))
    return hits[0]


def _guess_version(binary, original_name):
    for source in (binary, original_name):
        found = VERSION_RX.search(source or "")
        if found:
            return found.group(1)
    return ""


def _find_named(dest, name, minimum):
    hits = []
    for root, _dirs, files in os.walk(dest):
        if name in files:
            path = os.path.join(root, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if os.path.isfile(path) and size > minimum:
                hits.append(path)
    return hits


def _log_tail(dest):
    chunks = []
    for root, _dirs, files in os.walk(dest):
        for name in files:
            if name.endswith(".log"):
                try:
                    with open(os.path.join(root, name), encoding="utf-8", errors="replace") as handle:
                        chunks.append(handle.read()[-2500:])
                except OSError:
                    pass
    return "\n".join(chunks).lower()


def _explain_missing(dest, original_name):
    names = []
    for root, _dirs, files in os.walk(dest):
        for name in files:
            names.append(name.lower())
    blob = " ".join(names)
    original = (original_name or "").lower()
    if any(name.endswith(".exe") or name.endswith(".msi") for name in names) or "windows" in original:
        return "Это дистрибутив Windows. Нужен полный дистрибутив Linux: файл setup-full-….zip или setup-full-….run."
    if "1cv8c" in names and "1cv8" not in names:
        return "Это тонкий клиент: в нём нет конфигуратора. Загрузите полный дистрибутив setup-full для Linux, не setup-thin."
    if any(mark in original for mark in ("setup-thin", "client_thin", "thin.client", "thin-client")):
        return "Это тонкий клиент. Для копий нужен полный дистрибутив setup-full той же разрядности, что и NAS."
    tail = _log_tail(dest)
    if "operation not permitted" in tail or "user namespace" in tail:
        return (
            "NAS не разрешил распаковку установщика без прав администратора. "
            "На любом Linux той же разрядности установите setup-full в отдельную папку и загрузите архив этой папки. "
            "В ней должны лежать файлы 1cv8 и rac."
        )
    if "glibc" in tail or "shared librar" in tail or "error while loading" in tail:
        return (
            "Установщик платформы не запустился на NAS: не хватает системной библиотеки. "
            "На любом Linux той же разрядности распакуйте setup-full в отдельную папку и загрузите архив этой папки. "
            "В ней должны лежать файлы 1cv8 и rac."
        )
    if ".run" in blob or original.endswith(".run") or original.endswith(".zip"):
        return (
            "В файле не нашёлся конфигуратор 1cv8. Нужен полный дистрибутив Linux setup-full "
            "(zip или run) для этого NAS, а не тонкий клиент и не сборка Windows. "
            "Если это уже setup-full, загрузите архив папки, в которой после установки лежат 1cv8 и rac."
        )
    return (
        "В файле нет конфигуратора 1cv8. Загрузите полный дистрибутив платформы Linux (setup-full) "
        "для этого NAS: zip, run, deb, rpm или tar.gz."
    )


def _job_update(ident, **fields):
    path = os.path.join(VAR, "platform-job.json")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        data = {}
    if not isinstance(data, dict) or str(data.get("id")) != str(ident):
        return
    data.update(fields)
    data["updated"] = time.time()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    os.replace(tmp, path)


def install_detached(upload_path, original_name, ident):
    def progress(pct, message):
        _job_update(ident, phase="extract", percent=max(0, min(100, int(pct))), message=message, ok=None)

    try:
        row = install(upload_path, original_name, progress)
        _job_update(
            ident,
            phase="done",
            percent=100,
            ok=True,
            message="Платформа %s готова. Её можно выбирать в заданиях." % (row.get("label") or ""),
        )
    except Exception as exc:
        _job_update(ident, phase="error", percent=100, ok=False, message=str(exc) or "Не удалось подготовить платформу.")
    finally:
        try:
            if upload_path:
                os.remove(upload_path)
        except OSError:
            pass


def install(upload_path, original_name, progress=None):
    os.makedirs(VAR, exist_ok=True)
    stage = tempfile.mkdtemp(prefix="onec-plat-", dir=VAR)
    try:
        _tick(progress, 6, "Распаковка дистрибутива")
        try:
            _extract_one(upload_path, stage, progress)
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError(
                "Файл не похож на дистрибутив платформы 1С. Нужен полный setup-full для Linux: zip, run, deb, rpm или tar.gz."
            )
        if not _find_binary(stage):
            _tick(progress, 48, "Поиск файлов платформы")
            _unpack_nested(stage, progress)
        _tick(progress, 80, "Проверка сборки")
        binary = _find_binary(stage)
        if not binary:
            raise RuntimeError(_explain_missing(stage, original_name))
        with open(binary, "rb") as handle:
            magic = handle.read(4)
        if magic[:4] != b"\x7fELF":
            raise RuntimeError("Это не сборка Linux. Нужен полный дистрибутив платформы для Linux, не Windows и не macOS.")
        arch = elf_arch(binary) or ""
        need = nas_arch()
        if arch != need:
            raise RuntimeError(
                "Эта сборка для %s, а NAS работает на %s. Загрузите полный дистрибутив Linux именно для %s."
                % (NAMES.get(arch, arch or "другой архитектуры"), NAMES.get(need, need), NAMES.get(need, need))
            )
        if os.path.getsize(binary) < 200000:
            raise RuntimeError("Файл 1cv8 слишком мал и не является рабочей платформой.")
        rac_hits = [path for path in _find_named(stage, "rac", 10000) if elf_arch(path) == need]
        if not rac_hits:
            raise RuntimeError(
                "Конфигуратор есть, но рядом нет утилиты rac. Нужен полный дистрибутив setup-full "
                "(толстый клиент и администрирование сервера), а не только тонкий клиент и не одна серверная часть."
            )
        _tick(progress, 88, "Подготовка файлов платформы")
        version = _guess_version(binary, original_name) or "без-номера"
        ident = "%s-%s" % (version, arch)
        root = os.path.dirname(os.path.realpath(binary))
        rac_src = rac_hits[0]
        if os.path.dirname(os.path.realpath(rac_src)) != root:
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
        for dirpath, _dirnames, filenames in os.walk(final):
            os.chmod(dirpath, 0o755)
            for name in filenames:
                full = os.path.join(dirpath, name)
                if name in ("1cv8", "1cv8c", "1cv8s", "rac") or name.endswith(".so"):
                    try:
                        os.chmod(full, 0o755)
                    except OSError:
                        pass
        label = "%s, %s" % (version, NAMES.get(arch, arch))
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
        _tick(progress, 100, "Платформа готова")
        return row
    finally:
        shutil.rmtree(stage, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) > 3 and sys.argv[1] == "--install":
        install_detached(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else "")
