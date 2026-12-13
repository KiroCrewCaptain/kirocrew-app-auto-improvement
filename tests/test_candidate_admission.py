"""The opt-in evidence checker is consulted on both keep paths before anything is committed.

From App Kit level 94 the checker runs through the backend SDK's ``run_sandboxed_async``
with ``hide_kiro_home=True`` beside ``hide_data_home``; below that level its spawn is the one
it was, the private sandbox pair with ``write_protected_targets()``. Most cases here run on
a level 94 gateway; the ``below_level_94`` ones pin the older spawn, argument for argument.
Every spawn stand-in takes the parameters of the name it replaces, with no catch-all.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import io
import json
import logging
import os
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from kiro_crew.testing.ids import UNALLOCATABLE_PID

from driver_family import patch_family
from auto_improvement.backend import _host
from auto_improvement.profiles.github_repo import profile as prof
from auto_improvement.spine import candidate_admission as A
from auto_improvement.spine import driver as D
from auto_improvement.spine import ledger as L
from auto_improvement.spine.contracts import BugGateResult, Candidate, Proposal
from auto_improvement.spine.driver_git import _git
from auto_improvement.spine.keeper import KEPT

_CHECKER = """\
import hashlib, json, os, sys
if "GITHUB_TOKEN" in os.environ:
    sys.exit(9)
raw = sys.stdin.buffer.read()
mode = sys.argv[1]
if mode.startswith("writes_"):
    open(os.path.join(sys.argv[2], "report.txt"), "w").close()
    mode = mode.removeprefix("writes_")
if mode.startswith("corrupts_"):
    with open(os.path.join(sys.argv[2], ".git", "index"), "wb") as index:
        index.write(b"garbage")
    mode = mode.removeprefix("corrupts_")
answer = {"request_sha256": hashlib.sha256(raw).hexdigest(), "status": "admitted"}
if mode == "rejected":
    answer["status"] = "rejected"
elif mode == "cached":
    answer["request_sha256"] = "0" * 64
elif mode == "bad_json":
    answer = "not an object"
elif mode == "oversize":
    answer["padding"] = "x" * 70000
elif mode == "nonzero":
    sys.exit(3)
elif mode == "deep":
    sys.stdout.write("[" * 60000)
    sys.exit(0)
elif mode == "loud":
    sys.stderr.write("e" * 200000)
    sys.stderr.flush()
