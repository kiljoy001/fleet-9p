#!/bin/sh
# Boot real 9vm/Purgatorio replicas and read through the fleet router.
#
#   unshare -Urn ./scripts/9vm-smoke.sh
#
# The unprivileged user+net namespace supplies CAP_NET_ADMIN for the
# bridge and taps.  The root image must be the clean baseline; the agent
# makes a private copy for every replica.
set -eu

here=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d)
fleetd_pid=

cleanup() {
	[ -n "$fleetd_pid" ] && kill "$fleetd_pid" 2>/dev/null || true
	rm -rf "$tmp"
}
trap cleanup EXIT INT TERM

command -v ip >/dev/null || { echo "9vm-smoke: missing ip" >&2; exit 1; }
command -v 9p >/dev/null || { echo "9vm-smoke: missing plan9port 9p" >&2; exit 1; }

# Verify we have CAP_NET_ADMIN without disturbing the real bridge.
ip link add smoke-br type bridge 2>/dev/null || {
	echo "9vm-smoke: run under 'unshare -Urn'" >&2
	exit 1
}
ip link del smoke-br

cp "$here/examples/dis-9vm.json" "$tmp/manifest.json"
python3 - "$tmp" <<'PY'
import json, os, sys
p = sys.argv[1] + "/manifest.json"
m = json.load(open(p))
s = m["services"]["payload"]
for key in ("vm_bin", "vm_kernel", "vm_image", "payload"):
    value = s.get(key)
    if value and value.startswith("/") and not os.path.exists(value):
        raise SystemExit(f"9vm-smoke: missing {key}: {value}")
PY

cd "$here"
[ -f "$here/dis/payload.dis" ] || make -C "$here/dis" >/dev/null
.venv/bin/fleetd --manifest "$tmp/manifest.json" \
	--socket "$tmp/fleetd.sock" --state "$tmp/state" --interval 5 \
	> "$tmp/fleetd.log" 2>&1 &
fleetd_pid=$!

for _ in $(seq 1 80); do
	[ -S "$tmp/fleetd.sock" ] && break
	sleep 0.25
done

waitn() {
	want=$1
	for _ in $(seq 1 160); do
		n=$(.venv/bin/fleetctl --socket "$tmp/fleetd.sock" status 2>/dev/null |
			python3 -c 'import json,sys; d=json.load(sys.stdin); print(sum(1 for r in d["services"]["payload"]["replicas"] if r["healthy"]))' 2>/dev/null || echo 0)
		[ "$n" = "$want" ] && return 0
		sleep 0.5
	done
	return 1
}

fail() {
	echo "9vm-smoke: FAIL: $*" >&2
	tail -40 "$tmp/fleetd.log" >&2
	for log in "$tmp"/state/payload-*.log; do
		[ -f "$log" ] || continue
		echo "--- $log" >&2
		tail -20 "$log" >&2
	done
	exit 1
}

waitn 2 || fail "two replicas did not become healthy"
ids=$(for _ in $(seq 1 6); do timeout 8 9p -a 'tcp!127.0.0.1!5662' read /id; done | sort -u)
[ "$ids" = "0
1" ] || fail "expected ids 0 and 1, got: $ids"

.venv/bin/fleetctl --socket "$tmp/fleetd.sock" scale payload 3 >/dev/null
waitn 3 || fail "three replicas did not become healthy"
ids=$(for _ in $(seq 1 9); do timeout 8 9p -a 'tcp!127.0.0.1!5662' read /id; done | sort -u)
[ "$ids" = "0
1
2" ] || fail "expected ids 0,1,2, got: $ids"

day=$(timeout 8 9p -a 'tcp!127.0.0.1!5662' read /calendar/2026-11-13)
[ "$day" = "16:30  Dis payload  (inferno)" ] || fail "bad day file: $day"

.venv/bin/fleetctl --socket "$tmp/fleetd.sock" scale payload 1 >/dev/null
waitn 1 || fail "scale-down did not settle"
day=$(timeout 8 9p -a 'tcp!127.0.0.1!5662' read /calendar/2026-11-13)
[ "$day" = "16:30  Dis payload  (inferno)" ] || fail "bad day after scale-down: $day"

.venv/bin/fleetctl --socket "$tmp/fleetd.sock" stop >/dev/null
wait "$fleetd_pid" 2>/dev/null || true
fleetd_pid=
echo "9vm-smoke: PASS (2 replicas, scale 3, scale 1, Dis payload)"
