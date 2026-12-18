"""Candidate patches apply, and parsed path lists read, the same under any operator git setting.

The app's own git runs on the host with the operator's global config and environment. A
setting there must not refuse or rewrite a verified patch, and must not change the path lists
the edit fence, the RED base, discovery, test adoption and the watcher read back. Each test
drives the real call site in a real repository under ONE operator setting, written to a
throwaway global config (or set as one environment variable).
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_improvement.tests.dogfood_learnings_helpers import answering_through_files
from git_maintenance_helpers import git_maintenance_off_entries
from driver_family import patch_family

from auto_improvement.backend import commit as commit_mod
from auto_improvement.spine import agent_discovery, agent_runner_authoring, driver_commit, gate

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")

UNAME = "d\u00fcr/na\u00efve.py"
NONASCII_BASE = "import mod\nx = 1\n"

#: What `_capture_diff` keeps out of a payload, one file per exclude.
JUNK = (
    "uv.lock",
    "pkg/uv.lock",
    ".venv/x.txt",
    "pkg/__pycache__/m.cpython-312.pyc",
    "top.pyc",
    "pkg/stray.pyc",
    ".kiro/settings/cli.json",
)

PATHSPEC_VARIABLES = (
    "GIT_LITERAL_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_GLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
)


def _write(path: Path, text: str) -> None:
    """Write *text* with LF line endings on every platform.

    ``write_text`` writes ``\\r\\n`` on Windows, which would make each fixture a different
    repository there than on macOS and Linux.
    """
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


def _operator(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Make *config* the operator's global git config and *env* part of their environment."""
    text = "[user]\n\tname = Operator\n\temail = operator@example.invalid\n"
    for key, value in (config or {}).items():
        section, name = key.rsplit(".", 1)
        text += f"[{section}]\n\t{name} = {value}\n"
    path = tmp_path / "operator.gitconfig"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_DIFF_OPTS",
        *PATHSPEC_VARIABLES,
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)


def _repo(tmp_path: Path, extra: tuple[str, ...] = ()) -> tuple[Path, str]:
    """``(upstream, base)``: a repo with a package, a non-ASCII module and one test, plus
    one module holding ``NONASCII_BASE`` at each *extra* path."""
    up = tmp_path / "up"
    up.mkdir()
    _g(up, "init", "-q", "-b", "main")
    (up / "src").mkdir()
    _write(up / "src" / "mod.py", "".join(f"line {n}\n" for n in range(20)))
    _write(up / "src" / "user.py", "from src import mod\n")
    (up / "pkg").mkdir()
    _write(up / "pkg" / "deep.py", "import mod\n")
    _write(up / "top.py", "x = 1\n")
    (up / "d\u00fcr").mkdir()
    _write(up / UNAME, NONASCII_BASE)
    for rel in extra:
        _write(up / rel, NONASCII_BASE)
    (up / "tests").mkdir()
    _write(up / "tests" / "test_core.py", "def test_a():\n    pass\n")
    _g(up, "add", "-A")
    _g(up, "commit", "-qm", "base")
    return up, _g(up, "rev-parse", "HEAD").stdout.decode().strip()


def _candidate_worktree(tmp_path: Path, extra: tuple[str, ...] = ()) -> tuple[Path, Path, str]:
    """``(shared clone, candidate worktree, base)``, laid down by the real proposer.

    Call `_operator` first: the proposer's checkout runs under the current config, and a
    runner's own ``core.autocrlf`` would make every tracked file read as changed afterwards.
    """
    from auto_improvement.spine.proposer import Proposer

    up, base = _repo(tmp_path, extra)
    shared = tmp_path / "shared"
    _g(tmp_path, "clone", "-q", str(up), str(shared))
    wt, _branch = Proposer(clone=shared, worktree_root=tmp_path / "wts")._new_worktree("c1", base)
    return shared, wt, base


def _payload_files(payload: str) -> set[str]:
    return set(re.findall(r"^diff --git a/(.*?) b/", payload, flags=re.MULTILINE))


# ── patch applies ───────────────────────────────────────────────────────────

WANT = "def test_x():\n    assert True   \n"


def _whitespace_fixture(tmp_path: Path) -> tuple[Path, str]:
    """``(clone on branch work, patch adding test_ws.py)``; one added line ends in spaces."""
    up = tmp_path / "up"
    up.mkdir()
    _g(up, "init", "-q", "-b", "work")
    _write(up / "a.txt", "one\n")
    _g(up, "add", "-A")
    _g(up, "commit", "-qm", "base")
    clone = tmp_path / "clone"
    _g(tmp_path, "clone", "-q", str(up), str(clone))
    _write(clone / "test_ws.py", WANT)
    _g(clone, "add", "-N", "test_ws.py")
    patch = _g(clone, "diff", "--no-color", "--no-ext-diff").stdout.decode()
    _g(clone, "rm", "-q", "--cached", "test_ws.py")
    (clone / "test_ws.py").unlink()
    assert "assert True   \n" in patch, patch
    return clone, patch