print(json.dumps(answer))
"""


_IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false")


class ReachedCommit(Exception):
    """The candidate got as far as the provisional commit."""


# ── the spawn stand-ins ─────────────────────────────────────────────────────


def _at_level(monkeypatch, level: int) -> None:
    """A gateway whose backend SDK reports *level*."""
    monkeypatch.setattr(_host, "sdk_seam_level", lambda: level)


def _sdk_stand_in(calls: list[dict], answer):
    """``run_sandboxed_async`` as the pinned SDK (App Kit level 94) takes it, parameter for
    parameter and with no catch-all, so a keyword it does not know fails here as it would
    there: record every argument of each call, then let ``answer(argv, call)`` run it."""

    async def run_sandboxed_async(
        argv: list[str],
        *,
        mode: str = "standard",
        env: dict[str, str] | None = None,
        strip_python_env: bool = False,
        input: bytes | None = None,
        timeout: float | None = None,
        cwd: str | None = None,
        max_output_bytes: int | None = None,
        extra_hidden_dirs: Iterable[str | os.PathLike[str]] = (),
        hide_data_home_secrets: bool = False,
        hide_data_home: object = False,
        hide_kiro_home: bool = False,
        reap_group: bool = False,
    ) -> subprocess.CompletedProcess[bytes]:
        call = {
            "mode": mode,
            "env": env,
            "strip_python_env": strip_python_env,
            "input": input,
            "timeout": timeout,
            "cwd": cwd,
            "max_output_bytes": max_output_bytes,
            "extra_hidden_dirs": extra_hidden_dirs,
            "hide_data_home_secrets": hide_data_home_secrets,
            "hide_data_home": hide_data_home,
            "hide_kiro_home": hide_kiro_home,
            "reap_group": reap_group,
        }
        calls.append(call)
        return await answer(list(argv), call)

    return run_sandboxed_async


async def _never(argv: list[str], call: dict) -> subprocess.CompletedProcess[bytes]:
    raise AssertionError("the backend SDK ran the checker")


def _private_pair(monkeypatch, tmp_path: Path, popen=None) -> SimpleNamespace:
    """The checker's spawn below App Kit level 94, recorded: ``sandboxed_spawn_argv`` and
    ``popen_limited`` as the pinned host takes them, parameter for parameter, with the
    ``subprocess.Popen`` keywords ``popen_limited`` passes on named one by one, so a keyword
    the old call did not pass fails here. The sandbox is not the subject: the argv runs
    unwrapped (or through *popen*), with a credential-shaped name in the environment the
    spawn hands back."""
    seen = SimpleNamespace(spawn=[], popen=[], cleanup=tmp_path / "launcher-cleanup")

    def sandboxed_spawn_argv(
        argv: list[str],
        mode: str = "standard",
        *,
        env: dict[str, str] | None = None,
        strip_python_env: bool = False,
        extra_hidden_dirs: tuple[str, ...] = (),
        extra_visible_dirs: tuple[str, ...] = (),
        extra_private_dirs: tuple[str, ...] = (),
        extra_private_dir_ids: tuple[tuple[str, int, int], ...] = (),
        extra_readonly_windows: tuple[str, ...] = (),
        extra_expose_files: tuple[str, ...] = (),
        extra_writable_dirs: tuple[str, ...] = (),
        first_party_fixed_argv: bool = False,
        is_kiro_cli: bool | None = None,
        keep_session_services: bool = False,
    ) -> tuple[list[str], dict[str, str], str | None]:
        seen.spawn.append(
            {
                "argv": argv,
                "mode": mode,
                "env": env,
                "strip_python_env": strip_python_env,
                "extra_hidden_dirs": extra_hidden_dirs,
                "extra_visible_dirs": extra_visible_dirs,
                "extra_private_dirs": extra_private_dirs,
                "extra_private_dir_ids": extra_private_dir_ids,
                "extra_readonly_windows": extra_readonly_windows,
                "extra_expose_files": extra_expose_files,
                "extra_writable_dirs": extra_writable_dirs,
                "first_party_fixed_argv": first_party_fixed_argv,
                "is_kiro_cli": is_kiro_cli,
                "keep_session_services": keep_session_services,
            }
        )
        seen.cleanup.touch()
        return list(argv), {"PATH": "/usr/bin:/bin", "GITHUB_TOKEN": "t"}, str(seen.cleanup)

    def popen_limited(
        argv,
        *,
        profile: str = "tool",
        abort_retry=None,
        stdin=None,
        stdout=None,
        stderr=None,
        cwd=None,
        env=None,
        start_new_session: bool = False,
    ):
        keywords = {
            "stdin": stdin,
            "stdout": stdout,
            "stderr": stderr,
            "cwd": cwd,
            "env": env,
            "start_new_session": start_new_session,
        }
        seen.popen.append(
            {"argv": argv, "profile": profile, "abort_retry": abort_retry, **keywords}
        )
        return (popen or subprocess.Popen)(list(argv), **keywords)

    monkeypatch.setattr(A, "sandboxed_spawn_argv", sandboxed_spawn_argv)
    monkeypatch.setattr(A, "popen_limited", popen_limited)
    return seen


class _Stdin(io.BytesIO):
    """A checker's stdin that keeps what was written after it is closed."""

    def close(self) -> None:
        self.request = self.getvalue()
        super().close()


def _fake_checker(monkeypatch, events: list[str], *, exits: bool, on_exit=None) -> None:
    """Stand in for the SDK's run of the checker: record when it ends, is killed and is
    reaped, in the order ``run_sandboxed_async`` does each with ``reap_group=True``, all
    before the call returns."""

    async def answer(argv: list[str], call: dict) -> subprocess.CompletedProcess[bytes]:
        assert call["reap_group"] is True and call["timeout"] == A.TIMEOUT_S
        if not exits:
            events.extend(["timed out", "group killed", "reaped"])
            raise subprocess.TimeoutExpired(argv, call["timeout"])
        out = io.BytesIO()
        if on_exit is not None:
            on_exit(call["input"], out)
        events.extend(["exited", "reaped", "group killed"])
        return subprocess.CompletedProcess(argv, 0, out.getvalue(), b"")

    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in([], answer))


def _fake_private_checker(
    monkeypatch, tmp_path: Path, events: list[str], *, exits: bool, on_exit=None
) -> None:
    """Stand in for the checker process below App Kit level 94: record when it ends, is
    killed and is reaped."""

    class Proc:
        pid = UNALLOCATABLE_PID
        returncode = None

        def __init__(self, argv, *, stdin, stdout, stderr, cwd, env, start_new_session):
            self.start_new_session, self.out, self.stdin = start_new_session, stdout, _Stdin()

        def wait(self, timeout=None):
            events.append("reaped")
            self.returncode = 0 if exits else -9
            return self.returncode

    def exited(proc, seconds):
        assert seconds == A.TIMEOUT_S and proc.start_new_session is True
        events.append("exited" if exits else "timed out")
        if exits and on_exit is not None:
            on_exit(proc.stdin.request, proc.out)
        return exits

    _private_pair(monkeypatch, tmp_path, popen=Proc)
    monkeypatch.setattr(A, "_exited_unreaped", exited)
    monkeypatch.setattr(A, "kill_popen_tree", lambda proc: events.append("group killed"))
    monkeypatch.setattr(A, "pgroup_exists", lambda pgid: False)


