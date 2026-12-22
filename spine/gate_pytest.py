"""Where the test gate finds pytest when the gateway's own interpreter has none.

A packaged Kiro Crew runs this app in a bundled interpreter that ships without pytest.
The run start and calibration preflight (``backend/deps.py`` ``ensure_gate_pytest``)
then installs pytest into :func:`folder`, a per user cache folder outside the data home,
because the gate child hides the whole data home but its working directory. Every gate
step puts :func:`pythonpath` on ``PYTHONPATH`` (``profiles/github_repo/profile.py``
``_measure_env``), so the interpreter and each step's argv stay the same.

The gate child can write that folder, so the install records a hash of every file in a
manifest in the data home, which the child cannot write, and :func:`pythonpath` hands out
the folder only while it still matches. Children that use it never write bytecode there.
"""

from __future__ import annotations

from ..backend import _host

import hashlib
import importlib.util
import os
import sys
from pathlib import Path

IS_WINDOWS = _host.need_sdk("IS_WINDOWS")

_PLATFORM = sys.platform
_FOLDER_NAME = Path("kirocrew-auto-improvement") / "gate-pytest"
_MANIFEST_NAME = "gate-pytest-manifest.json"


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


def folder() -> Path:
    """The folder the preflight installs the gate's pytest into."""
    if IS_WINDOWS:
        base = _cache_root(os.environ.get("LOCALAPPDATA")) or Path.home() / "AppData" / "Local"
    elif _PLATFORM == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = _cache_root(os.environ.get("XDG_CACHE_HOME")) or Path.home() / ".cache"
    return base / _FOLDER_NAME


def manifest_path() -> Path:
    from ..backend import store

    return store.data_dir() / _MANIFEST_NAME


def is_link(path: Path) -> bool:
    """Whether *path* is a symbolic link or a Windows junction."""
    return path.is_symlink() or os.path.isjunction(path)


def digest(root: Path) -> dict[str, str] | None:
    """The sha256 of every file under *root* by relative path, or ``None`` when a link is there."""
    if is_link(root) or is_link(root.parent):
        return None
    files: dict[str, str] = {}
    for current, dirs, names in os.walk(root):
        here = Path(current)
        for name in [*dirs, *names]:
            if is_link(here / name):
                return None
        for name in names:
            path = here / name
            files[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return files


def record(root: Path) -> None:
    """Record *root*'s :func:`digest` as the manifest :func:`pythonpath` checks."""
    from ..backend import store

    store.write_json_atomic(manifest_path(), digest(root))


def interpreter_has_pytest() -> bool:
    """Whether this interpreter can import pytest without :func:`folder`."""
    return importlib.util.find_spec("pytest") is not None


def pythonpath() -> str | None:
    """:func:`folder` when it holds the pytest the preflight installed, unchanged, else ``None``."""
    target = folder()
    if interpreter_has_pytest() or not (target / "pytest").is_dir():
        return None
    from ..backend import store

    expected = store.read_json(manifest_path(), None)
    try:
        if not expected or digest(target) != expected:
            return None
    except OSError:
        return None
    return str(target)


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
