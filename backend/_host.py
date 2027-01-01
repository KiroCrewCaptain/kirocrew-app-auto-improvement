"""Every place Auto-Improvement reaches into the Kiro Crew gateway, in one module.

An external app's Python runs inside the gateway process (its hooks) or as a
child the gateway starts with its own interpreter (the stdio MCP server). It
needs two kinds of host surface:

1. **The App Kit context** handed to its hooks (``ctx``): the data directory
   (``ctx.data_dir``), the owner gate (``ctx.require_owner``, App Kit level 1),
   the seam level (``ctx.sdk_level``), health reporting (``ctx.health``), the
   security event log writer (``ctx.audit``), the app's own lifecycle
   (``ctx.lifecycle``, App Kit level 2), the app's sealed record, which holds the
   clone quarantine markers (``ctx.sealed_record``, level 54), the gateway's turn
   pool the agent turns run on (``ctx.turns``, levels 38, 43 and 44) and the app's
   own Bots (``ctx.members``, level 36), through which the Bots an earlier version
   made are retired. These are public seams. Each is read off the
   context with ``getattr`` and has a fallback that is never MORE permissive
   than the host: no owner gate refuses every caller, the owner included.
   :func:`seam` is that read for a seam held to the App Kit level that
   published it. The stdio MCP server has no context: it finds the same data
   directory in ``KIROCREW_APP_DATA_DIR``, which the gateway sets on every stdio
   server an app's manifest declares (App Kit level 83, :func:`server_data_dir`).

2. **Gateway services with no App Kit seam yet.** The run spawns every
   repository command inside the gateway's OS sandbox and writes owner-only
   files the way the data home requires. None of that has a public seam, so each
   name is resolved from the running gateway here, by name, through
   :func:`_host_attr` (``importlib``). ``PORTING.md`` lists every one with its
   call sites and the generic seam that would replace it. Outbound redaction
   is the backend SDK's ``scrub_outbound`` (``backend/redaction.py``), and the
   operational log lines take its ``redact_log_line``. The agent turns take none
   of these names: they run on ``ctx.turns``, whose own
   gate judges each tool call.

   :func:`need` resolves a name when the importing module binds it, exactly
   where the built-in bound it with ``from kiro_crew.<module> import <name>``,
   so a test that patches the binding on the app's module still reaches it.
   When the gateway does not provide the name, :func:`need` returns a stand-in
   that REFUSES: calling it, reading an attribute off it, iterating it or
   entering it raises :class:`HostCapabilityMissing`, so the operation that
   needed it stops instead of running some other way (a missing sandbox never
   becomes an unsandboxed spawn, a missing redactor never becomes unredacted
   text). :func:`capability_issues` names every missing one, and
   ``register_routes`` reports them through ``ctx.health``.

   A helper the gateway's public backend SDK (:data:`SDK`) publishes is taken
   from that SDK alone, under its SDK name, from an SDK at
   :data:`REQUIRED_SDK_LEVEL` or later, and never as a private name in its
   place: :func:`need_sdk` binds it at import (with :func:`need`'s refusing
   stand-in when the gateway lacks it, this interpreter's own value for a
   platform constant, and a fresh :class:`HostCapabilityMissing` subclass for an
   exception class, so an ``except`` clause naming it still works),
   :func:`require_sdk` resolves it at call time and raises, and :func:`sdk`
   answers ``None``. :data:`SDK_NAMES` lists the SDK names the app takes.

Nothing else in this app names ``kiro_crew``, and this module has no ``import
kiro_crew`` statement and spells out one host name, :data:`SDK`: every other one
is built from it and goes through :func:`_host_attr`, so a missing one never
breaks the load. ``tests/test_no_host_imports.py`` pins that, and holds every
private name handed to this module to a list that only shrinks.
"""

from __future__ import annotations

import importlib
import logging
import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger("kirocrew.app.auto-improvement")

APP_NAME = "auto-improvement"