def _admit(request: bytes, stdout) -> None:
    digest = hashlib.sha256(request).hexdigest()
    stdout.write(json.dumps({"request_sha256": digest, "status": "admitted"}).encode())


def _record_order(monkeypatch, driver: D.Driver, events: list[str]) -> None:
    reads = A._clone_state

    def read_clone(d):
        events.append("clone read")
        return reads(d)

    monkeypatch.setattr(A, "_clone_state", read_clone)
    monkeypatch.setattr(
        driver, "_retire_if_unsafe", Mock(side_effect=lambda stage: events.append("probe"))
    )


@pytest.fixture
def spawns(monkeypatch) -> list[dict]:
    """Record each SDK run request and run the checker unwrapped, on a gateway at App Kit
    level 94 (the sandbox and the group kill are not the subject here:
    ``tests/test_candidate_admission_reap.py`` runs them for real). Each pipe is capped as
    the SDK caps it. A credential-shaped name in this process's environment must not reach
    the checker, which exits 9 on one."""
    calls: list[dict] = []

    async def unwrapped(argv: list[str], call: dict) -> subprocess.CompletedProcess[bytes]:
        prefix = list(A.STDERR_TO_NULL)
        assert argv[: len(prefix)] == prefix
        # The shell is what keeps standard error out of the pipes. The checker never runs
        # on Windows (parse_command refuses), which has no such shell, so there the rest of
        # the argv runs alone.
        run = argv if os.name == "posix" else argv[len(prefix) :]
        proc = await asyncio.create_subprocess_exec(
            *run,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=call["cwd"],
            env=call["env"],
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(call["input"]), call["timeout"])
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise subprocess.TimeoutExpired(argv, call["timeout"]) from None
        cap = call["max_output_bytes"]
        if len(out) > cap or len(err) > cap:
            raise A.OutputLimitExceeded(argv, cap, out[:cap], err[:cap])
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)

    _at_level(monkeypatch, _host.HIDE_KIRO_HOME_LEVEL)
    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in(calls, unwrapped))
    monkeypatch.setattr(A, "write_protected_targets_beside", lambda data_home: ("/masked",))
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    return calls


@pytest.fixture
def before_94(tmp_path, monkeypatch) -> SimpleNamespace:
    """A gateway at App Kit level 93: the checker's spawn is the private pair, recorded,
    with ``write_protected_targets()`` standing in as ``("/masked",)``. The SDK's run, the
    folders made before its spawn and its mask are recorded too, and must not be reached."""
    _at_level(monkeypatch, _host.HIDE_KIRO_HOME_LEVEL - 1)
    seen = _private_pair(monkeypatch, tmp_path)
    seen.sdk = []
    seen.made = Mock()
    seen.beside = Mock()
    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in(seen.sdk, _never))
    monkeypatch.setattr(A, "make_write_protected_folders", seen.made)
    monkeypatch.setattr(A, "write_protected_targets_beside", seen.beside)
    monkeypatch.setattr(A, "write_protected_targets", lambda: ("/masked",))
    return seen


def _driver(tmp_path: Path, monkeypatch, mode: str | None) -> tuple[D.Driver, Proposal]:
    clone = tmp_path / "clone"
    clone.mkdir()
    _git(["init", "-q", "-b", "feature/x"], clone)
    _git(["commit", "-q", "--allow-empty", "-m", "base"], clone, config=_IDENTITY)
    script = tmp_path / "checker.py"
    script.write_text(_CHECKER, encoding="utf-8")
    driver = D.Driver.__new__(D.Driver)
    driver.clone = clone
    driver.branch = "feature/x"
    driver.profile = SimpleNamespace(
        id="p", ruler=SimpleNamespace(primary_name="m", direction="minimize")
    )
    driver.candidate_admission = (
        None if mode is None else (sys.executable, "-I", str(script), mode, str(clone))
    )
    monkeypatch.setattr(driver, "head_sha", Mock(return_value="b" * 40))
    driver.stats = D.Stats()
    driver.ledger = L.Ledger(tmp_path / "ledger.jsonl")
    driver.log = logging.getLogger(__name__)
    driver.archive = Mock()
    monkeypatch.setattr(driver, "measurer", SimpleNamespace(reps=1), raising=False)
    monkeypatch.setattr(driver, "_publishing_is_halted", Mock(return_value=False))
    monkeypatch.setattr(driver, "_retire_if_unsafe", Mock(return_value=False))
    monkeypatch.setattr(driver, "_reset_provisional", Mock(return_value=True))
    monkeypatch.setattr(driver, "_commit_winner_provisional", Mock(side_effect=ReachedCommit))
    monkeypatch.setattr(driver, "_commit_bug_winner_provisional", Mock(side_effect=ReachedCommit))
    patch_family(monkeypatch, "_git", Mock(return_value=SimpleNamespace(stdout="b" * 40)))
    winner = Proposal("c1", Candidate("perf", "mod::fn"), tmp_path, "b", "d", "diff")
    return driver, winner


