"""Which of the app's permissions wait for the owner, asked before a run or a watcher starts.

A permission an update adds, and ``unattended`` when this app replaces Kiro Crew's
built-in copy, stays off until the owner approves it on the app's page. No context seam
answers whether one waits without using it, so the app reads its own row, ``GET
/api/apps/auto-improvement``, with its own token (``ctx.app_token()`` and
``ctx.gateway_origin()``, App Kit level 5): the row the page reads too. It starts nothing.

A row that cannot be read (a gateway bound to one interface gives no origin) names
nothing as waiting: the start goes on, and the gateway still judges each turn.
"""

from __future__ import annotations

from . import _host

import logging
from typing import Any
from urllib.parse import urlsplit

from . import store

logger = logging.getLogger(__name__)

UNATTENDED = "unattended"
PULL_REQUESTS = "pullRequests"
#: Each permission's key on the app row, ``{"approved": bool, "staged": bool}``.
ROW_KEYS = {UNATTENDED: "unattendedGrant", PULL_REQUESTS: "pullRequestsGrant"}

ROW_PATH = f"/api/apps/{store.APP_NAME}"
_TIMEOUT_S = 10.0


async def _read_row() -> Any | None:
    """The app's own row as the gateway answers it to the app's token, or ``None``."""
    # In the function, as ``_host.owner_denied_response`` does.
    import aiohttp

    origin_of, token_of = _host.seam("gateway_origin"), _host.seam("app_token")
    if not callable(origin_of) or not callable(token_of):
        return None
    try:
        origin = origin_of()
        token = await token_of() if origin else ""
        if not token:
            return None
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=_TIMEOUT_S),
            headers={"Cookie": f"mc_token_{urlsplit(origin).port}={token}"},
        ) as session:
            async with session.get(f"{origin}{ROW_PATH}", allow_redirects=False) as resp:
                if resp.status != 200:
                    logger.warning("%s: its app row answered %s", store.APP_NAME, resp.status)
                    return None
                return await resp.json()
    except Exception as exc:  # noqa: BLE001 - an unanswered question is no answer
        # The type alone: the message could quote the request.
        logger.warning("%s: its app row was not read: %s", store.APP_NAME, type(exc).__name__)
        return None


async def waiting() -> frozenset[str]:
    """The permissions of :data:`ROW_KEYS` that wait for the owner; empty when unknown."""
    row = await _read_row()
    if not isinstance(row, dict):
        return frozenset()
    return frozenset(
        name
        for name, key in ROW_KEYS.items()
        if isinstance(row.get(key), dict) and row[key].get("staged") is True
    )
