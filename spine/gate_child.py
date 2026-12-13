"""The gate's test child: one spawn, shared by every gate step and the gate's pytest probe.

The gate runs code an agent wrote (the target repository's tests, its conftest, the
reproducing test), so the child runs in the backend SDK's sandbox with the gate's masks.
Where gate steps start (a run start, a calibration, ``GET /deps``), the dependency report
asks the same spawn whether the gate's interpreter can run pytest (``backend/deps.py``
``gate_pytest_problem``), so its answer is the one a gate step would get. The stdio MCP
server's report starts no gate step and never comes here (``deps.check_deps_for_chat``).
The candidate admission checker's spawn takes the same masks (:func:`gate_mask`).
"""

from __future__ import annotations

from ..backend import _host

import os
import subprocess
from pathlib import Path
from typing import Any

from .push_policy import (
    WriteProtectedFolderRefused,
    make_write_protected_folders,
    strip_credential_env,
    write_protected_targets_beside,
)

IS_WINDOWS = _host.need_sdk("IS_WINDOWS")
run_sandboxed = _host.need_sdk("run_sandboxed")
SandboxUnavailableError = _host.need_sdk("SandboxUnavailableError")


def gate_mask() -> dict[str, Any]:
    """The gate's masks, as the keywords each of its spawns passes to the backend SDK.

    The gate's test child (:func:`run_gate_child`) and the candidate admission checker
    (``spine/candidate_admission.py`` ``_ask_sdk``) both spread this into their sandbox
    call, so the two hide the same folders: the whole data home but the child's working
    directory, the write-protected folders beside it, and kiro-cli's own folders whole.
    Each write-protected folder missing beside the data home is made first
    (``push_policy.make_write_protected_folders``), empty and owner-only.

    Raises ``WriteProtectedFolderRefused`` when one of them is still not a folder the mask
    hides, before anything is spawned.
    """
    # The whole data home is hidden (`hide_data_home`, App Kit level 71). `mode="strict"`
    # hides credential paths so agent-authored code cannot READ secrets, but it does not make
    # the rest of the filesystem read-only. Measured on this host, a strict-mode child
    # appended to `~/.kiro/crew/config.json` and returned 0. The clones and worktrees live in
    # this app's data directory, so the mask keeps exactly one folder open, read and write:
    # the working directory, which the SDK resolves once and pins. Its ancestors and siblings
    # stay hidden (the rest of the data directory, and for a worktree the clone's `.git` it
    # points at), and the four governance ceilings stay readable, never writable.
    # The write-protected folders outside the data home stay masked too (`~/.kiro/agents`,
    # `~/.kiro/mates` and the rest of `~/.kiro`): `write_protected_targets_beside` names
    # them without a folder that holds a ceiling, which the SDK refuses to hide.
    # `hide_kiro_home` (App Kit level 94) hides kiro-cli's own folders whole as well:
    # `~/.kiro` and a relocated `KIRO_HOME`, with the files directly in them and any folder
    # the child makes there, which the folders named above leave visible. A layout that
    # keyword refuses (a `KIRO_HOME` that is or holds the home folder, or `~/.kiro/crew`
    # linked to the data home) refuses the spawn like any mask that cannot apply; it is
    # never retried with the smaller mask.
    data_home = _host.seam("data_home", level=26)
    # A write-protected folder missing beside the data home is made first, empty and
    # owner-only, so the mask hides it and the child cannot make it with a hook inside.
    # One that is still not a folder the mask hides (it could not be made, or a file or a
    # broken link sits at its name) refuses the spawn, with no unmasked fallback.
    folders = make_write_protected_folders(data_home)
    hidden = write_protected_targets_beside(data_home)
    unmet = folders.unmet(hidden)
    if unmet:
        raise WriteProtectedFolderRefused(unmet)
    return {
        "extra_hidden_dirs": hidden,
        "hide_data_home": _host.bound() or True,
        "hide_kiro_home": True,
    }


def run_gate_child(
    argv: list[str], *, cwd: Path, timeout: float, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run *argv* as the gate's test child; a non-zero return code is data, never raised.

    Every gate step runs the target repository's pytest here (``profiles/github_repo/profile.py``
    ``_run``), and so does the dependency report's pytest probe (``backend/deps.py``
    ``gate_pytest_problem``), so the probe meets the sandbox, the masks and the environment a
    gate step meets. *env* is layered over this process's environment, credential-shaped names
    are dropped (``push_policy.strip_credential_env``), and the backend SDK's ``run_sandboxed``
    scrubs the rest at the gateway's chokepoint. The child runs in ``strict`` mode in *cwd*, with
    the whole data home hidden but *cwd*, the write-protected folders beside it hidden, and
    kiro-cli's own folders hidden whole. Each write-protected folder missing beside the data
    home is made first (``push_policy.make_write_protected_folders``), empty and owner-only.

    Raises ``WriteProtectedFolderRefused`` when one of them is still not a folder the mask
    hides, and what ``run_sandboxed`` raises when the mask cannot apply
    (``SandboxUnavailableError``) or *cwd* is refused (``ValueError``). Only on Windows, where
    no mask reaches any child, does a mask that cannot apply run the child unmasked instead.
    """
    root = str(Path(cwd).resolve())
    # STRICT, not the default "standard": "standard" deliberately leaves ~/.aws visible so
    # a test suite can use the AWS CLI. But the code running here is agent-authored: a
    # candidate's own conftest/reproducing test, which is precisely who must not see the
    # operator's credentials. Measured on the author's host: under "standard" the child saw
    # all 7 ~/.aws entries; under "strict", 0. The agent SPAWN was already switched to
    # strict; this is the gate, the other place untrusted code executes. The masks on top
    # of it are the gate's own (`gate_mask`).
    #
    # Belt and braces: strip credential-shaped names after layering, so neither the
    # caller's dict nor a name the shared scrub list misses can hand a token to
    # agent-authored test code. See `push_policy.CREDENTIAL_ENV_MARKERS`.
    base_env = strip_credential_env({**os.environ, **(env or {})})

    def _spawn(**mask: Any) -> subprocess.CompletedProcess[str]:
        # Kernel RLIMIT ceiling (NPROC/NOFILE/CPU/AS) on top of the sandbox: a runaway
        # conftest or a fork bomb in the agent's own test cannot exhaust the host running
        # the gateway.
        return run_sandboxed(
            list(argv),
            mode="strict",
            env=base_env,
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            **mask,
        )

    mask = gate_mask()
    try:
        return _spawn(**mask)
    except SandboxUnavailableError:
        # Windows has no sandbox backend, so no mask reaches a child there, and every child
        # ran unmasked before this mask existed; it still does there, and only there. On
        # every other host a mask that cannot apply refuses the step.
        if not IS_WINDOWS:
            raise
        return _spawn()
