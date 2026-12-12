"""The opt-in evidence checker is consulted on both keep paths before anything is committed."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from driver_family import patch_family
from auto_improvement.backend import _host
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


def _fake_checker(monkeypatch, events: list[str], *, exits: bool, on_exit=None) -> None:
    """Stand in for the SDK's run of the checker: record when it ends, is killed and is
    reaped, in the order ``run_sandboxed_async`` does each with ``reap_group=True``, all
    before the call returns."""

    async def run(argv, **kwargs):
        assert kwargs["reap_group"] is True and kwargs["timeout"] == A.TIMEOUT_S
        if not exits:
            events.extend(["timed out", "group killed", "reaped"])
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        out = io.BytesIO()
        if on_exit is not None:
            on_exit(kwargs["input"], out)
        events.extend(["exited", "reaped", "group killed"])
        return subprocess.CompletedProcess(argv, 0, out.getvalue(), b"")

    monkeypatch.setattr(A, "run_sandboxed_async", run)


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
    """Record each SDK run request and run the checker unwrapped, on a gateway whose SDK
    stops the checker's group (the sandbox and the group kill are not the subject here:
    ``tests/test_candidate_admission_reap.py`` runs them for real). Each pipe is capped as
    the SDK caps it. A credential-shaped name in this process's environment must not reach
    the checker, which exits 9 on one."""
    calls: list[dict] = []

    async def _unwrapped(argv, **kwargs):
        calls.append(kwargs)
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
            cwd=kwargs["cwd"],
            env=kwargs["env"],
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(kwargs["input"]), kwargs["timeout"])
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"]) from None
        cap = kwargs["max_output_bytes"]
        if len(out) > cap or len(err) > cap:
            raise A.OutputLimitExceeded(argv, cap, out[:cap], err[:cap])
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)

    monkeypatch.setattr(A, "run_sandboxed_async", _unwrapped)
    monkeypatch.setattr(A, "_reaps_group", lambda: True)
    monkeypatch.setattr(A, "write_protected_targets_beside", lambda data_home: ("/masked",))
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
    assert set(call) == {
        "mode",
        "env",
        "input",
        "timeout",
        "cwd",
        "max_output_bytes",
        "extra_hidden_dirs",
        "hide_data_home",
        "reap_group",
    }
    assert call["mode"] == "strict" and call["extra_hidden_dirs"] == ("/masked",)
    assert call["hide_data_home"] is _host.bound() and call["reap_group"] is True
    assert call["timeout"] == A.TIMEOUT_S
    assert call["max_output_bytes"] == A.MAX_RESPONSE_BYTES + 1
    assert call["cwd"] == str(Path(sys.executable).parent)
    assert "GITHUB_TOKEN" not in call["env"]
    assert json.loads(call["input"])["candidate_id"] == "c1"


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
    no_backend = Mock(side_effect=RuntimeError("no sandbox backend"))
    monkeypatch.setattr(A, "run_sandboxed_async", no_backend)
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: could not run"
    no_backend.assert_called_once()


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

    async def flooded(argv, **kwargs):
        raise A.OutputLimitExceeded(argv, kwargs["max_output_bytes"], b"", b"x")

    monkeypatch.setattr(A, "run_sandboxed_async", flooded)
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: invalid response"


def test_the_checker_runs_only_where_the_sdk_stops_its_group(tmp_path, monkeypatch, spawns):
    """Below App Kit level 82 nothing ends what the checker leaves running after an answer,
    so nothing is started, no folder is made, and the keep is refused."""
    driver, winner = _driver(tmp_path, monkeypatch, "admitted")
    monkeypatch.setattr(A, "_reaps_group", lambda: False)
    made = Mock()
    monkeypatch.setattr(A, "make_write_protected_folders", made)
    assert A.admit_candidate(driver, winner) is False
    assert _note(driver, winner)[1] == "candidate admission refused: could not run"
    assert spawns == []
    made.assert_not_called()


@pytest.mark.parametrize(
    ("level", "reaps"),
    [(81, False), (82, True), (86, True), (True, False), ("82", False), (None, False)],
)
def test_the_reap_level_is_the_backend_sdks_own(monkeypatch, level, reaps):
    asked: list[str] = []

    def sdk(name):
        asked.append(name)
        return level

    monkeypatch.setattr(_host, "sdk", sdk)
    assert A._reaps_group() is reaps
    assert asked == ["SDK_LEVEL"] and A.REAP_GROUP_LEVEL == 82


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
