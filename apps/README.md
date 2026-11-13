# Applications

An application is a pod plus a data tree and a Dis server.

The simplest app is a directory served by Inferno's `export` Dis
application:

```text
apps/calendar/
  calendar.pod
  data/
    calendar/index
    calendar/2026-11-13
    calendar.status
```

The pod copies `data` into the per-VM 9vm host root and runs:

```text
listen -A tcp!*!5750 {/dis/export.dis -a /n/host/data}
```

The guest sees `/n/host/data`; `export` serves it as 9P.  The router
connects to the guest and publishes the service endpoint.

## Run

```sh
# in an unprivileged user+net namespace for bridge/tap setup
unshare -Urn .venv/bin/fleetd --manifest apps/
```

`apps/` contains one `.pod` per app.  The data directories are ordinary
files; `calendar/` is the same contract the tablet already consumes.

## Calendar data

The committed calendar data is a sample.  Replace it from Radicale with:

```sh
RADICALE_CONFIG=/path/to/radicale/config \
  ./apps/sync-calendar.sh
```

The script writes `calendar/index`, `calendar/<date>` and
`calendar.status` into `apps/calendar/data` using the radicale-9p
snapshot renderer.  Restart the calendar replicas after a sync so each guest copies the new
data:

```sh
.venv/bin/fleetctl restart calendar
```

`reload` only re-reads pod definitions; it does not restart a healthy
replica.

## Custom apps

A custom app is a Limbo program that calls `sys->export(fd, dir,
EXPASYNC)` after `listen` gives it fd 0/1, or a program that builds its
own 9P tree.  Put the `.dis` in the Purgatorio root (or copy it into the
per-VM host root) and set `guest_cmd` in the pod:

```text
guest_cmd=listen -A tcp!*!{port} {/n/host/myapp.dis {index}}
```

`{port}` and `{index}` are substituted per replica.
