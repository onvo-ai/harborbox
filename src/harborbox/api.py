from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import func, select, update

from harborbox import __version__
from harborbox.admission import can_admit
from harborbox.build_contexts import BuildContextError, BuildContextStore
from harborbox.config import Settings, get_settings
from harborbox.db import create_schema, get_session, session_factory
from harborbox.errors import (
    SandboxFileNotFoundError,
    SandboxStartTimeoutError,
    SandboxUnavailableError,
)
from harborbox.execution_secrets import scrub_environment, seal_environment
from harborbox.jail.runtime import JailRuntime
from harborbox.models import Execution, Sandbox, SandboxTemplate, utc_now
from harborbox.notify import ExecutionNotifier
from harborbox.opensandbox_compat import (
    INTERNAL_PREFIX,
    OpenSandboxCreate,
    OpenSandboxListResponse,
    OpenSandboxPagination,
    OpenSandboxRenew,
    OpenSandboxRenewResponse,
    OpenSandboxResponse,
    create_metadata,
    parse_cpu,
    parse_memory_mb,
    response_for,
    template_for,
)
from harborbox.opensandbox_runtime import OpenSandboxRuntime
from harborbox.presenters import execution_response
from harborbox.reaper import reaper_loop
from harborbox.scheduler import (
    ACTIVE_EXECUTION_STATES,
    OVER_AGE_DETAIL,
    RESERVED_SANDBOX_STATES,
    TERMINAL_EXECUTION_STATES,
    Scheduler,
    has_sandbox_execution_slot,
    lazy_start_action,
    plan_pause,
    sandbox_is_over_age,
)
from harborbox.schemas import (
    BuildContextResponse,
    CapacityResponse,
    CommandCreate,
    ExecutionResponse,
    FileListResponse,
    FileReadResponse,
    FileUploadResponse,
    FileWriteRequest,
    HealthResponse,
    PauseRequest,
    ProcessCreate,
    SandboxCreate,
    SandboxResponse,
    SandboxUpdate,
    TemplateCreate,
    TemplateListResponse,
    TemplateResponse,
)
from harborbox.security import require_api_key
from harborbox.template_builder import TemplateBuilder
from harborbox.templates import (
    CONFORMANCE_VERSION,
    TemplateNotReadyError,
    TemplateSpecError,
    UnknownTemplateError,
    list_derived_templates,
    mark_template_used,
    needs_rebuild,
    resolve_template,
    static_template,
    validate_template_spec,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncSession

    from harborbox.runtime_protocol import SandboxRuntime


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


# Headroom over the execution's own timeout for an inline `wait=true`. The
# execution is timed out by the runtime at `timeout_seconds`; this covers the
# queue wait and the result write on top, so the inline wait does not give up
# on work that is about to land.
INLINE_WAIT_GRACE_SECONDS = 5


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    await create_schema()
    runtime: SandboxRuntime
    if settings.runtime_backend == "jail":
        runtime = JailRuntime(settings)
    else:
        runtime = OpenSandboxRuntime(settings)
    await runtime.start()
    context_store = BuildContextStore(settings, root=Path(settings.template_context_root))
    template_builder = TemplateBuilder(settings, context_store)
    notifier = ExecutionNotifier(settings)
    await notifier.start()
    scheduler = Scheduler(settings, runtime, template_builder, notifier)
    app.state.settings = settings
    app.state.runtime = runtime
    app.state.scheduler = scheduler
    app.state.template_builder = template_builder
    app.state.context_store = context_store
    app.state.notifier = notifier
    await scheduler.start()

    # Reclaims sandboxes nothing will come back for. Started after the
    # scheduler so a sweep never races an empty runtime on boot.
    reaper_stop = asyncio.Event()
    reaper_task: asyncio.Task[None] | None = None
    if settings.reaper_enabled:
        reaper_task = asyncio.create_task(
            reaper_loop(session_factory, runtime, settings, reaper_stop),
            name="harborbox-reaper",
        )

    try:
        yield
    finally:
        if reaper_task is not None:
            reaper_stop.set()
            reaper_task.cancel()
            await asyncio.gather(reaper_task, return_exceptions=True)
        await scheduler.stop()
        await template_builder.close()
        await notifier.close()
        await runtime.close()


app = FastAPI(
    title="Harborbox API",
    # From the package, not a literal. These drifted: `__init__` said 0.1.0
    # while this said 0.2.0, and since FastAPI's own default is *also* 0.1.0,
    # a version reported over `/openapi.json` could not distinguish "stale
    # deploy" from "nobody set a version". That ambiguity cost a deploy
    # investigation.
    version=__version__,
    description=(
        "Durable, resource-aware admission and orchestration for OpenSandbox"
    ),
    lifespan=lifespan,
)

authenticated = [Depends(require_api_key)]


def settings_from(request: Request) -> Settings:
    return request.app.state.settings  # type: ignore[no-any-return]


def runtime_from(request: Request) -> SandboxRuntime:
    return request.app.state.runtime  # type: ignore[no-any-return]


def scheduler_from(request: Request) -> Scheduler:
    return request.app.state.scheduler  # type: ignore[no-any-return]


def template_builder_from(request: Request) -> TemplateBuilder:
    return request.app.state.template_builder  # type: ignore[no-any-return]


def context_store_from(request: Request) -> BuildContextStore:
    return request.app.state.context_store  # type: ignore[no-any-return]


def notifier_from(request: Request) -> ExecutionNotifier:
    return request.app.state.notifier  # type: ignore[no-any-return]


async def get_sandbox_or_404(session: AsyncSession, sandbox_id: str) -> Sandbox:
    sandbox = await session.get(Sandbox, sandbox_id)
    if sandbox is None:
        raise HTTPException(status_code=404, detail="sandbox not found")
    return sandbox


async def get_execution_or_404(
    session: AsyncSession, execution_id: str
) -> Execution:
    execution = await session.get(Execution, execution_id)
    if execution is None:
        raise HTTPException(status_code=404, detail="execution not found")
    return execution


def opensandbox_error(detail: str, status_code: int = 422) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": "INVALID_REQUEST", "message": detail},
    )


