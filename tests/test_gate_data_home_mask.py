"""What the gate's sandboxed child (the target repository's pytest) can reach.

What is pinned: ``_run``, through the gate's child (``spine/gate_child.py``), hides the
whole data home through the SDK's ``hide_data_home``, named by the app's own context
because it runs in the gateway's process, and keeps exactly one folder open, the clone or
worktree it runs in. The write-protected folders outside the data home stay masked, and a
folder that holds a data home, which the SDK refuses to hide even when the live data home
is elsewhere, is replaced by the folders in it. A write-protected folder missing from it
is made first, empty and owner-only, and never through a link below that folder, so a real
child cannot plant a file there; a linked ``~/.kiro`` is followed at that one level, and a
folder is named where its link resolves. One that is still not a folder the mask hides (a
file or a broken link at its name) refuses the step. No visible-dir lift is ever passed.
The spawn also passes ``hide_kiro_home=True`` (App Kit level 94), which
hides kiro-cli's own folders whole. A refusal of that mask refuses the step and is never
retried with the smaller mask.
Only on Windows, where no mask reaches any child, does a mask that cannot apply fall back
to an unmasked run; a refused working directory or folder never does.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from auto_improvement.backend import _host, deps, store
from auto_improvement.profiles.github_repo import profile as prof
from auto_improvement.spine import gate_child, push_policy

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
    return gate_child.SandboxUnavailableError("no backend", kind="no_backend", detail="probe")


def test_on_windows_a_mask_that_cannot_apply_runs_the_step_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(gate_child, "IS_WINDOWS", True)
    monkeypatch.setattr(gate_child, "run_sandboxed", _refusing(calls, _no_backend()))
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
    monkeypatch.setattr(gate_child, "IS_WINDOWS", False)
    monkeypatch.setattr(gate_child, "run_sandboxed", _refusing(calls, _no_backend()))
    with pytest.raises(gate_child.SandboxUnavailableError):
        prof._run(["tool"], cwd=tmp_path, timeout=5)
    assert len(calls) == 1


def test_a_refused_working_directory_is_never_run_unmasked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(gate_child, "IS_WINDOWS", True)
    monkeypatch.setattr(gate_child, "run_sandboxed", _refusing(calls, ValueError("cwd refused")))
    with pytest.raises(ValueError, match="cwd refused"):
        prof._run(["tool"], cwd=tmp_path, timeout=5)
    assert len(calls) == 1


# ── kiro-cli's own folders (App Kit level 94) ───────────────────────────────


def _sdk_run(calls: list[dict], error: Exception | None = None):
    """``run_sandboxed``, recording each call; *error* is raised for a masked one."""

    def fake(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(kwargs)
        if error is not None and "hide_kiro_home" in kwargs:
            raise error
        return subprocess.CompletedProcess(argv, 0, "", "")

    return fake


def test_the_gate_hides_kiro_clis_folders_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(gate_child, "run_sandboxed", _sdk_run(calls))
    assert prof._run(["tool"], cwd=tmp_path, timeout=5).returncode == 0
    (call,) = calls
    assert call["hide_kiro_home"] is True
    assert call["hide_data_home"] is _host.bound(), "the keyword goes beside hide_data_home"
    assert "extra_hidden_dirs" in call
    assert call["mode"] == "strict"


def test_the_gates_child_passes_every_argument_it_passed_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every keyword of the gate's sandbox call, its mask from ``gate_child.gate_mask``
    spread in as it is: the call the gate made when it built the mask itself."""
    calls: list[dict] = []
    monkeypatch.setattr(gate_child, "run_sandboxed", _sdk_run(calls))
    assert prof._run(["tool"], cwd=tmp_path, timeout=5, env={"A": "1"}).returncode == 0
    (call,) = calls
    data_home = _host.seam("data_home", level=26)
    assert call == {
        "mode": "strict",
        "env": push_policy.strip_credential_env({**os.environ, "A": "1"}),
        "cwd": str(tmp_path.resolve()),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "timeout": 5,
        "extra_hidden_dirs": push_policy.write_protected_targets_beside(data_home),
        "hide_data_home": _host.bound(),
        "hide_kiro_home": True,
    }


