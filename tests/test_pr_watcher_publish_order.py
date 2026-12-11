"""A watcher's state change and the log line that explains it are published together.

A poller that reads a watcher's new status, verdict or note must find the line saying why.
Each case drives one real publish site on a worker thread, holds that site's line inside the
redactor, and reads the registry from the test thread while the line is held. A structural
case pins that every line reaching the ring went through the one scan.
"""

from __future__ import annotations

import ast
import threading
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from auto_improvement.backend import pr_checks
from auto_improvement.backend import pr_watchers as W
from kiro_crew.testing.wait import default_timeout

FP = "fp1"
PR = "https://github.com/o/r/pull/1"

Prepare = Callable[[W.PRWatcherRegistry, W.WatcherState, pytest.MonkeyPatch], Callable[[], Any]]


class _HeldRedactor:
    """Stands in for ``_redact``: holds the first line that starts with ``prefix``."""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, text: str) -> str:
        if text.startswith(self.prefix) and not self.entered.is_set():
            self.entered.set()
            self.release.wait(default_timeout())
        return text


@dataclass(frozen=True)
class _Site:
    name: str
    #: The explaining line starts with this; no earlier line on the driven path does.
    prefix: str
    #: Whether the site's state change is visible in a ``status()`` snapshot.
    published: Callable[[dict[str, Any]], bool]
    prepare: Prepare
    isolate_clone: bool = False


def _status_is(status: str) -> Callable[[dict[str, Any]], bool]:
    return lambda snap: snap.get("status") == status


def _pr_status(verdict: str, reason: str) -> dict[str, Any]:
    return {"ok": True, "verdict": verdict, "verdictReason": reason, "checks": {"failing": ["ci"]}}


def _one_pass(status: dict[str, Any]) -> Prepare:
    def prepare(reg: W.PRWatcherRegistry, st: W.WatcherState, mp: pytest.MonkeyPatch) -> Any:
        mp.setattr(reg, "_fetch_status", lambda _st, _loop: status)
        return lambda: reg._nudge_loop(st, "", threading.Event(), None, None)

    return prepare


def _no_runner(reg: W.PRWatcherRegistry, st: W.WatcherState, mp: Any) -> Any:
    def refuse(*_a: Any) -> Any:
        raise RuntimeError("no turn pool")

    mp.setattr(reg, "_make_runner", refuse)
    return lambda: reg._run_watcher(st, threading.Event(), None)


def _clone_refused(reg: W.PRWatcherRegistry, st: W.WatcherState, mp: Any) -> Any:
    mp.setattr(W, "setup_isolated_clone", lambda *_a, **_k: ("", "disk full"))
    return lambda: reg._ensure_clone(st, "shared-clone", {})


def _post_turn_pin_failed(reg: W.PRWatcherRegistry, st: W.WatcherState, mp: Any) -> Any:
    def unpinnable(*_a: Any) -> bool:
        raise W.GitSafetyError("unsafe attributes pin")

    mp.setattr(reg, "_steps", lambda _clone: None)
    mp.setattr(reg, "_verify_isolation", unpinnable)
    result = SimpleNamespace(ok=True, text="done", error="")
    runner = SimpleNamespace(run=lambda *_a, **_k: result)
    status = _pr_status(pr_checks.VERDICT_PROGRESS, "failing checks: ci")
    return lambda: reg._run_agent_pass(st, "clone-dir", status, runner, 1)


def _distrusted(reg: W.PRWatcherRegistry, st: W.WatcherState, _mp: Any) -> Any:
    return lambda: reg._distrust(st, "pre-turn git safety pin failed: planted hook")


def _origin_re_pointed(reg: W.PRWatcherRegistry, st: W.WatcherState, mp: Any) -> Any:
    live = ["https://example.invalid/x/y.git"]
    mp.setattr(W, "assert_origin_neutralized", lambda _clone: (False, live))
    mp.setattr(W, "neutralize_origin", lambda _clone: None)
    return lambda: reg._verify_isolation(st, "clone-dir")


def _agent_pass(run: Callable[..., Any]) -> Prepare:
    def prepare(reg: W.PRWatcherRegistry, st: W.WatcherState, mp: pytest.MonkeyPatch) -> Any:
        # Durability is a separate question with its own tests; this pass has no clone.
        mp.setattr(reg, "_retain_if_work_is_undurable", lambda *_a: None)
        status = _pr_status(pr_checks.VERDICT_PROGRESS, "failing checks: ci")
        return lambda: reg._run_agent_pass(st, "", status, SimpleNamespace(run=run), 1)

    return prepare


