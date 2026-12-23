"""The attributes pin over git metadata it cannot read as UTF-8 text.

The agent can write every file under ``.git``. Windows PowerShell 5.1 saves ``>``
redirects as UTF-16 with a byte-order mark, so a non-UTF-8 file there is ordinary.
The pin must then re-pin the file or refuse with ``GitSafetyError``; any other
exception skips the callers' fail-closed handling.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any, Callable

import pytest

from auto_improvement.backend import pr_watchers as W
from auto_improvement.backend import store
from auto_improvement.spine import git_safety

from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

_UTF16 = "* -diff\r\n".encode("utf-16")
_PIN = git_safety._ATTRIBUTES_PIN.encode("utf-8")


@pytest.fixture(autouse=True)
def _isolated_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "app-data"
    data.mkdir()
    home = tmp_path / "crew-home"
    home.mkdir()
    monkeypatch.setenv("KIROCREW_HOME", str(home))
    monkeypatch.setattr(store, "data_dir", lambda: data)


def _git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True, timeout=FALLBACK_TIMEOUT_SECS)


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _git("init", "-q", str(root))
    return root


def _worktree(tmp_path: Path) -> tuple[Path, Path]:
    main = _repo(tmp_path)
    _git(
        "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@t",
        "commit", "-q", "--allow-empty", "-m", "base",
    )
    wt = tmp_path / "wt"
    _git("-C", str(main), "worktree", "add", "-q", str(wt))
    per = Path((wt / ".git").read_text(encoding="utf-8").split("gitdir:", 1)[1].strip())
    return wt, per


def _attributes(root: Path) -> Path:
    attrs = root / ".git" / "info" / "attributes"
    attrs.parent.mkdir(parents=True, exist_ok=True)
    return attrs


def test_a_utf16_attributes_file_is_re_pinned(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    attrs = _attributes(root)
    attrs.write_bytes(_UTF16)
    git_safety.require_pinned(root)
    assert attrs.read_bytes() == _PIN


def test_a_hardlinked_utf16_attributes_file_is_replaced_not_written_through(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    attrs = _attributes(root)
    outside = tmp_path / "outside"
    outside.write_bytes(_UTF16)
    try:
        os.link(outside, attrs)
    except OSError as exc:
        pytest.skip(f"hard links unavailable here: {exc}")
    git_safety.require_pinned(root)
    assert attrs.read_bytes() == _PIN
    assert outside.read_bytes() == _UTF16


def _overwrite(path: Path, data: bytes) -> None:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    path.unlink()
    path.write_bytes(data)


def _utf16_dot_git(wt: Path, per: Path) -> None:
    _overwrite(wt / ".git", "gitdir: x\n".encode("utf-16"))


def _nul_dot_git(wt: Path, per: Path) -> None:
    _overwrite(wt / ".git", b"gitdir: /nonexistent/a\x00b\n")


def _utf16_backpointer(wt: Path, per: Path) -> None:
    _overwrite(per / "gitdir", "x\n".encode("utf-16"))


def _utf16_commondir(wt: Path, per: Path) -> None:
    _overwrite(per / "commondir", "../..\n".encode("utf-16"))


@pytest.mark.parametrize(
    ("spoil", "cause"),
    [
        (_utf16_dot_git, UnicodeDecodeError),
        (_nul_dot_git, ValueError),
        (_utf16_backpointer, UnicodeDecodeError),
        (_utf16_commondir, UnicodeDecodeError),
    ],
    ids=["dot-git-utf16", "dot-git-nul", "backpointer-utf16", "commondir-utf16"],
)
def test_unreadable_worktree_metadata_is_refused(
    tmp_path: Path, spoil: Callable[[Path, Path], None], cause: type[Exception]
) -> None:
    wt, per = _worktree(tmp_path)
    spoil(wt, per)
    with pytest.raises(git_safety.GitSafetyError, match="cannot read the git metadata") as exc:
        git_safety.require_pinned(wt)
    assert type(exc.value.__cause__) is cause


def test_a_dot_git_file_that_cannot_be_opened_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt, _ = _worktree(tmp_path)
    dot_git = wt / ".git"
    real_read_text = Path.read_text

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == dot_git:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    with pytest.raises(git_safety.GitSafetyError, match="cannot read the git metadata") as exc:
        git_safety.require_pinned(wt)
    assert isinstance(exc.value.__cause__, PermissionError)


@pytest.mark.parametrize(
    "content",
    ["gitdir: x\n".encode("utf-16"), b"gitdir: /nonexistent/a\x00b\n"],
    ids=["utf16", "nul"],
)
def test_the_gitlink_shortcut_defers_to_the_probe_on_an_unreadable_dot_git(
    tmp_path: Path, content: bytes
) -> None:
    (tmp_path / ".git").write_bytes(content)
    assert git_safety._index_may_hold_gitlink(tmp_path) is True


def test_the_watchers_post_turn_check_survives_a_utf16_attributes_file(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _git("-C", str(root), "remote", "add", "origin", "https://example.invalid/o/r.git")
    W.neutralize_origin(str(root))
    attrs = _attributes(root)
    attrs.write_bytes(_UTF16)
    assert W.assert_origin_neutralized(str(root)) == (True, [])
    assert attrs.read_bytes() == _PIN


def test_the_watchers_post_turn_check_still_reads_origin_past_a_utf16_attributes_file(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    url = "https://example.invalid/o/r.git"
    _git("-C", str(root), "remote", "add", "origin", url)
    _attributes(root).write_bytes(_UTF16)
    ok, offenders = W.assert_origin_neutralized(str(root))
    assert ok is False and url in offenders


class _Result:
    ok = True
    text = "done"
    error = ""


class _Runner:
    def run(self, prompt: str, **kwargs: Any) -> _Result:
        return _Result()


def test_an_unexpected_post_turn_error_marks_the_clone_as_holding_unexported_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = W.PRWatcherRegistry(autostart=False, isolate_clone=True)
    st = W.WatcherState(fp="fp1", pr="https://github.com/o/r/pull/1", base_ref="main")
    with reg._lock:
        reg._watchers["fp1"] = st

    def boom(_state: Any, _clone: str) -> bool:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(reg, "_verify_isolation", boom)
    monkeypatch.setattr(
        reg, "_export_is_durable", lambda *a: pytest.fail("must not run git again")
    )
    with pytest.raises(RuntimeError, match="unexpected"):
        reg._run_agent_pass(st, str(tmp_path), {}, _Runner(), 1)
    assert st.unexported_work is True
