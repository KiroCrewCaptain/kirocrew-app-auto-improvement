"""Discovery's turn on the gateway's turn pool, and the engines it runs on.

What is pinned:

* the discovery agent declares exactly ``fs_read`` and ``grep``, approves no call itself
  (Kiro Crew's own ``preapproves``), and the discovery turn asks for exactly those two;
* by the gateway's own positive-identity check (``unasked_tools_refusal``), that agent
  runs unattended on KAS and is refused on Kiro CLI and on every other known engine, and
  each refusal reaches the person as its own explicit "not supported yet" message;
* :class:`PoolTurnRunner` runs one unattended pooled task on the gateway's loop in the
  clone it is given, and turns a refusal, a step cap, a stop and a missing pool into a
  result, never a raise; a task that finishes just as a poll times out returns its reply.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Iterator

import pytest

from auto_improvement.spine import agent_discovery, turn_pool
from auto_improvement.spine.crew_runner import CrewRunner

APP_ROOT = Path(__file__).resolve().parents[1]


def _spec(name: str) -> dict:
    return json.loads((APP_ROOT / "agents" / name).read_text(encoding="utf-8"))


# ── the agent and its engines (K1, K2) ──────────────────────────────────────


def test_the_discovery_agent_declares_exactly_a_read_and_a_search() -> None:
    from kiro_crew.apps.agent_turn_limits import preapproves

    spec = _spec("discovery.json")
    assert spec["name"] == turn_pool.DISCOVERY_AGENT
    assert spec["tools"] == list(turn_pool.DISCOVERY_TOOLS) == ["fs_read", "grep"]
    assert spec["allowedTools"] == []
    assert spec["includeMcpJson"] is False
    assert preapproves(spec) is False, "the gateway would refuse a spec that approves calls"
    manifest = json.loads((APP_ROOT / "app.json").read_text(encoding="utf-8"))
    assert "agents/discovery.json" in manifest["agents"]


def test_the_discovery_turn_asks_for_no_glob_and_no_shell() -> None:
    source = inspect.getsource(agent_discovery.discover_surfaces_via_agent)
    assert 'allowed_tools=["Read", "Grep"]' in source
    assert "Glob" not in source


def _refusal(harness: str | None) -> str:
    from kiro_crew.apps.agent_turn_unattended import unasked_tools_refusal

    return unasked_tools_refusal(_spec("discovery.json")["tools"], harness)


def test_the_discovery_agent_runs_unattended_on_kas() -> None:
    from kiro_crew.agent_sdk.backends import ACP_BACKEND_KAS

    assert _refusal(ACP_BACKEND_KAS) == ""


def test_on_kiro_cli_the_discovery_agent_is_refused_and_says_why() -> None:
    from kiro_crew.agent_sdk.backends import ACP_BACKEND_KIRO

    reason = _refusal(ACP_BACKEND_KIRO)
    assert reason, "Kiro CLI reads without asking, so an unattended read cannot be judged"
    assert turn_pool.engine_refusal_message(reason) == turn_pool.KIRO_CLI_UNSUPPORTED_MESSAGE


def test_on_every_other_engine_the_discovery_agent_is_refused_and_says_why() -> None:
    from kiro_crew.agent_sdk.backends import ACP_BACKEND_KAS, ACP_BACKEND_KIRO, ACP_BACKENDS_KNOWN

    others = sorted(ACP_BACKENDS_KNOWN - {ACP_BACKEND_KAS, ACP_BACKEND_KIRO})
    assert others, "no other engine to refuse"
    for harness in [*others, None, "an-engine-nobody-knows"]:
        reason = _refusal(harness)
        assert reason, harness
        assert turn_pool.engine_refusal_message(reason) == turn_pool.ENGINE_UNSUPPORTED_MESSAGE


def test_the_session_backend_refusal_is_read_as_the_engines() -> None:
    from kiro_crew.apps.manager_lookup import app_agent_backend_refusal

    words = "its agent runs only on the KAS or Kiro backend"
    assert words in inspect.getsource(app_agent_backend_refusal)
    assert turn_pool.engine_refusal_message(f"x {words} y") == turn_pool.ENGINE_UNSUPPORTED_MESSAGE


def test_a_refusal_that_is_not_the_engines_is_not_read_as_one() -> None:
    assert turn_pool.engine_refusal_message("the app's unattended grant is refused") == ""


# ── the runner ──────────────────────────────────────────────────────────────


@pytest.fixture
def gateway_loop() -> Iterator[asyncio.AbstractEventLoop]:
    """A running event loop on a thread of its own, as the gateway's is."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="gateway-loop")
    thread.start()
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=30)
        loop.close()


class _Turns:
    """``ctx.turns`` with a pool whose task answers through *answer*."""

    def __init__(self, answer: Callable[[dict], Awaitable[Any]]) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._answer = answer

    def pool(self, max_concurrent: int = 0) -> Any:
        turns = self

        class _Pool:
            async def run(self, text: str, **kwargs: Any) -> Any:
                turns.calls.append((text, kwargs))
                return await turns._answer(kwargs)

        return _Pool()