def _keep(driver: D.Driver, winner: Proposal, track: str) -> None:
    winner.candidate.kind = track
    if track == "perf":
        verdict = SimpleNamespace(keep=True, winner=winner, reason="win", measurement=None)
        driver._apply_verdict(1, "b" * 40, verdict, [(winner, KEPT, None)], 1, {})
    else:
        driver._apply_bug_winner(1, winner, BugGateResult(passed=True, reason="bug_filed"))


def _tip(driver: D.Driver) -> str:
    return _git(["rev-parse", "refs/heads/feature/x"], driver.clone).stdout.strip()


def _note(driver: D.Driver, winner: Proposal) -> tuple[str, str]:
    row = driver.ledger._seen[L.fingerprint(kind=winner.candidate.kind, target="mod::fn")]
    return row.status, row.note


@pytest.mark.parametrize("track", ["perf", "bug"])
def test_unset_keeps_both_tracks_as_today(tmp_path, monkeypatch, spawns, track):
    driver, winner = _driver(tmp_path, monkeypatch, None)
    with pytest.raises(ReachedCommit):
        _keep(driver, winner, track)
    assert spawns == []


@pytest.mark.parametrize("track", ["perf", "bug"])
def test_an_admitted_candidate_reaches_the_commit_through_the_strict_sandbox(
    tmp_path, monkeypatch, spawns, track
):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    with pytest.raises(ReachedCommit):
        _keep(driver, winner, track)
    [call] = spawns
    assert "GITHUB_TOKEN" not in call["env"]
    assert json.loads(call["input"])["candidate_id"] == "c1"
    assert call == {
        "mode": "strict",
        "env": A.strip_credential_env(dict(os.environ)),
        "strip_python_env": False,
        "input": call["input"],
        "timeout": A.TIMEOUT_S,
        "cwd": str(Path(sys.executable).parent),
        "max_output_bytes": A.MAX_RESPONSE_BYTES + 1,
        "extra_hidden_dirs": ("/masked",),
        "hide_data_home_secrets": False,
        "hide_data_home": _host.bound(),
        "hide_kiro_home": True,
        "reap_group": True,
    }


@pytest.mark.parametrize("track", ["perf", "bug"])
@pytest.mark.parametrize(
    ("mode", "why"),
    [
        ("rejected", "rejected"),
        ("cached", "invalid response"),
        ("bad_json", "invalid response"),
        ("oversize", "invalid response"),
        ("nonzero", "exit 3"),
        ("deep", "invalid response"),
    ],
)
def test_a_refusal_never_reaches_the_commit(tmp_path, monkeypatch, spawns, track, mode, why):
    driver, winner = _driver(tmp_path, monkeypatch, mode)
    _keep(driver, winner, track)
    cast(Mock, driver._commit_winner_provisional).assert_not_called()
    cast(Mock, driver._commit_bug_winner_provisional).assert_not_called()
    assert (driver.stats.kept, driver.stats.not_kept) == (0, 1)
    assert _note(driver, winner) == (L.STATUS_FAILED_VERIFY, f"candidate admission refused: {why}")


@pytest.mark.parametrize("track", ["perf", "bug"])
def test_a_refused_winner_is_archived_as_failed_verify(tmp_path, monkeypatch, spawns, track):
    driver, winner = _driver(tmp_path, monkeypatch, "rejected")
    _keep(driver, winner, track)
    row = cast(Mock, driver.archive.append_row).call_args.args[0]
    detail = cast(Mock, driver.archive.save_candidate).call_args.kwargs["detail"]
    assert row["status"] == detail["status"] == L.STATUS_FAILED_VERIFY


def test_head_moving_during_the_check_refuses(tmp_path, monkeypatch, spawns):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    monkeypatch.setattr(driver, "head_sha", Mock(side_effect=["b" * 40, "c" * 40]))
    assert A.admit_candidate(driver, winner) is False
    assert (
        _note(driver, winner)[1]
        == "candidate admission refused: the clone changed during the check"
    )
    cast(Mock, driver._reset_provisional).assert_called_once_with(_tip(driver))