@pytest.mark.parametrize("setting", ["unset", "error", "error-all", "fix"])
@pytest.mark.parametrize("site", ["winner", "winner-3way", "queued"])
def test_a_candidate_with_trailing_whitespace_applies_byte_for_byte(
    tmp_path, monkeypatch, site, setting
):
    # Unpinned, `error` and `error-all` refuse the patch (exit 128) and `fix` strips the spaces.
    clone, patch = _whitespace_fixture(tmp_path)
    _operator(monkeypatch, tmp_path, {} if setting == "unset" else {"apply.whitespace": setting})

    if site == "queued":
        monkeypatch.setattr(commit_mod, "resolve_origin_url", lambda _config: "")
        monkeypatch.setattr(commit_mod, "redact", lambda text: text)
        out = commit_mod.materialize_queued_diff(
            clone=clone, branch="work", config={}, diff_text=patch
        )
        assert out.get("ok") is True, out
    else:
        rc, err = driver_commit._git_apply(
            clone, ["--3way"] if site == "winner-3way" else [], patch
        )
        assert rc == 0, err
    assert (clone / "test_ws.py").read_bytes() == WANT.encode()


@pytest.mark.parametrize("whitespace", ["error", "fix"])
def test_the_direct_push_retry_replays_byte_for_byte_under_the_apply_backend(
    tmp_path, monkeypatch, whitespace
):
    # `rebase.backend=apply` replays through `git apply`: unpinned, `error` fails the rebase
    # and `fix` strips the replayed line, and either way the retry refuses to push the fix.
    import logging

    from auto_improvement.backend import clone_setup
    from auto_improvement.spine import driver as D
    from auto_improvement.spine import driver_git

    repo = tmp_path / "r"
    repo.mkdir()
    _g(repo, "init", "-q", "-b", "main")
    _write(repo / "a.txt", "one\n")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "base")
    _g(repo, "checkout", "-qb", "work")
    _write(repo / "test_ws.py", WANT)
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "fix")
    src = _g(repo, "rev-parse", "HEAD").stdout.decode().strip()
    authorized = _g(repo, "rev-parse", "HEAD:test_ws.py").stdout.decode().strip()
    _g(repo, "checkout", "-q", "main")
    _write(repo / "b.txt", "moved\n")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "moved")
    moved_base = _g(repo, "rev-parse", "HEAD").stdout.decode().strip()
    _g(repo, "checkout", "-q", "work")
    _operator(monkeypatch, tmp_path, {"rebase.backend": "apply", "apply.whitespace": whitespace})
    monkeypatch.setattr(clone_setup, "_repository_is_safe", lambda _clone: True)
    monkeypatch.setattr(clone_setup, "_push_disabled", lambda _clone: True)

    real_run = subprocess.run
    pushes: list[list[str]] = []

    def _run(argv, *args, **kwargs):
        if "push" not in argv:
            return real_run(argv, *args, **kwargs)
        pushes.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "! [rejected] (non-fast-forward)")

    class _Replayed(BaseException):
        """Stops the retry right after the replay: what it does next is not this test's."""

    replay: dict[str, object] = {}
    # Captured before the patch below: a write through the facade also rebinds the owner's
    # `_git`, and this is the real one the fake hands every call but the fetch to.
    real_git = driver_git._git

    def _git(args, cwd, **kwargs):
        if replay:
            raise _Replayed
        if args[:1] == ["fetch"]:
            reply = f"* {'0' * 40} {moved_base} FETCH_HEAD\n"
            return subprocess.CompletedProcess(args, 0, reply, "")
        done = real_git(args, cwd, **kwargs)
        if args[:1] == ["rebase"]:
            replay["rc"] = done.returncode
            replay["blob"] = (real_git(["rev-parse", "HEAD:test_ws.py"], cwd).stdout or "").strip()
        return done

    monkeypatch.setattr(D.subprocess, "run", answering_through_files(_run))
    patch_family(monkeypatch, "_git", _git)
    d = object.__new__(D.Driver)
    d.clone = repo  # type: ignore[attr-defined]
    d.log = logging.getLogger("test.operator_git_settings")  # type: ignore[attr-defined]
    d.profile = SimpleNamespace(build_gate=None)  # type: ignore[attr-defined]

    with pytest.raises(_Replayed):
        D.Driver._push_with_rebase(d, "https://example.invalid/r.git", "work", "t", src=src)

    assert pushes, "the first push never ran"
    assert replay == {"rc": 0, "blob": authorized}, replay


