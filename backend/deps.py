"""Preflight: are the external tools a run depends on actually present?

A run shells out to a handful of binaries. Discovering a missing one halfway
through a cycle wastes the whole cycle, so the UI asks this up front and can show
what to install.

Reports rather than repairs. The upstream version could install its internal
toolchain packages itself; here the hard dependencies (``git`` plus the forge CLI
matching the configured target - ``gh`` for GitHub, ``glab`` for GitLab) are
things a user installs and authenticates deliberately; silently installing an
authenticated CLI on someone's behalf is not this app's business. Two plain pip
packages are installed: the optional linter, on request, into the app's own
environment, and the gate's pytest, at a run start or calibration whose interpreter
has none, into a cache folder of its own (``spine/gate_pytest.py``).
"""

from __future__ import annotations

from . import _host

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, NamedTuple


from ..profiles import target_provider
from ..profiles.gitlab_repo.glab_cli import gitlab_url_host, glab_env
from ..spine import gate_pytest, new_tree
from ..spine.gate_child import SandboxUnavailableError, run_gate_child
from ..spine.push_policy import strip_credential_env
from .clone_setup import PROVIDER_GITHUB, PROVIDER_GITLAB
from .redaction import redact
from .store import APP_NAME, config_path, read_json, scratch_dir
from .vendor_subprocess_utf8 import UTF8_TEXT

isolated_python_argv = _host.need_sdk("isolated_python_argv")
run_sandboxed = _host.need_sdk("run_sandboxed")

logger = logging.getLogger(__name__)

_PROBE_TIMEOUT_S = 15.0
_PIP_TIMEOUT_S = 300.0

#: How the pytest row's problem starts when the probe ran and pytest was not there.
_PYTEST_MISSING = "pytest is not installed in the interpreter the test gate uses"

#: The pip requirement the preflight installs for the gate.
_GATE_PYTEST_REQUIREMENT = "pytest>=9,<10"

#: The only pip settings the gate's install takes from the gateway's environment, so a mirror
#: works: Kiro Crew's own installers keep the same ones.
_PIP_INDEX_ENV = (
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "PIP_TRUSTED_HOST",
    "PIP_CERT",
    "PIP_CLIENT_CERT",
)

#: The pytest row's fix when the probe found no pytest.
_INSTALL_PYTEST_FIX = (
    "start a run or a calibration to install pytest for the test gate, with this "
    "computer able to reach your package index, or run Kiro Crew from a Python "
    "environment that has pytest installed"
)

#: The pytest row's fix when pytest is there but did not start, or the interpreter could not.
_BROKEN_PYTEST_FIX = "run Kiro Crew from a Python environment that has a working pytest installed"

_INSTALL_LOCK = threading.Lock()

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
    """*binary*'s full path on PATH, or ``""``.

    Only PATH's absolute entries are asked, by full path: a bare-name
    ``shutil.which`` searches the current directory first on Windows, and a
    relative PATH entry names a folder inside it on every system. ``Path`` and not
    ``os.path.isabs``, which takes a Windows path with no drive for absolute.
    """
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        found = shutil.which(os.path.join(entry, binary)) if Path(entry).is_absolute() else None
        if found:
            return found
    return ""


