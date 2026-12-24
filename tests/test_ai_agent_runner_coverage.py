"""Coverage for the auto-improvement spine's fix-authoring step.

``spine/agent_runner_authoring.py`` hands the Engineer one bounded prompt for a bug or
perf candidate and then reads the worktree, never the agent's prose, to decide whether a
change is left for the deterministic gate.

These tests drive it with INJECTED fakes at the agent-process boundary: no agent binary,
no provider, no network, no real ``git`` and no real ``subprocess``. Writes are confined
to ``tmp_path``.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from auto_improvement.spine import agent_runner_authoring as R
from auto_improvement.spine.turn_pool import AgentResult

# ── shared fakes ────────────────────────────────────────────────────────────


class _FakeAgentRunner:
    """Duck-typed runner for ``author_bug_fix`` / ``author_perf_fix``."""

    def __init__(self, result: AgentResult):
        self._result = result
        self.prompts: list[str] = []
        self.kwargs: list[dict] = []

    def run(self, prompt, **kw) -> AgentResult:
        self.prompts.append(prompt)
        self.kwargs.append(kw)
        return self._result


# ── _repro_test_dir ─────────────────────────────────────────────────────────


def test_repro_test_dir_defaults_to_test_when_the_repo_has_neither(tmp_path):
    assert R._repro_test_dir(tmp_path) == "test"


def test_repro_test_dir_picks_the_directory_the_repo_actually_uses(tmp_path):
    (tmp_path / "test").mkdir()
    (tmp_path / "test" / "test_a.py").write_text("", newline="\n")
    (tmp_path / "tests").mkdir()
    for name in ("test_b.py", "test_c.py"):
        (tmp_path / "tests" / name).write_text("", newline="\n")
    assert R._repro_test_dir(tmp_path) == "tests"


def test_repro_test_dir_prefers_the_singular_directory_when_it_is_the_suite(tmp_path):
    (tmp_path / "test").mkdir()
    for name in ("test_a.py", "test_b.py"):
        (tmp_path / "test" / name).write_text("", newline="\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_stray.py").write_text("", newline="\n")
    assert R._repro_test_dir(tmp_path) == "test"


def test_repro_test_dir_breaks_a_tie_deterministically(tmp_path):
    for name in ("test", "tests"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "test_a.py").write_text("", newline="\n")
    assert R._repro_test_dir(tmp_path) == "tests"


# ── author_bug_fix / author_perf_fix ────────────────────────────────────────


@dataclasses.dataclass
class _ReproTest:
    test_path: str = "test/test_bug_invented.py"
    test_id: str = "test/test_bug_invented.py"


@dataclasses.dataclass(frozen=True)
class _FrozenReproTest:
    test_path: str = "test/test_bug_invented.py"
    test_id: str = "test/test_bug_invented.py"


def _candidate(repro=None):
    return SimpleNamespace(
        target="src/pkg/core.py::add",
        signature="add(1, 2) == 4",
        hypothesis="off-by-one in the accumulator",
        reproducing_test=repro,
    )


@pytest.fixture
def fake_git(monkeypatch):
    """Replace the host-side ``git status --porcelain`` probe; never runs real git."""
    state = {"stdout": "", "argv": None, "returncode": 0, "stderr": ""}

    def _run(argv, **kw):
        state["argv"] = list(argv)
        return SimpleNamespace(
            returncode=state["returncode"], stdout=state["stdout"], stderr=state["stderr"]
        )

    monkeypatch.setattr(R, "require_pinned", lambda cwd: None)
    monkeypatch.setattr(R.subprocess, "run", _run)
    return state


def test_author_bug_fix_bails_on_a_genuine_runner_failure(tmp_path, fake_git):
    runner = _FakeAgentRunner(AgentResult(ok=False, error="provider died"))
    assert R.author_bug_fix(runner, candidate=_candidate(), worktree=tmp_path) is False
    assert fake_git["argv"] is None  # never even probed the tree


@pytest.mark.parametrize("error", ["timeout after 600s", "max_turns (40) reached"])
def test_author_bug_fix_harvests_a_bounded_exit(tmp_path, fake_git, error):
    fake_git["stdout"] = " M src/pkg/core.py\n"
    runner = _FakeAgentRunner(AgentResult(ok=False, error=error))
    assert R.author_bug_fix(runner, candidate=_candidate(), worktree=tmp_path) is True
    assert "--porcelain" in fake_git["argv"]
    assert "core.fsmonitor=false" in fake_git["argv"]


@pytest.mark.parametrize("author", ["author_bug_fix", "author_perf_fix"])
@pytest.mark.parametrize("stop_reason", ["timeout", "stale_recover"])
def test_an_edit_on_disk_is_harvested_after_a_turn_the_backend_cut_off(
    tmp_path, fake_git, author, stop_reason
):
    """The error is the gateway's own, so a change of its text there fails here."""
    from kiro_crew.llm_helpers_parts.turn_stream import unfinished_turn_error

    error = unfinished_turn_error(SimpleNamespace(stop_reason=stop_reason), "partial")
    assert error is not None
    runner = _FakeAgentRunner(AgentResult(ok=False, error=str(error)))
    fake_git["stdout"] = " M src/pkg/core.py\n"
    assert getattr(R, author)(runner, candidate=_candidate(), worktree=tmp_path) is True
    fake_git["stdout"] = ""
    assert getattr(R, author)(runner, candidate=_candidate(), worktree=tmp_path) is False


