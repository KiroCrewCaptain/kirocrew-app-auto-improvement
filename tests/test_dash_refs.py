"""A dash-led scope diff base or watcher head branch never reaches git as an option.

Real ``git`` against a repo in ``tmp_path``; no network. A dash-led
``scopeDiffBase`` would make ``git diff`` write a file (``--output=``); a dash-led
head branch would make ``git checkout`` detach HEAD. Ordinary refs work as before.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from auto_improvement.backend import pr_watchers
from auto_improvement.spine.agent_discovery import changed_py_files
from auto_improvement.spine.scope import scoped_relpaths


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


def _repo(root: Path) -> Path:
    """main with a.txt, origin/main at it, then feat/x adding b.txt and c.txt."""
    repo = root / "repo"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "a", cwd=repo)
    _git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=repo)
    _git("checkout", "-q", "-b", "feat/x", cwd=repo)
    for name in ("b.txt", "c.txt"):
        (repo / name).write_text(name, encoding="utf-8")
        _git("add", "-A", cwd=repo)
        _git("commit", "-q", "-m", name, cwd=repo)
    _git("checkout", "-q", "main", cwd=repo)
    _git("checkout", "-q", "feat/x", cwd=repo)
    return repo


def test_a_dash_led_scope_base_writes_no_file_and_scopes_to_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = set(p.name for p in repo.iterdir())
    assert scoped_relpaths(repo, "--output=out_a") == set()
    assert set(p.name for p in repo.iterdir()) == before


def test_ordinary_scope_bases_still_scope_the_diff(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha = _git("rev-parse", "main", cwd=repo).stdout.strip()
    assert scoped_relpaths(repo, "origin/main") == {"b.txt", "c.txt"}
    assert scoped_relpaths(repo, sha) == {"b.txt", "c.txt"}
    assert scoped_relpaths(repo, "HEAD~1") == {"c.txt"}
    assert scoped_relpaths(repo, "") is None
    assert scoped_relpaths(repo, "  ") is None


def test_a_dash_led_scope_base_gives_discovery_no_focus_and_writes_no_file(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    before = set(p.name for p in repo.iterdir())
    assert changed_py_files(repo, "--output=out_a") == []
    assert changed_py_files(repo, " --output=out_b") == []
    assert set(p.name for p in repo.iterdir()) == before


def test_ordinary_scope_bases_still_give_discovery_its_focus(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "d.py").write_text("x = 1\n", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "d", cwd=repo)
    sha = _git("rev-parse", "main", cwd=repo).stdout.strip()
    assert changed_py_files(repo, "origin/main") == ["d.py"]
    assert changed_py_files(repo, sha) == ["d.py"]
    assert changed_py_files(repo, "HEAD~1") == ["d.py"]
    assert changed_py_files(repo, "") == []


def test_a_dash_led_head_branch_fails_setup_with_a_reason(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    dest = tmp_path / "iso"
    clone, err = pr_watchers.setup_isolated_clone(str(repo), str(dest), branch="--detach")
    assert clone == ""
    assert "dash" in err
    assert not dest.exists()


def test_an_ordinary_head_branch_still_checks_out(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git("checkout", "-q", "main", cwd=repo)
    clone, err = pr_watchers.setup_isolated_clone(
        str(repo), str(tmp_path / "iso"), branch="feat/x", base_ref="main"
    )
    assert err == ""
    head = _git("symbolic-ref", "HEAD", cwd=Path(clone)).stdout.strip()
    assert head == "refs/heads/feat/x"
