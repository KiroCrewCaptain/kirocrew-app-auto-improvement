"""The one process-wide lock that serializes every write to the dedup ledger file.

The ledger (``store.ledger_path()`` → ``<workspace>/ledger.jsonl``) is a single
append-only JSONL file, and it is written from THREE code paths that all run on
gateway worker threads in one process:

  * the loop's own filing — :meth:`spine.ledger.Ledger.record`, driven by
    :mod:`spine.pr_pipeline` on the active-run worker thread;
  * the operator's manual draft / commit — ``backend.ledger_admin.record_filed`` /
    ``record_committed``;
  * the operator's forget / purge — ``backend.ledger_admin.forget`` / ``purge``,
    which read the latest event, DECIDE on it, and append, all as one step.

``known()`` resolves a fingerprint by its LATEST event (last-write-wins). If any two
of those paths hold DIFFERENT locks, their read → decide → append sequences
interleave: a ``forget`` that read a ``QUEUED`` placeholder can append ``purged``
AFTER a concurrent path appended the real ``filed(<pr-url>)`` row, so ``purged``
wins, the pull request is hidden, and the loop drafts a second PR for a change
already up for review. One lock shared by all three writers makes each
sequence atomic against the others and removes the interleaving.

WHY A DEDICATED LEAF MODULE, not a lock defined in ``spine.ledger`` or
``backend.ledger_admin``: the lock must be the SAME object in both layers, but
``backend.ledger_admin`` is deliberately kept off the spine engine (importing
``spine`` eagerly loads the driver/agent-runner/PR-pipeline). This module imports
only the standard library, so either layer can import it for the shared object without
pulling the engine, and it belongs in ``spine`` because the ledger it guards is
spine-owned durable state. :func:`ends_mid_line`, the check every writer makes under
the lock before it appends, lives here for the same reason.

WHY ``RLock``: :meth:`spine.ledger.Ledger.record` already serialized on the
instance's own lock; folding that into a re-entrant process lock means a future
caller that already holds it (a guarded helper calling another) cannot
self-deadlock. It is only ever acquired for a bounded file append, never around a
subprocess, network call, or a wait — so it cannot starve other writers.

LOCK ORDERING: this is an INNER lock. The manual-draft route holds
``commit.clone_lock`` (the clone-mutation lock) across its whole
materialize → commit → draft sequence and only briefly takes this lock at the
final ledger append; the reverse — taking ``clone_lock`` while holding this — never
happens (neither ``spine.ledger`` nor ``ledger_admin`` imports ``commit``), so the
two locks have a single consistent order and cannot deadlock. All acquisitions are
on worker threads (``asyncio.to_thread`` for the operator paths, the run thread for
the loop), never on the asyncio event loop.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path

#: Serializes every read → decide → append against ``store.ledger_path()`` across
#: all three writer paths. Module-level because the ledger file is process-wide
#: shared state; the gateway runs these paths on worker threads.
LEDGER_WRITE_LOCK = threading.RLock()


def ends_mid_line(path: Path, opener: Callable[[str, int], int] | None) -> bool:
    """True when the ledger file's last line has no newline, so an append must start a new one.

    An append cut short (a full disk) or a crash part-way through one leaves the start of
    a record and no newline. A record appended straight after it joins that line, and
    every reader drops the joined line as unparseable, so the new record is lost on the
    next load. Started on a new line instead, the record stays whole and the cut part
    stays a line of its own, which the readers already skip. Call it holding
    :data:`LEDGER_WRITE_LOCK`, so no other writer appends between this check and the
    caller's own append.

    *opener* is the one the caller appends with, so this read refuses a link at the
    final name exactly as the append does. A missing file is False: the append creates it.
    """
    try:
        with open(path, "rb", opener=opener) as handle:
            if handle.seek(0, os.SEEK_END) == 0:
                return False
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"
    except FileNotFoundError:
        return False
