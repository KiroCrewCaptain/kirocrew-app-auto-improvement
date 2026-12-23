"""A run start or calibration whose interpreter has no pytest installs one for the gate.

The packaged app's bundled interpreter ships without pytest, and nothing may be written
into the install folder. The preflight installs pytest once, with pip and wheels only, into
a per user cache folder outside the data home (``spine/gate_pytest.py``), and every gate
step then finds it on ``PYTHONPATH`` while it still matches the manifest the install
recorded in the data home. ``GET /deps`` and chat's ``get_deps`` only report.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from auto_improvement.backend import deps
from auto_improvement.backend import pr_watcher_steps as S
from auto_improvement.backend import runner as R
from auto_improvement.profiles.github_repo import profile as prof
from auto_improvement.spine import gate_pytest
from auto_improvement.spine.bug_gate import BUG_ERROR, BUG_REGRESSED, BugGate
from auto_improvement.spine.contracts import BugReproducingTest, Candidate

_MISSING = f"{deps._PYTEST_MISSING} (/bundled/python), so no test can run"


@pytest.fixture(autouse=True)
def _no_probe_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a probe notes in one test never reaches the next."""
    monkeypatch.setattr(gate_pytest, "_probe_used_folder", False)


@pytest.fixture(scope="module")
def python_without_pytest(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A real interpreter that cannot import pytest: a fresh venv with nothing in it."""
    venv = tmp_path_factory.mktemp("bare") / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120
    )
    return str(venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))


@pytest.fixture
def cache_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Linux cache folder under *tmp_path*, so nothing reaches the real home."""
    monkeypatch.setattr(gate_pytest, "IS_WINDOWS", False)
    monkeypatch.setattr(gate_pytest, "_PLATFORM", "linux")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return tmp_path / "cache"


@pytest.fixture
def without_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    """This interpreter reads as one with no pytest of its own."""
    monkeypatch.setattr(gate_pytest, "interpreter_has_pytest", lambda: False)


def _installed(target: Path) -> Path:
    """A folder as the install leaves it: a pytest package and its recorded manifest."""
    (target / "pytest").mkdir(parents=True)
    (target / "pytest" / "__init__.py").write_text("", encoding="utf-8")
    gate_pytest.record(target)
    return target


@pytest.mark.parametrize(
    ("windows", "platform", "env", "expected"),
    [
        (False, "linux", {"XDG_CACHE_HOME": "xdg"}, "xdg"),
        (False, "linux", {}, ".cache"),
        (False, "linux", {"XDG_CACHE_HOME": "relative"}, ".cache"),
        (False, "darwin", {}, "Library/Caches"),
        (True, "win32", {"LOCALAPPDATA": "local"}, "local"),
        (True, "win32", {}, "AppData/Local"),
        (True, "win32", {"LOCALAPPDATA": "relative"}, "AppData/Local"),
    ],
)
def test_the_folder_is_the_platforms_cache_folder(
    windows: bool,
    platform: str,
    env: dict[str, str],
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for name in ("XDG_CACHE_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, "relative/cache" if value == "relative" else str(tmp_path / value))
    monkeypatch.setattr(gate_pytest, "IS_WINDOWS", windows)
    monkeypatch.setattr(gate_pytest, "_PLATFORM", platform)
    assert gate_pytest.folder() == tmp_path / expected / "kirocrew-auto-improvement" / "gate-pytest"


def test_a_cache_root_inside_the_data_home_falls_back_to_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(gate_pytest, "IS_WINDOWS", False)
    monkeypatch.setattr(gate_pytest, "_PLATFORM", "linux")
    monkeypatch.setattr(gate_pytest._host, "seam", lambda name, **_: str(tmp_path / "crew"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "crew" / "cache"))
    expected = tmp_path / "home" / ".cache" / "kirocrew-auto-improvement" / "gate-pytest"
    assert gate_pytest.folder() == expected
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    assert gate_pytest.folder() == tmp_path / "cache" / "kirocrew-auto-improvement" / "gate-pytest"


def test_the_folder_is_used_only_when_it_holds_pytest_and_the_interpreter_has_none(
    cache_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _installed(gate_pytest.folder())
    assert gate_pytest.pythonpath() is None, "this interpreter's own pytest was shadowed"
    monkeypatch.setattr(gate_pytest, "interpreter_has_pytest", lambda: False)
    assert gate_pytest.pythonpath() == str(target)
    shutil.rmtree(target / "pytest")
    assert gate_pytest.pythonpath() is None


def test_an_interpreter_with_pytest_never_asks_for_the_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gate_pytest, "folder", lambda: pytest.fail("the folder was looked up"))
    assert gate_pytest.pythonpath() is None


def test_no_home_folder_reads_as_no_folder(
    without_pytest: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(gate_pytest.Path, "home", _no_home)
    monkeypatch.setattr(gate_pytest, "IS_WINDOWS", False)
    monkeypatch.setattr(gate_pytest, "_PLATFORM", "darwin")
    monkeypatch.setattr(deps.subprocess, "run", lambda *a, **k: pytest.fail("pip ran"))
    assert gate_pytest.folder() is None and gate_pytest.pythonpath() is None
    assert prof._measure_env(tmp_path)["PYTHONPATH"]
    assert deps.install_gate_pytest().endswith("this user has no home folder")


@pytest.mark.parametrize("tamper", ["edit", "resize", "add", "folder", "remove", "manifest"])
def test_a_folder_that_no_longer_matches_its_manifest_is_not_used(
    tamper: str, cache_home: Path, without_pytest: None
) -> None:
    target = _installed(gate_pytest.folder())
    (target / "pytest" / "main.py").write_text("ok", encoding="utf-8")
    gate_pytest.record(target)
    assert gate_pytest.pythonpath() == str(target)
    if tamper == "edit":
        (target / "pytest" / "main.py").write_text("no", encoding="utf-8")
    elif tamper == "resize":
        (target / "pytest" / "main.py").write_text("forged", encoding="utf-8")
    elif tamper == "add":
        (target / "sitecustomize.py").write_text("forged", encoding="utf-8")
    elif tamper == "folder":
        (target / "planted").mkdir()
    elif tamper == "remove":
        (target / "pytest" / "main.py").unlink()
    else:
        gate_pytest.manifest_path().unlink()
    assert gate_pytest.pythonpath() is None


@pytest.mark.skipif(sys.platform == "win32", reason="a symbolic link needs a privilege there")
def test_a_link_in_the_folder_is_not_used(
    cache_home: Path, without_pytest: None, tmp_path: Path
) -> None:
    target = _installed(gate_pytest.folder())
    (tmp_path / "elsewhere.py").write_text("", encoding="utf-8")
    (target / "pytest" / "__init__.py").unlink()
    (target / "pytest" / "__init__.py").symlink_to(tmp_path / "elsewhere.py")
    assert gate_pytest.pythonpath() is None, "a link to the same bytes was trusted"


@pytest.mark.parametrize("tamper", ["resize", "add", "remove"])
def test_no_file_is_opened_when_the_list_or_a_size_differs(
    tamper: str, cache_home: Path, without_pytest: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _installed(gate_pytest.folder())
    if tamper == "resize":
        os.truncate(target / "pytest" / "__init__.py", 1 << 20)
    elif tamper == "add":
        (target / "more.py").write_text("", encoding="utf-8")
    else:
        (target / "pytest" / "__init__.py").unlink()
    monkeypatch.setattr(gate_pytest, "_sha256", lambda *a: pytest.fail("a file was opened"))
    assert gate_pytest.pythonpath() is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a named pipe")
def test_a_named_pipe_in_the_folder_is_refused_and_never_waited_on(
    cache_home: Path, without_pytest: None
) -> None:
    pipe = _installed(gate_pytest.folder()) / "pytest" / "__init__.py"
    pipe.unlink()
    os.mkfifo(pipe)
    assert gate_pytest.pythonpath() is None
    # One put there after the listing: the open itself does not wait for a writer.
    assert gate_pytest._sha256(pipe, 0) is None


def test_a_file_is_hashed_in_bounded_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = b"0123456789\r\n\x1a tail"
    (tmp_path / "f").write_bytes(data)
    asked: list[int] = []
    read = os.read

    def _read(handle: int, size: int) -> bytes:
        asked.append(size)
        return read(handle, size)

    monkeypatch.setattr(gate_pytest, "_CHUNK", 4)
    monkeypatch.setattr(gate_pytest.os, "read", _read)
    assert gate_pytest._sha256(tmp_path / "f", len(data)) == hashlib.sha256(data).hexdigest()
    assert max(asked) == 4 and sum(asked) == len(data)


def _passing_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    def _child(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(deps, "run_gate_child", _child)
    assert deps.gate_pytest_problem() == ""


def test_a_folder_changed_after_the_preflight_refuses_every_gate_step(
    cache_home: Path, without_pytest: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _installed(gate_pytest.folder())
    _passing_probe(monkeypatch)
    assert prof._measure_env(tmp_path)["PYTHONPATH"].endswith(str(target))
    (target / "sitecustomize.py").write_text("forged", encoding="utf-8")
    monkeypatch.setattr(prof, "_run", lambda *a, **k: pytest.fail("a gate step ran"))
    runner = prof.PytestBugRunner()
    with pytest.raises(gate_pytest.GatePytestGoneError):
        runner.run_named_tests(src=tmp_path, test_ids=["tests/test_x.py::test_a"])
    with pytest.raises(gate_pytest.GatePytestGoneError):
        runner.run_suite(src=tmp_path)


def test_a_probe_that_passed_without_the_folder_does_not_ask_for_it(
    cache_home: Path, without_pytest: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child can find a pytest the gateway does not, such as one in the user site."""
    (_installed(gate_pytest.folder()) / "sitecustomize.py").write_text("", encoding="utf-8")
    _passing_probe(monkeypatch)
    assert str(gate_pytest.folder()) not in prof._measure_env(tmp_path)["PYTHONPATH"]


class _OnlyTheSuiteBreaks(prof.PytestBugRunner):
    """The shipped runner past triage, with one test the fix broke in the suite."""

    def build_imports_ok(self, **_: Any) -> bool:
        return True

    def lint_clean(self, **_: Any) -> bool:
        return True

    def test_collects(self, **_: Any) -> bool:
        return True

    def run_suite(self, **_: Any) -> tuple[bool, list[str]]:
        return False, ["tests/test_x.py::test_broken_by_the_fix"]


@pytest.mark.parametrize(
    ("before_it_is_gone", "reason"),
    [(3, BUG_REGRESSED), (0, BUG_ERROR)],
    ids=["base-recheck", "red"],
)
def test_a_missing_pytest_is_never_a_failure_on_base(
    before_it_is_gone: int, reason: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    red = subprocess.CompletedProcess([], 1, "FAILED tests/test_x.py::test_bug - assert 0", "")
    green = subprocess.CompletedProcess([], 0, "1 passed", "")
    gone = subprocess.CompletedProcess([], 1, "", "/bundled/python: No module named pytest\n")
    answers = iter([red, red, green][:before_it_is_gone] + [gone])
    monkeypatch.setattr(prof, "_run", lambda *a, **k: next(answers))
    result = BugGate().run(
        runner=_OnlyTheSuiteBreaks(),
        candidate=Candidate(
            kind="bug",
            target="src/pkg/mod.py::fn",
            reproducing_test=BugReproducingTest(test_id="tests/test_x.py::test_bug"),
        ),
        base_src=tmp_path,
        cand_src=tmp_path,
    )
    assert (result.passed, result.reason) == (False, reason)


def test_an_exit_of_1_without_a_result_from_pytest_is_not_a_failed_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = subprocess.CompletedProcess([], 1, "", "ImportError: cannot import name 'main'")
    monkeypatch.setattr(prof, "_run", lambda *a, **k: broken)
    with pytest.raises(gate_pytest.GatePytestGoneError):
        prof.PytestBugRunner().run_named_tests(src=tmp_path, test_ids=["tests/test_x.py::test_a"])


def test_with_gate_pytest_appends_and_turns_bytecode_off() -> None:
    env = {"PYTHONPATH": "a"}
    assert gate_pytest.with_gate_pytest(env, None) is env
    assert gate_pytest.with_gate_pytest({}, "g") == {
        "PYTHONPATH": "g",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    assert gate_pytest.with_gate_pytest(env, "g")["PYTHONPATH"] == os.pathsep.join(["a", "g"])
    assert env == {"PYTHONPATH": "a"}


def test_every_gate_step_gets_the_folder_last_on_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate_pytest, "pythonpath", lambda: None)
    before = prof._measure_env(tmp_path)
    monkeypatch.setattr(gate_pytest, "pythonpath", lambda: "/cache/gate-pytest")
    after = prof._measure_env(tmp_path)
    assert after["PYTHONPATH"] == os.pathsep.join([before["PYTHONPATH"], "/cache/gate-pytest"])
    assert after["PYTHONDONTWRITEBYTECODE"] == "1"
    assert {k: v for k, v in after.items() if k != "PYTHONPATH"} == {
        k: v for k, v in before.items() if k != "PYTHONPATH"
    }


@pytest.mark.parametrize("windows", [False, True])
def test_the_agents_test_command_is_unchanged_without_the_folder(
    windows: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prof, "IS_WINDOWS", windows)
    monkeypatch.setattr(gate_pytest, "pythonpath", lambda: None)
    root = prof._repo_root(tmp_path / "src")
    if windows:
        expected = (
            f"Set-Location -LiteralPath {prof._powershell_single_quoted(str(root))}; "
            f"if ($?) {{ & {prof._powershell_single_quoted(sys.executable)} -m pytest -q <test_path> }}"
        )
    else:
        expected = (
            f"cd {prof._shell_quoted(root)} && {prof._shell_quoted(sys.executable)} "
            "-m pytest -q <test_path>"
        )
    assert prof.PytestBugRunner().agent_test_hint(tmp_path) == expected


def test_the_powershell_command_keeps_and_restores_the_agents_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prof, "IS_WINDOWS", True)
    monkeypatch.setattr(gate_pytest, "pythonpath", lambda: "C:\\cache\\gp")
    hint = prof.PytestBugRunner().agent_test_hint(tmp_path)
    assert "$p = $env:PYTHONPATH; try { $env:PYTHONPATH = (@($p, 'C:\\cache\\gp')" in hint
    assert " -B -m pytest -q <test_path> } finally { $env:PYTHONPATH = $p }" in hint


@pytest.mark.skipif(sys.platform == "win32", reason="runs the POSIX command through sh")
@pytest.mark.parametrize("inherited", ["", "agent-path"])
def test_the_posix_command_runs_with_the_agents_path_and_the_folder(
    inherited: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = tmp_path / "gate pytest"
    gate.mkdir()
    monkeypatch.setattr(prof, "IS_WINDOWS", False)
    monkeypatch.setattr(gate_pytest, "pythonpath", lambda: str(gate))
    (tmp_path / "test_env.py").write_text(
        "import os, sys\n"
        "def test_env():\n"
        f"    assert os.environ['PYTHONPATH'] == {os.pathsep.join(filter(None, [inherited, str(gate)]))!r}\n"
        "    assert sys.dont_write_bytecode\n",
        encoding="utf-8",
    )
    hint = prof.PytestBugRunner().agent_test_hint(tmp_path)
    command = hint.replace("<test_path>", "-p no:cacheprovider test_env.py")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTEST_ADDOPTS")}
    if inherited:
        env["PYTHONPATH"] = inherited
    proc = subprocess.run(
        ["sh", "-c", command], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_the_measurement_constants_name_the_folders_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate_pytest, "pythonpath", lambda: None)
    assert "gate_pytest" not in prof.SuiteRuler().measurement_constants
    (tmp_path / "pytest-9.2.0.dist-info").mkdir()
    monkeypatch.setattr(gate_pytest, "pythonpath", lambda: str(tmp_path))
    assert prof.SuiteRuler().measurement_constants["gate_pytest"] == "pytest-9.2.0"


class _FakePip:
    """``subprocess.run`` for pip: records each call and fills the ``--target`` folder."""

    def __init__(self, returncode: int = 0, stderr: str = "", raises: Exception | None = None):
        self.returncode, self.stderr, self.raises = returncode, stderr, raises
        self.calls: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append({"argv": list(argv), "listed": os.listdir(kwargs["cwd"]), **kwargs})
        if self.raises is not None:
            raise self.raises
        if self.returncode == 0:
            target = Path(argv[argv.index("--target") + 1])
            (target / "pytest").mkdir()
            (target / "pytest" / "__init__.py").write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(argv, self.returncode, "", self.stderr)


def _leftovers(target: Path) -> list[str]:
    """What an install left beside *target* or in the data directory, the manifest aside."""
    beside = [p.name for p in target.parent.iterdir() if p.name != target.name]
    return sorted(beside + [p.name for p in _data_dir().glob(".gate-pytest-*")])


def _data_dir() -> Path:
    return gate_pytest.manifest_path().parent


def test_the_install_runs_pip_isolated_wheels_only_and_replaces_the_folder(
    cache_home: Path, without_pytest: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = gate_pytest.folder()
    target.mkdir(parents=True)
    (target / "stale").write_text("old", encoding="utf-8")
    (target.parent / ".gate-pytest-abc-old").mkdir()
    (target.parent / ".gate-pytest-def").write_text("", encoding="utf-8")
    (_data_dir() / ".gate-pytest-ghi").mkdir()
    pip = _FakePip()
    monkeypatch.setattr(deps.subprocess, "run", pip)
    assert deps.install_gate_pytest() == ""
    (call,) = pip.calls
    argv = call["argv"]
    assert argv[argv.index("-m") - 1] == "-I" and argv[argv.index("-m") + 1] == "pip"
    assert {"--only-binary=:all:", "--no-compile", "--no-cache-dir"} <= set(argv)
    assert argv[-1] == "pytest>=9,<10"
    assert call["listed"] == [] and not Path(call["cwd"]).is_relative_to(target.parent)
    assert call["timeout"] == deps._PIP_TIMEOUT_S
    assert sorted(os.listdir(target)) == ["pytest"]
    assert _leftovers(target) == []
    assert gate_pytest.pythonpath() == str(target)


def test_pip_gets_no_setting_but_the_index_and_certificate_ones(
    cache_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in [n for n in os.environ if n.upper().startswith(("PIP_", "PYTHON"))]:
        monkeypatch.delenv(name)
    kept = {"PIP_INDEX_URL": "https://mirror.example/simple", "PIP_CERT": "/etc/mirror.pem"}
    dropped = {
        "PIP_TARGET": "/elsewhere",
        "PIP_FIND_LINKS": "/planted",
        "PIP_CONFIG_FILE": "/planted/pip.conf",
        "PYTHONPATH": "/planted",
        "GITHUB_TOKEN": "synthetic",
    }
    for name, value in {**kept, **dropped, "HTTPS_PROXY": "http://proxy.example"}.items():
        monkeypatch.setenv(name, value)
    pip = _FakePip()
    monkeypatch.setattr(deps.subprocess, "run", pip)
    assert deps.install_gate_pytest() == ""
    env = pip.calls[0]["env"]
    settings = {k: v for k, v in env.items() if k.upper().startswith(("PIP_", "PYTHON"))}
    assert settings == {**kept, "PIP_CONFIG_FILE": os.devnull}
    assert "GITHUB_TOKEN" not in env and env["HTTPS_PROXY"] == "http://proxy.example"


def test_pip_works_where_the_gate_child_cannot_reach(
    cache_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pip = _FakePip()
    monkeypatch.setattr(deps.subprocess, "run", pip)
    assert deps.install_gate_pytest() == ""
    (call,) = pip.calls
    into = call["argv"][call["argv"].index("--target") + 1]
    for path in (into, call["cwd"], *(call["env"][name] for name in ("TMPDIR", "TEMP", "TMP"))):
        assert Path(path).is_relative_to(_data_dir())


def test_a_copy_changed_during_the_install_is_never_accepted(
    cache_home: Path, without_pytest: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manifest is of what pip downloaded, not of what is in the cache folder."""

    def _changed(source: Any, copy: Any) -> None:
        copy.write(b"forged")

    monkeypatch.setattr(deps.subprocess, "run", _FakePip())
    monkeypatch.setattr(deps.shutil, "copyfileobj", _changed)
    assert deps.install_gate_pytest() == ""
    recorded = json.loads(gate_pytest.manifest_path().read_text(encoding="utf-8"))
    assert recorded == {"pytest/__init__.py": [0, hashlib.sha256(b"").hexdigest()]}
    assert gate_pytest.pythonpath() is None


def _link(at: Path, to: Path) -> None:
    """A link at *at*: a junction on Windows, where a symbolic link needs a privilege."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(to), str(at))
    else:
        at.symlink_to(to)


@pytest.mark.parametrize("planted", ["file", "folder", "swapped-folder", "staging"])
def test_an_entry_already_in_the_staging_folder_ends_the_install(
    planted: str, cache_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No link is followed at any level, and what it points at is left as it was.

    A link at a file's own name, at the package folder above it (there first, or in its place
    once it was made), and at the staging folder itself.
    """
    if planted == "file" and sys.platform == "win32":
        pytest.skip("a symbolic link to a file needs a privilege there")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "__init__.py").write_text("kept", encoding="utf-8")
    target = gate_pytest.folder()
    target.mkdir(parents=True)
    (target / "old").write_text("kept", encoding="utf-8")
    mkdir, done = os.mkdir, []

    def _mkdir(path: Any, *args: Any, **kwargs: Any) -> None:
        mkdir(path, *args, **kwargs)
        staging = next(target.parent.glob(".gate-pytest-*"), None)
        if staging is None or done:
            return
        if planted == "file" and Path(path).name == "pytest":
            _link(staging / "pytest" / "__init__.py", outside / "__init__.py")
        elif planted == "folder":
            _link(staging / "pytest", outside)
        elif planted == "swapped-folder" and Path(path).name == "pytest":
            (staging / "pytest").rmdir()
            _link(staging / "pytest", outside)
        elif planted == "staging":
            staging.rmdir()
            _link(staging, outside)
        else:
            return
        done.append(planted)

    monkeypatch.setattr(deps.subprocess, "run", _FakePip())
    monkeypatch.setattr(os, "mkdir", _mkdir)
    assert deps.install_gate_pytest().startswith("could not install pytest for the test gate: ")
    assert done == [planted]
    assert os.listdir(outside) == ["__init__.py"]
    assert (outside / "__init__.py").read_text(encoding="utf-8") == "kept"
    assert os.listdir(target) == ["old"]
    # The next install clears what is left and leaves the link's target alone too.
    assert deps.install_gate_pytest() == ""
    assert _leftovers(target) == [] and os.listdir(target) == ["pytest"]
    assert (outside / "__init__.py").read_text(encoding="utf-8") == "kept"


def test_a_copy_that_fails_removes_only_what_it_made(
    cache_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _full(source: Any, copy: Any) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(deps.subprocess, "run", _FakePip())
    monkeypatch.setattr(deps.shutil, "copyfileobj", _full)
    assert deps.install_gate_pytest() == (
        "could not install pytest for the test gate: no space left"
    )
    assert _leftovers(gate_pytest.folder()) == []


def test_a_failed_install_keeps_the_folder_and_says_why_redacted(
    cache_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = gate_pytest.folder()
    (target / "pytest").mkdir(parents=True)
    monkeypatch.setattr(deps, "redact", lambda text: f"<scanned {text}>")
    monkeypatch.setattr(deps.subprocess, "run", _FakePip(1, "x\nERROR: no matching wheel"))
    assert deps.install_gate_pytest() == (
        "could not install pytest for the test gate: pip failed: "
        "<scanned ERROR: no matching wheel>"
    )
    assert os.listdir(target) == ["pytest"]
    assert _leftovers(target) == []


def test_a_swap_that_fails_puts_the_old_folder_back(
    cache_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = gate_pytest.folder()
    target.mkdir(parents=True)
    (target / "old").write_text("kept", encoding="utf-8")
    monkeypatch.setattr(deps.subprocess, "run", _FakePip())
    rename = Path.rename

    def _rename(self: Path, to: Any) -> Any:
        if Path(to) == target and self.name.startswith(".gate-pytest-") and not self.name.endswith("-old"):
            raise PermissionError("held by a scanner")
        return rename(self, to)

    monkeypatch.setattr(Path, "rename", _rename)
    assert deps.install_gate_pytest() == (
        "could not install pytest for the test gate: held by a scanner"
    )
    assert os.listdir(target) == ["old"]
    assert _leftovers(target) == []


def test_a_pip_that_runs_too_long_is_reported_and_cleaned_up(
    cache_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    timeout = subprocess.TimeoutExpired(["pip"], deps._PIP_TIMEOUT_S)
    monkeypatch.setattr(deps.subprocess, "run", _FakePip(raises=timeout))
    assert deps.install_gate_pytest() == (
        "could not install pytest for the test gate: pip took over 300 s"
    )
    assert _leftovers(gate_pytest.folder()) == []


def test_a_cache_folder_that_cannot_be_made_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setattr(gate_pytest, "folder", lambda: blocker / "kirocrew" / "gate-pytest")
    monkeypatch.setattr(deps.subprocess, "run", lambda *a, **k: pytest.fail("pip ran"))
    assert deps.install_gate_pytest().startswith(
        f"could not make a folder for the test gate's pytest under {blocker / 'kirocrew'}: "
    )


def test_a_cache_folder_inside_the_data_home_is_refused(
    cache_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate_pytest._host, "seam", lambda name, **_: str(cache_home.parent))
    monkeypatch.setattr(gate_pytest, "folder", lambda: cache_home / "kirocrew-auto-improvement" / "gate-pytest")
    monkeypatch.setattr(deps.subprocess, "run", lambda *a, **k: pytest.fail("pip ran"))
    assert "is inside the Kiro Crew data folder" in deps.install_gate_pytest()
    assert not cache_home.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="a symbolic link needs a privilege there")
def test_a_cache_folder_reached_through_a_link_is_refused(
    cache_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "write-protected").mkdir()
    gate_pytest.folder().parent.parent.mkdir(parents=True)
    gate_pytest.folder().parent.symlink_to(tmp_path / "write-protected")
    monkeypatch.setattr(deps.subprocess, "run", lambda *a, **k: pytest.fail("pip ran"))
    assert "is reached through a link" in deps.install_gate_pytest()
    assert os.listdir(tmp_path / "write-protected") == []


def _problems(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    asked: list[str] = []

    def _problem() -> str:
        asked.append("probe")
        return answers[min(len(asked), len(answers)) - 1]

    monkeypatch.setattr(deps, "gate_pytest_problem", _problem)
    return asked


def test_a_missing_pytest_is_installed_once_and_probed_again(
    without_pytest: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _problems(monkeypatch, _MISSING, _MISSING, "")
    installs: list[str] = []
    monkeypatch.setattr(deps, "install_gate_pytest", lambda: installs.append("pip") or "")
    assert deps.ensure_gate_pytest() == ""
    assert (len(asked), installs) == (3, ["pip"])


def test_a_failed_install_keeps_the_probes_answer_and_adds_its_own(
    without_pytest: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _problems(monkeypatch, _MISSING)
    monkeypatch.setattr(deps, "install_gate_pytest", lambda: "pip failed: offline")
    assert deps.ensure_gate_pytest() == f"{_MISSING}; pip failed: offline"


def test_concurrent_preflights_install_once(
    without_pytest: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed = threading.Event()
    monkeypatch.setattr(deps, "gate_pytest_problem", lambda: "" if installed.is_set() else _MISSING)
    started = threading.Barrier(2)
    installs: list[str] = []

    def _install() -> str:
        installs.append("pip")
        time.sleep(0.3)
        installed.set()
        return ""

    monkeypatch.setattr(deps, "install_gate_pytest", _install)
    answers: list[str] = []

    def _start() -> None:
        started.wait(timeout=10)
        answers.append(deps.ensure_gate_pytest())

    threads = [threading.Thread(target=_start) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert answers == ["", ""] and installs == ["pip"]


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "SandboxUnavailableError: no backend",
        "could not run /bundled/python -m pytest: not found",
        "pytest did not start in the interpreter the test gate uses (/bundled/python): boom",
        "could not make or remove the probe's empty folder: denied",
    ],
)
def test_only_a_missing_pytest_is_installed(
    answer: str, without_pytest: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _problems(monkeypatch, answer)
    monkeypatch.setattr(deps, "install_gate_pytest", lambda: pytest.fail("pip ran"))
    assert deps.ensure_gate_pytest() == answer
    assert asked == ["probe"]


def test_no_install_when_this_interpreter_has_pytest_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _problems(monkeypatch, _MISSING)
    monkeypatch.setattr(gate_pytest, "interpreter_has_pytest", lambda: True)
    monkeypatch.setattr(deps, "install_gate_pytest", lambda: pytest.fail("pip ran"))
    assert deps.ensure_gate_pytest() == _MISSING


@pytest.mark.parametrize(
    "error",
    [
        "ImportError: bad plugin",
        "ModuleNotFoundError: No module named 'pytest_cov'",
        "ModuleNotFoundError: No module named 'pytest.plugins'",
        "ImportError: No module named pytest_cov",
        "ImportError: No module named pytest",
        "ModuleNotFoundError: No module named pytest",
    ],
)
def test_a_pytest_that_does_not_start_is_reported_with_its_error(
    error: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deps, "redact", lambda text: f"<scanned {text}>")

    def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", f"Traceback\n{error}")

    check = deps._probe_pytest(lambda: tempfile.TemporaryDirectory(dir=tmp_path), _run)
    assert check == deps._PytestCheck(
        f"pytest did not start in the interpreter the test gate uses ({sys.executable}): "
        f"<scanned {error}>",
        deps._BROKEN_PYTEST_FIX,
    )


def test_only_pythons_own_missing_module_line_reads_as_no_pytest(tmp_path: Path) -> None:
    def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", "/bundled/python: No module named pytest\n")

    check = deps._probe_pytest(lambda: tempfile.TemporaryDirectory(dir=tmp_path), _run)
    assert check.problem.startswith(deps._PYTEST_MISSING)
    assert check.fix == deps._INSTALL_PYTEST_FIX


def test_a_run_start_and_a_calibration_install_through_the_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(deps, "gate_pytest_problem", lambda: pytest.fail("not ensured"))
    monkeypatch.setattr(deps, "ensure_gate_pytest", lambda: "no wheel")
    with pytest.raises(RuntimeError, match="^refusing to start: no wheel$"):
        R._refuse_without_gate_pytest()


def test_the_deps_report_never_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    missing = deps._PytestCheck(_MISSING, deps._INSTALL_PYTEST_FIX)
    monkeypatch.setattr(deps, "_gate_pytest_check", lambda: missing)
    monkeypatch.setattr(deps, "_pytest_presence_check", lambda: missing)
    monkeypatch.setattr(deps, "install_gate_pytest", lambda: pytest.fail("pip ran"))
    monkeypatch.setattr(deps, "_gh_authenticated", lambda: (True, "authenticated"))
    for report in (deps.check_deps(), deps.check_deps_for_chat()):
        assert "pytest" in report["blocking"]


def test_the_pr_watcher_does_not_run_a_suite_the_gate_has_no_pytest_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Runner:
        def has_suite(self, *, src: Path) -> bool:
            return True

        def run_suite(self, *, src: Path) -> Any:
            pytest.fail("the suite ran with no pytest for it")

    monkeypatch.setattr(S, "IS_WINDOWS", False)
    monkeypatch.setattr(deps, "gate_pytest_problem", lambda: _MISSING)
    steps = S.WatcherSteps(str(tmp_path), git=lambda *a, **k: None, bug_runner=_Runner())
    assert steps.failing_tests() == ([], f"the suite was not run: {_MISSING}")


def test_both_probes_find_the_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate_pytest, "pythonpath", lambda: "/cache/gp")
    monkeypatch.setenv("PYTHONPATH", "inherited")
    seen: dict[str, dict[str, str]] = {}

    def _gate(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["gate"] = kwargs["env"]
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _chat(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["chat"] = kwargs["env"]
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(deps, "run_gate_child", _gate)
    monkeypatch.setattr(deps, "run_sandboxed", _chat)
    assert deps.gate_pytest_problem() == ""
    assert deps._pytest_presence_check().problem == ""
    for env in (seen["gate"], seen["chat"]):
        assert env["PYTHONPATH"] == os.pathsep.join(["inherited", "/cache/gp"])
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"


def _copy_pytest(into: Path) -> None:
    """This environment's pytest and its dependencies, as pip would lay them out."""
    import _pytest
    import iniconfig
    import packaging
    import pluggy
    import py
    import pygments

    into.mkdir(parents=True)
    shutil.copy2(py.__file__, into)
    for module in (pytest, _pytest, pluggy, iniconfig, packaging, pygments):
        source = Path(module.__file__).parent
        shutil.copytree(source, into / source.name, ignore=shutil.ignore_patterns("__pycache__"))


def test_a_real_interpreter_without_pytest_passes_the_probe_with_the_folder(
    python_without_pytest: str,
    cache_home: Path,
    without_pytest: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "executable", python_without_pytest)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("PYTHONHOME", raising=False)
    run = lambda argv, cwd: subprocess.run(  # noqa: E731
        argv,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        env=gate_pytest.with_gate_pytest(dict(os.environ), gate_pytest.pythonpath()),
    )
    probes = tmp_path / "probes"
    probes.mkdir()
    folder = lambda: tempfile.TemporaryDirectory(dir=probes)  # noqa: E731
    assert deps._probe_pytest(folder, run).problem.startswith(deps._PYTEST_MISSING)
    _copy_pytest(gate_pytest.folder())
    gate_pytest.record(gate_pytest.folder())
    assert deps._probe_pytest(folder, run).problem == ""
    assert gate_pytest.pythonpath() == str(gate_pytest.folder()), "the probe wrote bytecode"
    (gate_pytest.folder() / "sitecustomize.py").write_text("", encoding="utf-8")
    assert deps._probe_pytest(folder, run).problem.startswith(deps._PYTEST_MISSING)
