"""The one-time retire of the Scout and Engineer Bots an earlier version made.

What is pinned:

* only the Bots the record names are passed to ``ctx.members.retire``, never another;
* a Bot retired or already gone leaves the record, and so does one the gateway answers
  is not this app's to delete, with a warning; every other refusal, an error and a gateway without
  ``ctx.members`` keep the id for the next start;
* the record is deleted once it is empty, and an unreadable one is left as it is;
* a start with no record makes no task, and a second start while one runs returns it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from kiro_crew.apps.app_members_sdk import AppMemberRefused

from auto_improvement.backend import _host, legacy_bots

SCOUT, ENGINEER = "m-scout-1", "m-engineer-1"


class _Members:
    """``ctx.members`` whose ``retire`` answers each id from *answers*."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.retired: list[str] = []

    async def retire(self, member_id: str) -> bool:
        self.retired.append(member_id)
        answer = self.answers[member_id]
        if isinstance(answer, BaseException):
            raise answer
        return bool(answer)


def _ctx(members: Any) -> Any:
    return SimpleNamespace(sdk_level=_host.REQUIRED_SDK_LEVEL, members=members)


def _write(record: Any) -> Path:
    path = legacy_bots.record_path()
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_each_recorded_bot_is_retired_and_the_empty_record_deleted() -> None:
    path = _write({"scout": SCOUT, "engineer": ENGINEER})
    members = _Members({SCOUT: True, ENGINEER: False})
    outcomes = await legacy_bots.retire_recorded_bots(_ctx(members))
    assert outcomes == {"scout": "retired", "engineer": "gone"}
    assert sorted(members.retired) == sorted([SCOUT, ENGINEER])
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", sorted(legacy_bots.SETTLED_REFUSALS))
async def test_a_bot_that_is_not_the_apps_to_delete_leaves_the_record(
    code: str, caplog: pytest.LogCaptureFixture
) -> None:
    path = _write({"scout": SCOUT})
    members = _Members({SCOUT: AppMemberRefused(code)})
    with caplog.at_level(logging.INFO, logger=legacy_bots.__name__):
        assert await legacy_bots.retire_recorded_bots(_ctx(members)) == {"scout": code}
    assert not path.exists()
    # The drop leaves any Bot still carrying the id in the crew, so it is never only info.
    (dropped,) = [r for r in caplog.records if SCOUT in r.getMessage()]
    assert dropped.levelno == logging.WARNING
    assert code in dropped.getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal, why",
    [
        (AppMemberRefused("not_approved"), "not_approved"),
        (AppMemberRefused("member_is_default"), "member_is_default"),
        (AppMemberRefused("roster_unreadable"), "roster_unreadable"),
        (AppMemberRefused("write_failed"), "write_failed"),
        (OSError("disk"), "OSError"),
    ],
)
async def test_any_other_answer_keeps_the_id_for_the_next_start(
    refusal: BaseException, why: str
) -> None:
    path = _write({"scout": SCOUT, "engineer": ENGINEER})
    members = _Members({SCOUT: refusal, ENGINEER: True})
    outcomes = await legacy_bots.retire_recorded_bots(_ctx(members))
    assert outcomes == {"scout": f"kept ({why})", "engineer": "retired"}
    assert json.loads(path.read_text(encoding="utf-8")) == {"scout": SCOUT}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ctx",
    [
        SimpleNamespace(sdk_level=_host.REQUIRED_SDK_LEVEL, members=None),
        SimpleNamespace(sdk_level=_host.REQUIRED_SDK_LEVEL),
        SimpleNamespace(sdk_level=_host.REQUIRED_SDK_LEVEL - 1, members=_Members({})),
    ],
    ids=["no-members", "no-attribute", "below-level"],
)
async def test_a_gateway_without_ctx_members_keeps_every_bot(ctx: Any) -> None:
    record = {"scout": SCOUT, "engineer": ENGINEER}
    path = _write(record)
    outcomes = await legacy_bots.retire_recorded_bots(ctx)
    assert outcomes == {"scout": "kept (no ctx.members)", "engineer": "kept (no ctx.members)"}
    assert json.loads(path.read_text(encoding="utf-8")) == record
    if isinstance(getattr(ctx, "members", None), _Members):
        assert ctx.members.retired == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["not json", json.dumps(["m-1"]), json.dumps({"scout": ""}), json.dumps({"scout": 7})],
)
async def test_an_unreadable_record_is_left_as_it_is(text: str) -> None:
    path = legacy_bots.record_path()
    path.write_text(text, encoding="utf-8")
    members = _Members({})
    assert await legacy_bots.retire_recorded_bots(_ctx(members)) == {}
    assert members.retired == []
    assert path.read_text(encoding="utf-8") == text


@pytest.mark.asyncio
async def test_with_no_record_nothing_is_retired_and_no_task_is_made() -> None:
    members = _Members({})
    assert await legacy_bots.retire_recorded_bots(_ctx(members)) == {}
    assert await legacy_bots.start(_ctx(members)) is None
    assert members.retired == []


@pytest.mark.asyncio
async def test_a_second_start_while_one_runs_returns_the_same_task() -> None:
    _write({"scout": SCOUT})
    release = asyncio.Event()
    calls: list[str] = []

    class _Slow:
        async def retire(self, member_id: str) -> bool:
            calls.append(member_id)
            await release.wait()
            return True

    ctx = _ctx(_Slow())
    first = await legacy_bots.start(ctx)
    second = await legacy_bots.start(ctx)
    assert first is not None and second is first
    release.set()
    assert await first == {"scout": "retired"}
    assert calls == [SCOUT]
    assert not legacy_bots.record_path().exists()


@pytest.mark.asyncio
async def test_a_failing_retire_is_logged_and_never_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write({"scout": SCOUT})

    async def _boom(_ctx: Any) -> dict[str, str]:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(legacy_bots, "retire_recorded_bots", _boom)
    task = await legacy_bots.start(_ctx(_Members({})))
    assert task is not None
    assert await task == {}
