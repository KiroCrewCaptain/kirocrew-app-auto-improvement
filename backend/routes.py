"""HTTP surface for the auto-improvement app, served through the gateway's route registry.

The ported app ran its own aiohttp process on a gateway-assigned port and
authenticated every request with a proxy HMAC header. Here the gateway's
``RouteRegistry`` mounts these handlers under ``/api/apps/auto-improvement/``,
so requests are same-origin and already authenticated by the gateway's
middleware. :func:`register_routes` returns the route records; the registry
calls each ``handler(request, ctx)`` and takes the app's routes down when the
app is disabled, so no handler checks the enabled flag itself.
"""

from __future__ import annotations

from . import _host

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import web


from ..profiles import build_pr_recipe, target_provider
from ..spine.push_policy import normalize_branch
from . import (
    clone_setup,
)
from . import commit as commit_mod
from . import (
    consents,
    deps,
    ledger_admin,
    permission_wait,
    pr_checks,
    pr_watchers,
    profile_normalize,
    progress,
    runner,
    sse,
    store,
)
from .redaction import redact

redact_log_line = _host.need_sdk("redact_log_line")

logger = logging.getLogger(__name__)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

#: Caps on the text a single finding-detail response may carry. A diff is
#: attacker-influenced in size (an agent can write a large file), and this
#: response is rendered in the browser — so it is bounded here rather than
#: trusting the producer. Truncation is reported, never silent.
_MAX_DIFF_CHARS = 200_000
_MAX_BODY_CHARS = 40_000

#: Config keys a client may set. An allowlist, not a merge: the original learned
#: this the hard way — ``clone``/``target_url`` must not be settable through the
#: generic config PUT, because they decide which repository the agent is turned
#: loose on. Those move only through the dedicated setup endpoint.
_CONFIG_WRITABLE = frozenset(
    {
        "branch",
        "profile",
        "scopeDiffBase",
        "directCommit",
        "measureReps",
        "calibrationReps",
        "bandCapMs",
        "forceBugSeeds",
        "autoDraftPr",
        # Opt-in: mark a fully-green DRAFT pull request ready-for-review. Safe to
        # expose because it can only ever flip a draft to ready — it never merges,
        # never enables auto-merge, and the gate (pr_watchers.auto_publish_gate) is
        # fail-closed and not configurable. Default OFF.
        "autoPublish",
        # Opt-in: let a polled GET /watchers PROMOTE watchers for filed pull requests whose
        # checks went red later. Default OFF, and deliberately so — a watcher's prompt is
        # built from pull-request comment text an outsider can write, it runs with an
        # auto-approved shell, and the strict sandbox hides credential stores but does NOT
        # isolate the network. Auto-starting that from a READ meant the operator never had a
        # consent moment. With this off, reading the list is read-only.
        "watcherAutoStart",
        # Opt-in: acknowledge the watcher's residual NETWORK-EGRESS risk before any watcher
        # agent is allowed to run. Default OFF, fail-closed. The watcher agent is UNATTENDED,
        # its prompt embeds outsider-writable PR-comment text, and it needs `gh` (host auth +
        # network) to read PR state — so it CANNOT be run under a strict credential+network
        # sandbox without deleting the feature (D-84). The provider-runner path confirms the
        # sandbox hides credential DIRECTORIES but does NOT isolate the network (D-105), so an
        # injected instruction could read an exposed credential and send it out. Rather than
        # weaken the sandbox or silently accept that, `_make_runner` REFUSES to build a runner
        # unless this flag is set — the operator states, once and explicitly, that they point
        # watchers only at repositories whose PR comments they would be willing to execute.
        # Same opt-in shape as `watcherAutoStart`.
        "watcherAcceptEgressRisk",
        # Explicit consent for unattended repository execution when the gateway's
        # effective sandbox is below strict and credential stores remain visible.
        # Default OFF. The runner checks this before it builds the agent turns.
        "acceptUnsandboxedAgentRisk",
        # Run budget. Safe to expose: these only ever SHRINK or grow how much work
        # one run does; none of them can retarget the repository or relax a gate.
        # A slow suite makes the defaults expensive, so an operator needs to be
        # able to bound a run without editing config.json by hand.
        "maxCycles",
        "quiesceAfter",
        "maxHours",
        "maxCostUsd",
        "proposerWide",
        "proposerDeep",
        "reproduceReps",
        "canaryAdvisory",
        # Confine edits to specific globs (blast-radius control). Safe to expose:
        # it can only NARROW what the agent may touch, never widen past the
        # off-limits fence, and never retarget the repository.
        "editAllowlist",
    }
)


async def _require_owner(
    request: web.Request, operation: str, *, resources: str = "owner_route"
) -> web.StreamResponse | None:
    """``None`` when the caller is the dashboard owner, else the refusal to return.

    The level-1 owner gate on the bound context (``ctx.require_owner``), which
    audits a denial as ``auto-improvement.<operation>``. A gateway without it
    refuses every caller, the owner included. An allowed call is recorded, off the
    event loop, through the audit writer of the same context the gate asked
    (:func:`_record_allowed`), before the handler's body runs.
    """
    ctx = _host.bound()
    denied = await _host.require_owner(ctx, request, operation)
    if denied is None:
        caller = str(request.get("app") or request.get("user") or "unknown")
        try:
            await asyncio.to_thread(_record_allowed, ctx, caller, operation, resources)
        except Exception:  # pragma: no cover - audit must never change the outcome
            logger.debug("audit dispatch for %s failed", operation, exc_info=True)
    return denied


def _record_allowed(ctx: Any, caller: str, operation: str, resources: str) -> None:
    """Write the ``allowed`` row for *operation* through ``ctx.audit``; never raises.

    The gateway writes the row as this app and prefixes *operation*, the bare verb
    the owner gate was asked about, with the app's name
    (``auto-improvement.<operation>``, the spelling of the gate's own denial rows),
    so the requesting principal travels in *resources*. ``record`` queues the row, but
    the first write of a process builds the log, so the gate runs this off the event
    loop.
    """
    writer = _host.audit(ctx)
    if writer is None:
        logger.debug("no ctx.audit; the allowed %s was not recorded", operation)
        return
    try:
        writer.record(operation, "allowed", resources=f"{resources} principal={caller}")
    except Exception:  # pragma: no cover - audit must never change the outcome
        logger.debug("audit record for %s failed", operation, exc_info=True)


#: Supervisor states in which the loop owns the clone and the workspace key.
_ACTIVE_RUN_STATUSES = frozenset(
    {runner.STATUS_RUNNING, runner.STATUS_CALIBRATING, runner.STATUS_STOPPING}
)


#: Sentinel returned by the setup path's in-lock recheck, so the caller can map it to a 409
#: `run_in_progress` rather than the 400 `invalid_repo_url` every other error string means.
_RUN_STARTED_WHILE_WAITING = "__run_started_while_waiting__"


def _run_is_active() -> bool:
    """Whether a run/calibration is in flight. SYNCHRONOUS, for use inside a locked section.

    The async :func:`_refuse_while_running` cannot be awaited from inside a worker thread that
    holds ``clone_lock``, and that is exactly where the check is needed: a pre-lock check and a
    post-lock mutation are not atomic with each other, so a request that passes the check and
    then blocks on the lock can have a run start while it waits. Mutual exclusion decides who
    goes first; it does not re-validate the precondition after waiting. Raised by the GPT
    review.
    """
    status = runner.get_supervisor().status().get("status")
    return status in _ACTIVE_RUN_STATUSES


async def _refuse_while_running(what: str) -> web.Response | None:
    """A 409 while a run is live, or ``None`` when it is safe to proceed.

    ONE implementation for every handler that must not act mid-run. This existed inline in
    two places and was then needed in two more; a fourth hand-rolled copy is how the set of
    guarded statuses drifts. ``what`` completes the sentence "a run is <status> — <what>".
    """
    current = await asyncio.to_thread(lambda: runner.get_supervisor().status())
    status = current.get("status")
    if status not in _ACTIVE_RUN_STATUSES:
        return None
    return web.json_response(
        {"code": "run_in_progress", "error": f"a run is {status} — {what} Stop the run first."},
        status=409,
    )


def _validated_fp(request: web.Request) -> tuple[str, web.Response | None]:
    """The finding fingerprint from the URL, VALIDATED at the boundary, or a 400.

    Every ``{fp}`` handler interpolates the value into a filesystem path
    (``pr_queue/<fp>.diff``, per-repo ledger subtrees, watcher clone dirs), so an
    unvalidated ``fp`` is a path-traversal vector — ``../../etc`` or an absolute path
    would escape the data dir. ``ledger_admin.validate_fingerprint`` is the shared
    allowlist authority (``^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`` — no ``.``, ``/`` or
    ``..``), and it REJECTS rather than sanitizes so a mangled fingerprint cannot
    silently point at another finding's files.

    Applied at the HTTP boundary, not left to each downstream sink: some sinks validate
    (``ledger_admin.forget``/``purge``) and some do not (``commit_finding`` via
    ``pr_queue_dir``, the watcher clone path), and "close to the point of origin" is the
    allowlist-at-the-edge discipline. Fail-closed: a bad value never reaches a path.

    Returns ``(fp, None)`` on success or ``("", response)`` with a 400 to return as-is.
    Raised by the GPT review of this branch.
    """
    raw = (request.match_info.get("fp") or "").strip()
    if not raw:
        return "", web.json_response(
            {"code": "fingerprint_required", "error": "fingerprint is required"}, status=400
        )
    try:
        return ledger_admin.validate_fingerprint(raw), None
    except ValueError:
        # Terse and input-free: the message reaches an HTTP client.
        return "", web.json_response(
            {"code": "invalid_fingerprint", "error": "fingerprint is not a valid identifier"},
            status=400,
        )


