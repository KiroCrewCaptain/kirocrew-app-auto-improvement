"""The loop's agent turns on the gateway's turn pool (App Kit levels 38, 43 and 44).

Each :meth:`PoolTurnRunner.run` is one unattended pooled task
(``ctx.turns.pool().run(..., unattended=True)``). The gateway opens the session on this
app's own agent, approves a call only when its tool is on the task's allowlist and every
path it names is inside the task's work dir, refuses every other call without asking (a
shell command and an MCP tool always), and writes the SEL rows itself. The app answers no
permission request and holds no provider. A run's turns are a :class:`PoolTeam`: discovery,
the Scout's pre-push review and the Engineer's fix, each on its own manifest agent, which
declares only built-ins KAS asks about on every call. What a shell did for them, the app
does around the turn: the gate runs the reproducing test, the suite and the linter in its
sandboxed child, and the review's diff is read by the driver's pinned git.

The engine is judged by the gateway, by its positive identity, before any session opens
(``agent_turn_unattended.unasked_tools_refusal``, keyed on ``ACP_BACKEND_KAS`` and
``ACP_BACKEND_KIRO``): KAS asks before every read, search, write and shell command, so a
task whose agent declares only those runs there; Kiro CLI reads and searches without
asking, so the same task is refused; any other engine is refused as one whose permission
requests are not known. This module only picks the message a person reads
(:func:`engine_refusal_message`), as Code Review Sage does.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..backend import _host

logger = logging.getLogger(__name__)


@dataclass
class AgentResult:
    """What one agent turn gave the spine: whether it finished, its text or the reason it
    did not, and what it cost."""

    ok: bool
    text: str = ""
    error: str = ""
    cost_usd: float = 0.0
    duration_s: float = 0.0
    raw: dict = field(default_factory=dict)


#: Discovery's agent (``agents/discovery.json``) and its allowlist, in the spec's own
#: vocabulary: read and search, the two built-ins that spec declares. KAS asks before
#: each, so each call is approved only inside the task's work dir.
DISCOVERY_AGENT = "auto-improvement-discovery"
DISCOVERY_TOOLS: tuple[str, ...] = ("fs_read", "grep")
DISCOVERY_LABEL = "discovery"
#: The Scout (``agents/scout.json``), which reviews a fix before a direct push: it reads
#: and searches the clone, and the diff it reviews is in its task.
SCOUT_AGENT = "auto-improvement-scout"
SCOUT_TOOLS: tuple[str, ...] = ("fs_read", "grep")
SCOUT_LABEL = "scout"
#: The Engineer (``agents/engineer.json``), which writes a fix and its reproducing test in a
#: candidate's worktree: read, search and write, the three built-ins KAS asks about.
ENGINEER_AGENT = "auto-improvement-engineer"
ENGINEER_TOOLS: tuple[str, ...] = ("fs_read", "grep", "fs_write")
ENGINEER_LABEL = "engineer"

#: Words that mark the gateway's refusal of an unattended task because of the engine it
#: would run on, as its own refusals state them.
_ENGINE_REFUSALS = (
    "runs only on a harness whose permission requests are known",
    "its agent runs only on the KAS or Kiro backend",
)
#: The gateway's refusal of an unattended task whose reads Kiro CLI would run unasked.
_UNASKED_READ_REFUSAL = "run without a permission request on this harness"

ENGINE_UNSUPPORTED_MESSAGE = (
    "Auto-Improvement cannot run its agent on this engine yet. It runs on KAS, Kiro "
    "Crew's default engine: set the agent backend (agent.acp_backend) to kas, or remove "
    "the setting, and start again."
)
KIRO_CLI_UNSUPPORTED_MESSAGE = (
    "Auto-Improvement cannot run its agent on Kiro CLI yet: Kiro CLI reads files without "
    "asking, so the agent there cannot be held to the repository copy while nobody "
    "watches. It runs on KAS, Kiro Crew's default engine: set the agent backend "
    "(agent.acp_backend) to kas, or remove the setting, and start again."
)
NO_TURNS_MESSAGE = (
    "the agent cannot run: this Kiro Crew gives the app no unattended agent turns "
    f"(App Kit level {_host.REQUIRED_SDK_LEVEL} or later, with permissions.agentTurns and "
    "permissions.unattended approved on the app's page, is needed)"
)

#: The gateway's refusal of an unattended task while the owner has not approved the
#: permission, and what a person reads instead.
_NOT_APPROVED_REFUSAL = "unattended grant is refused (not_approved)"
UNATTENDED_WAITS_MESSAGE = (
    "Runs and pull request watchers are off until you approve the new permission: open the "
    "app's page in Apps and click \"Approve new permissions\"."
)

#: The gateway's refusal of an agent it cannot resolve to this app's own spec.
_NOT_OWN_REFUSAL = "is not one of this app's own agents"
#: Why that happens after an upgrade: the PR watcher of an earlier version copied the
#: discovery agent into the agents folder under its bare name, and two files declaring one
#: name leave the gateway unable to tell which is the app's.
LEGACY_COPY_HINT = (
    "If the Kiro agents folder (~/.kiro/agents) holds auto-improvement-discovery.json, a "
    "copy an earlier version of this app wrote, remove that file and start again."
)

#: How often a waiting call looks at its stop check.
_POLL_SECS = 0.25


def engine_refusal_message(reason: str) -> str:
    """The message for a gateway refusal *reason*, or ``""`` when it is not the engine's."""
    if _UNASKED_READ_REFUSAL in reason:
        return KIRO_CLI_UNSUPPORTED_MESSAGE
    if any(words in reason for words in _ENGINE_REFUSALS):
        return ENGINE_UNSUPPORTED_MESSAGE
    return ""


