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


# ── a payload keeps the CRLF endings of the file it edits ──────────────────

CRLF_BASE = "".join(f"line {n}\r\n" for n in range(20))
CRLF_FIXED = CRLF_BASE.replace("line 7\r\n", "line seven\r\n")


def _crlf_repo(tmp_path: Path) -> tuple[Path, str]:
    """``(upstream on branch work, base)``: one module committed with CRLF bytes, no
    ``.gitattributes``, so git stores and checks out the ``\\r`` as content."""
    up = tmp_path / "up"
    up.mkdir()
    _g(up, "init", "-q", "-b", "work")
    _write(up / "src" / "win.py", CRLF_BASE)
    _g(up, "add", "-A")
    _g(up, "commit", "-qm", "base")
    return up, _g(up, "rev-parse", "HEAD").stdout.decode().strip()


def _crlf_payload(tmp_path: Path, up: Path) -> str:
    """The edit's patch, read from git as bytes, with no operator setting at all."""
    tree = tmp_path / "payload-tree"
    _g(tmp_path, "clone", "-q", str(up), str(tree))
    _write(tree / "src" / "win.py", CRLF_FIXED)
    patch = _g(tree, "diff", "--no-color", "--src-prefix=a/", "--dst-prefix=b/").stdout.decode()
    assert "line seven\r\n" in patch, patch
    return patch


def test_the_payload_of_an_edit_to_a_crlf_file_applies_byte_for_byte(tmp_path, monkeypatch):
    # Captured in text mode, the payload's `\r\n` lines read as `\n` and match no line of the
    # file: `git apply` refuses it plain and with `--3way`, and the verified fix never commits.
    up, base = _crlf_repo(tmp_path)
    shared = tmp_path / "shared"
    _g(tmp_path, "clone", "-q", str(up), str(shared))
    _operator(monkeypatch, tmp_path, {})
    proposer_ = Proposer(clone=shared, worktree_root=tmp_path / "wts")
    wt, _branch = proposer_._new_worktree("c1", base)
    _write(wt / "src" / "win.py", CRLF_FIXED)

    payload = proposer_._capture_diff(wt, base)
    rc, err = driver_commit._git_apply(shared, [], payload)

    assert rc == 0, err
    assert (shared / "src" / "win.py").read_bytes() == CRLF_FIXED.encode()