def _raises(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError("kaboom")


def _fails(*_a: Any, **_k: Any) -> Any:
    return SimpleNamespace(ok=False, error="stub failure", text="")


TERMINAL = (
    _Site("runner-unavailable", "runner unavailable", _status_is(W.STATUS_ERROR), _no_runner),
    _Site(
        "clone-refused",
        "isolated clone unavailable",
        _status_is(W.STATUS_ERROR),
        _clone_refused,
        isolate_clone=True,
    ),
    _Site(
        "ready",
        "READY",
        _status_is(W.STATUS_READY),
        _one_pass(_pr_status(pr_checks.VERDICT_READY, "checks green")),
    ),
    _Site(
        "blocked",
        "BLOCKED",
        _status_is(W.STATUS_BLOCKED),
        _one_pass(_pr_status(pr_checks.VERDICT_BLOCKED, "pull request was closed")),
    ),
    _Site(
        "exhausted",
        "EXHAUSTED",
        _status_is(W.STATUS_EXHAUSTED),
        _one_pass({"ok": False, "error": "provider down"}),
    ),
    _Site(
        "post-turn-pin",
        "post-turn git safety pin failed",
        _status_is(W.STATUS_ERROR),
        _post_turn_pin_failed,
        isolate_clone=True,
    ),
    _Site("distrusted", "pre-turn git safety pin failed", _status_is(W.STATUS_ERROR), _distrusted),
    _Site("origin-re-pointed", "origin re-pointed", _status_is(W.STATUS_ERROR), _origin_re_pointed),
)

NOTES = (
    _Site(
        "verdict",
        "pass 1/1:",
        lambda snap: snap.get("verdict") == pr_checks.VERDICT_READY,
        _one_pass(_pr_status(pr_checks.VERDICT_READY, "checks green")),
    ),
    _Site(
        "agent-error",
        "agent error",
        lambda snap: str(snap.get("lastNote", "")).startswith("agent error"),
        _agent_pass(_raises),
    ),
    _Site(
        "agent-failed",
        "agent pass failed",
        lambda snap: str(snap.get("lastNote", "")).startswith("agent pass failed"),
        _agent_pass(_fails),
    ),
)


def _read(reg: W.PRWatcherRegistry) -> dict[str, Any]:
    log = reg.get_log(FP)
    snap = dict(reg.status(FP) or {})
    snap["status"] = log["status"]
    snap["lines"] = [line["text"] for line in log["lines"]]
    return snap


def _held_then_released(
    site: _Site, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The registry as a reader sees it while the site's line is held, then after."""
    reg = W.PRWatcherRegistry(
        autostart=False, isolate_clone=site.isolate_clone, clones_root=str(tmp_path)
    )
    st = W.WatcherState(fp=FP, pr=PR, max_nudges=1, interval_s=0.0)
    with reg._lock:
        reg._watchers[FP] = st
    run = site.prepare(reg, st, monkeypatch)
    held = _HeldRedactor(site.prefix)
    monkeypatch.setattr(W, "_redact", held)
    worker = threading.Thread(target=run, name=f"publish-{site.name}", daemon=True)
    worker.start()
    try:
        assert held.entered.wait(default_timeout()), f"{site.name}: the line never reached the scan"
        # Checked BEFORE any read: a scan under the lock would block the reads below.
        lock_free = reg._lock.acquire(blocking=False)
        if lock_free:
            reg._lock.release()
        assert lock_free, f"{site.name}: the line was scanned under the lock"
        during = _read(reg)
    finally:
        held.release.set()
        worker.join(default_timeout())
    assert not worker.is_alive(), f"{site.name}: the publish never finished"
    return during, _read(reg)


def _assert_published_together(
    site: _Site, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    during, after = _held_then_released(site, monkeypatch, tmp_path)
    assert not site.published(during), f"{site.name}: the change was readable before its line"
    assert not any(text.startswith(site.prefix) for text in during["lines"])
    assert site.published(after), after
    assert sum(text.startswith(site.prefix) for text in after["lines"]) == 1, after["lines"]


@pytest.mark.parametrize("site", TERMINAL, ids=lambda site: site.name)
def test_a_terminal_status_is_never_read_without_the_line_that_explains_it(
    site: _Site, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A poller stops at a terminal status, so the line saying why must already be there."""
    _assert_published_together(site, monkeypatch, tmp_path)


@pytest.mark.parametrize("site", NOTES, ids=lambda site: site.name)
def test_a_note_or_verdict_is_never_read_without_the_line_that_explains_it(
    site: _Site, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _assert_published_together(site, monkeypatch, tmp_path)


def test_a_line_written_with_a_change_takes_its_timestamp_and_counts_once() -> None:
    ticks = iter([1.0, 2.0, 3.0])
    reg = W.PRWatcherRegistry(autostart=False, isolate_clone=False, clock=lambda: next(ticks))
    st = W.WatcherState(fp=FP, pr=PR)
    reg._log(st, "stage", "first")
    reg._set(st, status=W.STATUS_ERROR, note="stopped", line=("error", "second"))
    reg._set(st, note="later", line=("stage", "   "))
    assert [(line["ts"], line["kind"], line["text"]) for line in st.log] == [
        (1.0, "stage", "first"),
        (2.0, "error", "second"),
    ]
    assert st.log_total == 2
    assert (st.status, st.last_note, st.updated_at) == (W.STATUS_ERROR, "later", 3.0)


# The ring's one writer, and what it is handed.

_RING_WRITER = "WatcherState.append_line"
_LINE_WRITERS = {"PRWatcherRegistry._set", "PRWatcherRegistry._log"}


def _calls_by_owner(tree: ast.Module) -> list[tuple[str, ast.Call]]:
    """Every call in the module, with the dotted class/function path that contains it."""
    found: list[tuple[str, ast.Call]] = []

    def visit(node: ast.AST, owner: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = owner
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = f"{owner}.{child.name}" if owner else child.name
            if isinstance(child, ast.Call):
                found.append((owner or "<module>", child))
            visit(child, inner)

    visit(tree, "")
    return found


def _function(tree: ast.Module, dotted: str) -> ast.FunctionDef:
    cls_name, fn_name = dotted.split(".")
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == fn_name:
                    return item
    raise AssertionError(f"{dotted} is not defined in pr_watchers.py")


def _is_log_entry_call(value: ast.expr) -> bool:
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "_log_entry"
    )


def _from_log_entry(value: ast.expr | None) -> bool:
    """A ``_log_entry(...)`` call, or a conditional whose branches are that call or ``None``."""
    if value is None:
        return False
    if isinstance(value, ast.IfExp):
        branches = (value.body, value.orelse)
        is_none = [isinstance(b, ast.Constant) and b.value is None for b in branches]
        return any(_is_log_entry_call(b) for b in branches) and all(
            _is_log_entry_call(b) or none for b, none in zip(branches, is_none)
        )
    return _is_log_entry_call(value)


def _bound_only_from_log_entry(fn: ast.FunctionDef, name: str) -> bool:
    """Whether every binding of ``name`` in ``fn`` is an assignment from ``_log_entry(...)``."""
    params = {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
    if name in params:
        return False
    stores = [
        node
        for node in ast.walk(fn)
        if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Store)
    ]
    plain = [
        node
        for node in ast.walk(fn)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == name
    ]
    every_one = len(stores) == len(plain)
    return bool(plain) and every_one and all(_from_log_entry(a.value) for a in plain)


def test_the_ring_has_one_writer_and_every_line_it_gets_was_scanned() -> None:
    """Structural: (i) only ``WatcherState.append_line`` appends to a ring; (ii) only ``_set``
    and ``_log`` call it; (iii) each hands it a name bound from ``_log_entry(...)`` in the same
    function, the one place a line is redacted. Together they keep every line served by
    ``GET /watchers/{fp}/log`` scanned, as the single ``_log`` sink did."""
    tree = ast.parse(Path(W.__file__).read_text(encoding="utf-8"))
    calls = _calls_by_owner(tree)

    ring_appends = {
        owner
        for owner, call in calls
        if isinstance(call.func, ast.Attribute)
        and call.func.attr == "append"
        and isinstance(call.func.value, ast.Attribute)
        and call.func.value.attr == "log"
    }
    assert ring_appends == {_RING_WRITER}, f"a ring is appended to outside it: {ring_appends}"

    writers = [(o, call) for o, call in calls if getattr(call.func, "attr", "") == "append_line"]
    assert {owner for owner, _call in writers} == _LINE_WRITERS, writers

    for owner, call in writers:
        assert call.args and isinstance(call.args[0], ast.Name), f"{owner}: not a bound name"
        name = call.args[0].id
        scanned = _bound_only_from_log_entry(_function(tree, owner), name)
        assert scanned, f"{owner} appends {name!r}, which is not bound from _log_entry(...) alone"
