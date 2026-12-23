"""A gate interpreter without pytest is a preflight failure, not an invalid agent test.

Every gate step runs ``sys.executable -m pytest``. The packaged app's bundled interpreter
has no pytest, so without a preflight each candidate fails T2 "reproducing test does not
collect" while no test runs. The run must refuse up front and say why.

The probe runs through the gate's own child (``spine/gate_child.py``), so it meets the
sandbox, masks and environment a gate step meets, and a mask that cannot apply reads as
the step's own refusal, never as a missing pytest. The suite's floor runs the probe as a
plain child (``tests/conftest.py``); the tests here that name ``gate_child_for_the_probe``
put the gate's child back. What a real sandbox shows the probe is pinned with the gate's
other children, in ``tests/test_gate_data_home_mask.py``.

The stdio MCP server's report starts no gate step and says so (``check_deps_for_chat``): its
pytest row asks the backend SDK's ``run_sandboxed``, in ``standard`` mode with no mask,
whether pytest is there.
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from auto_improvement.backend import deps, mcp_server, store
from auto_improvement.backend import runner as R
from auto_improvement.profiles.github_repo import profile as prof
from auto_improvement.spine import gate_child, push_policy

_MASK = ("extra_hidden_dirs", "hide_data_home", "hide_kiro_home")

#: Every mask keyword the backend SDK's ``run_sandboxed`` takes.
_SDK_MASK_KEYWORDS = (
    "extra_hidden_dirs",
    "hide_data_home_secrets",
    "hide_data_home",
    "hide_kiro_home",
)

_INSTALL_PYTEST_FIX = (
    "start a run or a calibration to install pytest for the test gate, with this "
    "computer able to reach your package index, or run Kiro Crew from a Python "
    "environment that has pytest installed"
)
_BROKEN_PYTEST_FIX = "run Kiro Crew from a Python environment that has a working pytest installed"

_IMPORT_PATH_OVERRIDES = ("PYTHONPATH", "PYTHONHOME")


@pytest.fixture(scope="module")
def python_without_pytest(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A real interpreter that cannot import pytest: a fresh venv with nothing in it.

    Probed without the inherited import-path overrides, as every test using it runs.
    """
    venv = tmp_path_factory.mktemp("bare") / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120
    )
    exe = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    env = {k: v for k, v in os.environ.items() if k not in _IMPORT_PATH_OVERRIDES}
    probe = subprocess.run(
        [str(exe), "-c", "import pytest"], capture_output=True, timeout=60, env=env
    )
    assert probe.returncode != 0, "a bare venv must not be able to import pytest"
    return str(exe)


@pytest.fixture
def gate_without_pytest(python_without_pytest: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """Make the bare venv the gate interpreter, with no import-path override to leak pytest."""
    for name in _IMPORT_PATH_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "executable", python_without_pytest)
    return python_without_pytest


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path: Path, _floor_monkeypatch: pytest.MonkeyPatch) -> None:
    from auto_improvement.backend import store

    (tmp_path / "data").mkdir()
    (tmp_path / "scratch").mkdir()
    _floor_monkeypatch.setattr(store, "data_dir", lambda: tmp_path / "data")
    _floor_monkeypatch.setattr(store, "scratch_dir", lambda: tmp_path / "scratch")


@pytest.fixture
def gate_child_for_the_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """The probe through the gate's own child, as it runs in the app."""
    monkeypatch.setattr(deps, "run_gate_child", gate_child.run_gate_child)


def _no_backend() -> Exception:
    return gate_child.SandboxUnavailableError("no backend", kind="no_backend", detail="probe")


def _inside_a_sandbox() -> Exception:
    """What the backend SDK raises for a masked spawn from a process inside its sandbox."""
    return gate_child.SandboxUnavailableError(
        "the hidden paths cannot be applied to a child on this host, so no child was started",
        kind="no_backend",
        detail="the sandbox would not carry the hidden paths for this spawn",
    )


