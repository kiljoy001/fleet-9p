#!/bin/sh
set -eu
here=$(cd "$(dirname "$0")" && pwd)
exec /home/scott/Repo/radicale-9p/.venv/bin/python "$here/sync-calendar.py" "$@"