def _redact_for_display(text: str) -> str:
    """Redact credentials/exfil URLs from agent-authored text before serving it.

    A candidate diff is written by the model into a scratch file and then read back
    here and rendered in the operator's browser, which makes this an egress boundary
    even though the file itself never leaves the host. CodeQL flagged the write side
    (`py/clear-text-storage-sensitive-data`); this is the read side, which is where a
    redaction pass can actually be applied without corrupting the diff the gate must
    still be able to apply.

    FAIL-CLOSED, unlike the watcher log's fail-open ``_redact``: there the risk is
    silencing the operator's only view of a live watcher, so raw text is the safer
    default. Here the text is already on disk and re-readable, so if the redactor
    cannot run, serving nothing beats serving something unscanned.
    """
    try:
        return redact(text)
    except Exception:  # noqa: BLE001 - fail closed: never serve unscanned agent text
        logger.warning("diff redaction failed; withholding the diff", exc_info=True)
        return "[diff withheld: redaction unavailable]"


def _redact_tree(value: Any) -> Any:
    """Redact every string inside a nested structure, leaving non-strings untouched.

    The gate detail is a dict of flags plus free text (a failing test's assertion output),
    so redacting only the top level would miss the field that carries the text — the same
    mistake the activity feed made before ``runner._redact_activity`` went recursive.
    Booleans and numbers must survive as themselves: the UI renders gate flags as
    tri-state icons, and a stringified ``True`` would break that.
    """
    if isinstance(value, str):
        return _redact_for_display(value)
    if isinstance(value, dict):
        return {k: _redact_tree(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_tree(v) for v in value]
    return value


def _config_unreadable(exc: store.RecordUnreadable) -> web.Response:
    return web.json_response(
        {"code": "config_unreadable", "ok": False, "error": f"{exc}; nothing was written."},
        status=500,
    )


async def _json_body(request: web.Request) -> dict[str, Any]:
    """Parse a JSON object body, tolerating an empty one.

    Diverges DELIBERATELY from the dashboard contract
    (``dashboard/handlers/_shared.read_bounded_json``, which answers 400 for a
    non-object): every call site here treats the result as a config *patch* and
    only ever reads known keys off it (``set(patch)``, ``patch.items()``,
    ``body.get(...)``), so an empty object is a legitimate no-op request. A
    malformed OR non-object body therefore collapses to ``{}`` (an empty patch)
    on purpose rather than a 400 — there is no field whose absence widens an
    operation here, unlike ``session_storage._json_body``.

    The catch is narrowed to the client-input failure set
    (``LookupError`` from an unknown ``charset=`` codec, ``RecursionError`` from a
    deeply nested body, ``ValueError``/``UnicodeDecodeError`` from undecodable or
    non-JSON bytes) so a mid-read transport error (a client disconnect) still
    propagates rather than being mislabelled a client mistake.
    """
    try:
        body = await request.json()
    except (LookupError, RecursionError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


# ── config ───────────────────────────────────────────────────────────────────


def _config_as_used() -> dict[str, Any]:
    """The stored config, with a clone outside the scratch root reported as none.

    The page shows a repository as connected while ``clone`` is set, so a clone an earlier
    version kept elsewhere, which no run uses, would read as connected and push-disabled.
    """
    config = store.read_json(store.config_path(), {}) or {}
    if config.get("clone"):
        config["clone"] = store.recorded_clone(config)
    return consents.overlay(config)


async def _handle_get_config(_request: web.Request) -> web.StreamResponse:
    return web.json_response(await asyncio.to_thread(_config_as_used))


def _changed_consents(patch: dict[str, Any]) -> dict[str, bool]:
    """The risk consents *patch* would turn on or off. Each is on only as the JSON ``true``."""
    stored = consents.load()
    return {
        key: patch[key] is True
        for key in consents.KEYS
        if key in patch and (patch[key] is True) != stored.get(key, False)
    }


async def _handle_put_config(request: web.Request) -> web.StreamResponse:
    owner_denied = await _require_owner(request, "put_config")
    if owner_denied is not None:
        return owner_denied
    patch = await _json_body(request)
    rejected = sorted(set(patch) - _CONFIG_WRITABLE)

    # Refuse while a run is live: `branch` is WRITABLE and `store.workspace_key()` reads config
    # FRESH, keying on `target_url` + `branch` — so a mid-run edit moves the whole artifact set
    # (ruler, results, PR queue, profiles) to a different key while the loop is still writing to
    # it. Measured: flipping `branch` from `origin/main` to `origin/feature` moved the key from
    # `..._repoa__main` to `..._repoa__feature`. The calibrate path was already pinned to its
    # LAUNCHED config for this reason; this is the write side of the same hazard.
    if busy := await _refuse_while_running("changing config would move the run's workspace."):
        return busy

    changed = await asyncio.to_thread(_changed_consents, patch)
    if changed:
        # A standing consent to a security risk is the machine owner's alone. The gate above
        # recorded the allowed row, so this asks the host directly.
        owner_denied = await _host.require_owner(
            _host.bound(), request, "put_config", host_only=True
        )
        if owner_denied is not None:
            return owner_denied
    # A consent sent unchanged is not written: the wait for the lock below can be long, and
    # the owner may change it meanwhile.
    writable = _CONFIG_WRITABLE.difference(consents.KEYS)

    # Under the clone lock with an in-lock RE-CHECK, exactly like `_handle_setup_clone`. The
    # guard above only proves no run was live when the request arrived; a run that starts while
    # this write is in flight would have its workspace moved underneath it, because
    # `store.workspace_key()` reads config FRESH on every path lookup — so the ruler, results,
    # ledger and PR queue can end up in DIFFERENT workspaces within one run. Fourth handler to
    # need this pattern, so it reuses the same helper rather than hand-rolling a copy.
    def _apply() -> dict[str, Any] | None:
        with commit_mod.clone_lock():
            if _run_is_active():
                return None
            consents.settle()
            with store.config_lock():
                current = store.read_json_for_update(store.config_path(), {})
                current.update({k: v for k, v in patch.items() if k in writable})
                if changed:
                    consents.write(changed)
                store.write_json_atomic(store.config_path(), current)
            return consents.overlay(current)

    try:
        config = await asyncio.to_thread(_apply)
    except store.RecordUnreadable as exc:
        return _config_unreadable(exc)
    if config is None:
        return web.json_response(
            {
                "code": "run_in_progress",
                "error": "a run started while this config change was waiting — "
                "changing config would move the run's workspace. Stop the run first.",
            },
            status=409,
        )
    return web.json_response({"config": config, "rejected": rejected})


# ── repository setup (choose the repo a run works on) ────────────────────────


async def _handle_setup_clone(request: web.Request) -> web.StreamResponse:
    """Validate a GitHub URL, clone it push-disabled, and record its repository as the target.

    This is the ONLY path that may set ``clone``/``target_url`` in config —
    ``PUT /settings`` deliberately cannot, because these decide which repository
    the agent is turned loose on. The clone itself is a blocking git subprocess,
    so it runs off the event loop.
    """
    owner_denied = await _require_owner(request, "setup_clone")
    if owner_denied is not None:
        return owner_denied
    body = await _json_body(request)
    url = str(body.get("url") or "").strip()
    if not url:
        return web.json_response({"code": "url_required", "error": "url is required"}, status=400)

    # Refuse while a run is live — the stronger form of the `PUT /settings` hazard above. This
    # handler sets `clone` AND `target_url`, so it repoints the tree the loop is mid-edit on and
    # moves the workspace key at the same time.
    if busy := await _refuse_while_running("retargeting the repository now would strand it."):
        return busy

    try:
        scratch_root = await asyncio.to_thread(store.scratch_path)
    except store.ScratchRootRefused as exc:
        return web.json_response(
            {"code": "scratch_refused", "ok": False, "error": str(exc)}, status=400
        )

    def _clone() -> tuple[dict, str]:
        # The one-time retirement of an earlier version's clones covers the clone the stored
        # configuration names too, and only when it lies inside the scratch root: one an
        # earlier version kept elsewhere is never retired, read or removed.
        current = store.read_json(store.config_path(), {}) or {}
        configured = store.recorded_clone(current, scratch_root)
        return clone_setup.setup_safe_clone(
            url, scratch_root, configured=Path(configured) if configured else None
        )

    # `result` is a PARAMETER, not a closure read. clone+persist live inside
    # `_clone_and_persist` so they hold the lock, and that inner function binds its own local
    # `result` — read as a free variable of this handler, the outer cell stays empty and every
    # successful setup raises `NameError` (a 500, with the clone on disk and config.json never
    # written, so the app cannot be set up at all). Passing it explicitly makes the dependency
    # visible instead of scope-dependent.
    def _persist(result: dict) -> dict[str, Any]:
        current = store.read_json_for_rewrite(store.config_path(), {})
        target_url = result["target_url"]
        # Compare the repository, not the URL text: an older config holds the URL as
        # pasted (a `.git` or `/tree/main` tail), which is still the same repository.
        # GitHub owner and repo names are case-insensitive.
        previous = str(current.get("target_display") or "")
        if previous:
            retargeted = previous.lower() != str(result["display"]).lower()
        else:
            retargeted = str(current.get("target_url") or "") != target_url
        current["clone"] = result["clone"]
        current["target_url"] = target_url
        # The real remote lives HERE, not in the clone's git config: the clone has both
        # urls neutralized so agent-run Bash inside it cannot discover a push target.
        # Only the trusted publishers read this key. NOT in `_CONFIG_WRITABLE` — like
        # `clone`/`target_url` it decides where a push can land, so it moves only through
        # this setup path.
        current["origin_url"] = str(result.get("origin_url") or "")
        current["target_display"] = result["display"]
        if retargeted:
            # A branch belongs to the repo it came from. Carrying it across a retarget
            # leaves config naming a branch that does not exist in the NEW clone — the
            # picker then shows a value with no matching option, and a run would try to
            # check out a missing ref. Clearing it makes the UI fall back to "default"
            # and forces an explicit choice. Same for a diff scope, which is a ref pair.
            for stale in ("branch", "scopeDiffBase"):
                current.pop(stale, None)
        store.write_json_atomic(store.config_path(), current)
        return current

    # ONE locked section covering clone → persist, because the hazard is the window BETWEEN
    # them: the busy check above only asks whether a run is already live, so a Start click
    # arriving during the (slow: network + git) clone read the OLD config and launched
    # against the repository being replaced, while the dashboard — reading config after the
    # persist — showed the new one. The run's artifacts then hang off a different
    # `workspace_key` than the UI displays. Run startup takes the same lock across its own
    # config-read → driver build, which is what makes the pair mutually exclusive; a lock
    # held by one side alone serializes nothing.
    def _clone_and_persist() -> tuple[dict, str, dict[str, Any] | None]:
        with commit_mod.clone_lock():
            # Re-check INSIDE the lock: the pre-lock guard above only proves no run was live
            # when the request arrived, and this section may have waited on the lock for the
            # length of a driver build. A run that started meanwhile would otherwise be
            # retargeted underneath itself, stranding its artifacts in the old workspace.
            if _run_is_active():
                return {}, _RUN_STARTED_WHILE_WAITING, None
            result, err = _clone()
            if err or not result.get("push_disabled"):
                return result, err, None
            with store.config_lock():
                current = _persist(result)
            return result, "", consents.overlay(current)

    try:
        result, err, config = await asyncio.to_thread(_clone_and_persist)
    except store.RecordUnreadable as exc:
        return _config_unreadable(exc)
    if err == _RUN_STARTED_WHILE_WAITING:
        # Same shape as the pre-lock guard: a run conflict is 409 `run_in_progress`, not a
        # 400 about the URL — the operator's url was fine, the timing was not.
        return web.json_response(
            {
                "code": "run_in_progress",
                "ok": False,
                "error": "a run started while this setup was waiting — stop the run first.",
            },
            status=409,
        )
    if err:
        return web.json_response(
            {"code": "invalid_repo_url", "ok": False, "error": err}, status=400
        )
    if config is None:
        # Never record a clone we could not confirm is push-safe.
        return web.json_response(
            {
                "code": "push_not_disabled",
                "ok": False,
                "error": "clone push could not be disabled — refusing",
            },
            status=400,
        )
    return web.json_response({"ok": True, "clone": result, "config": config})


async def _handle_branches(request: web.Request) -> web.StreamResponse:
    """List the configured clone's branches for the base-branch picker."""
    config = await asyncio.to_thread(store.read_json, store.config_path(), {})
    clone = await asyncio.to_thread(store.recorded_clone, config)
    if not clone:
        return web.json_response(
            {"code": "no_repo_configured", "error": "no repository configured yet"}, status=409
        )

    def _list() -> tuple[list[str], str]:

        return clone_setup.list_clone_branches(Path(clone), config=config)

    branches, err = await asyncio.to_thread(_list)
    if err:
        return web.json_response(
            {"code": "branch_list_failed", "error": err, "branches": []}, status=502
        )
    return web.json_response({"branches": branches})


# ── PR status (requirements 1 + 4) ───────────────────────────────────────────


async def _handle_pr_status(request: web.Request) -> web.StreamResponse:
    """Live status + CI checks + watcher verdict for one PR url.

    The fetch runs with the owner's forge credential, so only the dashboard owner
    may call it; an app token is refused like any other non-owner caller.
    """
    owner_denied = await _require_owner(request, "pr_status")
    if owner_denied is not None:
        return owner_denied
    url = (request.query.get("url") or "").strip()
    if not url:
        return web.json_response(
            {"code": "url_required", "error": "url query parameter is required"}, status=400
        )
    refresh = request.query.get("refresh") in {"1", "true", "yes"}
    status = await pr_checks.fetch_pr_status(url, refresh=refresh)
    if status.get("ok"):
        return web.json_response(status, status=200)
    return web.json_response(
        {
            "code": "pr_status_unavailable",
            "error": _redact_for_display(str(status.get("error") or "")),
        },
        status=502,
    )


# ── chat-session links (requirement 3) ───────────────────────────────────────


async def _handle_list_sessions(_request: web.Request) -> web.StreamResponse:
    # Redacted for the same reason as the watcher snapshots: `save_session` merges the
    # caller's patch, and the `title` the UI stores is built from a finding's `target` —
    # model-derived text. Not flagged by review; found by checking the sibling responses
    # after the watcher ones, since fixing only the reported sites is how the next one drifts.
    records = await asyncio.to_thread(store.list_sessions)
    return web.json_response(_redact_tree({"sessions": records}))


async def _handle_get_session(request: web.Request) -> web.StreamResponse:
    key = request.match_info.get("key", "")
    try:
        record = await asyncio.to_thread(store.load_session, key)
    except ValueError as exc:
        return web.json_response({"code": "invalid_config", "error": str(exc)}, status=400)
    return web.json_response(_redact_tree({"session": record}))


async def _handle_save_session(request: web.Request) -> web.StreamResponse:
    """Link (or update) the chat session for one subject.

    The frontend calls this after creating a slot so a repeat click RESUMES the
    same conversation instead of starting a duplicate one.
    """
    owner_denied = await _require_owner(request, "session_save")
    if owner_denied is not None:
        return owner_denied
    key = request.match_info.get("key", "")
    patch = await _json_body(request)
    allowed = {"slot_key", "folder_id", "status", "subject", "title", "url"}
    payload = {k: v for k, v in patch.items() if k in allowed}
    try:
        record = await asyncio.to_thread(store.save_session, key, payload)
    except ValueError as exc:
        return web.json_response({"code": "invalid_request", "error": str(exc)}, status=400)
    except store.RecordUnreadable as exc:
        return web.json_response(
            {"code": "session_unreadable", "error": f"{exc}; nothing was written."}, status=500
        )
    return web.json_response(_redact_tree({"session": record}))


async def _handle_delete_session(request: web.Request) -> web.StreamResponse:
    owner_denied = await _require_owner(request, "session_delete")
    if owner_denied is not None:
        return owner_denied
    key = request.match_info.get("key", "")
    try:
        removed = await asyncio.to_thread(store.delete_session, key)
    except ValueError as exc:
        return web.json_response({"code": "invalid_request", "error": str(exc)}, status=400)
    return web.json_response({"removed": removed})


# ── run artifacts ────────────────────────────────────────────────────────────


async def _handle_ruler(_request: web.Request) -> web.StreamResponse:
    ruler = await asyncio.to_thread(
        store.read_json, store.ruler_dir() / "ruler.json", {"status": "uncalibrated"}
    )
    return web.json_response(ruler or {"status": "uncalibrated"})


async def _handle_findings(_request: web.Request) -> web.StreamResponse:
    """One row per finding, newest first — the findings list's data source.

    The ledger is append-only, so a finding accretes a row per status change
    (``seen`` -> ``failed_gate`` -> ``duplicate``). The list wants ONE entry per
    finding — its current state — not the whole history: emitting every row gave
    duplicate fingerprints, and a UI keyed on the fingerprint then toggled the
    wrong row's detail panel when two shared an id. The full history is still
    available per finding from ``/findings/{fp}``.
    """

    def _read() -> list[dict[str, Any]]:
        path = store.ledger_path()
        if not path.exists():
            return []
        rows: list[dict[str, Any]] = []
        # Read line-by-line: the ledger is append-only JSONL and one corrupt
        # tail line (a crash mid-write) must not hide every earlier finding.

        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        # Newest first, then keep only the first (latest) row per fingerprint so
        # each finding appears exactly once. A row without an ``fp`` cannot be
        # deduped, so it is kept as-is rather than silently dropped.
        seen: set[str] = set()
        collapsed: list[dict[str, Any]] = []
        for row in reversed(rows):
            fp = str(row.get("fp") or "")
            if fp and fp in seen:
                continue
            if fp:
                seen.add(fp)
            collapsed.append(row)
        return collapsed

    # Redact: a ledger row's `note` is agent-authored prose (a gate reason, a discard
    # explanation), so it is the same class of text the DETAIL endpoint already scans. Every
    # reader of run evidence is redacted, not only the one in front of you.
    rows = await asyncio.to_thread(_read)
    return web.json_response({"findings": _redact_tree(rows)})


async def _handle_finding_detail(request: web.Request) -> web.StreamResponse:
    """Everything the run recorded about ONE finding, joined by fingerprint.

    The list endpoint returns bare ledger rows (kind / target / status), which is
    not enough to judge a finding — the evidence lives in three other places:
    the per-candidate artifact (signature, hypothesis, reproducing test, gate
    results), the archive row (cycle, measured delta, noise band), and the draft
    PR queue (title, body, diff). This gathers all of it so the UI can show WHY
    a finding was kept or rejected instead of only offering to chat about it.

    The join is by fingerprint where possible and by target otherwise: the
    ledger keys on ``fp`` while candidate artifacts are named after the
    ``cand_id`` (which embeds the target), so there is no single shared id.
    """
    fp, _bad = _validated_fp(request)
    if _bad is not None:
        return _bad

    def _gather() -> dict[str, Any]:

        # ── the ledger row(s) for this fingerprint, oldest first ──
        history: list[dict[str, Any]] = []
        path = store.ledger_path()
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and str(row.get("fp") or "") == fp:
                    history.append(row)
        if not history:
            return {}

        latest = history[-1]
        target = str(latest.get("target") or "")

        detail: dict[str, Any] = {
            "fp": fp,
            "kind": latest.get("kind") or "",
            "target": target,
            "status": latest.get("status") or "",
            "note": latest.get("note") or "",
            "ts": latest.get("ts"),
            # The ledger's field is named ``cr``; expose it as ``pr``
            # so the UI speaks one vocabulary, and keep the raw key readable.
            "pr": latest.get("pr") or latest.get("cr") or "",
            "history": history,
        }

        # ── candidate artifacts: match on the target embedded in cand_id ──
        # ``src/search.py::negamax_root`` -> ``search_py_negamax_root``
        #
        # BASENAME, not the full path. ``proposer._short()`` builds a cand_id from the
        # file's BASENAME plus the symbol (``c6_wide_contracts_py_Proposal_2cbc5716``),
        # so slugging the whole target produced
        # ``kiro_crew_apps_builtins_auto_improvement_spine_contracts_py_proposal`` and the
        # substring test below could NEVER match for a nested file. Every deeply-nested
        # finding therefore rendered its diff with NO defect/hypothesis — the evidence was
        # on disk the whole time, just never joined (observed on the one committed finding).
        # The slug alone also matches a neighbour (``parse`` inside ``parse_url``, or a
        # second ``util.py``), so the join also checks the full target's digest. The
        # fingerprint keys on the basename, so one finding's rows can name two paths:
        # every target in its history is its own.
        targets = {str(row.get("target") or "") for row in history} - {""}
        cand_dir = store.results_dir() / "candidates"
        best: dict[str, Any] | None = None
        diff_text = ""
        if cand_dir.is_dir():
            for meta_path in sorted(cand_dir.glob("*.json")):
                if not any(progress.cand_matches_target(meta_path.stem, t) for t in targets):
                    continue
                data = store.read_json(meta_path)
                if not isinstance(data, dict):
                    continue
                # Prefer a kept candidate; otherwise keep the first match so a
                # rejected finding still shows its evidence.
                if best is None or data.get("status") == "kept":
                    best = data
                    sibling = meta_path.with_suffix(".diff")
                    if sibling.is_file():
                        try:
                            diff_text = _redact_for_display(sibling.read_text(encoding="utf-8"))
                        except OSError:
                            diff_text = ""
        if best:
            raw_proposal = best.get("proposal")
            proposal: dict[str, Any] = raw_proposal if isinstance(raw_proposal, dict) else {}
            raw_cand = proposal.get("candidate")
            cand: dict[str, Any] = raw_cand if isinstance(raw_cand, dict) else {}
            # EVERY agent-authored text field is redacted, not just the diff. These are
            # the model's own prose about the defect ("the fix uses KEY=…"), rendered in
            # the operator's browser by FindingDetail — the same egress boundary the diff
            # crosses, and the same class of text.
            detail["candidate"] = {
                "cand_id": proposal.get("cand_id") or "",
                "signature": _redact_for_display(str(cand.get("signature") or "")),
                "hypothesis": _redact_for_display(str(cand.get("hypothesis") or "")),
                "evidence": _redact_for_display(str(cand.get("evidence") or "")),
                "severity_note": _redact_for_display(str(cand.get("severity_note") or "")),
                "blast_radius": _redact_for_display(str(cand.get("blast_radius") or "")),
                "reproducing_test": cand.get("reproducing_test") or {},
            }
            # The gate detail carries pytest output — assertion text from the repo under
            # test, which is equally agent-adjacent and equally rendered.
            detail["gate"] = _redact_tree(best.get("bug_gate") or best.get("gate") or {})
            detail["measurement"] = best.get("measurement") or {}
            detail["candidateStatus"] = best.get("status") or ""
        if diff_text:
            detail["diff"] = diff_text[:_MAX_DIFF_CHARS]
            detail["diffTruncated"] = len(diff_text) > _MAX_DIFF_CHARS

        # ── the archive row (cycle, measured delta, noise band) ──
        archive = store.results_dir() / "candidates.jsonl"
        cand_id = (detail.get("candidate") or {}).get("cand_id") or ""
        if archive.is_file() and cand_id:
            for line in archive.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("cand_id") == cand_id:
                    detail["archive"] = row
                    break

        # ── the drafted PR body, when one was queued for this fingerprint ──
        body_path = store.pr_queue_dir() / f"{fp}.pr.md"
        if body_path.is_file():
            try:
                detail["prBody"] = _redact_for_display(body_path.read_text(encoding="utf-8"))[
                    :_MAX_BODY_CHARS
                ]
            except OSError:
                pass
        queued_diff = store.pr_queue_dir() / f"{fp}.diff"
        if queued_diff.is_file() and not detail.get("diff"):
            try:
                text = _redact_for_display(queued_diff.read_text(encoding="utf-8"))
                detail["diff"] = text[:_MAX_DIFF_CHARS]
                detail["diffTruncated"] = len(text) > _MAX_DIFF_CHARS
            except OSError:
                pass

        # ── run provenance ──
        meta = store.read_json(store.results_dir() / "run.meta.json")
        if isinstance(meta, dict):
            detail["run"] = meta
        return detail

    detail = await asyncio.to_thread(_gather)
    if not detail:
        return web.json_response(
            {"code": "finding_not_found", "error": f"no finding with fingerprint {fp}"}, status=404
        )
    # Redact the WHOLE tree, not just the fields enumerated in `_gather`. The per-field
    # calls above are defense-in-depth, but the endpoint also returns blocks assembled
    # elsewhere — the `run` provenance meta, the gate tree — and a field added later would
    # leak the moment someone forgets one more `_redact_for_display`. The list endpoint
    # already wraps its whole payload; this makes the two consistent.
    return web.json_response({"finding": _redact_tree(detail)})


async def _handle_draft_pr(request: web.Request) -> web.StreamResponse:
    """Draft (or re-draft) a pull request for a finding already in the queue.

    The loop drafts automatically after a candidate is verified and independently
    reproduced; this is the MANUAL affordance for the case where that drafting
    failed — no ``gh`` on PATH, no network, a push refused — and left the change
    sitting in ``pr_queue/`` with the evidence intact.

    Upstream's equivalent only ever returned ``{"status": "queued"}`` without
    drafting anything, so this is the behavior that endpoint always described.

    Draft-only, like every other path that opens a pull request here: the recipe
    passes ``--draft`` and never publishes, marks ready, merges, or enables
    auto-merge.
    """
    owner_denied = await _require_owner(request, "draft_pr")
    if owner_denied is not None:
        return owner_denied
    fp, _bad = _validated_fp(request)
    if _bad is not None:
        return _bad

    # Refuse while a run is live — the SAME gate `_handle_commit` uses, and for the same
    # reason. This route became clone-MUTATING when it started materializing its queued diff
    # (`checkout -B`, `apply --index`, and `reset --hard` on a failed apply) in
    # `config["clone"]`. That is the very tree the driver's worker thread is mid-cycle on:
    # `_stage_winner` / `_commit_winner_provisional` do checkout/apply/add -A/commit on that
    # branch, so interleaving discards the loop's staged-or-provisionally-committed winner and
    # then pushes whatever HEAD the interleaving left — reintroducing the metadata/content
    # mismatch the materialize step exists to prevent. Every other clone-mutating handler
    # (`/run`, `/calibrate`, `/findings/{fp}/commit`) already refuses; this one was the gap,
    # introduced by the materialize fix itself.
    if busy := await _refuse_while_running(
        "drafting now would race the loop's own checkout/apply/push on this branch."
    ):
        return busy

    def _draft() -> dict[str, Any]:
        queue = store.pr_queue_dir()
        body_path = queue / f"{fp}.pr.md"
        diff_path = queue / f"{fp}.diff"
        if not body_path.is_file() or not diff_path.is_file():
            return {"ok": False, "error": f"no queued change for fingerprint {fp}"}

        config = store.read_json(store.config_path(), {}) or {}
        clone = store.recorded_clone(config)
        if not clone:
            return {"ok": False, "error": "no repository configured"}
        try:
            isolated = clone_setup._repository_is_isolated(Path(clone))
        except clone_setup.IsolationProbeError as exc:
            # Sandbox failure, not an isolation verdict — name it as such.
            return {"ok": False, "error": str(exc)}
        if not isolated:
            return {"ok": False, "error": "repository isolation check failed — re-run setup"}
        base_ref = clone_setup.configured_base(config)

        body = body_path.read_text(encoding="utf-8")
        # The queued body leads with the summary as an H1; the recipe wants the
        # title separately, so recover it from that heading.
        first = body.lstrip().splitlines()[0] if body.strip() else ""
        summary = first.lstrip("# ").strip() or f"auto-improvement: {fp}"

        # MATERIALIZE the queued diff on its own base before drafting. The recipe's draft
        # step only writes the queue copy, and `_push_fix_branch` pushes the clone's `HEAD` — so
        # drafting an OLDER finding published whatever a LATER cycle left at HEAD. Measured
        # against a real bare repo: finding A's diff adds `FINDING_A`, and the branch pushed
        # for A contained `FINDING_B`. The loop path is safe because `_stage_winner` applies
        # the winner first; this manual path needs its own step.
        diff_text = commit_mod.read_queued_diff(diff_path)
        staged = commit_mod.materialize_queued_diff(
            clone=Path(clone),
            branch=normalize_branch(base_ref),
            config=config,
            diff_text=diff_text,
        )
        if not staged.get("ok"):
            return {
                "ok": False,
                "error": _redact_for_display(
                    str(staged.get("error") or "could not stage the diff")
                ),
            }

        # COMMIT what was staged. `git apply --index` does not move `HEAD`, and
        # `_push_fix_branch` pushes `HEAD:refs/heads/<branch>` — so staging alone published
        # the BASE and the queued fix was absent from the pull request. Measured on a real
        # bare repo: worktree `return 2`, pushed branch `return 1`.
        # Everything after the commit must ROLL BACK on failure. Committing left the change
        # on the configured branch, and `clone_setup.checkout_branch` prefers an existing
        # local branch — so a draft that fails (no `gh`, no network, a refused push) would
        # leave the next run starting from an unfiled commit and treating the queued change
        # as already-landed baseline. Measured on a real bare repo: local `work` sat 1 commit
        # ahead of a remote it had never been pushed to. `commit_finding` already resets at
        # each of its own failure points; this path had none.
        base = str(staged.get("base") or "")

        def _rollback() -> None:
            if base:
                commit_mod._git(Path(clone), "reset", "--hard", base)

        committed = commit_mod.commit_staged_for_draft(
            clone=Path(clone), body_path=body_path, fp=fp
        )
        if not committed.get("ok"):
            _rollback()
            return {
                "ok": False,
                "error": _redact_for_display(
                    str(committed.get("error") or "could not commit the staged diff")
                ),
            }

        # Provider-selected: a GitLab target drafts an MR via `glab`, a GitHub one a
        # PR via `gh`. The factory owns which user config key each recipe reads.
        provider = target_provider(config)
        recipe = build_pr_recipe(
            provider,
            # GitLab attribution comes from the authenticated glab token, so only the
            # GitHub recipe reads a user config key.
            user=str(config.get("githubUser") or "") if provider == "github" else "",
            clone_path=Path(clone),
            pr_queue_dir=queue,
            base_ref=base_ref,
            # From config, not the clone — see clone_setup._disable_push.
            fetch_url=clone_setup.resolve_origin_url(config) or None,
        )
        try:
            ref = recipe.draft(
                summary=summary,
                description=body,
                diff=diff_text,
                fingerprint=fp,
            )
        except Exception:
            # Even an unexpected raise must not strand the commit on the branch.
            _rollback()
            raise
        drafted = ref.startswith("http")
        # The reset runs on BOTH arms, so it lives in `finally` rather than being duplicated:
        # the ledger append is the only thing that differs, and it must not be able to SKIP the
        # reset by raising. D-79 deliberately ordered the row before the reset so a reset could
        # never run in the row's place — but that let a full disk strand the commit on the
        # branch, which is the very defect D-79 fixed, reached through a different door. The
        # pull request is already published either way, so the row is best-effort and loud.
        try:
            if drafted:
                # The reference lets the findings list and the progress chart link to the PR.
                # Best-effort: `draft()` has already published, and raising here would lose the
                # response AND the reset while the PR still exists on GitHub.
                try:
                    ledger_admin_record(fp, ref)
                except Exception:  # noqa: BLE001 — never unpublish a real PR by raising
                    logger.exception(
                        "%s: drafted %s but could not record the ledger row — the findings "
                        "list will not link to it",
                        store.APP_NAME,
                        ref,
                    )
        finally:
            # Unconditional. A successful draft otherwise leaves its commit checked out:
            # `draft()` publishes with `git push HEAD:refs/heads/<generated>`, which never moves
            # the LOCAL branch. Measured on a real bare repo — drafting finding-1 then
            # finding-2 put BOTH commits on finding-2's pushed branch. A later RUN is the path
            # that cannot recover, because `clone_setup.checkout_branch` returns early with
            # "already on <branch>" without resetting, so the run adopts the leftover commit as
            # its measurement baseline. A degraded "queued" draft published nothing, so its
            # commit must not stay behind either; the durable queue copy a retry works from is
            # untouched. Unlike the perf loop's deliberate non-reset (D-71), a manual draft is
            # one discrete publish action with no cumulative-measurement story.
            _rollback()
        return {
            "ok": drafted,
            "fp": fp,
            "pr": ref,
            "detail": (
                "draft pull request opened"
                if drafted
                else "still queued locally — see the returned reference"
            ),
        }

    # Hold the clone lock across the WHOLE sequence — materialize, commit, draft, rollback —
    # not around each step. The race is BETWEEN the steps: another operator-triggered mutation
    # doing `checkout -B` between our apply and our commit is what merges two findings into a
    # single commit (measured on a real bare repo). The run-status gate above only stops this
    # racing the loop, not a second click.
    # RE-CHECK the run status INSIDE the lock, not just via the pre-lock `_refuse_while_running`
    # above. The two are not atomic: a request that passed the arrival check can then block on
    # `clone_lock` for the length of a driver build, and a run that starts in that window is now
    # mid-cycle on this very clone when `_draft` runs its checkout/apply/reset — the exact
    # mutation-races-the-loop bug the pre-lock guard is meant to stop, reached by waiting. This
    # is the same D-95/D-96 fix `PUT /settings` and `POST /setup-clone` already carry; `_run_is_active`
    # exists precisely for this in-lock check (the async guard cannot be awaited here). A 409
    # `run_in_progress` sentinel, distinguished from a real draft failure.
    _RUN_STARTED = object()

    def _draft_serialized() -> dict[str, Any] | object:
        with commit_mod.clone_lock():
            if _run_is_active():
                return _RUN_STARTED
            return _draft()

    result = await asyncio.to_thread(_draft_serialized)
    if result is _RUN_STARTED:
        return web.json_response(
            {
                "code": "run_in_progress",
                "error": "a run started while this draft was waiting — drafting would race the "
                "loop's checkout/apply/push on this branch. Stop the run first.",
            },
            status=409,
        )
    assert isinstance(result, dict)
    if result.get("ok"):
        return web.json_response(result, status=200)
    return web.json_response(
        {
            "code": "draft_pr_failed",
            # `_draft()`'s failure dicts carry `error`; `detail` is kept as the
            # legacy fallback. Reading only `detail` serialized every failure —
            # including the sandbox-launcher diagnosis this route now surfaces —
            # as an empty string.
            "error": _redact_for_display(str(result.get("error") or result.get("detail") or "")),
        },
        status=400,
    )


def ledger_admin_record(fp: str, pr_ref: str) -> None:
    """Record a manually-drafted ``filed`` pull request in the ledger.

    Delegates to :func:`ledger_admin.record_filed`, which appends the row while holding
    the module's ``_LEDGER_LOCK`` — the SAME lock ``forget`` / ``purge`` hold across their
    read → decide → append. Sharing that one lock domain is load-bearing: a filed write
    that appended outside it could land its row between a concurrent ``forget``'s read and
    its ``purged`` append, and ``purged`` (last-write-wins) would then hide the just-filed
    pull request and re-open the locus, so the loop drafts a SECOND PR for a change already
    up for review. The helper also carries ``kind``/``target`` and writes ``cr`` (never
    ``pr``) so the row survives ``spine.ledger.LedgerEntry(**row)`` and enters the dedup
    index; see its docstring for why that shape matters.

    A write failure is logged inside the helper and swallowed here: the pull request is
    already published, so a bookkeeping miss must not surface as a caller error.
    """
    ledger_admin.record_filed(fp, pr_ref)


async def _refuse_while_waiting(*needs: str) -> web.Response | None:
    """A 409 naming the first of *needs* that waits for the owner's approval, else ``None``.

    Asked before anything starts: the gateway would refuse every turn (``unattended``) or
    every pull request read (``pullRequests``) of it.
    """
    from ..spine.turn_pool import UNATTENDED_WAITS_MESSAGE  # off the boot path, as the runner

    messages = {
        permission_wait.UNATTENDED: UNATTENDED_WAITS_MESSAGE,
        permission_wait.PULL_REQUESTS: pr_checks.PULL_REQUESTS_WAIT_MESSAGE,
    }
    waiting = await permission_wait.waiting()
    for need in needs:
        if need in waiting:
            return web.json_response(
                {"code": "permission_waiting", "error": messages[need]}, status=409
            )
    return None


# ── per-PR watcher sessions ──────────────────────────────────────────────────


async def _handle_watchers(request: web.Request) -> web.StreamResponse:
    """Every watcher session and its current state, plus a reconcile sweep.

    Reconciling from this polled read is how upstream drove it too: a watcher exits when
    it runs out of nudges or the PR looks done, so a filed PR whose CI goes red LATER had
    nobody driving it. The sweep re-drives those, promotes anything the concurrency cap
    deferred, and reclaims clones orphaned by a crash. It is rate-limited internally
    (``RECONCILE_MIN_INTERVAL_S``) so a chatty UI cannot hammer the forge's API, and it is
    best-effort: a sweep failure must never fail the list the caller actually asked for.

    The PROMOTION half is opt-in (``watcherAutoStart``, default OFF). Starting a watcher runs
    an agent with an auto-approved shell against untrusted pull-request text, so doing it as a
    side effect of a READ gave the operator no consent moment. Orphan-clone reclamation still
    runs either way — that only deletes scratch directories.

    While a permission a watcher needs waits for the owner, the sweep starts none.
    """
    owner_denied = await _require_owner(request, "watchers_list")
    if owner_denied is not None:
        return owner_denied

    registry = pr_watchers.get_registry()
    sessions = await asyncio.to_thread(registry.list_sessions)
    reconcile: dict[str, object] = {"skipped": "rate-limited"}
    # Read the opt-in BEFORE the rate gate, so a config-off install never even consumes the
    # reconcile window. `watcherAutoStart` defaults False: an absent key must mean OFF, or an
    # opt-in silently becomes the default.
    _cfg = await asyncio.to_thread(store.read_json, store.config_path(), {})
    _auto_start = runner._as_bool((_cfg or {}).get("watcherAutoStart"), False)
    if not _auto_start:
        reconcile = {"skipped": "watcherAutoStart is off"}
    try:
        if _auto_start and registry.should_reconcile():
            # ``fetch_pr_status`` is a COROUTINE, so statuses are fetched here on the
            # loop and handed to the (threaded, sync) sweep as a plain mapping. Doing it
            # the other way round — calling the async fetch from inside the worker
            # thread — would need a second event loop per sweep.
            findings = await asyncio.to_thread(progress.read_findings)
            urls = {
                str(f.get("pr") or f.get("cr") or "")
                for f in findings
                if str(f.get("status") or "") in pr_watchers.RECONCILABLE_STATUSES
            }
            urls = {u for u in urls if pr_watchers.is_watchable_pr(u)}
            if urls and await permission_wait.waiting():
                # A watcher needs both permissions, and one that starts without them ends on
                # a refusal the next sweep would not start it again after.
                reconcile = {"skipped": "permission_waiting"}
            else:
                fetched = await asyncio.gather(
                    *(pr_checks.fetch_pr_status(u) for u in urls), return_exceptions=True
                )
                statuses = {
                    u: (s if isinstance(s, dict) else {})
                    for u, s in zip(urls, fetched)  # a failed fetch → {} → not actionable
                }
                reconcile = await asyncio.to_thread(
                    registry.reconcile_failing_prs,
                    findings=findings,
                    status_for=lambda url: statuses.get(url, {}),
                    force=True,  # the rate-limit gate was already taken above
                )
            reconcile["orphanClonesRemoved"] = await asyncio.to_thread(
                pr_watchers.sweep_orphan_clones
            )
        else:
            # Reclaim disk even when promotion is off. Sweeping only deletes scratch clone
            # directories no live watcher claims — it starts nothing and reads no untrusted
            # text — so gating it behind the opt-in would leak disk on every install that
            # leaves the flag at its default. (The docstring promised this; nesting it inside
            # the promotion branch would have made that promise false.)
            reconcile["orphanClonesRemoved"] = await asyncio.to_thread(
                pr_watchers.sweep_orphan_clones
            )
    except Exception:  # noqa: BLE001 — housekeeping, never the caller's problem
        logger.debug("%s: watcher reconcile failed", store.APP_NAME, exc_info=True)
        reconcile = {"skipped": "error"}
    # Redacted like the findings response. The watcher log ring is already scanned on WRITE
    # (`pr_watchers._log`), but the `as_dict()` snapshot beside it was served raw — and it
    # carries `target`/`title`/`lastNote`/`verdictReason`/`fixing`, all derived from model
    # output or from the pull request's own text, which the watcher ingests as untrusted input
    # by design. Measured: a `target` of `src/m.py::aws_secret_access_key=AKIA…` reached the
    # browser verbatim.
    return web.json_response(_redact_tree({"sessions": sessions, "reconcile": reconcile}))


async def _handle_watcher_start(request: web.Request) -> web.StreamResponse:
    """Start (or re-attach to) the watcher for one finding's pull request.

    The finding must already carry a real PR url: a queued-only change has
    nothing to watch, and the registry records that refusal as terminal state
    rather than raising.
    """
    owner_denied = await _require_owner(request, "watcher_start")
    if owner_denied is not None:
        return owner_denied
    fp, _bad = _validated_fp(request)
    if _bad is not None:
        return _bad

    rows = [f for f in await asyncio.to_thread(progress.read_findings) if f.get("fp") == fp]
    if not rows:
        return web.json_response(
            {"code": "finding_not_found", "error": f"no finding with fingerprint {fp}"}, status=404
        )
    finding = rows[0]
    pr_ref = str(finding.get("pr") or "")

    if not pr_watchers.is_watchable_pr(pr_ref):
        return web.json_response(
            {
                "code": "no_pr_to_watch",
                "error": f"finding {fp} has no pull request to watch (pr={pr_ref or 'none'})",
            },
            status=409,
        )

    refusal = await _refuse_while_waiting(permission_wait.UNATTENDED, permission_wait.PULL_REQUESTS)
    if refusal is not None:
        return refusal

    config = await asyncio.to_thread(store.read_json, store.config_path(), {})
    config = config or {}
    registry = pr_watchers.get_registry()
    # A watcher thread bridges its one async call (the PR status read) back onto
    # the gateway loop. Bind it HERE, from the coroutine, because the registry's
    # own fallback uses ``get_running_loop()`` — and the body below runs in a
    # worker thread where there is none, which would refuse the start outright.
    registry.attach_loop(asyncio.get_running_loop())

    def _start() -> dict[str, Any]:
        state = registry.start(
            fp=fp,
            pr=pr_ref,
            kind=str(finding.get("kind") or ""),
            target=str(finding.get("target") or ""),
            base_ref=clone_setup.configured_base(config),
            clone=store.recorded_clone(config),
        )
        return registry.status(fp) or {"fp": fp, "status": getattr(state, "status", "")}

    # Same snapshot, same readers — see the reconcile listing above.
    return web.json_response(_redact_tree({"session": await asyncio.to_thread(_start)}))


async def _handle_watcher_stop(request: web.Request) -> web.StreamResponse:
    """Ask a watcher to stop after its current attempt."""
    owner_denied = await _require_owner(request, "watcher_stop")
    if owner_denied is not None:
        return owner_denied
    fp, _bad = _validated_fp(request)
    if _bad is not None:
        return _bad

    registry = pr_watchers.get_registry()
    stopped = await asyncio.to_thread(registry.stop, fp)
    return web.json_response({"stopped": stopped, "fp": fp})


async def _handle_watcher_log(request: web.Request) -> web.StreamResponse:
    """What a watcher has done so far. ``since`` tails only newer entries."""
    fp, _bad = _validated_fp(request)
    if _bad is not None:
        return _bad
    try:
        since = int(request.query.get("since") or 0)
    except (TypeError, ValueError):
        since = 0

    registry = pr_watchers.get_registry()
    return web.json_response(await asyncio.to_thread(registry.get_log, fp, since))


# ── profiler frame trees + ledger maintenance ────────────────────────────────


async def _handle_profiles(_request: web.Request) -> web.StreamResponse:
    """Every captured profiler frame tree, newest first."""

    # Redacted like every other browser-facing payload here: a profiler frame carries
    # function/module/file names captured from the TARGET repo's code, and a credential-shaped
    # identifier there (an `AKIA…`-shaped symbol, a token-shaped path segment) would otherwise
    # reach the dashboard unscanned. Same redactor the findings/session/progress routes use; the
    # single-profile route below is wrapped for the same reason.
    profiles = await asyncio.to_thread(profile_normalize.list_profiles)
    return web.json_response(_redact_tree({"profiles": profiles}))


async def _handle_profile(request: web.Request) -> web.StreamResponse:
    """One finding's normalized frame tree, for the flame / sunburst view."""
    fp, _bad = _validated_fp(request)
    if _bad is not None:
        return _bad

    try:
        tree = await asyncio.to_thread(profile_normalize.read_profile, fp)
    except ValueError as exc:
        return web.json_response({"code": "invalid_request", "error": str(exc)}, status=400)
    if tree is None:
        return web.json_response(
            {"code": "profile_not_found", "error": f"no profile for fingerprint {fp}"}, status=404
        )
    # Scan the frame tree before it reaches the browser: its function/module/file names come
    # from the target repo's code, so a credential-shaped identifier would otherwise be served
    # raw — the same egress boundary the findings/session responses close.
    return web.json_response(_redact_tree({"profile": tree}))


async def _handle_forget(request: web.Request) -> web.StreamResponse:
    """Mark a finding purged so the dedup layer will let it be retried.

    A hard-terminal ledger status (``failed_gate``) otherwise blocks a finding
    forever — even after the reason it failed has been fixed. This is the escape
    hatch for exactly that, and it keeps the artifacts.
    """
    owner_denied = await _require_owner(request, "forget")
    if owner_denied is not None:
        return owner_denied
    fp, _bad = _validated_fp(request)
    if _bad is not None:
        return _bad

    try:
        result = await asyncio.to_thread(ledger_admin.forget, fp)
    except ValueError as exc:
        return web.json_response({"code": "invalid_request", "error": str(exc)}, status=400)
    if result.get("ok"):
        return web.json_response(result, status=200)
    return web.json_response(
        {"code": "finding_not_found", "error": _redact_for_display(str(result.get("error") or ""))},
        status=404,
    )


async def _handle_purge(request: web.Request) -> web.StreamResponse:
    """Forget a finding AND remove its artifacts."""
    owner_denied = await _require_owner(request, "purge")
    if owner_denied is not None:
        return owner_denied
    fp, _bad = _validated_fp(request)
    if _bad is not None:
        return _bad

    try:
        result = await asyncio.to_thread(ledger_admin.purge, fp)
    except ValueError as exc:
        return web.json_response({"code": "invalid_request", "error": str(exc)}, status=400)
    if result.get("ok"):
        return web.json_response(result, status=200)
    return web.json_response(
        {"code": "finding_not_found", "error": _redact_for_display(str(result.get("error") or ""))},
        status=404,
    )


async def _handle_purge_dead(request: web.Request) -> web.StreamResponse:
    """Sweep findings that can never make progress.

    Artifact removal is opt-in (``?artifacts=1``): a sweep is a bulk operation and
    the evidence is usually the reason someone is looking at a dead record.
    """
    owner_denied = await _require_owner(request, "purge_dead")
    if owner_denied is not None:
        return owner_denied
    remove = request.query.get("artifacts") in {"1", "true", "yes"}

    result = await asyncio.to_thread(ledger_admin.purge_dead, remove_artifacts=remove)
    return web.json_response(result)


def _log_refusal(action: str, exc: BaseException) -> None:
    """Log why the supervisor refused *action*."""
    logger.warning("%s: %s refused: %s", store.APP_NAME, action, redact_log_line(str(exc))[:500])


async def _handle_calibrate(request: web.Request) -> web.StreamResponse:
    """Run Phase 1 — prove the ruler — on its own, and record the result in ruler.json.

    Starting a run does not read that record: a perf-track run proves the ruler again
    in its own pre-flight, and a bug-track run skips the ruler. The record is what the
    Ruler card and the MCP server report. Building the profile touches git and the test
    suite, so the whole call runs off the event loop and the work itself continues on a
    worker thread.
    """
    owner_denied = await _require_owner(request, "calibrate")
    if owner_denied is not None:
        return owner_denied
    config = await asyncio.to_thread(store.read_json, store.config_path(), {})
    config = config or {}
    if not str(config.get("clone") or "").strip():
        return web.json_response(
            {"code": "no_repo_configured", "error": "no repository configured"}, status=409
        )

    def _start() -> dict[str, Any]:

        return runner.get_supervisor().calibrate(config)

    try:
        return web.json_response(await asyncio.to_thread(_start))
    except RuntimeError as exc:
        _log_refusal("calibration", exc)
        return web.json_response({"code": "watcher_conflict", "error": str(exc)}, status=409)


#: Commit body key -> the ``GET /settings`` key it must still equal.
_COMMIT_TARGET_FIELDS = (
    ("repo", "target_display"),
    ("url", "target_url"),
    ("clone", "clone"),
    ("branch", "branch"),
)


async def _handle_commit(request: web.Request) -> web.StreamResponse:
    """Commit a queued change straight to the configured branch (the one-click
    autocommit button). Denylist-gated to a non-protected branch, same as the
    loop's direct-commit mode."""
    owner_denied = await _require_owner(request, "commit")
    if owner_denied is not None:
        return owner_denied
    fp, _bad = _validated_fp(request)
    if _bad is not None:
        return _bad

    # Refuse while a run is live. One-click commit checks out the target branch, applies
    # the queued diff and pushes — and the loop's own direct-commit mode does the same on
    # the same branch from the worker thread. Running both at once interleaves two
    # checkout/apply/commit sequences in one clone: the button can commit onto a tree the
    # loop is mid-edit on, or push a HEAD the loop just moved. Gate on the supervisor's
    # live status (RUNNING / CALIBRATING / STOPPING) so the operator's manual commit only
    # runs when the loop is not touching the clone.
    if busy := await _refuse_while_running(
        "committing now would race the loop's own checkout/apply/push on this branch."
    ):
        return busy

    # The repository and branch the operator confirmed, as the page read them from `GET /settings`.
    body = await _json_body(request)

    # RE-CHECK inside the lock, same reason as `PUT /settings`, `POST /setup-clone` and the draft
    # route: the pre-lock `_refuse_while_running` above only proves no run was live on arrival,
    # and a request that then blocks on `clone_lock` can have a run start while it waits — which
    # would put the loop mid checkout/apply/push on this clone when `commit_finding` runs the
    # same sequence. `clone_lock` is a re-entrant RLock, so holding it here and letting
    # `commit_finding` re-enter it is safe and keeps the whole recheck-then-mutate atomic.
    _RUN_STARTED = object()
    _TARGET_CHANGED = object()

    def _commit() -> dict[str, Any] | object:
        with commit_mod.clone_lock():
            if _run_is_active():
                return _RUN_STARTED
            # Under the lock every target write takes, so the config compared here is the one
            # `commit_finding` reads. A page that sends no target is refused too once a
            # repository is set: a push cannot be recalled.
            current = _config_as_used()
            if any(
                (body.get(sent) or "") != (current.get(stored) or "")
                for sent, stored in _COMMIT_TARGET_FIELDS
            ):
                return _TARGET_CHANGED
            return commit_mod.commit_finding(fp)

    result = await asyncio.to_thread(_commit)
    if result is _RUN_STARTED:
        return web.json_response(
            {
                "code": "run_in_progress",
                "error": "a run started while this commit was waiting — committing would race the "
                "loop's checkout/apply/push on this branch. Stop the run first.",
            },
            status=409,
        )
    if result is _TARGET_CHANGED:
        return web.json_response(
            {
                "code": "target_changed",
                "error": "nothing was committed: the repository or branch is not the one you "
                "confirmed. Reload the page, check them and commit again.",
            },
            status=409,
        )
    assert isinstance(result, dict)
    if result.get("ok"):
        # Supersede the `filed` row: the ledger is last-write-wins per fingerprint, and
        # `filed` is what drives the PR watchers and the UI's commit button — so without
        # this a change already on the branch keeps reading as an open, uncommitted PR and
        # the operator is invited to commit it again. Bookkeeping only; the push already
        # succeeded, so a failure here is logged inside the helper and does NOT turn a
        # landed commit into an error response.
        await asyncio.to_thread(
            ledger_admin.record_committed,
            str(result.get("fp") or fp),
            branch=str(result.get("branch") or ""),
            sha=str(result.get("sha") or ""),
        )
        return web.json_response(result, status=200)
    # Redacted, like every sibling error response here. `commit.py` builds its `error`
    # from git stderr (which quotes the ref, the path, and anything a repository's own
    # hook printed), scrubbed at the source with `redaction.redact` so its bound can
    # never cut a credential mid-match. Latent while nothing rendered it; D-97 started
    # showing it at the finding row, which made it a live egress path to the browser, so
    # this pass stays as the output-boundary backstop.
    return web.json_response(
        {"code": "request_failed", "error": _redact_for_display(str(result.get("error") or ""))},
        status=400,
    )


async def _handle_progress(_request: web.Request) -> web.StreamResponse:
    """The cumulative-best staircase the progress chart draws."""
    return web.json_response(_redact_tree(await asyncio.to_thread(progress.read_progress)))


async def _handle_deps(_request: web.Request) -> web.StreamResponse:
    """Which external tools a run needs, and whether they are present."""
    return web.json_response(await asyncio.to_thread(deps.check_deps))


async def _handle_deps_install(request: web.Request) -> web.StreamResponse:
    """Install the optional dependencies that can be installed safely.

    The install runs pip in the gateway interpreter, so only the dashboard owner
    may run it; an app token is refused like any other non-owner caller.
    """
    owner_denied = await _require_owner(request, "deps_install", resources="install_deps")
    if owner_denied is not None:
        return owner_denied
    result = await asyncio.to_thread(deps.install_deps)
    if result.get("ok"):
        return web.json_response(result, status=200)
    return web.json_response(
        {"code": "operation_failed", "error": _redact_for_display(str(result.get("error") or ""))},
        status=500,
    )


async def _handle_events(request: web.Request) -> web.StreamResponse:
    """Subscribe to the run's live event stream (server-sent events)."""
    return await sse.stream(request)


async def _handle_health(_request: web.Request) -> web.StreamResponse:
    return web.json_response({"ok": True, "app": store.APP_NAME})


# ── the run engine (start / status / stop) ───────────────────────────────────


async def _admit_run_start() -> tuple[int | None, web.Response | None]:
    """``(stop count, None)`` when a run may start now, else ``(None, refusal)``.

    Admission reads the app's switch under its lifecycle lock, which a disable holds
    across its stop hook and the ``enabled`` write. Either this sees the app disabled,
    or the stop count it records predates that hook, so the hook's stop makes
    ``start`` refuse. The lock is held only for that short read, never across the
    driver build. ``ctx.lifecycle.admit`` (App Kit level 2) does exactly that. A context
    without it (a gateway below the app's level, or a hand-built one) admits no run.
    """

    def _stop_seq() -> int:
        return runner.get_supervisor().stop_seq()

    disabled = web.json_response(
        {"code": "app_disabled", "error": f"{store.APP_NAME} is disabled"}, status=403
    )
    seam = _host.lifecycle(_host.bound())
    if seam is not None:
        admission = await seam.admit(_stop_seq)
        if admission.admitted:
            return admission.value, None
        if admission.timed_out:
            # The disable, update or uninstall holding the lock outlasted the deadline.
            return None, web.json_response(
                {
                    "code": "app_busy",
                    "error": f"{store.APP_NAME} is being switched off or updated; try again",
                },
                status=409,
            )
        return None, disabled

    return None, web.json_response(
        {
            "code": "app_disabled",
            "error": "this Kiro Crew gateway cannot admit a run: it has no app lifecycle",
        },
        status=403,
    )


async def _handle_run_start(request: web.Request) -> web.StreamResponse:
    """Start a run from the config ON DISK.

    The body is ignored on purpose: the run's target repository, base branch and
    budgets are the persisted config, so a Start click cannot smuggle in a different
    repo or a wider budget than what the config endpoints allow. Building the driver
    is blocking (git, provider probe), so the whole call runs off the event loop.
    """
    owner_denied = await _require_owner(request, "run_start")
    if owner_denied is not None:
        return owner_denied

    refusal = await _refuse_while_waiting(permission_wait.UNATTENDED)
    if refusal is not None:
        return refusal

    admitted_at, refusal = await _admit_run_start()
    if refusal is not None:
        return refusal

    # Read the config INSIDE the lock, together with the start it feeds. Read outside, a
    # retarget landing between the read and the start means the run operates on the repo
    # that was just replaced while the UI shows the new one. `_build_driver` re-enters the
    # same RLock, which is why it is re-entrant.
    def _start() -> dict:
        with commit_mod.clone_lock():
            config = store.read_json(store.config_path(), {})
            return runner.get_supervisor().start(config or {}, admitted_at=admitted_at)

    try:
        result = await asyncio.to_thread(_start)
    except clone_setup.IsolationProbeError as exc:
        # Before the generic clause: this subclasses RuntimeError, but it is a
        # sandbox-launcher failure, not a config/state conflict — a distinct
        # `code` so a UI branching on it does not render the misleading
        # push-isolation guidance. The message is the actionable part.
        _log_refusal("run start", exc)
        return web.json_response({"code": "sandbox_launcher_failed", "error": str(exc)}, status=409)
    except (RuntimeError, ValueError, PermissionError) as exc:
        # Already running / no repository configured / push not disabled — all three are
        # "the request conflicts with current state", all three are user-fixable, and the
        # message is the actionable part, so it goes through verbatim.
        _log_refusal("run start", exc)
        return web.json_response({"code": "session_conflict", "error": str(exc)}, status=409)
    return web.json_response(result)


async def _handle_run_status(_request: web.Request) -> web.StreamResponse:
    """Live run status, read in a worker thread so the event loop never waits on the store.

    The supervisor lookup rides inside the hop, as in :func:`_refuse_while_running`:
    ``get_supervisor()`` builds the singleton on first use, which reads the run record back
    (``RunSupervisor._hydrate_terminal_record``), and ``status()`` re-reads that record while
    the run is live in another process. Neither touches the run's worker thread, so a poll stays
    answered while that thread is deep in a measurement."""

    return web.json_response(await asyncio.to_thread(lambda: runner.get_supervisor().status()))


async def _handle_run_stop(request: web.Request) -> web.StreamResponse:
    """Request a clean stop. Blocking (it joins the worker thread, bounded), so it runs
    off the event loop."""
    owner_denied = await _require_owner(request, "run_stop")
    if owner_denied is not None:
        return owner_denied

    def _stop() -> dict:

        return runner.get_supervisor().stop()

    return web.json_response(await asyncio.to_thread(_stop))


# ── registration ─────────────────────────────────────────────────────────────

#: ``(method, path relative to /api/apps/auto-improvement, handler)``. The built-in's
#: routes, in its order.
_ROUTE_TABLE: tuple[tuple[str, str, Handler], ...] = (
    ("GET", "/health", _handle_health),
    # Not `/config`: the gateway answers GET/PUT `/api/apps/{name}/config` itself, ahead of
    # every app route, and its PUT replaces config.json whole (#101).
    ("GET", "/settings", _handle_get_config),
    ("PUT", "/settings", _handle_put_config),
    ("POST", "/setup-clone", _handle_setup_clone),
    ("GET", "/branches", _handle_branches),
    ("GET", "/pr-status", _handle_pr_status),
    ("POST", "/run", _handle_run_start),
    ("GET", "/run", _handle_run_status),
    ("POST", "/run/stop", _handle_run_stop),
    ("GET", "/ruler", _handle_ruler),
    ("GET", "/progress", _handle_progress),
    ("POST", "/calibrate", _handle_calibrate),
    ("POST", "/draft-pr/{fp}", _handle_draft_pr),
    ("POST", "/findings/{fp}/commit", _handle_commit),
    ("GET", "/watchers", _handle_watchers),
    ("POST", "/watchers/{fp}/start", _handle_watcher_start),
    ("POST", "/watchers/{fp}/stop", _handle_watcher_stop),
    ("GET", "/watchers/{fp}/log", _handle_watcher_log),
    ("GET", "/profiles", _handle_profiles),
    ("GET", "/profile/{fp}", _handle_profile),
    ("POST", "/findings/{fp}/forget", _handle_forget),
    ("POST", "/findings/{fp}/purge", _handle_purge),
    ("POST", "/findings/purge-dead", _handle_purge_dead),
    ("GET", "/deps", _handle_deps),
    ("POST", "/deps/install", _handle_deps_install),
    ("GET", "/events", _handle_events),
    ("GET", "/findings", _handle_findings),
    ("GET", "/findings/{fp}", _handle_finding_detail),
    ("GET", "/sessions", _handle_list_sessions),
    ("GET", "/sessions/{key}", _handle_get_session),
    ("PUT", "/sessions/{key}", _handle_save_session),
    ("DELETE", "/sessions/{key}", _handle_delete_session),
)


def _dispatcher(name: str) -> Callable[[web.Request, Any], Awaitable[web.StreamResponse]]:
    """The registry's ``(request, ctx)`` call, onto the one-argument handler *name*.

    The handler is looked up by name when the request arrives, so a test that
    replaces ``routes._handle_<x>`` is what serves it.
    """

    async def _dispatch(request: web.Request, ctx: Any) -> web.StreamResponse:
        if ctx is not None and _host.bound() is not ctx:
            _host.bind(ctx)
        return await globals()[name](request)

    _dispatch.__name__ = name
    return _dispatch


def register_routes(ctx: Any) -> list[_host.Route]:
    """The app's route records for the gateway's registry, and the bound context.

    A gateway below App Kit level 1, or one missing a host name the app resolves,
    still gets every record; ``ctx.health`` says what will be refused.
    """
    _host.bind(ctx)
    try:
        store.ensure_layout()
    except Exception:  # pragma: no cover - never break gateway startup
        logger.warning("%s: ensure_layout failed at startup", store.APP_NAME, exc_info=True)
    issues = _host.capability_issues(ctx)
    if issues:
        _host.report_health(ctx, issues)
    routes = [
        _host.Route(method, path, _dispatcher(handler.__name__))
        for method, path, handler in _ROUTE_TABLE
    ]
    logger.info("%s backend routes registered", store.APP_NAME)
    return routes