def test_a_branch_moved_during_the_check_refuses(tmp_path, monkeypatch, spawns):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    tip = _tip(driver)

    def commit_then_admit(request, stdout):
        _git(["commit", "-q", "--allow-empty", "-m", "x"], driver.clone, config=_IDENTITY)
        _admit(request, stdout)

    _fake_checker(monkeypatch, [], exits=True, on_exit=commit_then_admit)
    assert A.admit_candidate(driver, winner) is False
    assert (
        _note(driver, winner)[1]
        == "candidate admission refused: the clone changed during the check"
    )
    cast(Mock, driver._reset_provisional).assert_called_once_with(tip)


@pytest.mark.parametrize("mode", ["writes_admitted", "writes_rejected"])
def test_a_file_written_into_the_clone_refuses_whatever_the_answer(
    tmp_path, monkeypatch, spawns, mode
):
    driver, winner = _driver(tmp_path, monkeypatch, mode)
    assert A.admit_candidate(driver, winner) is False
    assert (
        _note(driver, winner)[1]
        == "candidate admission refused: the clone changed during the check"
    )
    cast(Mock, driver._reset_provisional).assert_called_once_with(_tip(driver))


def test_a_file_left_by_a_refused_check_refuses_the_next_keep(tmp_path, monkeypatch, spawns):
    driver, winner = _driver(tmp_path, monkeypatch, "writes_rejected")
    _keep(driver, winner, "bug")
    script = str(tmp_path / "checker.py")
    driver.candidate_admission = (sys.executable, "-I", script, "admitted", str(driver.clone))
    second = Proposal("c2", Candidate("bug", "mod::other"), tmp_path, "b", "d", "diff")
    _keep(driver, second, "bug")
    cast(Mock, driver._commit_bug_winner_provisional).assert_not_called()
    assert len(spawns) == 1
    row = driver.ledger._seen[L.fingerprint(kind="bug", target="mod::other")]
    assert row.note == "candidate admission refused: the clone has uncommitted changes"


def test_an_unsafe_clone_after_the_check_is_retired_before_any_more_git(
    tmp_path, monkeypatch, spawns
):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")

    def retire(stage):
        driver._repository_retired = True
        return True

    monkeypatch.setattr(driver, "_retire_if_unsafe", Mock(side_effect=retire))
    reads = Mock(side_effect=A._clone_state)
    monkeypatch.setattr(A, "_clone_state", reads)
    second = Proposal("c2", Candidate("bug", "mod::other"), tmp_path, "b", "d", "diff")
    for prop in (winner, second):
        _keep(driver, prop, "bug")
    cast(Mock, driver._commit_bug_winner_provisional).assert_not_called()
    cast(Mock, driver._reset_provisional).assert_not_called()
    cast(Mock, driver._retire_if_unsafe).assert_called_once_with("candidate admission")
    assert reads.call_count == 1
    assert len(spawns) == 1
    assert _note(driver, winner)[1] == (
        "candidate admission refused: the clone's git metadata became unsafe during the check"
    )
    row = driver.ledger._seen[L.fingerprint(kind="bug", target="mod::other")]
    assert row.note == "candidate admission refused: the clone was retired"


def test_a_check_that_leaves_git_unable_to_read_the_clone_refuses(tmp_path, monkeypatch, spawns):
    driver, winner = _driver(tmp_path, monkeypatch, "corrupts_admitted")
    tip = _tip(driver)
    assert A.admit_candidate(driver, winner) is False
    assert (
        _note(driver, winner)[1]
        == "candidate admission refused: the clone changed during the check"
    )
    cast(Mock, driver._reset_provisional).assert_called_once_with(tip)
    second = Proposal("c2", Candidate("perf", "mod::other"), tmp_path, "b", "d", "diff")
    assert A.admit_candidate(driver, second) is False
    assert len(spawns) == 1
    row = driver.ledger._seen[L.fingerprint(kind="perf", target="mod::other")]
    assert row.note == "candidate admission refused: git could not read the clone"


def test_a_checker_that_cannot_run_refuses(tmp_path, monkeypatch, spawns):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    calls: list[dict] = []

    async def no_backend(argv: list[str], call: dict) -> subprocess.CompletedProcess[bytes]:
        raise RuntimeError("no sandbox backend")

    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in(calls, no_backend))
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: could not run"
    assert len(calls) == 1


