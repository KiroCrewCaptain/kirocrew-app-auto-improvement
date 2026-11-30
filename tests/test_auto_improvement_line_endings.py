"""Host-side ``git add -A`` stages a candidate whatever the operator's line-ending settings.

The app stages each candidate's worktree, and the winner in the shared clone, with a host-side
``git add -A`` under the operator's own git config. With ``core.autocrlf=true`` and
``core.safecrlf=true`` there, git refuses to stage a file written with LF endings ("LF would be
replaced by CRLF"). Each test drives the real call site in a real repository with that setting
in a throwaway global config. Where a test checks that a refused stage or diff is reported as
a failure, never read as "no change", it holds the index lock or names an unknown base instead.
"""

from __future__ import annotations

import ast
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from git_maintenance_helpers import git_maintenance_off_entries

from auto_improvement.spine import driver_commit, gate, proposer
from auto_improvement.spine import ledger as L
from auto_improvement.spine.contracts import TRACK_BUG, Candidate
from auto_improvement.spine.proposer import Proposer

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")

#: The operator setting under test: every LF file an agent writes is refused at ``git add``.
LINE_ENDINGS = {"core.autocrlf": "true", "core.safecrlf": "true"}

BASE_MOD = "".join(f"line {n}\n" for n in range(20))
FIXED_MOD = BASE_MOD.replace("line 7\n", "line seven\n")
REPRO = "def test_x():\n    assert True\n"


def _write(path: Path, text: str) -> None:
    """Write *text* as given on every platform (``write_text`` would turn ``\\n`` into CRLF)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _g(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    """Fixture git, with no operator setting at all."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@t",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@t",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )
    env.update(git_maintenance_off_entries(env))
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, timeout=60)
    assert done.returncode == 0, (args, done.stderr.decode(errors="replace"))
    return done


def _operator_git(cwd: Path, *args: str) -> None:
    """Git as the app runs it: under the operator's own settings."""
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=60)
    assert done.returncode == 0, (args, done.stderr.decode(errors="replace"))


def _operator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: dict[str, str]) -> None:
    """Make *config* the operator's global git config, and the only config git reads."""
    text = "[user]\n\tname = Operator\n\temail = operator@example.invalid\n"
    for key, value in config.items():
        section, name = key.rsplit(".", 1)
        text += f"[{section}]\n\t{name} = {value}\n"
    path = tmp_path / "operator.gitconfig"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)


def _repo(tmp_path: Path) -> tuple[Path, str]:
    """``(upstream, base)``: one module and one existing test, committed with LF endings."""
    up = tmp_path / "up"
    up.mkdir()
    _g(up, "init", "-q", "-b", "main")
    _write(up / "src" / "mod.py", BASE_MOD)
    _write(up / "tests" / "test_core.py", "def test_a():\n    pass\n")
    _g(up, "add", "-A")
    _g(up, "commit", "-qm", "base")
    return up, _g(up, "rev-parse", "HEAD").stdout.decode().strip()


def _candidate_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, str] = LINE_ENDINGS
) -> tuple[Path, Path, str]:
    """``(shared clone, candidate worktree, base)``: the worktree is laid down by the real
    proposer under the operator's *config*, as the app lays it down."""
    up, base = _repo(tmp_path)
    shared = tmp_path / "shared"
    _g(tmp_path, "clone", "-q", str(up), str(shared))
    _operator(monkeypatch, tmp_path, config)
    wt, _branch = Proposer(clone=shared, worktree_root=tmp_path / "wts")._new_worktree("c1", base)
    return shared, wt, base


def _agent_edit(wt: Path, ending: str = "\n") -> None:
    """What an agent's tools leave: the fix in ``src/mod.py`` and a new reproducing test."""
    _write(wt / "src" / "mod.py", FIXED_MOD.replace("\n", ending))
    _write(wt / "tests" / "test_repro.py", REPRO.replace("\n", ending))


def _lock_index(repo: Path) -> None:
    """Hold *repo*'s index lock, so the next ``git add`` is refused on every platform."""
    named = _g(repo, "rev-parse", "--git-path", "index.lock").stdout.decode().strip()
    lock = Path(named) if Path(named).is_absolute() else repo / named
    lock.write_bytes(b"")


def _payload_files(payload: str) -> set[str]:
    return set(re.findall(r"^diff --git a/(.*?) b/", payload, flags=re.MULTILINE))


def _fence():
    from auto_improvement.profiles.github_repo.profile import RepoEditAllowlist

    return SimpleNamespace(edit_allowlist=RepoEditAllowlist())


