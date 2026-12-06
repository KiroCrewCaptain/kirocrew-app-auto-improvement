"""An app update re-imports the runner while the old run's thread keeps going.

The thread of a run outlives the module that started it, and the re-imported module has an empty
``_LIVE_RUNS``. The in-flight record then names this process but no run of the new module, which
``_in_flight_writer_alive`` reads as a run a restart cut off. These tests drive the real
supervisor through that reload and check what the person is told, and what the new supervisor
rewrites, while the old run is still alive.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from kiro_crew import platform_compat
from auto_improvement.backend import runner as R
from auto_improvement.backend import store
from test_runner import _FakeStats, _join, _tiny_repo


class _ParkedDriver:
    def __init__(self, release: threading.Event) -> None:
        self._release = release

    def run(self, **_kw: Any) -> Any:
        if not self._release.wait(timeout=60.0):
            raise AssertionError("the test never released the run")
        return _FakeStats()

    def request_stop(self) -> None:
        """The stop lands between candidates, so the run keeps going."""


def _reimported_runner(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A second copy of the runner module, as an app update's re-import loads it: its own
    ``_LIVE_RUNS`` and ``RunSupervisor``, while the old run keeps the copy it started on."""
    name = "auto_improvement.backend._runner_after_an_update"
    spec = importlib.util.spec_from_file_location(name, R.__file__)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def _reload_with_a_live_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[R.RunSupervisor, Any, threading.Event]:
    release = threading.Event()
    clone = _tiny_repo(tmp_path / "clone")
    old = R.RunSupervisor()
    monkeypatch.setattr(old, "_build_driver", lambda _cfg: _ParkedDriver(release))
    old.start({"clone": str(clone)})
    return old, _reimported_runner(monkeypatch).RunSupervisor(), release


def test_a_run_whose_thread_is_alive_after_a_reload_is_not_reported_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new, release = _reload_with_a_live_run(tmp_path, monkeypatch)
    try:
        seen = new.status()
        assert seen["status"] == R.STATUS_RUNNING, seen
        assert seen["error"] == ""
    finally:
        release.set()
        _join(old)


def test_the_new_supervisor_does_not_overwrite_the_live_runs_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new, release = _reload_with_a_live_run(tmp_path, monkeypatch)
    try:
        new.status()
        record = store.read_json(R._terminal_record_path(), {})
        assert record.get("in_flight") is True, record
        assert record.get("status") != R.STATUS_ERROR
    finally:
        release.set()
        _join(old)


def test_the_new_supervisor_refuses_a_second_run_beside_the_live_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new, release = _reload_with_a_live_run(tmp_path, monkeypatch)
    monkeypatch.setattr(new, "_build_driver", lambda _cfg: _ParkedDriver(release))
    try:
        with pytest.raises(RuntimeError, match="already active"):
            new.start({"clone": str(tmp_path / "clone")})
    finally:
        release.set()
        _join(old)
        _join(new)


def test_the_new_supervisor_refuses_a_run_beside_a_live_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A calibration of the earlier load still owns the clone and the ruler."""
    release = threading.Event()
    old = R.RunSupervisor()

    def _parked_calibration(_config: dict[str, Any]) -> None:
        if not release.wait(timeout=60.0):
            raise AssertionError("the test never released the calibration")

    monkeypatch.setattr(old, "_calibrate_loop", _parked_calibration)
    old.calibrate({})
    new = _reimported_runner(monkeypatch).RunSupervisor()
    monkeypatch.setattr(new, "_build_driver", lambda _cfg: _ParkedDriver(release))
    try:
        with pytest.raises(RuntimeError, match="already active"):
            new.start({"clone": str(_tiny_repo(tmp_path / "clone"))})
        with pytest.raises(RuntimeError, match="already active"):
            new.calibrate({})
    finally:
        release.set()
        _join(old)
        _join(new)


def test_the_new_supervisor_follows_the_run_to_its_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new, release = _reload_with_a_live_run(tmp_path, monkeypatch)
    assert new.status()["status"] == R.STATUS_RUNNING
    release.set()
    _join(old)
    assert new.status()["status"] == R.STATUS_DONE


def test_a_record_with_no_thread_behind_it_is_still_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guarded sibling: a restart that left no thread reads as interrupted, as before."""
    old, _new, release = _reload_with_a_live_run(tmp_path, monkeypatch)
    in_flight = store.read_json(R._terminal_record_path(), {})
    release.set()
    _join(old)
    store.write_json_atomic(R._terminal_record_path(), in_flight)
    assert R.RunSupervisor().status()["error"] == R.INTERRUPTED_BY_RESTART


def test_a_record_an_in_place_restart_left_stays_interrupted_beside_another_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-app restart keeps the PID, so a record it cut off in one repository names this
    process. A run of another repository started after it has a live thread, but not that run's:
    the record still reads as a run a restart cut off, and is saved as one."""
    # Where the host cannot read a start identity, a record of this PID reads as alive whatever
    # the image; the exec case needs the two compared, so every process reads the same one.
    monkeypatch.setattr(platform_compat, "get_process_start_id", lambda _pid: "4242")
    repo_a = {"target_display": "owner/repo-a", "branch": "main"}
    store.write_json_atomic(store.config_path(), repo_a)
    before_the_exec = R.RunSupervisor()
    before_the_exec._state = R.RunState(
        status=R.STATUS_RUNNING, run_id="run-before-the-exec", started_at=time.time()
    )
    before_the_exec._persist_terminal_state(in_flight=True)
    stale = store.read_json(R._terminal_record_path(), {})
    assert stale.get("in_flight") is True, stale

    store.write_json_atomic(
        store.config_path(), {"target_display": "owner/repo-b", "branch": "main"}
    )
    release = threading.Event()
    other = R.RunSupervisor()
    monkeypatch.setattr(other, "_build_driver", lambda _cfg: _ParkedDriver(release))
    other.start({"clone": str(_tiny_repo(tmp_path / "clone"))})
    try:
        assert R._in_flight_writer_alive(stale) is False
        store.write_json_atomic(store.config_path(), repo_a)
        seen = R.RunSupervisor().status()
        on_disk = store.read_json(R._terminal_record_path(), {})
    finally:
        release.set()
        _join(other)
    assert seen["status"] == R.STATUS_ERROR and seen["error"] == R.INTERRUPTED_BY_RESTART, seen
    assert on_disk.get("in_flight") is not True and on_disk.get("status") == R.STATUS_ERROR, on_disk