def is_standing_refusal(error: str) -> bool:
    """Whether a run's *error* is a refusal no later attempt clears by itself: the engine,
    a gateway that gives no turns, a permission the owner has not approved, or an agent the
    gateway cannot tell is the app's."""
    standing = (
        ENGINE_UNSUPPORTED_MESSAGE,
        KIRO_CLI_UNSUPPORTED_MESSAGE,
        NO_TURNS_MESSAGE,
        UNATTENDED_WAITS_MESSAGE,
    )
    return error in standing or error.endswith(LEGACY_COPY_HINT)


def _turns() -> Any | None:
    """The bound context's ``ctx.turns`` when it offers the pool, else ``None``."""
    turns = _host.seam("turns")
    return turns if callable(getattr(turns, "pool", None)) else None


def turns_available() -> bool:
    """Whether the bound context offers the turn pool at all."""
    return _turns() is not None


class _Stopped(Exception):
    """The run's stop check fired while the task waited."""


class PoolTurnRunner:
    """The spine's runner surface (``run`` returning an :class:`AgentResult`) over the pool.

    The spine calls ``run`` from its worker thread; the task runs on the gateway's loop
    *loop*. ``run`` never raises for a refused, failed or stopped task: each is an
    ``AgentResult`` with ``ok=False`` and the reason. Every task runs this runner's agent
    under this runner's allowlist, so a caller's ``allowed_tools`` narrows nothing here: a
    caller that wants an answer with no more reading caps the task's steps instead.
    """

    def __init__(
        self,
        *,
        agent: str,
        label: str,
        tools: tuple[str, ...],
        loop: asyncio.AbstractEventLoop | None,
        stop_check: Callable[[], bool] | None = None,
        on_activity: Callable[[dict], Any] | None = None,
        default_timeout_s: float = 1800.0,
    ) -> None:
        self.agent = agent
        self.label = label
        self.tools = tuple(tools)
        self.default_timeout_s = default_timeout_s
        self._loop = loop
        self._stop_check = stop_check
        self._on_activity = on_activity if callable(on_activity) else None

    def total_cost_usd(self) -> float:
        """The pool bills in credits, which have no dollar value here."""
        return 0.0

    def _emit(self, event: Any) -> None:
        if self._on_activity is None:
            return
        try:
            title = str(getattr(event, "title", "") or "tool")
            self._on_activity({"kind": "tool", "tool": title, "detail": "approved"})
        except Exception:  # noqa: BLE001 - a sink error must never break the run
            pass

    async def _task(
        self, turns: Any, prompt: str, cwd: str, max_turns: int, timeout_s: float
    ) -> Any:
        # Built on the gateway's loop, which the pool's bound belongs to.
        return await turns.pool().run(
            prompt,
            agent=self.agent,
            label=self.label,
            work_dir=cwd,
            on_event=self._emit if self._on_activity is not None else None,
            timeout_secs=timeout_s,
            tools=list(self.tools),
            unattended=True,
            max_turns=max_turns,
        )

    def _wait(self, future: concurrent.futures.Future, timeout_s: float) -> Any:
        deadline = time.monotonic() + timeout_s
        while True:
            if self._stop_check is not None and self._stop_check():
                future.cancel()
                raise _Stopped()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                future.cancel()
                raise asyncio.TimeoutError()
            try:
                return future.result(timeout=min(_POLL_SECS, remaining))
            except concurrent.futures.TimeoutError:
                if future.done():
                    # The task finished between the poll's timeout and this check, or the
                    # timeout was the task's own: its result, or its own exception, either way.
                    return future.result()
                continue

    def run(
        self,
        prompt: str,
        *,
        cwd: str | None = None,
        allowed_tools: list[str] | None = None,
        append_system: str | None = None,
        max_turns: int = 40,
        timeout_s: float | None = None,
        add_dirs: list[str] | None = None,
    ) -> AgentResult:
        """Run *prompt* as one pooled task in the work dir *cwd*; never raises for a refusal.

        *max_turns* caps the agent's steps (its tool calls). *allowed_tools*,
        *append_system* and *add_dirs* are the spine's runner surface and have no pooled
        equivalent: the allowlist is this runner's own.
        """
        timeout_s = self.default_timeout_s if timeout_s is None else timeout_s
        t0 = time.monotonic()

        def _done(**fields: Any) -> AgentResult:
            return AgentResult(duration_s=time.monotonic() - t0, **fields)

        turns = _turns()
        if turns is None:
            return _done(ok=False, error=NO_TURNS_MESSAGE)
        loop = self._loop
        if loop is None or not loop.is_running():
            return _done(ok=False, error="the gateway's event loop is unavailable")
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            raise RuntimeError("The synchronous improvement driver must run off the gateway loop")
        if not cwd:
            return _done(ok=False, error="an unattended task names its work dir")
        future = asyncio.run_coroutine_threadsafe(
            self._task(turns, prompt, str(cwd), max_turns, timeout_s), loop
        )
        try:
            # The pool enforces the budget itself; the margin covers its cancellation.
            done = self._wait(future, timeout_s + 60.0)
        except _Stopped:
            return _done(ok=False, error="stopped by request")
        except (asyncio.TimeoutError, concurrent.futures.TimeoutError):
            return _done(ok=False, error=f"timeout after {timeout_s}s")
        except concurrent.futures.CancelledError:
            # The gateway's loop cancelled the task (a shutdown): no answer, not a crash.
            return _done(ok=False, error="the task was cancelled")
        except Exception as exc:  # noqa: BLE001 - a refusal is a result, never a crash
            reason = str(exc) or type(exc).__name__
            logger.info("%s: pooled task refused or failed: %s", self.label, reason)
            message = engine_refusal_message(reason)
            if not message and _NOT_APPROVED_REFUSAL in reason:
                message = UNATTENDED_WAITS_MESSAGE
            if not message and _NOT_OWN_REFUSAL in reason:
                message = f"{reason}. {LEGACY_COPY_HINT}"
            return _done(ok=False, error=message or reason)
        reply = str(getattr(done, "reply", "") or "")
        raw = {
            "credits": float(getattr(done, "credits", 0.0) or 0.0),
            "turns": int(getattr(done, "turns", 0) or 0),
        }
        stopped = str(getattr(done, "stopped", "") or "")
        if stopped:
            cap = max_turns if stopped == "max_turns" else "its cap"
            return _done(ok=False, text=reply, error=f"{stopped} ({cap}) reached", raw=raw)
        return _done(ok=True, text=reply, raw=raw)