def _refused(error: Exception, calls: list[dict[str, Any]]):
    """``run_sandboxed`` that records each call and raises *error* for a masked one."""

    def fake(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": list(argv), **kwargs})
        if "hide_data_home" in kwargs:
            raise error
        return subprocess.CompletedProcess(argv, 0, "pytest 9", "")

    return fake


def test_the_probe_passes_with_an_interpreter_that_has_pytest() -> None:
    assert deps.gate_pytest_problem() == ""


def test_the_probe_gets_the_gates_environment(
    gate_child_for_the_probe: None, bound_ctx: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host variables survive (a user-site pytest needs APPDATA/PYTHONUSERBASE),
    inherited pytest options are cleared, and credentials are dropped. The child is the
    gate's: strict, the gate's mask, from an empty folder of its own in the scratch root."""
    seen: list[dict[str, Any]] = []

    def _fake(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append({"argv": list(argv), "listed": os.listdir(kwargs["cwd"]), **kwargs})
        return subprocess.CompletedProcess(argv, 0, "pytest 9", "")

    monkeypatch.setenv("APPDATA", "appdata-for-user-site")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p no_such_plugin_for_this_probe")
    monkeypatch.setenv("GITHUB_TOKEN", "not-a-real-token")
    monkeypatch.setattr(gate_child, "run_sandboxed", _fake)
    assert deps.gate_pytest_problem() == ""
    (call,) = seen
    assert call["argv"] == [sys.executable, "-m", "pytest", "--version"]
    assert call["env"]["APPDATA"] == "appdata-for-user-site"
    assert call["env"]["PYTEST_ADDOPTS"] == ""
    assert "GITHUB_TOKEN" not in call["env"]
    assert call["mode"] == "strict"
    assert call["hide_data_home"] is bound_ctx and call["hide_kiro_home"] is True
    assert call["extra_hidden_dirs"] == push_policy.write_protected_targets_beside(
        bound_ctx.data_home
    )
    assert call["timeout"] == deps._PROBE_TIMEOUT_S
    probe = Path(call["cwd"])
    assert probe.parent == Path(store.scratch_path()).resolve()
    assert probe.name.startswith(".pytest-probe-") and call["listed"] == []
    assert not probe.exists(), "the probe's folder outlives it"


@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(lambda: (_no_backend(), None), id="no-backend"),
        pytest.param(lambda: (ValueError("cwd refused"), None), id="cwd-refused"),
        pytest.param(
            lambda: (None, push_policy.WriteProtectedFolders(unlisted=("/nowhere/.kiro",))),
            id="write-protected-folder",
        ),
    ],
)
def test_a_mask_that_cannot_apply_is_reported_as_the_steps_own_refusal(
    refusal: Any, gate_child_for_the_probe: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report carries what a gate step raises for the same refusal, as a step's
    failure is recorded, and never reads as a missing pytest."""
    error, folders = refusal()
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(gate_child, "IS_WINDOWS", False)
    monkeypatch.setattr(gate_child, "run_sandboxed", _refused(error or _no_backend(), calls))
    if folders is not None:
        monkeypatch.setattr(gate_child, "make_write_protected_folders", lambda _home: folders)
    with pytest.raises(Exception) as step:
        prof._run(["pytest"], cwd=tmp_path, timeout=5)
    problem = deps.gate_pytest_problem()
    assert problem == f"{type(step.value).__name__}: {step.value}"
    assert "pytest is not installed" not in problem
    assert all("hide_data_home" in call for call in calls), "nothing ran unmasked"


def test_on_windows_the_probe_runs_unmasked_as_a_gate_step_does(
    gate_child_for_the_probe: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows has no sandbox backend, so the masked probe refuses and the same argv runs
    again with the mask keywords dropped and every other argument kept, as a step does."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(gate_child, "IS_WINDOWS", True)
    monkeypatch.setattr(gate_child, "run_sandboxed", _refused(_no_backend(), calls))
    assert deps.gate_pytest_problem() == ""
    masked, unmasked = calls
    assert {name: value for name, value in masked.items() if name not in _MASK} == unmasked
    assert all(name in masked and name not in unmasked for name in _MASK)


def test_on_windows_an_unmasked_probe_without_pytest_still_says_so(
    gate_child_for_the_probe: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "hide_data_home" in kwargs:
            raise _no_backend()
        return subprocess.CompletedProcess(argv, 1, "", "No module named pytest")

    monkeypatch.setattr(gate_child, "IS_WINDOWS", True)
    monkeypatch.setattr(gate_child, "run_sandboxed", fake)
    assert "pytest is not installed" in deps.gate_pytest_problem()


@pytest.mark.parametrize(
    "returncode", [pytest.param(0, id="present"), pytest.param(1, id="absent")]
)
def test_chats_get_deps_asks_only_whether_pytest_is_there_from_inside_a_sandbox(
    returncode: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stdio MCP server runs inside the agent's sandbox, where every masked spawn is
    refused. Its ``get_deps`` names itself (``check_deps_for_chat``), never reaches the gate's
    child, and asks ``run_sandboxed`` in ``standard`` mode with no mask keyword, so its
    pytest row reads as the plain probe's did: the interpreter when pytest is there, a
    missing pytest when not."""
    monkeypatch.setenv("KIROCREW_SANDBOX_ACTIVE", "1")
    monkeypatch.setenv("KIROCREW_SANDBOX_LEVEL", "strict")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p no_such_plugin_for_this_probe")
    monkeypatch.setenv("GITHUB_TOKEN", "not-a-real-token")
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    gate: list[dict[str, Any]] = []
    monkeypatch.setattr(gate_child, "IS_WINDOWS", False)
    monkeypatch.setattr(gate_child, "run_sandboxed", _refused(_inside_a_sandbox(), gate))
    seen: list[dict[str, Any]] = []

    def _presence(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append({"argv": list(argv), "listed": os.listdir(kwargs["cwd"]), **kwargs})
        stderr = "" if returncode == 0 else f"{sys.executable}: No module named pytest"
        return subprocess.CompletedProcess(argv, returncode, "", stderr)

    monkeypatch.setattr(deps, "run_sandboxed", _presence)
    asked: list[str] = []
    for_chat = deps.check_deps_for_chat

    def _check_deps_for_chat() -> dict[str, Any]:
        asked.append("check_deps_for_chat")
        return for_chat()

    monkeypatch.setattr(deps, "check_deps_for_chat", _check_deps_for_chat)
    monkeypatch.setattr(deps, "check_deps", lambda: pytest.fail("chat asked for the gate's report"))
    monkeypatch.setattr(deps, "_gh_authenticated", lambda: (True, "authenticated"))
    get_deps, _description, _schema = mcp_server.TOOLS["get_deps"]
    report = get_deps({})
    assert asked == ["check_deps_for_chat"]
    assert gate == [], "chat's get_deps reached the gate's masked child"
    (call,) = seen
    assert not set(call) & set(_SDK_MASK_KEYWORDS)
    assert call["argv"] == [sys.executable, "-m", "pytest", "--version"]
    assert call["mode"] == "standard" and call["timeout"] == deps._PROBE_TIMEOUT_S
    assert call["env"]["PYTEST_ADDOPTS"] == "" and "GITHUB_TOKEN" not in call["env"]
    probe = Path(call["cwd"])
    assert probe.parent == tmp_path / "tmp" and call["listed"] == []
    assert not probe.exists(), "the probe's folder outlives it"
    row = next(d for d in report["deps"] if d["id"] == "pytest")
    if returncode == 0:
        assert row == {
            "id": "pytest",
            "name": "pytest (runs the target's tests)",
            "required": True,
            "ok": True,
            "detail": sys.executable,
            "fix": _INSTALL_PYTEST_FIX,
            "installable": False,
        }
        assert "pytest" not in report["blocking"]
    else:
        assert row["ok"] is False and "pytest is not installed" in row["detail"]
        assert row["fix"] == _INSTALL_PYTEST_FIX and "pytest" in report["blocking"]


@pytest.mark.parametrize(
    ("report", "refusal", "kind"),
    [
        pytest.param(
            "gateway",
            lambda: (_no_backend(), None),
            "SandboxUnavailableError",
            id="gateway-no-backend",
        ),
        pytest.param(
            "gateway",
            lambda: (ValueError("cwd refused"), None),
            "ValueError",
            id="gateway-cwd-refused",
        ),
        pytest.param(
            "gateway",
            lambda: (None, push_policy.WriteProtectedFolders(unlisted=("/nowhere/.kiro",))),
            "WriteProtectedFolderRefused",
            id="gateway-write-protected-folder",
        ),
        pytest.param(
            "chat", lambda: (_no_backend(), None), "SandboxUnavailableError", id="chat-no-backend"
        ),
    ],
)
def test_a_refusal_never_carries_the_install_pytest_fix(
    report: str,
    refusal: Any,
    kind: str,
    gate_child_for_the_probe: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where the sandbox refuses the probe's child, on the gateway's report or on chat's, the
    pytest row carries the refusal and a fix of its own, never the install-pytest one."""
    error, folders = refusal()
    error = error or _no_backend()
    monkeypatch.setattr(gate_child, "IS_WINDOWS", False)
    monkeypatch.setattr(gate_child, "run_sandboxed", _refused(error, []))
    if folders is not None:
        monkeypatch.setattr(gate_child, "make_write_protected_folders", lambda _home: folders)

    def _refusing(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise error

    monkeypatch.setattr(deps, "run_sandboxed", _refusing)
    monkeypatch.setattr(deps, "_gh_authenticated", lambda: (True, "authenticated"))
    out = deps.check_deps() if report == "gateway" else deps.check_deps_for_chat()
    row = next(d for d in out["deps"] if d["id"] == "pytest")
    assert row["ok"] is False and "pytest" in out["blocking"]
    assert row["detail"].startswith(f"{kind}: ")
    assert "pytest is not installed" not in row["detail"]
    assert row["fix"] == deps._SANDBOX_REFUSED_FIX
    assert row["fix"] != _INSTALL_PYTEST_FIX


class _FolderNotRemoved:
    """An empty probe folder that is made, but whose removal fails after the child returned."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.error = PermissionError(errno.EACCES, "Permission denied", str(path))

    def __enter__(self) -> str:
        self.path.mkdir()
        return str(self.path)

    def __exit__(self, *exc_info: object) -> None:
        raise self.error


@pytest.mark.parametrize(
    "report", [pytest.param("gateway", id="gateway"), pytest.param("chat", id="chat")]
)
def test_a_probe_folder_that_cannot_be_made_carries_its_own_fix(
    report: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``OSError`` while the probe's empty folder is made (for the gateway's report, its
    scratch root included) is the operating system's error about that folder: the pytest row
    carries it with a fix of its own, never the install-pytest one, and no child starts."""
    started: list[list[str]] = []

    def _start(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        started.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "pytest 9", "")

    monkeypatch.setattr(deps, "run_gate_child", _start)
    monkeypatch.setattr(deps, "run_sandboxed", _start)
    monkeypatch.setattr(deps, "_gh_authenticated", lambda: (True, "authenticated"))
    if report == "gateway":
        error = PermissionError(errno.EACCES, "Permission denied", str(tmp_path / "scratch"))

        def _scratch_root_the_os_refuses() -> Path:
            raise error

        monkeypatch.setattr(deps, "scratch_dir", _scratch_root_the_os_refuses)
        out = deps.check_deps()
    else:
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing" / "tmp"))
        out = deps.check_deps_for_chat()
    row = next(d for d in out["deps"] if d["id"] == "pytest")
    assert row["ok"] is False and "pytest" in out["blocking"]
    assert row["detail"].startswith("could not make or remove the probe's empty folder: ")
    if report == "gateway":
        assert row["detail"] == f"could not make or remove the probe's empty folder: {error}"
    assert row["fix"] == deps._PROBE_FOLDER_FIX and row["fix"] != _INSTALL_PYTEST_FIX
    assert "could not run" not in row["detail"]
    assert started == [], "a child started without its folder"


def test_a_probe_folder_that_cannot_be_removed_carries_its_own_fix(
    tmp_path: Path,
) -> None:
    """A folder whose removal fails after the child returned is still the folder's error."""
    folder = _FolderNotRemoved(tmp_path / "probe")
    ran: list[Path] = []

    def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        ran.append(cwd)
        return subprocess.CompletedProcess(argv, 0, "pytest 9", "")

    check = deps._probe_pytest(lambda: folder, _run)
    assert ran == [tmp_path / "probe"]
    assert check == deps._PytestCheck(
        f"could not make or remove the probe's empty folder: {folder.error}",
        deps._PROBE_FOLDER_FIX,
    )


def test_only_an_error_from_starting_the_child_says_pytest_could_not_run(
    tmp_path: Path,
) -> None:
    """The other side of the split: an ``OSError`` from the child's start says the
    interpreter could not run pytest, and the probe's folder is still removed."""
    probes = tmp_path / "probes"
    probes.mkdir()
    error = FileNotFoundError(errno.ENOENT, "No such file or directory", sys.executable)

    def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        raise error

    check = deps._probe_pytest(lambda: tempfile.TemporaryDirectory(dir=probes), _run)
    assert check == deps._PytestCheck(
        f"could not run {sys.executable} -m pytest: {error}", _BROKEN_PYTEST_FIX
    )
    assert os.listdir(probes) == [], "the probe's folder outlives it"


def test_check_deps_blocks_when_the_gate_interpreter_has_no_pytest(
    gate_without_pytest: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deps, "_gh_authenticated", lambda: (True, "authenticated"))
    report = deps.check_deps()
    assert "pytest" in report["blocking"]
    assert report["ok"] is False
    entry = next(d for d in report["deps"] if d["id"] == "pytest")
    assert entry["required"] is True
    assert "pytest is not installed" in entry["detail"]


def test_a_run_refuses_to_start_instead_of_failing_every_candidate(
    gate_without_pytest: str,
) -> None:
    supervisor = R.RunSupervisor()
    with pytest.raises(RuntimeError, match="pytest is not installed"):
        supervisor.start({})
    assert supervisor.status()["status"] == R.STATUS_IDLE


def test_calibration_refuses_too(gate_without_pytest: str) -> None:
    supervisor = R.RunSupervisor()
    with pytest.raises(RuntimeError, match="pytest is not installed"):
        supervisor.calibrate({})
    assert supervisor.status()["status"] == R.STATUS_IDLE


def test_a_stop_during_the_probe_cancels_the_calibration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disabling the app while the probe runs must not let calibration start after it."""
    supervisor = R.RunSupervisor()

    def _probe_then_stop() -> str:
        supervisor.stop()
        return ""

    monkeypatch.setattr(deps, "gate_pytest_problem", _probe_then_stop)
    with pytest.raises(RuntimeError, match="stopped before it started"):
        supervisor.calibrate({})
    assert supervisor.status()["status"] == R.STATUS_IDLE
