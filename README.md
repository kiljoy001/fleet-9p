# fleet-9p

A small Kubernetes-like control plane for 9P services.

`fleetd` keeps a declared number of replicas running, health-checks them,
restarts failures, and exposes one stable 9P endpoint through a
9P-aware router.  `fleetctl` changes the desired replica count.

```text
tablet / 9vm / plan9port
          │  9P
          ▼
    router :5657          one stable endpoint
      ├── calendar replica :5710
      ├── calendar replica :5711
      └── calendar replica :5712
          ▲
          │ process supervision, health, restarts
        fleetd
```

This is the single-host MVP of the fleet control plane.  It is deliberately
small: a manifest, a reconciliation loop, a health probe, and a router.

## Kubernetes mapping

| Kubernetes | fleet-9p |
|---|---|
| Deployment / StatefulSet | `services.<name>.replicas` |
| Pod | one replica process and port |
| Service / ClusterIP | the router's `listen` address |
| readiness probe | 9P attach + read of `health.path` |
| `kubectl scale` | `fleetctl scale <service> <n>` |
| kubelet | `fleetd` on the node |
| endpoint controller | `fleetd` updates the router's backend set |

There is no scheduler or multi-node API server yet.  A replica is a local
process; a future node agent can use the same service definition to launch
9vm guests or remote processes.

## Manifest

```json
{
  "services": {
    "calendar": {
      "replicas": 3,
      "base_port": 5710,
      "listen_host": "127.0.0.1",
      "listen_port": 5657,
      "policy": "round-robin",
      "command": [
        "/home/scott/Repo/radicale-9p/.venv/bin/radicale-9p",
        "--config", "/home/scott/Repo/radicale/config",
        "--user", "scott",
        "--default-user", "scott",
        "--host", "127.0.0.1",
        "--port", "{port}",
        "--tz", "America/Los_Angeles"
      ],
      "health": {
        "path": "calendar.status",
        "uname": "scott",
        "timeout": 2.0
      }
    }
  }
}
```

- `replicas` is the desired count.
- Replica `i` listens on `base_port + i`; `{port}` and `{index}` are
  substituted in `command`.
- `listen_port` is the stable router endpoint.
- `policy` is `round-robin` or `user-hash`.  `user-hash` keeps a user on one
  replica, which is what a stateful per-user namespace wants.
- `health.path` is a 9P path read after attach.  If it is absent, a TCP
  connect is the health check.
- `backend_host` defaults to `127.0.0.1`; backends may live elsewhere.

## Pod files

The preferred manifest is a libtab text file, normally one pod per file:

```text
# pods/payload.pod
schema=fleet
kind=pod
name=payload
replicas=2

runtime=9vm
base_port=5750
listen_host=0.0.0.0
listen_port=5662

vm.bin=/home/scott/Repo/9vm/9vm
vm.kernel=/tmp/9vm-inferno/ipc.elf
vm.image=/tmp/9vm-inferno/root.img
vm.ram=512

payload=/home/scott/Repo/fleet-9p/dis/payload.dis
payload.guest=/n/host/payload.dis
payload.args={index}

network.bridge=fleetbr0
network.host_ip=10.0.0.1/24
network.guest_prefix=10.0.0.
network.guest_start=2

health.path=status
health.timeout=8
```

A directory of `*.pod`, `*.tab` or `*.txt` files is the pod set:

```sh
.venv/bin/fleetd --manifest pods/
.venv/bin/fleetctl status
.venv/bin/fleetctl scale payload 3   # rewrites replicas= in the pod file
.venv/bin/fleetctl reload            # after editing a pod
```

Blank lines are ignored and `#` starts a comment.  Put multiple pods in one
file only when separated by a `---` line.  The parser maps dotted keys
(`vm.bin`, `network.bridge`, `health.path`) to the same service model used
by the JSON manifest; `examples/*.json` still work.

`reload` re-reads the pod set: existing pods are updated, new pods are
started, and pods whose files disappeared are stopped.  `scale` updates the
text file itself, so the pod file remains the source of truth.