# The lazy-start path fails in two ways that mean opposite things, and both
# used to be a bare 503 whose only difference was English prose in `detail`.
# A caller had to match on message text to tell "come back in a moment" from
# "this sandbox is dead", so in practice nobody did -- the e2e suite's own
# client raised both as the same `Server error '503 Service Unavailable'`
# (DEV-1996), and Onvo Lite runs this same path in production.
#
# Two machine-readable signals now separate them, and they agree:
#   * `detail.code`, matching `opensandbox_error`'s existing shape, and
#   * `Retry-After`, which `resume_sandbox`'s 429 already sends. Present
#     means retry; absent means the operation will not succeed on a retry.
# The status code stays 503 for both: it is the correct code for each, and
# changing it would break callers reading the status alone.
SANDBOX_STARTING_CODE = "SANDBOX_STARTING"
SANDBOX_START_FAILED_CODE = "SANDBOX_START_FAILED"


def sandbox_starting_error(detail: str) -> HTTPException:
    """503 for a start that is still running: retry and it may well succeed.

    `Scheduler.ensure_sandbox_ready` bounds the *caller's* wait, not the start
    itself, so the container is still coming up in the background when this is
    raised. `Retry-After` is deliberately short: a retry reattaches to that
    same in-flight start rather than beginning a second one.
    """
    return HTTPException(
        status_code=503,
        detail={"code": SANDBOX_STARTING_CODE, "message": detail},
        headers={"Retry-After": "1"},
    )


def sandbox_start_failed_error(detail: str) -> HTTPException:
    """503 for a start that failed: the sandbox is `failed` and will not recover.

    No `Retry-After`, and that absence is the contract -- retrying only
    re-reads a `failed` row. The caller's move is a new sandbox, not a
    second attempt at this one.
    """
    return HTTPException(
        status_code=503,
        detail={"code": SANDBOX_START_FAILED_CODE, "message": detail},
    )


async def ensure_ready(
    sandbox: Sandbox, request: Request, session: AsyncSession
) -> Sandbox:
    """Bring `sandbox` to `running` before an operation that needs it there.

    File I/O and the status-configuring PATCH used to require `running`
    outright and 409 otherwise -- but nothing except `create_execution` /
    `create_command` / `create_process` ever started a sandbox, so a sandbox
    whose first call was a file write (Onvo's own pattern: create, upload,
    transform) 409'd every time. This lazily starts it instead, admission-
    checked the same way `resume_sandbox` already checks capacity before
    starting one, and bounded by `lazy_start_wait_timeout_seconds` so a slow
    or stuck runtime surfaces as a clear 503 rather than hanging the request.

    Two different 503s: `sandbox_starting_error` means the start is still
    running and a retry may succeed, `sandbox_start_failed_error` means it
    failed and the sandbox is now `failed`. They are told apart by
    `detail.code` and by the presence of `Retry-After`, never by their
    message text.
    """
    action = lazy_start_action(sandbox.status)
    if action == "unavailable":
        raise HTTPException(
            status_code=409,
            detail=f"sandbox must be running; current status is {sandbox.status}",
            # A pause lands in seconds, and the sandbox then starts again.
            headers={"Retry-After": "1"} if sandbox.status == "pausing" else None,
        )
    if action == "ready":
        return sandbox

    settings = settings_from(request)
    scheduler = scheduler_from(request)
    if sandbox.status not in RESERVED_SANDBOX_STATES:
        # Pass the already-open `session` (this is ensure_ready's own
        # parameter, on the lazy-start path shared by every file/command/
        # process call) rather than let capacity() open its own second one
        # alongside it -- see DEV-2400.
        capacity = await scheduler.capacity(session)
        decision = can_admit(
            capacity,
            incremental_memory_mb=sandbox.memory_mb,
            incremental_cpu=sandbox.cpu,
            emergency_available_memory_mb=settings.emergency_available_memory_mb,
        )
        if not decision.admitted:
            raise HTTPException(
                status_code=429,
                detail=f"insufficient {decision.waiting_for} capacity",
                headers={"Retry-After": "1"},
            )
        # Reserve up front, in the same transaction as the decision above, so
        # a second concurrent request against this same `created` sandbox
        # sees `starting` (a RESERVED_SANDBOX_STATES member) and does not
        # double-count its memory/cpu against capacity.
        sandbox.status = "starting"
        await session.commit()

    try:
        await scheduler.ensure_sandbox_ready(
            sandbox.id, timeout_seconds=settings.lazy_start_wait_timeout_seconds
        )
    except SandboxStartTimeoutError as exc:
        # Not a failure: the start is still going in the background (see
        # `Scheduler.ensure_sandbox_ready`). A retry either finds `running`
        # or waits on the same in-flight start again.
        raise sandbox_starting_error(str(exc)) from exc
    except SandboxUnavailableError as exc:
        # Mirrors `resume_sandbox`'s own handling of the same exception, with
        # one refinement: refresh first, so a sandbox the scheduler already
        # discovered was concurrently killed keeps `killed` rather than this
        # overwriting it with `failed`.
        await session.refresh(sandbox)
        if sandbox.status not in {"killed", "failed"}:
            sandbox.status = "failed"
            await session.commit()
        raise sandbox_start_failed_error(str(exc)) from exc
    await session.refresh(sandbox)
    return sandbox


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(status="ok")


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse("/docs")


def static_template_response(settings: Settings, name: str) -> TemplateResponse:
    resolved = static_template(settings, name)
    return TemplateResponse(
        name=resolved.name,
        base=resolved.base,
        image=resolved.image,
        spec_hash=None,
        status="ready",
        version=settings.template_version,
        memory_mb=resolved.memory_mb,
        cpu=resolved.cpu,
        # `.get`, not `[name]`: HARBORBOX_WARM_POOL lists only the templates a
        # deployment wants warm, and the static base need not be one of them.
        # On 2026-11-12 production was set to `{"custom-39c01bbdfac9":4}` --
        # the one template that week's 1,472 sandboxes actually used -- and
        # every GET /v1/templates answered 500 with `KeyError: 'base'` until
        # `"base":0` was added back by hand. An unlisted template has no pool.
        warm_pool=settings.warm_pool_sizes.get(name, 0),
    )


