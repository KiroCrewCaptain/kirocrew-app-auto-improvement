"""What the gate's sandboxed child (the target repository's pytest) can reach.

What is pinned: ``_run`` hides the whole data home through the SDK's ``hide_data_home``,
named by the app's own context because it runs in the gateway's process, and keeps
exactly one folder open, the clone or worktree it runs in. The write-protected folders
outside the data home stay masked, and a folder that holds a data home, which the SDK
refuses to hide, is replaced by the folders in it. No visible-dir lift is ever passed.
Only on Windows, where no mask reaches any child, does a mask that cannot apply fall back
to an unmasked run; a refused working directory never does.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from auto_improvement.backend import _host, store
from auto_improvement.profiles.github_repo import profile as prof
from auto_improvement.spine import push_policy

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="no sandbox backend on Windows: every masked spawn refuses"
)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home directory of the test's own, so ``~/.kiro`` is the test's to lay out."""
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: path))
    return path


@pytest.fixture
def chokepoint(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict], list[dict]]:
    """The SDK's real checks, with the gateway's chokepoint recorded and no child run."""
    prepared: list[dict] = []
    ran: list[dict] = []

    def prepare(argv: list[str], tier: str, **kwargs: Any) -> tuple[list[str], dict, None]:
        prepared.append({"tier": tier, **kwargs})
        return ["/bin/wrapped", *argv], {"PATH": "/usr/bin"}, None

    def run_limited(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        ran.append(kwargs)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("kiro_crew.sandbox.sandboxed_spawn_argv", prepare)
    monkeypatch.setattr("kiro_crew.sandbox.credential_mask_applies", lambda _mode: True)
    monkeypatch.setattr("kiro_crew.sandbox.run_limited", run_limited)
    monkeypatch.delenv("KIROCREW_APP_NAME", raising=False)
    return prepared, ran


def _data_home() -> str:
    from kiro_crew.config.paths import config_dir

    return os.path.realpath(config_dir())


# ── the gate's spawn, through the SDK ───────────────────────────────────────


@_POSIX_ONLY
def test_a_worktree_in_the_scratch_folder_is_the_one_open_folder(
    shipped_data_home: Path, home: Path, chokepoint: tuple[list[dict], list[dict]]
) -> None:
    worktree = store.scratch_dir() / "worktrees" / "cand-1"
    worktree.mkdir(parents=True)
    (store.scratch_dir() / "o--r" / ".git").mkdir(parents=True)

    assert prof._run(["pytest", "-q"], cwd=worktree, timeout=5).returncode == 0

    prepared, ran = chokepoint
    (call,) = prepared
    real = os.path.realpath(worktree)
    assert call["tier"] == "strict"
    assert call["extra_private_dirs"] == (real,), "only the worktree is open"
    assert _data_home() in call["extra_hidden_dirs"], "the data home is not hidden"
    assert "extra_visible_dirs" not in call
    (run,) = ran
    assert run["cwd"] == real


@_POSIX_ONLY
def test_a_repository_outside_the_data_home_opens_no_window(
    home: Path, tmp_path: Path, chokepoint: tuple[list[dict], list[dict]]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prof._run(["pytest"], cwd=repo, timeout=5)
    prepared, ran = chokepoint
    (call,) = prepared
    assert "extra_private_dirs" not in call
    assert _data_home() in call["extra_hidden_dirs"]
    assert ran[0]["cwd"] == os.path.realpath(repo)


@_POSIX_ONLY
def test_without_the_apps_context_a_worktree_in_the_data_home_is_refused(
    shipped_data_home: Path,
    home: Path,
    chokepoint: tuple[list[dict], list[dict]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the gateway's process ``hide_data_home=True`` names no app, so the data home
    opens no folder: the context is what names it, and nothing runs without it."""
    worktree = store.scratch_dir() / "worktrees" / "cand-1"
    worktree.mkdir(parents=True)
    monkeypatch.setattr(_host, "bound", lambda: None)
    with pytest.raises(ValueError, match="needs the calling app"):
        prof._run(["pytest"], cwd=worktree, timeout=5)
    prepared, ran = chokepoint
    assert prepared == [] and ran == []


@_POSIX_ONLY
def test_the_write_protected_folders_beside_the_data_home_stay_hidden(
    shipped_data_home: Path, home: Path, chokepoint: tuple[list[dict], list[dict]]
) -> None:
    kiro = home / ".kiro"
    for name in ("agents", "hooks", "mates", "sessions", "steering"):
        (kiro / name).mkdir(parents=True)
    (kiro / "crew").mkdir()
    worktree = store.scratch_dir() / "worktrees" / "cand-1"
    worktree.mkdir(parents=True)

    prof._run(["pytest"], cwd=worktree, timeout=5)

    (call,) = chokepoint[0]
    for name in ("agents", "hooks", "mates", "sessions", "steering"):
        assert str(kiro / name) in call["extra_hidden_dirs"], name
    assert call["extra_private_dirs"] == (os.path.realpath(worktree),)


# ── where no mask applies ────────────────────────────────────────────────────


def _refusing(calls: list[dict], error: Exception):
    def fake(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(kwargs)
        if "hide_data_home" in kwargs:
            raise error
        return subprocess.CompletedProcess(argv, 0, "", "")

    return fake


def _no_backend() -> Exception:
    return prof.SandboxUnavailableError("no backend", kind="no_backend", detail="probe")


def test_on_windows_a_mask_that_cannot_apply_runs_the_step_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(prof, "IS_WINDOWS", True)
    monkeypatch.setattr(prof, "run_sandboxed", _refusing(calls, _no_backend()))
    assert prof._run(["tool"], cwd=tmp_path, timeout=5).returncode == 0
    masked, unmasked = calls
    assert "extra_hidden_dirs" in masked and "hide_data_home" in masked
    assert "extra_hidden_dirs" not in unmasked and "hide_data_home" not in unmasked
    assert unmasked["mode"] == "strict"
    assert "extra_visible_dirs" not in masked and "extra_visible_dirs" not in unmasked


def test_elsewhere_a_mask_that_cannot_apply_refuses_the_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(prof, "IS_WINDOWS", False)
    monkeypatch.setattr(prof, "run_sandboxed", _refusing(calls, _no_backend()))
    with pytest.raises(prof.SandboxUnavailableError):
        prof._run(["tool"], cwd=tmp_path, timeout=5)
    assert len(calls) == 1


def test_a_refused_working_directory_is_never_run_unmasked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(prof, "IS_WINDOWS", True)
    monkeypatch.setattr(prof, "run_sandboxed", _refusing(calls, ValueError("cwd refused")))
    with pytest.raises(ValueError, match="cwd refused"):
        prof._run(["tool"], cwd=tmp_path, timeout=5)
    assert len(calls) == 1


# ── the write-protected folders beside the data home ────────────────────────


def test_the_default_data_home_spellings_are_the_hosts() -> None:
    from kiro_crew import security

    assert push_policy.CREW_HOME_PREFIXES == tuple(security.crew_home_prefixes())


@pytest.fixture
def kiro(home: Path) -> Path:
    """``~/.kiro`` holding the default data home beside kiro-cli's own folders and a file."""
    path = home / ".kiro"
    for name in ("crew/apps/auto-improvement/data", "agents", "identities", "mates", "sessions"):
        (path / name).mkdir(parents=True)
    (path / "loose.json").write_text("{}", encoding="utf-8")
    return path


def _targets(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    monkeypatch.setattr(
        push_policy, "write_protected_targets", lambda: tuple(str(p) for p in paths)
    )


def test_a_folder_beside_the_data_home_is_kept(kiro: Path, monkeypatch) -> None:
    _targets(monkeypatch, kiro / "mates")
    assert push_policy.write_protected_targets_beside(None) == (str(kiro / "mates"),)


def test_a_folder_in_a_data_home_is_left_to_the_data_home_mask(
    kiro: Path, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    relocated = tmp_path / "relocated"
    (relocated / "sub").mkdir(parents=True)
    (home / ".kirocrew").mkdir()
    _targets(
        monkeypatch,
        kiro / "crew",
        kiro / "crew" / "apps",
        home / ".kirocrew",
        relocated / "sub",
    )
    assert push_policy.write_protected_targets_beside(relocated) == ()


def test_a_folder_that_holds_a_data_home_is_replaced_by_the_folders_beside_it(
    kiro: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.apps.backend_sdk import spawn

    _targets(monkeypatch, kiro, kiro / "mates")
    beside = push_policy.write_protected_targets_beside(_data_home())
    assert beside == tuple(str(kiro / n) for n in ("agents", "identities", "mates", "sessions"))
    assert [path for path in beside if spawn._ceiling_overlap(path) is not None] == []


def test_the_walk_follows_the_path_to_a_relocated_data_home(
    kiro: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = kiro / "deep" / "home"
    live.mkdir(parents=True)
    (kiro / "deep" / "other").mkdir()
    _targets(monkeypatch, kiro)
    beside = push_policy.write_protected_targets_beside(live)
    assert str(kiro / "deep" / "other") in beside
    assert str(kiro / "deep") not in beside
    assert not [path for path in beside if path.startswith(str(live))]


def test_a_link_is_hidden_by_its_name_and_never_followed(
    kiro: Path, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, kiro / "out", target_is_directory=True)
    os.symlink(home, kiro / "up", target_is_directory=True)
    os.symlink(kiro / "crew", kiro / "in", target_is_directory=True)
    _targets(monkeypatch, kiro)
    beside = push_policy.write_protected_targets_beside(None)
    assert str(kiro / "out") in beside
    assert str(kiro / "up") not in beside, "a link to a folder holding the data home"
    assert str(kiro / "in") not in beside, "a link into the data home"
    assert not [path for path in beside if path.startswith(str(kiro / "up") + os.sep)]