## Dis payloads

A payload does not have to be a host process.  With `runtime: "emu"` the
replica command is built for hosted Purgatorio:

```text
emu-g -r <emu_root> /dis/sh.dis -c \
  'listen -A tcp!*!{port} {<dis> <dis_args>}'
```

`listen` is a Dis application that accepts a TCP connection and runs the
payload with the connection on fd 0/1.  The payload is a Limbo/Dis program
that builds a tree and calls `sys->export(fd, dir, EXPASYNC)`.  The router
then treats that exported tree like any other 9P backend.

Build and install the sample payload into the Purgatorio root:

```sh
make -C dis install PURGATORIO=/home/scott/Repo/purgatorio
```

Then use `examples/dis-payload.json`:

```sh
.venv/bin/fleetd --manifest examples/dis-payload.json
9p -a 'tcp!127.0.0.1!5662' read /id
9p -a 'tcp!127.0.0.1!5662' read /calendar/2026-11-13
```

Each replica is a separate `emu-g` process with its own namespace and its
own `/tmp/fleetpayload-<index>` tree.  Scaling to three starts three Dis
instances behind the same endpoint.

### Host 9P data services

The sample pods and every data tile created through the agent interface
use `runtime=process`:

```text
command=socat TCP4-LISTEN:{port},bind=127.0.0.1,reuseaddr,fork
        "EXEC:/usr/local/bin/u9fs -a none -m 65536 -u scott <data-tree>"
```

The router exposes that host 9P tree to clients.  This is the default
rootless path: no TAP, no bridge, no `CAP_NET_ADMIN`; just a loopback
socket and 9P.  Agent-created tiles are host 9P trees for the same
reason, so `fleet_create_tile` works without privileges.

### 9vm runtime

`runtime: "9vm"` is the compute runtime: one native Purgatorio guest per
replica for code that must not run in the fleetd process.  It uses the
virtio-net driver from `9vm/inferno` and is not required for data tiles.

For every replica the agent:

- copies the root image to a private `root.img` (kfs64 is writable, so a
  shared image would corrupt under concurrent guests);
- creates a tap on `fleetbr0` and assigns the guest an address such as
  `10.0.0.2`;
- writes `net.conf` and `payload.dis` into a private 9vm host root;
- boots 9vm with `-net-tap` and `-r <host-root>`.

The Purgatorio init reads `/n/host/net.conf`:

```text
ip=10.0.0.2
mask=255.255.255.0
cmd=listen -A tcp!*!5750 {/n/host/payload.dis 0}
```

It binds `#l`/`#I`, configures `ether0`, and runs `listen` inside the
guest.  The router connects to `10.0.0.<n>:5750`; the guest answers over
virtio-net.  The `9vm` vnet device gets a unique MAC per VM.

Bridge and tap creation needs `CAP_NET_ADMIN`, so use an unprivileged
user+net namespace:

```sh
unshare -Urn ./scripts/9vm-smoke.sh
```

The smoke script starts two guests, verifies ids `0` and `1`, scales to
three, verifies `0/1/2`, scales back to one, and checks the calendar file.
The router listens on `0.0.0.0:5662`; inside the namespace clients use
`127.0.0.1`, while a tablet outside needs a port forward or a veth.

The clean root image matters.  Do not point several guests at the same
writable kfs image; the agent's per-replica copy avoids the corruption
that produces `implausible Dis file` in the guest.

`examples/dis-9vm.json` is the manifest; `emu` remains useful for a quick
single-host test without guests.

Pods without any `network.*` keys get an automatic slot: service 0 uses
`10.0.0.2`, service 1 uses `10.0.0.34`, and so on, with taps named
`f<slot>x<index>`.  An explicit `network` block overrides this.  This is
what lets two apps share the bridge without colliding on addresses or tap
names.

`data` copies a host directory into `<vm-root>/data`, visible in the guest
as `/n/host/data`.  `guest_cmd` overrides the payload command; the app
catalog uses it to run `/dis/export.dis`.

