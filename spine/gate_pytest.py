"""Where the test gate finds pytest when the gateway's own interpreter has none.

A packaged Kiro Crew runs this app in a bundled interpreter that ships without pytest.
The run start and calibration preflight (``backend/deps.py`` ``ensure_gate_pytest``)
then installs pytest into :func:`folder`, a per user cache folder outside the data home,
because the gate child hides the whole data home but its working directory. Every gate
step puts :func:`pythonpath` on ``PYTHONPATH`` (``profiles/github_repo/profile.py``
``_measure_env``), so the interpreter and each step's argv stay the same.

The gate child can write that folder, so the install records the size and hash of every file
in a manifest in the data home, which the child cannot write, and :func:`pythonpath` hands
out the folder only while it still matches. A gate step whose preflight passed with the
folder is refused once it no longer does (:func:`step_pythonpath`). Children that use it
never write bytecode there.
"""

from __future__ import annotations

from ..backend import _host

import hashlib
import importlib.util
import os
import re
import stat
import sys
from pathlib import Path, PurePosixPath

IS_WINDOWS = _host.need_sdk("IS_WINDOWS")

_PLATFORM = sys.platform
_FOLDER_NAME = Path("kirocrew-auto-improvement") / "gate-pytest"
_MANIFEST_NAME = "gate-pytest-manifest.json"
_CHUNK = 1024 * 1024

#: The interpreter's own ``-m pytest`` diagnostic, never an exception's message.
_PYTHON_SAYS_NO_PYTEST = re.compile(r"(?!\w+(Error|Exception): )(.*: )?No module named pytest$")

#: Whether the last probe that found a working pytest found it with :func:`folder`.
_probe_used_folder = False


class GatePytestGoneError(RuntimeError):
    """A gate step has no pytest to run, so its outcome says nothing about any test.

    Not an ``OSError``: the gate steps read one as a failed or errored test.
    """


def inside_data_home(path: Path) -> bool:
    """Whether *path* is the data home, which the gate child hides, or inside it."""
    data_home = _host.seam("data_home", level=26)
    if data_home is None:
        return False
    resolved, hidden = path.resolve(), Path(data_home).resolve()
    return resolved == hidden or resolved.is_relative_to(hidden)


def _cache_root(value: str | None) -> Path | None:
    """*value* as a cache root: absolute, and not inside the data home."""
    if not value or not os.path.isabs(value) or inside_data_home(Path(value)):
        return None
    return Path(value)


def folder() -> Path | None:
    """The folder the preflight installs the gate's pytest into, or ``None`` with no home folder."""
    try:
        if IS_WINDOWS:
            base = _cache_root(os.environ.get("LOCALAPPDATA")) or Path.home() / "AppData" / "Local"
        elif _PLATFORM == "darwin":
            base = Path.home() / "Library" / "Caches"
        else:
            base = _cache_root(os.environ.get("XDG_CACHE_HOME")) or Path.home() / ".cache"
    except RuntimeError:  # ``Path.home()`` found none
        return None
    return base / _FOLDER_NAME


def manifest_path() -> Path:
    from ..backend import store

    return store.data_dir() / _MANIFEST_NAME


def is_link(path: Path) -> bool:
    """Whether *path* is a symbolic link or a Windows junction."""
    return path.is_symlink() or os.path.isjunction(path)


def _sizes(root: Path, known: dict[str, int] | None) -> dict[str, int] | None:
    """The size of every file under *root* by relative path, opening none of them.

    ``None`` when something there is not a regular file or a plain folder, or, given *known*,
    at the first entry that is not one of its files at its size or a folder of one.
    """
    folders = {str(parent) for name in known or () for parent in PurePosixPath(name).parents}
    sizes: dict[str, int] = {}
    pending = [""]
    while pending:
        prefix = pending.pop()
        with os.scandir(root / prefix) as entries:
            for entry in entries:
                name = prefix + entry.name
                info = os.lstat(entry.path)
                if is_link(Path(entry.path)):
                    return None
                if stat.S_ISDIR(info.st_mode) and (known is None or name in folders):
                    pending.append(f"{name}/")
                elif stat.S_ISREG(info.st_mode) and (
                    known is None or known.get(name) == info.st_size
                ):
                    sizes[name] = info.st_size
                else:
                    return None
    return sizes


