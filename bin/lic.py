#!/usr/bin/env python3
"""Лицензия через com_applicenses на ип-ермаков.рф. Серийный номер берётся из DSM."""
import base64, ctypes, ctypes.util, hashlib, hmac, json, os, ssl, subprocess, time, urllib.request

VAR = "/var/packages/OneCBackup/var"
STATE = os.path.join(VAR, "license.json")
APP = "onecbackup"
CHECK_URL = "https://xn----8sbgknpmsdm.xn--p1ai/index.php?option=com_applicenses&task=activate.check&format=json"
INTERVAL = 3600
DENY = {"invalid_key", "revoked", "expired", "app_required", "app_mismatch", "serial_mismatch", "bad_request"}
SEAL_SECRET = "c4e1a9b27f63d058e1b4a6c9d2f78031a5e6c8b0d4f9172e6a3b8c1d5e0f4a27"

MESSAGES = {
    "activated": "Лицензия активирована",
    "valid": "Лицензия подтверждена",
    "invalid_key": "Ключ не найден",
    "revoked": "Ключ отозван",
    "expired": "Срок лицензии истёк",
    "app_required": "У ключа в Лицензиях приложений не выбрано приложение",
    "app_mismatch": "Ключ выдан другому приложению. Нужен ключ для резервного копирования конфигураций 1С",
    "serial_mismatch": "Ключ уже привязан к другому серийному номеру",
    "bad_request": "Нужны лицензионный ключ и серийный номер DSM",
    "offline": "Сайт лицензий недоступен. Ранее активированная лицензия сохранена",
    "offline_code": "Лицензия активирована секретным кодом, без связи с сайтом",
    "bad_code": "Секретный код не подошёл к этому NAS",
    "none": "Лицензия не активирована. Можно создать одно задание",
}


def _serial_from_text(text):
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip().lower() != "serial":
            continue
        value = value.strip().strip('"').strip("'")
        if value and value.lower() not in ("none", "null"):
            return value
    return ""


def dsm_serial():
    paths = (
        "/etc/synoinfo.conf",
        "/etc.defaults/synoinfo.conf",
        "/usr/syno/etc/synoinfo.conf",
        "/usr/syno/etc.defaults/synoinfo.conf",
    )
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                value = _serial_from_text(f.read())
            if value:
                return value
        except OSError:
            continue
    import subprocess
    for binary in ("/usr/syno/bin/synogetkeyvalue", "/usr/syno/sbin/synogetkeyvalue"):
        for path in paths:
            try:
                p = subprocess.run([binary, path, "serial"], capture_output=True, text=True, timeout=5)
                value = (p.stdout or "").strip().strip('"').strip("'")
                if p.returncode == 0 and value and value.lower() not in ("none", "null"):
                    return value
            except Exception:
                continue
    for path in ("/sys/class/dmi/id/product_serial", "/proc/sys/kernel/syno_serial"):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                value = f.read().strip()
            if value and value.lower() not in ("none", "null", "to be filled by o.e.m.", "default string"):
                return value
        except OSError:
            continue
    return ""


def choose_serial(hint=""):
    found = dsm_serial()
    if found:
        return found
    hint = (hint or "").strip()
    if hint:
        return hint
    return (_read().get("serial") or "").strip()


def _crypto():
    for name in ("libcrypto.so.3", "libcrypto.so.1.1", "libcrypto.so"):
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    found = ctypes.util.find_library("crypto")
    if not found:
        raise RuntimeError("libcrypto не найден")
    return ctypes.CDLL(found)


def _b64url_decode(text):
    text = text.strip().replace("-", "+").replace("_", "/")
    text += "=" * ((4 - len(text) % 4) % 4)
    try:
        return base64.b64decode(text, validate=True)
    except Exception:
        return None


def open_seal(code, secret=SEAL_SECRET):
    code = (code or "").strip()
    if not code.startswith("APPL1."):
        return None
    raw = _b64url_decode(code[6:])
    if not raw or len(raw) < 29:
        return None
    nonce, tag, cipher = raw[:12], raw[12:28], raw[28:]
    key = hashlib.sha256(secret.encode("utf-8")).digest()
    lib = _crypto()
    lib.EVP_aes_256_gcm.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
    lib.EVP_DecryptInit_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.EVP_DecryptUpdate.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int]
    lib.EVP_DecryptFinal_ex.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
    lib.EVP_CIPHER_CTX_ctrl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    ctx = lib.EVP_CIPHER_CTX_new()
    try:
        if lib.EVP_DecryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, None, None) != 1:
            return None
        if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x9, 12, None) != 1:
            return None
        if lib.EVP_DecryptInit_ex(ctx, None, None, key, nonce) != 1:
            return None
        out = ctypes.create_string_buffer(len(cipher) + 32)
        n = ctypes.c_int()
        if lib.EVP_DecryptUpdate(ctx, out, ctypes.byref(n), cipher, len(cipher)) != 1:
            return None
        total = n.value
        tag_buf = ctypes.create_string_buffer(tag, 16)
        if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x11, 16, tag_buf) != 1:
            return None
        n2 = ctypes.c_int()
        tail = ctypes.cast(ctypes.addressof(out) + total, ctypes.c_char_p)
        if lib.EVP_DecryptFinal_ex(ctx, tail, ctypes.byref(n2)) != 1:
            return None
        plain = out.raw[:total + n2.value].decode("utf-8", "replace")
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)
    parts = plain.split("\n")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    expires = parts[3] if len(parts) > 3 else "-"
    return {
        "serial": parts[0],
        "key": parts[1],
        "app": parts[2] if len(parts) > 2 else "",
        "expires_at": "" if expires == "-" else expires,
    }


