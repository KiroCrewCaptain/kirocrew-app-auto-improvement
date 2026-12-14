"""Preflight: are the external tools a run depends on actually present?

A run shells out to a handful of binaries. Discovering a missing one halfway
through a cycle wastes the whole cycle, so the UI asks this up front and can show
what to install.

Reports rather than repairs. The upstream version could install its internal
toolchain packages itself; here the hard dependencies (``git`` plus the forge CLI
matching the configured target - ``gh`` for GitHub, ``glab`` for GitLab) are
things a user installs and authenticates deliberately — silently installing an
authenticated CLI on someone's behalf is not this app's business. Only the
optional linter, which is a plain pip package in the app's own environment, is
offered as an install.
"""

from __future__ import annotations

from . import _host

import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, NamedTuple


from ..profiles import target_provider
from ..profiles.gitlab_repo.glab_cli import gitlab_url_host, glab_env
from ..spine.gate_child import SandboxUnavailableError, run_gate_child
from ..spine.push_policy import strip_credential_env
from .clone_setup import PROVIDER_GITHUB, PROVIDER_GITLAB
from .redaction import redact
from .store import config_path, read_json, scratch_dir
from .vendor_subprocess_utf8 import UTF8_TEXT

isolated_python_argv = _host.need_sdk("isolated_python_argv")
run_sandboxed = _host.need_sdk("run_sandboxed")

logger = logging.getLogger(__name__)

_PROBE_TIMEOUT_S = 15.0

#: The pytest row's fix when the interpreter cannot run pytest.
_INSTALL_PYTEST_FIX = "run Kiro Crew from a Python environment that has pytest installed"

#: The pytest row's fix when the sandbox refused the probe's child. The refusal says nothing
#: about pytest, so the row never asks for an install that may not be needed.
_SANDBOX_REFUSED_FIX = (
    "fix what the detail names so the sandbox can start a child here; "
    "the refusal says nothing about pytest"
)

#: The pytest row's fix when the probe's own empty folder could not be made or removed. The
#: error is the operating system's about that folder and says nothing about pytest either.
_PROBE_FOLDER_FIX = (
    "fix what the detail names so a new empty folder can be made and removed there; "
    "the error says nothing about pytest"
)


class _PytestCheck(NamedTuple):
    """One pytest probe's answer: *problem* is ``""`` when pytest runs; *fix* is the row's."""

    problem: str
    fix: str


def _which(binary: str) -> str:
    """*binary* on PATH, or ``""``.

    On Windows a bare-name ``shutil.which`` searches the current directory
    first, so there only PATH's absolute entries are asked, by full path.
    """
    if os.name == "nt":
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            found = shutil.which(os.path.join(entry, binary)) if os.path.isabs(entry) else None
            if found:
                return found
        return ""
    return shutil.which(binary) or ""


def _forge_cli_authenticated(
    binary: str, *, host: str = "", env: "dict[str, str] | None" = None
) -> tuple[bool, str]:
    """Whether a forge CLI (``gh``/``glab``) has a live login.

    Presence on PATH is not enough: an unauthenticated CLI fails only when a
    pull/merge request is drafted, which is the worst moment to find out. A
    *host* asks about that host's login alone (``--hostname``).
    """
    if not _which(binary):
        return False, f"{binary} is not on PATH"
    argv = [binary, "auth", "status"] + (["--hostname", host] if host else [])
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            timeout=_PROBE_TIMEOUT_S,
            env=env,
            **UTF8_TEXT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"could not run {binary} auth status: {exc}"
    if proc.returncode != 0:
        return False, f"{binary} is present but not logged in - run `{binary} auth login`"
    return True, "authenticated"


def _empty_probe_folder() -> "tempfile.TemporaryDirectory[str]":
    """A new, empty, owner-only folder in the scratch root, removed after the probe.

    The scratch root holds every gate step's worktree, strictly inside this app's data
    folder, so the strict sandbox opens this folder to the child, read and write, as it
    opens a worktree. A scratch root that is refused raises ``ScratchRootRefused``.
    """
    return tempfile.TemporaryDirectory(dir=scratch_dir(), prefix=".pytest-probe-")


