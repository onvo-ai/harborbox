import re
from functools import lru_cache
from typing import Literal

from opensandbox.models.sandboxes import SandboxImageAuth, SandboxImageSpec
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The one statically registered template. Everything else is a Dockerfile a
# product brought itself.
BASE_TEMPLATE = "base"

# A template built from a caller's Dockerfile. The digest keeps the image name a
# pure function of the template name, so resolution never reads the database.
CUSTOM_TEMPLATE_NAME = re.compile(r"^custom-[0-9a-f]{12}$")

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HARBORBOX_",
        env_file=".env",
        extra="ignore",
    )

    api_key: str = "change-me"
    # Which deployment this is. Two things read it, both in telemetry.py: it
    # becomes the `deployment.environment` resource attribute on every span and
    # log, and anything outside {production, staging} exports under a `-dev`
    # service name so a local stack pointed at the estate's ingester cannot be
    # mistaken for the real one. Defaults to development because that is the
    # answer that is safe to be wrong about.
    environment: str = "development"
    execution_secret_key: SecretStr = SecretStr(
        "local-development-secret-change-me"
    )
    database_url: str = "postgresql+asyncpg://harborbox:harborbox@postgres/harborbox"
    # `create_async_engine`'s own defaults -- pool_size 5, max_overflow 10, a
    # ceiling of 15 -- were never deliberately sized for this workload; until
    # DEV-2400 nothing here set them at all, so 15 was simply whatever
    # SQLAlchemy ships with. DEV-2400: the idle-sandbox reaper hit
    # `QueuePool limit of size 5 overflow 10 reached` in production on
    # 2026-09-15T15:05:18Z, with all 15 checked out at once.
    #
    # The query that timed out was the reaper's own idle-sandbox read, which
    # does not itself hold a connection across anything slow -- so the
    # exhaustion was caused by concurrent holders elsewhere, not by that read.
    # Two call sites turned out to be doubling their own connection use for no
    # reason: `Scheduler._admit_available_jobs` was calling `capacity()` --
    # two HTTP round trips to OpenSandbox's control plane, only *then* its own
    # DB session -- while still holding its own FOR-UPDATE-locked session
    # open, and four `/v1` handlers (`ensure_ready`, `resume_sandbox`,
    # `get_execution`, `get_capacity`) did the same nested inside their
    # request-scoped session. Both are fixed: `_admit_available_jobs` now
    # calls `capacity()` before opening its session, and `capacity()` takes an
    # optional `session` so a caller that already has one open passes it in
    # instead of opening a second (see `Scheduler.capacity`). Together that
    # roughly halves the connections a concurrent burst of capacity checks
    # needs.
    #
    # That fix alone does not justify leaving the ceiling where it was,
    # though: this one process serves every product's sandbox traffic through
    # a scheduler loop polling every `scheduler_poll_seconds`, a reaper every
    # `reaper_poll_seconds`, one `asyncio.Task` per in-flight execution, and
    # one warm-pool reconciler per pooled template -- independent loops that
    # were never sized against each other, and 15 was never chosen with their
    # overlap in mind. Doubled to 30 (10 + 20), not raised further: Postgres
    # here (compose.yaml) is dedicated to harborbox alone, at its own default
    # `max_connections` of 100, and this remains the only process talking to
    # it (see the `Scheduler` class docstring on why a second replica needs a
    # different locking story before it could share this database), so 30
    # leaves wide headroom on the server side rather than guessing at a number
    # nothing here actually measures traffic against. If 30 is not enough,
    # that is a reason to measure concurrency and revisit deliberately -- not
    # to raise it again on the next occurrence.
    database_pool_size: int = Field(default=10, ge=1)
    database_max_overflow: int = Field(default=20, ge=0)
    opensandbox_domain: str = "opensandbox:8080"
    opensandbox_protocol: Literal["http", "https"] = "http"
    opensandbox_api_key: SecretStr = SecretStr("change-me-opensandbox")
    opensandbox_use_server_proxy: bool = True
    # `ConnectionConfig.request_timeout` for every ordinary control-plane call
    # the runtime makes, and the connect/ready bound on an *already-started*
    # sandbox. Deliberately short, and deliberately no longer the budget for a
    # cold start -- see `sandbox_start_timeout_seconds` below.
    opensandbox_ready_timeout_seconds: float = Field(default=30.0, gt=0)
    # The budget for one cold start: the create POST plus the readiness wait,
    # and the same for a resume. Split out of
    # `opensandbox_ready_timeout_seconds` for DEV-2032, which is worth stating
    # plainly because the old shared 30s was actively harmful in two ways at
    # once.
    #
    # It was too short for the thing it bounded. Cold starts were measured at
    # 20-31s under production-like concurrency, i.e. inside their own margin,
    # so a start that was merely slow tripped it -- and a tripped start used to
    # be recorded as a dead sandbox. That half is fixed in the runtime: a
    # timeout on this path now raises `SandboxStartTimeoutError`, which leaves
    # the row retryable rather than `failed`.
    #
    # And it was too *long* for everything else sharing it, which is why the
    # fix is a separate field rather than a raise of the old one. That value is
    # the per-request bound on every control-plane call, including ones on the
    # error path (see `oom_diagnostic_timeout_seconds`, which exists precisely
    # because inheriting 30s there was already too much). Sizing a cold start
    # honestly and sizing a single HTTP call honestly are different questions
    # and they now have different answers.
    #
    # The number is not a margin added to the 20-31s measurement -- that
    # measurement is a sample from one loaded shared box, and adding a guess to
    # it would just be a bigger guess. It is derived from the bound it must not
    # cross: `lazy_start_wait_timeout_seconds` is when the *caller* stops
    # waiting, and this must outlast that so the caller always gets the
    # retryable "still starting" answer rather than watching the start die
    # first. `refuse_a_start_budget_the_caller_can_pre_empt` enforces exactly
    # that, so raising either number without the other fails at startup.
    sandbox_start_timeout_seconds: float = Field(default=120.0, gt=0)
    # Bounds the live get_sandbox_info() lookup _detect_memory_exceeded makes
    # on every runtime error (14 call sites) to work out whether a failure was
    # an OOM kill. It is a diagnostic, not a critical path: without its own
    # short bound it inherits ConnectionConfig.request_timeout
    # (opensandbox_ready_timeout_seconds, 30s by default), which would let a
    # degraded control plane add up to another 30s on top of every error --
    # worst exactly when callers can least afford to wait longer.
    oom_diagnostic_timeout_seconds: float = Field(default=3.0, gt=0)
    # While a command runs, how often to ask OpenSandbox whether its sandbox
    # is still alive. Under gVisor an OOM kills the whole sandbox, network
    # stack included, so the command's output stream is never closed and the
    # SDK, which reads it with no timeout, would wait forever. This is how a
    # dead sandbox is noticed in seconds rather than never.
    execution_liveness_poll_seconds: float = Field(default=2.0, gt=0)
    # The backstop behind that check: no command is waited on for longer than
    # its own timeout plus this. execd enforces the timeout inside the
    # sandbox, which is no help once execd is gone.
    execution_deadline_grace_seconds: float = Field(default=15.0, ge=0)
    opensandbox_snapshot_timeout_seconds: float = Field(default=300.0, gt=0)
    docker_base_url: str | None = None
    # The one image Harborbox ships. Products no longer get a template each:
    # they own a Dockerfile and POST it, which is the only way to build now.
    # This exists to be something to build FROM, and to give a warm pool
    # somewhere to live.
    base_image: str = "harborbox-sandbox-base:local"
    template_image_prefix: str = "harborbox-sandbox"
    template_version: str = "local"

    # Address of the rootless BuildKit daemon, e.g.
    # "tcp://buildkit-gateway:1234". Set it and template builds stop touching
    # the Docker socket entirely; leave it unset and they keep going through
    # `docker build -` against the local daemon, which is the pre-registry
    # behaviour.
    #
    # A `unix://` address is still accepted -- it is the strongest form, since
    # a socket needs no shared network at all -- but the bundled deployments no
    # longer use one: the builder is a separate Compose project so that the
    # network an orchestrator attaches to it reaches nothing, and a socket
    # cannot cross projects. See compose.builder.yaml.
    builder_address: str | None = None
    # Mutual TLS for a `tcp://` builder. Required, not optional: see
    # `refuse_an_unauthenticated_tcp_builder` below for why unauthenticated
    # TCP would be worse than the socket it replaced.
    builder_tls_ca_cert: str | None = None
    builder_tls_cert: str | None = None
    builder_tls_key: str | None = None
    # Only needed when the name dialled is not one of the server certificate's
    # subject alternative names -- an IP address, say, or a host alias that was
    # not known when the certificate was issued.
    builder_tls_server_name: str | None = None
    # Both endpoints address the same registry and must agree on everything
    # after the host part; see Settings.push_image_for_template and
    # docs/arbitrary-dockerfile-templates.md section 10.3. Unset on both means
    # no registry: images stay in the local daemon's store.
    #
    # The push endpoint is how the builder dials the registry over the build
    # network; the pull endpoint is how the *Docker daemon* reaches it from the
    # host, which is why they differ in the bundled Compose deployment.
    registry_push_endpoint: str | None = None
    registry_pull_endpoint: str | None = None
    registry_username: str | None = None
    registry_password: str | None = None
    # BuildKit does not inherit the Docker daemon's implicit
    # "localhost is insecure" rule, so a plain-HTTP registry has to be declared.
    registry_insecure: bool = True
    registry_timeout_seconds: float = Field(default=30.0, gt=0)
    sandbox_network: str = "harborbox-net"
    # Read by nothing under the OpenSandbox runtime, which is the only runtime
    # there is. It belonged to the direct-Docker provider, where a sandbox sat
    # on an `internal: true` network and `egress: true` attached this second
    # one. OpenSandbox starts every sandbox on its own `network_mode = "bridge"`
    # (the `[docker]` block in the compose files), so every sandbox has
    # outbound internet whatever this is set to and whatever `egress` the
    # caller sent -- `tests/e2e_onvo_readiness.py` asserts exactly that. Kept
    # so existing deployments' env vars still parse; it is not a control.
    sandbox_egress_network: str | None = None
    sandbox_runtime: str | None = None
    # Which `SandboxRuntime` runs sandboxes. `opensandbox` is the container
    # runtime every existing deployment uses. `jail` runs each command in its
    # own bubblewrap jail on this host, against the sandbox's own saved
    # system and folders; see `harborbox.jail` and docs/jail-runtime.md.
    runtime_backend: Literal["opensandbox", "jail"] = "opensandbox"
    # Where the jail runtime keeps unpacked template images (`rootfs/`) and
    # each sandbox's folders (`sandboxes/`). Must not be on a filesystem a
    # sandbox can see.
    jail_state_root: str = "/var/lib/harborbox/jail"
    jail_bwrap_path: str = "bwrap"
    # The jail runtime runs as root, to mount each sandbox's system, and
    # switches to this one unprivileged host account (with `setpriv`) for
    # every command. Inside its jail that account is root with no
    # capabilities; outside it owns nothing but the sandboxes' files. Pick an
    # id no person or service on the host uses.
    jail_host_uid: int = Field(default=100000, ge=1)
    jail_host_gid: int = Field(default=100000, ge=1)
    jail_setpriv_path: str = "setpriv"
    jail_mount_path: str = "mount"
    jail_umount_path: str = "umount"
    jail_nsenter_path: str = "nsenter"
    # A jail's only way out is Harborbox's egress proxy, which lets through
    # the package mirrors (`harborbox.jail.egress.DEFAULT_ALLOW`), the hosts
    # here (comma-separated; `*.example.com` covers names under it) and the
    # sandbox's own `egressAllow` metadata, on ports 80 and 443, to public
    # addresses only. Needs root; off, or without root, jails have no network.
    jail_egress_enabled: bool = True
    jail_egress_allow: str = ""
    # Where the proxy listens inside each sandbox (127.0.0.1); every sandbox
    # has its own loopback, so one port serves them all.
    jail_egress_port: int = Field(default=3128, ge=1, le=65535)
    # A cgroup v2 folder delegated to this process, holding no processes of
    # its own. Each sandbox gets its memory, CPU and process ceilings below it.
    # Unset means no ceilings, which only `jail_allow_unlimited` permits.
    jail_cgroup_root: str | None = None
    jail_allow_unlimited: bool = False
    # How this process dials the template registry. The repository path after
    # the host is the same one the builder pushes; only the address differs,
    # as it does between the push and pull endpoints. Defaults to the pull
    # endpoint.
    jail_registry_endpoint: str | None = None

    total_memory_mb: int | None = Field(default=None, ge=512)
    host_memory_reserve_percent: int = Field(default=25, ge=5, le=90)
    host_memory_reserve_min_mb: int = Field(default=1024, ge=256)
    platform_memory_reserve_mb: int = Field(default=512, ge=128)
    emergency_available_memory_mb: int = Field(default=512, ge=128)
    sandbox_memory_budget_mb: int | None = Field(default=None, ge=128)

    default_sandbox_memory_mb: int = Field(default=512, ge=128)
    max_sandbox_memory_mb: int = Field(default=4096, ge=128)
    default_sandbox_cpu: float = Field(default=1.0, gt=0)
    max_sandbox_cpu: float = Field(default=4.0, gt=0)
    max_parallel_cpu: float | None = Field(default=None, gt=0)
    # What the API stores on the row and reports back as `pids_limit`. It does
    # not set the limit: OpenSandbox applies the `pids_limit` in the `[docker]`
    # block of its own config (compose.yaml, compose.internal-tools.yaml) to
    # every container. Until 2026-11-12 this said 128 while OpenSandbox applied
    # 4096, so the API reported a limit 32 times tighter than the real one.
    # Both are 1024 now, and tests/test_compose_deployment.py fails if they
    # ever disagree again. Change the two together.
    sandbox_pids_limit: int = Field(default=1024, ge=16)
    sandbox_tmpfs_mb: int = Field(default=128, ge=16)

    # Reaper — reclaims sandboxes nothing will come back for. See reaper.py.
    reaper_enabled: bool = True
    reaper_interval_seconds: int = Field(default=300, ge=10)
    # A sandbox starts lazily on its first execution, so `created` is normal
    # briefly. Fifteen minutes is far longer than any legitimate start.
    reaper_stuck_created_after_seconds: int = Field(default=900, ge=60)
    # `starting` is a RESERVED_SANDBOX_STATES member, so a start that gets
    # abandoned there -- rather than the primary fix in
    # `Scheduler._ensure_running` catching it -- holds real capacity, unlike
    # a stuck `created` row. Shorter than reaper_stuck_created_after_seconds
    # on purpose: five minutes is generous over every start budget that
    # feeds into it (sandbox_start_timeout_seconds and
    # lazy_start_wait_timeout_seconds combined top out well under this), so
    # anything still `starting` this long is abandoned, not slow. Defence in
    # depth, not the primary fix -- and since DEV-2032 it is also the backstop
    # for a start that timed out and left its row retryable: nobody coming
    # back to retry it is exactly the case this sweeps.
    reaper_stuck_starting_after_seconds: int = Field(default=300, ge=30)
    # Long enough that a failure is still there when someone comes to look.
    reaper_failed_retention_hours: int = Field(default=24, ge=1)
    # `pooled` / `pooling` rows are left over from the warm pool that lived in
    # this table until 0.2.0 (see the comment in `create_sandbox`). Nothing
    # creates them any more and nothing adopts them, but they are
    # RESERVED_SANDBOX_STATES members. On 2026-11-12 production still had four
    # from 2026-08-05 with no container behind them, each reserving 768 MB:
    # 3,072 MB of a 10,686 MB budget, held for 99 days. An hour is far longer
    # than the old pool ever took to warm a sandbox.
    reaper_legacy_pooled_after_seconds: int = Field(default=3600, ge=60)
    # A `paused_cold` sandbox keeps a filesystem snapshot until someone kills
    # it. Nothing did: 205 such rows on 2026-11-12, 204 of them idle for more
    # than 30 days. 0 disables. With the default `max_sandbox_lifetime_seconds`
    # the lifetime sweep kills these first, at one day old; this is the
    # backstop for a deployment that raises or disables that lifetime.
    reaper_paused_cold_retention_days: int = Field(default=30, ge=0)
    # How long a `killed` sandbox row and a finished execution row are kept
    # for inspection before they are deleted. 0 disables. Production held
    # 21,910 killed sandboxes and 123,373 executions (250 MB, 89,760 of them
    # older than 30 days) on 2026-11-12 because nothing ever deleted either.
    reaper_killed_retention_days: int = Field(default=30, ge=0)

    warm_pool_enabled: bool = True
    # Keyed by template name, so a `custom-<hash>` image a product built can be
    # pooled exactly like the base. This used to be one field per product
    # template, which stopped working the moment products started bringing
    # their own images -- and warm starts are worth ~3s, so losing them for
    # everything but the base would have been a real regression.
    warm_pool: dict[str, int] = Field(default_factory=lambda: {"base": 1})
    warm_pool_warmup_concurrency: int = Field(default=2, ge=1, le=16)
    warm_pool_reconcile_seconds: float = Field(default=2.0, gt=0)
    warm_pool_idle_ttl_seconds: int = Field(default=900, ge=60)
    warm_pool_release_after_inactivity_seconds: int = Field(default=300, ge=0)
    warm_pool_acquired_timeout_seconds: int = Field(default=86_400, ge=60)
    warm_pool_release_on_shutdown: bool = True

    base_template_memory_mb: int = Field(default=512, ge=128)
    base_template_cpu: float = Field(default=1.0, gt=0)
    # Repository prefixes a caller's `FROM` may name, matched after Docker's
    # implicit `docker.io/library/` expansion. This is the supply-chain control:
    # `RUN` can install anything, so what a build *starts from* is the only part
    # still worth constraining. The static bases are appended automatically --
    # callers should always be able to build on our own templates.
    template_from_allowlist: frozenset[str] = frozenset({"docker.io/library"})
    template_max_dockerfile_bytes: int = Field(default=65_536, ge=256)
    template_max_dockerfile_instructions: int = Field(default=200, ge=1)
    # Build contexts. The byte cap applies twice: to the uploaded archive, and
    # to the sum of its members' declared sizes, so a tarball that compresses to
    # nothing and expands to gigabytes is refused without being expanded.
    template_max_context_bytes: int = Field(default=33_554_432, ge=1024)
    template_max_context_files: int = Field(default=2000, ge=1)
    template_context_root: str = "/var/lib/harborbox/build-contexts"
    template_max_concurrent_builds: int = Field(default=2, ge=1, le=32)
    template_build_timeout_seconds: float = Field(default=1800.0, gt=0)
    template_gc_enabled: bool = True
    template_gc_max_idle_days: int = Field(default=14, ge=1)
    template_gc_interval_seconds: float = Field(default=3600.0, gt=0)

    max_queue_depth: int = Field(default=1000, ge=1)
    max_concurrent_executions_per_sandbox: int = Field(default=1, ge=1, le=32)
    # Not the tick it used to be. The scheduler is woken by a notification when
    # something is enqueued (see notify.py); this is the fallback timeout that
    # makes a missed notification cost one interval instead of stalling, and
    # the interval on which deferred work is rescanned for capacity.
    scheduler_poll_seconds: float = Field(default=0.25, gt=0)
    # How long an SSE stream waits before emitting a keepalive. Completion
    # arrives by notification, so this only bounds silence on the wire.
    execution_stream_keepalive_seconds: float = Field(default=15.0, gt=0)
    scheduler_scan_limit: int = Field(default=100, ge=1)
    queue_aging_seconds: int = Field(default=60, ge=1)
    # Caps a queued command's payload. Named for the code endpoint it was
    # written for; kept under that name so existing deployments' env vars
    # keep working.
    max_code_bytes: int = Field(default=262_144, ge=1024)
    max_output_bytes: int = Field(default=8_388_608, ge=1024)
    max_upload_bytes: int = Field(default=157_286_400, ge=1024)
    default_execution_timeout_seconds: int = Field(default=30, ge=1)
    max_execution_timeout_seconds: int = Field(default=600, ge=1)
    default_idle_timeout_seconds: int = Field(default=300, ge=0)
    # Ceiling on any sandbox's `idle_timeout_seconds`. A caller could ask for
    # any value, and 0 meant "never suspend", so one request bought a sandbox
    # that held its CPU and memory for as long as the caller liked. Requests
    # above this, and 0, are clamped to it rather than refused (see
    # `clamp_idle_timeout`). Production callers send 180 and 300.
    max_idle_timeout_seconds: int = Field(default=3600, ge=1)
    # The longest any sandbox may exist, measured from `created_at`. Native
    # /v1 sandboxes had no maximum at all: in November 2026 a trial account
    # kept a public shell (ttyd behind a tunnel) alive in one for an hour, and
    # nothing would have stopped it at a week. Enforced by
    # `Scheduler._terminate_expired_sandboxes`; activity does not extend it.
    # One day matches `max_sandbox_timeout_seconds = 86400` in the OpenSandbox
    # config and `warm_pool_acquired_timeout_seconds` below. 0 disables.
    max_sandbox_lifetime_seconds: int = Field(default=86_400, ge=0)

    # The hot tier of the idle ladder. A sandbox idle for this long is frozen
    # (`paused_memory`) rather than snapshotted: CPU is released, the container
    # and its warm interpreter survive, and resuming is an unfreeze rather than
    # a fresh container built from a snapshot. It goes cold at
    # `idle_timeout_seconds` as before, so this only inserts a cheap-to-undo
    # step in front of the expensive one. 0 disables the tier and restores the
    # previous running -> paused_cold behaviour.
    hot_pause_idle_seconds: int = Field(default=60, ge=0)
    # A frozen sandbox still holds its full memory reservation, so without a cap
    # the hot tier would quietly consume the admission headroom that live work
    # needs. Freezing stops at this total and everything above it goes straight
    # to cold. 0 disables the tier the same way as above.
    hot_pause_budget_mb: int = Field(default=2048, ge=0)
    # Budget for an HTTP request (a file operation, or a PATCH that touches the
    # sandbox) that lands on a not-yet-running sandbox and triggers the same
    # lazy start command and process creation have always benefited from. Sized
    # to match the full cold-start budget a first execution gets end to end:
    # container create plus health check, which since the kernel's removal is
    # all there is to wait for. If it elapses the start is not aborted, only the
    # caller's wait: see `Scheduler.ensure_sandbox_ready`.
    #
    # A client's own request timeout must sit above this, or the retryable 503
    # it produces can never reach that client -- the read times out first and
    # the whole branch goes unobservable (DEV-1996). The e2e suite's client
    # pins itself against this number for exactly that reason; see
    # `SERVER_LAZY_START_WAIT_TIMEOUT_SECONDS` in tests/live_client/client.py.
    lazy_start_wait_timeout_seconds: float = Field(default=60.0, gt=0)
    reaper_poll_seconds: float = Field(default=5.0, gt=0)

    def clamp_idle_timeout(self, requested: int) -> int:
        """Bring a requested idle timeout under `max_idle_timeout_seconds`.

        Clamped, not refused: a 422 would break an old client that still sends
        a large value or 0, for no gain -- the caller cannot tell a sandbox
        suspended at the cap from one suspended at the value it asked for
        until it has been idle that long. 0 used to mean "never suspend",
        which is the longest timeout there is, so it becomes the cap too.
        """
        if requested == 0 or requested > self.max_idle_timeout_seconds:
            return self.max_idle_timeout_seconds
        return requested

    @property
    def docker_kwargs(self) -> dict[str, str]:
        return {"base_url": self.docker_base_url} if self.docker_base_url else {}

    @property
    def template_images(self) -> dict[str, str]:
        return {BASE_TEMPLATE: self.base_image}

    def derived_template_image(
        self, template: str, conformance_version: str | None = None
    ) -> str:
        """Return a derived template's unqualified image reference.

        The tag carries the conformance layer version, so rebuilding a template
        for a new layer writes a new tag instead of overwriting the old one.
        That matters twice over: sandboxes keep using the old image until the
        new one is ready, and opensandbox only pulls on a cache miss, so a
        rewritten tag would never reach a host that had already pulled it.
        None is the unversioned tag every image built before DEV-2611 has.
        """
        tag = self.template_version
        if conformance_version is not None:
            tag = f"{tag}-{conformance_version}"
        return f"{self.template_image_prefix}-{template}:{tag}"

    def _qualify(self, endpoint: str | None, reference: str) -> str:
        """Address `reference` through `endpoint`, leaving the repository path alone.

        The endpoint is only how a client dials the registry, so push and pull
        may use different ones for the same store. Everything after the host
        must therefore stay byte-identical between the two -- see
        `push_image_for_template`.
        """
        return f"{endpoint}/{reference}" if endpoint else reference

    def push_image_for_template(
        self, template: str, conformance_version: str | None = None
    ) -> str:
        """Return the reference BuildKit pushes to, dialled from its own network.

        Differs from `image_for_template` only in the host part. The Docker
        daemon that later pulls the image reaches the same registry by a
        different address, and a mismatch below the host would only surface at
        sandbox create, long after the build reported success.
        """
        return self._qualify(
            self.registry_push_endpoint,
            self._unqualified_image(template, conformance_version),
        )

    def entrypoint_for_template(self, template: str | None) -> list[str]:  # noqa: ARG002 - see docstring
        """Return what opensandbox runs as the sandbox's bootstrap command.

        Not the image's CMD — opensandbox ignores that and runs whatever the
        create request passes, so this is the only place a sandbox's long-lived
        process is decided.

        Every template now idles. This used to branch: anything that ran Python
        started a Jupyter server here, because execd runs bash itself but
        proxied Python to a server nothing else would start. That server cost
        ~3 s of boot and ~197 MB resident in every sandbox to serve one
        endpoint, `POST /v1/sandboxes/{id}/executions`, which has since been
        removed outright -- it had no caller. Nothing in the sandbox needs a
        long-lived process of its own any more, so there is no branch to make.

        The `template` argument is kept because callers pass it and a future
        template may want its own bootstrap; it is deliberately unused today.
        """
        return ["tail", "-f", "/dev/null"]

    def is_custom_template(self, template: str) -> bool:
        """Whether this names a raw-Dockerfile template.

        Everything that is not the statically registered base is one of
        these: a Dockerfile some product sent.
        """
        return CUSTOM_TEMPLATE_NAME.fullmatch(template) is not None

    def is_known_template_name(self, template: str) -> bool:
        """Whether the name is well-formed. Existence and readiness need the DB."""
        return (
            template in self.template_images or self.is_custom_template(template)
        )

    def _unqualified_image(
        self, template: str | None, conformance_version: str | None = None
    ) -> str:
        if template is None:
            message = "a registered sandbox template is required"
            raise KeyError(message)
        image = self.template_images.get(template)
        if image is not None:
            return image
        if self.is_custom_template(template):
            return self.derived_template_image(template, conformance_version)
        raise KeyError(template)

    def image_for_template(
        self, template: str | None, conformance_version: str | None = None
    ) -> str:
        """Return the reference stored on the template row and sent to opensandbox.

        This is the pull side: opensandbox passes it straight through to the
        Docker daemon, which resolves it from the host rather than from any
        container network.
        """
        return self._qualify(
            self.registry_pull_endpoint,
            self._unqualified_image(template, conformance_version),
        )

    def jail_image_for_template(
        self, template: str | None, conformance_version: str | None = None
    ) -> str:
        """Return the reference the jail runtime pulls a template's image from."""
        return self._qualify(
            self.jail_registry_endpoint or self.registry_pull_endpoint,
            self._unqualified_image(template, conformance_version),
        )

    @property
    def effective_from_allowlist(self) -> frozenset[str]:
        """The configured prefixes, plus every image this deployment ships.

        A caller building on `harborbox-sandbox-relaydeck` is using a base we
        built and pushed ourselves, so requiring an operator to allowlist it by
        hand would only ever produce a confusing refusal.
        """
        ours = {
            self._qualify(self.registry_push_endpoint, image).rsplit(":", 1)[0]
            for image in self.template_images.values()
        }
        ours |= {
            self._qualify(
                self.registry_push_endpoint, f"{self.template_image_prefix}-"
            ).rstrip("-")
        }
        return self.template_from_allowlist | ours

    def image_spec_for_template(
        self, template: str | None, conformance_version: str | None = None
    ) -> SandboxImageSpec | str:
        """Return what to hand opensandbox as the image for a create call.

        opensandbox accepts registry credentials only per request -- it has no
        server-side credential store -- so a private registry means every
        create, warm-pool refill included, carries the auth. A deployment with
        no registry keeps passing the bare name, which is what the local daemon
        wants.
        """
        image = self.image_for_template(template, conformance_version)
        if not (self.registry_username and self.registry_password):
            return image
        return SandboxImageSpec(
            image,
            auth=SandboxImageAuth(
                username=self.registry_username, password=self.registry_password
            ),
        )

    @property
    def template_resources(self) -> dict[str, tuple[int, float]]:
        return {BASE_TEMPLATE: (self.base_template_memory_mb, self.base_template_cpu)}

    @property
    def warm_pool_sizes(self) -> dict[str, int]:
        """Pool sizes by template name, base and custom images alike.

        A product's own `custom-<hash>` template can be pooled by naming it
        here. Nothing validates that the name exists: a pool for a template
        that was never built simply never fills, which is the same outcome as
        setting it to zero and far better than refusing to start.
        """
        if not self.warm_pool_enabled:
            return dict.fromkeys(self.warm_pool, 0)
        return dict(self.warm_pool)

    def resources_for_template(self, template: str | None) -> tuple[int, float]:
        """Return static sizing for a template name.

        Any per-template override lives in the database and is applied by
        `harborbox.templates.resolve_template`, which is async and therefore the
        only place allowed to read it.
        """
        if template is None:
            message = "a registered sandbox template is required"
            raise KeyError(message)
        resources = self.template_resources.get(template)
        if resources is not None:
            return resources
        if self.is_custom_template(template):
            # A product's own image has no static sizing: the row it was
            # created with carries it, and `resolve_template` applies that.
            # These defaults only matter before the row is read.
            return (self.default_sandbox_memory_mb, self.default_sandbox_cpu)
        raise KeyError(template)

    @property
    def builder_is_tcp(self) -> bool:
        return (self.builder_address or "").startswith("tcp://")

    @model_validator(mode="after")
    def refuse_an_unauthenticated_tcp_builder(self) -> "Settings":
        """Refuse to start against a buildkitd on TCP with no client certificate.

        The builder used to be reached over a unix socket in a volume shared
        with this container, which meant no network could reach it at all. It
        moved to TCP for a deployment reason -- the builder is now its own
        Compose project, because every network its container joins is a network
        a caller's build step can reach, and an orchestrator that appends its
        own project network to every service made "joins only the build
        network" false in production.

        That trade is only worth making if reaching the port is not the same as
        being able to build. A build step *can* reach the port: the gateway
        that fronts it sits on the build network by construction. So an
        unauthenticated TCP buildkitd would hand every caller-supplied `RUN` a
        build daemon -- strictly worse than the socket it replaced, and the
        failure would be silent, because builds would work perfectly.

        buildkitd's own side of this is `[grpc.tls] ca`, which makes it require
        and verify a client certificate. This is the client side of the same
        decision, refusing at startup rather than at the first build.
        """
        if not self.builder_is_tcp:
            return self
        missing = [
            name
            for name, value in (
                ("HARBORBOX_BUILDER_TLS_CA_CERT", self.builder_tls_ca_cert),
                ("HARBORBOX_BUILDER_TLS_CERT", self.builder_tls_cert),
                ("HARBORBOX_BUILDER_TLS_KEY", self.builder_tls_key),
            )
            if not value
        ]
        if missing:
            message = (
                f"{self.builder_address} drives buildkitd over TCP, which requires "
                f"mutual TLS; {', '.join(missing)} is unset. Anything that can reach "
                f"that port could otherwise build, and a caller's build step can "
                f"reach it. Generate the pair with scripts/gen-buildkit-certs.sh."
            )
            raise ValueError(message)
        return self

    @model_validator(mode="after")
    def refuse_a_start_budget_the_caller_can_pre_empt(self) -> "Settings":
        """Refuse a start budget the caller's own wait can outlive.

        Two nested deadlines guard one lazy start.
        `lazy_start_wait_timeout_seconds` is the outer one: how long the HTTP
        caller waits before being handed a retryable "still starting" 503,
        while the start carries on in the background.
        `sandbox_start_timeout_seconds` is the inner one: how long the start
        itself is allowed to take.

        If the inner is the shorter of the two it pre-empts the outer, and the
        outer branch stops being reachable through this path at all -- which is
        what shipped. At 30s inside 60s, a create slower than 30s ended the
        start before the caller's patience ran out, so the answer was always
        "this sandbox failed", never "it is still coming up". Cold starts were
        measured at 20-31s, so that was not a rare corner.

        Enforced at startup because the failure mode is silent otherwise: the
        system keeps working, it just answers the wrong one of two 503s under
        load. Deliberately the same shape as
        `test_live_client_retry.py`'s client/server pair (DEV-1996) -- the same
        crossing, one layer out, found the same way.
        """
        if self.sandbox_start_timeout_seconds <= self.lazy_start_wait_timeout_seconds:
            message = (
                f"sandbox_start_timeout_seconds "
                f"({self.sandbox_start_timeout_seconds:g}s) must exceed "
                f"lazy_start_wait_timeout_seconds "
                f"({self.lazy_start_wait_timeout_seconds:g}s). The inner bound is the "
                f"start's own budget and the outer one is only the caller's wait; "
                f"crossed, a slow start dies before the caller is told it is still "
                f"starting, and the retryable branch never fires."
            )
            raise ValueError(message)
        return self

    @model_validator(mode="after")
    def refuse_a_jail_runtime_it_cannot_run(self) -> "Settings":
        """Refuse a jail runtime with no limits or no image source, at startup.

        With no cgroup root every sandbox can take the host's whole memory,
        which is fine on a laptop and an outage on a server, so it has to be
        asked for by name. With no registry there is nowhere to pull a
        template's image from, and the first sandbox would fail instead.
        """
        if self.runtime_backend != "jail":
            return self
        if not self.jail_cgroup_root and not self.jail_allow_unlimited:
            message = (
                "HARBORBOX_RUNTIME_BACKEND=jail needs HARBORBOX_JAIL_CGROUP_ROOT for "
                "per-sandbox memory, CPU and process ceilings; set "
                "HARBORBOX_JAIL_ALLOW_UNLIMITED=true to run without them"
            )
            raise ValueError(message)
        if not (self.jail_registry_endpoint or self.registry_pull_endpoint):
            message = (
                "HARBORBOX_RUNTIME_BACKEND=jail pulls template images from a "
                "registry; set HARBORBOX_JAIL_REGISTRY_ENDPOINT or "
                "HARBORBOX_REGISTRY_PULL_ENDPOINT"
            )
            raise ValueError(message)
        return self

    @model_validator(mode="after")
    def validate_warm_pool_budget(self) -> "Settings":
        for template, (memory_mb, cpu) in self.template_resources.items():
            if memory_mb > self.max_sandbox_memory_mb:
                message = f"{template} template memory exceeds max sandbox memory"
                raise ValueError(message)
            if cpu > self.max_sandbox_cpu:
                message = f"{template} template CPU exceeds max sandbox CPU"
                raise ValueError(message)

        # Over the pools actually configured, not over the registered
        # templates: a pool may now name a product's own `custom-<hash>`
        # image, which has no static entry. `resources_for_template` falls back
        # to the deployment default for those, which is the same sizing the
        # pool will really reserve until its row is read.
        warm_memory = sum(
            count * self.resources_for_template(template)[0]
            for template, count in self.warm_pool_sizes.items()
        )
        warm_cpu = sum(
            count * self.resources_for_template(template)[1]
            for template, count in self.warm_pool_sizes.items()
        )
        if (
            self.sandbox_memory_budget_mb is not None
            and warm_memory > self.sandbox_memory_budget_mb
        ):
            message = "warm pool exceeds the aggregate sandbox memory budget"
            raise ValueError(message)
        if self.max_parallel_cpu is not None and warm_cpu > self.max_parallel_cpu:
            message = "warm pool exceeds the aggregate sandbox CPU budget"
            raise ValueError(message)

        """
        A pool that fits is not the same as a pool that leaves room.

        If the warm pool reserves everything but a sliver, any template larger
        than that sliver can never be admitted: its executions queue on
        `waiting_for: cpu` forever, because the budget is held by an idle pool
        that never yields it. That is a deadlock, and it presents as silence —
        a sandbox stuck in `created` with no error anywhere.

        Onvo Lite hit exactly this: pool 3.0, ceiling 4.0, onvo-lite needs 2.0.
        The check above passed it.

        "Largest" is the biggest template this configuration knows about: the
        registered base, plus anything named in the warm pool. Deliberately not
        `max_sandbox_cpu` -- that is a per-sandbox *ceiling*, not a size anyone
        asks for, and treating it as the largest template makes the check
        refuse the bundled defaults (a 1.0 pool against a 4.0 budget fails on a
        4.0 "largest"). A product sizes its own template per request and is
        bounded by admission at runtime, which is the right place for it.
        """
        largest_template_cpu = max(
            (self.resources_for_template(template)[1] for template in self.warm_pool_sizes),
            default=0.0,
        )
        largest_template_cpu = max(
            largest_template_cpu,
            *(cpu for _, cpu in self.template_resources.values()),
        )
        if (
            self.max_parallel_cpu is not None
            and warm_cpu + largest_template_cpu > self.max_parallel_cpu
        ):
            message = (
                f"warm pool leaves no CPU headroom: reserves {warm_cpu} of "
                f"{self.max_parallel_cpu}, but the largest template needs "
                f"{largest_template_cpu}. Raise max_parallel_cpu to at least "
                f"{warm_cpu + largest_template_cpu} or shrink the pool."
            )
            raise ValueError(message)
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