#: The App Kit level that publishes every backend SDK name, keyword and context seam this
#: app takes. Level 98 added ``git_hook_disable_args_unsandboxed`` and
#: ``nested_repo_driver_reason_unsandboxed``, the hook listing and the nested-repository
#: check for a git this process runs itself, which every host-side git call passes
#: (``spine/git_safety.py``). Every other name used here is older (``redact_log_line`` 96,
#: the gateway's own pass for an operational log line; ``hide_kiro_home`` on
#: ``run_sandboxed`` and ``run_sandboxed_async`` 94, which hides kiro-cli's own folders
#: whole, ``~/.kiro`` and the one ``KIRO_HOME`` names, with the four governance ceilings in
#: them still readable and never writable; the gate's test child and the admission checker
#: both pass it beside ``hide_data_home``; ``write_tier_home_paths`` and
#: ``harness_permission_leaves`` 89, the write-only tier the gate's test child and the
#: admission checker hide and the rows that mask leaves out; ``KIROCREW_APP_DATA_DIR`` 83,
#: the data directory the stdio MCP server takes; ``reap_group`` on
#: ``run_sandboxed_async`` 82; ``hide_data_home`` on ``run_sandboxed`` 71, the mask that
#: keeps a clone or worktree in the data directory open to the gate's own test run;
#: ``ctx.sealed_record`` and ``SealedRecordUnreadable`` 54; ``current_process_identity`` and
#: ``pid_identity_alive`` 27; ``ctx.data_home`` 26; the owner-only file, git-pack,
#: GitLab-host, sandbox-tier and ``isolated_python_argv`` names 21 and 22;
#: ``GitHookScanError`` 17; the rest of the SDK, ``run_sandboxed``, ``run_sandboxed_async``
#: and ``SandboxUnavailableError`` among it, 7; ``ctx.lifecycle`` 2; structural route
#: records and ``ctx.require_owner`` 1). Below this level every SDK name is the refusing
#: stand-in, so each operation that needs one refuses, and :func:`capability_issues` says so.
REQUIRED_SDK_LEVEL = 98

#: The level from which ``ctx.require_owner`` takes ``host_only``. The app runs below it.
HOST_ONLY_SDK_LEVEL = 115

#: The App Kit level of structural route records and ``ctx.require_owner``.
OWNER_GATE_LEVEL = 1

#: The gateway's public backend SDK package: the one host name this app spells out.
SDK = "kiro_crew.apps.backend_sdk"

#: The gateway's top-level package, the prefix of every private host name below.
_HOST_PACKAGE = SDK.partition(".")[0]


# ── host resolution ─────────────────────────────────────────────────────────


def _host_attr(module: str, name: str) -> Any | None:
    """``module.name`` from the running gateway, or ``None`` when it has none.

    The one seam tests replace to model an older or stripped-down gateway.
    """
    try:
        mod = importlib.import_module(module)
    except Exception:  # noqa: BLE001 - any import failure means "not provided"
        return None
    value = getattr(mod, name, None)
    if value is None and hasattr(mod, "__path__"):
        # ``from package import submodule``: a submodule is an attribute of its
        # package only once something imported it.
        value = _host_module(f"{module}.{name}")
    return value


def _host_module(module: str) -> Any | None:
    try:
        return importlib.import_module(module)
    except Exception:  # noqa: BLE001 - any import failure means "not provided"
        return None


def _qualify(module: str) -> str:
    return f"{_HOST_PACKAGE}.{module}" if module else _HOST_PACKAGE


class HostCapabilityMissing(ImportError):
    """The gateway does not provide a service this operation requires.

    An ``ImportError``, because it stands for the ``from kiro_crew.<module> import
    <name>`` that failed: a caller that guarded an import with ``except ImportError``
    (or ``except Exception``) keeps its fail-closed branch.
    """


_missing_lock = threading.Lock()
#: ``module.name`` of every host name a :func:`need` call could not resolve.
_missing: set[str] = set()


def _note_missing(qualified: str) -> None:
    with _missing_lock:
        first = qualified not in _missing
        _missing.add(qualified)
    if first:
        logger.warning("%s: the gateway does not provide %s", APP_NAME, qualified)


class Unavailable:
    """What :func:`need` binds for a host name the gateway does not provide.

    Every use refuses with :class:`HostCapabilityMissing`, and it is falsy, so a
    caller that feature-detects (``if name:``) reads it as absent.
    """

    __slots__ = ("_qualified",)

    def __init__(self, qualified: str) -> None:
        object.__setattr__(self, "_qualified", qualified)

    def _refuse(self, *_args: Any, **_kwargs: Any) -> Any:
        raise HostCapabilityMissing(
            f"the Kiro Crew gateway does not provide {self._qualified}, which "
            f"{APP_NAME} needs for this operation"
        )

    __call__ = _refuse
    __iter__ = _refuse
    __enter__ = _refuse
    __exit__ = _refuse
    __getitem__ = _refuse
    keys = _refuse

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return self._refuse()

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return f"<unavailable host name {self._qualified}>"