def _probe_pytest(
    folder: Callable[[], "tempfile.TemporaryDirectory[str]"],
    run: Callable[[list[str], Path], "subprocess.CompletedProcess[str]"],
) -> _PytestCheck:
    """Run ``sys.executable -m pytest --version`` through *run* from a new empty *folder*.

    Empty, so no target conftest is loaded. A refusal of the child (``SandboxUnavailableError``,
    or a ``ValueError`` for a working folder the sandbox refuses) is reported as a gate step's
    failure is recorded, ``<type>: <message>``, with its own fix, never as a missing pytest.
    An ``OSError`` while the folder is made (its scratch root included) or removed is about
    that folder, so it is reported with a fix of its own too; only one from *run* itself
    says the interpreter could not run pytest.
    """
    try:
        with folder() as empty:
            try:
                proc = run([sys.executable, "-m", "pytest", "--version"], Path(empty))
            except (OSError, subprocess.SubprocessError) as exc:
                return _PytestCheck(
                    f"could not run {sys.executable} -m pytest: {exc}", _INSTALL_PYTEST_FIX
                )
    except (SandboxUnavailableError, ValueError) as exc:
        return _PytestCheck(f"{type(exc).__name__}: {exc}", _SANDBOX_REFUSED_FIX)
    except OSError as exc:
        return _PytestCheck(
            f"could not make or remove the probe's empty folder: {exc}", _PROBE_FOLDER_FIX
        )
    if proc.returncode != 0:
        return _PytestCheck(
            f"pytest is not installed in the interpreter the test gate uses ({sys.executable}), "
            "so no test can run",
            _INSTALL_PYTEST_FIX,
        )
    return _PytestCheck("", _INSTALL_PYTEST_FIX)


def _gate_pytest_check() -> _PytestCheck:
    """:func:`gate_pytest_problem`'s answer, with the pytest row's fix."""
    return _probe_pytest(
        _empty_probe_folder,
        lambda argv, cwd: run_gate_child(
            argv, cwd=cwd, timeout=_PROBE_TIMEOUT_S, env={"PYTEST_ADDOPTS": ""}
        ),
    )


def gate_pytest_problem() -> str:
    """Why the gate's interpreter cannot run pytest, or ``""`` when it can.

    Every gate step runs ``sys.executable -m pytest``. A packaged app's bundled
    interpreter ships without pytest, so without this probe each candidate fails
    "reproducing test does not collect" and the harness fault is reported as the
    agent's. Run from an empty folder so no target conftest is loaded, through the
    gate's own child (``spine/gate_child.py``): the same sandbox, masks and environment
    a gate step gets (so a user-site pytest stays importable), with ``PYTEST_ADDOPTS``
    cleared. A mask that cannot apply, or a working folder the sandbox refuses, is
    reported as the gate step would report it, never as a missing pytest.

    It answers where gate steps start: a run start and a calibration
    (``runner._refuse_without_gate_pytest``) and ``GET /deps`` (:func:`check_deps`).
    """
    return _gate_pytest_check().problem


def _pytest_presence_check() -> _PytestCheck:
    """Whether the gate's interpreter has pytest, for a caller that starts no gate step.

    The stdio MCP server's ``get_deps`` (:func:`check_deps_for_chat`) runs as the agent's
    child, so inside the agent's sandbox whenever the agent is sandboxed, and from inside a
    sandbox the gate's masked child is always refused. So this asks only whether pytest is
    there, through the backend SDK's ``run_sandboxed`` in ``standard`` mode with no mask
    keyword: outside a sandbox the child is wrapped at that tier, and inside one it runs in
    the sandbox it is in, which holds ``standard`` whatever its tier, so the request never
    asks for more than that sandbox gives. It runs from a new empty folder in the temporary
    folder, as the probe did before it went through the gate's child, with credential-shaped
    names dropped and ``PYTEST_ADDOPTS`` cleared; ``run_sandboxed`` scrubs the rest.
    """
    env = strip_credential_env({**os.environ, "PYTEST_ADDOPTS": ""})
    return _probe_pytest(
        tempfile.TemporaryDirectory,
        lambda argv, cwd: run_sandboxed(
            argv,
            mode="standard",
            env=env,
            cwd=str(cwd),
            capture_output=True,
            timeout=_PROBE_TIMEOUT_S,
            **UTF8_TEXT,
        ),
    )


def _gh_authenticated() -> tuple[bool, str]:
    return _forge_cli_authenticated("gh")


def _glab_authenticated(host: str) -> tuple[bool, str]:
    """``glab``'s login on the target *host* only, with the host-pinned environment.

    An unpinned ``glab auth status`` checks every host in glab's config with the
    ambient gitlab.com token, so it would send that token to a self-managed host.
    """
    if not host:
        return False, "the GitLab target has no host"
    return _forge_cli_authenticated("glab", host=host, env=glab_env(host))


def _configured_provider() -> str:
    """The configured target's forge, or ``""`` when no target is configured yet."""
    cfg = read_json(config_path(), {}) or {}
    if not str(cfg.get("target_url") or "").strip():
        return ""
    return target_provider(cfg)