#### ARM64 hosts

The 9vm runtime is host-architecture specific.  `vm.bin` may be omitted:
the agent then picks `/home/scott/Repo/9vm/9vm` on x86 hosts and
`/home/scott/Repo/9vm/9vm-arm64` on `aarch64`/`arm64`.

The two runners boot different guests.  The x86 one boots the Inferno
`ipc.elf` with `-net-tap` and `-disk`; the ARM64 one (`9vm-arm64`) boots
the Harvey `Image` and exports the pod directory over virtio-9P, so its
command line has `-r <vm-root>`, `-tag host9p` and `-smp <vm.smp>`
instead.  `vm.smp` (default 1) is ignored by the x86 runner.

A *known* architecture mismatch is rejected before the VM starts: an
x86 ELF `vm.kernel` on an aarch64 host fails with

    pod library: runtime=9vm on arm64 needs an arm64 guest image,
    but /tmp/9vm-inferno/ipc.elf looks like x86; set vm.kernel to an
    image for this host

The ARM64 guest gets a tap too (`-net-tap`), and the agent writes a
`net.conf` the guest init understands:

    ip=10.0.0.2
    mask=255.255.255.0
    port=5750
    root=/mnt/host/data

init configures `ether0` from it and starts `/boot/netexport`, a small
read-only 9P2000 server (`sys/src/cmd/netexport` in harvey) rooted at the
pod's data directory.  The router dials the guest address exactly as it
does for an x86 pod.  Writes are refused: a pod publishes data, it does
not accept writes into the host tree through the VM.

## Applications

`apps/` is an app catalog.  An app is a pod, a data tree, and a Dis server.
The calendar and files apps use Inferno's `export` Dis application to serve
their data trees; `apps/notes` is a writable Limbo service with a persistent
9vm image.

```sh
unshare -Urn .venv/bin/fleetd --manifest apps/
9p -a 'tcp!127.0.0.1!5655' read /apps       # the tablet registry
9p -a 'tcp!127.0.0.1!5655' read /calendar.status
9p -a 'tcp!127.0.0.1!5655' read /files/hello.txt
```

An app namespaces its own tree.  The calendar exports `calendar/` and
`calendar.status`; the files app exports `files/` and `files.status`; the
notes service exports `notes/`.  The fleet namespace merges those roots at
the top level, so there are no per-service prefixes for the client to know.

`apps/calendar/data` is rendered from Radicale by
`./apps/sync-calendar.sh`.  See `apps/README.md` for the layout and how to
add a custom Dis app.

## Service registry

A pod is a 9P service, and the fleet's directory of them is an Inferno
registry (registry(4)), the shape 9p.zone uses for its public registry at
`tcp!registry.9p.zone!6675`.  Host data reaches 9P only through the pod
that serves it: the pod's 9vm gets the data as its own `-r` root and its
guest exports it.  Clients find a service in the registry and mount its dial
string; they never see host paths.

```sh
fleetd --manifest pods/ --registry 'tcp!127.0.0.1!6675' --advertise 10.0.0.1
```

fleetd posts one entry per service with a healthy replica.  The dial string
is the service's router, the one stable endpoint:

```text
tcp!10.0.0.1!5662 name payload type fileserver source local runtime 9vm
```

fleetd keeps each entry's `new` file open, and the registry strikes an entry
off when that file closes.  So an entry goes when its service scales to
zero or loses its last healthy replica, and all of them go when fleetd stops
or dies; nothing has to expire.  A changed attribute is written to the open
entry; a changed dial string, or an attribute the pod no longer has, posts a
new entry.  A dial string another poster already holds is skipped and
retried on the next pass.  If the registry is unreachable fleetd keeps
running and reposts everything once it answers; `fleetctl status` shows
each service's `registered` dial string, or none.

A router on a wildcard address (`listen_host=0.0.0.0`) is posted under
`--advertise`, or the host's name without it.

Pod keys:

```text
registry=off                     keep this pod out of the registry
registry.description=my notes    any registry.<attr> is posted as <attr>
registry.mode=ro
```

