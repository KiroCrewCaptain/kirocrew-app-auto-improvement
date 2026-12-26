"""The two standing risk consents, in a file of their own that no agent can read or change.

``<data dir>/owner/risk_consents.json``. ``app.json`` lists ``owner/`` in ``credentialMasks``,
so every agent sandbox hides the folder and the agent's file tools refuse it. Only the
gateway process reads the file: the run supervisor and the watchers ask :func:`accepted`
before they build an agent turn, and hand no agent the file.

Earlier versions kept the consents in ``config.json``. :func:`settle` moves them once. The
file is written even when nothing was set, so its existence says the move is done: a consent
found in ``config.json`` after that is removed, never adopted.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from typing import Any

from . import _host, store

logger = logging.getLogger(__name__)

UNSANDBOXED_AGENT = "acceptUnsandboxedAgentRisk"
WATCHER_EGRESS = "watcherAcceptEgressRisk"
KEYS = (UNSANDBOXED_AGENT, WATCHER_EGRESS)

#: The folder ``app.json`` declares in ``credentialMasks`` (a test holds the two equal).
DIRNAME = "owner"
_MAX_BYTES = 4096


def path() -> Path:
    return store.data_dir() / DIRNAME / "risk_consents.json"


def _read() -> dict[str, bool]:
    """The stored consents. A file that is absent or cannot be read holds none.

    Opened directly: the SDK's no-follow read refuses every path an app masks, its own
    included. A link, a second hard link or a non-regular file is refused.
    """
    target = path()
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        if not nofollow and os.path.islink(target):  # Windows has no O_NOFOLLOW
            return {}
        fd = os.open(target, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0))
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES:
                return {}
            stored = json.loads(os.read(fd, _MAX_BYTES).decode("utf-8"))
        finally:
            os.close(fd)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(stored, dict):
        return {}
    return {key: stored[key] for key in KEYS if isinstance(stored.get(key), bool)}


def write(changes: dict[str, bool]) -> None:
    """Merge *changes* into the file, owner-only. The caller holds ``store.config_lock``."""
    target = path()
    _host.require_sdk("ensure_owner_only_dir")(target.parent)
    payload = json.dumps({**_read(), **changes}, indent=2)
    _host.require_sdk("atomic_write")(target, payload, restrict_to_owner=True)


def settle() -> None:
    """Take the consents out of ``config.json``, carrying them over the first time only.

    The new file is written first. If that fails, this raises and nothing has changed.
    """
    with store.config_lock():
        config = store.read_json_for_update(store.config_path(), {})
        found = {key: config.pop(key) is True for key in KEYS if key in config}
        if not os.path.lexists(path()):
            write(found)
            if carried := [key for key in KEYS if found.get(key)]:
                logger.info("%s: carried over the consent %s", store.APP_NAME, ", ".join(carried))
        if found:
            store.write_json_atomic(store.config_path(), config)


def settle_or_log() -> None:
    """:func:`settle`, for a caller that must go on: a failure is logged and tried again."""
    try:
        settle()
    except Exception:  # noqa: BLE001 - the consents read as off until a later try succeeds
        logger.warning(
            "%s: could not move the risk consents; they read as off", store.APP_NAME, exc_info=True
        )


def load() -> dict[str, bool]:
    """The consents that are set. Blocking."""
    if not os.path.lexists(path()):
        settle_or_log()
    return _read()


def accepted(key: str) -> bool:
    """Whether the owner turned the consent *key* on. Off when it cannot be read."""
    return load().get(key) is True


def overlay(config: dict[str, Any]) -> dict[str, Any]:
    """*config* with the consents as stored, for an answer to the page."""
    return {**{k: v for k, v in config.items() if k not in KEYS}, **load()}
