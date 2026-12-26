"""The three ``backend.hooks`` entries the manifest names: routes, startup, shutdown.

The gateway executes a hook entry file once per hook it names, each time as a
fresh module, so this module holds no state of its own: everything it touches
(the supervisor, the watcher registry, the gateway loop, the bound context) lives
in the sibling modules it imports, which load once and are shared.

* :func:`register_routes` binds the context and returns the route records
  (:mod:`.routes`).
* :func:`on_startup` runs on gateway start and on enable. It gives the run
  supervisor and the watcher registry the gateway's event loop, which their agent
  turns are put on, moves the risk consents an earlier version kept in ``config.json``
  (:mod:`.consents`), starts retiring the Scout and Engineer Bots an earlier version
  made (:mod:`.legacy_bots`), and builds the run supervisor off the loop, whose
  first read saves a run an in-place restart cut off as interrupted.
* :func:`on_shutdown` runs on disable (inside the disable request, before the
  enabled flag is written), on uninstall, on reload and at gateway exit. It asks
  every PR watcher and the run to stand down. The built-in reached the same
  stops through ``on_cleanup`` plus an app-disable hook; one hook covers both.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import _host, consents, legacy_bots, pr_watchers, routes, runner, store

logger = logging.getLogger("kirocrew.app.auto-improvement")


def register_routes(ctx: Any) -> list[_host.Route]:
    return routes.register_routes(ctx)


async def on_startup(ctx: Any) -> None:
    _host.bind(ctx)
    try:
        loop = asyncio.get_running_loop()
        runner.attach_loop(loop)
        pr_watchers.attach_loop(loop)
    except Exception:  # pragma: no cover - never break gateway startup
        logger.warning("%s: could not bind the watcher loop", store.APP_NAME, exc_info=True)
    await asyncio.to_thread(consents.settle_or_log)
    try:
        await legacy_bots.start(ctx)
    except Exception:  # pragma: no cover - never break gateway startup
        logger.warning("%s: could not retire the earlier Bots", store.APP_NAME, exc_info=True)
    # Built here, off the loop, rather than at the first run request: building it reads the
    # run record back, and after an in-place restart that read is what saves the run the
    # restart cut off as interrupted, which a stdio MCP server cannot tell on its own.
    await asyncio.to_thread(runner.get_supervisor)


async def _stop_watchers() -> None:
    try:
        # Off the loop: ``stop_all`` only sets flags, but it takes the registry lock,
        # which the orphan-clone sweep holds across a ``shutil.rmtree``.
        await asyncio.to_thread(lambda: pr_watchers.get_registry().stop_all())
    except Exception:  # pragma: no cover - defensive
        logger.warning("%s: watcher shutdown failed", store.APP_NAME, exc_info=True)


async def _stop_run() -> None:
    try:
        # The lookup rides inside the hop: on first use it builds the supervisor, which
        # reads the run record back from disk.
        await asyncio.to_thread(lambda: runner.get_supervisor().stop())
    except Exception:  # pragma: no cover - defensive
        logger.warning("%s: run shutdown failed", store.APP_NAME, exc_info=True)


async def on_shutdown(ctx: Any) -> None:
    """Stand every worker down; each stop is contained so one failure cannot skip the other."""
    await _stop_watchers()
    await _stop_run()
