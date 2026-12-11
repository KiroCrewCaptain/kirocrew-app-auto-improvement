"""A copy of three Kiro Crew sandbox launcher names at Kiro Crew 1986455cecc7.

Kiro Crew is Apache-2.0, as this app is. ``backend/clone_setup.py`` reads them to
tell a sandbox launcher failure from git's own exit: the prefixes that start the
launcher's exit lines (``kiro_crew.sandbox.LAUNCHER_EXIT_PREFIXES``) and the name
the launcher script is written under (``kiro_crew.sandbox._SANDBOX_ARTIFACT_PREFIX``
and ``kiro_crew.sandbox._LAUNCHER_SCRIPT_SUFFIX``). The statements below are the
host's, unchanged. ``tests/test_vendored_host_helpers.py`` holds them equal to the
installed Kiro Crew; when that test fails, re-copy from the installed Kiro Crew and
update the provenance sha above.
"""

from __future__ import annotations

LAUNCHER_EXIT_PREFIXES = (
    "sandbox: BLOCKED",
    "sandbox: FATAL",
    "sandbox: unshare(",
    "sandbox_launcher:",
)
_SANDBOX_ARTIFACT_PREFIX = "kirocrew_sandbox_"
_LAUNCHER_SCRIPT_SUFFIX = ".py"
