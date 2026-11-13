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

## Notes

Notes is the first writable Limbo app, not an `export` wrapper:

```text
apps/notes/notesfs.b
apps/notes/notesfs.dis   (built)
apps/notes.pod
```

`notesfs` creates `/notes` in the guest root, writes `/notes/status` and
`/notes/README`, and calls `sys->export(fd, "/notes", EXPASYNC)`.  The
client creates one file per note; the filename is the title and the file
body is plain text.  It is a normal writable 9P tree.

The pod sets `persistent=true` and `replicas=1`.  The agent keeps a
persistent root image at `state/notes.img` and reuses it across VM and
daemon restarts, so notes survive a restart.  A second replica would
share that image and must not be used for stateful data.

Build and run:

```sh
make -C apps/notes
unshare -Urn .venv/bin/fleetd --manifest apps/
9p -a 'tcp!127.0.0.1!5666' read /status
```

Creating and writing a note is ordinary 9P:

```text
Tcreate <root> "note1" 0666 OWRITE
Twrite "first note
"
Tread  "first note
"
```

The tablet still needs its Notes portal: a `TileView` of note files, a
detail/editor, and `p9_create`/`p9_remove` in the Wada client.  The
existing native Notes view is a single scratchpad; the portal is the
multi-note UI over this service.

## Custom apps

A custom app is a Limbo program that calls `sys->export(fd, dir,
EXPASYNC)` after `listen` gives it fd 0/1, or a program that builds its
own 9P tree.  Put the `.dis` in the Purgatorio root (or copy it into the
per-VM host root) and set `guest_cmd` in the pod:

```text
guest_cmd=listen -A tcp!*!{port} {/n/host/myapp.dis {index}}
```

`{port}` and `{index}` are substituted per replica.