@pytest.mark.skipif(os.name != "posix", reason="the checker runs on POSIX only")
def test_what_the_checker_writes_to_standard_error_never_changes_its_answer(
    tmp_path, monkeypatch, spawns
):
    """200 KB on standard error, past the cap on each pipe, and the answer still admits:
    standard error goes to the null device, as it did before the SDK ran the checker."""
    driver, winner = _driver(tmp_path, monkeypatch, "loud")
    with pytest.raises(ReachedCommit):
        _keep(driver, winner, "perf")


@pytest.mark.skipif(os.name != "posix", reason="the checker runs on POSIX only")
def test_the_stderr_prefix_keeps_the_checkers_output_and_exit_code(tmp_path):
    script = tmp_path / "loud.py"
    script.write_text(
        "import sys\nsys.stderr.write('e' * 200000)\nsys.stdout.write('answer')\nsys.exit(4)\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [*A.STDERR_TO_NULL, sys.executable, "-I", str(script)], capture_output=True, timeout=60
    )
    assert (done.returncode, done.stdout, done.stderr) == (4, b"answer", b"")


def test_output_past_the_cap_refuses_as_an_invalid_response(tmp_path, monkeypatch, spawns):
    """The SDK stops a checker whose stdout passes the cap: no answer is read."""
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")

    async def flooded(argv: list[str], call: dict) -> subprocess.CompletedProcess[bytes]:
        raise A.OutputLimitExceeded(argv, call["max_output_bytes"], b"", b"x")

    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in([], flooded))
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: invalid response"


# ── kiro-cli's own folders (App Kit level 94) ───────────────────────────────


@pytest.mark.parametrize(
    ("level", "spawn"), [(0, "private"), (93, "private"), (94, "sdk"), (95, "sdk")]
)
def test_the_checker_reads_the_level_the_gate_reads(monkeypatch, level, spawn):
    """One level and one reader for both spawns: ``_host.HIDE_KIRO_HOME_LEVEL``, through
    ``_host.sdk_seam_level``; the checker reads no ``SDK_LEVEL`` of its own."""
    assert prof.HIDE_KIRO_HOME_LEVEL == _host.HIDE_KIRO_HOME_LEVEL == 94
    assert "SDK_LEVEL" not in inspect.getsource(A)
    _at_level(monkeypatch, level)
    taken: list[str] = []
    monkeypatch.setattr(A, "_ask_sdk", lambda argv, request: taken.append("sdk") or (0, b""))
    monkeypatch.setattr(
        A, "_ask_private", lambda argv, request: taken.append("private") or (0, b"")
    )
    assert A._ask(("/bin/check",), b"{}") == (0, b"")
    assert taken == [spawn]


def test_from_level_94_the_checker_hides_kiro_clis_folders_too(tmp_path, monkeypatch, spawns):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    private = _private_pair(monkeypatch, tmp_path)
    with pytest.raises(ReachedCommit):
        _keep(driver, winner, "perf")
    (call,) = spawns
    assert call["hide_kiro_home"] is True
    assert call["hide_data_home"] is _host.bound(), "the keyword goes beside hide_data_home"
    assert call["extra_hidden_dirs"] == ("/masked",) and call["reap_group"] is True
    assert call["mode"] == "strict"
    assert private.spawn == [] and private.popen == []


@pytest.mark.parametrize("track", ["perf", "bug"])
def test_below_level_94_the_checker_makes_the_call_it_made_before(
    tmp_path, monkeypatch, before_94, track
):
    """Argument for argument the spawn of the checker before the SDK ran it: the private
    pair, ``strict`` with ``write_protected_targets()``, which hides ``~/.kiro`` whole,
    stdout to a file, standard error to the null device and a session of its own; no
    folder made first, no SDK call and no standard error prefix."""
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    with pytest.raises(ReachedCommit):
        _keep(driver, winner, track)
    argv = list(cast(tuple, driver.candidate_admission))
    assert before_94.spawn == [
        {
            "argv": argv,
            "mode": "strict",
            "env": None,
            "strip_python_env": False,
            "extra_hidden_dirs": ("/masked",),
            "extra_visible_dirs": (),
            "extra_private_dirs": (),
            "extra_private_dir_ids": (),
            "extra_readonly_windows": (),
            "extra_expose_files": (),
            "extra_writable_dirs": (),
            "first_party_fixed_argv": False,
            "is_kiro_cli": None,
            "keep_session_services": False,
        }
    ]
    [popen] = before_94.popen
    stdout = popen.pop("stdout")
    assert stdout is not subprocess.PIPE and hasattr(stdout, "fileno"), "stdout is a file"
    assert popen == {
        "argv": argv,
        "profile": "tool",
        "abort_retry": None,
        "stdin": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "cwd": str(Path(sys.executable).parent),
        "env": {"PATH": "/usr/bin:/bin"},
        "start_new_session": True,
    }
    assert before_94.sdk == []
    before_94.made.assert_not_called()
    before_94.beside.assert_not_called()
    assert not before_94.cleanup.exists()