`name`, `type fileserver`, `source local` and `runtime` are posted for every
service; a `registry.<attr>` key overrides them.  `source` is the field the
fleet metadata design merges on (`source=local|fleet`).

Clients use the registry as on 9p.zone:

```rc
mount -A tcp!127.0.0.1!6675 /mnt/registry       # Inferno
srv tcp!127.0.0.1!6675 registry /mnt/registry    # 9front
cat /mnt/registry/index
```

`find` is opened read-write: write `attr value` pairs (`*` matches any
value), then read from offset 0.

Any registry(4) will do.  A local one is `ndb/registry` under emu, exported
the way 9p.zone runs its own:

```sh
emu-g -r $PURGATORIO sh -c "ndb/cs; mkdir -p /tmp/reg; \
    mount {ndb/registry} /tmp/reg; \
    listen -A 'tcp!127.0.0.1!6675' {export /tmp/reg &}; sleep 1000000000"
```

The registry cannot be an `emu` pod yet: that runtime runs its Dis program
once per connection, and every connection would get its own empty registry.

Still to do for providers:

- **Live data.** `data=` copies a host directory into the VM root, so a
  guest's writes never reach the original.  A provider serving a host
  directory read-write needs it as its live root, refused unless it is under
  roots fleetd is configured to allow.
- **Export mode.** `export.mode=ro|rw` should become the guest's export
  command line (Inferno `export`, Harvey `netexport`, which is read-only
  today) and the posted `mode`, rather than a hand-written `registry.mode`.
- **Web.** The admin panel should list the registry as the fleet's services
  and choose a provider pod's directory and mode.