def _forge_cli_authenticated(
    binary: str, *, host: str = "", env: "dict[str, str] | None" = None
) -> tuple[bool, str]:
    """Whether a forge CLI (``gh``/``glab``) has a live login.

    Presence on PATH is not enough: an unauthenticated CLI fails only when a
    pull/merge request is drafted, which is the worst moment to find out. A
    *host* asks about that host's login alone (``--hostname``). The program started
    is the one :func:`_which` found, by its full path: a bare name is looked up
    again at the start, by other rules.
    """
    path = _which(binary)
    if not path:
        return False, f"{binary} is not on PATH"
    argv = [path, "auth", "status"] + (["--hostname", host] if host else [])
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
                    f"could not run {sys.executable} -m pytest: {exc}", _BROKEN_PYTEST_FIX
                )
    except (SandboxUnavailableError, ValueError) as exc:
        return _PytestCheck(f"{type(exc).__name__}: {exc}", _SANDBOX_REFUSED_FIX)
    except OSError as exc:
        return _PytestCheck(
            f"could not make or remove the probe's empty folder: {exc}", _PROBE_FOLDER_FIX
        )
    if proc.returncode == 0:
        return _PytestCheck("", _INSTALL_PYTEST_FIX)
    if gate_pytest.says_no_pytest(proc.stderr):
        return _PytestCheck(
            f"{_PYTEST_MISSING} ({sys.executable}), so no test can run",
            _INSTALL_PYTEST_FIX,
        )
    return _PytestCheck(
        f"pytest did not start in the interpreter the test gate uses ({sys.executable}): "
        f"{_safe_tail(proc.stderr)}",
        _BROKEN_PYTEST_FIX,
    )


def _gate_pytest_check() -> _PytestCheck:
    """:func:`gate_pytest_problem`'s answer, with the pytest row's fix."""
    inherited = {"PYTHONPATH": os.environ["PYTHONPATH"]} if os.environ.get("PYTHONPATH") else {}
    gate_path = gate_pytest.pythonpath()
    env = gate_pytest.with_gate_pytest({**inherited, "PYTEST_ADDOPTS": ""}, gate_path)
    check = _probe_pytest(
        _empty_probe_folder,
        lambda argv, cwd: run_gate_child(argv, cwd=cwd, timeout=_PROBE_TIMEOUT_S, env=env),
    )
    if not check.problem:
        gate_pytest.probe_passed(gate_path)
    return check


def _safe_tail(stderr: str | None) -> str:
    """A child's last stderr line, redacted and then cut to 200 characters, or withheld."""
    tail = (stderr or "").strip().splitlines()[-1:] or [""]
    # pip inherits the gateway environment, so an authenticated private
    # index echoes its request URL, token and all, to stderr on an auth
    # failure. The dashboard route that serves this payload redacts what
    # it sends, but its regexes need the full credential shape to match:
    # bounding first can cut a token mid-match, leaving a fragment no
    # downstream pass can recognise. The whole line is redacted BEFORE its
    # bound, so a recognised credential straddling the 200-char boundary
    # cannot leak as an unredacted partial. A line the pass cannot scan is
    # withheld rather than served.
    try:
        return redact(tail[0])[:200]
    except Exception:  # noqa: BLE001 - never serve unscanned pip output
        return "[withheld: redaction unavailable]"


def _remove(path: Path) -> None:
    """Remove *path* whatever it is: a link, a file or a folder."""
    if gate_pytest.is_link(path) or path.is_file():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path, ignore_errors=True)


def _pip_env(temp: Path) -> dict[str, str]:
    """The environment of the gate's pip, whose temporary folder is *temp*.

    The gateway's, without its credential-shaped, ``PIP_*`` and ``PYTHON*`` names, and with no
    pip configuration file. Only the index and certificate variables (``_PIP_INDEX_ENV``) are
    put back.
    """
    env = {
        name: value
        for name, value in strip_credential_env(dict(os.environ)).items()
        if not name.upper().startswith(("PIP_", "PYTHON"))
    }
    env.update({name: os.environ[name] for name in _PIP_INDEX_ENV if os.environ.get(name)})
    env["PIP_CONFIG_FILE"] = os.devnull
    env.update(dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temp)))
    return env