def test_a_refused_kiro_folder_mask_refuses_the_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A layout the keyword refuses (``~/.kiro/crew`` linked to the data home, say) stops
    the step; it is never retried with only the data home hidden."""
    calls: list[dict] = []
    monkeypatch.setattr(gate_child, "IS_WINDOWS", False)
    monkeypatch.setattr(gate_child, "run_sandboxed", _sdk_run(calls, _no_backend()))
    with pytest.raises(gate_child.SandboxUnavailableError):
        prof._run(["tool"], cwd=tmp_path, timeout=5)
    (call,) = calls
    assert call["hide_kiro_home"] is True


def test_on_windows_the_unmasked_fallback_carries_no_mask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(gate_child, "IS_WINDOWS", True)
    monkeypatch.setattr(gate_child, "run_sandboxed", _sdk_run(calls, _no_backend()))
    assert prof._run(["tool"], cwd=tmp_path, timeout=5).returncode == 0
    masked, unmasked = calls
    assert masked["hide_kiro_home"] is True and "hide_data_home" in masked
    assert "hide_kiro_home" not in unmasked and "hide_data_home" not in unmasked
    assert unmasked["mode"] == "strict"


def test_on_windows_the_unmasked_retry_repeats_every_other_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry drops the three mask keywords and nothing else: the same argv, mode,
    environment, working directory, capture and timeout as the masked call."""
    seen: list[tuple[list[str], dict]] = []

    def fake(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((list(argv), kwargs))
        if "hide_data_home" in kwargs:
            raise _no_backend()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(gate_child, "IS_WINDOWS", True)
    monkeypatch.setattr(gate_child, "run_sandboxed", fake)
    assert prof._run(["tool", "-q"], cwd=tmp_path, timeout=5, env={"A": "1"}).returncode == 0
    (masked_argv, masked), (retry_argv, retry) = seen
    assert masked_argv == retry_argv == ["tool", "-q"]
    mask = {"extra_hidden_dirs", "hide_data_home", "hide_kiro_home"}
    assert set(masked) - set(retry) == mask
    assert retry == {name: value for name, value in masked.items() if name not in mask}
    assert retry["mode"] == "strict" and retry["cwd"] == str(tmp_path.resolve())
    assert retry["env"]["A"] == "1" and retry["timeout"] == 5


@_POSIX_ONLY
def test_the_sdk_hands_the_kiro_folder_itself_to_the_chokepoint(
    shipped_data_home: Path,
    home: Path,
    chokepoint: tuple[list[dict], list[dict]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the SDK's real checks, ``~/.kiro`` itself is hidden, not only the folders
    in it, so a file directly in it is hidden too; the worktree stays the one open folder.
    Skipped while the pinned host predates the app's level."""
    if _host.sdk_seam_level() < _host.REQUIRED_SDK_LEVEL:
        pytest.skip("the pinned Kiro Crew predates the app's App Kit level")
    monkeypatch.delenv("KIRO_HOME", raising=False)
    kiro = home / ".kiro"
    (kiro / "agents").mkdir(parents=True)
    (kiro / "loose.json").write_text("{}", encoding="utf-8")
    worktree = store.scratch_dir() / "worktrees" / "cand-1"
    worktree.mkdir(parents=True)

    prof._run(["pytest"], cwd=worktree, timeout=5)

    (call,) = chokepoint[0]
    assert os.path.realpath(kiro) in call["extra_hidden_dirs"]
    assert call["extra_private_dirs"] == (os.path.realpath(worktree),)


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


def test_a_relocated_data_home_still_leaves_the_kiro_folder_unhideable_whole(
    home: Path,
) -> None:
    """The SDK names the ceilings at both default spellings whether or not they exist, so
    ``~/.kiro`` overlaps one by name even when the live data home is elsewhere: masking it
    whole would refuse every gate run. It is split, and what it is split into is accepted."""
    from kiro_crew.apps.backend_sdk import spawn
    from kiro_crew.config.paths import config_dir

    kiro = home / ".kiro"
    for name in ("agents", "hooks"):
        (kiro / name).mkdir(parents=True)
    assert not (kiro / "crew").exists()
    assert os.path.commonpath([_data_home(), os.path.realpath(home)]) != os.path.realpath(home)

    with pytest.raises(ValueError, match="overlaps"):
        spawn._caller_hidden((str(kiro),), False)
    beside = push_policy.write_protected_targets_beside(config_dir())
    assert str(kiro) not in beside
    assert {str(kiro / "agents"), str(kiro / "hooks")} <= set(beside)
    assert spawn._caller_hidden(beside, False) == beside


# ── the write-protected folders a split folder lacks ────────────────────────


def _made_names(kiro: Path, made: tuple[str, ...]) -> set[str]:
    return {Path(path).relative_to(kiro).as_posix() for path in made}


@_POSIX_ONLY
@pytest.mark.parametrize("with_default_home", [False, True], ids=["relocated", "default folder"])
def test_each_missing_folder_is_made_empty_and_owner_only(
    home: Path, with_default_home: bool
) -> None:
    kiro = home / ".kiro"
    kiro.mkdir()
    if with_default_home:
        (kiro / "crew").mkdir()

    folders = push_policy.make_write_protected_folders(_data_home())

    # Directory rows made themselves, file rows' folders made, the default data home's
    # own folder made when it is not there (hide_data_home then hides it whole).
    expected = {"agents", "hooks", "mates", "settings"} | (set() if with_default_home else {"crew"})
    assert expected <= _made_names(kiro, folders.made)
    for path in map(Path, folders.made):
        assert path.is_dir() and not path.is_symlink(), path
        assert list(path.iterdir()) == [], path
        assert stat.S_IMODE(path.lstat().st_mode) & 0o077 == 0, path
    beside = push_policy.write_protected_targets_beside(_data_home())
    for name in expected - {"crew"}:
        assert str(kiro / name) in beside, name
    assert str(kiro / "crew") not in beside, "the data home is hidden by hide_data_home"
    assert {"agents", "hooks", "mates", "settings", "crew"} <= {
        Path(folder).name for folder, _ in folders.required
    }
    assert folders.unmet(beside) == ()
    assert push_policy.make_write_protected_folders(_data_home()).made == ()


@_POSIX_ONLY
def test_no_folder_is_made_where_the_mask_does_not_split(home: Path) -> None:
    """With no ``~/.kiro`` the mask never reached a folder there, before or now."""
    nothing = push_policy.make_write_protected_folders(_data_home())
    assert nothing == push_policy.WriteProtectedFolders(), "nothing made, nothing required"
    assert not (home / ".kiro").exists()


@_POSIX_ONLY
def test_a_link_or_a_file_at_a_folders_name_is_left_as_it_is(home: Path, tmp_path: Path) -> None:
    kiro = home / ".kiro"
    kiro.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere / "hooks", kiro / "hooks", target_is_directory=True)
    os.symlink(elsewhere, kiro / "mates", target_is_directory=True)
    (kiro / "agents").write_text("not a folder", encoding="utf-8")

    folders = push_policy.make_write_protected_folders(_data_home())

    assert not {"agents", "hooks", "mates"} & _made_names(kiro, folders.made)
    assert list(elsewhere.iterdir()) == []
    assert (kiro / "hooks").is_symlink() and (kiro / "mates").is_symlink()
    assert (kiro / "agents").read_text(encoding="utf-8") == "not a folder"
    # The broken link and the file are what the gate then refuses; the link to a folder is
    # hidden by its name.
    beside = push_policy.write_protected_targets_beside(_data_home())
    assert str(kiro / "mates") in beside
    assert set(folders.unmet(beside)) == {str(kiro / "hooks"), str(kiro / "agents")}


@_POSIX_ONLY
def test_a_linked_kiro_folder_is_followed_at_that_one_level(home: Path, tmp_path: Path) -> None:
    """A linked ``~/.kiro`` is the split folder itself: the missing folders are made in the
    folder it reaches, empty and owner-only, and hidden there by their resolved names."""
    real = tmp_path / "real-kiro"
    real.mkdir()
    kiro = home / ".kiro"
    os.symlink(real, kiro, target_is_directory=True)

    folders = push_policy.make_write_protected_folders(_data_home())

    expected = {"agents", "hooks", "mates", "settings", "crew"}
    assert expected <= _made_names(kiro, folders.made)
    for name in expected:
        made = real / name
        assert made.is_dir() and not made.is_symlink(), name
        assert list(made.iterdir()) == [], name
        assert stat.S_IMODE(made.lstat().st_mode) & 0o077 == 0, name
    assert kiro.is_symlink(), "the link itself is left as it is"
    beside = push_policy.write_protected_targets_beside(_data_home())
    for name in expected - {"crew"}:
        assert os.path.join(os.path.realpath(real), name) in beside, name
    assert folders.unmet(beside) == ()
    assert push_policy.make_write_protected_folders(_data_home()).made == ()


@_POSIX_ONLY
def test_a_link_on_the_way_stops_the_folder(tmp_path: Path) -> None:
    base = tmp_path / "base"
    base.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, base / "a", target_is_directory=True)
    (base / "c").write_text("x", encoding="utf-8")

    assert push_policy._mkdirs_nofollow(str(base), ("a", "b")) == []
    assert list(elsewhere.iterdir()) == []
    assert push_policy._mkdirs_nofollow(str(base), ("c", "d")) == []
    assert (base / "c").read_text(encoding="utf-8") == "x"
    made = push_policy._mkdirs_nofollow(str(base), ("e", "f"))
    assert made == [str(base / "e"), str(base / "e" / "f")]
    # The base alone is followed: it is a split folder, a linked ``~/.kiro``.
    os.symlink(base, tmp_path / "linked-base", target_is_directory=True)
    assert push_policy._mkdirs_nofollow(str(tmp_path / "linked-base"), ("g",)) == [
        str(tmp_path / "linked-base" / "g")
    ]
    assert (base / "g").is_dir()
    assert push_policy._mkdirs_nofollow(str(tmp_path / "linked-base"), ("a", "h")) == []
    assert list(elsewhere.iterdir()) == []


@_POSIX_ONLY
def test_the_gate_makes_the_missing_folders_before_it_hides_them(
    shipped_data_home: Path, home: Path, chokepoint: tuple[list[dict], list[dict]]
) -> None:
    kiro = home / ".kiro"
    kiro.mkdir()
    worktree = store.scratch_dir() / "worktrees" / "cand-1"
    worktree.mkdir(parents=True)

    prof._run(["pytest"], cwd=worktree, timeout=5)

    (call,) = chokepoint[0]
    for name in ("agents", "hooks", "mates", "settings"):
        assert (kiro / name).is_dir(), name
        assert str(kiro / name) in call["extra_hidden_dirs"], name
    assert call["extra_private_dirs"] == (os.path.realpath(worktree),)


@_POSIX_ONLY
@pytest.mark.parametrize(
    "shape", ["broken link", "file", "broken data home link"], ids=lambda shape: shape
)
def test_a_folder_name_the_mask_cannot_hide_refuses_the_gate(
    shipped_data_home: Path,
    home: Path,
    tmp_path: Path,
    chokepoint: tuple[list[dict], list[dict]],
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
) -> None:
    """A broken link or a file at a write-protected folder's name leaves a folder no mask
    hides, so the step is refused, naming it, before any child is prepared; there is no
    unmasked fallback, even where a mask that cannot apply has one."""
    kiro = home / ".kiro"
    kiro.mkdir()
    nowhere = tmp_path / "nowhere"
    if shape == "file":
        at = kiro / "agents"
        at.write_text("not a folder", encoding="utf-8")
    else:
        at = kiro / ("hooks" if shape == "broken link" else "crew")
        os.symlink(nowhere, at, target_is_directory=True)
    worktree = store.scratch_dir() / "worktrees" / "cand-1"
    worktree.mkdir(parents=True)
    monkeypatch.setattr(gate_child, "IS_WINDOWS", True)

    with pytest.raises(push_policy.WriteProtectedFolderRefused, match=re.escape(str(at))):
        prof._run(["pytest"], cwd=worktree, timeout=5)

    prepared, ran = chokepoint
    assert prepared == [] and ran == []
    assert not nowhere.exists(), "nothing is made where a broken link points"
    assert at.is_symlink() or at.read_text(encoding="utf-8") == "not a folder"


@pytest.fixture
def unlistable_kiro(home: Path):
    """``~/.kiro`` holding the default data home, write and search only (``0300``).

    Its mode is restored on teardown, so ``tmp_path`` can be removed.
    """
    kiro = home / ".kiro"
    (kiro / "crew").mkdir(parents=True)
    kiro.chmod(0o300)
    try:
        yield kiro
    finally:
        kiro.chmod(0o700)


@_POSIX_ONLY
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root lists a folder whatever its mode"
)
def test_a_folder_holding_a_data_home_that_cannot_be_listed_refuses_the_gate(
    shipped_data_home: Path,
    unlistable_kiro: Path,
    chokepoint: tuple[list[dict], list[dict]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk splits a folder that holds a data home only once it lists it. One it
    cannot list would be masked neither whole nor folder by folder, so the step is refused,
    naming that folder, before any child is prepared; there is no unmasked fallback."""
    worktree = store.scratch_dir() / "worktrees" / "cand-1"
    worktree.mkdir(parents=True)
    monkeypatch.setattr(gate_child, "IS_WINDOWS", True)

    with pytest.raises(push_policy.WriteProtectedFolderRefused) as refused:
        prof._run(["pytest"], cwd=worktree, timeout=5)

    assert refused.value.folders == (str(unlistable_kiro),)
    assert f"{unlistable_kiro} (a folder that holds a data home and could not be listed)" in str(
        refused.value
    )
    prepared, ran = chokepoint
    assert prepared == [] and ran == []


@_POSIX_ONLY
def test_a_link_to_a_folder_at_a_folders_name_is_hidden_by_that_name(
    shipped_data_home: Path,
    home: Path,
    tmp_path: Path,
    chokepoint: tuple[list[dict], list[dict]],
) -> None:
    kiro = home / ".kiro"
    kiro.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, kiro / "mates", target_is_directory=True)
    worktree = store.scratch_dir() / "worktrees" / "cand-1"
    worktree.mkdir(parents=True)

    prof._run(["pytest"], cwd=worktree, timeout=5)

    (call,) = chokepoint[0]
    assert str(kiro / "mates") in call["extra_hidden_dirs"]
    assert list(elsewhere.iterdir()) == []


def test_the_rows_directly_in_the_kiro_folder_are_its_two_folders(home: Path) -> None:
    """A row directly in ``~/.kiro`` with no extension is made as a folder there, so each
    such row the gateway lists must name one: today kiro-cli's ``agents`` and ``hooks``."""
    kiro = home / ".kiro"
    direct = {row.name for row in push_policy._masked_rows() if row.parent == kiro}
    assert {name for name in direct if not Path(name).suffix} == {"agents", "hooks"}


#: The mask keywords the SDK hands the gateway's chokepoint, which the host's planner takes.
_PLANNED = (
    "extra_hidden_dirs",
    "extra_private_dirs",
    "extra_private_dir_ids",
    "extra_readonly_windows",
    "extra_expose_files",
)


@_POSIX_ONLY
def test_through_a_linked_kiro_folder_both_backends_mask_each_folder(
    shipped_data_home: Path,
    home: Path,
    tmp_path: Path,
    chokepoint: tuple[list[dict], list[dict]],
) -> None:
    """The folders under a linked ``~/.kiro`` reach the host's plan for either backend by
    the folder's own resolved name, the one a Seatbelt rule matches and a namespace bind
    lands on. Planned with the pinned host's planner, so it runs where no backend reaches
    a child (the ubuntu runners); the real child below runs where one does."""
    from kiro_crew import sandbox_argv, sandbox_plan, sandbox_seatbelt

    real = tmp_path / "real-kiro"
    real.mkdir()
    os.symlink(real, home / ".kiro", target_is_directory=True)
    worktree = store.scratch_dir() / "worktrees" / "cand-1"
    worktree.mkdir(parents=True)

    prof._run(["pytest"], cwd=worktree, timeout=5)

    (call,) = chokepoint[0]
    resolved = os.path.realpath(real)
    folders = [os.path.join(resolved, name) for name in ("agents", "hooks", "mates", "settings")]
    for folder in folders:
        assert folder in call["extra_hidden_dirs"], folder
        assert os.path.realpath(folder) == folder, "no link is left on the way to it"
    masks = {key: call[key] for key in _PLANNED if key in call}
    for backend in (sandbox_plan.BACKEND_NAMESPACE, sandbox_plan.BACKEND_SEATBELT):
        plan = sandbox_argv._spawn_plan(backend, "strict", **masks)
        placed = {m.path for m in plan.masks if m.origin == "caller" and not m.cancelled}
        assert set(folders) <= placed, backend
    profile_text = sandbox_seatbelt.render_seatbelt_profile(
        sandbox_argv._spawn_plan(sandbox_plan.BACKEND_SEATBELT, "strict", **masks)
    )
    for folder in folders:
        assert f'(deny file-write* (subpath "{folder}"))' in profile_text, folder


def _masks_reach_a_child() -> bool:
    if sys.platform == "win32":
        return False
    try:
        from kiro_crew import sandbox

        return bool(sandbox.credential_mask_applies("strict"))
    except Exception:  # noqa: BLE001 - no backend to probe is no backend
        return False


#: Tries to make each folder it is given and plant a file in it, then writes one file in
#: its own working directory, the one write that must land.
_PLANT = """
import os, sys
for folder in sys.argv[1:]:
    try:
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "planted.json"), "w") as out:
            out.write("{}")
    except OSError:
        pass
with open("landed.txt", "w") as out:
    out.write("ok")
print("ran")
"""

#: The name ``_PLANT`` writes in each folder it can make.
_PLANTED = "planted.json"


def _child_plants(kiro: Path) -> list[str]:
    """What ``_PLANT`` left under *kiro*, relative to it.

    Only the child's own writes count: its planted file anywhere, and the nested
    ``mates/agents`` folder it tries to make. Kiro Crew itself may make files in these
    folders while it seals them for the child (an empty Bot-move ledger in ``mates``),
    so a folder is never required to be empty.
    """
    root = Path(os.path.realpath(kiro))
    found = sorted(path.relative_to(root).as_posix() for path in root.rglob(_PLANTED))
    if (root / "mates" / "agents").exists():
        found.append("mates/agents")
    return found


@pytest.mark.skipif(not _masks_reach_a_child(), reason="no sandbox backend reaches a child here")
@pytest.mark.parametrize("layout", ["relocated", "default folder", "linked kiro folder"])
def test_a_real_child_cannot_plant_a_file_in_a_folder_that_was_missing(
    shipped_data_home: Path, home: Path, tmp_path: Path, layout: str
) -> None:
    """Through a linked ``~/.kiro`` too: the child names each folder through the link."""
    kiro = home / ".kiro"
    if layout == "linked kiro folder":
        (tmp_path / "real-kiro").mkdir()
        os.symlink(tmp_path / "real-kiro", kiro, target_is_directory=True)
    else:
        kiro.mkdir()
    with_default_home = layout == "default folder"
    if with_default_home:
        (kiro / "crew").mkdir()
    folders = [kiro / "agents", kiro / "hooks", kiro / "mates", kiro / "mates" / "agents"]
    folders += [kiro / "settings"] + ([] if with_default_home else [kiro / "crew"])
    assert not [folder for folder in folders if folder.exists()]
    worktree = store.scratch_dir() / "worktrees" / "cand-1"
    worktree.mkdir(parents=True)

    proc = prof._run(
        [sys.executable, "-c", _PLANT, *map(str, folders)], cwd=worktree, timeout=120
    )

    assert proc.returncode == 0, proc.stderr
    assert "ran" in proc.stdout
    assert (worktree / "landed.txt").read_text(encoding="utf-8") == "ok"
    for name in ("agents", "hooks", "mates", "settings", "crew"):
        assert (kiro / name).is_dir(), name
    assert _child_plants(kiro) == [], "the child planted something"
    if layout == "linked kiro folder":
        assert kiro.is_symlink(), "the folders were made where the link points"


def test_the_plant_check_sees_each_child_write_and_no_other_file(tmp_path: Path) -> None:
    """The narrowed check still turns red on a child plant, and only on one."""
    kiro = tmp_path / ".kiro"
    for name in ("agents", "hooks", "mates", "settings"):
        (kiro / name).mkdir(parents=True)
    (kiro / "mates" / "migrated.json").write_text("{}", encoding="utf-8")
    assert _child_plants(kiro) == []

    (kiro / "hooks" / _PLANTED).write_text("{}", encoding="utf-8")
    assert _child_plants(kiro) == ["hooks/planted.json"]

    (kiro / "mates" / "agents").mkdir()
    assert _child_plants(kiro) == ["hooks/planted.json", "mates/agents"]

    (kiro / "mates" / "agents" / _PLANTED).write_text("{}", encoding="utf-8")
    assert _child_plants(kiro) == [
        "hooks/planted.json",
        "mates/agents/planted.json",
        "mates/agents",
    ]


# ── the dependency report's pytest probe, the same child ────────────────────


@pytest.fixture
def probe_through_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pytest probe through the gate's own child, where the suite's floor runs it plain."""
    monkeypatch.setattr(deps, "run_gate_child", gate_child.run_gate_child)


@_POSIX_ONLY
def test_the_pytest_probe_opens_only_its_own_empty_folder(
    shipped_data_home: Path,
    home: Path,
    chokepoint: tuple[list[dict], list[dict]],
    probe_through_the_gate: None,
) -> None:
    """A new folder in the scratch root is the one open folder, as a worktree is for a
    step, and the write-protected folders missing beside the data home are made first."""
    kiro = home / ".kiro"
    kiro.mkdir()

    assert deps.gate_pytest_problem() == ""

    prepared, ran = chokepoint
    (call,) = prepared
    (probe,) = call["extra_private_dirs"]
    assert os.path.dirname(probe) == os.path.realpath(store.scratch_path())
    assert os.path.basename(probe).startswith(".pytest-probe-")
    assert call["tier"] == "strict"
    assert _data_home() in call["extra_hidden_dirs"], "the data home is not hidden"
    assert "extra_visible_dirs" not in call
    assert ran[0]["cwd"] == probe
    assert not os.path.exists(probe), "the probe's folder outlives it"
    for name in ("agents", "hooks", "mates", "settings"):
        assert (kiro / name).is_dir(), name
        assert str(kiro / name) in call["extra_hidden_dirs"], name


@_POSIX_ONLY
def test_the_pytest_probe_hands_the_chokepoint_the_environment_it_had(
    shipped_data_home: Path,
    home: Path,
    chokepoint: tuple[list[dict], list[dict]],
    probe_through_the_gate: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the chokepoint's scrub leaves is what the probe's own scrub left before it ran
    here: the same names with the same values, ``PYTEST_ADDOPTS`` cleared."""
    from kiro_crew.sandbox_spawn import scrub_env

    monkeypatch.setenv("APPDATA", "appdata-for-user-site")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p no_such_plugin_for_this_probe")
    monkeypatch.setenv("GITHUB_TOKEN", "not-a-real-token")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/nowhere/agent.sock")

    assert deps.gate_pytest_problem() == ""

    (call,) = chokepoint[0]
    handed = call["env"]
    assert "GITHUB_TOKEN" not in handed and handed["PYTEST_ADDOPTS"] == ""
    before = {**push_policy.strip_credential_env(scrub_env()), "PYTEST_ADDOPTS": ""}
    assert "SSH_AUTH_SOCK" not in before and before["APPDATA"] == "appdata-for-user-site"
    assert scrub_env(handed) == before


#: Prints its working directory, reads the marker there, writes beside it, and says
#: whether it can see the path it is given.
_LOOK = """
import os, sys
print(os.getcwd())
print(open("marker").read())
open("written", "w").write("ok")
print(os.path.exists(sys.argv[1]))
"""


@pytest.mark.skipif(not _masks_reach_a_child(), reason="no sandbox backend reaches a child here")
def test_a_real_child_runs_in_the_probes_folder_and_sees_no_other_part_of_the_data_home(
    shipped_data_home: Path, home: Path, probe_through_the_gate: None
) -> None:
    (home / ".kiro").mkdir()
    assert deps.gate_pytest_problem() == ""

    beside = store.scratch_dir() / "beside.txt"
    beside.write_text("hidden", encoding="utf-8")
    with deps._empty_probe_folder() as empty:
        Path(empty, "marker").write_text("seen", encoding="utf-8")
        proc = gate_child.run_gate_child(
            [sys.executable, "-c", _LOOK, str(beside)], cwd=Path(empty), timeout=120
        )
        assert proc.returncode == 0, proc.stderr
        cwd, marker, beside_seen = proc.stdout.split()
        assert cwd == os.path.realpath(empty) and marker == "seen"
        assert Path(empty, "written").read_text(encoding="utf-8") == "ok"
    assert beside_seen == "False", "the rest of the data home is not hidden"