def need(module: str, name: str) -> Any:
    """The gateway's ``kiro_crew.<module>.<name>``, or a stand-in that refuses every use
    (:class:`Unavailable`)."""
    qualified = f"{_qualify(module)}.{name}"
    value = _host_attr(_qualify(module), name)
    if value is not None:
        return value
    _note_missing(qualified)
    return Unavailable(qualified)


def require(module: str, name: str) -> Any:
    """The gateway's ``kiro_crew.<module>.<name>``; raise when it has none.

    For a name resolved at CALL time (the built-in's function-local imports): the
    caller's own ``try``/``except`` around the import is its fail-closed branch, so
    a missing name raises :class:`HostCapabilityMissing` there, as the failed
    import did.
    """
    qualified = f"{_qualify(module)}.{name}"
    value = _host_attr(_qualify(module), name)
    if value is not None:
        return value
    _note_missing(qualified)
    raise HostCapabilityMissing(
        f"the Kiro Crew gateway does not provide {qualified}, which {APP_NAME} needs "
        "for this operation"
    )


def need_module(module: str) -> Any:
    """The gateway module ``kiro_crew.<module>``, or a refusing stand-in."""
    qualified = _qualify(module)
    value = _host_module(qualified)
    if value is not None:
        return value
    _note_missing(qualified)
    return Unavailable(qualified)


def require_module(module: str) -> Any:
    """The gateway module ``kiro_crew.<module>``; raise when it has none (call time)."""
    qualified = _qualify(module)
    value = _host_module(qualified)
    if value is not None:
        return value
    _note_missing(qualified)
    raise HostCapabilityMissing(
        f"the Kiro Crew gateway does not provide {qualified}, which {APP_NAME} needs "
        "for this operation"
    )


# ── the public backend SDK ──────────────────────────────────────────────────