def _runner(loop: asyncio.AbstractEventLoop, **kwargs: Any) -> turn_pool.PoolTurnRunner:
    return turn_pool.PoolTurnRunner(
        agent=turn_pool.DISCOVERY_AGENT,
        label=turn_pool.DISCOVERY_LABEL,
        tools=turn_pool.DISCOVERY_TOOLS,
        loop=loop,
        **kwargs,
    )


def _use(monkeypatch: pytest.MonkeyPatch, turns: Any) -> None:
    monkeypatch.setattr(turn_pool, "_turns", lambda: turns)


def test_a_task_runs_unattended_in_the_clone_on_the_agents_two_tools(
    gateway_loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kiro_crew.apps.agent_turn_pool import PooledTurn, TurnEvent

    async def answer(kwargs: dict) -> PooledTurn:
        kwargs["on_event"](TurnEvent(kind="read", title="Read src/a.py", step=1))
        return PooledTurn(reply="[]", credits=0.5, turns=1)

    turns = _Turns(answer)
    _use(monkeypatch, turns)
    activity: list[dict] = []
    result = _runner(gateway_loop, on_activity=activity.append).run(
        "find defects", cwd=str(tmp_path), allowed_tools=["Read", "Grep"], max_turns=16
    )

    assert result.ok is True and result.text == "[]" and result.error == ""
    assert result.raw == {"credits": 0.5, "turns": 1}
    ((text, kwargs),) = turns.calls
    assert text == "find defects"
    assert kwargs["agent"] == "auto-improvement-discovery"
    assert kwargs["label"] == "discovery"
    assert kwargs["work_dir"] == str(tmp_path)
    assert kwargs["tools"] == ["fs_read", "grep"]
    assert kwargs["unattended"] is True
    assert kwargs["max_turns"] == 16
    assert activity == [{"kind": "tool", "tool": "Read src/a.py", "detail": "approved"}]


def test_a_step_cap_keeps_the_reply_and_reads_as_not_finished(
    gateway_loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kiro_crew.apps.agent_turn_pool import PooledTurn

    async def answer(kwargs: dict) -> PooledTurn:
        return PooledTurn(reply="so far: a.py:3", turns=17, stopped="max_turns")

    _use(monkeypatch, _Turns(answer))
    result = _runner(gateway_loop).run("x", cwd=str(tmp_path), max_turns=16)
    assert result.ok is False
    assert result.text == "so far: a.py:3", "discovery's forced re-emit reads the reply"
    assert result.error == "max_turns (16) reached"


@pytest.mark.parametrize("engine", ["kiro-cli", "claude"])
def test_the_gateways_engine_refusal_reaches_the_run_as_its_message(
    gateway_loop: asyncio.AbstractEventLoop,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    engine: str,
) -> None:
    from kiro_crew.agent_sdk.backends import ACP_BACKEND_CLAUDE, ACP_BACKEND_KIRO
    from kiro_crew.apps.agent_turn_sdk import AgentTurnRefused

    harness, message = {
        "kiro-cli": (ACP_BACKEND_KIRO, turn_pool.KIRO_CLI_UNSUPPORTED_MESSAGE),
        "claude": (ACP_BACKEND_CLAUDE, turn_pool.ENGINE_UNSUPPORTED_MESSAGE),
    }[engine]

    async def answer(kwargs: dict) -> Any:
        raise AgentTurnRefused(f"agent turn for app 'auto-improvement' refused: {_refusal(harness)}")

    _use(monkeypatch, _Turns(answer))
    result = _runner(gateway_loop).run("x", cwd=str(tmp_path))
    assert result.ok is False and result.error == message


def test_any_other_refusal_is_reported_as_the_gateway_gave_it(
    gateway_loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kiro_crew.apps.agent_turn_sdk import AgentTurnRefused

    refused = "agent turn for app 'auto-improvement' refused: the app's unattended grant is refused"

    async def answer(kwargs: dict) -> Any:
        raise AgentTurnRefused(refused)

    _use(monkeypatch, _Turns(answer))
    result = _runner(gateway_loop).run("x", cwd=str(tmp_path))
    assert result.ok is False and result.error == refused


def test_an_agent_the_gateway_cannot_tell_is_the_apps_names_the_old_copy(
    gateway_loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The gateway's own words for an unresolvable agent, and the likely cause after an
    upgrade: a bare copy an earlier watcher wrote beside the app's registered spec."""
    from kiro_crew.apps.agent_turn_sdk import _not_own_denial

    denial = _not_own_denial("auto-improvement", "nobody-declares-this-agent")
    assert denial and turn_pool._NOT_OWN_REFUSAL in denial

    async def answer(kwargs: dict) -> Any:
        from kiro_crew.apps.agent_turn_sdk import AgentTurnRefused

        raise AgentTurnRefused(f"agent turn for app 'auto-improvement' refused: {denial}")

    _use(monkeypatch, _Turns(answer))
    result = _runner(gateway_loop).run("x", cwd=str(tmp_path))
    assert result.ok is False
    assert denial in result.error and result.error.endswith(turn_pool.LEGACY_COPY_HINT)


def test_a_stop_cancels_the_task_and_reads_as_stopped(
    gateway_loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    started = threading.Event()
    cancelled = threading.Event()

    async def answer(kwargs: dict) -> Any:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    _use(monkeypatch, _Turns(answer))
    result = _runner(gateway_loop, stop_check=started.is_set).run("x", cwd=str(tmp_path))
    assert result.ok is False and result.error == "stopped by request"
    assert cancelled.wait(timeout=30), "the pooled task was left running"


class _FinishesInTheGap:
    """A task's future that finishes in the gap after one poll's wait gave up: the poll
    raises ``TimeoutError``, and by the time it is checked the future is done. No clock."""

    def __init__(self, value: Any = None, error: BaseException | None = None) -> None:
        self.value = value
        self.error = error
        self.finished = False
        self.polls = 0

    def result(self, timeout: float | None = None) -> Any:
        if not self.finished:
            self.polls += 1
            self.finished = True  # the task completes right after this poll timed out
            raise concurrent.futures.TimeoutError()
        if self.error is not None:
            raise self.error
        return self.value

    def done(self) -> bool:
        return self.finished

    def cancel(self) -> bool:
        raise AssertionError("a finished task was cancelled")


def _finishing(monkeypatch: pytest.MonkeyPatch, future: _FinishesInTheGap) -> None:
    async def never_called(kwargs: dict) -> Any:
        raise AssertionError("the pool ran outside the scripted future")

    _use(monkeypatch, _Turns(never_called))

    def submit(coro: Any, loop: Any) -> _FinishesInTheGap:
        coro.close()  # the scripted future stands in for the task on the gateway's loop
        return future

    monkeypatch.setattr(turn_pool.asyncio, "run_coroutine_threadsafe", submit)


def test_a_task_that_finishes_as_a_poll_times_out_returns_its_reply(
    gateway_loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kiro_crew.apps.agent_turn_pool import PooledTurn

    future = _FinishesInTheGap(PooledTurn(reply="the reply", turns=1))
    _finishing(monkeypatch, future)
    result = _runner(gateway_loop).run("x", cwd=str(tmp_path))
    assert future.polls == 1, "the race this pins was not reached"
    assert result.ok is True and result.text == "the reply" and result.error == ""


def test_the_tasks_own_timeout_still_reads_as_a_timeout(
    gateway_loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    future = _FinishesInTheGap(error=asyncio.TimeoutError())
    _finishing(monkeypatch, future)
    result = _runner(gateway_loop).run("x", cwd=str(tmp_path), timeout_s=5.0)
    assert result.ok is False and result.error == "timeout after 5.0s"


def test_without_the_pool_nothing_runs(
    gateway_loop: asyncio.AbstractEventLoop, tmp_path: Path
) -> None:
    """The bound context of a test is the host's own, which offers no turns."""
    assert turn_pool._turns() is None
    result = _runner(gateway_loop).run("x", cwd=str(tmp_path))
    assert result.ok is False and result.error == turn_pool.NO_TURNS_MESSAGE


def test_a_task_with_no_work_dir_never_reaches_the_pool(
    gateway_loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def answer(kwargs: dict) -> Any:
        raise AssertionError("reached the pool")

    turns = _Turns(answer)
    _use(monkeypatch, turns)
    result = _runner(gateway_loop).run("x", cwd=None)
    assert result.ok is False and "work dir" in result.error
    assert turns.calls == []


def test_the_pool_bills_credits_and_no_dollars(gateway_loop: asyncio.AbstractEventLoop) -> None:
    assert _runner(gateway_loop).total_cost_usd() == 0.0


# ── wiring ──────────────────────────────────────────────────────────────────


def test_the_crew_runner_gives_discovery_the_pooled_turn() -> None:
    loop = asyncio.new_event_loop()
    try:
        runner = CrewRunner(SimpleNamespace(loop=loop), {})
        discovery = runner.discovery
        assert isinstance(discovery, turn_pool.PoolTurnRunner)
        assert discovery.agent == turn_pool.DISCOVERY_AGENT
        assert discovery.tools == ("fs_read", "grep")
        assert discovery._loop is loop
    finally:
        loop.close()


def test_discovery_runs_on_the_runners_discovery_turn(tmp_path: Path) -> None:
    calls: list[dict] = []

    class _Discovery:
        def run(self, prompt: str, **kwargs: Any) -> Any:
            calls.append(kwargs)
            return SimpleNamespace(ok=True, text="[]", error="")

    class _Runner:
        discovery = _Discovery()

        def run(self, prompt: str, **kwargs: Any) -> Any:
            raise AssertionError("discovery ran on the member runner")

    surfaces = agent_discovery.discover_surfaces_via_agent(_Runner(), clone=tmp_path)
    assert surfaces == []
    (kwargs,) = calls
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["allowed_tools"] == ["Read", "Grep"]