The registry is liveness only.  Which pod may serve which directory, and who
may mount it, are durable grants for the fleet metadata store
(hellatablet's `docs/FLEET-METADATA.md`).

## Fleet namespace

`fleetd --namespace-port 5655` publishes one 9P tree for the tablet.
The listener is on `127.0.0.1` by default; add `--namespace-host 0.0.0.0`
or a veth address for a tablet on another host.  The daemon writes the
resulting address to `state/fleet.addr`; put that line in the tablet's
`tab/fleet.addr`.

```text
/apps                 libtab app registry, rendered from live pods
/pods                 pod definitions
/pods/<name>          write to create/update; remove to delete
/ctl                  write scale/restart/delete/reload commands
/status               fleet summary
/calendar/...         merged service roots
/calendar.status
```

An agent creates a tile by writing a pod file to `/pods/<name>`:

```text
Tcreate /pods "weather" 0666 OWRITE
Twrite "schema=fleet\nname=weather\nruntime=9vm\n..."
Tclunk
```

`base_port` is optional for a created pod; the agent picks a free range.
`/apps` gains the tile as soon as the pod is applied, and removing
`/pods/weather` stops its replicas and removes the tile.  Deleting a
`persistent=true` pod keeps its `state/<name>.img`, so recreating the same
name restores the data.  The same commands are available from a shell:

```sh
.venv/bin/fleetctl apply weather.pod
.venv/bin/fleetctl apps
.venv/bin/fleetctl delete weather
```

A pod becomes a tile when it has any `app.*` key:

```text
app.title=Weather
app.dis=weather
app.mode=service
app.snap=fleet/weather.status
app.context=calendar:
```

At least one of `app.title` or `app.dis` opts the pod in.  `app.snap`
defaults to `fleet/<name>.status`; `app.context` is passed through to the
tablet (`calendar:`, `files:...`).  A pod without `app.*` is
infrastructure only and gets no home tile.

A tile can also be a plain launcher for a local Dis program: set
`replicas=0` and `app.mode=once` with `app.dis` pointing at the program.
No backend starts, but the tile is published and tapping it launches the
program the same way a local registry entry does.

## Installing apps

There are two different Dis application kinds, and they have different
install targets:

| Kind | Runs in | Installed by | Surface |
| --- | --- | --- | --- |
| **Server app** | the 9vm / Inferno fleet | fleetd pod (`runtime=9vm`) | serves 9P; no tablet tile |
| **Client app** | a Wada client | `.dis` on the client + registry entry | tablet tile |

**The admin web panel is the install surface for both.**  Open
**Install** and choose *Install server app* or *Install client app*.
The panel can upload the `.dis`, write the pod/registry, and push a
client `.dis` over adb.

### Server apps

A server app is a Dis program that runs in the VM and serves 9P.  The
panel writes the `.dis` under `apps/<name>/`, generates a pod, and
applies it through fleetd:

```text
schema=fleet
kind=pod
name=notes-server
replicas=1
runtime=9vm
listen_host=0.0.0.0
vm.ram=512
payload=/home/scott/Repo/fleet-9p/apps/notes-server/notes.dis
guest_dis=/n/host/payload.dis
health.path=notes-server/status
```

There is deliberately no `app.*` block: a server app is infrastructure
and does **not** create a tablet tile.  Pair it with a client app when a
Wada UI is wanted.

The shell equivalent is a normal pod apply:

```sh
.venv/bin/fleetctl apply notes-server.pod
```

### Client apps

A client app is a Dis program that runs on a Wada tablet and appears as
a tile.  For the simple case:

```sh
.venv/bin/fleetctl app add weather ./dis/wada/weather.dis --title Weather
```

It copies the `.dis` to `/data/local/tmp/inferno/dis/wada/` on the
client (via adb) and adds the registry entry to the fleet's `apps`
document.  The tile appears within a few seconds; no view rebuild,
daemon restart, or pod is involved.

Common options:

```text
--title TITLE        tile label (default: capitalised name)
--mode once|service  once: tap launches; service: respawn in background
--snap NAME          status file shown on the tile and in details
--no-push            only write the registry; the .dis is already there
--force              replace an existing entry with this name
--registry PATH      edit another registry (default: FLEET_APPS or
                     ~/Repo/harvey/util/fleet/apps)
```

The result is just this block:

```text
name=weather
title=Weather
dis=/dis/wada/weather.dis
mode=once
```

List and remove entries with:

```sh
.venv/bin/fleetctl app list
.venv/bin/fleetctl app remove weather
```

The panel writes to the static content registry (`<content>/apps`), so
every Wada client that mounts `fleet/apps` sees the tile.  The `.dis`
push targets one client, or all connected clients when several are
attached; push it to every client that should run the app.

`mode=once` is the right choice for an interactive app.  `mode=service`
is for a background program that `applaunch` should keep alive.

## From an LLM

The LLM should not write pod syntax.  `fleet_create_tile` is the tool:

```text
fleet_create_tile(
  name="weather",
  title="Weather",
  content="18° clear\nwind 4 km/h",
  files={"today": "18° clear\n", "forecast": "20° sun\n"})
```

The daemon writes `state/tiles/weather/data/weather/...`, creates the
pod, starts the replicas, and publishes the tile.  The same operation is
available as a shell command:

```sh
.venv/bin/fleetctl tile create weather --title Weather \
  --content "18° clear" --file today="18° clear"
.venv/bin/fleetctl tile list
.venv/bin/fleetctl tile delete weather
```

`--ttl SECONDS` makes an ephemeral tile; the daemon removes it and its
managed data when the deadline passes.

### Tiles from a file

The easiest authoring form is one `.tile` file:

```text
name=weather
title=Weather
# context=calendar:
# mode=service
# ttl=0
---
18° clear
wind 4 km/h
```

The body is the tile's index text; its first non-empty line becomes the
status snapshot.  `name` defaults to the file name; `title` to the name.

```sh
.venv/bin/fleetctl tile new weather      # writes weather.tile
.venv/bin/fleetctl tile apply weather.tile
```

A directory works too: `tile` (key/value metadata), `index` (body), and
any other files become `files=` entries under the tile:

```text
weather/
  tile          name=weather, title=Weather, context=...
  index         the body
  today         18° clear
  forecast/tomorrow  20° sun
```

`fleetctl tile apply weather/` accepts either form.  The same creation is
available in the admin panel as **Install → New fleet tile**, and over MCP
as `fleet_create_tile`.  The daemon still owns the pod, host 9P service,
health check, and gate; the author only writes the tile.

`scripts/fleet_mcp.py` exposes the fleet as MCP tools:

```text
fleet_status        services, replicas, health
fleet_list_tiles    published tiles
fleet_apps          raw tablet registry
fleet_create_tile   create from a title and content/files
fleet_delete_tile   stop and remove a tile
fleet_read_tile     read fleet/<name>/<path>
fleet_scale         change a backend's replica count
fleet_restart       restart every replica of a service
fleet_logs          tail one replica log
fleet_autonomy      observe, suggest, or execute
fleet_pending       approval queue and audit
fleet_approve       apply a pending change
fleet_abort         discard a pending change
```

### Approval gate

The fleet has three autonomy modes:

```text
observe   audit the request; change nothing
suggest   queue the request; the tablet Watch approves it
execute   apply immediately
suggest   the default; queue the change for approval
```

`fleet/autonomy` is readable and writable.  In `suggest` mode,
`fleet/pending` holds the oldest proposed change as libtab:

```text
schema=pending

id=6f2c1a8b9d0e
kind=tile
summary=create tile weather: Weather
action=create
name=weather
title=Weather
detail=18° clear
```

The tablet writes the id (or nothing for the oldest) to `fleet/approve`
or `fleet/abort`.  `fleet/audit` lists the recent decisions.  The Watch
view reads these files, shows the proposal, and its approve/abort
buttons apply it.  This is the tablet-side authorization for the agent:
it can propose a tile, but Watch decides whether the home screen changes.

The shell equivalents are:

```sh
fleetctl autonomy suggest
fleetctl pending
fleetctl approve
fleetctl abort
```

Register it as a local stdio MCP server:

```json
{
  "mcp": {
    "fleet": {
      "type": "local",
      "command": ["/usr/bin/python3",
                  "/home/scott/Repo/fleet-9p/scripts/fleet_mcp.py"],
      "environment": {
        "FLEET_SOCKET": "/home/scott/.local/state/fleetd/fleetd.sock"
      }
    }
  }
}
```

The tool descriptions tell the model when to use them: a tile is the
tablet's unit of "put this on my home screen", `content` is the status
line and `files` are the sub-pages.  No 9P client, pod parser, or daemon
restart is exposed to the model.


## Admin web panel

`scripts/fleet_web.py` is the browser edge of the control plane.  It is
an **admin ops and install surface**, not a user surface: Media Player,
Calendar, Files, Chat, and Watch stay on the tablet as client apps.

```text
browser ── HTTP/JSON ──> fleet-web ── Unix socket ──> fleetd
                              │                         │
                              ├── /proc: standalone 9vm │
                              ├── state/*.log: replicas  │
                              └── static fleet dir: apps, media, calendar
```

HTTP exists **only** at this browser edge.  The control plane, the MCP
edge, the tablet, and every service keep speaking the Unix socket or 9P.

### Run

```sh
cd /home/scott/Repo/fleet-9p

# fleetd first; the panel exits if the daemon does not answer
.venv/bin/fleetd --manifest apps/ \
  --socket ~/.local/state/fleetd/fleetd.sock \
  --state  ~/.local/state/fleetd \
  --namespace-host 0.0.0.0 --namespace-port 5658

# then the admin edge
.venv/bin/python scripts/fleet_web.py --host 127.0.0.1 --port 5661
```

The panel is a client, not a standalone dashboard: it sends a `status`
request to the control socket before it binds, waits up to `--wait`
seconds (default 30; `0` fails immediately), and exits with an error if
fleetd is not there.  The Grid view itself reads a host directory,
`--grid` or `FLEET_GRID_DIR` (default `~/.local/state/fleetd/grid`):

```
grid/assign/<vmid>   declarative mount set, written by this panel
grid/status/<vmid>   published by the VM's mountd
grid/vms/<vmid>/     state, host, capacity (agent); desired (panel)
```

The VM agents mount this tree over 9P.  The panel can move a mount
between VMs, remove it, add one, and write a VM's desired state; the host
agent still owns starting/stopping VMs.  `fleet-web.service` is `Requires=` and `BindsTo=`
`fleetd.service`, so the pair starts and stops together.  If fleetd dies
while the panel is up, the page reports the error until the panel is
restarted.

Bind additional admin addresses by repeating `--host`:

```sh
.venv/bin/python scripts/fleet_web.py \
  --host 127.0.0.1 --host 192.168.2.10 --host 'fd00::10' --port 5661
```

`FLEET_WEB_BIND=127.0.0.1,192.168.2.10` and `FLEET_WEB_PORT` are the
environment equivalents.  Loopback is the default.  Bind a LAN or Ygg
address only on a trusted network.

### Authentication

The first run generates `~/.config/fleetd/web-token` (mode `0600`) and
prints only its path:

```sh
cat ~/.config/fleetd/web-token
```

Sign in with that token.  The browser receives an `HttpOnly`,
`SameSite=Strict` cookie.  Scripts can use a bearer token instead:

```sh
TOKEN=$(cat ~/.config/fleetd/web-token)
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:5661/api/overview
```

To rotate, delete the token file and restart the panel.  `--read-only`
serves every view but refuses all POST actions.

### Views

| View | Contents |
| --- | --- |
| Overview | fleetd state, services with scale, pending approvals |
| Services | replicas, ports, PIDs, restarts, pod spec, replica logs; scale, restart, delete, reload |
| Grid | grid VMs, per-mount state, assignments; move, remove, and add mounts; start/stop VMs |
| Approvals | autonomy mode, pending change cards, approve/abort |
| Install | server apps (9vm), client apps (Wada), uploads, client push, and fleetd tiles |

Mutating calls require a JSON body, the `X-Fleet-Request: 1` header, and
a matching `confirm` value (`service`, pod name, or `reload`).  The UI
asks for typed confirmation on restart, delete, and reload.  Every admin
action appends a row to `<state>/web-audit.log`.

The panel keeps the read-only probes off the control surface.  The test
VM and the static content namespace are still reported by `/api/vm`,
`/api/content` and `/api/overview` for scripts and the MCP edge, but the
panel does not start, stop, or restart either.

### API

```text
GET  /api/health                      unauthenticated liveness
GET  /api/overview                    everything the UI polls
GET  /api/grid                        grid VMs, mounts, assignments, state
GET  /api/services/<name>             status + pod text + logs
GET  /api/logs                        available replica logs
GET  /api/logs/<service>/<index>      tail of one replica log
GET  /api/vm                          standalone 9vm probe
GET  /api/clients                     adb-visible Wada clients
GET  /api/content                     static content fleet probe
GET  /api/config                      paths and start command (no token)

POST /api/autonomy                    {mode}
POST /api/approve | /api/abort        {id?}
POST /api/scale                       {service, replicas, confirm}
POST /api/restart | /api/delete       {service, confirm}
POST /api/reload                      {confirm:"reload"}
POST /api/apply                       {name?, text, confirm}
POST /api/grid/move                   {name, from, to, confirm}
POST /api/grid/remove                 {name, vm, confirm}
POST /api/grid/add                    {vm, name, addr, spec, port, confirm}
POST /api/grid/vm                     {vm, desired, confirm}
POST /api/server/add                  {name, data?|source, filename?, replicas?, ram?, health_path?, persistent?, force?, confirm}
POST /api/apps/add                    {name, data?|source, filename?, title?, mode?, snap?, device?, push?, force?, confirm}
POST /api/apps/remove                 {name, confirm}
```

`data` is a base64 `.dis` upload; `source` is a host path.  For a client
app, `device` is an adb serial or `all`; the registry entry itself is
shared.

`fleet-web.addr` is written under the state directory with the URLs it
is listening on.  A systemd user unit is in `systemd/fleet-web.service`.


## Use

```sh
python3 -m venv .venv
.venv/bin/pip install -e /path/to/py-9p
.venv/bin/pip install -e .

.venv/bin/fleetd --manifest pods/ --namespace-port 5655
.venv/bin/fleetctl status
.venv/bin/fleetctl scale calendar 5
.venv/bin/fleetctl scale calendar 1
.venv/bin/fleetctl apply weather.pod
.venv/bin/fleetctl delete weather
.venv/bin/fleetctl stop

# browser edge (admin only; start fleetd first)
.venv/bin/python scripts/fleet_web.py --host 127.0.0.1 --port 5661
```

The router is a normal 9P server endpoint:

```sh
9p -a 'tcp!127.0.0.1!5657' read /calendar.status
mount -A tcp!127.0.0.1!5657 /n/cal       # Inferno / 9front
```

## How the router works

- It answers `Tversion` itself.
- It chooses a backend on `Tauth`/`Tattach`, opens a backend connection, and
  repeats the version/attach handshake.
- If an unauthenticated `Tattach` fails on one replica, it tries the next
  healthy one before reporting the error.
- After `Rattach` it forwards frames unchanged in both directions.  Fids and
  tags need no translation because one client connection maps to one backend
  connection.
- `round-robin` rotates per connection.  `user-hash` hashes
  `uname + "\0" + aname`, so a user's namespace is stable.
- A dead backend closes its clients; the client reconnects and the router
  selects a healthy replica.

## Failure behavior

- The router only selects replicas whose last health probe passed.  A
  failed replica is drained immediately for **new** attaches.
- After `health.failures` consecutive failed probes (default 3), the pod is
  restarted even if the VM process is still alive: the old VM is killed, its
  tap is removed, and a fresh VM gets a new private root image.
- If the process exits by itself, it is restarted after the agent's
  `restart_delay` (default 1 s).
- A connection that was already attached to the failed replica is closed.
  The client sees EOF and must reconnect; the new attach is routed to a
  healthy replica.
- If every replica is unhealthy, `Tattach` returns
  `Rerror: no healthy backends` until one recovers or restarts.
- `fleetctl status` reports `healthy`, consecutive `failures`, and
  `restarts` per replica.
- If the daemon itself dies, systemd restarts it; on startup it reaps stale
  `9vm` processes whose `-r` root is under the daemon's state directory.

## Limits

- Single host: replicas are local processes (host commands, hosted `emu-g`,
  or native 9vm guests).
- Persistent state is an opt-in guest root image (`persistent=true`) and is
  safe only with `replicas=1`; there are no separate volumes yet.
- No authentication on the router or the fleet namespace; put them on
  loopback or a trusted network, or front them with the same dp9ik boundary
  planned for `radicale-9p`.
- The router assumes every backend accepts the same `msize` (8192 by
  default) and exposes the same tree.  Mixed service versions are not
  coordinated.
- Health is a read of one path.  A service that can answer the health path
  but not serve the full tree will still receive traffic.
- The sample data services use host 9P (`process`); the 9vm runtime is
  for compute guests.  Rootless compute uses hostfs (`-r`) for input and
  output rather than a TAP-backed guest 9P server.

The next layer is a node agent plus a controller: nodes register, the
controller schedules replicas, and the router watches the resulting endpoint
set.  The current manifest already separates `command`, `base_port`,
`listen`, and `health`, so the scheduler can reuse it.

## Tests

```sh
.venv/bin/python -m pytest
```

The tests start real `py9p.FileServer` backends, exercise round-robin,
health filtering, user-hash stability, and the no-backend error path.  The
agent test starts two replicas, scales to three, verifies the router sees
all three, scales back to one, and checks the manifest was rewritten.
The registry tests run Inferno's `ndb/registry` under `emu-g` (skipped when
`emu-g` is absent) and check posting, attribute updates, withdrawal, a
dial string held by another poster, an unreachable registry, and fleetd
posting healthy pods and withdrawing them on scale-to-zero and stop.
