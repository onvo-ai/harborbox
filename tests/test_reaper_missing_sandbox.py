"""What the idle reaper does when a sandbox has vanished underneath it.

OpenSandbox is the source of truth for whether a container exists; the
scheduler's rows are a cache of that. So a sandbox disappearing between the
pause plan and the pause call is ordinary, not exceptional -- a redeploy, an
operator `docker rm`, or Coolify's nightly cleanup all produce it.

`terminate` already treats a missing sandbox as success
(`opensandbox_runtime.py`, the NOT_FOUND branches). The pause path did not, and
in production that surfaced as a full traceback every reaper poll:

    SandboxUnavailableError: Get endpoint for sandbox 87b6925a-... failed:
    Sandbox 87b6925a-... not found | [DOCKER::SANDBOX_NOT_FOUND]
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from harborbox import scheduler as scheduler_module
from harborbox.config import Settings
from harborbox.errors import SandboxMemoryExceededError, SandboxUnavailableError
from harborbox.models import Base, Sandbox
from harborbox.runtime_protocol import StartedSandbox, WarmPoolReservation

pytestmark = pytest.mark.anyio

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def sessions() -> AsyncIterator[Sessions]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def sandbox_row(**overrides: object) -> Sandbox:
    """Build an idle, running sandbox, the shape the cold-pause planner acts on."""
    # Naive UTC to match what SQLite hands back; the tests align the
    # scheduler's clock to the same, see the monkeypatch below.
    idle = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)
    values: dict[str, object] = {
        "id": "sbx-1",
        "status": "running",
        "container_id": "c1",
        "container_name": "n1",
        "agent_token": "test-token",
        "memory_mb": 512,
        "cpu": 1.0,
        "pids_limit": 128,
        "idle_timeout_seconds": 60,
        "metadata_": {"template": "base"},
        "created_at": idle,
        "last_activity_at": idle,
    }
    values.update(overrides)
    return Sandbox(**values)


class PauseRuntime:
    """Pauses everything except the sandboxes named as already gone."""

    def __init__(self, missing: set[str]) -> None:
        self.missing = missing
        self.paused: list[str] = []

    async def pause(self, sandbox: Sandbox, *, memory: bool) -> None:  # noqa: ARG002
        if sandbox.id in self.missing:
            # Copied from the production log, so the test fails if the runtime
            # ever stops raising this for a container OpenSandbox has lost.
            message = (
                f"Get endpoint for sandbox {sandbox.id} failed: "
                f"Sandbox {sandbox.id} not found. | [DOCKER::SANDBOX_NOT_FOUND]"
            )
            raise SandboxUnavailableError(message)
        self.paused.append(sandbox.id)


async def test_a_vanished_sandbox_does_not_stop_the_others_being_paused(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure that mattered: one missing row aborted the whole pass.

    `_cold_pause_idle_sandboxes` raised out of the loop, so every sandbox after
    the missing one stayed running past its idle timeout, and
    `_sweep_unused_templates` -- which runs after it in the same iteration --
    never ran at all.
    """
    async with sessions() as session:
        session.add(sandbox_row(id="sbx-gone"))
        session.add(sandbox_row(id="sbx-alive"))
        await session.commit()
    monkeypatch.setattr(scheduler_module, "session_factory", sessions)
    # SQLite drops tzinfo on the round trip where PostgreSQL keeps it, so the
    # stored timestamps come back naive and `utc_now()` is aware. Match them
    # here rather than change production behaviour for a harness difference.
    monkeypatch.setattr(
        scheduler_module, "utc_now", lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    runtime = PauseRuntime(missing={"sbx-gone"})
    scheduler = scheduler_module.Scheduler(Settings(), runtime)  # type: ignore[arg-type]

    await scheduler._cold_pause_idle_sandboxes()

    assert "sbx-alive" in runtime.paused


async def test_a_vanished_sandbox_is_not_retried_every_poll(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise the traceback repeats at the poll interval, forever.

    The row has to leave the set the planner considers; if it stays `running`
    the reaper picks it up again a second later and logs the same failure.
    """
    async with sessions() as session:
        session.add(sandbox_row(id="sbx-gone"))
        await session.commit()
    monkeypatch.setattr(scheduler_module, "session_factory", sessions)
    # SQLite drops tzinfo on the round trip where PostgreSQL keeps it, so the
    # stored timestamps come back naive and `utc_now()` is aware. Match them
    # here rather than change production behaviour for a harness difference.
    monkeypatch.setattr(
        scheduler_module, "utc_now", lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    runtime = PauseRuntime(missing={"sbx-gone"})
    scheduler = scheduler_module.Scheduler(Settings(), runtime)  # type: ignore[arg-type]

    await scheduler._cold_pause_idle_sandboxes()
    await scheduler._cold_pause_idle_sandboxes()

    async with sessions() as session:
        row = await session.get(Sandbox, "sbx-gone")
    assert row is not None
    assert row.status not in {"running", "paused_memory"}


class OomKilledRuntime(PauseRuntime):
    """A runtime where some frozen sandboxes' containers were killed for memory.

    Thawing one before the cold pause is what OpenSandbox refuses with
    `SANDBOX_NOT_PAUSED`; the real runtime's OOM check then raises
    `SandboxMemoryExceededError` rather than `SandboxUnavailableError`.
    """

    def __init__(
        self,
        *,
        oom_killed: set[str],
        broken: set[str] | None = None,
        warm_pool_cpu: float = 0.0,
    ) -> None:
        super().__init__(missing=set())
        self.oom_killed = oom_killed
        self.broken = broken or set()
        self.warm_pool_cpu = warm_pool_cpu

    async def resume(self, sandbox: Sandbox) -> StartedSandbox:
        if sandbox.id in self.oom_killed:
            raise SandboxMemoryExceededError(sandbox.memory_mb)
        return StartedSandbox(id=sandbox.container_id or "", name="n")

    async def pause(self, sandbox: Sandbox, *, memory: bool) -> None:
        if sandbox.id in self.broken:
            message = "OpenSandbox control plane returned 500"
            raise RuntimeError(message)
        await super().pause(sandbox, memory=memory)

    def warm_pool_reservation(self) -> WarmPoolReservation:
        return WarmPoolReservation(memory_mb=0, cpu=self.warm_pool_cpu, sandboxes=4)

    async def total_memory_mb(self) -> int:
        return 64 * 1024

    async def available_memory_mb(self) -> int:
        return 32 * 1024


def _align_clock(sessions: Sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scheduler_module, "session_factory", sessions)
    # Same SQLite naive-timestamp alignment as the tests above.
    monkeypatch.setattr(
        scheduler_module, "utc_now", lambda: datetime.now(UTC).replace(tzinfo=None)
    )


IDLE_RUNNING = [f"sbx-b-idle-{n}" for n in range(6)]
# Production's numbers: `HARBORBOX_MAX_PARALLEL_CPU=10`, a 4-CPU warm pool,
# and six idle 1-CPU sandboxes filling the rest.
MAX_PARALLEL_CPU = 10.0
WARM_POOL_CPU = 4.0


async def test_an_oom_killed_frozen_sandbox_does_not_hold_cpu_for_the_others(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The production incident, end to end.

    One `paused_memory` record whose container had been OOM-killed, six idle
    `running` sandboxes, and a warm pool holding 4 CPU against
    `max_parallel_cpu=10`. The memory error escaped the sweep on every pass, so
    the six were never paused and no new sandbox could start for ~17 hours.
    """
    async with sessions() as session:
        # Named to sort first, so it is planned before the idle ones.
        session.add(sandbox_row(id="sbx-a-dead", status="paused_memory"))
        for sandbox_id in IDLE_RUNNING:
            session.add(sandbox_row(id=sandbox_id))
        await session.commit()
    _align_clock(sessions, monkeypatch)
    runtime = OomKilledRuntime(oom_killed={"sbx-a-dead"}, warm_pool_cpu=WARM_POOL_CPU)
    scheduler = scheduler_module.Scheduler(
        Settings(max_parallel_cpu=MAX_PARALLEL_CPU),
        runtime,  # type: ignore[arg-type]
    )

    # Full before the sweep: this is the state production sat in.
    assert (await scheduler.capacity()).reserved_cpu == MAX_PARALLEL_CPU

    await scheduler._cold_pause_idle_sandboxes()

    assert sorted(runtime.paused) == IDLE_RUNNING
    async with sessions() as session:
        dead = await session.get(Sandbox, "sbx-a-dead")
        idle = [await session.get(Sandbox, sandbox_id) for sandbox_id in IDLE_RUNNING]
    assert dead is not None
    assert dead.status == "failed"
    assert {row.status for row in idle if row is not None} == {"paused_cold"}
    capacity = await scheduler.capacity()
    assert capacity.reserved_cpu == WARM_POOL_CPU  # only the warm pool is left
    assert capacity.reserved_cpu + 1.0 <= capacity.max_parallel_cpu


async def test_an_oom_killed_frozen_sandbox_is_not_retried_every_poll(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second pass must not meet the dead record again."""
    async with sessions() as session:
        session.add(sandbox_row(id="sbx-a-dead", status="paused_memory"))
        await session.commit()
    _align_clock(sessions, monkeypatch)
    runtime = OomKilledRuntime(oom_killed={"sbx-a-dead"})
    scheduler = scheduler_module.Scheduler(Settings(), runtime)  # type: ignore[arg-type]

    await scheduler._cold_pause_idle_sandboxes()
    await scheduler._cold_pause_idle_sandboxes()

    async with sessions() as session:
        row = await session.get(Sandbox, "sbx-a-dead")
    assert row is not None
    assert row.status == "failed"


async def test_an_unexpected_pause_error_still_lets_the_others_be_paused(
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Any error is handled per sandbox: logged with its id, then re-raised.

    An error that is not proof the container is gone leaves the row alone for
    the next pass, but must not stop this pass reaching the others. Re-raising
    at the end keeps `_run_reaper_stage`'s failure log and backoff.
    """
    async with sessions() as session:
        session.add(sandbox_row(id="sbx-a-broken"))
        for sandbox_id in IDLE_RUNNING:
            session.add(sandbox_row(id=sandbox_id))
        await session.commit()
    _align_clock(sessions, monkeypatch)
    runtime = OomKilledRuntime(oom_killed=set(), broken={"sbx-a-broken"})
    scheduler = scheduler_module.Scheduler(Settings(), runtime)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="control plane returned 500"):
        await scheduler._cold_pause_idle_sandboxes()

    assert sorted(runtime.paused) == IDLE_RUNNING
    failures = [
        r for r in caplog.records if r.getMessage() == "could not pause idle sandbox"
    ]
    assert [getattr(r, "sandbox_id", None) for r in failures] == ["sbx-a-broken"]
    async with sessions() as session:
        broken = await session.get(Sandbox, "sbx-a-broken")
    assert broken is not None
    assert broken.status == "running"  # claim released, retried next pass