@pytest.mark.parametrize(
    ("mode", "why"),
    [
        ("rejected", "rejected"),
        ("cached", "invalid response"),
        ("bad_json", "invalid response"),
        ("oversize", "invalid response"),
        ("nonzero", "exit 3"),
        ("deep", "invalid response"),
    ],
)
def test_below_level_94_a_refusal_never_reaches_the_commit(
    tmp_path, monkeypatch, before_94, mode, why
):
    driver, winner = _driver(tmp_path, monkeypatch, mode)
    _keep(driver, winner, "perf")
    cast(Mock, driver._commit_winner_provisional).assert_not_called()
    assert _note(driver, winner) == (L.STATUS_FAILED_VERIFY, f"candidate admission refused: {why}")
    assert len(before_94.spawn) == 1 and before_94.sdk == []


def test_below_level_94_a_checker_that_cannot_run_refuses(tmp_path, monkeypatch, before_94):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")

    def no_backend(argv, *, stdin, stdout, stderr, cwd, env, start_new_session):
        raise RuntimeError("no sandbox backend")

    _private_pair(monkeypatch, tmp_path, popen=no_backend)
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: could not run"
    assert before_94.sdk == []


@pytest.mark.parametrize(
    "refusal",
    [
        lambda: prof.SandboxUnavailableError("kiro home", kind="no_backend", detail="probe"),
        lambda: ValueError("hide_kiro_home=True needs hide_data_home"),
    ],
    ids=["sandbox-unavailable", "value-error"],
)
def test_from_level_94_a_refused_kiro_folder_mask_refuses_the_check(
    tmp_path, monkeypatch, spawns, refusal
):
    """A layout the keyword refuses (a ``KIRO_HOME`` that holds the home folder, say)
    refuses the check; it is never retried with a smaller mask or the older spawn."""
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    private = _private_pair(monkeypatch, tmp_path)

    async def refused(argv: list[str], call: dict) -> subprocess.CompletedProcess[bytes]:
        raise refusal()

    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in(spawns, refused))
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: could not run"
    (call,) = spawns
    assert call["hide_kiro_home"] is True and call["hide_data_home"] is _host.bound()
    assert private.spawn == [] and private.popen == []


@pytest.mark.parametrize("level", [93, 94])
def test_on_windows_a_configured_checker_still_refuses_at_every_level(
    tmp_path, monkeypatch, level
):
    """The checker has no unmasked fallback at either level: where it is not supported a
    configured checker refuses the run before anything is made or started, as before."""
    _at_level(monkeypatch, level)
    private = _private_pair(monkeypatch, tmp_path)
    sdk: list[dict] = []
    made = Mock()
    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in(sdk, _never))
    monkeypatch.setattr(A, "make_write_protected_folders", made)
    monkeypatch.setattr(A, "SUPPORTED", False)
    with pytest.raises(ValueError, match="not supported on Windows"):
        A.parse_command([str(Path(sys.executable).resolve())])
    assert sdk == [] and private.spawn == [] and private.popen == []
    made.assert_not_called()


def test_the_stand_ins_take_exactly_what_the_pinned_host_takes(tmp_path, monkeypatch):
    """Each stand-in takes the parameters of the name it replaces (name, kind and default)
    and no catch-all, so a keyword the host does not know fails here as it would there.
    ``popen_limited`` passes its ``subprocess.Popen`` keywords on unnamed; its stand-in
    names the six the older spawn passes, each with ``Popen``'s own default."""
    if _host.sdk_seam_level() < _host.HIDE_KIRO_HOME_LEVEL:
        pytest.skip("the pinned Kiro Crew predates hide_kiro_home (App Kit level 94)")

    def shape(fn) -> list[tuple]:
        return [(p.name, p.kind, p.default) for p in inspect.signature(fn).parameters.values()]

    real_run = A.run_sandboxed_async
    real_spawn, real_popen = A.sandboxed_spawn_argv, A.popen_limited
    assert shape(_sdk_stand_in([], _never)) == shape(real_run)
    _private_pair(monkeypatch, tmp_path)
    assert shape(A.sandboxed_spawn_argv) == shape(real_spawn)
    named = [p for p in shape(real_popen) if p[1] is not inspect.Parameter.VAR_KEYWORD]
    assert len(named) == len(shape(real_popen)) - 1, "popen_limited passes Popen keywords on"
    stand_in = shape(A.popen_limited)
    assert stand_in[: len(named)] == named
    popen = inspect.signature(subprocess.Popen).parameters
    for name, kind, default in stand_in[len(named) :]:
        assert kind is inspect.Parameter.KEYWORD_ONLY and default == popen[name].default, name


