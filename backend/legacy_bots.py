"""Retire, once, the Scout and Engineer Bots an earlier version of this app made.

Earlier versions gave the Scout's and the Engineer's work to two persistent Bots, which
they made in the gateway's roster with this app as their source and recorded by member id
in ``crew.json`` in the app's data folder. That work now runs as unattended turns on the
gateway's turn pool (``spine.turn_pool``), so the Bots have nothing left to do. On startup
each recorded Bot is retired through ``ctx.members.retire`` (App Kit level 36), the
dashboard's own delete: the Bot's threads, worktrees and private template copy go, and its
memory store is kept, as every delete keeps one.

Only the recorded ids are touched, never another Bot. An id leaves the record once its Bot
is retired or already gone, and once the gateway answers that it is not this app's to
delete (``not_owned``, ``member_changed``, ``invalid_member``), which a later start would
answer the same way; that drop is logged as a warning, since a Bot still carrying the id
stays in the crew. Every other refusal (the members grant not approved yet, the Bot being
the default agent, a roster that cannot be read, a failed write) and a gateway without
``ctx.members`` keep the id for the next start. The record is deleted once it is empty;
after that a start reads one missing file and does nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from . import _host, store

logger = logging.getLogger(__name__)

#: The record an earlier version kept: role -> member id.
RECORD_NAME = "crew.json"

#: The gateway's refusals after which an id is dropped: the Bot is not this app's to delete.
SETTLED_REFUSALS = frozenset({"not_owned", "member_changed", "invalid_member"})

#: The retire in flight, so a second start in the same process does not race the first.
_task: asyncio.Task | None = None


def record_path() -> Path:
    return store.data_dir() / RECORD_NAME


def _read_record(path: Path) -> dict[str, str] | None:
    """The recorded ``role -> member id``: ``{}`` with no record, None for one not read."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or not all(
        isinstance(role, str) and isinstance(member_id, str) and member_id
        for role, member_id in data.items()
    ):
        return None
    return dict(data)


def _write_record(path: Path, left: dict[str, str]) -> None:
    if left:
        store.write_json_atomic(path, left)
    else:
        path.unlink(missing_ok=True)


async def retire_recorded_bots(ctx: Any = None) -> dict[str, str]:
    """Retire each Bot the record names; returns ``role -> outcome``.

    The outcome is ``retired``, ``gone`` (no Bot carries the id any more), a settled
    refusal code, or ``kept (<why>)`` for an id left for the next start.
    """
    path = await asyncio.to_thread(record_path)
    record = await asyncio.to_thread(_read_record, path)
    if record is None:
        logger.warning(
            "%s: the record of the Bots an earlier version made (%s) could not be read; "
            "it is left as it is",
            store.APP_NAME,
            RECORD_NAME,
        )
        return {}
    if not record:
        return {}
    retire = getattr(_host.seam("members", ctx=ctx), "retire", None)
    if not callable(retire):
        logger.info(
            "%s: this Kiro Crew gives the app no ctx.members, so the Bots an earlier version "
            "made are kept until one does",
            store.APP_NAME,
        )
        return {role: "kept (no ctx.members)" for role in record}
    outcomes: dict[str, str] = {}
    left: dict[str, str] = {}
    for role, member_id in record.items():
        try:
            retired = await retire(member_id)
        except PermissionError as exc:  # the SDK's AppMemberRefused carries a code
            code = str(getattr(exc, "code", "") or "") or type(exc).__name__
            if code in SETTLED_REFUSALS:
                outcomes[role] = code
                # The id is dropped, so a Bot still carrying it stays in the crew and
                # this is the one record of why: never quieter than a warning.
                logger.warning(
                    "%s: the %s Bot %s is no longer retired: the gateway answered %s, so "
                    "a Bot still carrying that id stays in the crew",
                    store.APP_NAME,
                    role,
                    member_id,
                    code,
                )
                continue
            outcomes[role] = f"kept ({code})"
            left[role] = member_id
            continue
        except Exception as exc:  # noqa: BLE001 - one Bot's failure never stops the next
            outcomes[role] = f"kept ({type(exc).__name__})"
            left[role] = member_id
            continue
        outcomes[role] = "retired" if retired else "gone"
    if left != record:
        await asyncio.to_thread(_write_record, path, left)
    log = logger.warning if left else logger.info
    log(
        "%s: the Bots an earlier version made: %s",
        store.APP_NAME,
        ", ".join(f"{role} {outcome}" for role, outcome in sorted(outcomes.items())),
    )
    return outcomes


async def _retire_logged(ctx: Any) -> dict[str, str]:
    try:
        return await retire_recorded_bots(ctx)
    except Exception:  # noqa: BLE001 - a retire must never break the app
        logger.warning("%s: retiring the earlier Bots failed", store.APP_NAME, exc_info=True)
        return {}


async def start(ctx: Any) -> asyncio.Task | None:
    """Retire the recorded Bots in the background; None when there is no record.

    The record is looked for here, off the loop, so a start with nothing to retire
    leaves no task behind; a start while a retire is in flight returns that one.
    """
    global _task
    if _task is not None and not _task.done():
        return _task
    path = await asyncio.to_thread(record_path)
    exists = await asyncio.to_thread(path.exists)
    if not exists:
        return None
    _task = asyncio.get_running_loop().create_task(_retire_logged(ctx))
    return _task