def derived_template_response(
    settings: Settings, template: SandboxTemplate
) -> TemplateResponse:
    return TemplateResponse(
        name=template.name,
        base=template.base,
        image=template.image,
        spec_hash=template.spec_hash,
        status=template.status,  # type: ignore[arg-type]
        version=settings.template_version,
        memory_mb=template.memory_mb,
        cpu=template.cpu,
        # Zero unless this template is named in HARBORBOX_WARM_POOL. Pooling
        # every image a product built would trade a bounded image count for an
        # unbounded pool count, so it stays opt-in -- but a product's own image
        # is exactly the thing worth keeping warm, and this is the field an
        # operator checks to confirm the pool they configured took effect.
        warm_pool=settings.warm_pool_sizes.get(template.name, 0),
        error=template.error,
        conformance_version=template.conformance_version,
        created_at=template.created_at,
        updated_at=template.updated_at,
    )


@app.post(
    "/v1/build-contexts",
    response_model=BuildContextResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=authenticated,
)
async def create_build_context(request: Request) -> BuildContextResponse:
    """Store a tarball a caller-supplied Dockerfile can COPY from.

    The body is a gzipped tar, sent raw rather than as multipart: there is
    exactly one part, and multipart would add a parser between hostile bytes
    and the tar validation for no benefit.

    Content-addressed and idempotent -- the same archive uploaded twice is one
    stored context and one digest, which is also what lets an unchanged context
    keep a template's hash stable across re-uploads.
    """
    settings = settings_from(request)
    payload = await request.body()
    if not payload:
        raise HTTPException(status_code=422, detail="build context is empty")
    if len(payload) > settings.template_max_context_bytes:
        raise HTTPException(
            status_code=413,
            detail=(
                f"build context exceeds {settings.template_max_context_bytes} bytes"
            ),
        )
    try:
        digest = context_store_from(request).save(payload)
    except BuildContextError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return BuildContextResponse(digest=digest, bytes=len(payload))


