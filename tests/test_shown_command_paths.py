"""A path in the test command handed to the fix-writing agent stays one word.

The agent runs the command as written. Unquoted, a folder named ``my (copy)`` is a
bash syntax error and a space splits the path in two, so each path in it goes through
the profile's ``_shell_quoted``.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from auto_improvement.profiles.github_repo import profile as gp
from kiro_crew.testing.wait import default_timeout

#: A folder name holding each character a shell reads as syntax or a word break here.
_AWKWARD = "my (copy) $HOME's +x"

posix_shell = pytest.mark.skipif(sys.platform == "win32", reason="bash parses the command")


def _assert_one_word(command: str, path: str) -> None:
    try:
        words = shlex.split(command)
    except ValueError as unparsed:
        pytest.fail(f"{command!r} does not split into words: {unparsed}")
    assert path in words, command
    parsed = subprocess.run(
        ["bash", "-n", "-c", command],
        capture_output=True,
        timeout=default_timeout(),
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    assert parsed.returncode == 0, parsed.stderr


@pytest.mark.parametrize("path", [_AWKWARD, f"/x/{_AWKWARD}/y", "/plain/path"])
def test_a_quoted_path_reads_back_as_one_word_on_posix(monkeypatch, path: str) -> None:
    monkeypatch.setattr(gp.platform_compat, "IS_WINDOWS", False)
    assert shlex.split(gp._shell_quoted(path)) == [path]


def test_a_plain_path_is_left_bare_whether_it_is_a_str_or_a_path(monkeypatch) -> None:
    monkeypatch.setattr(gp.platform_compat, "IS_WINDOWS", False)
    plain = "/plain/path"
    assert gp._shell_quoted(plain) == gp._shell_quoted(PurePosixPath(plain)) == plain


def test_a_quoted_path_takes_windows_quoting_on_windows(monkeypatch) -> None:
    monkeypatch.setattr(gp.platform_compat, "IS_WINDOWS", True)
    assert gp._shell_quoted("C:\\Program Files\\python.exe") == '"C:\\Program Files\\python.exe"'
    assert gp._shell_quoted("C:\\tools\\python.exe") == "C:\\tools\\python.exe"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("C:\\Users\\a\u3000b\\repo", '"C:\\Users\\a\u3000b\\repo"'),
        ("C:\\Users\\a\u00a0b\\repo", '"C:\\Users\\a\u00a0b\\repo"'),
        ("C:\\Users\\a\u3000b\\", '"C:\\Users\\a\u3000b\\\\"'),
    ],
    ids=["ideographic-space", "no-break-space", "closing-backslash"],
)
def test_a_windows_path_holding_a_non_ascii_space_is_quoted_too(
    monkeypatch, path: str, expected: str
) -> None:
    """PowerShell ends a bare word at any Unicode space, not only the two list2cmdline sees."""
    monkeypatch.setattr(gp.platform_compat, "IS_WINDOWS", True)
    assert gp._shell_quoted(path) == expected


@posix_shell
def test_the_agent_test_hint_runs_from_a_worktree_with_awkward_folder_names(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / _AWKWARD / "repo"
    worktree.mkdir(parents=True)
    hint = gp.PytestBugRunner().agent_test_hint(worktree)
    command = hint.replace("<test_path>", "tests/test_x.py")
    _assert_one_word(command, str(worktree))
    assert sys.executable in shlex.split(command)