def _int_level(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def sdk_seam_level() -> int:
    """The App Kit seam level the gateway's backend SDK reports (its ``SDK_LEVEL``).

    0 when the gateway has no backend SDK or its level cannot be read. A keyword added
    to an SDK name after the name itself is no attribute to look up, so the SDK's
    reference has it detected by this level: pass it only from the level that published
    it, since an older name raises ``TypeError`` for it.
    """
    module = _host_module(SDK)
    if module is None:
        return 0
    try:
        return _int_level(getattr(module, "SDK_LEVEL", 0))
    except Exception:  # noqa: BLE001 - a level that cannot be read is no level
        return 0


def sdk(name: str) -> Any | None:
    """The backend SDK's *name*, or ``None`` when the gateway does not provide it.

    ``None`` also for an SDK below :data:`REQUIRED_SDK_LEVEL`, so a name is never taken
    from a build whose other seams this app cannot use, and never a private name in its
    place. A name whose binding fails is not provided. Nothing is recorded as missing:
    a caller that needs the name uses :func:`need_sdk` or :func:`require_sdk`.
    """
    module = _host_module(SDK)
    if module is None:
        return None
    try:
        if _int_level(getattr(module, "SDK_LEVEL", 0)) < REQUIRED_SDK_LEVEL:
            return None
        return getattr(module, name, None)
    except Exception:  # noqa: BLE001 - a failed lazy binding means "not provided"
        return None


#: SDK names that are pure constants, with this interpreter's own value as the stand-in
#: when the gateway's SDK does not provide them: a platform fact, never a policy.
_SDK_LITERALS: dict[str, Any] = {"IS_WINDOWS": sys.platform == "win32"}

#: SDK exception classes the app names in an ``except`` clause. Without the SDK the
#: stand-in is a fresh :class:`HostCapabilityMissing` subclass, which nothing raises.
_SDK_EXCEPTIONS = frozenset(
    {
        "GitHookScanError",
        "OutputLimitExceeded",
        "SandboxUnavailableError",
        "SealedRecordUnreadable",
    }
)


def need_sdk(name: str) -> Any:
    """The backend SDK's *name*, bound at import, or :func:`need`'s refusing stand-in.

    What :func:`sdk` answers. When that is ``None`` the name is recorded as missing and
    the stand-in refuses every use (:class:`Unavailable`), except for the pure constants
    in :data:`_SDK_LITERALS` (this interpreter's own value) and the exception classes in
    :data:`_SDK_EXCEPTIONS` (a :class:`HostCapabilityMissing` subclass, so an ``except``
    clause naming it still works). Never a private name in its place.
    """
    value = sdk(name)
    if value is not None:
        return value
    qualified = f"{SDK}.{name}"
    _note_missing(qualified)
    if name in _SDK_LITERALS:
        return _SDK_LITERALS[name]
    if name in _SDK_EXCEPTIONS:
        return type(name, (HostCapabilityMissing,), {"__module__": __name__})
    return Unavailable(qualified)


def require_sdk(name: str) -> Any:
    """The backend SDK's *name*, resolved at call time; raise when the gateway has none.

    What :func:`sdk` answers, with no private fallback: below
    :data:`REQUIRED_SDK_LEVEL`, or without the name, it raises
    :class:`HostCapabilityMissing` and records the name as missing.
    """
    value = sdk(name)
    if value is not None:
        return value
    qualified = f"{SDK}.{name}"
    _note_missing(qualified)
    raise HostCapabilityMissing(
        f"the Kiro Crew gateway does not provide {qualified} (App Kit level "
        f"{REQUIRED_SDK_LEVEL} or later), which {APP_NAME} needs for this operation"
    )


#: The backend SDK names this app takes, through :func:`sdk`, :func:`need_sdk` or
#: :func:`require_sdk`. ``tests/test_no_host_imports.py`` holds it equal to the
#: names the code hands this module.
SDK_NAMES: tuple[str, ...] = (
    "GitHookScanError",
    "IS_WINDOWS",
    "OutputLimitExceeded",
    "SandboxUnavailableError",
    "SealedRecordUnreadable",
    "atomic_write",
    "configured_sandbox_mode",
    "current_process_identity",
    "effective_sandbox_mode",
    "ensure_owner_only_dir",
    "file_lock",
    "first_linked_ancestor",
    "git_hook_disable_args_unsandboxed",
    "gitlab_ambient_token_allowed",
    "gitlab_hosts",
    "harness_permission_leaves",
    "is_link_or_junction",
    "isolated_python_argv",
    "nested_repo_driver_reason_unsandboxed",
    "open_lock_file",
    "owner_only_opener_for",
    "pid_identity_alive",
    "read_json_or",
    "reap_stale_tmp_packs",
    "redact_log_line",
    "rename_with_retry",
    "replace_with_retry",
    "rmtree_force",
    "run_sandboxed",
    "run_sandboxed_async",
    "scrub_outbound",
    "write_tier_home_paths",
)


def missing_names() -> list[str]:
    """Every host name a :func:`need` call could not resolve, sorted."""
    with _missing_lock:
        return sorted(_missing)


# ── route records ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Route:
    """One ``hooks.routes`` record, accepted structurally by the gateway.

    A level-1 ``RouteRegistry`` takes any record with a str ``method``, a str
    ``path`` (relative to ``/api/apps/auto-improvement``) and a callable
    ``handler(request, ctx)``.
    """

    method: str
    path: str
    handler: Callable[[Any, Any], Awaitable[Any]]


def sdk_level(ctx: Any) -> int:
    """The seam level the gateway reports; 0 for a gateway that predates the field."""
    return _int_level(getattr(ctx, "sdk_level", 0))


# ── the bound app context ───────────────────────────────────────────────────

_ctx: Any | None = None
_ctx_lock = threading.Lock()


def bind(ctx: Any) -> None:
    """Remember the context the gateway handed to a hook.

    Run work reaches the context from places no request passes through (the
    supervisor's worker thread, the PR watchers), so it is held here. A later
    context replaces an earlier one: an update or a re-enable hands a fresh one.
    """
    global _ctx
    with _ctx_lock:
        _ctx = ctx


def unbind(ctx: Any | None = None) -> None:
    """Forget the bound context (only *ctx*, when given)."""
    global _ctx
    with _ctx_lock:
        if ctx is None or _ctx is ctx:
            _ctx = None


def bound() -> Any | None:
    with _ctx_lock:
        return _ctx


def bound_data_dir() -> Path | None:
    """``ctx.data_dir`` of the bound context, when there is one."""
    ctx = bound()
    raw = getattr(ctx, "data_dir", None) if ctx is not None else None
    return Path(raw) if raw else None


#: The variable the gateway sets, on every stdio MCP server an app's manifest declares, to
#: the data directory ``ctx.data_dir`` names in that app's backend (App Kit level 83).
DATA_DIR_ENV = "KIROCREW_APP_DATA_DIR"


def server_data_dir() -> Path | None:
    """The data directory the gateway named for this process in :data:`DATA_DIR_ENV`.

    ``None`` when the variable is unset, empty or not an absolute path: the gateway
    always names an absolute folder, and a relative one would land wherever this
    process happens to run. Creates nothing.
    """
    raw = os.environ.get(DATA_DIR_ENV, "")
    return Path(raw) if raw and os.path.isabs(raw) else None


def seam(name: str, *, level: int = REQUIRED_SDK_LEVEL, ctx: Any | None = None) -> Any | None:
    """``ctx.<name>``, read with ``getattr``, or ``None`` below App Kit *level*.

    *ctx* is the bound context unless one is passed. ``None`` too with no context,
    when the context lacks the attribute, or when reading it raises: a seam that
    cannot be read is a seam not provided, and the caller refuses.
    """
    target = ctx if ctx is not None else bound()
    if target is None or sdk_level(target) < level:
        return None
    try:
        return getattr(target, name, None)
    except Exception:  # noqa: BLE001 - a property that raises is a seam not provided
        return None


# ── public seams ────────────────────────────────────────────────────────────


def owner_denied_response() -> Any:
    from aiohttp import web

    return web.json_response(
        {"error": "owner authorization required", "code": "owner_only"}, status=403
    )


async def require_owner(
    ctx: Any, request: Any, operation: str, *, host_only: bool = False
) -> Any | None:
    """``None`` when the caller is the dashboard owner, else the refusal to return.

    *operation* is bare (``"run_start"``): the host prefixes the app's own name
    when it audits a denial. A gateway without the seam refuses everyone.

    *host_only* asks for the machine's owner alone. A gateway below
    :data:`HOST_ONLY_SDK_LEVEL` does not know the argument and gets the plain call. That is
    on purpose: a refusal there would take the setting from its owner too.
    """
    gate = getattr(ctx, "require_owner", None)
    if not callable(gate):
        return owner_denied_response()
    if host_only and sdk_level(ctx) >= HOST_ONLY_SDK_LEVEL:
        return await gate(request, operation, host_only=True)
    return await gate(request, operation)


def lifecycle(ctx: Any) -> Any | None:
    """``ctx.lifecycle`` (App Kit level 2), or ``None`` on an older host.

    A hand-built context carries ``lifecycle=None`` as well, so presence is read
    off the object, never inferred from ``ctx.sdk_level`` alone.
    """
    seam = getattr(ctx, "lifecycle", None) if ctx is not None else None
    return seam if callable(getattr(seam, "admit", None)) else None


def audit(ctx: Any) -> Any | None:
    """``ctx.audit``, the security event log writer, or ``None`` when it cannot record.

    The gateway attributes every row written through it to this app (caller
    ``app:auto-improvement``, source ``app``, operation ``auto-improvement.<op>``):
    no row written this way names another caller. That holds for this writer only;
    the agent runner and the stdio MCP server still write through the private
    ``sel.sel``. ``record`` never raises and queues the row rather than writing it,
    but the first write of a process builds the log, so call it off the event loop.
    """
    writer = getattr(ctx, "audit", None) if ctx is not None else None
    return writer if callable(getattr(writer, "record", None)) else None


def report_health(ctx: Any, issues: list[str]) -> None:
    """Mark the app degraded with *issues*; a context without health is skipped."""
    health = getattr(ctx, "health", None)
    mark = getattr(health, "mark_degraded", None)
    if not callable(mark):
        return
    for issue in issues:
        try:
            mark(issue)
        except Exception:  # noqa: BLE001 - reporting must never break registration
            logger.debug("%s: health report failed", APP_NAME, exc_info=True)


def capability_issues(ctx: Any) -> list[str]:
    """Why this gateway cannot run every part of the app, one sentence each."""
    issues: list[str] = []
    level = sdk_level(ctx)
    if level < OWNER_GATE_LEVEL:
        issues.append(
            f"App Kit level {level} is below {OWNER_GATE_LEVEL}: routes may not register "
            "and every owner-only action is refused"
        )
    elif not callable(getattr(ctx, "require_owner", None)):
        issues.append("no ctx.require_owner: every owner-only action is refused")
    if audit(ctx) is None:
        issues.append(
            "no ctx.audit: an allowed owner-only action is not recorded in the security "
            "event log"
        )
    if level < REQUIRED_SDK_LEVEL:
        issues.append(
            f"App Kit level {level} is below {REQUIRED_SDK_LEVEL}: the backend SDK names "
            "this app takes are not provided, and the operations that need them refuse"
        )
    if lifecycle(ctx) is None:
        issues.append("no ctx.lifecycle: every run start is refused")
    if level >= REQUIRED_SDK_LEVEL and not callable(
        getattr(seam("turns", ctx=ctx), "pool", None)
    ):
        issues.append(
            "no ctx.turns: the run and the PR watchers run no agent turn (permissions."
            "agentTurns and permissions.unattended must be declared and approved)"
        )
    for name in missing_names():
        issues.append(f"the gateway does not provide {name}; the operations that need it refuse")
    return issues
