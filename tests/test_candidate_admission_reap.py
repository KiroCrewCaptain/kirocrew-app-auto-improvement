"""The admission checker's process group is stopped for real when the check returns.

``tests/test_candidate_admission.py`` runs the checker unwrapped, with the SDK's run stood
in for. These run it through the backend SDK itself, in the gateway's sandbox, and look
for what it left: a process it started in its own group must be gone when the check
returns, after an answer and at the time limit alike, and what the checker writes to
standard error must not change its answer. They need a gateway at App Kit level 94, where
the SDK runs the checker, and a sandbox backend, and read ``/proc``, so they run on Linux
alone.
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path

import pytest

from auto_improvement.backend import _host
from auto_improvement.spine import candidate_admission as A

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")

#: A checker that starts a member in its own group, then answers (``answer``), answers
#: after 200 KB on standard error (``loud``) or waits past the time limit (``hang``). The
#: member sleeps with the marker in its argv.
_CHECKER = """\
import hashlib, json, os, sys, time
raw = sys.stdin.buffer.read()
marker, mode = sys.argv[1], sys.argv[2]
if os.fork() == 0:
    os.execv(sys.executable, [sys.executable, "-c", "import time; time.sleep(120)", marker])
if mode == "hang":
    time.sleep(120)
if mode == "loud":
    sys.stderr.write("e" * 200000)
    sys.stderr.flush()
print(json.dumps({"request_sha256": hashlib.sha256(raw).hexdigest(), "status": "admitted"}))
"""


def _running(marker: str) -> list[int]:
    """Live processes whose argv holds *marker* (a zombie's argv reads empty)."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if marker.encode() in argv:
            found.append(int(entry.name))
    return found


def _gone(marker: str, within: float = 5.0) -> bool:
    end = time.monotonic() + within
    while _running(marker):
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)
    return True


@pytest.fixture
def checker(tmp_path: Path):
    if _host.sdk_seam_level() < _host.HIDE_KIRO_HOME_LEVEL:
        pytest.skip("the pinned Kiro Crew's SDK does not run the checker (App Kit level 94)")
    from kiro_crew import sandbox

    if sandbox.detect_backend() != "namespace":
        pytest.skip("no sandbox backend on this host")
    script = tmp_path / "checker.py"
    script.write_text(_CHECKER, encoding="utf-8")

    def argv(mode: str) -> tuple[tuple[str, ...], str]:
        # A member that outlives a failed check ends on its own when its sleep does.
        marker = f"admission-member-{uuid.uuid4().hex}"
        return (sys.executable, "-I", str(script), marker, mode), marker

    return argv


def test_a_member_left_in_the_group_after_an_answer_is_gone_when_the_check_returns(checker):
    argv, marker = checker("answer")
    request = json.dumps({"request_id": uuid.uuid4().hex}).encode()
    assert A._verdict(argv, request) == ""
    assert _gone(marker), "a process the checker left in its group outlived the check"


def test_a_checker_loud_on_standard_error_is_still_admitted(checker):
    argv, marker = checker("loud")
    request = json.dumps({"request_id": uuid.uuid4().hex}).encode()
    assert A._verdict(argv, request) == ""
    assert _gone(marker), "a process the checker left in its group outlived the check"


def test_the_group_is_gone_when_the_check_times_out(checker, monkeypatch):
    monkeypatch.setattr(A, "TIMEOUT_S", 3)
    argv, marker = checker("hang")
    assert A._verdict(argv, b"{}") == "timed out"
    assert _gone(marker), "a process the checker left in its group outlived the time limit"
