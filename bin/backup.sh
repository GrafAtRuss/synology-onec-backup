#!/bin/sh
PY=$(cat /var/packages/OneCBackup/var/python.path 2>/dev/null)
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  PY=/usr/bin/python3
fi
export HOME=/var/packages/OneCBackup/var
export USERPROFILE="$HOME"
export PYTHONPATH=/var/packages/OneCBackup/target/bin
exec "$PY" /var/packages/OneCBackup/target/bin/backup.py "$@"
