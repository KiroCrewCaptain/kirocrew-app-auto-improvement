"""The PR watcher's shell steps, which the app runs itself so the agent turn only edits files.

A watcher pass used to hand its agent a shell: it ran the repository's suite, rebased onto
the base, read the review threads with ``gh`` or ``glab`` and committed. On the gateway's turn
pool an unattended task's shell call is refused without asking, and the watcher's agent
(``agents/pr-fixer.json``) declares only ``fs_read``, ``grep`` and ``fs_write``, the built-ins
KAS asks about on every call, so the gateway holds each one to the clone. The app runs the
rest around the turn, and only in the watcher's own isolated clone, never the run's:

* the suite runs in a sandboxed child at the strict tier with the data home hidden, through
  the chokepoint the gate runs agent-authored tests through
  (``PytestBugRunner.run_suite``); a mask that cannot apply refuses the step, and nothing
  runs unsandboxed, so on Windows, where that runner's child is unmasked, no suite runs;
* the base is merged in, and the turn's edits committed, by the watcher's host-side git,
  with the pins every git call over an agent-writable tree carries (``GIT_SAFE_CONFIG``,
  config hooks off, the attributes pin that unbinds repository merge drivers);
* the review threads come from the gateway's own pull-request read
  (``pr_checks.review_threads``), which already fetched them to count the unresolved ones.

A merge and a three-dot diff against the base export the same patch a rebase did, so the
durable queue's ``<fp>.nudge-<n>.diff`` keeps its meaning.
"""

from __future__ import annotations

from . import _host

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..spine.git_safety import STAGE_CONFIG
from . import deps
from .redaction import redact

IS_WINDOWS = _host.need_sdk("IS_WINDOWS")

#: The watcher's turn: its own manifest agent's three tools, in the spec's vocabulary.
WATCHER_TOOLS: tuple[str, ...] = ("fs_read", "grep", "fs_write")
WATCHER_LABEL = "watcher"

#: Failing tests named to the turn, at most.
MAX_FAILING_TESTS = 20
#: What the gate's suite run returns when it failed without naming a test.
_UNPARSED = "<unparsed-suite-failure>"
#: The clone's commits never leave it (only their diff is exported), so a fixed identity
#: keeps a host with no git identity from failing every commit.
_IDENTITY = ("-c", "user.name=Auto-Improvement", "-c", "user.email=auto-improvement@localhost")
COMMIT_MESSAGE = "fix: address the pull request's failing checks and review threads"
#: How much of a conflicted file is read to look for a marker the turn left. A larger file
#: is never committed: it reads as not checked, and the merge is undone.
_MARKER_SCAN_BYTES = 8 * 1024 * 1024

Git = Callable[..., subprocess.CompletedProcess[str]]

#: A run of three or more ``=``, the prompt's data-fence marker.
_FENCE_RUN = re.compile(r"={3,}")


def one_line(text: object, limit: int = 300) -> str:
    """*text* from outside this machine as one bounded line that cannot end the prompt's
    data fence: whitespace (newlines included) collapses to one space, and every run of
    three or more ``=`` is spaced out whole, so no ``===`` is left whatever the run's
    length. A single ``str.replace`` is not enough: it leaves one in a run of five."""
    collapsed = " ".join(str(text).split())[:limit]
    return _FENCE_RUN.sub(lambda run: " ".join(run.group()), collapsed)


def _stderr(proc: subprocess.CompletedProcess[str]) -> str:
    """A failed git call's stderr for a note: redacted whole, then bounded, so the bound
    never cuts a credential redaction could still have matched."""
    return redact((proc.stderr or "").strip())[:160]


def needs_merge(status: dict[str, Any]) -> bool:
    """The provider reports conflicts with the base (the same test the UI's list uses)."""
    return str(status.get("mergeable") or "").lower() == "conflicting"