@app.get(
    "/v1/templates",
    response_model=TemplateListResponse,
    dependencies=authenticated,
)
async def list_templates(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> TemplateListResponse:
    settings = settings_from(request)
    templates = [
        static_template_response(settings, name) for name in settings.template_images
    ]
    templates.extend(
        derived_template_response(settings, template)
        for template in await list_derived_templates(session)
    )
    return TemplateListResponse(templates=templates)


@app.post(
    "/v1/templates",
    response_model=TemplateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=authenticated,
)
async def create_template(
    body: TemplateCreate,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> TemplateResponse:
    settings = settings_from(request)
    try:
        spec = validate_template_spec(
            settings, dockerfile=body.dockerfile, context=body.context
        )
    except TemplateSpecError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # A template brings no sizing of its own, so it takes the deployment-wide
    # sandbox defaults unless the caller sizes it explicitly.
    default_memory_mb = settings.default_sandbox_memory_mb
    default_cpu = settings.default_sandbox_cpu
    memory_mb = body.memory_mb or default_memory_mb
    cpu = body.cpu or default_cpu
    if memory_mb > settings.max_sandbox_memory_mb:
        raise HTTPException(
            status_code=422,
            detail=f"memory_mb cannot exceed {settings.max_sandbox_memory_mb}",
        )
    if cpu > settings.max_sandbox_cpu:
        raise HTTPException(
            status_code=422,
            detail=f"cpu cannot exceed {settings.max_sandbox_cpu}",
        )

    template = await session.get(SandboxTemplate, spec.name)
    if template is not None and template.status != "failed":
        # `building` counts as known too: the caller polls rather than starting a
        # second build of the identical spec.
        #
        # Sizing here is last-writer-wins between teams that share a package set,
        # because `spec_hash` excludes resource overrides by design. That is
        # acceptable only because it is a default hint: `POST /v1/sandboxes`
        # takes per-sandbox sizing from the request.
        template.memory_mb = memory_mb
        template.cpu = cpu
        template.last_used_at = utc_now()
        await session.commit()
        await session.refresh(template)
        if needs_rebuild(template):
            # Its image predates the conformance layer this code appends
            # (DEV-2611). Rebuild under the same name -- products pin names --
            # but leave the row `ready` on its current image: sandboxes keep
            # being created from that until the builder swaps the new one in.
            # The builder ignores a name it is already building, so a product
            # that POSTs on every boot does not queue the same rebuild twice.
            template_builder_from(request).schedule_build(template.name)
        response.status_code = status.HTTP_200_OK
        return derived_template_response(settings, template)

    if template is None:
        template = SandboxTemplate(
            name=spec.name,
            base="",
            spec_hash=spec.spec_hash,
            spec=spec.as_json(),
            image=settings.derived_template_image(spec.name, CONFORMANCE_VERSION),
            status="building",
            memory_mb=memory_mb,
            cpu=cpu,
        )
        session.add(template)
    else:
        template.spec = spec.as_json()
        template.image = settings.derived_template_image(
            spec.name, CONFORMANCE_VERSION
        )
        template.status = "building"
        template.error = None
        template.memory_mb = memory_mb
        template.cpu = cpu
        template.last_used_at = utc_now()
    await session.commit()
    await session.refresh(template)

    template_builder_from(request).schedule_build(template.name)
    return derived_template_response(settings, template)


@app.get(
    "/v1/templates/{name}",
    response_model=TemplateResponse,
    dependencies=authenticated,
)
async def get_template(
    name: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> TemplateResponse:
    settings = settings_from(request)
    if name in settings.template_images:
        return static_template_response(settings, name)
    template = await session.get(SandboxTemplate, name)
    if template is None:
        raise HTTPException(status_code=404, detail="template not found")
    return derived_template_response(settings, template)


@app.delete(
    "/v1/templates/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=authenticated,
)
async def delete_template(
    name: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Response:
    settings = settings_from(request)
    if name in settings.template_images:
        raise HTTPException(
            status_code=409,
            detail=f"{name} is a statically configured template and cannot be deleted",
        )
    template = await session.get(SandboxTemplate, name)
    if template is None:
        raise HTTPException(status_code=404, detail="template not found")
    image = template.image
    await session.delete(template)
    await session.commit()
    await template_builder_from(request).remove_image(image)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post(
    "/v1/sandboxes",
    response_model=SandboxResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=authenticated,
)
async def create_sandbox(
    body: SandboxCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Sandbox:
    settings = settings_from(request)
    try:
        resolved = await resolve_template(session, settings, body.template)
    except UnknownTemplateError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except TemplateNotReadyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # An explicit request value always wins. The template row's sizing is a
    # default hint only: `spec_hash` deliberately excludes resource overrides, so
    # teams sharing a package set share one row and its stored `memory_mb`/`cpu`
    # are last-writer-wins. Per-team sizing has to come from the request.
    memory_mb = body.memory_mb if body.memory_mb is not None else resolved.memory_mb
    cpu = body.cpu if body.cpu is not None else resolved.cpu
    if memory_mb > settings.max_sandbox_memory_mb:
        raise HTTPException(
            status_code=422,
            detail=f"memory_mb cannot exceed {settings.max_sandbox_memory_mb}",
        )
    if cpu > settings.max_sandbox_cpu:
        raise HTTPException(
            status_code=422,
            detail=f"cpu cannot exceed {settings.max_sandbox_cpu}",
        )

    # No pooled-row adoption here on purpose.
    #
    # `main` warmed spare sandboxes as `Sandbox.status == "pooled"` rows and
    # adopted one here when `(memory_mb, cpu, egress)` matched. Templates make
    # that match unsound: those rows carry no template, so the shape they agree
    # on says nothing about which image is inside, and a pooled `onvo-pro`
    # container would be handed to a `relaydeck` caller.
    #
    # 0.2.0 replaces it one layer down with `OpenSandboxWarmPools`, which keys
    # pools by template (`warm_pool.py`) and is reached through
    # `runtime.acquire`. Same latency win, and correct per template rather than
    # only for the default shape.
    metadata = dict(body.metadata)
    metadata["template"] = resolved.name
    metadata["template_version"] = settings.template_version
    if resolved.derived:
        metadata["template_base"] = resolved.base
        metadata["template_spec_hash"] = resolved.spec_hash or ""
    await mark_template_used(session, resolved)

    sandbox = Sandbox(
        id=new_id("sbx"),
        status="created",
        agent_token=secrets.token_urlsafe(32),
        memory_mb=memory_mb,
        cpu=cpu,
        pids_limit=settings.sandbox_pids_limit,
        # Clamped to `max_idle_timeout_seconds`, the deployment default
        # included: a default of 0 would otherwise hand every caller the
        # "never suspend" sandbox the cap exists to remove.
        idle_timeout_seconds=settings.clamp_idle_timeout(
            body.idle_timeout_seconds
            if body.idle_timeout_seconds is not None
            else settings.default_idle_timeout_seconds
        ),
        conformance_version=resolved.conformance_version,
        metadata_=metadata,
    )
    session.add(sandbox)
    await session.commit()
    await session.refresh(sandbox)
    return sandbox


@app.get(
    "/v1/sandboxes",
    response_model=list[SandboxResponse],
    dependencies=authenticated,
)
async def list_sandboxes(
    session: AsyncSession = Depends(get_session),
) -> list[Sandbox]:
    result = await session.scalars(
        select(Sandbox)
        .where(Sandbox.status != "killed")
        .order_by(Sandbox.created_at.desc())
    )
    return list(result)


@app.get(
    "/v1/sandboxes/{sandbox_id}",
    response_model=SandboxResponse,
    dependencies=authenticated,
)
async def get_sandbox(
    sandbox_id: str,
    session: AsyncSession = Depends(get_session),
) -> Sandbox:
    return await get_sandbox_or_404(session, sandbox_id)


@app.patch(
    "/v1/sandboxes/{sandbox_id}",
    response_model=SandboxResponse,
    dependencies=authenticated,
)
async def update_sandbox(
    sandbox_id: str,
    body: SandboxUpdate,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Sandbox:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    if lazy_start_action(sandbox.status) == "unavailable":
        raise HTTPException(status_code=409, detail=f"cannot update {sandbox.status}")
    # A never-started sandbox is lazily started here, the same way the file
    # endpoints do: an idle timeout only means anything once the sandbox is
    # actually running (the reaper only ever cold-pauses `running`
    # sandboxes), and a caller configuring it is, in practice, about to use
    # the sandbox (this is exactly Onvo's own pattern: create, configure,
    # then run). A caller who *explicitly paused* the sandbox is a different
    # story: `paused_cold`/`paused_memory` are left exactly as this endpoint
    # always left them -- a metadata PATCH must not have the side effect of
    # spinning a container back up and restarting idle accounting on a
    # sandbox someone deliberately put to sleep. Only file I/O, where there
    # is no way to serve the request without a live container, revives a
    # paused sandbox.
    if sandbox.status in {"created", "starting"}:
        sandbox = await ensure_ready(sandbox, request, session)
    if body.idle_timeout_seconds is not None:
        # Same clamp as create. Without it the cap is one PATCH away from
        # meaning nothing.
        sandbox.idle_timeout_seconds = settings_from(request).clamp_idle_timeout(
            body.idle_timeout_seconds
        )
    sandbox.last_activity_at = utc_now()
    await session.commit()
    await session.refresh(sandbox)
    return sandbox


@app.post(
    "/v1/sandboxes/{sandbox_id}/pause",
    response_model=SandboxResponse,
    dependencies=authenticated,
)
async def pause_sandbox(
    sandbox_id: str,
    body: PauseRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Sandbox:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    active = await session.scalar(
        select(func.count()).select_from(Execution).where(
            Execution.sandbox_id == sandbox_id,
            Execution.status.in_(ACTIVE_EXECUTION_STATES),
        )
    )
    if active:
        raise HTTPException(status_code=409, detail="sandbox has an active execution")
    plan = plan_pause(sandbox.status, memory=body.memory)
    if plan is None:
        raise HTTPException(status_code=409, detail=f"cannot pause {sandbox.status}")
    if plan.call_runtime:
        # Through the scheduler's claim, not straight to the runtime: the
        # check above is a read, and a command admitted after it would run in
        # the container the pause removes. `suspend` works on its own rows,
        # so this session lets go of its copy first.
        session.expunge(sandbox)
        if not await scheduler_from(request).suspend(sandbox, memory=body.memory):
            raise HTTPException(status_code=409, detail="sandbox has an active execution")
        return await get_sandbox_or_404(session, sandbox_id)
    sandbox.status = plan.target
    if plan.target == "paused_cold":
        sandbox.container_id = None
        sandbox.container_name = None
    await session.commit()
    await session.refresh(sandbox)
    return sandbox


@app.post(
    "/v1/sandboxes/{sandbox_id}/resume",
    response_model=SandboxResponse,
    dependencies=authenticated,
)
async def resume_sandbox(
    sandbox_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Sandbox:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    if sandbox.status == "running":
        return sandbox
    if sandbox.status not in {"created", "paused_memory", "paused_cold"}:
        raise HTTPException(status_code=409, detail=f"cannot resume {sandbox.status}")

    scheduler = scheduler_from(request)
    # Pass the already-open `session` rather than let capacity() open its own
    # second one alongside it -- see DEV-2400.
    capacity = await scheduler.capacity(session)
    already_reserved = sandbox.status == "paused_memory"
    decision = can_admit(
        capacity,
        incremental_memory_mb=0 if already_reserved else sandbox.memory_mb,
        incremental_cpu=sandbox.cpu,
        emergency_available_memory_mb=(
            settings_from(request).emergency_available_memory_mb
        ),
    )
    if not decision.admitted:
        raise HTTPException(
            status_code=429,
            detail=f"insufficient {decision.waiting_for} capacity",
            headers={"Retry-After": "1"},
        )

    sandbox.status = "starting"
    await session.commit()
    try:
        started = await runtime_from(request).resume(sandbox)
        sandbox.container_id = started.id
        sandbox.container_name = started.name
        sandbox.status = "running"
        sandbox.last_activity_at = utc_now()
        await session.commit()
        await session.refresh(sandbox)
        await runtime_from(request).wait_until_ready(sandbox)
    except SandboxStartTimeoutError as exc:
        # Slow, not dead (DEV-2032). An explicit resume gets the same two-way
        # answer a lazy start does, for the same reason: a resume that ran past
        # its budget has not proved anything about the sandbox. The row keeps
        # the `starting` set above, which `lazy_start_action` and
        # `_ensure_running_locked` both accept, so the retry this 503 invites
        # resumes the same sandbox rather than bouncing off a `failed` row.
        raise sandbox_starting_error(str(exc)) from exc
    except SandboxUnavailableError as exc:
        sandbox.status = "failed"
        await session.commit()
        # Same code as `ensure_ready`'s own failed-start 503: identical
        # condition, and a caller that resumes explicitly reads the same
        # contract as one that triggers a lazy start with a file write.
        raise sandbox_start_failed_error(str(exc)) from exc
    else:
        return sandbox


@app.delete(
    "/v1/sandboxes/{sandbox_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=authenticated,
)
async def kill_sandbox(
    sandbox_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Response:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    # `cancel_requested` as well as the status, because the status alone is not
    # durable against a concurrent scheduler pass: that pass may already hold a
    # snapshot where this execution is `queued`, and committing it would write
    # `admitted` straight over `cancelled` — resurrecting a sandbox the caller has
    # already been told is gone, container and memory reservation included.
    # `cancel_requested` is the flag the scheduler re-checks, so a lost update on
    # `status` still ends with the execution cancelled.
    await session.execute(
        update(Execution)
        .where(
            Execution.sandbox_id == sandbox_id,
            Execution.status == "queued",
        )
        .values(status="cancelled", cancel_requested=True, finished_at=utc_now())
    )
    # `killed` is saved before the runtime is called, not after. A start in
    # flight that comes up afterwards finds it and removes its own container
    # (`Scheduler._ensure_running_locked`). Saved after, it overwrote the
    # `running` such a start had just written, and the container ran on with
    # no row pointing at it. The reread picks up a container id a start saved
    # before this commit.
    sandbox.status = "killed"
    await session.commit()
    await session.refresh(sandbox)
    await runtime_from(request).kill(sandbox)
    sandbox.container_id = None
    sandbox.container_name = None
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post(
    "/opensandbox/v1/sandboxes",
    response_model=OpenSandboxResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=authenticated,
    tags=["OpenSandbox compatibility"],
)
async def opensandbox_create(
    body: OpenSandboxCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> OpenSandboxResponse:
    settings = settings_from(request)
    try:
        template = template_for(body, settings)
        memory_mb = (
            parse_memory_mb(body.resource_limits["memory"])
            if "memory" in body.resource_limits
            else settings.default_sandbox_memory_mb
        )
        cpu = (
            parse_cpu(body.resource_limits["cpu"])
            if "cpu" in body.resource_limits
            else settings.default_sandbox_cpu
        )
        metadata = create_metadata(body, template=template)
    except (KeyError, ValueError) as exc:
        raise opensandbox_error(str(exc)) from exc

    sandbox = await create_sandbox(
        SandboxCreate(
            template=template,
            memory_mb=memory_mb,
            cpu=cpu,
            idle_timeout_seconds=settings.default_idle_timeout_seconds,
            metadata=metadata,
        ),
        request,
        session,
    )
    try:
        sandbox = await resume_sandbox(sandbox.id, request, session)
    except HTTPException:
        await session.delete(sandbox)
        await session.commit()
        raise
    return response_for(sandbox, settings)


@app.get(
    "/opensandbox/v1/sandboxes",
    response_model=OpenSandboxListResponse,
    response_model_by_alias=True,
    dependencies=authenticated,
    tags=["OpenSandbox compatibility"],
)
async def opensandbox_list(
    request: Request,
    state: list[str] | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, alias="pageSize", ge=1, le=200),
    session: AsyncSession = Depends(get_session),
) -> OpenSandboxListResponse:
    sandboxes = list(
        await session.scalars(select(Sandbox).order_by(Sandbox.created_at.desc()))
    )
    responses = [response_for(item, settings_from(request)) for item in sandboxes]
    if state:
        requested = {item.lower() for item in state}
        responses = [item for item in responses if item.status.state.lower() in requested]
    total = len(responses)
    start = (page - 1) * page_size
    items = responses[start : start + page_size]
    total_pages = (total + page_size - 1) // page_size
    return OpenSandboxListResponse(
        items=items,
        pagination=OpenSandboxPagination(
            page=page,
            pageSize=page_size,
            totalItems=total,
            totalPages=total_pages,
            hasNextPage=page < total_pages,
        ),
    )


@app.get(
    "/opensandbox/v1/sandboxes/{sandbox_id}",
    response_model=OpenSandboxResponse,
    response_model_by_alias=True,
    dependencies=authenticated,
    tags=["OpenSandbox compatibility"],
)
async def opensandbox_get(
    sandbox_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> OpenSandboxResponse:
    return response_for(
        await get_sandbox_or_404(session, sandbox_id), settings_from(request)
    )


@app.delete(
    "/opensandbox/v1/sandboxes/{sandbox_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=authenticated,
    tags=["OpenSandbox compatibility"],
)
async def opensandbox_delete(
    sandbox_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Response:
    return await kill_sandbox(sandbox_id, request, session)


@app.post(
    "/opensandbox/v1/sandboxes/{sandbox_id}/pause",
    response_model=OpenSandboxResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=authenticated,
    tags=["OpenSandbox compatibility"],
)
async def opensandbox_pause(
    sandbox_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> OpenSandboxResponse:
    sandbox = await pause_sandbox(
        sandbox_id, PauseRequest(memory=True), request, session
    )
    return response_for(sandbox, settings_from(request))


@app.post(
    "/opensandbox/v1/sandboxes/{sandbox_id}/resume",
    response_model=OpenSandboxResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=authenticated,
    tags=["OpenSandbox compatibility"],
)
async def opensandbox_resume(
    sandbox_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> OpenSandboxResponse:
    sandbox = await resume_sandbox(sandbox_id, request, session)
    return response_for(sandbox, settings_from(request))


@app.post(
    "/opensandbox/v1/sandboxes/{sandbox_id}/renew-expiration",
    response_model=OpenSandboxRenewResponse,
    response_model_by_alias=True,
    dependencies=authenticated,
    tags=["OpenSandbox compatibility"],
)
async def opensandbox_renew(
    sandbox_id: str,
    body: OpenSandboxRenew,
    session: AsyncSession = Depends(get_session),
) -> OpenSandboxRenewResponse:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    expires_at = body.expires_at.astimezone(UTC)
    if expires_at <= utc_now():
        message = "expiresAt must be in the future"
        raise opensandbox_error(message)
    metadata = dict(sandbox.metadata_)
    metadata[f"{INTERNAL_PREFIX}expires_at"] = expires_at.isoformat()
    sandbox.metadata_ = metadata
    await session.commit()
    return OpenSandboxRenewResponse(expiresAt=expires_at)


@app.patch(
    "/opensandbox/v1/sandboxes/{sandbox_id}/metadata",
    response_model=OpenSandboxResponse,
    response_model_by_alias=True,
    dependencies=authenticated,
    tags=["OpenSandbox compatibility"],
)
async def opensandbox_patch_metadata(
    sandbox_id: str,
    body: dict[str, str | None],
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> OpenSandboxResponse:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    metadata = dict(sandbox.metadata_)
    for key, value in body.items():
        if key.startswith(INTERNAL_PREFIX):
            message = f"metadata key {key} is reserved"
            raise opensandbox_error(message)
        if value is None:
            metadata.pop(key, None)
        else:
            metadata[key] = value
    sandbox.metadata_ = metadata
    await session.commit()
    await session.refresh(sandbox)
    return response_for(sandbox, settings_from(request))


@dataclass(frozen=True)
class _ExecutionSpec:
    """What the caller wants run; bundled to keep `enqueue`'s signature small."""

    kind: str
    command: str | None
    environment: dict[str, str]
    cwd: str | None
    timeout_seconds: int | None
    wait: bool = False
    wait_timeout_seconds: int | None = None


@dataclass
class _EnqueueContext:
    """The request-scoped collaborators `enqueue` needs, bundled like the spec.

    `notifier` and `response` are optional so a caller that only wants a job
    queued -- and every test that does -- can pass neither; without a notifier
    `wait=true` degrades to the old fire-and-poll behaviour rather than failing.
    """

    settings: Settings
    session: AsyncSession
    notifier: ExecutionNotifier | None = None
    response: Response | None = None


async def _await_execution(
    *,
    execution_id: str,
    notifier: ExecutionNotifier,
    settings: Settings,
    # How long the caller is willing to hold the request open. Expiry is a
    # normal outcome that returns a 202, not a failed operation, so
    # `asyncio.timeout` at the call site would express the wrong thing.
    timeout: float,  # noqa: ASYNC109 - see above
) -> Execution | None:
    """Block until `execution_id` finishes, or until `timeout`.

    Returns the finished row, or None if the wait ran out -- in which case the
    caller still has a perfectly good 202 to hand back and the client falls back
    to polling. That is the whole failure mode: `wait=true` is an optimisation
    over the poll loop, never a different contract.

    The waiter is registered before the first read, because the execution can
    finish in the gap between reading a non-terminal status and starting to
    wait; registering first means that notification is not missed.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    with notifier.execution_waiter(execution_id) as finished:
        while True:
            # A fresh session per read: the request-scoped one holds a
            # transaction snapshot and an identity map, and would keep handing
            # back the queued row the scheduler has since replaced.
            async with session_factory() as reader:
                execution = await reader.get(Execution, execution_id)
                if execution is None:
                    return None
                if execution.status in TERMINAL_EXECUTION_STATES:
                    reader.expunge(execution)
                    return execution

            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            finished.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    finished.wait(),
                    # Bounded by the scheduler's own fallback interval so a
                    # missed notification costs one tick, not the whole wait.
                    timeout=min(remaining, settings.scheduler_poll_seconds),
                )


async def enqueue(
    *,
    sandbox_id: str,
    spec: _ExecutionSpec,
    context: _EnqueueContext,
) -> ExecutionResponse:
    settings = context.settings
    session = context.session
    notifier = context.notifier
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    if sandbox.status in {"killed", "failed"}:
        raise HTTPException(status_code=409, detail=f"sandbox is {sandbox.status}")
    if sandbox_is_over_age(
        sandbox.created_at,
        now=utc_now(),
        max_lifetime_seconds=settings.max_sandbox_lifetime_seconds,
    ):
        # Refused here as well as at admission (`_reject_ineligible`), so the
        # caller gets the same 409 a killed sandbox gives instead of a 202 for
        # an execution that can only fail. The sandbox is about to be killed:
        # the expiry sweep takes it as soon as nothing is running in it.
        raise HTTPException(status_code=409, detail=OVER_AGE_DETAIL)
    queue_depth = await session.scalar(
        select(func.count()).select_from(Execution).where(Execution.status == "queued")
    )
    if int(queue_depth or 0) >= settings.max_queue_depth:
        raise HTTPException(
            status_code=429,
            detail="execution queue is full",
            headers={"Retry-After": "1"},
        )
    timeout = spec.timeout_seconds or settings.default_execution_timeout_seconds
    if timeout > settings.max_execution_timeout_seconds:
        raise HTTPException(
            status_code=422,
            detail=(
                "timeout_seconds cannot exceed "
                f"{settings.max_execution_timeout_seconds}"
            ),
        )
    if len((spec.command or "").encode("utf-8")) > settings.max_code_bytes:
        raise HTTPException(status_code=413, detail="execution payload is too large")

    execution = Execution(
        id=new_id("exec"),
        sandbox_id=sandbox.id,
        kind=spec.kind,
        status="queued",
        command=spec.command,
        environment=spec.environment,
        cwd=spec.cwd,
        timeout_seconds=timeout,
    )
    session.add(execution)
    await session.commit()
    await session.refresh(execution)

    if notifier is None:
        return await execution_response(session, execution, waiting_for="worker")

    # After the commit, never before: a scheduler woken by this notification
    # opens its own transaction, and one opened before the commit lands sees no
    # queued row and goes back to sleep until its fallback tick.
    await notifier.notify_queued()
    if not spec.wait:
        return await execution_response(session, execution, waiting_for="worker")

    finished = await _await_execution(
        execution_id=execution.id,
        notifier=notifier,
        settings=settings,
        timeout=min(
            spec.wait_timeout_seconds or timeout + INLINE_WAIT_GRACE_SECONDS,
            settings.max_execution_timeout_seconds + INLINE_WAIT_GRACE_SECONDS,
        ),
    )
    if finished is None:
        # Still running. The 202 and the execution id are unchanged, so a client
        # that asked to wait and ran out of patience just polls like any other.
        await session.refresh(execution)
        return await execution_response(session, execution, waiting_for="worker")
    if context.response is not None:
        # It really did complete in this request, so this is no longer "accepted
        # for later" -- saying 202 would misreport a body that carries the result.
        context.response.status_code = status.HTTP_200_OK
    return await execution_response(session, finished)


@app.post(
    "/v1/sandboxes/{sandbox_id}/commands",
    response_model=ExecutionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=authenticated,
)
async def create_command(
    sandbox_id: str,
    body: CommandCreate,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> ExecutionResponse:
    return await enqueue(
        sandbox_id=sandbox_id,
        spec=_ExecutionSpec(
            kind="command",
            command=body.command,
            environment=body.env,
            cwd=body.cwd,
            timeout_seconds=body.timeout_seconds,
            wait=body.wait,
            wait_timeout_seconds=body.wait_timeout_seconds,
        ),
        context=_EnqueueContext(
            settings=settings_from(request),
            session=session,
            notifier=notifier_from(request),
            response=response,
        ),
    )


@app.post(
    "/v1/sandboxes/{sandbox_id}/processes",
    response_model=ExecutionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=authenticated,
)
async def create_process(
    sandbox_id: str,
    body: ProcessCreate,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> ExecutionResponse:
    settings = settings_from(request)
    process_spec = json.dumps(
        {
            "executable": body.executable,
            "args": body.args,
            "stdin": body.stdin,
        },
        separators=(",", ":"),
    )
    return await enqueue(
        sandbox_id=sandbox_id,
        spec=_ExecutionSpec(
            kind="process",
            command=process_spec,
            environment=seal_environment(settings, body.env, body.secret_env),
            cwd=body.cwd,
            timeout_seconds=body.timeout_seconds,
            wait=body.wait,
            wait_timeout_seconds=body.wait_timeout_seconds,
        ),
        context=_EnqueueContext(
            settings=settings,
            session=session,
            notifier=notifier_from(request),
            response=response,
        ),
    )


@app.get(
    "/v1/executions/{execution_id}",
    response_model=ExecutionResponse,
    dependencies=authenticated,
)
async def get_execution(
    execution_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> ExecutionResponse:
    execution = await get_execution_or_404(session, execution_id)
    waiting_for = None
    if execution.status == "queued":
        sandbox = await get_sandbox_or_404(session, execution.sandbox_id)
        active_count = int(
            await session.scalar(
                select(func.count())
                .select_from(Execution)
                .where(
                    Execution.sandbox_id == sandbox.id,
                    Execution.status.in_(ACTIVE_EXECUTION_STATES),
                )
            )
            or 0
        )
        blocked_by_sandbox = not has_sandbox_execution_slot(
            active_count=active_count,
            limit=settings_from(request).max_concurrent_executions_per_sandbox,
        )
        if blocked_by_sandbox:
            waiting_for = "sandbox"
        else:
            # Pass the already-open `session` rather than let capacity() open
            # its own second one alongside it -- see DEV-2400.
            capacity = await scheduler_from(request).capacity(session)
            already_reserved = sandbox.status in RESERVED_SANDBOX_STATES
            decision = can_admit(
                capacity,
                incremental_memory_mb=0 if already_reserved else sandbox.memory_mb,
                incremental_cpu=(
                    0.0
                    if sandbox.status in {"running", "starting"}
                    else sandbox.cpu
                ),
                emergency_available_memory_mb=(
                    settings_from(request).emergency_available_memory_mb
                ),
            )
            waiting_for = decision.waiting_for or "worker"
    return await execution_response(session, execution, waiting_for=waiting_for)


@app.post(
    "/v1/executions/{execution_id}/cancel",
    response_model=ExecutionResponse,
    dependencies=authenticated,
)
async def cancel_execution(
    execution_id: str,
    session: AsyncSession = Depends(get_session),
) -> ExecutionResponse:
    execution = await get_execution_or_404(session, execution_id)
    # Conditional on `queued` in the statement itself, not on the status read
    # above: the scheduler can admit the execution between that read and this
    # write, and an unconditional write then cancels a command that runs anyway.
    await session.execute(
        update(Execution)
        .where(Execution.id == execution_id, Execution.status == "queued")
        .values(
            status="cancelled",
            cancel_requested=True,
            environment=scrub_environment(execution.environment),
            finished_at=utc_now(),
        )
    )
    await session.commit()
    await session.refresh(execution)
    if execution.status not in TERMINAL_EXECUTION_STATES:
        raise HTTPException(
            status_code=409,
            detail="running execution interruption is not implemented",
        )
    return await execution_response(session, execution)


@app.get(
    "/v1/executions/{execution_id}/events",
    dependencies=authenticated,
)
async def execution_events(execution_id: str, request: Request) -> StreamingResponse:
    notifier = notifier_from(request)
    settings = settings_from(request)

    async def events() -> AsyncIterator[str]:
        previous: str | None = None
        # Registered around the whole stream, not per iteration: a completion
        # arriving between the read and the wait would otherwise be missed, and
        # the stream would sit out a keepalive interval before reporting a
        # result it could already see.
        with notifier.execution_waiter(execution_id) as finished:
            while True:
                async with session_factory() as session:
                    execution = await session.get(Execution, execution_id)
                    if execution is None:
                        yield 'event: error\ndata: {"detail":"execution not found"}\n\n'
                        return
                    response = await execution_response(session, execution)
                    payload = response.model_dump_json()
                    if payload != previous:
                        yield f"event: execution\ndata: {payload}\n\n"
                        previous = payload
                    else:
                        yield ": keepalive\n\n"
                    if execution.status in TERMINAL_EXECUTION_STATES:
                        return
                finished.clear()
                with contextlib.suppress(TimeoutError):
                    # Was a flat one-second tick, which put up to a second
                    # between an execution finishing and the client hearing
                    # about it. Now the sleep is only the keepalive floor: a
                    # notification cuts it short.
                    await asyncio.wait_for(
                        finished.wait(), timeout=settings.execution_stream_keepalive_seconds
                    )

    return StreamingResponse(events(), media_type="text/event-stream")


@app.get(
    "/v1/sandboxes/{sandbox_id}/files",
    response_model=FileReadResponse,
    dependencies=authenticated,
)
async def read_file(
    sandbox_id: str,
    request: Request,
    path: str = Query(...),
    session: AsyncSession = Depends(get_session),
) -> FileReadResponse:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    sandbox = await ensure_ready(sandbox, request, session)
    try:
        return await runtime_from(request).read_file(sandbox, path)
    except SandboxFileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.put(
    "/v1/sandboxes/{sandbox_id}/files",
    response_model=FileReadResponse,
    dependencies=authenticated,
)
async def write_file(
    sandbox_id: str,
    body: FileWriteRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> FileReadResponse:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    sandbox = await ensure_ready(sandbox, request, session)
    try:
        return await runtime_from(request).write_file(sandbox, body)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, detail=exc.response.text) from exc


@app.put(
    "/v1/sandboxes/{sandbox_id}/files/content",
    response_model=FileUploadResponse,
    dependencies=authenticated,
)
async def upload_file_content(
    sandbox_id: str,
    request: Request,
    path: str = Query(...),
    session: AsyncSession = Depends(get_session),
) -> FileUploadResponse:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    sandbox = await ensure_ready(sandbox, request, session)
    content_length = request.headers.get("content-length")
    max_bytes = settings_from(request).max_upload_bytes
    if content_length and int(content_length) > max_bytes:
        raise HTTPException(status_code=413, detail="file exceeds upload limit")
    try:
        return await runtime_from(request).write_file_stream(
            sandbox,
            path,
            request.stream(),
        )
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, detail=exc.response.text) from exc


@app.get(
    "/v1/sandboxes/{sandbox_id}/files/list",
    response_model=FileListResponse,
    dependencies=authenticated,
)
async def list_files(
    sandbox_id: str,
    request: Request,
    path: str = Query(default="."),
    session: AsyncSession = Depends(get_session),
) -> FileListResponse:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    sandbox = await ensure_ready(sandbox, request, session)
    try:
        return await runtime_from(request).list_files(sandbox, path)
    except SandboxFileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.delete(
    "/v1/sandboxes/{sandbox_id}/files",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=authenticated,
)
async def remove_file(
    sandbox_id: str,
    request: Request,
    path: str = Query(...),
    session: AsyncSession = Depends(get_session),
) -> Response:
    sandbox = await get_sandbox_or_404(session, sandbox_id)
    sandbox = await ensure_ready(sandbox, request, session)
    try:
        await runtime_from(request).remove_file(sandbox, path)
    except SandboxFileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get(
    "/v1/capacity",
    response_model=CapacityResponse,
    dependencies=authenticated,
)
async def get_capacity(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> CapacityResponse:
    # Pass the already-open `session` rather than let capacity() open its own
    # second one alongside it -- see DEV-2400.
    capacity = await scheduler_from(request).capacity(session)
    running_sandboxes = await session.scalar(
        select(func.count()).select_from(Sandbox).where(
            Sandbox.status.in_(RESERVED_SANDBOX_STATES)
        )
    )
    running_executions = await session.scalar(
        select(func.count()).select_from(Execution).where(
            Execution.status.in_(ACTIVE_EXECUTION_STATES)
        )
    )
    queued_executions = await session.scalar(
        select(func.count()).select_from(Execution).where(Execution.status == "queued")
    )
    return CapacityResponse(
        total_memory_mb=capacity.total_memory_mb,
        reserve_memory_mb=capacity.reserve_memory_mb,
        configured_sandbox_budget_mb=capacity.configured_sandbox_budget_mb,
        sandbox_budget_mb=capacity.sandbox_budget_mb,
        reserved_memory_mb=capacity.reserved_memory_mb,
        warm_pool_reserved_memory_mb=capacity.warm_pool_reserved_memory_mb,
        warm_pool_reserved_cpu=capacity.warm_pool_reserved_cpu,
        warm_pool_target_sandboxes=capacity.warm_pool_target_sandboxes,
        available_reservation_mb=capacity.available_reservation_mb,
        host_available_memory_mb=capacity.host_available_memory_mb,
        running_sandboxes=int(running_sandboxes or 0),
        running_executions=int(running_executions or 0),
        queued_executions=int(queued_executions or 0),
    )
