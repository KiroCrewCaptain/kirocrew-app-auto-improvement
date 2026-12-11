"""A copy of ``kiro_crew.platform_compat.env_key_allowed`` at Kiro Crew 1986455cecc7.

Kiro Crew is Apache-2.0, as this app is. The statements below are the host's,
unchanged, with ``IS_WINDOWS`` defined the way the host defines it; the docstrings
and comments are this app's own. ``tests/test_vendored_host_helpers.py`` holds the
copy equal to the installed Kiro Crew; when that test fails, re-copy from the
installed Kiro Crew and update the provenance sha above.
"""

from __future__ import annotations

import functools
import sys

IS_WINDOWS: bool = sys.platform == "win32"


@functools.lru_cache(maxsize=None)
def _folded_env_allowlist(allowed: frozenset[str] | tuple[str, ...]) -> frozenset[str]:
    """*allowed* upper-cased, cached per allowlist."""
    return frozenset(name.upper() for name in allowed)


def env_key_allowed(key: str, allowed: frozenset[str] | tuple[str, ...]) -> bool:
    """Whether the environment variable *key* is in *allowed*.

    Windows reads variable names without regard to case, and ``os.environ`` there
    upper-cases every key, so ``SystemRoot`` arrives as ``SYSTEMROOT``. On Windows the
    match folds case on both sides; everywhere else it is exact, because ``PATH`` and
    ``Path`` are two different variables there. *allowed* must be hashable (a
    frozenset or a tuple), because the folded view is cached per allowlist.
    """
    if IS_WINDOWS:
        return key.upper() in _folded_env_allowlist(allowed)
    return key in allowed