def _configured_host() -> str:
    """The configured target's canonical GitLab host (port kept), or ``""``."""
    cfg = read_json(config_path(), {}) or {}
    return gitlab_url_host(str(cfg.get("target_url") or ""))


def check_deps() -> dict[str, Any]:
    """Report every dependency, whether it is satisfied, and how to fix it.

    ``required`` entries block a run; an unsatisfied optional entry only narrows
    what discovery can find. Only the forge CLI matching the configured target is
    required - with no target configured yet, neither CLI can block setup.

    For ``GET /deps`` in the gateway, where gate steps start: the pytest row is the
    gate's own probe (:func:`gate_pytest_problem`).
    """
    return _deps_report(_gate_pytest_check)


def check_deps_for_chat() -> dict[str, Any]:
    """:func:`check_deps` for the stdio MCP server's ``get_deps``, which starts no gate step.

    Every row is the same but pytest's, which asks only whether pytest is there
    (:func:`_pytest_presence_check`).
    """
    return _deps_report(_pytest_presence_check)


def _deps_report(pytest_check: Callable[[], _PytestCheck]) -> dict[str, Any]:
    """The dependency report, with *pytest_check* answering the pytest row."""
    provider = _configured_provider()
    git_path = _which("git")
    gh_ok, gh_detail = _gh_authenticated()
    if provider == PROVIDER_GITLAB:
        glab_ok, glab_detail = _glab_authenticated(_configured_host())
    else:
        # glab's login is checked only for a GitLab target, against that host.
        glab_path = _which("glab")
        glab_ok, glab_detail = bool(glab_path), glab_path or "glab is not on PATH"
    ruff_path = _which("ruff")
    pytest_problem, pytest_fix = pytest_check()

    deps: list[dict[str, Any]] = [
        {
            "id": "git",
            "name": "git",
            "required": True,
            "ok": bool(git_path),
            "detail": git_path or "not found on PATH",
            "fix": "install git",
            "installable": False,
        },
        {
            "id": "gh",
            "name": "GitHub CLI (gh)",
            "required": provider == PROVIDER_GITHUB,
            "ok": gh_ok,
            "detail": gh_detail,
            "fix": "install the GitHub CLI, then run `gh auth login`",
            "installable": False,
        },
        {
            "id": "pytest",
            "name": "pytest (runs the target's tests)",
            "required": True,
            "ok": not pytest_problem,
            "detail": pytest_problem or sys.executable,
            "fix": pytest_fix,
            "installable": False,
        },
        {
            "id": "glab",
            "name": "GitLab CLI (glab)",
            "required": provider == PROVIDER_GITLAB,
            "ok": glab_ok,
            "detail": glab_detail,
            "fix": "install the GitLab CLI, then run `glab auth login`",
            "installable": False,
        },
        {
            "id": "ruff",
            "name": "ruff (grounds bug discovery)",
            "required": False,
            "ok": bool(ruff_path),
            "detail": ruff_path or "not found — discovery falls back to a compile check",
            "fix": "install ruff into the app environment",
            "installable": True,
        },
    ]
    blocking = [d["id"] for d in deps if d["required"] and not d["ok"]]
    return {"deps": deps, "ok": not blocking, "blocking": blocking}


def install_deps() -> dict[str, Any]:
    """Install the optional dependencies that can be installed safely.

    Only ``ruff``, and only into the interpreter already running this app — never
    a system-wide install, and never an authenticated CLI.
    """
    if _which("ruff"):
        return {"ok": True, "installed": [], "detail": "ruff already present"}
    cmd = isolated_python_argv("-m", "pip", "install", "--quiet", "ruff")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=300.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "installed": [], "error": f"install failed: {exc}"}
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
        # pip inherits the gateway environment, so an authenticated private
        # index echoes its request URL — token and all — to stderr on an auth
        # failure. The dashboard route that serves this payload redacts what
        # it sends, but its regexes need the full credential shape to match:
        # bounding first can cut a token mid-match, leaving a fragment no
        # downstream pass can recognise. The whole line is redacted BEFORE its
        # bound, so a recognised credential straddling the 200-char boundary
        # cannot leak as an unredacted partial. A line the pass cannot scan is
        # withheld rather than served.
        try:
            safe_tail = redact(tail[0])[:200]
        except Exception:  # noqa: BLE001 - never serve unscanned pip output
            safe_tail = "[withheld: redaction unavailable]"
        return {"ok": False, "installed": [], "error": f"pip failed: {safe_tail}"}
    return {"ok": True, "installed": ["ruff"], "detail": "ruff installed"}