def _unredacted(monkeypatch: pytest.MonkeyPatch, module) -> None:
    """The host's redactor needs a composed platform context; these tests are about the
    refusal its text describes, not about the redaction."""
    name = "redact_log_via_context" if module is driver_commit else "redact_via_context"
    monkeypatch.setattr(module, name, lambda text: text)


# ── the proposer's payload ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "config, ending",
    [
        ({"core.autocrlf": "true", "core.safecrlf": "true"}, "\n"),
        ({"core.autocrlf": "input", "core.safecrlf": "true"}, "\r\n"),
    ],
    ids=["autocrlf-true-lf-write", "autocrlf-input-crlf-write"],
)
def test_the_payload_holds_the_candidate_when_safecrlf_refuses_its_line_endings(
    tmp_path, monkeypatch, config, ending
):
    # Unpinned, the stage is refused and its diff of an unchanged index is an empty payload.
    shared, wt, base = _candidate_worktree(tmp_path, monkeypatch, config)
    _agent_edit(wt, ending)

    payload = Proposer(clone=shared, worktree_root=tmp_path / "wts")._capture_diff(wt, base)

    assert _payload_files(payload) == {"src/mod.py", "tests/test_repro.py"}
    assert "+line seven" in payload


def test_a_refused_stage_is_recorded_as_an_error_not_as_no_defect(tmp_path, monkeypatch):
    # Read as an empty payload, it was recorded as "the agent found nothing".
    up, base = _repo(tmp_path)
    shared = tmp_path / "shared"
    _g(tmp_path, "clone", "-q", str(up), str(shared))
    _operator(monkeypatch, tmp_path, {})
    _unredacted(monkeypatch, proposer)

    def _propose(*, candidate, base_sha, worktree, tier):
        _agent_edit(worktree)
        _lock_index(worktree)
        return True

    proposal = Proposer(clone=shared, worktree_root=tmp_path / "wts").propose_one(
        profile=SimpleNamespace(propose=_propose),
        candidate=Candidate(kind=TRACK_BUG, target="src/mod.py::f", signature="s"),
        base_sha=base,
        cycle=1,
        tier="wide",
    )

    assert proposal.skipped
    assert proposal.skip_status == L.STATUS_ERROR
    assert "git add -A" in proposal.skip_reason


def test_a_failed_payload_diff_is_an_error_not_an_empty_payload(tmp_path, monkeypatch):
    shared, wt, _base = _candidate_worktree(tmp_path, monkeypatch, {})
    _agent_edit(wt)
    _unredacted(monkeypatch, proposer)

    with pytest.raises(RuntimeError, match="git diff"):
        Proposer(clone=shared, worktree_root=tmp_path / "wts")._capture_diff(wt, "0" * 40)


# ── the gate ────────────────────────────────────────────────────────────────


def test_the_allowlist_check_reads_the_candidates_changes_under_safecrlf(tmp_path, monkeypatch):
    # Unpinned, the stage is refused and the change list comes out empty.
    _shared, wt, base = _candidate_worktree(tmp_path, monkeypatch)
    _agent_edit(wt)

    assert gate._changed_status_paths(wt, base) == [
        ("M", "src/mod.py"),
        ("A", "tests/test_repro.py"),
    ]


def test_a_refused_stage_fails_the_allowlist_check(tmp_path, monkeypatch):
    # Read as an empty change list, the check passed with nothing inspected.
    _shared, wt, base = _candidate_worktree(tmp_path, monkeypatch, {})
    _agent_edit(wt)
    _lock_index(wt)
    _unredacted(monkeypatch, gate)

    verdict = gate.Gate().check_allowlist(
        profile=_fence(), proposal=SimpleNamespace(worktree=wt, cand_id="c1"), base_sha=base
    )

    assert not verdict.passed
    assert "git add -A" in verdict.detail


def test_the_red_base_reverts_the_fix_under_safecrlf(tmp_path, monkeypatch):
    # Unpinned, the change list is empty, so no RED base is staged and the reproducing test
    # runs against the fixed tree.
    _shared, wt, base = _candidate_worktree(tmp_path, monkeypatch)
    _agent_edit(wt)
    proposal = SimpleNamespace(worktree=wt, cand_id="c1", candidate=SimpleNamespace(target="x"))

    red_src = gate.Gate()._stage_test_only_base(proposal, base)

    assert red_src != wt / "src", "no RED base was staged"
    assert (red_src / "mod.py").read_bytes() == BASE_MOD.encode()
    assert (red_src.parent / "tests" / "test_repro.py").exists()


