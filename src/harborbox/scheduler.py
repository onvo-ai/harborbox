from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.orm import selectinload

from harborbox.admission import Capacity, can_admit, reserve_memory
from harborbox.db import session_factory
from harborbox.errors import (
    SandboxMemoryExceededError,
    SandboxStartTimeoutError,
    SandboxUnavailableError,
)
from harborbox.execution_secrets import open_environment, scrub_environment
from harborbox.models import Execution, Sandbox, SandboxTemplate, utc_now
from harborbox.opensandbox_compat import expiration
from harborbox.schemas import (
    RuntimeCommandRequest,
    RuntimeProcessRequest,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from harborbox.config import Settings
    from harborbox.notify import ExecutionNotifier
    from harborbox.runtime_protocol import SandboxRuntime
    from harborbox.schemas import RuntimeExecutionResult
    from harborbox.template_builder import TemplateBuilder

logger = logging.getLogger(__name__)

ACTIVE_EXECUTION_STATES = ("admitted", "starting", "running")
# Memory is genuinely held by a pooled container, so it is reserved here. CPU is
# deliberately *not*: `capacity()` sums cpu over ("starting", "running") only, so
# an idle pool cannot eat the max_parallel_cpu budget and starve real executions
# — the failure mode that made every widget wait on `waiting_for: cpu`.
RESERVED_SANDBOX_STATES = (
    "starting",
    "running",
    # Claimed by a pause that is still taking its snapshot: the container is
    # still there, and so is its memory. See `Scheduler._claim_for_pause`.
    "pausing",
    "paused_memory",
    "pooling",
    "pooled",
)

# Public error-taxonomy code written to `execution.error.name` and returned
# to API clients (see presenters.py -> ExecutionResponse.error.name). This is
# a wire contract, not a Python identifier: it is deliberately decoupled from
# the `SandboxUnavailableError` class name so that renaming the exception
# class does not silently change what callers see and match against (a
# previous pass did exactly that; this is the fix). Do not rename this value
# to track a future class rename without a coordinated API change.
ERROR_NAME_SANDBOX_UNAVAILABLE = "SandboxUnavailable"

# Same wire-contract reasoning as ERROR_NAME_SANDBOX_UNAVAILABLE above: this is
# what `execution.error.name` carries over the API, kept as an explicit
# constant rather than a literal scattered across `_run_execution` so the two
# never drift independently of each other again.
ERROR_NAME_MEMORY_LIMIT_EXCEEDED = "MemoryLimitExceeded"

# Same wire-contract reasoning again. Distinct from ERROR_NAME_SANDBOX_UNAVAILABLE
# because the two call for opposite things from the caller: `SandboxUnavailable`
# means the sandbox is gone and the move is a new one, `SandboxStarting` means it
# was only slow to come up and the same sandbox is still worth retrying. Pairs
# with the `SANDBOX_STARTING` 503 code the HTTP path returns (DEV-1996).
ERROR_NAME_SANDBOX_STARTING = "SandboxStarting"

TERMINAL_EXECUTION_STATES = ("succeeded", "failed", "cancelled")

# What a caller is told when a sandbox has outlived
# `max_sandbox_lifetime_seconds`: the `value` beside
# ERROR_NAME_SANDBOX_UNAVAILABLE on a rejected execution, and the detail of
# the 409 `enqueue` returns. One constant so the two paths cannot drift.
OVER_AGE_DETAIL = "sandbox has reached its maximum lifetime"

# Ceiling on a failing reaper stage's own backoff (see `_run_reaper_stage`),
# on top of the ordinary `reaper_poll_seconds` cadence. Five minutes: long
# enough that a stage stuck behind something slow (the DB pool, OpenSandbox)
# stops adding to that pressure every few seconds, short enough that a fixed
# operator is felt within one checkup cycle rather than needing a restart.
REAPER_STAGE_BACKOFF_CAP_SECONDS = 300.0


def _as_utc(value: datetime) -> datetime:
    """Read a naive timestamp as UTC, which is what every stored one is."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def lazy_start_action(status: str) -> Literal["ready", "start", "unavailable"]:
    """Whether a request needing a running sandbox should proceed, start, or fail.

    Used by API endpoints that touch the runtime directly -- file I/O and the
    status-configuring PATCH -- which used to hard-require `running` and 409
    otherwise. Nothing but `create_execution`/`create_command`/`create_process`
    ever started a sandbox, so a sandbox whose first call was a file write
    (Onvo's own pattern: create, upload, transform) 409'd every time, even
    though `_ensure_running` already knows how to bring one up.

    Mirrors `may_start_execution`'s terminal check: `killed`/`failed`
    sandboxes never come back, so nothing should try to start one. `pooled`/
    `pooling` are unavailable too, but for a different reason: those rows
    are warm-pool internals, not yet adopted by any caller, and
    `_ensure_running_locked` has no branch for them -- it would raise
    `SandboxUnavailableError("sandbox is pooled")`, and with it a warm-pool
    row would get marked `failed` by `_ensure_running`'s own cleanup,
    destroying it for a request that has no business touching it at all.
    `pausing` is unavailable only for the few seconds a pause takes: its
    container is being snapshotted and removed, so it can neither serve the
    request nor be started until the pause lands.

    Every other non-running status (`created`, `starting`, `paused_cold`,
    `paused_memory`) is exactly what `_ensure_running_locked` handles.
    """
    if status == "running":
        return "ready"
    if status in {"killed", "failed", "pooled", "pooling", "pausing"}:
        return "unavailable"
    return "start"


def may_start_execution(
    *,
    cancel_requested: bool,
    execution_status: str,
    sandbox_status: str,
) -> bool:
    """Whether an admitted execution should actually be started.

    Admission and start are separate transactions, so everything admission
    checked can have changed in between — most importantly the sandbox can have
    been deleted. Starting one anyway creates a container nobody owns: the caller
    already holds its 204 and will never delete again, so it lives until the idle
    reaper, holding CPU and a memory reservation the scheduler still counts.
    """
    if cancel_requested:
        return False
    if execution_status in TERMINAL_EXECUTION_STATES:
        return False
    return sandbox_status not in {"killed", "failed"}


def has_sandbox_execution_slot(*, active_count: int, limit: int) -> bool:
    """Whether a sandbox has room for one more execution.

    Used to take a `kind` too: code executions ran on a per-sandbox Jupyter
    kernel with one shared namespace, so they had to be exclusive within a
    sandbox and blocked everything else. `POST /v1/sandboxes/{id}/executions`
    is gone, so every remaining execution is an ordinary process and the only
    limit left is the configured concurrency.
    """
    return active_count < limit


@dataclass
class _ScanState:
    """Mutable bookkeeping threaded through one `_admit_available_jobs` sweep.

    Bundled so `_admit_or_defer` takes one state argument instead of four,
    keeping it under the too-many-arguments threshold.
    """

    capacity: Capacity
    active_counts: dict[str, int] = field(default_factory=dict)


def sandbox_is_over_age(
    created_at: datetime, *, now: datetime, max_lifetime_seconds: int
) -> bool:
    """Whether a sandbox has outlived `max_sandbox_lifetime_seconds`.

    Measured from `created_at` and nothing else. `last_activity_at` would be
    the wrong clock: the abuse this exists for (a trial account holding a
    public shell open, November 2026) is a sandbox that is busy the whole
    time, so any limit that activity can push back is no limit.

    0 disables the limit. The column can come back naive (SQLite does that;
    PostgreSQL does not), so both sides are compared as UTC.
    """
    if max_lifetime_seconds <= 0:
        return False
    age = _as_utc(now) - _as_utc(created_at)
    return age.total_seconds() >= max_lifetime_seconds


def _reject_ineligible(
    execution: Execution,
    sandbox: Sandbox,
    now: datetime,
    *,
    max_lifetime_seconds: int = 0,
) -> bool:
    """Resolve `execution` in place if it should never be admitted.

    Split out of `_admit_available_jobs`'s scan loop to keep that loop's
    branch count under the complexity threshold. Returns True if the
    execution was resolved here (the caller should skip it).

    An over-age sandbox is refused here as well as killed by the expiry sweep,
    and the two need each other. The sweep leaves a sandbox alone while an
    execution is active in it, so that work is not cut off mid-run. Without
    this refusal a caller could queue the next execution behind the current
    one, forever, and the sweep would never find the sandbox idle.
    """
    if execution.cancel_requested:
        execution.status = "cancelled"
        execution.finished_at = now
        return True
    reason: str | None = None
    if sandbox.status in {"killed", "failed"}:
        reason = f"sandbox is {sandbox.status}"
    elif sandbox_is_over_age(
        sandbox.created_at, now=now, max_lifetime_seconds=max_lifetime_seconds
    ):
        reason = OVER_AGE_DETAIL
    if reason is None:
        return False
    execution.status = "failed"
    execution.finished_at = now
    execution.error = {
        "name": ERROR_NAME_SANDBOX_UNAVAILABLE,
        "value": reason,
        "traceback": [],
    }
    return True


@dataclass(frozen=True)
class IdleSandbox:
    """The fields the suspension decision needs, so it can be tested plainly."""

    id: str
    status: str
    memory_mb: int
    idle_seconds: float
    idle_timeout_seconds: int


@dataclass(frozen=True)
class SuspensionPlan:
    """Which sandboxes to freeze and which to snapshot, this pass."""

    freeze: tuple[str, ...]
    cool: tuple[str, ...]


@dataclass(frozen=True)
class PausePlan:
    """What an explicit pause request should do: land on `target`, maybe via the runtime."""

    target: str
    call_runtime: bool
    # Snapshotting reads a *running* container. OpenSandbox rejects it outright
    # otherwise: `[SNAPSHOT::INVALID_SOURCE_STATE] Snapshot can only be created
    # from a Running sandbox`. So the ladder's second rung has to thaw before it
    # can go cold, which the first version of it did not, leaving a frozen
    # sandbox stuck frozen -- holding the whole reservation the cold tier exists
    # to release -- every time its idle timeout came due.
    thaw_first: bool = False


def plan_pause(status: str, *, memory: bool) -> PausePlan | None:
    """Resolve a pause request, or None when the sandbox cannot be paused at all.

    Four cases, and the third is the one that was missing. A `created` sandbox
    has no container yet, so it goes cold by bookkeeping alone. A `running` one
    is paused for real. A `paused_memory` one asked for `memory=false` is also
    paused for real -- it is the ladder's second rung, and skipping it left a
    frozen sandbox holding its whole memory reservation while the caller was
    told the cold pause had happened. Everything else already at rest is a
    no-op, so asking twice is safe.
    """
    target = "paused_memory" if memory else "paused_cold"
    if status == "created":
        return PausePlan(target="paused_cold", call_runtime=False)
    if status == "paused_memory" and not memory:
        return PausePlan(target=target, call_runtime=True, thaw_first=True)
    if status == "running":
        return PausePlan(target=target, call_runtime=True)
    if status in {"paused_memory", "paused_cold"}:
        return PausePlan(target=status, call_runtime=False)
    return None


def plan_suspensions(
    candidates: list[IdleSandbox],
    *,
    hot_idle_seconds: int,
    hot_budget_mb: int,
    frozen_memory_mb: int,
) -> SuspensionPlan:
    """Decide the idle ladder for one pass: running -> paused_memory -> paused_cold.

    Idle sandboxes used to go straight from `running` to `paused_cold`, which
    releases everything but makes the next call pay a fresh container built from
    a snapshot. Freezing first keeps the container and its warm interpreter, so a
    sandbox used again shortly afterwards resumes by unfreezing rather than
    rebuilding, while anything genuinely finished still goes cold on the same
    `idle_timeout_seconds` as before.

    What that is actually worth, measured by `tests/e2e_pause_ladder.py` against
    a live stack (onvo-lite, 256 MB / 0.5 cpu):

        freeze     65 ms      snapshot   5075 ms
        unfreeze   97 ms      restore     465 ms

    Read the right-hand column before enabling this. The *pause* side is where
    the tier is overwhelmingly cheaper -- 65 ms against 5 s, so freezing an idle
    sandbox costs almost nothing while snapshotting it is the single most
    expensive thing the scheduler does. The *resume* side is a far narrower win
    than it was designed on: this docstring used to call unfreezing "the only
    resume path that is plausibly sub-second", and that is simply false --
    restoring from a snapshot is 465 ms, also sub-second. The hot tier buys
    ~370 ms on resume in exchange for holding the sandbox's entire memory
    reservation until it is used again.

    So it is worth having where a sandbox is likely to be touched again within
    the minute and memory is not the binding constraint, and worth turning off
    (`hot_pause_idle_seconds=0`) where it is not. It is not the order-of-
    magnitude resume win the first version of this claimed.

    The freeze tier is bounded by `hot_budget_mb` because a frozen sandbox keeps
    its whole memory reservation (`RESERVED_SANDBOX_STATES` includes
    `paused_memory`). Past the cap, freezing would be spending live capacity to
    speed up a resume that may never come, so those go straight to cold.

    `idle_timeout_seconds == 0` still means "never suspend this sandbox", at
    either tier -- but only for a row written before the API started clamping
    it. Create and PATCH now turn 0 into `max_idle_timeout_seconds`, so no new
    row carries it, and `max_sandbox_lifetime_seconds` ends the old ones.
    """
    freeze: list[str] = []
    cool: list[str] = []
    budget_used = frozen_memory_mb
    hot_enabled = hot_idle_seconds > 0 and hot_budget_mb > 0

    for candidate in candidates:
        if candidate.idle_timeout_seconds == 0:
            continue
        going_cold = candidate.idle_seconds >= candidate.idle_timeout_seconds
        if candidate.status == "paused_memory":
            # Already frozen: the only move left is down to cold.
            if going_cold:
                cool.append(candidate.id)
            continue
        if going_cold:
            cool.append(candidate.id)
            continue
        if not hot_enabled or candidate.idle_seconds < hot_idle_seconds:
            continue
        if budget_used + candidate.memory_mb > hot_budget_mb:
            # No headroom to hold this one warm. Leave it running; it will go
            # cold on its own timeout, and a later pass may find room.
            continue
        budget_used += candidate.memory_mb
        freeze.append(candidate.id)

    return SuspensionPlan(freeze=tuple(freeze), cool=tuple(cool))


class Scheduler:
    """Owns admission, lazy start, and the idle/reap sweeps for one process.

    The whole mutual-exclusion story here -- `_sandbox_start_locks`,
    `_pending_starts`, the single-start guarantee `ensure_sandbox_ready`
    documents -- is an in-process `asyncio.Lock`/task-dedup scheme. That is
    only sufficient because deployment runs exactly one of this process per
    Postgres database (`Dockerfile.api`'s `uvicorn` has no `--workers`, and
    there is no multi-replica story yet). A second replica, or a second
    worker process, sharing the same database would race two `Scheduler`
    instances with two independent, unrelated lock dicts against the same
    sandbox row and could produce two containers for one sandbox. Scaling
    beyond one process needs a database-level lock (e.g. `SELECT ... FOR
    UPDATE` on the sandbox row, the same pattern `_admit_available_jobs`
    already uses for admission) in place of, or alongside, this.
    """

    def __init__(
        self,
        settings: Settings,
        runtime: SandboxRuntime,
        template_builder: TemplateBuilder | None = None,
        notifier: ExecutionNotifier | None = None,
    ) -> None:
        self.settings = settings
        self.runtime = runtime
        self.template_builder = template_builder
        # Optional so the many tests that drive a Scheduler directly do not all
        # have to build one; without it the loop falls back to pure polling,
        # which is what this replaced.
        self.notifier = notifier
        self._stop = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._reaper_task: asyncio.Task[None] | None = None
        self._running_tasks: dict[str, asyncio.Task[None]] = {}
        self._sandbox_start_locks: dict[str, asyncio.Lock] = {}
        # Keyed by sandbox_id, tracks a lazy start triggered outside the
        # execution path (see `ensure_sandbox_ready`) so a second concurrent
        # caller reattaches to the same in-flight start instead of racing
        # `_ensure_running`'s lock to spawn a duplicate task, and so the task
        # is not garbage-collected while nothing else holds a reference to it.
        self._pending_starts: dict[str, asyncio.Task[None]] = {}
        self._last_template_sweep: float | None = None
        # Consecutive-failure count per reaper stage, by name. Backs off a
        # stage that keeps failing rather than retrying it at a fixed
        # cadence forever; reset to absent the moment that stage succeeds.
        self._reaper_stage_failures: dict[str, int] = {}

    async def start(self) -> None:
        await self._recover_interrupted_jobs()
        self._loop_task = asyncio.create_task(self._scheduler_loop())
        self._reaper_task = asyncio.create_task(self._reaper_loop())

    async def stop(self) -> None:
        self._stop.set()
        tasks = [
            task
            for task in (self._loop_task, self._reaper_task)
            if task
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._running_tasks:
            await asyncio.gather(*self._running_tasks.values(), return_exceptions=True)
        if self._pending_starts:
            await asyncio.gather(*self._pending_starts.values(), return_exceptions=True)

    async def capacity(self, session: AsyncSession | None = None) -> Capacity:
        """Snapshot total, reserved and available capacity right now.

        Pass an already-open `session` when the caller holds one open for
        other work in the same request or transaction. Without it, this opens
        its own -- but only *after* the two `self.runtime` calls below, which
        are HTTP round trips to OpenSandbox's control plane: doing them while
        any session (this method's own, or a caller's) is checked out ties up
        a pool connection for as long as that control-plane call takes, which
        under load is exactly the shape that exhausted the connection pool in
        DEV-2400. A caller that already has a session should pass it in
        rather than let this open a second one on top of its own.
        """
        total_memory_mb = await self.runtime.total_memory_mb()
        host_available_memory_mb = await self.runtime.available_memory_mb()
        warm_pool = self.runtime.warm_pool_reservation()
        reserve_mb = reserve_memory(
            total_memory_mb,
            self.settings.host_memory_reserve_percent,
            self.settings.host_memory_reserve_min_mb,
        )
        max_cpu = self.settings.max_parallel_cpu or float(max(1, os.cpu_count() or 1))

        if session is None:
            async with session_factory() as owned_session:
                reserved_memory, reserved_cpu = await self._reserved_totals(
                    owned_session
                )
        else:
            reserved_memory, reserved_cpu = await self._reserved_totals(session)

        return Capacity(
            total_memory_mb=total_memory_mb,
            reserve_memory_mb=reserve_mb,
            platform_memory_reserve_mb=self.settings.platform_memory_reserve_mb,
            reserved_memory_mb=int(reserved_memory or 0) + warm_pool.memory_mb,
            host_available_memory_mb=host_available_memory_mb,
            reserved_cpu=float(reserved_cpu or 0.0) + warm_pool.cpu,
            max_parallel_cpu=max_cpu,
            configured_sandbox_budget_mb=(
                self.settings.sandbox_memory_budget_mb
            ),
            warm_pool_reserved_memory_mb=warm_pool.memory_mb,
            warm_pool_reserved_cpu=warm_pool.cpu,
            warm_pool_target_sandboxes=warm_pool.sandboxes,
        )

    @staticmethod
    async def _reserved_totals(session: AsyncSession) -> tuple[int | None, float | None]:
        """Run the two aggregate reads `capacity()` needs, against one session."""
        reserved_memory = await session.scalar(
            select(func.coalesce(func.sum(Sandbox.memory_mb), 0)).where(
                Sandbox.status.in_(RESERVED_SANDBOX_STATES)
            )
        )
        reserved_cpu = await session.scalar(
            select(func.coalesce(func.sum(Sandbox.cpu), 0.0)).where(
                Sandbox.status.in_(("starting", "running", "pausing"))
            )
        )
        return reserved_memory, reserved_cpu

    async def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._admit_available_jobs()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("scheduler iteration failed")
            # Woken by an enqueue rather than by the clock. The poll interval
            # survives as the fallback timeout, so a missed notification costs
            # the latency it always cost and never stalls the queue -- and a
            # deferred execution (one that lost on capacity, not on notice)
            # still gets rescanned on that tick.
            if self.notifier is not None:
                await self.notifier.wait_for_queue(
                    self.settings.scheduler_poll_seconds
                )
            else:
                await asyncio.sleep(self.settings.scheduler_poll_seconds)

    async def _admit_available_jobs(self) -> None:
        now = utc_now()
        admitted_ids: list[str] = []
        # Read before the admission session opens below, not nested inside
        # it: `capacity()` makes two HTTP round trips to OpenSandbox before it
        # touches the database at all. Calling it while this session's FOR
        # UPDATE lock is held ties up that connection -- and, before
        # `capacity()` grew a `session` parameter, opened a *second* pool
        # connection on top of it -- for as long as OpenSandbox's control
        # plane takes to answer. That is the shape DEV-2400 found: this loop
        # runs every `scheduler_poll_seconds` regardless of traffic, so it was
        # a constant source of exactly the kind of long, network-bound
        # checkout that starves everything else waiting on the pool.
        capacity = await self.capacity()
        async with session_factory() as session:
            # FOR UPDATE so admission serialises against anything else that
            # touches these rows — in particular DELETE /v1/sandboxes, which
            # cancels queued executions. Without the lock both sides read, then
            # both write, and the later commit silently wins.
            result = await session.execute(
                select(Execution)
                .options(selectinload(Execution.sandbox))
                .where(Execution.status == "queued")
                .order_by(Execution.created_at, Execution.id)
                .limit(self.settings.scheduler_scan_limit)
                .with_for_update(of=Execution)
            )
            queued = list(result.scalars())
            await self._lock_sandboxes(session, queued)

            active_rows = (
                await session.execute(
                    select(Execution.sandbox_id, func.count())
                    .where(Execution.status.in_(ACTIVE_EXECUTION_STATES))
                    .group_by(Execution.sandbox_id)
                )
            ).all()
            state = _ScanState(capacity=capacity)
            for sandbox_id, count in active_rows:
                state.active_counts[sandbox_id] = int(count)

            rejected_ids: list[str] = []
            for index, execution in enumerate(queued):
                sandbox = execution.sandbox
                if _reject_ineligible(
                    execution,
                    sandbox,
                    now,
                    max_lifetime_seconds=self.settings.max_sandbox_lifetime_seconds,
                ):
                    rejected_ids.append(execution.id)
                    continue
                if sandbox.status == "pausing":
                    # Its container is being removed. Admitted now, the command
                    # would run in it and be cut off; next pass it is paused
                    # and admission starts it again from the snapshot.
                    continue
                active_count = state.active_counts.get(sandbox.id, 0)
                if not has_sandbox_execution_slot(
                    active_count=active_count,
                    limit=self.settings.max_concurrent_executions_per_sandbox,
                ):
                    continue

                admitted, stop = self._admit_or_defer(
                    execution, sandbox, index=index, now=now, state=state
                )
                if admitted:
                    admitted_ids.append(execution.id)
                if stop:
                    break
            await session.commit()

        # Resolved without ever running -- cancelled, or bound to a sandbox that
        # died. Terminal all the same, so waiters have to be woken or they sit
        # out the full fallback timeout for a result already written.
        for execution_id in rejected_ids:
            await self._notify_finished(execution_id)

        for execution_id in admitted_ids:
            task = asyncio.create_task(self._run_execution(execution_id))
            self._running_tasks[execution_id] = task
            task.add_done_callback(self._done_callback(execution_id))

    @staticmethod
    async def _lock_sandboxes(session: AsyncSession, queued: list[Execution]) -> None:
        """Lock the queued executions' sandbox rows, and read them again under it.

        The idle sweep claims a sandbox for a pause by locking its row and then
        counting its active executions (`_claim_for_pause`). So it either waits
        for this admission pass to commit and sees what it admitted, or commits
        its `pausing` claim first and this pass defers to it.
        """
        sandbox_ids = sorted({execution.sandbox_id for execution in queued})
        if not sandbox_ids:
            return
        await session.execute(
            select(Sandbox)
            .where(Sandbox.id.in_(sandbox_ids))
            .order_by(Sandbox.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    def _admit_or_defer(
        self,
        execution: Execution,
        sandbox: Sandbox,
        *,
        index: int,
        now: datetime,
        state: _ScanState,
    ) -> tuple[bool, bool]:
        """Admit `execution` if there is room under `state.capacity`.

        Split out of `_admit_available_jobs`'s scan loop to keep that loop's
        branch count under the complexity threshold. Mutates `execution`,
        `sandbox` and `state` in place, the same way the inline loop body
        used to. Returns `(admitted, stop)`: whether this execution was
        admitted, and whether the scan should stop (the head of the queue
        aged past `queue_aging_seconds`).
        """
        already_reserved = sandbox.status in RESERVED_SANDBOX_STATES
        incremental_memory = 0 if already_reserved else sandbox.memory_mb
        incremental_cpu = (
            0.0 if sandbox.status in {"running", "starting"} else sandbox.cpu
        )
        decision = can_admit(
            state.capacity,
            incremental_memory_mb=incremental_memory,
            incremental_cpu=incremental_cpu,
            emergency_available_memory_mb=self.settings.emergency_available_memory_mb,
        )
        if not decision.admitted:
            waited = (now - execution.created_at).total_seconds()
            stop = index == 0 and waited >= self.settings.queue_aging_seconds
            return False, stop

        execution.status = "admitted"
        execution.admitted_at = now
        if not already_reserved:
            sandbox.status = "starting"
        state.active_counts[sandbox.id] = state.active_counts.get(sandbox.id, 0) + 1
        state.capacity = replace(
            state.capacity,
            reserved_memory_mb=state.capacity.reserved_memory_mb + incremental_memory,
            reserved_cpu=state.capacity.reserved_cpu + incremental_cpu,
            host_available_memory_mb=(
                state.capacity.host_available_memory_mb - incremental_memory
            ),
        )
        return True, False

    def _done_callback(
        self, execution_id: str
    ) -> Callable[[asyncio.Task[None]], None]:
        def callback(task: asyncio.Task[None]) -> None:
            self._task_done(execution_id, task)

        return callback

    def _task_done(self, execution_id: str, task: asyncio.Task[None]) -> None:
        self._running_tasks.pop(execution_id, None)
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                "execution task crashed: %r",
                task.exception(),
                extra={"execution_id": execution_id},
            )

    async def _run_execution(self, execution_id: str) -> None:
        """Run one admitted execution end to end.

        Split into a slim try/except orchestrator over four private steps
        (`_mark_starting`, `_ensure_running`, `_mark_running`,
        `_execute_request`, `_record_result`) purely to stay under the
        complexity/branches/statements thresholds; the sequence of work and
        the exception handling are unchanged from before the split.
        """
        try:
            sandbox = await self._mark_starting(execution_id)
            if sandbox is None:
                return
            await self._ensure_running(sandbox.id)

            started = await self._mark_running(execution_id)
            if started is None:
                return
            execution, sandbox = started

            environment = open_environment(self.settings, execution.environment)
            response = await self._execute_request(sandbox, execution, environment)
            await self._record_result(execution_id, response)
        except SandboxMemoryExceededError as exc:
            await self._fail_execution(
                execution_id, ERROR_NAME_MEMORY_LIMIT_EXCEEDED, str(exc)
            )
        except SandboxStartTimeoutError as exc:
            # The execution is over -- the caller asked for a result and is not
            # getting one -- but the sandbox behind it was only slow. Failing
            # both would put the next call back at square one against a
            # `failed` row, which is the DEV-2032 bug arriving by the other
            # door: `POST /executions` reaches the same `_ensure_running` the
            # lazy-start path does.
            await self._fail_execution(
                execution_id,
                ERROR_NAME_SANDBOX_STARTING,
                str(exc),
                fail_sandbox=False,
            )
        except SandboxUnavailableError as exc:
            await self._fail_execution(
                execution_id, ERROR_NAME_SANDBOX_UNAVAILABLE, str(exc)
            )
        except Exception as exc:
            logger.exception("execution failed", extra={"execution_id": execution_id})
            await self._fail_execution(execution_id, type(exc).__name__, str(exc))

    async def _mark_starting(self, execution_id: str) -> Sandbox | None:
        """Validate and mark an admitted execution as starting.

        Returns the sandbox to bring up, or None if the execution should not
        run (already resolved, or its sandbox died between admission and
        here — see `may_start_execution`).

        An execution refused here is finished here. This task is the only
        thing that moves an `admitted` row on, and DELETE cancels only
        `queued` ones, so an execution admitted a moment before its sandbox
        was deleted would otherwise stay `admitted` until the next restart.
        """
        async with session_factory() as session:
            execution = await session.scalar(
                select(Execution)
                .options(selectinload(Execution.sandbox))
                .where(Execution.id == execution_id)
            )
            if execution is None:
                return None
            sandbox = execution.sandbox
            # Re-validate rather than trust admission — see may_start_execution.
            if may_start_execution(
                cancel_requested=execution.cancel_requested,
                execution_status=execution.status,
                sandbox_status=sandbox.status,
            ):
                execution.status = "starting"
                if sandbox.status in {"created", "paused_cold"}:
                    sandbox.status = "starting"
                await session.commit()
                return sandbox
            if execution.status in TERMINAL_EXECUTION_STATES:
                return None
            execution.finished_at = utc_now()
            execution.environment = scrub_environment(execution.environment)
            if execution.cancel_requested:
                execution.status = "cancelled"
            else:
                execution.status = "failed"
                execution.error = {
                    "name": ERROR_NAME_SANDBOX_UNAVAILABLE,
                    "value": f"sandbox is {sandbox.status}",
                    "traceback": [],
                }
            await session.commit()
        await self._notify_finished(execution_id)
        return None

    async def _mark_running(
        self, execution_id: str
    ) -> tuple[Execution, Sandbox] | None:
        """Mark a started execution as running, once its sandbox is up."""
        async with session_factory() as session:
            execution = await session.scalar(
                select(Execution)
                .options(selectinload(Execution.sandbox))
                .where(Execution.id == execution_id)
            )
            if execution is None:
                return None
            execution.status = "running"
            execution.started_at = utc_now()
            execution.sandbox.last_activity_at = utc_now()
            await session.commit()
            return execution, execution.sandbox

    async def _execute_request(
        self,
        sandbox: Sandbox,
        execution: Execution,
        environment: dict[str, str],
    ) -> RuntimeExecutionResult:
        """Dispatch to the runtime call matching `execution.kind`."""
        if execution.kind == "command":
            return await self.runtime.execute_command(
                sandbox,
                RuntimeCommandRequest(
                    command=execution.command or "",
                    timeout_seconds=execution.timeout_seconds,
                    max_output_bytes=self.settings.max_output_bytes,
                    env=environment,
                    cwd=execution.cwd,
                ),
            )
        process_spec = json.loads(execution.command or "{}")
        return await self.runtime.execute_process(
            sandbox,
            RuntimeProcessRequest(
                executable=process_spec["executable"],
                args=process_spec.get("args", []),
                stdin=process_spec.get("stdin"),
                timeout_seconds=execution.timeout_seconds,
                max_output_bytes=self.settings.max_output_bytes,
                env=environment,
                cwd=execution.cwd,
            ),
        )

    async def _record_result(
        self, execution_id: str, response: RuntimeExecutionResult
    ) -> None:
        async with session_factory() as session:
            execution = await session.get(Execution, execution_id)
            if execution is None:
                return
            execution.finished_at = utc_now()
            execution.environment = scrub_environment(execution.environment)
            execution.result = {
                "logs": response.logs.model_dump(mode="json"),
                "results": [
                    result.model_dump(mode="json", by_alias=True)
                    for result in response.results
                ],
                "exit_code": response.exit_code,
            }
            if response.error is not None:
                execution.status = "failed"
                execution.error = response.error.model_dump(mode="json")
            elif response.exit_code not in (None, 0):
                execution.status = "failed"
                execution.error = {
                    "name": "CommandFailed",
                    "value": f"command exited with status {response.exit_code}",
                    "traceback": [],
                }
            else:
                execution.status = "succeeded"
            current_sandbox = await session.get(Sandbox, execution.sandbox_id)
            if current_sandbox is not None:
                current_sandbox.last_activity_at = utc_now()
            await session.commit()
        await self._notify_finished(execution_id)

    async def _notify_finished(self, execution_id: str) -> None:
        """Wake anyone blocked on this execution, after the commit that ended it.

        Strictly after: a waiter woken before the commit lands re-reads the old
        row, sees a non-terminal status and goes back to waiting, which turns
        the fast path back into the fallback timeout.
        """
        if self.notifier is not None:
            await self.notifier.notify_execution_finished(execution_id)

    async def ensure_sandbox_ready(
        self, sandbox_id: str, *, timeout_seconds: float
    ) -> None:
        """Lazily bring `sandbox_id` to `running`, bounded by `timeout_seconds`.

        The entry point for callers outside the execution path -- see
        `lazy_start_action` -- that need a running sandbox right now rather
        than queueing an execution for one. Goes through `_ensure_running`,
        the same per-sandbox lock `_run_execution` uses, so a request that
        lands on a `created` sandbox at the same moment a queued execution
        admits it can never produce two containers for one sandbox: both
        wait on the same lock, and whichever loses re-reads `running` from
        the database and does nothing.

        A second concurrent caller for the same sandbox reattaches to the one
        in-flight task via `_pending_starts` rather than spawning another —
        belt-and-suspenders alongside the lock, and what keeps a start alive
        against garbage collection while it runs in the background (see
        below).

        On timeout, the underlying start is not cancelled: `asyncio.shield`
        keeps `_ensure_running` running in `_pending_starts` after this call
        raises, because aborting it mid-`start_sandbox` would strand a
        container the sandbox row never learns about. The caller gets a
        clear, bounded error and can retry; the retry either finds `running`
        already or reattaches to the same task.
        """
        task = self._pending_starts.get(sandbox_id)
        if task is None or task.done():
            task = asyncio.create_task(self._ensure_running(sandbox_id))
            self._pending_starts[sandbox_id] = task
            task.add_done_callback(self._clear_pending_start(sandbox_id, task))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
        except TimeoutError as exc:
            message = (
                f"sandbox did not become ready within {timeout_seconds:.0f}s "
                "(the start is continuing in the background; retry)"
            )
            raise SandboxStartTimeoutError(message) from exc

    def _clear_pending_start(
        self, sandbox_id: str, task: asyncio.Task[None]
    ) -> Callable[[asyncio.Task[None]], None]:
        def callback(_done: asyncio.Task[None]) -> None:
            if self._pending_starts.get(sandbox_id) is task:
                self._pending_starts.pop(sandbox_id, None)

        return callback

    async def _ensure_running(self, sandbox_id: str) -> None:
        lock = self._sandbox_start_locks.setdefault(sandbox_id, asyncio.Lock())
        async with lock:
            try:
                await self._ensure_running_locked(sandbox_id)
            except SandboxStartTimeoutError:
                # Slow, not dead (DEV-2032). The row stays as it is -- which
                # `lazy_start_action` routes straight back into
                # `_ensure_running_locked`, so a retry brings it up rather
                # than bouncing off a `failed` row that nothing can revive.
                # `reaper_stuck_starting_after_seconds` is the backstop for a
                # start nobody comes back to retry, which is the capacity leak
                # `_mark_start_failed` below is really guarding against.
                logger.warning(
                    "sandbox %s ran past its start budget; left retryable",
                    sandbox_id,
                )
                raise
            except Exception:
                # Must be recorded here, not left to the caller: a caller
                # reached through `ensure_sandbox_ready` may already be gone
                # (a 503 was returned on timeout while this kept running in
                # the background via `asyncio.shield`), and nothing else
                # would ever notice `starting` -- which reserves capacity in
                # `RESERVED_SANDBOX_STATES` -- was never going anywhere.
                logger.exception(
                    "sandbox %s failed to start or become ready", sandbox_id
                )
                await self._mark_start_failed(sandbox_id)
                raise

    async def _mark_start_failed(self, sandbox_id: str) -> None:
        """Best-effort: mark a sandbox `failed` after its start blew up.

        Mirrors `_fail_execution`'s own check rather than assuming the
        error means the container is dead -- `wait_until_ready` can fail on
        an otherwise-healthy, already-`running` sandbox (a transient network
        blip against one mid-execution), and that must not be reported as a
        dead sandbox. Only a runtime-confirmed dead/missing container earns
        the write. Deliberately swallows its own failures: this already runs
        inside an `except` block, and losing capacity-leak protection to a
        second, unrelated error here would be worse than logging and moving
        on -- the reaper's `starting` sweep is the backstop if this can't
        complete either.
        """
        try:
            async with session_factory() as session:
                sandbox = await session.get(Sandbox, sandbox_id)
                if sandbox is None or sandbox.status in {"killed", "failed"}:
                    return
                container_status = await self.runtime.container_status(sandbox)
                if container_status in {None, "dead", "exited"}:
                    sandbox.status = "failed"
                    await session.commit()
        except Exception:
            logger.exception(
                "sandbox %s: could not record its own start failure", sandbox_id
            )

    @staticmethod
    async def _begin_start(sandbox_id: str) -> Sandbox:
        """Read the sandbox a start is for, and stamp the row if one begins.

        The reaper times a stuck `starting` row from `updated_at`, so a retry
        of a start that ran past its budget must restart that clock, or the
        sweep reaps it mid-flight.
        """
        async with session_factory() as session:
            sandbox = await session.get(Sandbox, sandbox_id)
            if sandbox is None:
                message = "sandbox does not exist"
                raise SandboxUnavailableError(message)
            if sandbox.status in {"created", "starting", "paused_cold", "paused_memory"}:
                sandbox.updated_at = utc_now()
                await session.commit()
            return sandbox

    async def _ensure_running_locked(self, sandbox_id: str) -> None:
        begun = await self._begin_start(sandbox_id)
        previous_status = begun.status

        if previous_status == "paused_memory":
            started = await self.runtime.resume(begun)
        elif previous_status in {"created", "starting", "paused_cold"}:
            started = await self.runtime.start_sandbox(begun)
        elif previous_status == "running":
            started = None
        else:
            message = f"sandbox is {previous_status}"
            raise SandboxUnavailableError(message)
        runtime_metadata = dict(begun.metadata_)

        async with session_factory() as session:
            # Locked, so a DELETE either commits `killed` before this read or
            # waits for this write and then kills the container it records.
            sandbox = await session.get(Sandbox, sandbox_id, with_for_update=True)
            if sandbox is None:
                message = "sandbox does not exist"
                raise SandboxUnavailableError(message)
            # The container exists now, so a sandbox killed while it was starting
            # must have its container removed here. Writing `running` over
            # `killed` is the write that used to strand it: DELETE's own
            # runtime.kill() found no container to remove, having run before this
            # one was created.
            if sandbox.status in {"killed", "failed"}:
                if started is not None:
                    sandbox.container_id = started.id
                    sandbox.container_name = started.name
                    await session.commit()
                    await self.runtime.kill(sandbox)
                    async with session_factory() as cleanup:
                        current = await cleanup.get(Sandbox, sandbox_id)
                        if current is not None:
                            current.container_id = None
                            current.container_name = None
                            await cleanup.commit()
                message = f"sandbox is {sandbox.status}"
                raise SandboxUnavailableError(message)
            if started is not None:
                sandbox.container_id = started.id
                sandbox.container_name = started.name
                sandbox.metadata_ = runtime_metadata
            sandbox.status = "running"
            sandbox.last_activity_at = utc_now()
            await session.commit()
            await session.refresh(sandbox)
            ready_sandbox = sandbox

        await self.runtime.wait_until_ready(ready_sandbox)

    async def _fail_execution(
        self,
        execution_id: str,
        name: str,
        value: str,
        *,
        fail_sandbox: bool = True,
    ) -> None:
        """End one execution as `failed`, and usually its sandbox with it.

        `fail_sandbox=False` is for the one case where the execution died but
        the sandbox did not: a start that ran past its budget (DEV-2032). The
        container-status check below cannot tell that case apart on its own --
        a start that timed out never recorded a `container_id`, so the lookup
        finds nothing and reads exactly like a dead container.
        """
        async with session_factory() as session:
            execution = await session.get(Execution, execution_id)
            if execution is None or execution.status in TERMINAL_EXECUTION_STATES:
                return
            execution.status = "failed"
            execution.finished_at = utc_now()
            execution.environment = scrub_environment(execution.environment)
            execution.error = {"name": name, "value": value, "traceback": []}
            sandbox = await session.get(Sandbox, execution.sandbox_id)
            if fail_sandbox and sandbox is not None:
                container_status = await self.runtime.container_status(sandbox)
                if container_status in {None, "dead", "exited"}:
                    sandbox.status = "failed"
            await session.commit()
        await self._notify_finished(execution_id)

    async def _reaper_loop(self) -> None:
        while not self._stop.is_set():
            extra_backoff = 0.0
            for name, stage in (
                ("terminate_expired_sandboxes", self._terminate_expired_sandboxes),
                ("cold_pause_idle_sandboxes", self._cold_pause_idle_sandboxes),
                ("sweep_unused_templates", self._sweep_unused_templates),
            ):
                extra_backoff = max(
                    extra_backoff, await self._run_reaper_stage(name, stage)
                )
            await asyncio.sleep(self.settings.reaper_poll_seconds + extra_backoff)

    async def _run_reaper_stage(
        self, name: str, stage: Callable[[], Awaitable[None]]
    ) -> float:
        """Run one reaper stage, isolated from its siblings' failures.

        The three stages used to share one `try`/`except` around all of them:
        a failure partway through -- `_cold_pause_idle_sandboxes` raising, say
        -- aborted `_sweep_unused_templates` for that entire cycle, every
        cycle, for as long as the failure lasted (DEV-2400). Isolating them
        means a broken stage costs only itself; the other two keep running on
        every tick regardless.

        Returns extra backoff, beyond `reaper_poll_seconds`, to add before the
        loop's next cycle. It escalates with *this* stage's own consecutive
        failure count and resets to zero the moment the stage succeeds again,
        so a stage that is failing because something it depends on is already
        under pressure -- the connection pool, OpenSandbox's control plane --
        does not keep retrying at a fixed, undamped cadence and add to that
        pressure itself.
        """
        try:
            await stage()
        except asyncio.CancelledError:
            raise
        except Exception:
            failures = self._reaper_stage_failures.get(name, 0) + 1
            self._reaper_stage_failures[name] = failures
            # `extra={}` rather than folding the stage name into the message:
            # this is what makes a failing stage findable as its own group in
            # SigNoz (`errors.data.groups`, which telemetry.py already ships
            # every `logger.exception` call to) instead of every stage's
            # failure landing under one indistinguishable "idle sandbox
            # reaper failed" line -- the "only signal is a log line nobody
            # reads, and nobody can tell which loop it was" gap DEV-2400
            # named.
            logger.exception(
                "reaper stage failed",
                extra={"reaper_stage": name, "consecutive_failures": failures},
            )
            return min(
                self.settings.reaper_poll_seconds * (2.0 ** min(failures, 6)),
                REAPER_STAGE_BACKOFF_CAP_SECONDS,
            )
        else:
            self._reaper_stage_failures.pop(name, None)
            return 0.0

    async def _sweep_unused_templates(self) -> None:
        """Reclaim derived template images on the reaper's existing cadence.

        The reaper polls every second; the sweep is rate-limited to its own,
        much longer interval rather than given a loop of its own.
        """
        if self.template_builder is None or not self.settings.template_gc_enabled:
            return
        now = asyncio.get_running_loop().time()
        if (
            self._last_template_sweep is not None
            and now - self._last_template_sweep
            < self.settings.template_gc_interval_seconds
        ):
            return
        self._last_template_sweep = now
        await self.template_builder.collect_unused_templates()

    async def _terminate_expired_sandboxes(self) -> None:
        """Kill every sandbox whose time is up, by either of two clocks.

        The first is the OpenSandbox-compatible `expires_at` a caller sets and
        may renew. The second is `max_sandbox_lifetime_seconds`, which no
        caller can move: native /v1 sandboxes carry no `expires_at` at all, so
        before it they had no maximum lifetime (the November 2026 trial-account
        shell lived in one). Both end in the same kill.

        A sandbox with an active execution is not selected, so nothing is cut
        off mid-run; `_reject_ineligible` stops new work being admitted to an
        over-age sandbox, so it does go idle and is killed on a later pass.

        The lifetime covers every state that is not already terminal,
        `paused_cold` included, so a snapshot older than the lifetime is
        deleted with its sandbox. Exempting `paused_cold` would only move the
        loss: the sandbox would be killed seconds after its next resume.

        The warm pool is not affected. Idle pool sandboxes are not `Sandbox`
        rows: OpenSandbox's pool manager owns them and tracks them in
        `warm_pool_idle_sandboxes` (see `warm_pool.py`), with their own
        `warm_pool_idle_ttl_seconds`. A pooled sandbox becomes a row here only
        when `create_sandbox` makes one and a start acquires a container for
        it, so the lifetime runs from the caller's create, not from the warmup.

        One sandbox whose kill fails does not stop the rest. The first error is
        re-raised after the loop so `_run_reaper_stage` still logs it and backs
        off. That matters most on the first deploy with the lifetime on, when
        this pass meets every sandbox older than a day at once.
        """
        now = utc_now()
        async with session_factory() as session:
            sandboxes = list(
                (
                    await session.scalars(
                        select(Sandbox).where(
                            Sandbox.status.not_in(("killed", "failed")),
                            Sandbox.id.not_in(
                                select(Execution.sandbox_id).where(
                                    Execution.status.in_(ACTIVE_EXECUTION_STATES)
                                )
                            ),
                        )
                    )
                ).all()
            )
        first_error: Exception | None = None
        for sandbox in sandboxes:
            expires_at = expiration(sandbox)
            expired = expires_at is not None and expires_at <= _as_utc(now)
            over_age = sandbox_is_over_age(
                sandbox.created_at,
                now=now,
                max_lifetime_seconds=self.settings.max_sandbox_lifetime_seconds,
            )
            if not expired and not over_age:
                continue
            try:
                await self.runtime.kill(sandbox)
            except Exception as exc:  # noqa: BLE001 - re-raised after the loop
                logger.warning(
                    "could not kill expired sandbox",
                    extra={"sandbox_id": sandbox.id, "reason": str(exc)},
                )
                first_error = first_error or exc
                continue
            if over_age and not expired:
                logger.info(
                    "killed sandbox at its maximum lifetime",
                    extra={"sandbox_id": sandbox.id, "status": sandbox.status},
                )
            async with session_factory() as session:
                current = await session.get(Sandbox, sandbox.id)
                if current is not None and current.status not in {"killed", "failed"}:
                    current.status = "killed"
                    current.container_id = None
                    current.container_name = None
                    current.metadata_ = dict(sandbox.metadata_)
                    await session.commit()
        if first_error is not None:
            raise first_error

    async def _cold_pause_idle_sandboxes(self) -> None:
        """Walk idle sandboxes down the ladder: running -> paused_memory -> paused_cold."""
        now = utc_now()
        async with session_factory() as session:
            result = await session.execute(
                select(Sandbox).where(
                    Sandbox.status.in_(("running", "paused_memory")),
                    Sandbox.id.not_in(
                        select(Execution.sandbox_id).where(
                            Execution.status.in_(ACTIVE_EXECUTION_STATES)
                        )
                    ),
                )
            )
            sandboxes = list(result.scalars())

        by_id = {sandbox.id: sandbox for sandbox in sandboxes}
        plan = plan_suspensions(
            [
                IdleSandbox(
                    id=sandbox.id,
                    status=sandbox.status,
                    memory_mb=sandbox.memory_mb,
                    idle_seconds=(now - sandbox.last_activity_at).total_seconds(),
                    idle_timeout_seconds=sandbox.idle_timeout_seconds,
                )
                for sandbox in sandboxes
            ],
            hot_idle_seconds=self.settings.hot_pause_idle_seconds,
            hot_budget_mb=self.settings.hot_pause_budget_mb,
            frozen_memory_mb=sum(
                sandbox.memory_mb
                for sandbox in sandboxes
                if sandbox.status == "paused_memory"
            ),
        )

        # One sandbox whose pause fails does not stop the rest, the same rule
        # `_terminate_expired_sandboxes` follows. Before this, one record whose
        # container had died raised out of the loop on every pass, so six idle
        # `running` sandboxes behind it were never paused and held all of
        # `max_parallel_cpu` for about 17 hours. The first error is re-raised
        # after the loop so `_run_reaper_stage` still logs it and backs off.
        first_error: Exception | None = None
        steps = [(sandbox_id, True) for sandbox_id in plan.freeze] + [
            (sandbox_id, False) for sandbox_id in plan.cool
        ]
        for sandbox_id, memory in steps:
            sandbox = by_id[sandbox_id]
            try:
                await self._suspend_or_forget(sandbox, memory=memory)
            except Exception as exc:
                logger.exception(
                    "could not pause idle sandbox",
                    extra={
                        "sandbox_id": sandbox.id,
                        "status": sandbox.status,
                        "memory": memory,
                        "reason": str(exc),
                    },
                )
                first_error = first_error or exc
        if first_error is not None:
            raise first_error

    async def _suspend_or_forget(self, sandbox: Sandbox, *, memory: bool) -> None:
        """Suspend one sandbox, treating one that has vanished as already done.

        OpenSandbox owns whether a container exists; these rows are a cache of
        that. A sandbox disappearing between the plan and the pause is ordinary
        -- a redeploy, an operator `docker rm`, the nightly image cleanup -- and
        `terminate` has always treated it as success (the NOT_FOUND branches in
        `opensandbox_runtime`). Pausing did not, and that cost twice over:

        - the exception left `_cold_pause_idle_sandboxes` entirely, so every
          sandbox after it in the plan stayed running past its idle timeout and
          `_sweep_unused_templates`, which runs next in the same iteration,
          never ran at all;
        - the row stayed `running`, so the next poll a second later selected it
          again and logged the same traceback, indefinitely.

        Marking it `failed` is what stops the retry: it leaves the status set
        the planner selects on. `failed` rather than a new state because the
        reaper already prunes failed rows on its own retention, so this cleans
        up after itself.

        A container the kernel killed for memory is gone in the same way. The
        runtime reports that as `SandboxMemoryExceededError`, not as
        unavailable: in production a frozen sandbox was OOM-killed (exit 137),
        thawing it before the cold pause got `SANDBOX_NOT_PAUSED`, and the
        runtime's OOM check turned that into a memory error. Only the
        unavailable case was caught, so the row stayed `paused_memory` and
        failed again on every pass.
        """
        try:
            await self.suspend(sandbox, memory=memory)
        except (SandboxUnavailableError, SandboxMemoryExceededError) as exc:
            logger.warning(
                "idle sandbox is gone; marking it failed",
                extra={
                    "sandbox_id": sandbox.id,
                    "status": sandbox.status,
                    "reason": f"{type(exc).__name__}: {exc}",
                },
            )
            async with session_factory() as session:
                current = await session.get(Sandbox, sandbox.id)
                if current is not None and current.status in {
                    "running",
                    "paused_memory",
                }:
                    current.status = "failed"
                    await session.commit()

    async def suspend(self, sandbox: Sandbox, *, memory: bool) -> bool:
        """Pause one sandbox and record the tier it landed in.

        Returns False, having done nothing, when the sandbox is no longer the
        idle one the caller saw. The pause is claimed first, as `pausing`, and
        only then is the runtime called: the plan was read earlier, and a
        command admitted since then would run in a container this removes.
        Admission defers to a `pausing` sandbox, so nothing new lands in it.

        The tier is written over the claim only. Anything else there means the
        sandbox was deleted meanwhile, and the snapshot this pause took is
        deleted with it rather than left with nothing pointing at it.
        """
        if not await self._claim_for_pause(sandbox):
            return False
        previous = sandbox.status
        target = "paused_memory" if memory else "paused_cold"
        try:
            if previous == "paused_memory" and not memory:
                # See PausePlan.thaw_first: OpenSandbox will not snapshot a
                # frozen container, so the ladder's own second rung has to
                # unfreeze before it can go cold. Cheap next to the snapshot.
                started = await self.runtime.resume(sandbox)
                sandbox.container_id = started.id
                sandbox.container_name = started.name
            await self.runtime.pause(sandbox, memory=memory)
        except BaseException:
            await self._release_pause_claim(sandbox.id, previous)
            raise
        values: dict[Any, Any] = {
            Sandbox.status: target,
            Sandbox.metadata_: dict(sandbox.metadata_),
        }
        if not memory:
            values[Sandbox.container_id] = None
            values[Sandbox.container_name] = None
        async with session_factory() as session:
            recorded = await session.scalar(
                update(Sandbox)
                .where(Sandbox.id == sandbox.id, Sandbox.status == "pausing")
                .values(values)
                .returning(Sandbox.id)
            )
            await session.commit()
        if recorded is None:
            await self.runtime.kill(sandbox)
            return False
        return True

    async def _claim_for_pause(self, sandbox: Sandbox) -> bool:
        """Move `sandbox` to `pausing` if it is still idle, as the caller read it.

        The row lock comes first and the count of active executions after it,
        in its own statement, so the count reads past any admission pass that
        held the lock (see `_admit_available_jobs`). `last_activity_at` must
        match the caller's read as well: a command that ran and finished in
        between makes the sandbox busy again, not idle.
        """
        async with session_factory() as session:
            row = await session.scalar(
                select(Sandbox)
                .where(
                    Sandbox.id == sandbox.id,
                    Sandbox.status == sandbox.status,
                    Sandbox.last_activity_at == sandbox.last_activity_at,
                )
                .with_for_update()
            )
            if row is None:
                return False
            active = await session.scalar(
                select(func.count())
                .select_from(Execution)
                .where(
                    Execution.sandbox_id == sandbox.id,
                    Execution.status.in_(ACTIVE_EXECUTION_STATES),
                )
            )
            if active:
                return False
            row.status = "pausing"
            await session.commit()
        return True

    async def _release_pause_claim(self, sandbox_id: str, previous: str) -> None:
        """Put a `pausing` claim back to the status it was taken from."""
        async with session_factory() as session:
            await session.execute(
                update(Sandbox)
                .where(Sandbox.id == sandbox_id, Sandbox.status == "pausing")
                .values(status=previous)
            )
            await session.commit()

    async def _recover_interrupted_jobs(self) -> None:
        async with session_factory() as session:
            await session.execute(
                update(Execution)
                .where(Execution.status.in_(ACTIVE_EXECUTION_STATES))
                .values(
                    status="failed",
                    finished_at=utc_now(),
                    error={
                        "name": "ControlPlaneRestarted",
                        "value": "control plane restarted while execution was active",
                        "traceback": [],
                    },
                )
            )
            # An image build cancelled mid-flight cannot reliably record its own
            # failure, so a `building` row surviving a restart is stale. Failing
            # it here makes it re-buildable: POST /v1/templates retries failures.
            await session.execute(
                update(SandboxTemplate)
                .where(SandboxTemplate.status == "building")
                .values(
                    status="failed",
                    error="control plane restarted while the image build was in flight",
                    updated_at=utc_now(),
                )
            )
            starting_sandboxes = list(
                (
                    await session.scalars(
                        select(Sandbox).where(Sandbox.status == "starting")
                    )
                ).all()
            )
            for sandbox in starting_sandboxes:
                container_status = await self.runtime.container_status(sandbox)
                if container_status == "running":
                    sandbox.status = "running"
                elif sandbox.container_id:
                    sandbox.status = "paused_cold"
                else:
                    sandbox.status = "created"
            # A pause cut short by the restart. Its container says how far it
            # got. Once the container is gone the new snapshot's id is lost
            # with the process, so the sandbox cannot be restored.
            pausing_sandboxes = list(
                (
                    await session.scalars(
                        select(Sandbox).where(Sandbox.status == "pausing")
                    )
                ).all()
            )
            for sandbox in pausing_sandboxes:
                container_status = await self.runtime.container_status(sandbox)
                if container_status == "running":
                    sandbox.status = "running"
                elif container_status == "paused":
                    sandbox.status = "paused_memory"
                else:
                    sandbox.status = "failed"
            await session.commit()
