"""The clone quarantine markers live in the app's sealed record (``ctx.sealed_record``).

A clone whose provisional rollback failed carries a commit that was refused and never
scanned, so it must never be reused, and the refusal must outlive the process. The marker
that says so is one entry of this app's sealed record: a JSON object in the data home's
``host-exec-grants/`` folder, which every sandbox mounts read-only and only the gateway
writes, with a Security Event Log row on every write. What is pinned:

* only the in-process context reads or writes a marker, and without it every clone is
  refused;
* a marker write that fails, or would take the record past its 64 KiB cap, fails closed:
  the clone is set aside off its canonical name and never reused;
* a record that cannot be read (``SealedRecordUnreadable``) refuses every clone, never
  reads as "no markers";
* the clones an earlier version made are set aside once, before any reuse decision:
  clone setup, run start and calibration;
* every reuse decision refuses a marked clone: clone setup, run start and calibration.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from kiro_crew import sandbox_leaves
from kiro_crew.apps import audit_sdk, host_exec_grants, sealed_record_sdk
from kiro_crew.config.paths import config_dir
from kiro_crew.platform_compat import rmtree_force
from auto_improvement.backend import _host, clone_setup, deps, runner, store
from test_clone_setup_idempotent import _seeded_bare, _setup, _spec
from test_clone_setup_idempotent import _seeded_template_factory  # noqa: F401

MARKERS = clone_setup._QUARANTINED_KEY
RETIRED = clone_setup._LEGACY_RETIRED_KEY


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every Security Event Log row a record write leaves, captured instead of written."""
    written: list[dict[str, Any]] = []

    class _Sel:
        def log_api_access(self, **row: Any) -> None:
            written.append(dict(row))

    monkeypatch.setattr(audit_sdk, "sel", lambda: _Sel())
    return written


@pytest.fixture
def no_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    from auto_improvement.spine import driver as D

    monkeypatch.setattr(D.Driver, "_progress", lambda _self, **_k: None)


def _key(clone: Path) -> str:
    return hashlib.sha256(str(clone.absolute()).encode("utf-8", "surrogateescape")).hexdigest()


def _quarantine_after_a_failed_rollback(clone: Path) -> Any:
    """What the driver does when a rollback fails, on a real Driver without ``__init__``."""
    from auto_improvement.spine import driver as D

    d = object.__new__(D.Driver)
    d.clone = clone
    d.log = logging.getLogger("t")
    d._repository_retired = False
    D.Driver._quarantine_unrolled_clone(d, "abc0123456")
    return d