def test_the_direct_push_retry_refuses_a_clone_with_uncommitted_changes_under_autostash(
    tmp_path, monkeypatch
):
    # `rebase.autoStash=true` stashes the uncommitted change, replays and puts it back, so the
    # build gate measures a tree holding it and the retry pushes the commit without it.
    import logging

    from auto_improvement.backend import clone_setup
    from auto_improvement.spine import driver as D
    from auto_improvement.spine import driver_git

    repo = tmp_path / "r"
    repo.mkdir()
    _g(repo, "init", "-q", "-b", "main")
    _write(repo / "a.txt", "one\n")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "base")
    _g(repo, "checkout", "-qb", "work")
    _write(repo / "fix.py", "x = 1\n")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "fix")
    src = _g(repo, "rev-parse", "HEAD").stdout.decode().strip()
    _g(repo, "checkout", "-q", "main")
    _write(repo / "b.txt", "moved\n")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "moved")
    moved_base = _g(repo, "rev-parse", "HEAD").stdout.decode().strip()
    _g(repo, "checkout", "-q", "work")
    _write(repo / "a.txt", "one\nleft uncommitted\n")
    _operator(monkeypatch, tmp_path, {"rebase.autoStash": "true"})
    # The retry pins the replay's committer with `-c user.*`, which an identity in the
    # environment would override; the operator's environment carries none.
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.delenv(f"GIT_{key}_NAME", raising=False)
        monkeypatch.delenv(f"GIT_{key}_EMAIL", raising=False)
    monkeypatch.setattr(clone_setup, "_repository_is_safe", lambda _clone: True)
    monkeypatch.setattr(clone_setup, "_push_disabled", lambda _clone: True)

    real_run = subprocess.run
    pushes: list[list[str]] = []

    def _run(argv, *args, **kwargs):
        if "push" not in argv:
            return real_run(argv, *args, **kwargs)
        pushes.append(argv)
        if len(pushes) == 1:
            return subprocess.CompletedProcess(argv, 1, "", "! [rejected] (non-fast-forward)")
        return subprocess.CompletedProcess(argv, 0, "", "")

    real_git = driver_git._git

    def _git(args, cwd, **kwargs):
        if args[:1] == ["fetch"]:
            reply = f"* {'0' * 40} {moved_base} FETCH_HEAD\n"
            return subprocess.CompletedProcess(args, 0, reply, "")
        return real_git(args, cwd, **kwargs)

    measured: list[str] = []

    def build_and_test(*, worktree, src):
        measured.append(real_git(["status", "--porcelain"], Path(worktree)).stdout)
        return SimpleNamespace(passed=True, detail="")

    monkeypatch.setattr(D.subprocess, "run", answering_through_files(_run))
    patch_family(monkeypatch, "_git", _git)
    d = object.__new__(D.Driver)
    d.clone = repo  # type: ignore[attr-defined]
    d.log = logging.getLogger("test.operator_git_settings")  # type: ignore[attr-defined]
    d.profile = SimpleNamespace(build_gate=SimpleNamespace(build_and_test=build_and_test))

    D.Driver._push_with_rebase(d, "https://example.invalid/r.git", "work", "t", src=src)

    assert len(pushes) == 1, f"the retry pushed after the build gate measured {measured}"
    assert measured == []
    assert (repo / "a.txt").read_bytes() == b"one\nleft uncommitted\n"


# ── the payload and pathspecs ───────────────────────────────────────────────


def _payload_worktree(tmp_path: Path) -> tuple[Path, Path, str]:
    """A candidate worktree holding the fix, its test, every kind of junk, and
    ``docs/UV.LOCK``, which the case-sensitive excludes keep and ``ICASE`` folds out."""
    shared, wt, base = _candidate_worktree(tmp_path)
    mod = wt / "src" / "mod.py"
    _write(mod, mod.read_text().replace("line 7", "line seven"))
    _write(wt / "tests" / "test_repro.py", "def test_x():\n    assert True\n")
    for rel in (*JUNK, "docs/UV.LOCK"):
        path = wt / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        _write(path, "junk\n")
    return shared, wt, base


@pytest.mark.parametrize("variable", PATHSPEC_VARIABLES)
def test_the_payload_ignores_the_operators_pathspec_variables(tmp_path, monkeypatch, variable):
    # Inherited, LITERAL and NOGLOB let `.venv/`, `__pycache__`, `*.pyc` and `uv.lock` into
    # the payload, GLOB lets `pkg/stray.pyc` in and ICASE drops `docs/UV.LOCK`.
    from auto_improvement.spine.proposer import Proposer

    _operator(monkeypatch, tmp_path)
    shared, wt, base = _payload_worktree(tmp_path)
    proposer = Proposer(clone=shared, worktree_root=tmp_path / "wts")
    expected = proposer._capture_diff(wt, base)
    assert {"src/mod.py", "tests/test_repro.py"} <= _payload_files(expected)

    monkeypatch.setenv(variable, "1")
    payload = proposer._capture_diff(wt, base)

    assert not _payload_files(payload) & set(JUNK), _payload_files(payload)
    assert payload == expected


def test_a_payload_built_under_literal_pathspecs_applies_to_a_clone_holding_uv_lock(
    tmp_path, monkeypatch
):
    # Inherited, the variable puts `uv.lock` in the payload, and the apply fails plain and
    # `--3way` alike.
    from auto_improvement.spine.proposer import Proposer

    _operator(monkeypatch, tmp_path, env={"GIT_LITERAL_PATHSPECS": "1"})
    shared, wt, base = _payload_worktree(tmp_path)
    _write(shared / "uv.lock", "the clone's own lock\n")
    payload = Proposer(clone=shared, worktree_root=tmp_path / "wts")._capture_diff(wt, base)

    rc, err = driver_commit._git_apply(shared, [], payload)

    assert rc == 0, err
    assert (shared / "uv.lock").read_text() == "the clone's own lock\n"
    assert "line seven" in (shared / "src" / "mod.py").read_text()


