#!/bin/bash
# End-to-end app smoke: two Dis apps, the merged fleet namespace, and an
# agent-created tile that appears and disappears at runtime.
#
#   unshare -Urn ./scripts/apps-smoke.sh
#
# Needs CAP_NET_ADMIN for the bridge and taps.  Uses the clean images in
# /tmp/9vm-inferno; run 9vm/inferno/provision.sh first if they are absent.
set -eu

here=$(cd "$(dirname "$0")/.." && pwd)
cd "$here"

work=${FLEET_SMOKE_DIR:-/tmp/fleet-apps-smoke}
port=${FLEET_NS_PORT:-5655}
rm -rf "$work"
mkdir -p "$work/apps" "$work/hello/data/hello"

cleanup() {
	"$here/.venv/bin/fleetctl" --socket "$work/fleetd.sock" stop \
		>/dev/null 2>&1 || true
	[ -n "${pid:-}" ] && kill "$pid" 2>/dev/null || true
}
trap cleanup EXIT

make -C apps/notes >/dev/null

cp apps/calendar.pod "$work/apps/calendar.pod"
sed -i 's/^replicas=2/replicas=1/' "$work/apps/calendar.pod"
cp apps/notes.pod "$work/apps/notes.pod"

printf 'from the agent\n' > "$work/hello/data/hello/note.txt"
printf 'ok\n' > "$work/hello/data/hello.status"
cat > "$work/hello.pod" <<POD
schema=fleet
kind=pod
name=hello

runtime=9vm
listen_host=0.0.0.0
listen_port=5667

vm.bin=/home/scott/Repo/9vm/9vm
vm.kernel=/tmp/9vm-inferno/ipc.elf
vm.image=/tmp/9vm-inferno/root.img
vm.ram=512

data=$work/hello/data
guest_cmd=listen -A tcp!*!{port} {/dis/export.dis -a /n/host/data}

app.title=Hello
app.snap=fleet/hello.status
health.path=hello.status
health.timeout=8
health.failures=3
POD

.venv/bin/fleetd --manifest "$work/apps" --socket "$work/fleetd.sock" \
	--state "$work/state" --interval 3 --namespace-port "$port" \
	> "$work/fleetd.log" 2>&1 &
pid=$!

for _ in $(seq 1 100); do
	[ -S "$work/fleetd.sock" ] && break
	sleep 0.25
done

waitn() {
	svc=$1 want=$2
	for _ in $(seq 1 240); do
		n=$(.venv/bin/fleetctl --socket "$work/fleetd.sock" status \
			2>/dev/null | python3 -c \
			"import json,sys; d=json.load(sys.stdin); print(sum(1 for r in d['services']['$svc']['replicas'] if r['healthy']))" \
			2>/dev/null || echo 0)
		[ "$n" = "$want" ] && return 0
		sleep 0.5
	done
	echo "apps-smoke: timeout waiting for $svc=$want" >&2
	return 1
}

waitn calendar 1
waitn notes 1

.venv/bin/python - "$port" "$work" <<'PY'
import sys
import time
from pathlib import Path

from py9p import Client, OREAD, OWRITE

port = int(sys.argv[1])
work = Path(sys.argv[2])


def read(client, path):
    client.walk(0, 1, path)
    client.open(1, int(OREAD))
    data, offset = b"", 0
    while True:
        chunk = client.read(1, 8192, offset)
        if not chunk:
            break
        data += chunk
        offset += len(chunk)
    client.clunk(1)
    return data


def tryread(client, path):
    try:
        return read(client, path)
    except Exception:
        return b""


def waitfor(label, fn, timeout=180):
    end = time.time() + timeout
    while time.time() < end:
        value = fn()
        if value:
            return value
        time.sleep(0.5)
    raise SystemExit(f"apps-smoke: timeout: {label}")


with Client.connect_tcp("127.0.0.1", port, timeout=10) as client:
    client.negotiate()
    client.attach(fid=0)

    apps = waitfor("registry", lambda: (
        lambda value: value if b"name=notes" in value else b"")(tryread(client, "apps")))
    assert b"name=calendar" in apps and b"name=notes" in apps, apps
    assert b"name=hello" not in apps, apps

    assert read(client, "calendar.status").startswith(b"2 days")
    assert b"Fri 13" in read(client, "calendar/index")
    assert read(client, "notes/status").startswith(b"ok")

    text = (work / "hello.pod").read_text()
    client.walk(0, 1, "pods")
    client.create(1, "hello", 0o666, int(OWRITE))
    client.write(1, text.encode())
    client.clunk(1)

    waitfor("hello tile", lambda: tryread(client, "hello.status"))
    note = waitfor("hello data", lambda: (
        lambda value: value if value == b"from the agent\n" else b"")(tryread(client, "hello/note.txt")))
    assert note == b"from the agent\n"
    apps = read(client, "apps")
    assert b"name=hello" in apps and b"title=Hello" in apps, apps

    stored = read(client, "pods/hello").decode()
    assert "name=hello" in stored and "base_port=" in stored, stored

    client.walk(0, 1, "pods/hello")
    client.remove(1)
    waitfor("tile removal", lambda: b"name=hello" not in read(client, "apps"))

print("apps-smoke: PASS (merged namespace, agent-created tile, removal)")
PY

.venv/bin/fleetctl --socket "$work/fleetd.sock" stop >/dev/null 2>&1 || true
wait "$pid" 2>/dev/null || true