def activate_offline(code, serial_hint="", key_hint=""):
    serial = choose_serial(serial_hint)
    opened = open_seal(code)
    data = _read()
    now = int(time.time())
    typed = (key_hint or "").replace(" ", "").upper()
    sealed = (opened or {}).get("key", "").replace(" ", "").upper()
    if not opened or opened.get("app") != APP or not serial or opened.get("serial") != serial or (typed and typed != sealed):
        if not data.get("activated"):
            data.update({
                "serial": serial,
                "activated": False,
                "checked_at": now,
                "code": "bad_code",
                "message": MESSAGES["bad_code"] if serial else MESSAGES["bad_request"],
            })
            _write(data)
        viewed = _public(data, serial)
        viewed["code"] = "bad_code"
        viewed["message"] = MESSAGES["bad_code"] if serial else MESSAGES["bad_request"]
        viewed["activated"] = bool(data.get("activated"))
        return viewed
    data.update({
        "key": opened["key"],
        "secret_code": (code or "").strip(),
        "serial": serial,
        "activated": True,
        "code": "offline_code",
        "issued_to": data.get("issued_to") or "",
        "expires_at": opened.get("expires_at") or "",
        "message": MESSAGES["offline_code"],
        "checked_at": 0,
        "last_ok_at": now,
    })
    _write(data)
    return _public(data, serial)


