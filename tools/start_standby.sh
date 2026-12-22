#!/bin/bash
set -eu
umask 077
cd "$(dirname "$0")/.."
mkdir -p private
exec 9>private/standby.lock
flock -n 9 || exit 0
if [ -f private/standby.log ] && [ "$(stat -c %s private/standby.log)" -gt 1048576 ]; then
  mv private/standby.log private/standby.old.log
fi
exec .venv/bin/python -m app.standby >>private/standby.log 2>&1
