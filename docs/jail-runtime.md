# The jail runtime

Harborbox's second runtime. Instead of an OpenSandbox container held open per
sandbox, every command a sandbox runs gets its own
[bubblewrap](https://github.com/containers/bubblewrap) jail on this host,
against a folder that belongs to the sandbox. It is selected with
`HARBORBOX_RUNTIME_BACKEND=jail`; the default is still `opensandbox`, and
nothing changes for a deployment that does not set it.

It exists because Harborbox is becoming the Toolspoke agent runner. Toolspoke
keeps its agent loop (eve) outside any sandbox; what it sends Harborbox is a
stream of short, one-shot processes -- a CLI, a stdio MCP server spoken to for
one call, an agent's file and terminal operations -- against a folder that has
to outlive any one of them. That shape does not need a container per project
held open for minutes and snapshotted when idle. It needs a jail that exists
while a command runs, and a folder that stays.

The HTTP API, the queue, admission and the scheduler are unchanged: a caller
cannot tell which runtime it is talking to, except that starts are faster and
an idle sandbox costs nothing.

## What a sandbox is

| | OpenSandbox runtime | Jail runtime |
| --- | --- | --- |
| A sandbox | A container, running from start to pause | A folder (`workspace/`, `tmp/`) and a cgroup; nothing runs between commands |
| A command | A process inside that container, via execd | One bubblewrap jail, made for it and gone when it ends |
| `/` | The template image's own writable layer | The template image, unpacked once per host and shared read-only |
| `/workspace`, `/tmp` | Inside the container | The sandbox's own folders, bound read-write |
| Start | Container create, 1-30 s | Folders and a cgroup, milliseconds once the image is on the host |
| Idle | Memory held until a pause; pause takes a snapshot | Disk only; pause and resume only record the state |
| Kill | Container and snapshot deleted | Folders deleted |
| Limits | Docker memory, CPU, pids | cgroup v2 `memory.max` (no swap), `cpu.max`, `pids.max` per sandbox |
| Network | Docker bridge (outbound open) | None: the jail has only loopback |

Each jail gets fresh user, mount, PID, IPC, UTS and cgroup namespaces and no
network namespace of the host's. It runs as uid/gid 10001 (as
`sandbox/Dockerfile` does) with no capabilities, cannot make user namespaces of
its own (`--disable-userns`), has no controlling terminal, and its environment
is exactly the image's `Env` plus the request's `env` -- nothing of the
Harborbox process leaks in. When the command exits, or is killed for its
timeout, everything it started dies with it.

Concurrent commands in one sandbox share its folders and its memory and CPU
ceilings, but not a process table: each sees only its own processes.

## Files

There is no daemon inside a sandbox, so the file endpoints read and write the
sandbox's folders from the host. The sandbox controls what is in those
folders, including symlinks to anywhere, so every path is walked one component
at a time from a descriptor for the sandbox's own folder with `O_NOFOLLOW`. A
symlink anywhere on a path is refused, never followed. Only `/workspace/...`
and `/tmp/...` are reachable; a relative path is taken under `/workspace`.

## Images

The template builder already pushes every template to the registry. The jail
runtime pulls the image over the registry's HTTP API (no Docker daemon),
verifies every blob against its digest, and applies the layers in order into
`$HARBORBOX_JAIL_STATE_ROOT/rootfs/<manifest digest>`. That folder is then the
read-only `/` of every sandbox made from the template. Unpacking refuses
anything that would write outside the folder (`..`, absolute names, writes
through a symlink, hard links out), skips device files, and honours OCI
whiteouts and opaque folders. Layers must be gzip or uncompressed; zstd is
refused with a message saying so.

The registry is dialled at `HARBORBOX_JAIL_REGISTRY_ENDPOINT`, or at
`HARBORBOX_REGISTRY_PULL_ENDPOINT` when that is unset. The repository path
after the host is the one the builder pushed; only the address differs.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `HARBORBOX_RUNTIME_BACKEND` | `opensandbox` | `jail` selects this runtime |
| `HARBORBOX_JAIL_STATE_ROOT` | `/var/lib/harborbox/jail` | Unpacked images and sandbox folders. Must be on a disk no sandbox can see |
| `HARBORBOX_JAIL_BWRAP_PATH` | `bwrap` | bubblewrap 0.8 or newer (for `--disable-userns`) |
| `HARBORBOX_JAIL_CGROUP_ROOT` | unset | A cgroup v2 folder delegated to Harborbox, with `memory`, `cpu` and `pids` available and no processes of its own |
| `HARBORBOX_JAIL_ALLOW_UNLIMITED` | `false` | Required to run with no cgroup root (a laptop); startup refuses otherwise |
| `HARBORBOX_JAIL_REGISTRY_ENDPOINT` | the pull endpoint | How this process reaches the registry |