class PoolTeam:
    """A run's agent turns: one :class:`PoolTurnRunner` per manifest agent, on one loop.

    ``discovery`` runs discovery (``spine.agent_discovery``), ``scout`` the pre-push review
    (``spine.driver_publish``) and ``engineer`` the fix authoring
    (``spine.agent_runner_authoring``). Each runs under its own agent's allowlist. The team
    has no ``run`` of its own, so a caller that names no turn runs nothing rather than
    some other agent.
    """

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop | None,
        stop_check: Callable[[], bool] | None = None,
        on_activity: Callable[[dict], Any] | None = None,
    ) -> None:
        def turn(agent: str, label: str, tools: tuple[str, ...]) -> PoolTurnRunner:
            return PoolTurnRunner(
                agent=agent,
                label=label,
                tools=tools,
                loop=loop,
                stop_check=stop_check,
                on_activity=on_activity,
            )

        self.discovery = turn(DISCOVERY_AGENT, DISCOVERY_LABEL, DISCOVERY_TOOLS)
        self.scout = turn(SCOUT_AGENT, SCOUT_LABEL, SCOUT_TOOLS)
        self.engineer = turn(ENGINEER_AGENT, ENGINEER_LABEL, ENGINEER_TOOLS)

    def total_cost_usd(self) -> float:
        """The pool bills in credits, which have no dollar value here."""
        return 0.0