def _a_clone(tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    return clone


class _WriteFails:
    """A sealed record whose write fails, as a folder or audit log that cannot take it."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def read(self) -> Any:
        return self._inner.read()

    def write(self, _record: Any) -> None:
        raise OSError("the record could not be written")


# ── where a marker lives ────────────────────────────────────────────────────


def test_a_marker_is_one_entry_of_the_apps_sealed_record(
    tmp_path: Path, bound_ctx: Any, rows: list[dict[str, Any]]
) -> None:
    """Keyed by a hash of the clone's path, beside no clone, written by the gateway alone.

    The folder is a direct data-home child every sandbox seals read-only, so no agent can
    plant, rewrite or delete a marker, nor rename the folder out from under the seal.
    """
    bare = _seeded_bare(tmp_path)
    root = tmp_path / "root"
    result, err = _setup(bare, root)
    assert result and not err, err
    clone = Path(result["clone"])
    rows.clear()

    assert clone_setup._mark_clone_quarantined(clone, "rollback to abc0123456 failed") is True

    assert bound_ctx.sealed_record.read()[MARKERS] == {_key(clone): "rollback to abc0123456 failed"}
    record = Path(config_dir()) / host_exec_grants.GRANTS_LEAF / f"{store.APP_NAME}.record.json"
    on_disk = json.loads(record.read_text(encoding="utf-8"))
    assert on_disk[MARKERS] == {_key(clone): "rollback to abc0123456 failed"}
    assert sorted(on_disk) == sorted([MARKERS, RETIRED]), "the record holds more than markers"
    assert not record.is_relative_to(root), "the marker is inside the agent's scratch root"
    assert host_exec_grants.GRANTS_LEAF in sandbox_leaves._CREW_READONLY_LEAVES
    assert host_exec_grants.GRANTS_LEAF not in sandbox_leaves._CREW_HIDDEN_LEAVES
    assert [(r["caller"], r["operation"], r["outcome"], r["source"]) for r in rows] == [
        ("app:auto-improvement", "auto-improvement.sealed_record.write", "allowed", "app")
    ]


def test_a_marked_clone_is_refused_until_it_is_gone(
    tmp_path: Path, bound_ctx: Any, rows: list[dict[str, Any]]
) -> None:
    """Reuse attests git metadata and remotes, never the branch tip, so only the marker
    stops a clone carrying a refused commit. It clears with the tree it names."""
    bare = _seeded_bare(tmp_path)
    root = tmp_path / "root"
    result, _ = _setup(bare, root)
    clone = Path(result["clone"])
    assert clone_setup._mark_clone_quarantined(clone, "retirement failed") is True

    again, err = _setup(bare, root)
    assert again == {}
    assert "quarantined" in err

    rmtree_force(clone)
    assert clone_setup._clone_is_quarantined(clone) is False
    assert bound_ctx.sealed_record.read()[MARKERS] == {}, "the stale marker was not dropped"
    fresh, err = _setup(bare, root)
    assert fresh and not err, err


def test_a_second_marker_keeps_the_first_reason(
    tmp_path: Path, bound_ctx: Any, rows: list[dict[str, Any]]
) -> None:
    clone = _a_clone(tmp_path)
    assert clone_setup._mark_clone_quarantined(clone, "first failure") is True
    assert clone_setup._mark_clone_quarantined(clone, "second failure") is True

    assert list(bound_ctx.sealed_record.read()[MARKERS].values()) == ["first failure"]
    assert len(rows) == 1, "the second mark rewrote the record"
    assert clone_setup._clone_is_quarantined(clone) is True


def test_a_clone_is_certified_for_reuse_only_after_a_record_write(
    tmp_path: Path, rows: list[dict[str, Any]]
) -> None:
    """A record that reads but cannot be written would let marking fail while this check
    certifies the clone; writing it back first closes that."""
    clone = _a_clone(tmp_path)
    assert clone_setup._clone_is_quarantined(clone) is False
    assert [r["outcome"] for r in rows] == ["allowed"]


# ── only the in-process context ─────────────────────────────────────────────


@pytest.mark.parametrize("gateway", ["below the seam's level", "no context"])
def test_without_the_in_process_context_no_marker_is_read_or_written(
    tmp_path: Path,
    gateway: str,
    bound_ctx: Any,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    _earlier_clones_already_retired: Path,
) -> None:
    """The writer is the in-process context's alone. A process with none (the stdio MCP
    server) or a gateway without the seam refuses every clone and writes nothing."""
    if gateway == "no context":
        _host.unbind()
    else:
        monkeypatch.setattr(bound_ctx, "sdk_level", clone_setup._SEALED_RECORD_LEVEL - 1)
    before = _earlier_clones_already_retired.read_bytes()
    clone = _a_clone(tmp_path)

    assert clone_setup._mark_clone_quarantined(clone, "rollback failed") is False
    assert clone_setup._clone_is_quarantined(clone) is True
    assert clone_setup._clone_is_quarantined(tmp_path / "never-made") is True
    assert clone_setup.retire_legacy_clones(tmp_path) != ""
    assert clone.is_dir()
    assert rows == []
    assert _earlier_clones_already_retired.read_bytes() == before


# ── fail closed ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body", ["not json", "[]", '{"quarantined": []}', '{"quarantined": {"k": 1}}']
)
def test_a_record_that_cannot_be_read_refuses_every_clone(
    tmp_path: Path,
    body: str,
    bound_ctx: Any,
    rows: list[dict[str, Any]],
    _earlier_clones_already_retired: Path,
) -> None:
    """``SealedRecordUnreadable`` is "cannot trust it", never "no markers": a first start
    and a broken record must not look alike. Nothing is overwritten or set aside."""
    _earlier_clones_already_retired.write_text(body, encoding="utf-8")
    if body in ("not json", "[]"):
        with pytest.raises(clone_setup.SealedRecordUnreadable):
            bound_ctx.sealed_record.read()
    clone = _a_clone(tmp_path)

    assert clone_setup._clone_is_quarantined(clone) is True
    assert clone_setup._clone_is_quarantined(tmp_path / "never-made") is True
    assert clone_setup._mark_clone_quarantined(clone, "rollback failed") is False
    assert clone_setup.retire_legacy_clones(tmp_path) != ""
    assert clone.is_dir(), "an unreadable record set a clone aside"
    assert rows == [], "an unreadable record was overwritten"
    assert _earlier_clones_already_retired.read_text(encoding="utf-8") == body


def test_a_failed_marker_write_fails_closed(
    tmp_path: Path, bound_ctx: Any, monkeypatch: pytest.MonkeyPatch, no_progress: None
) -> None:
    """The marker could not be written, so the clone is set aside off its canonical name,
    and a record that cannot be written certifies no clone for reuse either."""
    monkeypatch.setattr(bound_ctx, "sealed_record", _WriteFails(bound_ctx.sealed_record))
    clone = _a_clone(tmp_path)

    assert clone_setup._mark_clone_quarantined(clone, "rollback failed") is False
    assert clone_setup._clone_is_quarantined(clone) is True

    d = _quarantine_after_a_failed_rollback(clone)

    assert d._repository_retired is True
    assert not clone.exists(), "the clone is still at the name the next run reuses"
    assert [p.name for p in tmp_path.glob(".clone.unsafe-*/clone")] == ["clone"]


def test_a_marker_that_would_pass_the_size_cap_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    no_progress: None,
) -> None:
    """The gateway refuses a record over its cap and writes a denial row; the clone is then
    set aside exactly as for any other failed write. A smaller cap stands in for a record
    already holding 64 KiB of markers."""
    monkeypatch.setattr(sealed_record_sdk, "MAX_RECORD_BYTES", 120)
    clone = _a_clone(tmp_path)

    _quarantine_after_a_failed_rollback(clone)

    assert [(r["outcome"], r["error"]) for r in rows] == [("denied", "over the size cap")]
    assert not clone.exists(), "the clone is still at the name the next run reuses"
    assert [p.name for p in tmp_path.glob(".clone.unsafe-*/clone")] == ["clone"]


def test_a_record_with_no_room_for_another_marker_certifies_no_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]
) -> None:
    """A mark the cap refused leaves the clone unmarked. When renaming and removing it fail
    too, the next reuse check must still refuse, although rewriting the record as it is
    would fit: the record has no room for one more marker of the largest size."""
    monkeypatch.setattr(sealed_record_sdk, "MAX_RECORD_BYTES", 120)
    monkeypatch.setattr(clone_setup, "_RECORD_CAP_BYTES", 120)
    clone = _a_clone(tmp_path)
    assert clone_setup._mark_clone_quarantined(clone, "provisional rollback failed") is False
    rows.clear()

    assert clone_setup._clone_is_quarantined(clone) is True
    assert rows == [], "a record with no room for a marker was written to certify a clone"


def test_a_clone_is_removed_when_neither_marker_nor_retirement_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_progress: None
) -> None:
    """The canonical name must not survive all three levers.

    Recording a marker and renaming the tree aside fail from independent causes, so either
    alone suffices. When both fail the clone still sits at the name the next run looks up, so
    the tree is removed outright -- a destination that exists without a `.git` directory is
    refused by `_setup_safe_clone`.
    """
    monkeypatch.setattr(clone_setup, "_mark_clone_quarantined", lambda *_a, **_k: False)
    monkeypatch.setattr(clone_setup, "_retire_unsafe_clone", lambda _clone: None)
    clone = _a_clone(tmp_path)

    _quarantine_after_a_failed_rollback(clone)

    assert not clone.exists(), "the clone survived every guard and is still reusable"


# ── the one-time retirement of an earlier version's clones ──────────────────


def test_the_first_reuse_decision_sets_every_earlier_clone_aside_once(
    tmp_path: Path,
    bound_ctx: Any,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    _earlier_clones_already_retired: Path,
) -> None:
    """An earlier version kept its markers where this app does not read, so a clone it
    refused would pass every reuse check. Every clone it made is set aside, bytes kept,
    before the first reuse judgement, and the record says so, so it happens once."""
    bare = _seeded_bare(tmp_path)
    root = tmp_path / "root"
    first, err = _setup(bare, root)
    assert first and not err, err
    other = root / "a--b"
    (other / ".git").mkdir(parents=True)
    (other / "evidence.txt").write_text("kept", encoding="utf-8")
    not_a_clone = root / "worktrees"
    not_a_clone.mkdir()
    # An install updated from a version whose markers lived elsewhere has no record yet.
    _earlier_clones_already_retired.unlink()
    judged: list[bool] = []
    real_check = clone_setup._clone_is_quarantined

    def _check(repo: Path) -> bool:
        judged.append(os.path.lexists(repo))
        return real_check(repo)

    monkeypatch.setattr(clone_setup, "_clone_is_quarantined", _check)

    again, err = _setup(bare, root)

    assert again and not err, err
    assert again["reused"] is False, "a clone the earlier version made was reused"
    assert judged == [False], "a reuse judgement ran before the earlier clone was set aside"
    assert [p.name for p in root.glob(".o--r.unsafe-*/o--r")] == ["o--r"]
    kept = list(root.glob(".a--b.unsafe-*/a--b"))
    assert len(kept) == 1
    assert (kept[0] / "evidence.txt").read_text(encoding="utf-8") == "kept"
    assert not_a_clone.is_dir(), "a folder that is not a clone was set aside"
    assert bound_ctx.sealed_record.read()[RETIRED] is True

    once_more, err = _setup(bare, root)
    assert once_more and not err, err
    assert once_more["reused"] is True, "the earlier clones were set aside a second time"


def test_an_earlier_clone_that_cannot_be_set_aside_refuses_setup(
    tmp_path: Path,
    bound_ctx: Any,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    _earlier_clones_already_retired: Path,
) -> None:
    bare = _seeded_bare(tmp_path)
    root = tmp_path / "root"
    first, err = _setup(bare, root)
    assert first and not err, err
    _earlier_clones_already_retired.unlink()
    monkeypatch.setattr(clone_setup, "_retire_unsafe_clone", lambda _repo: None)

    result, err = _setup(bare, root)

    assert result == {}
    assert "could not set aside 1 clone" in err
    assert bound_ctx.sealed_record.read() is None, "the retirement was recorded as done"
    assert rows == []


def test_setup_first_sets_the_configured_clone_aside_too(
    tmp_path: Path,
    bound_ctx: Any,
    rows: list[dict[str, Any]],
    _earlier_clones_already_retired: Path,
) -> None:
    """Setup may be the first reuse decision while the stored configuration names a clone
    the listing of the scratch root does not reach (one level down). Recording the
    retirement as done without it would let the next run start reuse that clone unread."""
    bare = _seeded_bare(tmp_path)
    root = tmp_path / "root"
    configured = root / "nested" / "x--y"
    (configured / ".git").mkdir(parents=True)
    _earlier_clones_already_retired.unlink()

    with mock.patch.object(clone_setup, "validate_target_url", return_value=(_spec(bare), "")):
        result, err = clone_setup.setup_safe_clone(
            "https://github.com/o/r", root, configured=configured
        )

    assert result and not err, err
    assert not configured.exists()
    assert [p.name for p in configured.parent.glob(".x--y.unsafe-*/x--y")] == ["x--y"]
    assert bound_ctx.sealed_record.read()[RETIRED] is True


@pytest.mark.parametrize("where", ["an earlier scratch root", "a link out of the scratch root"])
def test_a_configured_clone_outside_the_scratch_root_is_never_set_aside(
    tmp_path: Path,
    where: str,
    bound_ctx: Any,
    rows: list[dict[str, Any]],
    _earlier_clones_already_retired: Path,
) -> None:
    """The clones an earlier version kept in its home-directory folder can hold branches
    nobody pushed, so the one-time retirement never renames, reads or removes one: it reads
    as no clone, and setup clones afresh inside the scratch root."""
    bare = _seeded_bare(tmp_path)
    root = tmp_path / "root"
    earlier = tmp_path / "earlier" / "o--r"
    (earlier / ".git").mkdir(parents=True)
    (earlier / "unpushed.txt").write_text("kept", encoding="utf-8")
    configured = earlier
    if where == "a link out of the scratch root":
        root.mkdir()
        configured = root / "linked"
        os.symlink(earlier, configured, target_is_directory=True)
    _earlier_clones_already_retired.unlink()

    with mock.patch.object(clone_setup, "validate_target_url", return_value=(_spec(bare), "")):
        result, err = clone_setup.setup_safe_clone(
            "https://github.com/o/r", root, configured=configured
        )

    assert result and not err, err
    assert Path(result["clone"]).parent == root
    assert (earlier / "unpushed.txt").read_text(encoding="utf-8") == "kept"
    assert (earlier / ".git").is_dir()
    assert list(earlier.parent.glob(".o--r.unsafe-*")) == []
    assert bound_ctx.sealed_record.read()[RETIRED] is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_an_earlier_clone_that_cannot_be_searched_is_not_skipped(
    tmp_path: Path, rows: list[dict[str, Any]], _earlier_clones_already_retired: Path
) -> None:
    """A folder whose ``.git`` cannot be looked up is set aside or refused, never taken
    for "not a clone" while the retirement is recorded as done."""
    root = tmp_path / "root"
    locked = root / "a--b"
    (locked / ".git").mkdir(parents=True)
    _earlier_clones_already_retired.unlink()
    locked.chmod(0)
    try:
        refusal = clone_setup.retire_legacy_clones(root)
    finally:
        for path in [locked, *root.glob(".a--b.unsafe-*/a--b")]:
            if os.path.lexists(path):
                path.chmod(0o700)

    assert refusal or not os.path.lexists(locked), "a clone that cannot be searched was skipped"


def test_a_retirement_whose_record_cannot_be_written_runs_again(
    tmp_path: Path,
    bound_ctx: Any,
    monkeypatch: pytest.MonkeyPatch,
    _earlier_clones_already_retired: Path,
) -> None:
    root = tmp_path / "root"
    (root / "o--r" / ".git").mkdir(parents=True)
    _earlier_clones_already_retired.unlink()
    monkeypatch.setattr(bound_ctx, "sealed_record", _WriteFails(bound_ctx.sealed_record))

    assert "could not record" in clone_setup.retire_legacy_clones(root)
    assert [p.name for p in root.glob(".o--r.unsafe-*/o--r")] == ["o--r"]
    assert bound_ctx.sealed_record.read() is None, "the retirement was recorded as done"


def test_a_run_start_sets_earlier_clones_aside_before_it_reads_the_clone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    _earlier_clones_already_retired: Path,
) -> None:
    """A run reuses the configured clone, so it is a reuse decision too. The clone set
    aside then fails the metadata check, which tells the person to set it up again."""
    monkeypatch.setattr(deps, "gate_pytest_problem", lambda: "")
    root = store.scratch_path()
    clone = root / "o--r"
    (clone / ".git").mkdir(parents=True)
    _earlier_clones_already_retired.unlink()

    def _never_built(_config: dict[str, Any]) -> Any:
        raise AssertionError("the profile was built on a clone the earlier version made")

    with pytest.raises(PermissionError, match="metadata failed safety verification"):
        runner.RunSupervisor()._build_driver_locked(
            {"clone": str(clone), "branch": "main"}, _never_built, None, None
        )

    assert not clone.exists()
    assert [p.name for p in root.glob(".o--r.unsafe-*/o--r")] == ["o--r"]


@pytest.mark.parametrize("entry", ["run start", "calibration"])
def test_a_clone_an_earlier_version_kept_elsewhere_is_refused_and_left_as_it_is(
    tmp_path: Path,
    entry: str,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    _earlier_clones_already_retired: Path,
) -> None:
    """Run start and calibration refuse a recorded clone outside the scratch root before
    anything reads, retires or marks it: no rename, no marker, no git."""
    monkeypatch.setattr(deps, "gate_pytest_problem", lambda: "")
    earlier = tmp_path / ".autoimprove-scratch" / "o--r"
    (earlier / ".git").mkdir(parents=True)
    (earlier / "unpushed.txt").write_text("kept", encoding="utf-8")
    _earlier_clones_already_retired.unlink()
    touched: list[str] = []
    monkeypatch.setattr(
        clone_setup, "checkout_branch", lambda *_a, **_k: touched.append("checkout") or (True, "")
    )
    monkeypatch.setattr(
        clone_setup, "_retire_unsafe_clone", lambda *_a: touched.append("retire") or None
    )
    config = {"clone": str(earlier), "branch": "main"}

    if entry == "run start":
        with pytest.raises(PermissionError, match="outside this app's data folder"):
            runner.RunSupervisor()._build_driver_locked(config, lambda _c: None, None, None)
    else:
        sup = runner.RunSupervisor()
        sup._calibrate_loop(config)
        assert "refusing to calibrate: the repository copy is outside" in str(
            sup.status()["error"]
        )

    assert touched == []
    assert (earlier / "unpushed.txt").read_text(encoding="utf-8") == "kept"
    assert list(earlier.parent.glob(".o--r.unsafe-*")) == []
    assert _key(earlier) not in ((clone_setup._read_record() or {}).get(MARKERS) or {})
    assert rows == []


def test_a_run_start_without_a_readable_record_is_refused(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]
) -> None:
    monkeypatch.setattr(deps, "gate_pytest_problem", lambda: "")
    clone = store.scratch_path() / "o--r"
    (clone / ".git").mkdir(parents=True)
    _host.unbind()

    with pytest.raises(PermissionError, match="quarantine record cannot be read"):
        runner.RunSupervisor()._build_driver_locked(
            {"clone": str(clone), "branch": "main"}, lambda _c: None, None, None
        )

    assert clone.is_dir()


def test_a_calibration_sets_earlier_clones_aside_before_it_checks_out(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    _earlier_clones_already_retired: Path,
) -> None:
    clone = store.scratch_path() / "o--r"
    (clone / ".git").mkdir(parents=True)
    _earlier_clones_already_retired.unlink()
    checked_out: list[bool] = []

    def _checkout(path: Path, _branch: str) -> tuple[bool, str]:
        checked_out.append(Path(path).exists())
        return False, "no such ref"

    monkeypatch.setattr(clone_setup, "checkout_branch", _checkout)
    sup = runner.RunSupervisor()

    sup._calibrate_loop({"clone": str(clone), "branch": "main"})

    assert checked_out == [False], "calibration checked out a clone the earlier version made"
    assert "could not check out" in str(sup.status()["error"])


# ── every reuse decision reads the marker ───────────────────────────────────


def _a_clone_a_failed_rollback_left_in_place(monkeypatch: pytest.MonkeyPatch) -> Path:
    """The configured clone after a failed rollback whose rename failed: marked in the real
    record and still at its name, so no removal was tried."""
    clone = store.scratch_path() / "o--r"
    (clone / ".git").mkdir(parents=True)
    with monkeypatch.context() as patch:
        patch.setattr(clone_setup, "_retire_unsafe_clone", lambda _clone: None)
        _quarantine_after_a_failed_rollback(clone)
    assert clone.is_dir()
    assert _key(clone) in clone_setup._read_record()[MARKERS]
    return clone


def test_a_run_start_refuses_a_marked_clone(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], no_progress: None
) -> None:
    """A run reuses the configured clone, and its checks attest metadata, never history, so
    only the marker stops a run on top of the refused commit."""
    monkeypatch.setattr(deps, "gate_pytest_problem", lambda: "")
    clone = _a_clone_a_failed_rollback_left_in_place(monkeypatch)

    def _never_built(_config: dict[str, Any]) -> Any:
        raise AssertionError("the profile was built on a quarantined clone")

    with pytest.raises(PermissionError, match="refusing to start: the clone is quarantined"):
        runner.RunSupervisor()._build_driver_locked(
            {"clone": str(clone), "branch": "main"}, _never_built, None, None
        )

    assert clone.is_dir()


def test_a_calibration_refuses_a_marked_clone(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], no_progress: None
) -> None:
    clone = _a_clone_a_failed_rollback_left_in_place(monkeypatch)
    checked_out: list[Path] = []

    def _checkout(path: Path, _branch: str) -> tuple[bool, str]:
        checked_out.append(Path(path))
        return True, ""

    monkeypatch.setattr(clone_setup, "checkout_branch", _checkout)
    sup = runner.RunSupervisor()

    sup._calibrate_loop({"clone": str(clone), "branch": "main"})

    assert checked_out == [], "calibration checked out a quarantined clone"
    assert "refusing to calibrate: the clone is quarantined" in str(sup.status()["error"])
    assert clone.is_dir()