@pytest.mark.parametrize(
    "variable", ["GIT_LITERAL_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_GLOB_PATHSPECS"]
)
def test_discovery_lists_the_allowlisted_files_under_the_operators_pathspec_variables(
    tmp_path, monkeypatch, variable
):
    # Inherited, `ls-files "*.py"` lists nothing under LITERAL and NOGLOB, and only `top.py`
    # under GLOB.
    up, _base = _repo(tmp_path)
    globs = ["src/**/*.py", "*.py", "**/*.py"]
    _operator(monkeypatch, tmp_path)
    expected = agent_discovery.allowlisted_py_files(up, globs)
    assert {"src/mod.py", "src/user.py", "pkg/deep.py", "top.py"} <= set(expected)

    monkeypatch.setenv(variable, "1")

    assert agent_discovery.allowlisted_py_files(up, globs) == expected


# ── parsed path lists: non-ASCII names ──────────────────────────────────────


def _fence_profile(scope: set[str] | None):
    from auto_improvement.profiles.github_repo.profile import RepoEditAllowlist

    return SimpleNamespace(edit_allowlist=RepoEditAllowlist(scope=scope))


@pytest.mark.parametrize("scope", [None, {UNAME}], ids=["unscoped", "scoped"])
def test_the_edit_fence_accepts_an_edit_to_a_non_ascii_path(tmp_path, monkeypatch, scope):
    # The default `core.quotePath` prints `"d\303\274r/na\303\257ve.py"`, which no glob and
    # no scope entry matches, so the fence would reject every edit to the file.
    _operator(monkeypatch, tmp_path)
    _shared, wt, base = _candidate_worktree(tmp_path)
    _write(wt / UNAME, "import mod\nx = 2\n")
    _write(wt / "tests" / "test_bug_naive.py", "def test_x():\n    assert True\n")
    proposal = SimpleNamespace(worktree=wt, cand_id="c1")

    verdict = gate.Gate().check_allowlist(
        profile=_fence_profile(scope), proposal=proposal, base_sha=base
    )

    assert verdict.passed, verdict.detail


def test_the_red_base_reverts_a_non_ascii_source_edit(tmp_path, monkeypatch):
    # `git show <base>:<quoted name>` fails, so the RED base would keep the fix and the
    # reproducing test could not fail there.
    _operator(monkeypatch, tmp_path)
    _shared, wt, base = _candidate_worktree(tmp_path)
    _write(wt / UNAME, "import mod\nx = 2\n")
    _write(wt / "tests" / "test_bug_naive.py", "def test_x():\n    assert True\n")
    proposal = SimpleNamespace(worktree=wt, cand_id="c1", candidate=SimpleNamespace(target="x"))

    red_src = gate.Gate()._stage_test_only_base(proposal, base)

    assert red_src != wt / "src", "no RED base was staged"
    assert (red_src.parent / UNAME).read_text() == NONASCII_BASE
    assert (red_src.parent / "tests" / "test_bug_naive.py").exists()


@pytest.mark.parametrize("reader", ["changed", "allowlisted", "importers"])
def test_discovery_keeps_a_non_ascii_file_in_its_focus_lists(tmp_path, monkeypatch, reader):
    # Under the default `core.quotePath` each list would drop the file: its quoted name ends
    # in `.py"`, not `.py`.
    up, base = _repo(tmp_path)
    _g(up, "checkout", "-qb", "feature")
    _write(up / UNAME, "import mod\nx = 9\n")
    _g(up, "commit", "-qam", "feature")
    _operator(monkeypatch, tmp_path)

    if reader == "changed":
        listed = agent_discovery.changed_py_files(up, base)
    elif reader == "allowlisted":
        listed = agent_discovery.allowlisted_py_files(up, ["*.py", "**/*.py"])
    else:
        listed = agent_discovery._git_grep_imports(up, "mod", ".")

    assert UNAME in listed, listed