def test_a_write_protected_folder_the_mask_cannot_hide_refuses(tmp_path, monkeypatch, spawns):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    unmet = Mock(return_value=("/nowhere/.kiro/hooks",))
    monkeypatch.setattr(A, "make_write_protected_folders", lambda data_home: Mock(unmet=unmet))
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: could not run"
    assert spawns == []
    unmet.assert_called_once_with(("/masked",))


def test_a_timed_out_checker_group_is_killed_before_the_clone_is_checked(
    tmp_path, monkeypatch, spawns
):
    """A timeout of the launcher alone would leave the checker it forked running, with
    write access to the clone, while the clone is compared and rolled back."""
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    events: list[str] = []
    _fake_checker(monkeypatch, events, exits=False)
    _record_order(monkeypatch, driver, events)
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: timed out"
    assert events == ["clone read", "timed out", "group killed", "reaped", "probe", "clone read"]


def test_an_admitting_checker_group_is_killed_before_the_clone_is_checked(
    tmp_path, monkeypatch, spawns
):
    """A checker that answers and exits can leave a process behind that writes into the
    clone after it was checked, into the keep's ``git add -A``."""
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    events: list[str] = []
    _fake_checker(monkeypatch, events, exits=True, on_exit=_admit)
    _record_order(monkeypatch, driver, events)
    assert A.admit_candidate(driver, winner) is True
    assert events == ["clone read", "exited", "reaped", "group killed", "probe", "clone read"]


def test_below_level_94_a_timed_out_checker_group_is_killed_before_the_clone_is_checked(
    tmp_path, monkeypatch, before_94
):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    events: list[str] = []
    _fake_private_checker(monkeypatch, tmp_path, events, exits=False)
    _record_order(monkeypatch, driver, events)
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: timed out"
    assert events == ["clone read", "timed out", "group killed", "reaped", "probe", "clone read"]
    assert before_94.sdk == []


def test_below_level_94_an_admitting_checker_group_is_killed_before_the_clone_is_checked(
    tmp_path, monkeypatch, before_94
):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    events: list[str] = []
    _fake_private_checker(monkeypatch, tmp_path, events, exits=True, on_exit=_admit)
    _record_order(monkeypatch, driver, events)
    assert A.admit_candidate(driver, winner) is True
    assert events == ["clone read", "exited", "group killed", "reaped", "probe", "clone read"]
    assert before_94.sdk == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_a_group_left_after_the_checker_was_reaped_is_killed(monkeypatch):
    proc = Mock(pid=UNALLOCATABLE_PID)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(A, "kill_popen_tree", Mock())
    monkeypatch.setattr(A, "pgroup_exists", lambda pgid: pgid == UNALLOCATABLE_PID)
    monkeypatch.setattr(A, "kill_process_group", lambda pgid, sig: killed.append((pgid, sig)))
    A._stop_group(proc)
    proc.wait.assert_called_once_with()
    assert killed == [(UNALLOCATABLE_PID, A.SIGKILL)]


@pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid")
def test_the_exit_wait_leaves_the_checker_unreaped(monkeypatch):
    """Unreaped, the checker's pid still names its group when that group is killed."""
    answers = iter([None, SimpleNamespace(si_pid=UNALLOCATABLE_PID)])
    calls: list[tuple[int, int, int]] = []

    def waitid(idtype, pid, options):
        calls.append((idtype, pid, options))
        return next(answers)

    monkeypatch.setattr(A.os, "waitid", waitid)
    proc = Mock(pid=UNALLOCATABLE_PID)
    assert A._exited_unreaped(proc, A.TIMEOUT_S) is True
    assert len(calls) == 2
    assert all(c[:2] == (os.P_PID, UNALLOCATABLE_PID) and c[2] & os.WNOWAIT for c in calls)
    proc.wait.assert_not_called()


def test_a_configured_checker_refuses_to_start_where_it_is_not_supported(monkeypatch):
    monkeypatch.setattr(A, "SUPPORTED", False)
    assert A.parse_command(None) is None
    with pytest.raises(ValueError, match="not supported on Windows"):
        A.parse_command([str(Path(sys.executable).resolve())])


@pytest.mark.parametrize("value", ["/bin/check", [], ["relative/check"], ["/bin/check", 1]])
def test_a_malformed_command_refuses_to_start(value, monkeypatch):
    monkeypatch.setattr(A, "SUPPORTED", True)
    with pytest.raises(ValueError, match="candidateAdmissionCommand"):
        A.parse_command(value)
