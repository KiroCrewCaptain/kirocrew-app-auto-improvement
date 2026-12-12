"""Opt-in project evidence check that both keep paths consult before committing a candidate.

``candidateAdmissionCommand`` in the app config names the checker as an argv list whose
first element is an absolute path. It runs in the same sandbox as the target repository's
tests, reads one JSON request on stdin, and admits the candidate only by printing a JSON
object whose ``request_sha256`` is the SHA-256 of the exact request bytes and whose
``status`` is ``"admitted"``. Anything else refuses the keep. Unset, nothing changes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from ..backend import _host
from . import ledger as L
from .driver_git import _git
from .push_policy import (
    make_write_protected_folders,
    normalize_branch,
    strip_credential_env,
    write_protected_targets_beside,
)

if TYPE_CHECKING:
    from .contracts import Proposal
    from .driver import Driver

#: No longer read here: the checker's group is killed by the SDK (``reap_group``). The
#: literal stays bound until the host-name allowlist takes its last literal off.
SIGKILL = _host.need("platform_compat", "SIGKILL")
OutputLimitExceeded = _host.need_sdk("OutputLimitExceeded")
run_sandboxed_async = _host.need_sdk("run_sandboxed_async")

MAX_RESPONSE_BYTES = 65536
TIMEOUT_S = 60

#: Put in front of the checker's argv, inside the sandbox: the checker's standard error
#: goes to the null device, as it did before the SDK ran it. The SDK reads both pipes
#: under one cap and takes no keyword for standard error alone, so without this a
#: checker that writes a lot there would be refused for it. ``exec`` keeps the checker's
#: process, and so its process group.
STDERR_TO_NULL = ("/bin/sh", "-c", 'exec "$@" 2>/dev/null', "sh")

#: The App Kit level that publishes ``reap_group`` on ``run_sandboxed_async``: the kill of
#: the checker's process group once the checker exits on its own, as an answer ends it.
#: A gateway below it ends nothing the checker left running after an answer, so the
#: checker does not run there and the keep it guards is refused.
REAP_GROUP_LEVEL = 82

#: Only POSIX gives the checker a process group that can be killed whole once the check
#: ends. On Windows a process the checker left running would outlive the check, so a
#: configured checker refuses the run there instead.
SUPPORTED = os.name == "posix"


def parse_command(value: object) -> tuple[str, ...] | None:
    """The configured checker argv, or ``None`` when unset.

    A malformed value, or any value where the checker is not supported, raises, so the run
    refuses to start: falling back to "no checker", as the budget keys fall back to a
    default, would keep candidates the operator asked to have checked.
    """
    if value is None:
        return None
    if not SUPPORTED:
        raise ValueError("candidateAdmissionCommand is not supported on Windows")
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(arg, str) for arg in value)
        or not Path(value[0]).is_absolute()
    ):
        raise ValueError("candidateAdmissionCommand must be an argv list with an absolute path")
    return tuple(value)


def _reaps_group() -> bool:
    """Whether the gateway's backend SDK kills the checker's group after a normal exit."""
    level = _host.sdk("SDK_LEVEL")
    return type(level) is int and level >= REAP_GROUP_LEVEL


def _ask(argv: tuple[str, ...], request: bytes) -> tuple[int, bytes]:
    """Run the checker in the gate's sandbox; return its exit code and bounded stdout.

    The checker leads its own process group, and whatever it answers that whole group is
    killed before this returns (``reap_group``), so nothing it started still runs when the
    clone is checked, unless it left the group. The sandbox is the one the target
    repository's tests get: ``strict``, the whole data home hidden but its four governance
    files, and the write-protected folders beside it hidden, each made first when missing.
    Its standard error goes nowhere (:data:`STDERR_TO_NULL`). Below
    :data:`REAP_GROUP_LEVEL` nothing is started.
    """
    if not _reaps_group():
        raise _host.HostCapabilityMissing(
            "the Kiro Crew gateway does not stop the checker's process group after it answers "
            f"(App Kit level {REAP_GROUP_LEVEL} or later), so the checker was not run"
        )
    data_home = _host.seam("data_home", level=26)
    folders = make_write_protected_folders(data_home)
    hidden = write_protected_targets_beside(data_home)
    if folders.unmet(hidden):
        # As the gate does: a folder the mask cannot hide is never left open beside it.
        raise ValueError("a write-protected folder cannot be hidden from the checker")
    done = asyncio.run(
        run_sandboxed_async(
            [*STDERR_TO_NULL, *argv],
            mode="strict",
            env=strip_credential_env(dict(os.environ)),
            input=request,
            timeout=TIMEOUT_S,
            cwd=str(Path(argv[0]).parent),
            # Both pipes are capped just past the largest answer, so a runaway checker
            # cannot fill memory; standard error is empty (STDERR_TO_NULL).
            max_output_bytes=MAX_RESPONSE_BYTES + 1,
            extra_hidden_dirs=hidden,
            hide_data_home=_host.bound() or True,
            reap_group=True,
        )
    )
    return done.returncode, done.stdout


def _clone_state(driver: Driver) -> tuple[str, str, str] | None:
    """HEAD, the branch tip and the worktree status, or ``None`` when git cannot read the tip
    or the status, which counts as neither clean nor unchanged. The keep checks the branch out
    and commits with ``git add -A``, so a commit or file the checker leaves would be published
    as part of the candidate. The tip is read apart from HEAD, which the pre-push reviewer's
    shell can park elsewhere."""
    branch = f"refs/heads/{normalize_branch(driver.branch)}"
    tip = _git(["rev-parse", "-q", "--verify", branch], driver.clone)
    status = _git(["status", "--porcelain", "-z", "--untracked-files=all"], driver.clone)
    if tip.returncode != 0 or status.returncode != 0:
        return None
    return driver.head_sha(), tip.stdout.strip(), status.stdout


def _verdict(argv: tuple[str, ...], request: bytes) -> str:
    """The checker's answer to ``request``: ``""`` admits, anything else names the refusal."""
    try:
        code, out = _ask(argv, request)
    except subprocess.TimeoutExpired:
        return "timed out"
    except OutputLimitExceeded:
        return "invalid response"
    except (
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
        _host.HostCapabilityMissing,
    ):
        return "could not run"
    if code != 0:
        return f"exit {code}"
    try:
        response = json.loads(out) if len(out) <= MAX_RESPONSE_BYTES else None
    except (ValueError, RecursionError):
        response = None
    if (
        not isinstance(response, dict)
        or response.get("request_sha256") != hashlib.sha256(request).hexdigest()
    ):
        return "invalid response"
    if response.get("status") != "admitted":
        return "rejected"
    return ""