def _notify(text):
    binary = "/usr/syno/bin/synodsmnotify"
    if not os.path.isfile(binary):
        return
    try:
        subprocess.run(
            [binary, "@administrators", "Synology 1C Enterprise Backup", text],
            timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _read():
    try:
        with open(STATE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write(data):
    os.makedirs(VAR, exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def _public(data, serial):
    activated = bool(data.get("activated"))
    code = data.get("code") or ("valid" if activated else "none")
    return {
        "activated": activated,
        "limited": not activated,
        "serial": serial or data.get("serial") or "",
        "key": data.get("key") or "",
        "secret_code": data.get("secret_code") or "",
        "key_set": bool(data.get("key")),
        "code": code,
        "issued_to": data.get("issued_to") or "",
        "expires_at": data.get("expires_at") or "",
        "message": data.get("message") or MESSAGES.get(code) or MESSAGES["none"],
        "checked_at": int(data.get("checked_at") or 0),
        "app": APP,
    }


def _remote(key, serial):
    body = json.dumps({
        "key": key,
        "serial": serial,
        "app": APP,
        "client": "Synology 1C Enterprise Backup",
    }).encode("utf-8")
    req = urllib.request.Request(
        CHECK_URL, data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"})
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
        raw = resp.read().decode("utf-8", "replace")
        status = resp.status
    parsed = json.loads(raw or "{}")
    if not isinstance(parsed, dict):
        raise ValueError("пустой ответ")
    parsed["_http"] = status
    return parsed


def refresh(force=False, key=None, serial_hint=None):
    serial = choose_serial(serial_hint)
    data = _read()
    if key is not None:
        data["key"] = (key or "").strip()
    now = int(time.time())
    fresh = now - int(data.get("checked_at") or 0) < INTERVAL
    if not force and fresh:
        if serial and data.get("serial") != serial:
            data["serial"] = serial
            _write(data)
        return _public(data, serial)
    stored_key = (data.get("key") or "").strip()
    if not stored_key or not serial:
        data.update({
            "serial": serial,
            "activated": False,
            "code": "bad_request" if stored_key and not serial else "none",
            "message": MESSAGES["bad_request"] if stored_key and not serial else MESSAGES["none"],
            "checked_at": now,
        })
        _write(data)
        return _public(data, serial)
    try:
        result = _remote(stored_key, serial)
    except Exception:
        data["serial"] = serial
        data["checked_at"] = now
        if data.get("activated"):
            data["code"] = "offline"
            data["message"] = MESSAGES["offline"]
        else:
            data["code"] = "offline"
            data["message"] = "Сайт лицензий недоступен. Без активации можно создать одно задание"
        _write(data)
        return _public(data, serial)
    code = str(result.get("code") or "")
    ok = bool(result.get("ok")) and code in ("activated", "valid")
    was = bool(data.get("activated"))
    data["serial"] = serial
    data["checked_at"] = now
    if ok:
        data["activated"] = True
        data["code"] = code
        data["issued_to"] = result.get("issued_to") or (result.get("license") or {}).get("issued_to") or ""
        data["expires_at"] = result.get("expires_at") or (result.get("license") or {}).get("expires_at") or ""
        data["last_ok_at"] = now
        data["message"] = MESSAGES.get(code, "Лицензия активирована")
        if result.get("secret"):
            data["secret_code"] = result.get("secret")
    elif code in DENY:
        data["activated"] = False
        data["code"] = code
        data["message"] = MESSAGES.get(code, "Лицензия отклонена")
        if was:
            _notify("Лицензия: " + data["message"])
    elif data.get("activated"):
        data["code"] = "offline"
        data["message"] = MESSAGES["offline"]
    else:
        data["activated"] = False
        data["code"] = code or "error"
        data["message"] = "Не удалось подтвердить лицензию"
    _write(data)
    return _public(data, serial)


def allows_task_list(new_tasks, old_tasks):
    state = refresh(False)
    if state.get("activated"):
        return True, ""
    old_ids = {str(t.get("id")) for t in old_tasks}
    new_ids = {str(t.get("id")) for t in new_tasks}
    added = new_ids - old_ids
    if added and len(new_tasks) > 1:
        return False, "Без активации можно создать только одно задание. Откройте «Лицензия» и введите ключ."
    if not added and len(new_tasks) <= max(len(old_tasks), 1):
        return True, ""
    if len(new_tasks) > 1 and len(new_tasks) > len(old_tasks):
        return False, "Без активации можно создать только одно задание. Откройте «Лицензия» и введите ключ."
    return True, ""


def _aes_key(key):
    if isinstance(key, (bytes, bytearray)) and len(key) == 32:
        return bytes(key)
    return hashlib.sha256(str(key).encode("utf-8")).digest()


def aes_seal(text, key):
    raw_key = _aes_key(key)
    nonce = os.urandom(12)
    data = str(text).encode("utf-8")
    lib = _crypto()
    lib.EVP_aes_256_gcm.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
    lib.EVP_EncryptInit_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.EVP_EncryptUpdate.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int]
    lib.EVP_EncryptFinal_ex.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
    lib.EVP_CIPHER_CTX_ctrl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    ctx = lib.EVP_CIPHER_CTX_new()
    try:
        if lib.EVP_EncryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, None, None) != 1:
            raise RuntimeError("шифр")
        if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x9, 12, None) != 1:
            raise RuntimeError("шифр")
        if lib.EVP_EncryptInit_ex(ctx, None, None, raw_key, nonce) != 1:
            raise RuntimeError("шифр")
        out = ctypes.create_string_buffer(len(data) + 32)
        n = ctypes.c_int()
        if lib.EVP_EncryptUpdate(ctx, out, ctypes.byref(n), data, len(data)) != 1:
            raise RuntimeError("шифр")
        total = n.value
        n2 = ctypes.c_int()
        tail = ctypes.cast(ctypes.addressof(out) + total, ctypes.c_char_p)
        if lib.EVP_EncryptFinal_ex(ctx, tail, ctypes.byref(n2)) != 1:
            raise RuntimeError("шифр")
        total += n2.value
        tag = ctypes.create_string_buffer(16)
        if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x10, 16, tag) != 1:
            raise RuntimeError("шифр")
        cipher = out.raw[:total]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)
    return base64.b64encode(nonce + tag.raw + cipher).decode("ascii")


def aes_open(token, key):
    try:
        raw = base64.b64decode(str(token).encode("ascii"))
    except Exception:
        return None
    if len(raw) < 29:
        return None
    nonce, tag, cipher = raw[:12], raw[12:28], raw[28:]
    raw_key = _aes_key(key)
    lib = _crypto()
    lib.EVP_aes_256_gcm.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
    lib.EVP_DecryptInit_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.EVP_DecryptUpdate.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int]
    lib.EVP_DecryptFinal_ex.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
    lib.EVP_CIPHER_CTX_ctrl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    ctx = lib.EVP_CIPHER_CTX_new()
    try:
        if lib.EVP_DecryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, None, None) != 1:
            return None
        if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x9, 12, None) != 1:
            return None
        if lib.EVP_DecryptInit_ex(ctx, None, None, raw_key, nonce) != 1:
            return None
        out = ctypes.create_string_buffer(len(cipher) + 32)
        n = ctypes.c_int()
        if lib.EVP_DecryptUpdate(ctx, out, ctypes.byref(n), cipher, len(cipher)) != 1:
            return None
        total = n.value
        tag_buf = ctypes.create_string_buffer(tag, 16)
        if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x11, 16, tag_buf) != 1:
            return None
        n2 = ctypes.c_int()
        tail = ctypes.cast(ctypes.addressof(out) + total, ctypes.c_char_p)
        if lib.EVP_DecryptFinal_ex(ctx, tail, ctypes.byref(n2)) != 1:
            return None
        return out.raw[:total + n2.value].decode("utf-8")
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)
