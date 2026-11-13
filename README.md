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

## Use

```sh
python3 -m venv .venv
.venv/bin/pip install -e /path/to/py-9p
.venv/bin/pip install -e .

.venv/bin/fleetd --manifest ~/.config/fleetd/manifest.json
.venv/bin/fleetctl status
.venv/bin/fleetctl scale calendar 5
.venv/bin/fleetctl scale calendar 1
.venv/bin/fleetctl stop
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

## Limits

- Single host: replicas are local subprocesses.
- No persistent volumes or per-replica storage.
- No authentication on the router; put it on loopback or a trusted network,
  or front it with the same dp9ik boundary planned for `radicale-9p`.
- The router assumes every backend accepts the same `msize` (8192 by
  default) and exposes the same tree.  Mixed service versions are not
  coordinated.
- Health is a read of one path.  A service that can answer the health path
  but not serve the full tree will still receive traffic.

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