def install_gate_pytest() -> str:
    """Install pytest into ``gate_pytest.folder()``; ``""`` on success, else why not.

    pip runs with ``-I`` from a new empty folder, so it imports nothing from the cache
    folder or ``PYTHONPATH``, takes wheels only, so no package code runs outside the
    sandbox, and writes no bytecode. It reads no pip configuration file (:func:`_pip_env`).
    It works in a new folder in the data directory, which the gate child cannot reach, and
    without pip's cache, which that child can write, so the manifest (``gate_pytest.record``)
    is of what pip downloaded. The files are then copied into a new folder beside the target
    (``new_tree.copy_into_new_folder``), which is swapped into place. Leftovers of an earlier
    install that did not finish are removed first. Call under
    ``_INSTALL_LOCK``.
    """
    target = gate_pytest.folder()
    if target is None:
        return "could not install pytest for the test gate: this user has no home folder"
    if gate_pytest.is_link(target.parent) or gate_pytest.is_link(target):
        return f"refusing to install pytest for the test gate: {target} is reached through a link"
    if gate_pytest.inside_data_home(target):
        return (
            f"refusing to install pytest for the test gate: {target} is inside the Kiro Crew "
            "data folder, which the test gate hides; set XDG_CACHE_HOME (LOCALAPPDATA on "
            "Windows) to a folder outside it"
        )
    data = gate_pytest.manifest_path().parent
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        for leftover in [*target.parent.glob(".gate-pytest-*"), *data.glob(".gate-pytest-*")]:
            _remove(leftover)
        work = Path(tempfile.mkdtemp(dir=data, prefix=".gate-pytest-"))
    except OSError as exc:
        return f"could not make a folder for the test gate's pytest under {target.parent}: {exc}"
    staging: Path | None = None
    try:
        fresh, temp, empty = work / "new", work / "tmp", work / "cwd"
        for made in (fresh, temp, empty):
            made.mkdir()
        proc = subprocess.run(
            isolated_python_argv(
                "-I",
                "-m",
                "pip",
                "install",
                "--quiet",
                "--disable-pip-version-check",
                "--no-input",
                "--no-cache-dir",
                "--no-compile",
                "--only-binary=:all:",
                "--target",
                str(fresh),
                _GATE_PYTEST_REQUIREMENT,
            ),
            cwd=str(empty),
            env=_pip_env(temp),
            capture_output=True,
            timeout=_PIP_TIMEOUT_S,
            **UTF8_TEXT,
        )
        if proc.returncode != 0:
            tail = _safe_tail(proc.stderr)
            return f"could not install pytest for the test gate: pip failed: {tail}"
        files = gate_pytest.record(fresh)
        staging = new_tree.copy_into_new_folder(fresh, files, target.parent, ".gate-pytest-")
        stale = target.with_name(f"{staging.name}-old")
        if target.exists():
            target.rename(stale)
        try:
            staging.rename(target)
        except OSError:
            if stale.exists():
                stale.rename(target)
            raise
        _remove(stale)
    except subprocess.TimeoutExpired:
        return f"could not install pytest for the test gate: pip took over {_PIP_TIMEOUT_S:.0f} s"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not install pytest for the test gate: {exc}"
    finally:
        _remove(work)
        if staging is not None:
            _remove(staging)
    logger.warning("%s: installed pytest for the test gate into %s", APP_NAME, target)
    return ""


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


def ensure_gate_pytest() -> str:
    """:func:`gate_pytest_problem`, after installing pytest once when the probe found none.

    For a run start and a calibration (``runner._refuse_without_gate_pytest``). A refusal of
    the probe's child, a pytest that did not start, or an interpreter that could not, is
    returned as it is, and so is a missing pytest when the gateway's own interpreter has one.
    Installs are serialized, and the probe is asked again under the lock, so concurrent
    preflights install once.
    """
    problem = gate_pytest_problem()
    if not problem.startswith(_PYTEST_MISSING) or gate_pytest.interpreter_has_pytest():
        return problem
    with _INSTALL_LOCK:
        problem = gate_pytest_problem()
        if not problem.startswith(_PYTEST_MISSING):
            return problem
        failed = install_gate_pytest()
        if failed:
            return f"{problem}; {failed}"
        return gate_pytest_problem()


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
    env = gate_pytest.with_gate_pytest(
        strip_credential_env({**os.environ, "PYTEST_ADDOPTS": ""}), gate_pytest.pythonpath()
    )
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
        return {"ok": False, "installed": [], "error": f"pip failed: {_safe_tail(proc.stderr)}"}
    return {"ok": True, "installed": ["ruff"], "detail": "ruff installed"}
