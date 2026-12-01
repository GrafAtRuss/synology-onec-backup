#!/bin/sh
PY=""
if [ -r /var/packages/OneCBackup/var/python.path ]; then
  PY=$(cat /var/packages/OneCBackup/var/python.path)
fi
if [ ! -x "$PY" ]; then
  for c in /usr/bin/python3 /usr/local/bin/python3 \
    /var/packages/Python3/target/bin/python3 \
    /var/packages/python310/target/bin/python3 \
    /var/packages/python311/target/bin/python3 \
    /var/packages/python3/target/bin/python3
  do
    if [ -x "$c" ]; then PY="$c"; break; fi
  done
fi
if [ ! -x "$PY" ]; then
  PY=$(command -v python3 2>/dev/null)
fi
if [ ! -x "$PY" ]; then
  printf 'Content-Type: application/json\r\n\r\n{"success":false,"error":{"code":500,"errors":"python3 не найден"}}\n'
  exit 0
fi
exec "$PY" /var/packages/OneCBackup/target/bin/relay.py