class _Agent:
    """Writes *files* into the worktree it is run in, like an agent turn that did so."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def run(self, prompt, cwd, **_kwargs):
        for rel, text in self.files.items():
            path = Path(cwd) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            _write(path, text)
        return SimpleNamespace(ok=True, error="")


def _bug_candidate():
    return SimpleNamespace(
        target="src/mod.py::f",
        signature="s",
        hypothesis="h",
        reproducing_test=SimpleNamespace(
            test_path="tests/test_bug_invented.py", test_id="tests/test_bug_invented.py"
        ),
    )


@pytest.mark.parametrize(
    "authored, config",
    [
        ("tests/\u00fcber/test_bug_real.py", {}),
        ("tests/regress/test_bug_real.py", {}),
        ("tests/test_bug_real.py", {"status.showUntrackedFiles": "no"}),
    ],
    ids=["non-ascii-directory", "new-directory", "show-untracked-no"],
)
def test_the_reproducing_test_the_agent_wrote_is_adopted(tmp_path, monkeypatch, authored, config):
    # A quoted name is no file; a new directory shows as one collapsed `??` line; and
    # `status.showUntrackedFiles=no` hides the test. Each leaves the gate on the invented path.
    up, _base = _repo(tmp_path)
    (up / "tests" / "\u00fcber").mkdir()
    _write(up / "tests" / "\u00fcber" / "test_existing.py", "def test_e():\n    pass\n")
    _g(up, "add", "-A")
    _g(up, "commit", "-qm", "a tracked non-ASCII test directory")
    wt = tmp_path / "wt"
    _g(tmp_path, "clone", "-q", str(up), str(wt))
    _operator(monkeypatch, tmp_path, config)
    candidate = _bug_candidate()
    agent = _Agent({"src/mod.py": "fixed\n", authored: "def test_x():\n    pass\n"})

    assert agent_runner_authoring.author_bug_fix(agent, candidate=candidate, worktree=wt)

    assert candidate.reproducing_test.test_path == authored


def test_a_perf_fix_that_only_adds_a_file_is_seen_under_show_untracked_no(tmp_path, monkeypatch):
    # `status.showUntrackedFiles=no` hides the only change, so the fix would read as "no
    # change".
    up, _base = _repo(tmp_path)
    wt = tmp_path / "wt"
    _g(tmp_path, "clone", "-q", str(up), str(wt))
    _operator(monkeypatch, tmp_path, {"status.showUntrackedFiles": "no"})
    agent = _Agent({"src/fast_path.py": "def f():\n    return 1\n"})

    assert agent_runner_authoring.author_perf_fix(agent, candidate=_bug_candidate(), worktree=wt)


def test_a_watcher_pass_that_left_only_new_files_is_not_reported_durable(tmp_path, monkeypatch):
    # `status.showUntrackedFiles=no` makes the clone read as empty, and it would be deleted
    # with the only copy of the uncommitted files.
    from auto_improvement.backend import pr_watchers

    up, _base = _repo(tmp_path)
    clone = tmp_path / "watcher-clone"
    _g(tmp_path, "clone", "-q", str(up), str(clone))
    _g(clone, "checkout", "-qb", "fix")
    _write(clone / "src" / "brand_new.py", "work the agent left uncommitted\n")
    _operator(monkeypatch, tmp_path, {"status.showUntrackedFiles": "no"})
    registry = object.__new__(pr_watchers.PRWatcherRegistry)
    registry._log = lambda *_a, **_k: None
    state = SimpleNamespace(fp="fp-untracked", base_ref="main", export_base=0)

    assert registry._export_is_durable(state, str(clone), 0) is False
    assert (clone / "src" / "brand_new.py").exists()


@pytest.mark.parametrize("config", [{"color.grep": "always"}, {"color.ui": "always"}])
def test_the_importer_list_reads_plain_names_under_colour_always(tmp_path, monkeypatch, config):
    # Colour wraps every printed name in escape codes, and no name would end in `.py`.
    up, _base = _repo(tmp_path)
    _operator(monkeypatch, tmp_path, config)

    assert agent_discovery._git_grep_imports(up, "mod", "src") == ["src/user.py"]


def test_the_importer_list_matches_whole_module_names(tmp_path, monkeypatch):
    # `git grep -E` runs the platform's regex library: macOS's has no `\b`, so a pattern
    # built on it matched no line there and every importer list came back empty.
    up = tmp_path / "up"
    up.mkdir()
    _g(up, "init", "-q", "-b", "main")
    importers = {
        "plain.py": "import mod\n",
        "aliased.py": "import mod as m\n",
        "dotted.py": "from pkg.mod import thing\n",
        "listed.py": "from pkg import other, mod\n",
    }
    near_misses = {
        "prefix.py": "import modern\n",
        "suffix.py": "import my_mod\n",
        "digit.py": "from pkg import mod2\n",
        "not_an_import.py": "mod = 1\n",
    }
    for rel, text in {**importers, **near_misses}.items():
        _write(up / rel, text)
    _g(up, "add", "-A")
    _g(up, "commit", "-qm", "base")
    _operator(monkeypatch, tmp_path)

    assert sorted(agent_discovery._git_grep_imports(up, "mod", ".")) == sorted(importers)


def test_the_importer_pattern_uses_no_gnu_only_escape(monkeypatch):
    # `\b`, `\w`, `\s`, `\<` and `\>` are GNU extensions to POSIX regular expressions.
    patterns: list[str] = []

    def _git(args, cwd, timeout=60.0):
        patterns.append(args[args.index("-lE") + 1])
        return ""

    monkeypatch.setattr(agent_discovery, "_git", _git)
    agent_discovery._git_grep_imports(Path("."), "mod", ".")

    assert patterns and not re.search(r"\\[bBwWsS<>`']", patterns[0]), patterns


def test_a_failed_reset_still_removes_a_non_ascii_file_the_candidate_added(tmp_path, monkeypatch):
    # With `reset --hard` refused, only the unlink loop cleans up, and a quoted name is no file.
    up, _base = _repo(tmp_path)
    clone = tmp_path / "c"
    _g(tmp_path, "clone", "-q", str(up), str(clone))
    _write(clone / "d\u00fcr" / "neu.py", "x = 3\n")
    _g(clone, "add", "-A")
    (clone / ".git" / "index.lock").write_text("")
    _operator(monkeypatch, tmp_path)
    monkeypatch.setattr(driver_commit, "redact_log_line", lambda text: text)
    quiet = SimpleNamespace(error=lambda *_a: None, warning=lambda *_a: None)
    driver = SimpleNamespace(clone=clone, log=quiet)

    driver_commit._discard_staged(driver, "a refused candidate")

    assert not (clone / "d\u00fcr" / "neu.py").exists()


# ── parsed path lists: renames ──────────────────────────────────────────────


def test_the_edit_fence_reads_a_rename_as_a_rename_under_diff_renames_false(tmp_path, monkeypatch):
    # Read as `D` + `A`, the destination would pass as an addition, which the scope exempts.
    _operator(monkeypatch, tmp_path, {"diff.renames": "false"})
    _shared, wt, base = _candidate_worktree(tmp_path)
    os.replace(wt / "src" / "mod.py", wt / "src" / "mod_renamed.py")
    proposal = SimpleNamespace(worktree=wt, cand_id="c1")

    verdict = gate.Gate().check_allowlist(
        profile=_fence_profile({"src/mod.py"}), proposal=proposal, base_sha=base
    )

    assert not verdict.passed
    assert "src/mod_renamed.py" in verdict.detail


@pytest.mark.parametrize("renames", [None, "copies", "false"], ids=["default", "copies", "false"])
def test_the_red_base_restores_a_renamed_away_source(tmp_path, monkeypatch, renames):
    # A detected rename lists only its destination, so the RED base would lack `src/mod.py`.
    _operator(monkeypatch, tmp_path, {} if renames is None else {"diff.renames": renames})
    _shared, wt, base = _candidate_worktree(tmp_path)
    original = (wt / "src" / "mod.py").read_text()
    os.replace(wt / "src" / "mod.py", wt / "src" / "mod_renamed.py")
    _write(wt / "tests" / "test_bug_r.py", "def test_x():\n    assert True\n")
    proposal = SimpleNamespace(worktree=wt, cand_id="c1", candidate=SimpleNamespace(target="x"))

    red_src = gate.Gate()._stage_test_only_base(proposal, base)

    assert red_src != wt / "src", "no RED base was staged"
    assert (red_src / "mod.py").exists(), "the RED base lacks the renamed-away source"
    assert (red_src / "mod.py").read_text() == original
    assert not (red_src / "mod_renamed.py").exists()


# ── parsed path lists: names git quotes under any setting ───────────────────

#: Characters ``core.quotePath=false`` still quotes (a double quote, a backslash, a control
#: character), and a newline, which splits any line-based list. Windows forbids each of them
#: in a file name.
QUOTED = {"quote": 'q"uote', "backslash": "back\\slash", "tab": "ta\tb", "newline": "new\nline"}

_QUOTED_NAMES = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows forbids these characters in file names"
)


def _quoted_ids(params):
    return [pytest.param(stem, id=key, marks=_QUOTED_NAMES) for key, stem in params.items()]


@pytest.mark.parametrize("scoped", [False, True], ids=["unscoped", "scoped"])
@pytest.mark.parametrize("stem", _quoted_ids(QUOTED))
def test_the_edit_fence_accepts_an_edit_to_a_name_git_quotes(tmp_path, monkeypatch, stem, scoped):
    # Read line by line, the name comes back quoted (or split at the newline), and the fence
    # judges a path that does not exist.
    rel = f"src/{stem}.py"
    _operator(monkeypatch, tmp_path)
    _shared, wt, base = _candidate_worktree(tmp_path, (rel,))
    _write(wt / rel, "import mod\nx = 2\n")
    _write(wt / "tests" / "test_bug_odd.py", "def test_x():\n    assert True\n")
    proposal = SimpleNamespace(worktree=wt, cand_id="c1")

    verdict = gate.Gate().check_allowlist(
        profile=_fence_profile({rel} if scoped else None), proposal=proposal, base_sha=base
    )

    assert verdict.passed, verdict.detail


@pytest.mark.parametrize("stem", _quoted_ids(QUOTED))
def test_the_edit_fence_reads_a_rename_to_a_name_git_quotes(tmp_path, monkeypatch, stem):
    # Both sides of the rename are in scope; read line by line the destination is quoted, or
    # its tab splits the record, and the fence judges a path outside the scope.
    rel = f"src/{stem}.py"
    _operator(monkeypatch, tmp_path)
    _shared, wt, base = _candidate_worktree(tmp_path)
    os.replace(wt / "src" / "mod.py", wt / rel)
    proposal = SimpleNamespace(worktree=wt, cand_id="c1")

    assert gate._changed_status_paths(wt, base) == [("R", "src/mod.py"), ("R", rel)]
    verdict = gate.Gate().check_allowlist(
        profile=_fence_profile({"src/mod.py", rel}), proposal=proposal, base_sha=base
    )
    assert verdict.passed, verdict.detail


@pytest.mark.parametrize("stem", _quoted_ids(QUOTED))
def test_the_red_base_restores_a_name_git_quotes(tmp_path, monkeypatch, stem):
    # `git show <base>:<quoted name>` fails, so the RED base would keep the fix.
    rel = f"src/{stem}.py"
    _operator(monkeypatch, tmp_path)
    _shared, wt, base = _candidate_worktree(tmp_path, (rel,))
    _write(wt / rel, "import mod\nx = 2\n")
    _write(wt / "tests" / "test_bug_odd.py", "def test_x():\n    assert True\n")
    proposal = SimpleNamespace(worktree=wt, cand_id="c1", candidate=SimpleNamespace(target="x"))

    red_src = gate.Gate()._stage_test_only_base(proposal, base)

    assert red_src != wt / "src", "no RED base was staged"
    assert (red_src / f"{stem}.py").read_text() == NONASCII_BASE


@pytest.mark.parametrize(
    "reader",
    ["changed", "allowlisted", "scope", "importers"],
)
@pytest.mark.parametrize("stem", _quoted_ids(QUOTED))
def test_discovery_and_scope_list_a_name_git_quotes(tmp_path, monkeypatch, stem, reader):
    # A quoted name ends in `.py"`, not `.py`, and matches no path on disk.
    from auto_improvement.spine.scope import scoped_relpaths

    rel = f"{stem}.py"
    up, base = _repo(tmp_path, (rel,))
    _g(up, "checkout", "-qb", "feature")
    _write(up / rel, "import mod\nx = 9\n")
    _g(up, "commit", "-qam", "feature")
    _operator(monkeypatch, tmp_path)

    if reader == "changed":
        listed = agent_discovery.changed_py_files(up, base)
    elif reader == "allowlisted":
        listed = agent_discovery.allowlisted_py_files(up, ["*.py", "**/*.py"])
    elif reader == "scope":
        listed = sorted(scoped_relpaths(up, base) or ())
    else:
        listed = agent_discovery._git_grep_imports(up, "mod", ".")

    assert rel in listed, listed


@pytest.mark.parametrize("stem", _quoted_ids(QUOTED))
def test_the_reproducing_test_with_a_name_git_quotes_is_adopted(tmp_path, monkeypatch, stem):
    # The quoted name keeps its escapes once its outer quotes are stripped, so it is no file.
    up, _base = _repo(tmp_path)
    wt = tmp_path / "wt"
    _g(tmp_path, "clone", "-q", str(up), str(wt))
    _operator(monkeypatch, tmp_path)
    authored = f"tests/test_bug_{stem}.py"
    candidate = _bug_candidate()
    agent = _Agent({"src/mod.py": "fixed\n", authored: "def test_x():\n    pass\n"})

    assert agent_runner_authoring.author_bug_fix(agent, candidate=candidate, worktree=wt)

    assert candidate.reproducing_test.test_path == authored


@_QUOTED_NAMES
def test_the_adopted_test_is_the_destination_of_a_staged_rename(tmp_path, monkeypatch):
    # `status --porcelain -z` writes a rename as `R  <new>\0<old>\0`: the source field is no
    # record of its own, and a test renamed away from is no file to adopt.
    up, _base = _repo(tmp_path)
    _write(up / "tests" / "test_bug_a.py", "def test_x():\n    pass\n")
    _g(up, "add", "-A")
    _g(up, "commit", "-qm", "a tracked repro test")
    wt = tmp_path / "wt"
    _g(tmp_path, "clone", "-q", str(up), str(wt))
    _g(wt, "mv", "tests/test_bug_a.py", 'tests/test_bug_"b".py')
    _operator(monkeypatch, tmp_path)
    candidate = _bug_candidate()

    assert agent_runner_authoring.author_bug_fix(_Agent({}), candidate=candidate, worktree=wt)

    assert candidate.reproducing_test.test_path == 'tests/test_bug_"b".py'


@pytest.mark.parametrize("stem", _quoted_ids(QUOTED))
def test_a_failed_reset_still_removes_a_file_with_a_name_git_quotes(tmp_path, monkeypatch, stem):
    # With `reset --hard` refused, only the unlink loop cleans up, and a quoted name is no file.
    up, _base = _repo(tmp_path)
    clone = tmp_path / "c"
    _g(tmp_path, "clone", "-q", str(up), str(clone))
    _write(clone / f"{stem}.py", "x = 3\n")
    _g(clone, "add", "-A")
    (clone / ".git" / "index.lock").write_text("")
    _operator(monkeypatch, tmp_path)
    monkeypatch.setattr(driver_commit, "redact_log_line", lambda text: text)
    quiet = SimpleNamespace(error=lambda *_a: None, warning=lambda *_a: None)
    driver = SimpleNamespace(clone=clone, log=quiet)

    driver_commit._discard_staged(driver, "a refused candidate")

    assert not (clone / f"{stem}.py").exists()


# ── the inventory: a new site is listed with its pin, or this fails ─────────

_APP_ROOT = Path(__file__).resolve().parents[1]

#: Argv words that make a git call a member of the class: it prints a path list this app
#: parses, or it applies a patch. Pathspec magic (``:(``) is matched by prefix.
_MARKERS = frozenset(
    {"--name-only", "--name-status", "ls-files", "ls-tree", "diff-tree", "--porcelain", "-l"}
    | {"-lE", "apply", "rebase", "am", "cherry-pick"}
)

#: Every function holding such a call, with the source text that keeps its answer the same
#: under any operator setting. Empty: what it prints carries no path the app reads.
_SITES: dict[str, tuple[str, ...]] = {
    "backend/clone_setup.py:_repository_is_safe": (),  # config key names
    "backend/commit.py:materialize_queued_diff": ("--whitespace=nowarn",),
    "backend/pr_watcher_steps.py:WatcherSteps._conflicted": ('"-z"', 'split("\\0")'),
    "backend/pr_watcher_steps.py:WatcherSteps.finish": ("--untracked-files=normal",),
    "backend/pr_watcher_steps.py:WatcherSteps.merge_base": ("--untracked-files=normal",),
    "backend/pr_watchers.py:PRWatcherRegistry._export_is_durable": ("--untracked-files=normal",),
    "spine/agent_discovery.py:changed_py_files": ("_git(", '"-z"', "_names("),
    "spine/agent_discovery.py:allowlisted_py_files": ("_git(", '"-z"', "_names("),
    "spine/agent_discovery.py:_git_grep_imports": ("_git(", "--no-color", '"-z"', "_names("),
    "spine/agent_runner_authoring.py:author_bug_fix": ('"-z"', "--untracked-files=all"),
    "spine/agent_runner_authoring.py:author_perf_fix": ("--untracked-files=normal",),
    "spine/candidate_admission.py:_clone_state": ("-z", "--untracked-files=all"),
    "spine/driver_commit.py:_apply_argv": ("--whitespace=nowarn",),
    "spine/driver_commit.py:_discard_staged": ('"-z"', 'split("\\0")'),
    "spine/driver_commit.py:_remove_files_the_patch_created": ('"-z"', 'split("\\0")'),
    "spine/driver_publish.py:_prepush_review_clean": (  # a patch the review reads as text
        "*DIFF_PAYLOAD_ARGS",
    ),
    "spine/driver_publish.py:_revision_scans_clean": (),  # reads modes and ids, not paths
    "spine/driver_publish.py:_push_with_rebase": (  # and refs from the fetch
        "--merge",
        "--no-autostash",
    ),
    "spine/gate.py:_changed_paths": ('"-z"', 'split("\\0")', "--no-renames"),
    "spine/gate.py:_changed_status_paths": ('"-z"', 'split("\\0")', "--find-renames"),
    "spine/proposer.py:Proposer._capture_diff": ("payload_env()",),
    "spine/proposer.py:Proposer.sweep_killed_run": (),  # porcelain paths ignore core.quotePath
    "spine/scope.py:scoped_relpaths": ('"-z"', 'split("\\0")'),
}

#: The helpers the discovery sites and test adoption read their lists through.
_HELPERS: dict[str, tuple[str, ...]] = {
    "spine/agent_discovery.py:_git": ("payload_env()",),
    "spine/agent_discovery.py:_names": ('split("\\0")',),
    "spine/agent_runner_authoring.py:_adopt_authored_test": ('split("\\0")',),
}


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


def _argv_words(node) -> set[str]:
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


def _source(site: str) -> str:
    rel, name = site.split(":", 1)
    for qualified, node, text in _functions(_APP_ROOT / rel):
        if qualified == name:
            return ast.get_source_segment(text, node) or ""
    raise AssertionError(f"{site} no longer exists")


def test_every_path_list_and_apply_site_is_listed():
    found = set()
    for directory in ("backend", "spine", "profiles"):
        for path in sorted((_APP_ROOT / directory).rglob("*.py")):
            for qualified, node, _text in _functions(path):
                words = _argv_words(node)
                if words & _MARKERS or any(word.startswith(":(") for word in words):
                    found.add(f"{path.relative_to(_APP_ROOT).as_posix()}:{qualified}")
    assert found == set(
        _SITES
    ), f"unlisted: {sorted(found - set(_SITES))}; gone: {sorted(set(_SITES) - found)}"


@pytest.mark.parametrize("site", sorted({**_SITES, **_HELPERS}))
def test_each_listed_site_carries_its_pin(site):
    source = _source(site)
    for text in {**_SITES, **_HELPERS}[site]:
        assert text in source, f"{site} lost {text!r}"