def test_a_refused_stage_fails_the_red_base_change_list(tmp_path, monkeypatch, caplog):
    _shared, wt, base = _candidate_worktree(tmp_path, monkeypatch, {})
    _agent_edit(wt)
    _lock_index(wt)
    _unredacted(monkeypatch, gate)

    with pytest.raises(RuntimeError, match="git add -A"):
        gate._changed_paths(wt, base)

    proposal = SimpleNamespace(worktree=wt, cand_id="c1", candidate=SimpleNamespace(target="x"))
    with caplog.at_level(logging.WARNING, logger="auto_improvement.spine.gate"):
        assert gate.Gate()._stage_test_only_base(proposal, base) == wt / "src"
    warnings = [r.getMessage() for r in caplog.records if r.name == "auto_improvement.spine.gate"]
    assert any("RED base not staged" in message for message in warnings), warnings


def test_a_failed_red_base_diff_is_an_error_not_an_empty_change_list(tmp_path, monkeypatch):
    _shared, wt, _base = _candidate_worktree(tmp_path, monkeypatch, {})
    _agent_edit(wt)
    _unredacted(monkeypatch, gate)

    with pytest.raises(RuntimeError, match="git diff"):
        gate._changed_paths(wt, "0" * 40)


def test_the_snapshot_holds_the_edit_under_safecrlf(tmp_path, monkeypatch):
    # Unpinned, the stage is refused and `commit --allow-empty` snapshots a tree without it.
    _shared, wt, _base = _candidate_worktree(tmp_path, monkeypatch)
    _agent_edit(wt)

    sha = gate._head_sha(wt)

    assert sha
    tree = _g(wt, "ls-tree", "-r", "--name-only", sha).stdout.decode().split()
    assert "tests/test_repro.py" in tree


def test_a_refused_stage_takes_no_snapshot(tmp_path, monkeypatch):
    _shared, wt, _base = _candidate_worktree(tmp_path, monkeypatch, {})
    _agent_edit(wt)
    _lock_index(wt)
    _unredacted(monkeypatch, gate)

    with pytest.raises(RuntimeError, match="git add -A"):
        gate._head_sha(wt)


# ── the driver ──────────────────────────────────────────────────────────────


def _clean_payload(tmp_path: Path, up: Path, base: str) -> str:
    """The candidate's payload, built with no operator setting at all."""
    wt = tmp_path / "payload-tree"
    _g(tmp_path, "clone", "-q", str(up), str(wt))
    _agent_edit(wt)
    _g(wt, "add", "-A")
    diff = _g(wt, "diff", "--cached", "--no-color", "--src-prefix=a/", "--dst-prefix=b/", base)
    return diff.stdout.decode()


@pytest.mark.parametrize("track", ["perf", "bug"])
def test_a_winner_commits_when_the_clone_holds_an_untracked_lf_file(tmp_path, monkeypatch, track):
    # The winner's own files apply with CRLF endings, but `add -A` also meets a file a tool
    # left in the clone with LF endings. Unpinned, the stage is refused, nothing is
    # committed, and the verified winner is dropped.
    from auto_improvement.spine.driver import Driver

    up, base = _repo(tmp_path)
    payload = _clean_payload(tmp_path, up, base)
    _operator(monkeypatch, tmp_path, LINE_ENDINGS)
    clone = tmp_path / "clone"
    _operator_git(tmp_path, "clone", "-q", str(up), str(clone))
    _operator_git(clone, "checkout", "-qb", "work")
    _write(clone / "uv.lock", "a lock file a tool left behind\n")
    _unredacted(monkeypatch, driver_commit)
    driver = object.__new__(Driver)
    driver.clone = clone  # type: ignore[attr-defined]
    driver.branch = "work"  # type: ignore[attr-defined]
    driver.log = logging.getLogger("test.line_endings")  # type: ignore[attr-defined]
    winner = SimpleNamespace(diff=payload, cand_id="c1")

    if track == "perf":
        committed = driver._commit_winner_provisional(winner)
    else:
        committed = driver._commit_bug_winner_provisional(winner)

    assert committed is True
    tree = _g(clone, "ls-tree", "-r", "--name-only", "HEAD").stdout.decode().split()
    assert "tests/test_repro.py" in tree


