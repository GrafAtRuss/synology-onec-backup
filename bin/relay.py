#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Прокси запросов DSM WebAPI на локальную службу пакета."""
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from urllib.request import Request, urlopen


def respond(obj):
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(b"Content-Type: application/json; charset=utf-8\r\n")
    sys.stdout.buffer.write(b"Cache-Control: no-store\r\n")
    sys.stdout.buffer.write(("Content-Length: %d\r\n\r\n" % len(raw)).encode("ascii"))
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def param(form, qs, name):
    if isinstance(form, dict) and form.get(name) not in (None, ""):
        return form.get(name)
    got = qs.get(name) or []
    return got[0] if got else ""


def main():
    qs = parse_qs(os.environ.get("QUERY_STRING") or "", keep_blank_values=True)
    try:
        length = int(os.environ.get("CONTENT_LENGTH") or "0")
    except ValueError:
        length = 0
    if length < 0:
        length = 0
    if length > 8 * 1024 * 1024:
        length = 8 * 1024 * 1024
    raw = sys.stdin.buffer.read(length) if length else b""
    ctype = (os.environ.get("CONTENT_TYPE") or "").lower()
    form = {}
    if raw and "json" in ctype:
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict):
                form = parsed
        except Exception:
            form = {}
    elif raw:
        try:
            parsed = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
            form = {key: (values[0] if values else "") for key, values in parsed.items()}
        except Exception:
            form = {}
    path = str(param(form, qs, "relay_path") or "/api/tasks")
    if not path.startswith("/api/") or ".." in path or "\n" in path or "\r" in path:
        respond({"success": False, "error": {"code": 400}})
        return
    method = str(param(form, qs, "relay_method") or "GET").upper()
    if method not in ("GET", "POST"):
        method = "GET"
    body = param(form, qs, "relay_body")
    data = None
    headers = {}
    cookie = os.environ.get("HTTP_COOKIE") or ""
    if cookie:
        headers["Cookie"] = cookie
    if method == "POST":
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        else:
            data = (body or "").encode("utf-8") if isinstance(body, str) else b"{}"
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = Request("http://127.0.0.1:8089" + path, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=90) as resp:
            payload = resp.read()
    except HTTPError as exc:
        payload = exc.read()
    except URLError:
        respond({"success": False, "error": {"code": 500, "errors": "служба пакета не запущена"}})
        return
    try:
        obj = json.loads(payload.decode("utf-8"))
    except Exception:
        obj = {"ok": False, "error": payload.decode("utf-8", "replace")[:400]}
    respond({"success": True, "data": obj})


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        respond({"success": False, "error": {"code": 500, "errors": str(exc)}})