@dataclass
class PassPrep:
    """What the app found and did before a pass's turn."""

    failing_tests: list[str] = field(default_factory=list)
    #: Files the base merge left conflicted; non-empty means a merge is in progress.
    conflicts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class WatcherSteps:
    """The shell steps of the passes of one watcher, in its isolated *clone*.

    *git* is the watcher's pinned git (``pr_watchers._git``). Every method returns what it
    found as data, and raises only ``GitSafetyError`` (a pin could not be established, so
    git must not run there again), ``OSError`` or ``SubprocessError``. One instance serves
    one pass: a base merge that :meth:`prepare` began and did not see through (it raised
    after the merge started) is remembered here, so :meth:`finish` undoes it instead of
    committing a tree whose conflicts nobody listed.
    """

    def __init__(self, clone: str, *, git: Git, bug_runner: Any = None) -> None:
        self.clone = clone
        self._git = git
        #: A base merge began and was neither concluded nor undone.
        self._merge_unsettled = False
        if bug_runner is None:
            # In the function: `github_repo.profile` drags the spine in behind it, and this
            # module is on the gateway's boot path (see
            # `test_importing_the_backend_does_not_pull_the_profile_tree`).
            from ..profiles.github_repo.profile import PytestBugRunner

            bug_runner = PytestBugRunner()
        self._bug_runner = bug_runner

    # ── before the turn ──────────────────────────────────────────────────────

    def prepare(self, status: dict[str, Any], *, base_rev: str) -> PassPrep:
        prep = PassPrep()
        if (status.get("checks") or {}).get("failing"):
            prep.failing_tests, note = self.failing_tests()
            prep.notes.append(note)
        if needs_merge(status):
            prep.conflicts, note = self.merge_base(base_rev)
            prep.notes.append(note)
        return prep

    def failing_tests(self) -> tuple[list[str], str]:
        """The suite's failing tests in the clone, run sandboxed, and a note for the log."""
        if IS_WINDOWS:
            # The gate's runner falls back to an unmasked child where there is no sandbox
            # backend. This suite runs code an agent wrote from comment text: never unmasked.
            return [], "the suite is not run on Windows, which has no sandbox for it"
        src = Path(self.clone) / "src"
        if not self._bug_runner.has_suite(src=src):
            return [], "no test suite found in this clone, so none was run"
        problem = deps.gate_pytest_problem()
        if problem:
            return [], f"the suite was not run: {problem}"
        try:
            green, failing = self._bug_runner.run_suite(src=src)
        except Exception as exc:  # noqa: BLE001 - a refused mask or no sandbox: never unmasked
            return [], f"the suite did not run: {type(exc).__name__}: {exc}"
        if green:
            return [], "the suite passes in this clone"
        named = [test for test in failing if test and test != _UNPARSED]
        if not named:
            return [], "the suite fails in this clone, but no failing test could be named"
        return named[:MAX_FAILING_TESTS], f"{len(named)} test(s) fail in this clone"

    def merge_base(self, base_rev: str) -> tuple[list[str], str]:
        """Merge *base_rev* into the clone; the files it left conflicted, and a note."""
        status = self._git(
            "-C", self.clone, "status", "--porcelain", "--untracked-files=normal", timeout=60
        )
        if status.returncode != 0 or (status.stdout or "").strip():
            # An earlier pass's uncommitted edits: undoing a failed merge would lose them.
            return [], "the clone holds uncommitted work, so the base was not merged"
        # `--no-ff` overrides an operator's `merge.ff=only`, which would refuse every merge
        # that is not a fast-forward, and a base that moved on is never one. Unsettled from
        # here: if anything below raises, `finish` undoes the merge rather than commit it.
        self._merge_unsettled = True
        merge = self._git(
            "-C", self.clone, *_IDENTITY, "merge", "--no-edit", "--no-ff", base_rev, timeout=120
        )
        if merge.returncode == 0:
            self._merge_unsettled = False
            return [], f"merged {base_rev} into the clone"
        conflicts = self._conflicted()
        if conflicts:
            return conflicts, f"merging {base_rev} left {len(conflicts)} conflicted file(s)"
        if self._abort_merge():
            self._merge_unsettled = False
        return [], f"could not merge {base_rev}: {_stderr(merge)}"

    # ── after the turn ───────────────────────────────────────────────────────

    def finish(self, prep: PassPrep) -> str:
        """Conclude the merge, or commit the turn's edits; a note for the log ("" for none).

        A conflicted file is committed only once it was read whole and holds no marker: one
        that still holds a marker, or that could not be read whole, undoes the merge and the
        pass's edits. So does a merge :meth:`prepare` began and did not see through, whose
        conflicts were never listed.
        """
        if prep.conflicts:
            found = {path: self._marker_check(path) for path in prep.conflicts}
            left = [path for path, state in found.items() if state == _MARKERS]
            unchecked = [path for path, state in found.items() if state == _UNCHECKED]
            if left or unchecked:
                self._abort_merge()
                return _undone_note(left, unchecked)
            return self._commit(("commit", "-q", "--no-edit"), "the merge with the base")
        if self._merge_unsettled:
            self._abort_merge()
            return (
                "the merge with the base did not finish, so it and this pass's edits were "
                "undone"
            )
        status = self._git(
            "-C", self.clone, "status", "--porcelain", "--untracked-files=normal", timeout=60
        )
        if status.returncode != 0:
            return "could not read the clone's status, so nothing was committed"
        if not (status.stdout or "").strip():
            return ""
        return self._commit(("commit", "-q", "-m", COMMIT_MESSAGE), "this pass's edits")

    # ── helpers ──────────────────────────────────────────────────────────────

    def _commit(self, commit: tuple[str, ...], what: str) -> str:
        added = self._git("-C", self.clone, *STAGE_CONFIG, "add", "-A", timeout=120)
        if added.returncode != 0:
            return f"could not stage {what}: {_stderr(added)}"
        done = self._git("-C", self.clone, *_IDENTITY, *commit, timeout=120)
        if done.returncode != 0:
            return f"could not commit {what}: {_stderr(done)}"
        return f"committed {what}"

    def _conflicted(self) -> list[str]:
        proc = self._git(
            "-C", self.clone, "diff", "--name-only", "--diff-filter=U", "-z", timeout=60
        )
        if proc.returncode != 0:
            return []
        return sorted({path for path in (proc.stdout or "").split("\0") if path})

    def _abort_merge(self) -> bool:
        """Undo the merge in progress; whether the clone is back at its own head."""
        if self._git("-C", self.clone, "merge", "--abort", timeout=60).returncode == 0:
            return True
        reset = self._git("-C", self.clone, "reset", "--hard", "-q", "HEAD", timeout=60)
        return reset.returncode == 0

    def _marker_check(self, relpath: str) -> str:
        """:data:`_MARKERS` when a conflict marker is left in *relpath*, :data:`_UNCHECKED`
        when the file cannot be read whole, ``""`` when it is resolved."""
        path = os.path.join(self.clone, relpath)
        if os.path.islink(path) or not os.path.isfile(path):
            return ""  # deleted, or a link git stores as its target: no text to resolve
        try:
            with open(path, "rb") as handle:
                data = handle.read(_MARKER_SCAN_BYTES + 1)
        except OSError:
            return _UNCHECKED  # unreadable is not resolved: the merge is undone
        if len(data) > _MARKER_SCAN_BYTES:
            # A marker past the part read would be committed: never commit an unread file.
            return _UNCHECKED
        if any(line.startswith((b"<<<<<<<", b">>>>>>>")) for line in data.splitlines()):
            return _MARKERS
        return ""


#: What :meth:`WatcherSteps._marker_check` found in a conflicted file.
_MARKERS = "markers"
_UNCHECKED = "unchecked"


def _undone_note(left: list[str], unchecked: list[str]) -> str:
    """The note for a merge undone over *left* (markers found) and *unchecked* files."""
    why = []
    if left:
        why.append(f"conflict markers are left in {', '.join(left[:5])}")
    if unchecked:
        why.append(f"{', '.join(unchecked[:5])} could not be read whole to rule them out")
    return f"{'; '.join(why)}, so the merge and this pass's edits were undone"