@pytest.mark.parametrize("author", ["author_bug_fix", "author_perf_fix"])
@pytest.mark.parametrize(
    "error", ["ACP prompt timed out", "provider died: the backend did not finish the turn", ""]
)
def test_no_other_error_keeps_the_edit(tmp_path, fake_git, author, error):
    fake_git["stdout"] = " M src/pkg/core.py\n"
    runner = _FakeAgentRunner(AgentResult(ok=False, error=error))
    assert getattr(R, author)(runner, candidate=_candidate(), worktree=tmp_path) is False
    assert fake_git["argv"] is None


def test_author_bug_fix_treats_a_clean_tree_as_no_defect_found(tmp_path, fake_git):
    fake_git["stdout"] = "   \n"
    runner = _FakeAgentRunner(AgentResult(ok=True, text="NO DEFECT FOUND — already handled"))
    assert R.author_bug_fix(runner, candidate=_candidate(), worktree=tmp_path) is False


@pytest.mark.parametrize("author", ["author_bug_fix", "author_perf_fix"])
def test_a_failed_git_status_raises_instead_of_reading_as_no_change(tmp_path, fake_git, author):
    """A failed status prints nothing on stdout; it must not pass for a clean tree."""
    fake_git["returncode"] = 128
    fake_git["stderr"] = "error: bad signature 0x41544f4e\nfatal: index file corrupt\n"
    runner = _FakeAgentRunner(AgentResult(ok=True, text="fixed it"))
    with pytest.raises(RuntimeError, match=r"exit 128\): error: bad signature 0x41544f4e$"):
        getattr(R, author)(runner, candidate=_candidate(), worktree=tmp_path)
    assert "--porcelain" in fake_git["argv"]
    assert "core.fsmonitor=false" in fake_git["argv"]


def test_author_bug_fix_adopts_the_test_the_agent_actually_wrote(tmp_path, fake_git):
    (tmp_path / "test").mkdir()
    (tmp_path / "test" / "test_bug_real.py").write_text("def test_x():\n    pass\n", newline="\n")
    fake_git["stdout"] = "?? test/test_bug_real.py\0 M src/pkg/core.py\0"
    repro = _ReproTest()
    runner = _FakeAgentRunner(AgentResult(ok=True, text="fixed the accumulator"))
    assert R.author_bug_fix(runner, candidate=_candidate(repro), worktree=tmp_path) is True
    assert repro.test_path == "test/test_bug_real.py"
    assert repro.test_id == "test/test_bug_real.py"


def test_author_bug_fix_prompt_carries_the_gates_own_test_command(tmp_path, fake_git):
    fake_git["stdout"] = " M src/pkg/core.py\n"
    runner = _FakeAgentRunner(AgentResult(ok=True))
    R.author_bug_fix(
        runner,
        candidate=_candidate(_ReproTest(test_id="test/test_bug_x.py::test_x")),
        worktree=tmp_path,
        test_cmd_hint="/venv/bin/python -m pytest <test_path>",
    )
    prompt = runner.prompts[0]
    assert "/venv/bin/python -m pytest <test_path>" in prompt
    assert "suggested reproducing test id: test/test_bug_x.py::test_x" in prompt
    assert "src/pkg/core.py::add" in prompt
    kwargs = runner.kwargs[0]
    assert kwargs["allowed_tools"] == ["Read", "Grep", "Edit", "Write"]
    assert kwargs["timeout_s"] == 600
    assert kwargs["cwd"] == str(tmp_path)


def test_author_bug_fix_prompt_omits_the_hints_it_was_not_given(tmp_path, fake_git):
    fake_git["stdout"] = " M src/pkg/core.py\n"
    runner = _FakeAgentRunner(AgentResult(ok=True))
    R.author_bug_fix(runner, candidate=_candidate(), worktree=tmp_path)
    prompt = runner.prompts[0]
    assert "suggested reproducing test id" not in prompt
    assert "HOW THE APP RUNS TESTS" not in prompt


def test_author_perf_fix_requires_a_real_diff(tmp_path, fake_git):
    fake_git["stdout"] = ""
    runner = _FakeAgentRunner(AgentResult(ok=True, text="NO WIN FOUND — already linear"))
    assert R.author_perf_fix(runner, candidate=_candidate(), worktree=tmp_path) is False


def test_author_perf_fix_returns_true_for_a_bounded_exit_that_left_a_diff(tmp_path, fake_git):
    fake_git["stdout"] = " M src/pkg/core.py\n"
    runner = _FakeAgentRunner(AgentResult(ok=False, error="timeout after 600s"))
    assert R.author_perf_fix(runner, candidate=_candidate(), worktree=tmp_path) is True