@pytest.mark.parametrize("track", ["perf", "bug"])
def test_a_refused_stage_removes_the_files_the_winner_created(tmp_path, monkeypatch, track):
    # The winner is applied to the working tree only, so after a refused stage its new test is
    # in no index: the reset and the index-based cleanup left it, and the next candidate's
    # `add -A` took it in.
    from auto_improvement.spine.driver import Driver

    up, base = _repo(tmp_path)
    payload = _clean_payload(tmp_path, up, base)
    clone = tmp_path / "clone"
    _g(tmp_path, "clone", "-q", str(up), str(clone))
    _g(clone, "checkout", "-qb", "work")
    _write(clone / "notes.txt", "the operator's own untracked file\n")
    _operator(monkeypatch, tmp_path, {})
    _lock_index(clone)
    _unredacted(monkeypatch, driver_commit)
    driver = object.__new__(Driver)
    driver.clone = clone  # type: ignore[attr-defined]
    driver.branch = "work"  # type: ignore[attr-defined]
    driver.log = logging.getLogger("test.line_endings")  # type: ignore[attr-defined]
    winner = SimpleNamespace(diff=payload, cand_id="c1")

    if track == "perf":
        staged = driver._stage_winner(winner)
    else:
        staged = driver._stage_bug_winner(winner)

    assert staged is False
    assert not (clone / "tests" / "test_repro.py").exists()
    assert (clone / "notes.txt").exists()


def test_the_dry_run_commits_its_stub_base_under_safecrlf(tmp_path, monkeypatch):
    # Unpinned, the stub's own LF files are refused and the dry run carries on with no base.
    from auto_improvement.spine import driver as D

    _operator(monkeypatch, tmp_path, LINE_ENDINGS)
    heads: list[int] = []

    def _run(self, **_kwargs):
        probe = subprocess.run(
            ["git", "-C", str(self.clone), "rev-parse", "--verify", "-q", "HEAD"],
            capture_output=True,
            timeout=60,
        )
        heads.append(probe.returncode)
        return {}

    monkeypatch.setattr(D.Driver, "run", _run)
    args = SimpleNamespace(dry_run=True, data_dir=None)

    assert D._run_dry(args, D.BudgetCaps(), logging.getLogger("test.line_endings")) == 0
    assert heads == [0], "the dry run's clone had no base commit"


# ── the inventory: a new host-side stage is pinned and checked, or this fails ──

_APP_ROOT = Path(__file__).resolve().parents[1]

#: Every function that runs a host-side ``git add -A``.
_STAGE_SITES = frozenset(
    {
        "spine/proposer.py:Proposer._capture_diff",
        "spine/gate.py:_stage",
        "spine/driver_commit.py:_stage_winner",
        "spine/driver_commit.py:_stage_bug_winner",
        "spine/driver.py:_run_dry",
    }
)


def _functions(path: Path):
    """``(qualified name, node, source text)`` for every function in *path*."""
    text = path.read_text(encoding="utf-8")

    def walk(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield f"{prefix}{child.name}", child, text
                yield from walk(child, f"{prefix}{child.name}.")
            elif isinstance(child, ast.ClassDef):
                yield from walk(child, f"{prefix}{child.name}.")

    yield from walk(ast.parse(text), "")


def _string_constants(node) -> set[str]:
    """The string constants in *node*, docstrings left out."""
    docs = set()
    for inner in ast.walk(node):
        body = getattr(inner, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr):
            if isinstance(body[0].value, ast.Constant):
                docs.add(id(body[0].value))
    return {
        inner.value
        for inner in ast.walk(node)
        if isinstance(inner, ast.Constant)
        and isinstance(inner.value, str)
        and id(inner) not in docs
    }


def test_every_host_side_stage_is_listed_pinned_and_checked():
    found: dict[str, str] = {}
    for directory in ("backend", "spine", "profiles"):
        for path in sorted((_APP_ROOT / directory).rglob("*.py")):
            rel = path.relative_to(_APP_ROOT).as_posix()
            for name, node, text in _functions(path):
                if {"add", "-A"} <= _string_constants(node):
                    found[f"{rel}:{name}"] = ast.get_source_segment(text, node) or ""

    assert set(found) == _STAGE_SITES, (
        f"unlisted: {sorted(set(found) - _STAGE_SITES)}; "
        f"gone: {sorted(_STAGE_SITES - set(found))}"
    )
    for site, source in sorted(found.items()):
        assert "STAGE_CONFIG" in source, f"{site} stages without the line-ending pin"
        assert "returncode" in source, f"{site} does not read the stage's exit code"
