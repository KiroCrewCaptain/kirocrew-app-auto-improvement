"""The opt-in evidence checker is consulted on both keep paths before anything is committed.

The checker runs through the backend SDK's ``run_sandboxed_async`` with
``hide_kiro_home=True`` beside ``hide_data_home``, at every level the app runs on; it
binds no private spawn. The spawn stand-in takes the parameters of the name it replaces,
with no catch-all.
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

from driver_family import patch_family
from auto_improvement.backend import _host
from auto_improvement.spine import candidate_admission as A
from auto_improvement.spine import driver as D
from auto_improvement.spine import gate_child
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
    """``run_sandboxed_async`` as the pinned SDK takes it (as at App Kit level 94), parameter for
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
    """Record each SDK run request and run the checker unwrapped (the sandbox and the group
    kill are not the subject here: ``tests/test_candidate_admission_reap.py`` runs them for
    real). Each pipe is capped as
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

    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in(calls, unwrapped))
    monkeypatch.setattr(
        gate_child, "write_protected_targets_beside", lambda data_home: ("/masked",)
    )
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    return calls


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


@pytest.mark.parametrize("level", [0, 93, 94, 95])
def test_the_checker_takes_the_sdk_spawn_at_every_level(monkeypatch, level):
    """No level picks the spawn: the checker reads no level of its own, and a gateway below
    the app's level gives it the SDK's refusing stand-in, never another spawn."""
    source = inspect.getsource(A)
    assert "SDK_LEVEL" not in source and "sdk_seam_level" not in source
    _at_level(monkeypatch, level)
    taken: list[str] = []
    monkeypatch.setattr(A, "_ask_sdk", lambda argv, request: taken.append("sdk") or (0, b""))
    assert A._verdict(("/bin/check",), b"{}") == "invalid response"
    assert taken == ["sdk"]


def test_the_checker_binds_no_private_spawn():
    """The private sandbox pair, the process-group kill helpers and the spawn built on
    them are gone from the module, so no path can reach them."""
    gone = (
        "SIGKILL",
        "kill_popen_tree",
        "kill_process_group",
        "pgroup_exists",
        "popen_limited",
        "sandboxed_spawn_argv",
        "_ask",
        "_ask_private",
        "_stop_group",
        "_exited_unreaped",
    )
    assert [name for name in gone if hasattr(A, name)] == []


def test_the_checker_hides_kiro_clis_folders_too(tmp_path, monkeypatch, spawns):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    with pytest.raises(ReachedCommit):
        _keep(driver, winner, "perf")
    (call,) = spawns
    assert call["hide_kiro_home"] is True
    assert call["hide_data_home"] is _host.bound(), "the keyword goes beside hide_data_home"
    assert call["extra_hidden_dirs"] == ("/masked",) and call["reap_group"] is True
    assert call["mode"] == "strict"


@pytest.mark.parametrize(
    "refusal",
    [
        lambda: gate_child.SandboxUnavailableError("kiro home", kind="no_backend", detail="probe"),
        lambda: ValueError("hide_kiro_home=True needs hide_data_home"),
    ],
    ids=["sandbox-unavailable", "value-error"],
)
def test_a_refused_kiro_folder_mask_refuses_the_check(tmp_path, monkeypatch, spawns, refusal):
    """A layout the keyword refuses (a ``KIRO_HOME`` that holds the home folder, say)
    refuses the check; it is never retried with a smaller mask."""
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")

    async def refused(argv: list[str], call: dict) -> subprocess.CompletedProcess[bytes]:
        raise refusal()

    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in(spawns, refused))
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: could not run"
    (call,) = spawns
    assert call["hide_kiro_home"] is True and call["hide_data_home"] is _host.bound()


def test_on_windows_a_configured_checker_refuses_before_anything_starts(monkeypatch):
    """The checker has no unmasked fallback: where it is not supported a configured
    checker refuses the run before anything is made or started, as before."""
    sdk: list[dict] = []
    made = Mock()
    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in(sdk, _never))
    monkeypatch.setattr(gate_child, "make_write_protected_folders", made)
    monkeypatch.setattr(A, "SUPPORTED", False)
    with pytest.raises(ValueError, match="not supported on Windows"):
        A.parse_command([str(Path(sys.executable).resolve())])
    assert sdk == []
    made.assert_not_called()


def test_the_stand_in_takes_exactly_what_the_pinned_host_takes():
    """The stand-in takes the parameters of ``run_sandboxed_async`` (name, kind and default)
    and no catch-all, so a keyword the host does not know fails here as it would there."""
    if _host.sdk_seam_level() < _host.REQUIRED_SDK_LEVEL:
        pytest.skip("the pinned Kiro Crew predates the app's App Kit level")

    def shape(fn) -> list[tuple]:
        return [(p.name, p.kind, p.default) for p in inspect.signature(fn).parameters.values()]

    assert shape(_sdk_stand_in([], _never)) == shape(A.run_sandboxed_async)


def test_a_write_protected_folder_the_mask_cannot_hide_refuses(tmp_path, monkeypatch, spawns):
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    unmet = Mock(return_value=("/nowhere/.kiro/hooks",))
    monkeypatch.setattr(
        gate_child, "make_write_protected_folders", lambda data_home: Mock(unmet=unmet)
    )
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: could not run"
    assert spawns == []
    unmet.assert_called_once_with(("/masked",))


# ── one mask for both spawns ────────────────────────────────────────────────


def test_the_checker_and_the_gate_take_their_mask_from_one_place(tmp_path, monkeypatch, spawns):
    """``gate_child.gate_mask`` is the one place the mask is built: the checker binds none
    of its pieces, and each spawn passes what it returns as it is. Every keyword of each
    call is pinned apart: the checker's above (the strict sandbox test), the gate's in
    ``tests/test_gate_data_home_mask.py``."""
    assert A.gate_mask is gate_child.gate_mask
    pieces = ("make_write_protected_folders", "write_protected_targets_beside")
    assert [name for name in pieces if hasattr(A, name)] == []
    mask = {"extra_hidden_dirs": ("/one",), "hide_data_home": object(), "hide_kiro_home": True}
    asked: list[str] = []
    for module in (A, gate_child):
        monkeypatch.setattr(module, "gate_mask", lambda: asked.append("mask") or dict(mask))

    async def answered(argv: list[str], call: dict) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    gate: list[dict] = []

    def run_sandboxed(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        gate.append(kw)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(A, "run_sandboxed_async", _sdk_stand_in(spawns, answered))
    monkeypatch.setattr(gate_child, "run_sandboxed", run_sandboxed)
    A._ask_sdk((str(tmp_path / "check"),), b"{}")
    gate_child.run_gate_child(["/bin/true"], cwd=tmp_path, timeout=5)
    assert asked == ["mask", "mask"]
    assert len(spawns) == len(gate) == 1
    for call in (*spawns, *gate):
        assert {key: call[key] for key in mask} == mask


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