def _sha256(path: Path, size: int) -> str | None:
    """The sha256 of the regular file *path*, or ``None`` when it is not one of *size* bytes.

    Opened without waiting and without following a link, so a pipe or a link put there after
    the listing neither blocks this thread nor is read.
    """
    flags = os.O_RDONLY
    for name in ("O_NONBLOCK", "O_NOFOLLOW", "O_BINARY"):
        flags |= getattr(os, name, 0)
    handle = os.open(path, flags)
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return None
        digested, left = hashlib.sha256(), size
        while left:
            chunk = os.read(handle, min(left, _CHUNK))
            if not chunk:
                return None
            digested.update(chunk)
            left -= len(chunk)
        return digested.hexdigest()
    finally:
        os.close(handle)


def digest(root: Path, expected: dict[str, list] | None = None) -> dict[str, list] | None:
    """``[size, sha256]`` of every file under *root* by relative path.

    ``None`` when a link or anything but a regular file is there. Given *expected*, an earlier
    digest, also ``None`` when the file list or a size differs, before any file is opened.
    """
    if is_link(root) or is_link(root.parent):
        return None
    known = None if expected is None else {name: size for name, (size, _) in expected.items()}
    sizes = _sizes(root, known)
    if sizes is None or (known is not None and sizes != known):
        return None
    files: dict[str, list] = {}
    for name, size in sizes.items():
        sha = _sha256(root / name, size)
        if sha is None:
            return None
        files[name] = [size, sha]
    return files


def record(root: Path) -> dict[str, list]:
    """Record *root*'s :func:`digest` as the manifest :func:`pythonpath` checks, and return it."""
    from ..backend import store

    files = digest(root)
    if files is None:
        raise OSError(f"{root} holds something other than regular files and folders")
    store.write_json_atomic(manifest_path(), files)
    return files


def interpreter_has_pytest() -> bool:
    """Whether this interpreter can import pytest without :func:`folder`."""
    return importlib.util.find_spec("pytest") is not None


def pythonpath() -> str | None:
    """:func:`folder` when it holds the pytest the preflight installed, unchanged, else ``None``."""
    if interpreter_has_pytest():
        return None
    target = folder()
    if target is None or not (target / "pytest").is_dir():
        return None
    from ..backend import store

    expected = store.read_json(manifest_path(), {})
    try:
        if not expected or digest(target, expected) != expected:
            return None
    except (OSError, TypeError, ValueError):  # unreadable, or a damaged manifest entry
        return None
    return str(target)


def probe_passed(used: str | None) -> None:
    """Note that the gate's probe found a working pytest, with *used* on its path."""
    global _probe_used_folder
    _probe_used_folder = used is not None


def step_pythonpath() -> str | None:
    """:func:`pythonpath` for a gate step.

    Raises :class:`GatePytestGoneError` when the last probe that passed needed the folder and
    it no longer matches its manifest: without it the step would run with no pytest, and its
    exit code would read as a failed test.
    """
    path = pythonpath()
    if path is None and _probe_used_folder and not interpreter_has_pytest():
        raise GatePytestGoneError(
            "the pytest installed for the test gate was changed or removed since the run "
            "started; start again to install it again"
        )
    return path


def says_no_pytest(stderr: str | None) -> bool:
    """Whether the interpreter itself said that ``-m pytest`` found no pytest."""
    lines = (stderr or "").splitlines()
    return any(_PYTHON_SAYS_NO_PYTEST.match(line.rstrip()) for line in lines)


def with_gate_pytest(env: dict[str, str], extra: str | None) -> dict[str, str]:
    """*env* with *extra* appended to ``PYTHONPATH`` and bytecode off, or *env* when unset."""
    if not extra:
        return env
    existing = env.get("PYTHONPATH", "")
    return {
        **env,
        "PYTHONPATH": os.pathsep.join([existing, extra]) if existing else extra,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
