"""The bubblewrap jail runtime: Harborbox without containers.

Harborbox started as the shared sandbox service for Onvo and Toolspoke, and
for that it drove OpenSandbox, which drives Docker. Toolspoke is now the only
product it has to serve, and Toolspoke's calls are short, one-shot processes
(a CLI, a stdio MCP server spoken to for one call, the agent's file and
terminal operations) against a folder that should outlive any one sandbox.
That shape does not need a container per project held open for minutes. It
needs a jail that exists while a command runs and a folder that stays.

So this package is a second `SandboxRuntime`, selected with
`HARBORBOX_RUNTIME_BACKEND=jail`. The API, the queue, admission and the
scheduler are unchanged; only what runs a command changes:

- `rootfs`: a template's image, pulled once from the registry the builder
  already pushes to, unpacked into a read-only folder shared by every sandbox
  made from it.
- `bwrap`: the bubblewrap command line for one jail -- that read-only root,
  the sandbox's own writable `/workspace` and `/tmp`, fresh namespaces, no
  network, no capabilities.
- `cgroup`: a cgroup v2 folder per sandbox carrying its memory, CPU and
  process ceilings. Ceilings, not reservations: an idle sandbox costs nothing.
- `files`: file operations done from the host on the sandbox's own folders,
  never following a symlink out of them.
- `runtime`: the `SandboxRuntime` that puts those together.

The design note is the Toolspoke agent sandbox design doc; this is its first
phase with eve kept as the agent and only the runtime replaced.
"""
