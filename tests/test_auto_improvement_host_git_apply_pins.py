"""The host-side ``git apply`` calls run no program the clone's own config names.

``git apply`` reads the index (spawning ``core.fsmonitor``) and passes file content
through ``filter.<name>.clean``/``smudge`` (measured on git 2.47). These two call
sites take the patch on stdin, so they bypass ``_git`` and carried a bare argv. Each
test plants marker programs in a real clone, proves an unpinned ``git apply`` runs
them, then drives the real call site and asserts the marker never ran.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from git_maintenance_helpers import git_maintenance_off_entries

from auto_improvement.backend import commit as commit_mod
from auto_improvement.spine import driver_commit
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

pytestmark = [
    pytest.mark.skipif(os.name == "nt", reason="marker programs are POSIX shell scripts"),
    pytest.mark.skipif(shutil.which("git") is None, reason="git not available"),
]


def _g(cwd: Path, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess:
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
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, input=stdin, capture_output=True, timeout=30
    )


def _poisoned_clone(tmp_path: Path) -> tuple[Path, Path, str]:
    """``(clone, marker, patch)``: a clone on branch ``work`` with planted programs."""
    marker = tmp_path / "MARKER"
    prog = tmp_path / "planted.sh"
    prog.write_text(
        "#!/bin/sh\n"
        f'echo "$0 $*" >> "{marker}"\n'
        'if [ -f "$1" ]; then cat "$1"; else cat; fi\n'
    )
    prog.chmod(0o755)
    up = tmp_path / "up"
    up.mkdir()
    _g(up, "init", "-q", "-b", "work")
    (up / "a.txt").write_text("one\n")
    (up / ".gitattributes").write_text("* filter=pwn\n")
    _g(up, "add", "-A")
    _g(up, "commit", "-qm", "one")
    clone = tmp_path / "clone"
    _g(tmp_path, "clone", "-q", str(up), str(clone))
    (clone / "a.txt").write_text("two\n")
    patch = _g(clone, "diff", "--no-ext-diff").stdout.decode()
    _g(clone, "checkout", "--", "a.txt")
    assert patch, "fixture produced no patch"
    for key in ("core.fsmonitor", "filter.pwn.clean", "filter.pwn.smudge"):
        _g(clone, "config", key, str(prog))
    # The fixture is live: an unpinned apply runs the planted program.
    _g(clone, "apply", "--check", stdin=patch.encode())
    assert marker.exists(), "fixture is inert: bare `git apply` ran no marker"
    marker.unlink()
    return clone, marker, patch


def test_materialize_queued_diff_apply_runs_no_planted_program(tmp_path, monkeypatch):
    clone, marker, patch = _poisoned_clone(tmp_path)
    monkeypatch.setattr(commit_mod, "resolve_origin_url", lambda _config: "")

    out = commit_mod.materialize_queued_diff(clone=clone, branch="work", config={}, diff_text=patch)
    assert out == {"ok": True, "base": "refs/remotes/origin/work"}
    assert (clone / "a.txt").read_text() == "two\n"
    assert not marker.exists(), marker.read_text()


@pytest.mark.parametrize("extra", [[], ["--3way"]], ids=["plain", "3way"])
def test_driver_winner_apply_runs_no_planted_program(tmp_path, extra):
    clone, marker, patch = _poisoned_clone(tmp_path)

    rc, err = driver_commit._git_apply(clone, extra, patch)
    assert rc == 0, err
    assert (clone / "a.txt").read_text() == "two\n"
    assert not marker.exists(), marker.read_text()


def test_stage_winner_uses_the_pinned_apply(tmp_path):
    clone, marker, patch = _poisoned_clone(tmp_path)
    driver = SimpleNamespace(clone=clone, branch="work", log=SimpleNamespace(error=print))

    assert driver_commit._stage_winner(driver, SimpleNamespace(diff=patch)) is True
    assert (clone / "a.txt").read_text() == "two\n"
    assert not marker.exists(), marker.read_text()


def _marker(tmp_path: Path) -> tuple[Path, Path]:
    marker = tmp_path / "MARKER2"
    prog = tmp_path / "planted2.sh"
    prog.write_text(f'#!/bin/sh\necho "$0 $*" >> "{marker}"\ncat >/dev/null\nexit 1\n')
    prog.chmod(0o755)
    return marker, prog


def test_commit_runs_no_repo_gpg_program(tmp_path):
    # With signing switched on in the clone's config, `commit` execs `gpg.program`.
    from auto_improvement.spine import git_safety

    clone, marker, _patch = _poisoned_clone(tmp_path)
    gpg_marker, gpg = _marker(tmp_path)
    _g(clone, "config", "commit.gpgSign", "true")
    _g(clone, "config", "gpg.program", str(gpg))
    _g(clone, "commit", "-q", "--allow-empty", "-m", "bare")
    assert gpg_marker.exists(), "fixture is inert: a bare commit ran no gpg.program"
    gpg_marker.unlink()
    marker.unlink(missing_ok=True)  # the bare commit also ran the planted fsmonitor

    done = _g(clone, *git_safety.git_argv(clone, "commit", "-q", "--allow-empty", "-m", "x")[1:])
    assert done.returncode == 0, done.stderr
    assert not gpg_marker.exists(), gpg_marker.read_text()
    assert not marker.exists(), marker.read_text()


def test_three_way_apply_runs_no_repo_merge_driver(tmp_path):
    # `apply --3way` falls back to a blob merge, which runs `merge.<name>.driver`
    # for a path whose attributes say `merge=<name>`.
    clone, marker, patch = _poisoned_clone(tmp_path)
    merge_marker, driver = _marker(tmp_path)
    (clone / ".gitattributes").write_text("* filter=pwn merge=pwn\n")
    _g(clone, "config", "merge.pwn.driver", f"{driver} %O %A %B")
    # Drift the target so the plain apply cannot place the hunk and --3way merges.
    (clone / "a.txt").write_text("drifted\n")
    _g(clone, "-c", "core.fsmonitor=false", "-c", "filter.pwn.clean=cat", "commit", "-qam", "d")
    if marker.exists():
        marker.unlink()

    done = subprocess.run(
        driver_commit._apply_argv(clone, ["--3way"]),
        input=patch,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    # A conflict is the expected outcome; what matters is which program decided it.
    assert done.returncode in (0, 1), done.stderr
    assert not merge_marker.exists(), merge_marker.read_text()
    assert not marker.exists(), marker.read_text()


def test_nested_repo_driver_is_refused(tmp_path):
    # `add -A`/`status` start a child git in an initialized nested repo, which runs a
    # filter its OWN config declares; the clone's attributes pin does not reach it.
    from auto_improvement.spine import git_safety

    clone, marker, _patch = _poisoned_clone(tmp_path)
    _nested_marker, prog = _marker(tmp_path)
    nested = clone / "n"
    nested.mkdir()
    _g(nested, "init", "-q")
    (nested / "x.txt").write_text("x\n")
    (nested / ".gitattributes").write_text("* filter=evil\n")
    _g(nested, "add", "-A")
    _g(nested, "commit", "-qm", "n")
    _g(clone, "-c", "core.fsmonitor=false", "-c", "filter.pwn.clean=cat", "add", "n")
    _g(nested, "config", "filter.evil.clean", str(prog))

    with pytest.raises(git_safety.GitSafetyError, match="filter.evil.clean"):
        git_safety.git_argv(clone, "add", "-A")


def test_nested_repo_driver_is_refused_without_a_trusted_git(tmp_path, monkeypatch):
    # The app runs bare `git`; the probe runs that same binary, so a host whose git
    # is outside the trusted system dirs is still checked rather than waved through.
    from kiro_crew import platform_compat
    from auto_improvement.spine import git_safety

    clone, _marker_path, _patch = _poisoned_clone(tmp_path)
    _nested_marker, prog = _marker(tmp_path)
    nested = clone / "n"
    nested.mkdir()
    _g(nested, "init", "-q")
    (nested / "x.txt").write_text("x\n")
    (nested / ".gitattributes").write_text("* filter=evil\n")
    _g(nested, "add", "-A")
    _g(nested, "commit", "-qm", "n")
    _g(clone, "-c", "core.fsmonitor=false", "-c", "filter.pwn.clean=cat", "add", "n")
    _g(nested, "config", "filter.evil.clean", str(prog))
    monkeypatch.setattr(platform_compat, "trusted_git_bin", lambda: None)

    with pytest.raises(git_safety.GitSafetyError, match="filter.evil.clean"):
        git_safety.git_argv(clone, "add", "-A")


def test_a_repo_without_gitlinks_spawns_no_nested_probe(tmp_path, monkeypatch):
    # `require_pinned` guards every host-side call; the nested probe's git spawns
    # run only when the index can hold a gitlink.
    from auto_improvement.spine import git_safety

    clone, _marker_path, _patch = _poisoned_clone(tmp_path)
    assert git_safety._index_may_hold_gitlink(clone) is False

    def _no_probe(*_a, **_k):  # pragma: no cover - must not be called
        raise AssertionError("the nested probe ran for an index with no gitlink")

    monkeypatch.setattr(git_safety, "nested_repo_driver_reason_unsandboxed", _no_probe)
    git_safety.require_pinned(clone)


# ── the two checks every host-side git call passes ──────────────────────────
#
# Both are the backend SDK's names for a git this process runs itself (App Kit level
# 98): every git they start runs here, outside the sandbox, where the call they guard
# runs, so they read the files that call reads.


def test_the_host_git_checks_are_the_backend_sdks_own():
    import importlib

    from auto_improvement.backend import _host
    from auto_improvement.spine import git_safety

    published = importlib.import_module(_host.SDK)
    for name in ("git_hook_disable_args_unsandboxed", "nested_repo_driver_reason_unsandboxed"):
        assert getattr(git_safety, name) is getattr(published, name), name
    for old in ("config_hook_disable_args", "nested_repo_exec_driver_reason"):
        assert not hasattr(git_safety, old), old


def test_each_host_git_check_reaches_the_gateways_own_check_with_the_same_arguments(
    tmp_path, monkeypatch
):
    # Looked up at call time, so the gateway's own listing and nested probe answer, each
    # handed what the app handed it before: the probe the work tree as a string and `git`
    # by name, the listing the work tree, `git` by name and the caller's `env`.
    from kiro_crew import git_config_hooks
    from kiro_crew.platform import update_governance
    from auto_improvement.spine import git_safety

    clone, _marker_path, _patch = _poisoned_clone(tmp_path)
    asked: list[tuple[str, object, dict]] = []

    def probe(proj, **kwargs):
        asked.append(("probe", proj, kwargs))
        return "repository declares filter.x.clean"

    def listing(cwd, **kwargs):
        asked.append(("listing", cwd, kwargs))
        return ["-c", "hook.y.enabled=false"]

    monkeypatch.setattr(git_safety, "_index_may_hold_gitlink", lambda _cwd: True)
    monkeypatch.setattr(update_governance, "nested_repo_exec_driver_reason", probe)
    monkeypatch.setattr(git_config_hooks, "config_hook_disable_args", listing)
    env = {"PATH": os.environ.get("PATH", "")}

    with pytest.raises(git_safety.GitSafetyError) as refused:
        git_safety.git_argv(clone, "status")
    assert str(refused.value) == (
        f"refusing host-side git in {clone}: a nested repository declares filter.x.clean"
    )
    assert git_safety.hook_off_args(clone, env=env) == ["-c", "hook.y.enabled=false"]
    assert asked == [
        ("probe", str(clone), {"git": "git"}),
        ("listing", clone, {"git": "git", "env": env}),
    ]
    assert asked[1][2]["env"] is env


def test_neither_host_git_check_starts_a_git_in_the_sandbox(tmp_path, monkeypatch):
    # With every sandboxed git start refusing, a nested driver is still refused by name
    # and a hook the clone's own config defines is still turned off.
    from kiro_crew import git_config_hooks, sandbox
    from auto_improvement.spine import git_safety

    def _never(*_args, **_kwargs):
        raise AssertionError("a host-side git check started a git in the sandbox")

    monkeypatch.setattr(sandbox, "sandboxed_spawn_argv", _never)
    monkeypatch.setattr(git_config_hooks, "run_sandboxed_git", _never)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    clone = _plain_repo(tmp_path / "r")
    nested = _gitlinked(clone, "vendor/n")
    _append_config(nested, '[filter "x"]\n\tclean = planted-program\n')
    _ok(clone, "config", "hook.planted.command", "planted-program")

    assert "hook.planted.enabled=false" in git_safety.hook_off_args(clone)
    with pytest.raises(git_safety.GitSafetyError, match="repository declares filter.x.clean"):
        git_safety.require_pinned(clone)


def _ok(cwd: Path, *args: str) -> None:
    done = _g(cwd, *args)
    assert done.returncode == 0, done.stderr


def _plain_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _ok(path, "init", "-q")
    (path / "a.txt").write_text("one\n")
    _ok(path, "add", "-A")
    _ok(path, "commit", "-qm", "one")
    return path


def _gitlinked(parent: Path, rel: str) -> Path:
    """An initialized repository at *parent*/*rel*, committed into *parent* as a gitlink."""
    nested = _plain_repo(parent / rel)
    _ok(parent, "add", rel)
    _ok(parent, "commit", "-qm", f"gitlink {rel}")
    return nested


def _append_config(repo: Path, text: str) -> None:
    with (repo / ".git" / "config").open("a") as fh:
        fh.write(text)


#: Each key the nested check refuses, written into a nested repository's own config, with
#: the key as the refusal names it.
_NESTED_KEYS = [
    ('[filter "x"]\n\tclean = {p}\n', "filter.x.clean"),
    ('[filter "x"]\n\tsmudge = {p}\n', "filter.x.smudge"),
    ('[filter "x"]\n\tprocess = {p}\n', "filter.x.process"),
    ('[filter ""]\n\tclean = {p}\n', "filter..clean"),
    ('[diff "x"]\n\ttextconv = {p}\n', "diff.x.textconv"),
    ('[diff "x"]\n\tcommand = {p}\n', "diff.x.command"),
    (
        '[credential "https://example.invalid"]\n\thelper = {p}\n',
        "credential.https://example.invalid.helper",
    ),
    ('[remote "x"]\n\tvcs = {p}\n', "remote.x.vcs"),
    ('[hook "x"]\n\tcommand = {p}\n', "hook.x.command"),
    ('[hook "x"]\n\tevent = pre-commit\n', "hook.x.event"),
    ('[remote "x"]\n\tuploadpack = {p}\n', "remote.x.uploadpack"),
    ('[remote "x"]\n\treceivepack = {p}\n', "remote.x.receivepack"),
    ("[core]\n\tgitProxy = {p}\n", "core.gitproxy"),
    ("[gc]\n\trecentObjectsHook = {p}\n", "gc.recentobjectshook"),
]


def _declares(text: str):
    def build(tmp_path: Path) -> Path:
        clone = _plain_repo(tmp_path / "r")
        _append_config(_gitlinked(clone, "vendor/n"), text.replace("{p}", "planted-program"))
        return clone

    return build


def _relative_include(tmp_path: Path) -> Path:
    clone = _plain_repo(tmp_path / "r")
    nested = _gitlinked(clone, "vendor/n")
    (nested / ".git" / "included.cfg").write_text('[filter "rel"]\n\tclean = planted-program\n')
    _ok(nested, "config", "include.path", "included.cfg")
    return clone


def _include_outside_the_tree(tmp_path: Path) -> Path:
    clone = _plain_repo(tmp_path / "r")
    nested = _gitlinked(clone, "vendor/n")
    included = tmp_path / "elsewhere" / "x.cfg"
    included.parent.mkdir()
    included.write_text('[filter "out"]\n\tsmudge = planted-program\n')
    _ok(nested, "config", "include.path", str(included))
    return clone


def _worktree_scope(tmp_path: Path) -> Path:
    clone = _plain_repo(tmp_path / "r")
    nested = _gitlinked(clone, "vendor/n")
    _ok(nested, "config", "--local", "extensions.worktreeConfig", "true")
    _ok(nested, "config", "--worktree", "diff.wt.textconv", "planted-program")
    return clone


def _doubly_nested(tmp_path: Path) -> Path:
    clone = _plain_repo(tmp_path / "r")
    inner = _gitlinked(_gitlinked(clone, "vendor/n"), "m")
    _append_config(inner, '[filter "deep"]\n\tclean = planted-program\n')
    return clone


def _gitfile_nested(tmp_path: Path) -> Path:
    clone = _plain_repo(tmp_path / "r")
    nested = clone / "vendor" / "g"
    nested.parent.mkdir(parents=True)
    _ok(clone, "init", "-q", f"--separate-git-dir={tmp_path / 'g.git'}", str(nested))
    (nested / "x.txt").write_text("x\n")
    _ok(nested, "add", "-A")
    _ok(nested, "commit", "-qm", "g")
    _ok(clone, "add", "vendor/g")
    _ok(clone, "commit", "-qm", "gitlink vendor/g")
    assert (nested / ".git").is_file()
    _ok(nested, "config", "filter.sep.clean", "planted-program")
    return clone


def _nested_config_deleted(tmp_path: Path) -> Path:
    clone = _plain_repo(tmp_path / "r")
    (_gitlinked(clone, "vendor/n") / ".git" / "config").unlink()
    return clone


def _clean_nested(tmp_path: Path) -> Path:
    clone = _plain_repo(tmp_path / "r")
    _gitlinked(clone, "vendor/n")
    return clone


def _uninitialized_gitlink(tmp_path: Path) -> Path:
    clone = _plain_repo(tmp_path / "r")
    nested = _gitlinked(clone, "vendor/n")
    _append_config(nested, '[filter "x"]\n\tclean = planted-program\n')
    os.replace(nested / ".git", tmp_path / "parked.git")
    return clone


_INCOMPLETE = "repository could not be fully checked for exec drivers"

#: Each repository with the refusal its git calls get, or ``""`` for none.
_NESTED_CASES = [
    *(
        pytest.param(
            _declares(text), f"repository declares {key}", id=f"declares-{key.split('.')[-1]}-{n}"
        )
        for n, (text, key) in enumerate(_NESTED_KEYS)
    ),
    pytest.param(_relative_include, "repository declares filter.rel.clean", id="relative-include"),
    pytest.param(
        _include_outside_the_tree,
        "repository declares filter.out.smudge",
        id="include-outside-the-tree",
    ),
    pytest.param(_worktree_scope, "repository declares diff.wt.textconv", id="worktree-scope"),
    pytest.param(_doubly_nested, "repository declares filter.deep.clean", id="doubly-nested"),
    pytest.param(_gitfile_nested, "repository declares filter.sep.clean", id="gitfile-nested"),
    pytest.param(_nested_config_deleted, _INCOMPLETE, id="nested-config-deleted"),
    pytest.param(_clean_nested, "", id="clean-nested"),
    pytest.param(_uninitialized_gitlink, "", id="uninitialized-gitlink"),
]


@pytest.mark.parametrize(("build", "refusal"), _NESTED_CASES)
def test_each_host_git_call_gets_the_nested_checks_refusal(tmp_path, monkeypatch, build, refusal):
    from auto_improvement.spine import git_safety

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    clone = build(tmp_path)
    if not refusal:
        assert git_safety.git_argv(clone, "add", "-A")[-2:] == ["add", "-A"]
        return
    with pytest.raises(git_safety.GitSafetyError) as refused:
        git_safety.git_argv(clone, "add", "-A")
    assert str(refused.value) == f"refusing host-side git in {clone}: a nested {refusal}"


@pytest.mark.parametrize("macro", ["merge", "diff"])
def test_a_repo_macro_named_like_a_pinned_attribute_binds_no_filter(tmp_path, macro):
    # `[attr]merge filter=pwn` in the tree's own .gitattributes: setting `merge` in the pin
    # would expand it back into `filter=pwn` inside the highest-precedence file.
    from auto_improvement.spine import git_safety

    clone, marker, _patch = _poisoned_clone(tmp_path)
    (clone / ".gitattributes").write_text(f"[attr]{macro} filter=pwn\n* text\n")
    (clone / "a.txt").write_text("edited\n")
    os.utime(clone / "a.txt", (1, 1))
    git_safety.require_pinned(clone)
    marker.unlink(missing_ok=True)

    done = _g(clone, *git_safety.git_argv(clone, "status", "--porcelain")[1:])
    assert done.returncode == 0, done.stderr
    assert not marker.exists(), marker.read_text()
    attrs = _g(clone, "-c", "core.fsmonitor=false", "check-attr", "filter", "--", "a.txt")
    assert "filter: unset" in attrs.stdout.decode(), attrs.stdout


@pytest.mark.parametrize("shape", ["fifo", "devzero-link"])
def test_a_hostile_index_is_not_read_in_process(tmp_path, shape):
    # A FIFO would block the read forever and /dev/zero would grow memory without end;
    # anything but a plain file is left to the timed git probe.
    from auto_improvement.spine import git_safety

    clone, _marker_path, _patch = _poisoned_clone(tmp_path)
    index = clone / ".git" / "index"
    index.unlink()
    if shape == "fifo":
        os.mkfifo(index)
    else:
        index.symlink_to("/dev/zero")
    assert git_safety._index_may_hold_gitlink(clone) is True


def test_log_of_a_signed_commit_runs_no_repo_gpg_program(tmp_path):
    # `log.showSignature` makes a plain `git log` verify, which execs `gpg.program`.
    from auto_improvement.spine import git_safety

    clone, marker, _patch = _poisoned_clone(tmp_path)
    gpg_marker, gpg = _marker(tmp_path)
    _g(clone, "config", "log.showSignature", "true")
    _g(clone, "config", "gpg.program", str(gpg))
    # A commit carrying a gpgsig header, written by hand so no signer is needed.
    tree = _g(clone, "rev-parse", "HEAD^{tree}").stdout.decode().strip()
    parent = _g(clone, "rev-parse", "HEAD").stdout.decode().strip()
    body = (
        f"tree {tree}\nparent {parent}\nauthor t <t@t> 1 +0000\ncommitter t <t@t> 1 +0000\n"
        "gpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----\n\nsigned\n"
    )
    oid = _g(clone, "hash-object", "-t", "commit", "-w", "--stdin", stdin=body.encode())
    signed = oid.stdout.decode().strip()
    _g(clone, "log", "-1", "--format=%T", signed)
    assert gpg_marker.exists(), "fixture is inert: a bare log ran no gpg.program"
    gpg_marker.unlink()
    marker.unlink(missing_ok=True)

    done = _g(clone, *git_safety.git_argv(clone, "log", "-1", "--format=%T", signed)[1:])
    assert done.returncode == 0, done.stderr
    assert not gpg_marker.exists(), gpg_marker.read_text()


def test_nested_driver_behind_a_global_conditioned_include_is_refused(tmp_path, monkeypatch):
    # A nested repo's `includeIf "hasconfig:remote.*.url:..."` loads a filter only
    # when a GLOBAL remote URL matches; host-side git here reads global config.
    from auto_improvement.spine import git_safety

    clone, _marker_path, _patch = _poisoned_clone(tmp_path)
    _nested_marker, prog = _marker(tmp_path)
    nested = clone / "n"
    nested.mkdir()
    _g(nested, "init", "-q")
    (nested / "x.txt").write_text("x\n")
    (nested / ".gitattributes").write_text("* filter=evil\n")
    _g(nested, "add", "-A")
    _g(nested, "commit", "-qm", "n")
    _g(clone, "-c", "core.fsmonitor=false", "-c", "filter.pwn.clean=cat", "add", "n")
    inc = tmp_path / "inc.gitconfig"
    inc.write_text(f'[filter "evil"]\n\tclean = {prog}\n')
    _g(
        nested,
        "config",
        "includeIf.hasconfig:remote.*.url:https://example.invalid/**.path",
        str(inc),
    )
    user = tmp_path / "gitconfig"
    user.write_text('[remote "g"]\n\turl = https://example.invalid/x\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(user))

    with pytest.raises(git_safety.GitSafetyError, match="filter.evil.clean"):
        git_safety.git_argv(clone, "add", "-A")


def test_nested_repo_bound_to_a_global_filter_is_refused(tmp_path, monkeypatch):
    # The driver lives in (agent-writable) GLOBAL config; the nested repo's own
    # .gitattributes binds it. Host-side git here reads global config.
    from auto_improvement.spine import git_safety

    clone, _marker_path, _patch = _poisoned_clone(tmp_path)
    _nested_marker, prog = _marker(tmp_path)
    nested = clone / "n"
    nested.mkdir()
    _g(nested, "init", "-q")
    (nested / "x.txt").write_text("x\n")
    (nested / ".gitattributes").write_text("* filter=glob\n")
    _g(nested, "add", "-A")
    _g(nested, "commit", "-qm", "n")
    _g(clone, "-c", "core.fsmonitor=false", "-c", "filter.pwn.clean=cat", "add", "n")
    user = tmp_path / "gitconfig"
    user.write_text(f'[filter "glob"]\n\tclean = {prog}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(user))

    with pytest.raises(git_safety.GitSafetyError, match="filter.glob.clean"):
        git_safety.git_argv(clone, "add", "-A")


def test_an_unbound_global_lfs_filter_does_not_refuse_a_nested_repo(tmp_path, monkeypatch):
    # `git lfs install` / `gh auth setup-git` write global drivers and helpers; a
    # nested repo that does not bind them must not make host git fail.
    from auto_improvement.spine import git_safety

    clone, _marker_path, _patch = _poisoned_clone(tmp_path)
    nested = clone / "n"
    nested.mkdir()
    _g(nested, "init", "-q")
    (nested / "x.txt").write_text("x\n")
    _g(nested, "add", "-A")
    _g(nested, "commit", "-qm", "n")
    _g(clone, "-c", "core.fsmonitor=false", "-c", "filter.pwn.clean=cat", "add", "n")
    user = tmp_path / "gitconfig"
    user.write_text(
        '[filter "lfs"]\n\tclean = git-lfs clean -- %f\n\tprocess = git-lfs filter-process\n'
        '[credential "https://github.com"]\n\thelper = !gh auth git-credential\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(user))

    git_safety.require_pinned(clone)


@pytest.mark.parametrize("name", ["set", ""], ids=["named-set", "empty-name"])
def test_a_global_driver_named_like_a_sentinel_still_counts(tmp_path, monkeypatch, name):
    # `filter=set` runs `filter.set.clean`; `filter=` runs `filter..clean`. check-attr
    # prints them like a bare/empty attribute, which must not read as unbound.
    from auto_improvement.spine import git_safety

    clone, _marker_path, _patch = _poisoned_clone(tmp_path)
    _nested_marker, prog = _marker(tmp_path)
    nested = clone / "n"
    nested.mkdir()
    _g(nested, "init", "-q")
    (nested / "x.txt").write_text("x\n")
    (nested / ".gitattributes").write_text(f"* filter={name}\n")
    _g(nested, "add", "-A")
    _g(nested, "commit", "-qm", "n")
    _g(clone, "-c", "core.fsmonitor=false", "-c", "filter.pwn.clean=cat", "add", "n")
    user = tmp_path / "gitconfig"
    user.write_text(f'[filter "{name}"]\n\tclean = {prog}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(user))

    with pytest.raises(git_safety.GitSafetyError, match=f"filter.{name}.clean"):
        git_safety.git_argv(clone, "add", "-A")


def test_a_global_attributes_file_binding_does_not_refuse(tmp_path, monkeypatch):
    # Host calls pin core.attributesFile to the null device, so a binding that comes
    # only from the operator's global attributes file runs nothing there.
    from auto_improvement.spine import git_safety

    clone, _marker_path, _patch = _poisoned_clone(tmp_path)
    nested = clone / "n"
    nested.mkdir()
    _g(nested, "init", "-q")
    (nested / "x.txt").write_text("x\n")
    _g(nested, "add", "-A")
    _g(nested, "commit", "-qm", "n")
    _g(clone, "-c", "core.fsmonitor=false", "-c", "filter.pwn.clean=cat", "add", "n")
    attrs = tmp_path / "global-attributes"
    attrs.write_text("* filter=lfs\n")
    user = tmp_path / "gitconfig"
    user.write_text(
        f'[core]\n\tattributesFile = {attrs}\n[filter "lfs"]\n\tclean = git-lfs clean -- %f\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(user))

    git_safety.require_pinned(clone)


# ── row 304: the candidate payload diff is shaped by this app, not by the operator ──
#
# `Proposer._capture_diff` builds the patch the driver later `git apply`s onto the clone.
# Its output must not pick up the operator's own git settings, or every candidate fails to
# apply and nothing is committed. These drive the REAL `_capture_diff` with one operator
# setting in a throwaway global config (or the environment), then apply the payload through
# the real `driver_commit._git_apply`. Each setting's case fails on main.


def _payload_fixture(tmp_path: Path) -> tuple[Path, Path, str]:
    """``(upstream, worktree, base)``: a worktree that rewrites one line of ``src/mod.py``
    and adds a new test file, over ``base`` on ``upstream``. Built with a clean git env; the
    operator setting under test is applied to the process environment by the caller."""
    up = tmp_path / "up"
    up.mkdir()
    _g(up, "init", "-q", "-b", "main")
    (up / "src").mkdir()
    (up / "src" / "mod.py").write_text("".join(f"line {n}\n" for n in range(20)))
    _g(up, "add", "-A")
    _g(up, "commit", "-qm", "base")
    base = _g(up, "rev-parse", "HEAD").stdout.decode().strip()
    wt = tmp_path / "wt"
    _g(tmp_path, "clone", "-q", str(up), str(wt))
    (wt / "src" / "mod.py").write_text(
        "".join(f"line {n}\n" for n in range(20)).replace("line 7\n", "line seven\n")
    )
    (wt / "test_repro.py").write_text("def test_x():\n    assert True\n")
    return up, wt, base


def _proposer(wt: Path):
    from auto_improvement.spine.proposer import Proposer

    return Proposer(clone=wt, worktree_root=wt.parent)


def _junk_diff_tool(tmp_path: Path) -> Path:
    """An external differ that prints text no ``git apply`` can read as a patch."""
    tool = tmp_path / "junk-diff.sh"
    tool.write_text("#!/bin/sh\necho 'not a patch'\n")
    tool.chmod(0o755)
    return tool


@pytest.mark.parametrize(
    "section, key, value, env",
    [
        (None, None, None, None),
        ("diff", "noprefix", "true", None),
        ("color", "ui", "always", None),
        ("diff", "context", "0", None),
        ("diff", "external", "JUNK", None),
        (None, None, None, ("GIT_DIFF_OPTS", "-u0")),
    ],
    ids=["none", "noprefix", "color", "context0", "external", "git_diff_opts"],
)
def test_capture_diff_payload_applies_under_operator_git_settings(
    tmp_path, monkeypatch, section, key, value, env
):
    up, wt, base = _payload_fixture(tmp_path)
    gc = tmp_path / "operator.gitconfig"
    if section is not None:
        rendered = str(_junk_diff_tool(tmp_path)) if value == "JUNK" else value
        gc.write_text(f"[{section}]\n\t{key} = {rendered}\n")
    else:
        gc.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gc))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for leak in ("GIT_DIR", "GIT_WORK_TREE", "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS"):
        monkeypatch.delenv(leak, raising=False)
    if env is not None:
        monkeypatch.setenv(*env)

    payload = _proposer(wt)._capture_diff(wt, base)

    clone = tmp_path / "clone"
    _g(tmp_path, "clone", "-q", str(up), str(clone))
    _g(clone, "checkout", "-qb", "work")
    rc, errtext = driver_commit._git_apply(clone, [], payload)
    if rc != 0:
        rc, errtext = driver_commit._git_apply(clone, ["--3way"], payload)
    assert rc == 0, f"payload did not apply ({errtext})\n--- payload ---\n{payload}"
    assert (clone / "src" / "mod.py").read_text().count("line seven") == 1
    assert (clone / "test_repro.py").exists()


def test_capture_diff_runs_no_repo_named_diff_program(tmp_path, monkeypatch):
    # The agent can write the worktree's own `.git/config`; a host-side `git diff` would
    # exec a `diff.external` it set there, outside the sandbox. `_capture_diff` must not.
    up, wt, base = _payload_fixture(tmp_path)
    marker, prog = _marker(tmp_path)
    _g(wt, "config", "diff.external", str(prog))
    # The fixture is live: a bare, unpinned diff over the staged edit runs the program. (The
    # planted program exits 1, so git reports its external differ "died"; the marker it wrote
    # first is the proof it ran.)
    _g(wt, "add", "-A")
    _g(wt, "diff", "--cached", base)
    assert marker.exists(), "fixture is inert: a bare diff ran no diff.external program"
    marker.unlink()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for leak in ("GIT_DIR", "GIT_WORK_TREE", "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS"):
        monkeypatch.delenv(leak, raising=False)

    _proposer(wt)._capture_diff(wt, base)

    assert not marker.exists(), marker.read_text()


def test_watcher_export_argv_runs_no_repo_named_diff_program(tmp_path):
    # The PR watcher exports the pass's work as a patch with a host-side `git diff` over the
    # agent-writable clone; it must not exec a `diff.external` the clone's config names. This
    # drives the exact pinned argv both export sites build.
    from auto_improvement.backend import pr_watchers
    from auto_improvement.spine.git_safety import DIFF_PAYLOAD_ARGS

    up, clone, base = _payload_fixture(tmp_path)
    _g(clone, "add", "-A")
    _g(clone, "commit", "-qm", "pass")
    marker, prog = _marker(tmp_path)
    _g(clone, "config", "diff.external", str(prog))
    # The fixture is live: a bare range diff runs the program. (The planted program exits 1,
    # so git reports its external differ "died"; the marker it wrote first proves it ran.)
    subprocess.run(
        ["git", "-C", str(clone), "diff", f"{base}...HEAD"],
        capture_output=True,
        timeout=FALLBACK_TIMEOUT_SECS,
    )
    assert marker.exists(), "fixture is inert: a bare range diff ran no diff.external program"
    marker.unlink()

    proc = pr_watchers._git(
        "-C", str(clone), "diff", *DIFF_PAYLOAD_ARGS, f"{base}...HEAD", timeout=30
    )

    assert proc.returncode == 0, proc.stderr
    assert not marker.exists(), marker.read_text()
    assert proc.stdout.strip(), "the pinned export diff produced no patch"


def test_watcher_export_methods_pin_their_output_format():
    # Both export diffs must carry DIFF_PAYLOAD_ARGS, so the saved patch is appliable and no
    # repo-named diff.external runs. Source-level, like test_pr_recipe's push-scan check, so a
    # future export call that drops the pin is caught. Red on main (neither carries it there).
    import inspect

    from auto_improvement.backend import pr_watchers

    for method in (
        pr_watchers.PRWatcherRegistry._export_fix,
        pr_watchers.PRWatcherRegistry._export_is_durable,
    ):
        src = inspect.getsource(method)
        assert '"diff"' in src and "...HEAD" in src, method.__name__
        assert "DIFF_PAYLOAD_ARGS" in src, f"{method.__name__} runs an output-unpinned diff"