`HARBORBOX_REGISTRY_USERNAME`, `_PASSWORD`, `_INSECURE` and `_TIMEOUT_SECONDS`
apply as they do to the builder.

## Deploying it

Not yet deployed anywhere. Before it serves traffic, check on the server:

1. **User namespaces.** `bwrap --unshare-all --unshare-user --disable-userns
   --ro-bind / / true` must exit 0 as the user Harborbox runs as. Docker's
   default seccomp and AppArmor profiles refuse this inside a container, so
   the API either runs on the host (simplest: a systemd service) or in a
   container whose profile allows `unshare(CLONE_NEWUSER)`. Ubuntu 24.04 also
   restricts unprivileged user namespaces through AppArmor
   (`kernel.apparmor_restrict_unprivileged_userns`); bubblewrap then needs an
   AppArmor profile that allows `userns`. The rootless builder hit the same
   restriction; `deploy/apparmor/harborbox-buildkit` is how it was solved.
2. **cgroup v2 delegation.** As a systemd service, `Delegate=memory cpu pids`
   gives Harborbox its own subtree; move the Harborbox process into a leaf
   (for example `.../harborbox.service/api`) and point
   `HARBORBOX_JAIL_CGROUP_ROOT` at a sibling (`.../harborbox.service/sandboxes`).
   cgroup v2 only hands controllers to a folder's children if the folder holds
   no processes itself, and startup says so if it does. `cgroup.kill` needs
   Linux 5.14 or newer.
3. **The API's own limits.** In the bundled Compose file the API container has
   `mem_limit: 768m` and `pids_limit: 256`. Under the jail runtime every
   sandbox runs below the API's own cgroup, so those become the limit for all
   sandboxes together. Size them for the sandboxes, or run on the host.
4. **The registry.** The API is on the `control` network and the registry on
   `build`, and the registry's host port is bound to loopback. Running on the
   host, `127.0.0.1:5050` works as `HARBORBOX_JAIL_REGISTRY_ENDPOINT`.
5. **A Toolspoke template.** Start one sandbox from the real Toolspoke
   template, run `node -e 1` and a stdio MCP through `/processes`, and time a
   cold and a warm start.

## Not done yet

- **Network.** Jails have none. Toolspoke tools that call out (a CLI that
  talks to an API, an MCP that fetches) will fail until an egress path
  exists: a per-sandbox network namespace whose only route is a proxy that
  enforces an allow list and refuses private ranges.
- **Disk quotas.** A sandbox's folder can grow until the disk is full.
  Per-sandbox quotas need XFS project quotas or a periodic size check.
- **Admission.** Admission still reserves each running sandbox's memory
  ceiling, as it does for containers, so density is no better than before
  until admission counts only sandboxes with a command running.
- **Old images.** Unpacked images are never removed; a sweep should remove
  folders no sandbox points at.
- **gVisor.** For untrusted callers, a jail could run its command under
  `runsc do` instead of directly. An option, not the default.
- **Long-lived processes.** No background jobs or MCP servers kept warm
  between calls; each call starts its process, as Toolspoke already does.

## For Toolspoke

Nothing in Toolspoke has to change to use this runtime: it creates sandboxes,
runs processes and reads files through the same endpoints.

A sandbox's folder lives as long as the sandbox does, and Harborbox does not
care what a sandbox stands for. That leaves Toolspoke free to choose the scope:

- An agent bound to a project uses the project's sandbox, as every agent
  does today, and works in its own folder under `/workspace`.
- An agent left unbound (the default) gets a sandbox of its own, created with
  `metadata.agentId` instead of `metadata.projectId`, so its folder is its own
  and it sees only the toolkits and credentials granted to it.

Binding or unbinding an agent later is the same move Toolspoke already makes
when a project changes template: export the old folder, import it into the
new sandbox, retire the old one.
