"""Where the clones and worktrees live: the ``scratch`` folder of the app's data directory.

What is pinned: the root is ``<data_dir>/scratch``, never the data directory itself, and
``AUTO_IMPROVEMENT_SCRATCH`` may name another folder only strictly inside the data
directory once every link is resolved; anything else is refused, with no fallback. The
folder earlier versions used (``~/.autoimprove-scratch``) is named once in the log and
never read, moved or deleted, and a clone recorded anywhere outside the root reads as no
clone at all. The PR watchers' sweep and cleanup never remove through a link out of it.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from auto_improvement.backend import pr_watchers as W
from auto_improvement.backend import store

#: A folder name of the shape the PR watchers make for their clones.
_CLONE_SHAPED = "a" * 8 + "-" + "0" * 12


def _data() -> Path:
    return Path(os.path.realpath(store.data_dir()))


# ── the root ─────────────────────────────────────────────────────────────────


def test_the_root_is_the_scratch_folder_of_the_data_directory() -> None:
    root = store.scratch_path()
    assert root == _data() / store.SCRATCH_NAME
    assert not root.exists(), "the path alone creates nothing"
    assert store.scratch_dir() == root
    assert root.is_dir()


def test_the_production_layout_puts_it_in_the_apps_own_data_folder(
    shipped_data_home: Path,
) -> None:
    root = store.scratch_dir()
    assert root == Path(os.path.realpath(shipped_data_home)) / "scratch"


def test_an_override_inside_the_data_directory_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chosen = _data() / "big-disk" / "scratch"
    monkeypatch.setenv(store.SCRATCH_ENV, str(chosen))
    assert store.scratch_path() == chosen


def _another_apps_folder() -> str:
    from kiro_crew.config.paths import config_dir

    return str(Path(config_dir()) / "apps" / "another-app" / "data" / "scratch")


@pytest.mark.parametrize(
    "spell",
    [
        pytest.param(lambda data, _out: "scratch", id="a relative path"),
        pytest.param(lambda data, _out: os.path.join(data, "a", "..", "scratch"), id="a '..'"),
        pytest.param(lambda data, _out: str(data), id="the data directory itself"),
        pytest.param(lambda data, out: str(out), id="a folder outside it"),
        pytest.param(lambda _data, _out: _another_apps_folder(), id="another app's folder"),
    ],
)
def test_an_override_anywhere_else_is_refused_with_no_fallback(
    spell, shipped_data_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data()
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(store.SCRATCH_ENV, spell(data, tmp_path / "outside"))
    with pytest.raises(store.ScratchRootRefused, match=store.SCRATCH_ENV):
        store.scratch_path()
    with pytest.raises(store.ScratchRootRefused):
        store.scratch_dir()
    assert not (data / store.SCRATCH_NAME).exists(), "the refusal fell back to the default"
    assert issubclass(store.ScratchRootRefused, ValueError)


def test_an_override_through_a_link_out_of_the_data_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    data = _data()
    data.mkdir(parents=True, exist_ok=True)
    link = data / "link"
    os.symlink(outside, link, target_is_directory=True)
    monkeypatch.setenv(store.SCRATCH_ENV, str(link / "scratch"))
    with pytest.raises(store.ScratchRootRefused, match=store.SCRATCH_ENV):
        store.scratch_path()
    assert list(outside.iterdir()) == []


def test_a_scratch_folder_that_is_a_link_out_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    data = _data()
    data.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, data / store.SCRATCH_NAME, target_is_directory=True)
    with pytest.raises(store.ScratchRootRefused, match="does not lie inside"):
        store.scratch_path()
    clone = data / store.SCRATCH_NAME / "o--r"
    assert store.recorded_clone({"clone": str(clone)}) == ""
    assert store.lies_in_scratch(clone) is False


# ── the folder earlier versions used ────────────────────────────────────────


def test_the_old_home_folder_is_named_once_and_left_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path / "home"
    legacy = home / store.LEGACY_SCRATCH_NAME
    (legacy / "o--r" / ".git").mkdir(parents=True)
    (legacy / "o--r" / "unpushed.txt").write_text("kept", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(store, "_noted", set())

    with caplog.at_level(logging.INFO, logger=store.logger.name):
        root = store.scratch_dir()
        store.scratch_path()
        store.recorded_clone({"clone": str(legacy / "o--r")})

    notes = [r for r in caplog.records if "no longer used" in r.getMessage()]
    assert len(notes) == 1
    assert str(legacy) in notes[0].getMessage()
    assert root == _data() / store.SCRATCH_NAME
    assert sorted(p.name for p in legacy.iterdir()) == ["o--r"]
    assert sorted(p.name for p in (legacy / "o--r").iterdir()) == [".git", "unpushed.txt"]
    assert (legacy / "o--r" / "unpushed.txt").read_text(encoding="utf-8") == "kept"


def test_no_old_folder_logs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr(store, "_noted", set())
    with caplog.at_level(logging.INFO, logger=store.logger.name):
        store.scratch_path()
    assert not [r for r in caplog.records if "no longer used" in r.getMessage()]


# ── a recorded clone ────────────────────────────────────────────────────────


def test_a_recorded_clone_counts_only_strictly_inside_the_root(tmp_path: Path) -> None:
    inside = store.scratch_dir() / "o--r"
    assert store.recorded_clone({"clone": str(inside)}) == str(inside)
    assert store.recorded_clone({"clone": f"  {inside}  "}) == str(inside)
    assert store.recorded_clone({"clone": str(tmp_path / ".autoimprove-scratch" / "o--r")}) == ""
    assert store.recorded_clone({"clone": str(store.scratch_path())}) == ""
    assert store.recorded_clone({"clone": str(_data())}) == ""
    assert store.recorded_clone({"clone": "   "}) == ""
    assert store.recorded_clone({}) == ""
    assert store.recorded_clone(None) == ""


def test_a_recorded_clone_through_a_link_out_of_the_root_is_none(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = store.scratch_dir() / "o--r"
    os.symlink(elsewhere, link, target_is_directory=True)
    assert store.lies_in_scratch(link) is False
    assert store.recorded_clone({"clone": str(link)}) == ""


def test_a_recorded_clone_under_a_refused_root_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inside = store.scratch_dir() / "o--r"
    monkeypatch.setenv(store.SCRATCH_ENV, str(tmp_path / "outside"))
    assert store.lies_in_scratch(inside) is False
    assert store.recorded_clone({"clone": str(inside)}) == ""


# ── the PR watchers' clones ─────────────────────────────────────────────────


def _link_the_watcher_clones_out(tmp_path: Path) -> Path:
    """``scratch/pr_clones`` as a link to a folder outside, holding a clone-shaped folder."""
    outside = tmp_path / "outside"
    (outside / _CLONE_SHAPED).mkdir(parents=True)
    (outside / _CLONE_SHAPED / "keep.txt").write_text("kept", encoding="utf-8")
    os.symlink(outside, store.scratch_dir() / "pr_clones", target_is_directory=True)
    return outside / _CLONE_SHAPED


def test_the_default_sweep_never_removes_through_a_link_out_of_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(W.get_registry(), "_clones_root", None)
    victim = _link_the_watcher_clones_out(tmp_path)
    assert W.sweep_orphan_clones() == 0
    assert (victim / "keep.txt").read_text(encoding="utf-8") == "kept"


def test_the_default_sweep_removes_an_orphan_inside_the_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(W.get_registry(), "_clones_root", None)
    orphan = store.scratch_dir() / "pr_clones" / _CLONE_SHAPED
    orphan.mkdir(parents=True)
    assert W.sweep_orphan_clones() == 1
    assert not orphan.exists()


def test_the_default_sweep_with_a_refused_root_removes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(W.get_registry(), "_clones_root", None)
    monkeypatch.setenv(store.SCRATCH_ENV, str(tmp_path / "outside"))
    assert W.sweep_orphan_clones() == 0
    assert not (tmp_path / "outside").exists()


def test_a_watcher_cleanup_never_removes_through_a_link_out_of_the_root(
    tmp_path: Path,
) -> None:
    reg = W.PRWatcherRegistry(autostart=False, isolate_clone=False)
    fp = "fp-linked"
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, store.scratch_dir() / "pr_clones", target_is_directory=True)
    clone = Path(reg._clone_dir(fp))
    clone.mkdir()
    (clone / "keep.txt").write_text("kept", encoding="utf-8")
    reg._cleanup_clone(W.WatcherState(fp=fp, pr="x"), str(clone))
    assert (outside / clone.name / "keep.txt").read_text(encoding="utf-8") == "kept"


def test_a_watcher_cleanup_removes_its_own_clone_inside_the_root() -> None:
    reg = W.PRWatcherRegistry(autostart=False, isolate_clone=False)
    fp = "fp-own"
    clone = Path(reg._clone_dir(fp))
    clone.mkdir(parents=True)
    reg._cleanup_clone(W.WatcherState(fp=fp, pr="x"), str(clone))
    assert not clone.exists()
