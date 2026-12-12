# The jail runtime

Harborbox's second runtime. Instead of an OpenSandbox container held open per
sandbox, every command a sandbox runs gets its own
[bubblewrap](https://github.com/containers/bubblewrap) jail on this host,
against a system that belongs to the sandbox. It is selected with
`HARBORBOX_RUNTIME_BACKEND=jail`; the default is still `opensandbox`, and
nothing changes for a deployment that does not set it.

It exists because Harborbox is becoming the Toolspoke agent runner. Toolspoke
keeps its agent loop (eve) outside any sandbox; what it sends Harborbox is a
stream of short, one-shot processes -- a CLI, a stdio MCP server spoken to for
one call, an agent's file and terminal operations -- against files and
installs that have to outlive any one of them. That shape does not need a
container per project held open for minutes and snapshotted when idle. It
needs a jail that exists while a command runs, and a system that stays:
`apt-get install`, `npm install -g` and `pip install` done once are there for
every later command.

The HTTP API, the queue, admission and the scheduler are unchanged: a caller
cannot tell which runtime it is talking to, except that starts are faster and
an idle sandbox costs nothing.

## What a sandbox is

| | OpenSandbox runtime | Jail runtime |
| --- | --- | --- |
| A sandbox | A container, running from start to pause | A folder (`system/`, `workspace/`, `tmp/`) and a cgroup; nothing runs between commands |
| A command | A process inside that container, via execd | One bubblewrap jail, made for it and gone when it ends |
| `/` | The template image's own writable layer | An overlay: the template image, unpacked once per host and shared read-only, under the sandbox's own `system/upper` |
| `/workspace`, `/tmp` | Inside the container | The sandbox's own folders, bound read-write |
| Start | Container create, 1-30 s | Folders and a cgroup, milliseconds once the image is on the host |
| Idle | Memory held until a pause; pause takes a snapshot | Disk only; a cold pause unmounts the system, the next command mounts it again |
| Kill | Container and snapshot deleted | System unmounted, then folders deleted |
| Limits | Docker memory, CPU, pids | cgroup v2 `memory.max` (no swap), `cpu.max`, `pids.max` per sandbox |
| Network | Docker bridge (outbound open) | None: the jail has only loopback |

Each jail gets fresh user, mount, PID, IPC, UTS and cgroup namespaces and no
network namespace of the host's. Inside, it is root (uid/gid 0) of its own
user namespace, which is what lets `apt-get` and `dpkg` work, but with every
capability dropped (`--cap-drop ALL`). Outside, it is one unprivileged host
account, `HARBORBOX_JAIL_HOST_UID`/`_GID` (100000 by default), that owns
nothing on the host but the sandboxes' files. It cannot make user namespaces
of its own (`--disable-userns`), has no controlling terminal, and its environment
is exactly the image's `Env` plus the request's `env` -- nothing of the
Harborbox process leaks in. When the command exits, or is killed for its
timeout, everything it started dies with it.

Concurrent commands in one sandbox share its folders and its memory and CPU
ceilings, but not a process table: each sees only its own processes.

## The sandbox's system

A sandbox's `/` is an overlayfs mount at `<sandbox>/root`:

- lower: the template's unpacked image, shared read-only by every sandbox made
  from it;
- upper: `<sandbox>/system/upper`, which receives every change a command makes
  outside `/workspace` and `/tmp`;
- `redirect_dir=on`, so a folder that came from the image can be renamed.
  dpkg renames folders on every install; without the option the rename fails
  with EXDEV and `apt-get install` fails with it.

Harborbox mounts it on the host, as root, and the jail binds the finished
mount as `/`. Two things force that rather than an overlay made inside the
jail: the kernel refuses `redirect_dir` on a mount made inside a user
namespace, and bubblewrap's own `--overlay` needs 0.11, newer than Debian 12
or Ubuntu 24.04 ship. So Harborbox runs as root, and runs each jail through
`setpriv --reuid/--regid --clear-groups` as the host account. Run as anyone
else (a laptop), it logs a warning and the jails run as that user.

The mount lasts until a cold pause, a kill or a reboot; the next command,
resume or start mounts it again from the same folders, so nothing is lost.

### apt inside a sandbox

Unpacking adds `/etc/apt/apt.conf.d/99harborbox-sandbox` with
`APT::Sandbox::User "root";`: apt drops to `_apt` to download, and the jail
maps no such user. A harmless warning remains on every install,
`chown to root:adm of file /var/log/apt/term.log failed`, because the `adm`
group is not mapped either. apt also needs the network, which jails do not
have yet (see "Not done yet").

Checked by hand on Ubuntu 24.04's image: `apt-get update`, then
`apt-get install jq ripgrep python3-minimal curl`, all as fake root with no
capabilities; after an unmount and remount, all of them were still installed.

### When the template's image changes

A sandbox keeps the image it started on for its whole life: `state.json`
records the unpacked folder, and a later command or resume uses that folder
even if the template now points at a newer image. Overlayfs does not support
changing a lower layer under an existing upper one; files the sandbox
changed would silently shadow, or be shadowed by, the new image's.

So a new base reaches an agent only through a new sandbox. Toolspoke already
does this when a project changes template: copy `/workspace` across, retire
the old sandbox. System installs do not come across; the agent runs them
again, or Toolspoke replays a list it keeps (for example `apt-mark
showmanual` read from the old sandbox before it is retired).

If a pinned image's folder is missing (deleted by hand), a sandbox that has
changed nothing takes the template's current image; one with changes is
refused, saying to start a new sandbox, rather than laid over an image it was
not built on. Any future sweep of old images must skip folders a sandbox's
`state.json` still names.

### Disk

An idle sandbox costs only its upper layer plus its `/workspace` and `/tmp`.
The image is paid once per host. Measured on Ubuntu 24.04: the image is about
84 MB, and the upper layer after `apt-get update` and installing jq, ripgrep
and python3-minimal was 111 MB, most of it apt's package lists. Running
`apt-get clean` and removing `/var/lib/apt/lists/*` after installing should bring
that down to roughly the size of what was installed. Quotas are not done yet.

## Files

There is no daemon inside a sandbox, so the file endpoints read and write the
sandbox's folders from the host. The sandbox controls what is in those
folders, including symlinks to anywhere, so every path is walked one component
at a time from a descriptor for the sandbox's own folder with `O_NOFOLLOW`. A
symlink anywhere on a path is refused, never followed. Only `/workspace/...`
and `/tmp/...` are reachable; a relative path is taken under `/workspace`.
Files and folders made this way are handed to the host account, so commands
inside own them.

## Images

The template builder already pushes every template to the registry. The jail
runtime pulls the image over the registry's HTTP API (no Docker daemon),
verifies every blob against its digest, and applies the layers in order into
`$HARBORBOX_JAIL_STATE_ROOT/rootfs/<manifest digest>-u<uid>`, owned by the
host account so its files are root's inside the jail. That folder is then the
shared lower layer of every sandbox made from the template. Unpacking refuses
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
| `HARBORBOX_JAIL_HOST_UID`, `_GID` | `100000` | The unprivileged host account every jail runs as; never 0. Pick one no other service uses |
| `HARBORBOX_JAIL_SETPRIV_PATH` | `setpriv` | util-linux `setpriv`, used to switch to that account |
| `HARBORBOX_JAIL_MOUNT_PATH`, `_UMOUNT_PATH` | `mount`, `umount` | Used to mount and unmount each sandbox's system |

`HARBORBOX_REGISTRY_USERNAME`, `_PASSWORD`, `_INSECURE` and `_TIMEOUT_SECONDS`
apply as they do to the builder.

## Deploying it

Not yet deployed anywhere. Before it serves traffic, check on the server:

1. **Root on the host.** Harborbox mounts an overlay per sandbox and switches
   each jail to the host account, so it runs as root, and is simplest as a
   systemd service on the host. In a container it would need `CAP_SYS_ADMIN`
   and a profile that allows both mounts and user namespaces, which is most of
   what the container was for. The state root must be on a filesystem that
   overlayfs accepts as an upper layer (ext4 or XFS, not another overlay).
2. **User namespaces.** `setpriv --reuid=100000 --regid=100000 --clear-groups
   -- bwrap --unshare-all --unshare-user --disable-userns --ro-bind / / true`
   must exit 0. Docker's default seccomp and AppArmor profiles refuse this
   inside a container. Ubuntu 24.04 also
   restricts unprivileged user namespaces through AppArmor
   (`kernel.apparmor_restrict_unprivileged_userns`); bubblewrap then needs an
   AppArmor profile that allows `userns`. The rootless builder hit the same
   restriction; `deploy/apparmor/harborbox-buildkit` is how it was solved.
3. **cgroup v2 delegation.** As a systemd service, `Delegate=memory cpu pids`
   gives Harborbox its own subtree; move the Harborbox process into a leaf
   (for example `.../harborbox.service/api`) and point
   `HARBORBOX_JAIL_CGROUP_ROOT` at a sibling (`.../harborbox.service/sandboxes`).
   cgroup v2 only hands controllers to a folder's children if the folder holds
   no processes itself, and startup says so if it does. `cgroup.kill` needs
   Linux 5.14 or newer.
4. **The API's own limits.** In the bundled Compose file the API container has
   `mem_limit: 768m` and `pids_limit: 256`. Under the jail runtime every
   sandbox runs below the API's own cgroup, so those become the limit for all
   sandboxes together. Size them for the sandboxes, or run on the host.
5. **The registry.** The API is on the `control` network and the registry on
   `build`, and the registry's host port is bound to loopback. Running on the
   host, `127.0.0.1:5050` works as `HARBORBOX_JAIL_REGISTRY_ENDPOINT`.
6. **A Toolspoke template.** Start one sandbox from the real Toolspoke
   template, run `node -e 1` and a stdio MCP through `/processes`, install a
   package with apt, restart Harborbox and check it is still there, and time
   a cold and a warm start.

## Not done yet

- **Network.** Jails have none. Toolspoke tools that call out (a CLI that
  talks to an API, an MCP that fetches) and `apt-get install` will fail until
  an egress path exists: a per-sandbox network namespace whose only route is
  a proxy that enforces an allow list (package mirrors and the APIs a
  workspace's toolkits need) and refuses private ranges.
- **Disk quotas.** A sandbox's upper layer and folders can grow until the disk
  is full. Per-sandbox quotas need XFS project quotas (the state root on XFS)
  or a periodic size check.
- **Admission.** Admission still reserves each running sandbox's memory
  ceiling, as it does for containers, so density is no better than before
  until admission counts only sandboxes with a command running.
- **Old images.** Unpacked images are never removed; a sweep should remove
  folders no sandbox's `state.json` names, never one a sandbox is pinned to.
- **gVisor.** For untrusted callers, a jail could run its command under
  `runsc do` instead of directly. An option, not the default.
- **Long-lived processes.** No background jobs or MCP servers kept warm
  between calls; each call starts its process, as Toolspoke already does.

## For Toolspoke

Nothing in Toolspoke has to change to use this runtime: it creates sandboxes,
runs processes and reads files through the same endpoints.

A sandbox's files and installs live as long as the sandbox does, and Harborbox does not
care what a sandbox stands for. That leaves Toolspoke free to choose the scope:

- An agent bound to a project uses the project's sandbox, as every agent
  does today, and works in its own folder under `/workspace`.
- An agent left unbound (the default) gets a sandbox of its own, created with
  `metadata.agentId` instead of `metadata.projectId`, so its folder is its own
  and it sees only the toolkits and credentials granted to it.

Binding or unbinding an agent later, or moving it to a newer template image,
is the same move Toolspoke already makes when a project changes template:
export the old `/workspace`, import it into the new sandbox, retire the old
one. System installs are redone in the new sandbox (see "When the template's
image changes").