def _queue_by_recipe(queue: Path, diff: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from auto_improvement.profiles import pr_recipe_base
    from auto_improvement.profiles.github_repo.pr_recipe import GitHubPRRecipe

    monkeypatch.setattr(pr_recipe_base, "_redact_prose", lambda text: text)
    monkeypatch.setattr(pr_recipe_base.shutil, "which", lambda _name: None)
    recipe = GitHubPRRecipe(user="u", clone_path=queue, pr_queue_dir=queue)
    recipe.draft(summary="fix: seven", description="d", diff=diff, fingerprint="fp1")


def _queue_by_pipeline(queue: Path, diff: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from auto_improvement.spine.pr_pipeline import CrPipeline

    pipeline = object.__new__(CrPipeline)
    pipeline.log = logging.getLogger("test.line_endings")  # type: ignore[attr-defined]
    profile = SimpleNamespace(pr_recipe=SimpleNamespace(pr_queue_dir=queue))
    pipeline._write_queue_copy(
        profile=profile, fp="fp1", summary="fix: seven", description="d", diff=diff
    )


def _queue_by_stub(queue: Path, diff: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from auto_improvement.spine.profile import StubPRRecipe

    StubPRRecipe(queue).draft(summary="fix: seven", description="d", diff=diff, fingerprint="fp1")


def _queue_in_text_mode_on_windows(queue: Path, diff: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bytes a text-mode write on Windows leaves: ``\\r\\n`` for every ``\\n``."""
    (queue / "fp1.diff").write_bytes(diff.replace("\n", "\r\n").encode("utf-8"))


@pytest.mark.parametrize(
    "queue_it",
    [_queue_by_recipe, _queue_by_pipeline, _queue_by_stub, _queue_in_text_mode_on_windows],
    ids=["provider-recipe", "direct-commit-copy", "stub-recipe", "text-mode-on-windows"],
)
def test_a_queued_patch_to_a_crlf_file_commits_through_its_queue_file(
    tmp_path, monkeypatch, queue_it
):
    # Read back in text mode, the queue file's `\r\n` lines read as `\n`: "patch failed:
    # src/win.py:5" and the one-click commit refuses the change.
    from auto_improvement.backend import commit as commit_mod
    from auto_improvement.backend import store

    up, _base = _crlf_repo(tmp_path)
    patch = _crlf_payload(tmp_path, up)
    bare = tmp_path / "up.git"
    _g(tmp_path, "clone", "-q", "--bare", str(up), str(bare))
    _operator(monkeypatch, tmp_path, {})
    monkeypatch.setattr(store, "data_dir", lambda: tmp_path / "data")
    clone = store.scratch_dir() / "clone"
    _g(tmp_path, "clone", "-q", str(bare), str(clone))
    store.write_json_atomic(store.config_path(), {"clone": str(clone), "branch": "work"})
    queue = store.pr_queue_dir()
    queue.mkdir(parents=True, exist_ok=True)
    queue_it(queue, patch, monkeypatch)
    monkeypatch.setattr(commit_mod, "_repository_is_isolated", lambda _clone: True)
    monkeypatch.setattr(commit_mod, "resolve_origin_url", lambda _config: "")
    monkeypatch.setattr(commit_mod, "_resolve_push_url", lambda _clone, _prefer: str(bare))
    monkeypatch.setattr(commit_mod, "redact_via_context", lambda text: text)

    out = commit_mod.commit_finding("fp1")

    assert out.get("ok") is True, out
    pushed = _g(bare, "show", "work:src/win.py").stdout
    assert pushed == CRLF_FIXED.encode()


@pytest.mark.parametrize(
    "written, read",
    [
        (
            b"--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\r\n+b\r\n",
            "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\r\n+b\r\n",
        ),
        (
            b"--- a/x\r\n+++ b/x\r\n@@ -1 +1 @@\r\n-a\r\n+b\r\n",
            "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n",
        ),
        (b"--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n", "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"),
    ],
    ids=["crlf-file-as-bytes", "lf-file-in-text-mode-on-windows", "lf-file-as-bytes"],
)
def test_a_queued_diff_reads_back_as_git_wrote_it(tmp_path, written, read):
    # git ends its own header lines with a bare `\n`, so only a text-mode write on Windows
    # leaves `\r\n` on every line.
    from auto_improvement.backend import commit as commit_mod

    path = tmp_path / "fp1.diff"
    path.write_bytes(written)

    assert commit_mod.read_queued_diff(path) == read


def test_a_watcher_export_of_an_edit_to_a_crlf_file_applies_byte_for_byte(tmp_path, monkeypatch):
    # Read from git in text mode, the exported patch lost its `\r` and did not apply.
    from auto_improvement.backend import pr_watchers, store

    up, _base = _crlf_repo(tmp_path)
    watcher_clone = tmp_path / "watcher-clone"
    _g(tmp_path, "clone", "-q", str(up), str(watcher_clone))
    _g(watcher_clone, "checkout", "-qb", "fix")
    _write(watcher_clone / "src" / "win.py", CRLF_FIXED)
    _g(watcher_clone, "commit", "-qam", "pass")
    _operator(monkeypatch, tmp_path, {})
    monkeypatch.setattr(store, "data_dir", lambda: tmp_path / "data")
    registry = object.__new__(pr_watchers.PRWatcherRegistry)
    registry._log = lambda *_a, **_k: None
    state = SimpleNamespace(fp="fp1", base_ref="work", export_base=0)

    registry._export_fix(state, str(watcher_clone), 0)

    exported = store.pr_queue_dir() / "fp1.nudge-0.diff"
    target = tmp_path / "target"
    _g(tmp_path, "clone", "-q", str(up), str(target))
    _g(target, "apply", str(exported))
    assert (target / "src" / "win.py").read_bytes() == CRLF_FIXED.encode()


#: The text-mode reads and writes of a ``.diff`` file that only display it. Every other one
#: would feed a patch to ``git apply`` with its line endings rewritten.
_DISPLAY_ONLY_DIFF_IO = frozenset(
    {
        "backend/routes.py:_handle_finding_detail._gather",
        "spine/archive.py:Archive.save_candidate",
    }
)

_TEXT_IO = frozenset({"read_text", "write_text", "write_text_owner_only_in_home"})


def _text_io_on_a_diff(node) -> bool:
    """Whether *node* reads or writes a diff in text mode: the path a method is called on, or
    any argument of a bare helper, names a diff."""
    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name not in _TEXT_IO:
            continue
        if isinstance(func, ast.Attribute):
            targets = [func.value]
        else:
            targets = [*call.args, *(keyword.value for keyword in call.keywords)]
        if any("diff" in ast.unparse(target).lower() for target in targets):
            return True
    return False


def test_every_text_mode_read_or_write_of_a_diff_file_only_displays_it():
    found = set()
    for directory in ("backend", "spine", "profiles"):
        for path in sorted((_APP_ROOT / directory).rglob("*.py")):
            rel = path.relative_to(_APP_ROOT).as_posix()
            for name, node, _text in _functions(path):
                own = [c for c in ast.iter_child_nodes(node) if not isinstance(c, ast.FunctionDef)]
                if any(_text_io_on_a_diff(child) for child in own):
                    found.add(f"{rel}:{name}")
    assert found == _DISPLAY_ONLY_DIFF_IO, (
        f"unlisted: {sorted(found - _DISPLAY_ONLY_DIFF_IO)}; "
        f"gone: {sorted(_DISPLAY_ONLY_DIFF_IO - found)}"
    )


@pytest.mark.parametrize(
    "site", ["spine/proposer.py:Proposer._capture_diff", "backend/pr_watchers.py:_git"]
)
def test_a_payload_diff_is_read_from_git_as_bytes(site):
    rel, name = site.split(":", 1)
    for qualified, node, _text in _functions(_APP_ROOT / rel):
        if qualified == name:
            break
    else:
        raise AssertionError(f"{site} no longer exists")
    runs = [
        call
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and ast.unparse(call.func) == "subprocess.run"
    ]
    assert runs, f"{site} runs no subprocess"
    for call in runs:
        keywords = {keyword.arg for keyword in call.keywords}
        assert not keywords & {"text", "encoding", "errors", "universal_newlines"}, site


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
        "backend/pr_watcher_steps.py:WatcherSteps._commit",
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