def _refusal(driver: Driver, winner: Proposal, argv: tuple[str, ...]) -> str:
    """Why ``winner`` may not be kept, or ``""`` when the checker admitted it.

    The checker vouches for the winner's diff alone, so the clone must be clean before the
    check and unchanged after it, whatever it answered. A change is undone where git can
    (``_reset_provisional`` halts and quarantines when it cannot); a file left behind keeps
    the clone dirty, so every later keep refuses here. The checker can write the clone's git
    metadata, so no host git runs on it after the check until the isolation probe passes, and
    none at all once the clone is retired.
    """
    if getattr(driver, "_repository_retired", False):
        return "the clone was retired"
    before = _clone_state(driver)
    if before is None:
        return "git could not read the clone"
    head, tip, status = before
    if status:
        return "the clone has uncommitted changes"
    request = json.dumps(
        {
            "request_id": uuid.uuid4().hex,
            "base_sha": head,
            "branch": driver.branch,
            "candidate_id": winner.cand_id,
            "patch_sha256": hashlib.sha256(winner.diff.encode("utf-8")).hexdigest(),
            "profile_id": driver.profile.id,
            "track": winner.candidate.kind,
            "metric": driver.profile.ruler.primary_name,
            "direction": driver._metric_direction(),
        },
        sort_keys=True,
    ).encode("utf-8")
    why = _verdict(argv, request)
    if driver._retire_if_unsafe("candidate admission"):
        return "the clone's git metadata became unsafe during the check"
    if _clone_state(driver) != before:
        driver._reset_provisional(tip)
        return "the clone changed during the check"
    return why


def admit_candidate(driver: Driver, winner: Proposal) -> bool:
    """Whether ``winner`` may be kept. A refusal is recorded as ``failed_verify``."""
    argv = driver.candidate_admission
    if argv is None:
        return True
    why = _refusal(driver, winner, argv)
    if not why:
        return True
    note = f"candidate admission refused: {why}"
    driver.stats.not_kept += 1
    driver._record(winner, L.STATUS_FAILED_VERIFY, note)
    driver.log.warning("%s (%s)", note, winner.cand_id)
    return False