def test_author_perf_fix_bails_on_a_genuine_runner_failure(tmp_path, fake_git):
    runner = _FakeAgentRunner(AgentResult(ok=False, error="stopped by request"))
    assert R.author_perf_fix(runner, candidate=_candidate(), worktree=tmp_path) is False
    assert fake_git["argv"] is None


def test_author_perf_fix_prompt_forbids_editing_the_ruler(tmp_path, fake_git):
    fake_git["stdout"] = " M src/pkg/core.py\n"
    runner = _FakeAgentRunner(AgentResult(ok=True))
    R.author_perf_fix(
        runner,
        candidate=_candidate(),
        worktree=tmp_path,
        test_cmd_hint="/venv/bin/python -m pytest",
    )
    prompt = runner.prompts[0]
    assert "behavior-preserving" in prompt
    assert "HOW THE APP RUNS TESTS" in prompt
    assert "Do NOT touch any test file" in prompt


# ── _adopt_authored_test ────────────────────────────────────────────────────


def test_adopt_authored_test_is_a_noop_without_a_reproducing_test(tmp_path):
    candidate = _candidate(None)
    R._adopt_authored_test(candidate, tmp_path, "?? test/test_bug_x.py\0")
    assert candidate.reproducing_test is None


def test_adopt_authored_test_leaves_the_candidate_alone_when_nothing_was_added(tmp_path):
    repro = _ReproTest()
    R._adopt_authored_test(_candidate(repro), tmp_path, " M src/pkg/core.py\0?? notes.md\0")
    assert repro.test_path == "test/test_bug_invented.py"


def test_adopt_authored_test_takes_the_destination_of_a_rename(tmp_path):
    (tmp_path / "test").mkdir()
    (tmp_path / "test" / "test_bug_moved.py").write_text("", newline="\n")
    repro = _ReproTest()
    R._adopt_authored_test(
        _candidate(repro), tmp_path, "R  test/test_bug_moved.py\0test/test_bug_old.py\0"
    )
    assert repro.test_path == "test/test_bug_moved.py"


def test_adopt_authored_test_takes_each_name_verbatim(tmp_path):
    (tmp_path / " test").mkdir()
    (tmp_path / " test" / "test_bug_lead.py").write_text("", newline="\n")
    repro = _ReproTest()
    R._adopt_authored_test(_candidate(repro), tmp_path, "??  test/test_bug_lead.py\0")
    assert repro.test_path == " test/test_bug_lead.py"


def test_adopt_authored_test_picks_the_shortest_path_then_lexicographically(tmp_path):
    (tmp_path / "test").mkdir()
    for name in ("test_bug_b.py", "test_bug_a.py", "test_bug_longer.py"):
        (tmp_path / "test" / name).write_text("", newline="\n")
    repro = _ReproTest()
    porcelain = "?? test/test_bug_longer.py\0?? test/test_bug_b.py\0?? test/test_bug_a.py\0xx\0"
    R._adopt_authored_test(_candidate(repro), tmp_path, porcelain)
    assert repro.test_path == "test/test_bug_a.py"


def test_adopt_authored_test_ignores_a_path_that_is_not_on_disk(tmp_path):
    repro = _ReproTest()
    R._adopt_authored_test(_candidate(repro), tmp_path, "?? test/test_bug_ghost.py\0")
    assert repro.test_path == "test/test_bug_invented.py"


def test_adopt_authored_test_returns_early_when_already_pointed_at_the_file(tmp_path):
    (tmp_path / "test").mkdir()
    (tmp_path / "test" / "test_bug_same.py").write_text("", newline="\n")
    repro = _ReproTest(test_path="test/test_bug_same.py", test_id="test/test_bug_same.py::case")
    R._adopt_authored_test(_candidate(repro), tmp_path, "?? test/test_bug_same.py\0")
    assert repro.test_id == "test/test_bug_same.py::case"  # untouched


def test_adopt_authored_test_gives_up_on_an_immutable_candidate(tmp_path):
    (tmp_path / "test").mkdir()
    (tmp_path / "test" / "test_bug_frozen.py").write_text("", newline="\n")
    repro = _FrozenReproTest()
    R._adopt_authored_test(_candidate(repro), tmp_path, "?? test/test_bug_frozen.py\0")
    assert repro.test_path == "test/test_bug_invented.py"


def test_adopt_authored_test_never_raises_on_malformed_porcelain(tmp_path):
    repro = _ReproTest()
    R._adopt_authored_test(_candidate(repro), tmp_path, None)  # split would raise
    assert repro.test_path == "test/test_bug_invented.py"


# ── module constants the safety perimeter depends on ────────────────────────


def test_git_safe_config_disables_hooks_and_the_fsmonitor():
    assert R._GIT_SAFE_CONFIG is R.GIT_SAFE_CONFIG
    assert "core.fsmonitor=false" in R._GIT_SAFE_CONFIG
    assert any(v.startswith("core.hooksPath=") for v in R._GIT_SAFE_CONFIG)


def test_agent_result_defaults_are_a_failure_shaped_empty_record():
    res = AgentResult(ok=False)
    assert (res.text, res.error, res.cost_usd, res.duration_s, res.raw) == ("", "", 0.0, 0.0, {})
