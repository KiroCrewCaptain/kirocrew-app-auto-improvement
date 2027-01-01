"""On-disk layout for the app's artifacts and chat-session records.

The upstream app wrote everything under its own host's data directory
via its own path module. Here the root is the app's ``ctx.data_dir``, so it lands
under ``$KIROCREW_HOME/apps/auto-improvement/data`` and honours a relocated data
home.

Artifact layout is preserved from the original (the ruler/results/ledger shapes
are what the spine writes and the UI reads), with two renames carrying the
CR→PR vocabulary change:

    pr_queue/<fp>.diff, <fp>.pr.md     was cr_queue/<fp>.cr.md
    sessions/<key>.json                NEW — chat-session records (requirement 3)

and one folder that is not part of the durable record:

    scratch/                           the push-disabled target clone, the per-candidate
                                       worktrees and the PR watchers' clones

``scratch`` is large and disposable. It is a folder of the data directory, never the
directory itself, because an agent turn's working directory must lie strictly inside
``ctx.data_dir``, and a sandboxed child started in a clone or worktree there sees that one
folder and nothing else of the data home. Earlier versions kept it in
``~/.autoimprove-scratch``; that folder is left as it is, and a clone recorded there reads
as gone (:func:`recorded_clone`).
"""

from __future__ import annotations

from . import _host

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

read_json_or = _host.need_sdk("read_json_or")
replace_with_retry = _host.need_sdk("replace_with_retry")

logger = logging.getLogger(__name__)

#: Serializes ``save_session``'s read-merge-write: two PUTs for one key run on
#: separate worker threads and would otherwise each drop the other's fields.
_SESSION_LOCK = threading.Lock()

APP_NAME = "auto-improvement"

#: Slot/record keys are used as filenames, so they are shape-restricted. A key
#: that does not match is rejected rather than sanitized — silently rewriting a
#: key would make two different sessions share one record.
#:
#: Length is 250, not 128: the client key is ``kind-repo-id`` (D-75, to stop
#: cross-repository collisions), so it embeds ``owner/repo`` — and GitHub allows
#: owner<=39 + repo<=100, making a legitimate PR key ~145 chars. At 128 those were
#: REJECTED by ``save_session`` after ``openSession`` had already seeded the chat
#: slot, so the link was lost and every retry spawned another orphaned chat. 250
#: clears the longest real key while keeping ``<key>.json`` (255-char component
#: limit on ext4/APFS/NTFS) safely in bounds.
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,249}$")


class DataDirUnavailable(OSError):
    """This process has no data root: no bound context, and no folder from the gateway."""


def data_dir() -> Path:
    """The app's durable data root, created on first use.

    ``ctx.data_dir`` of the context the gateway handed the hooks. The stdio MCP
    server is a child process with no context; there it is the folder the gateway
    named in ``KIROCREW_APP_DATA_DIR`` when it registered the server
    (:func:`_host.server_data_dir`), the same directory
    (``<data home>/apps/auto-improvement/data``). With neither, nothing is created and
    :class:`DataDirUnavailable` is raised.
    """
    root = _host.bound_data_dir() or _host.server_data_dir()
    if root is None:
        raise DataDirUnavailable(
            f"{APP_NAME} has no data folder in this process: no app context is bound, "
            f"and the gateway named no absolute folder in {_host.DATA_DIR_ENV}"
        )
    # The gateway created the folder already; a missing level is re-created the way
    # the gateway creates it, 0700 inside the data home.
    ensure_directory = _host.require_sdk("ensure_owner_only_dir")
    ensure_directory(root)
    return root


#: The scratch root's folder in the data directory, and the variable that may name another
#: folder inside it.
SCRATCH_NAME = "scratch"
SCRATCH_ENV = "AUTO_IMPROVEMENT_SCRATCH"

#: Where earlier versions kept their clones, under the home directory. Never read, moved or
#: deleted: it can hold candidate branches nobody pushed.
LEGACY_SCRATCH_NAME = ".autoimprove-scratch"

#: Why a recorded clone outside the scratch root is not used.
CLONE_OUTSIDE_SCRATCH = (
    "the repository copy is outside this app's data folder, where an earlier version kept "
    "it; connect the repository again"
)


class ScratchRootRefused(ValueError):
    """The scratch root would not lie strictly inside the app's data directory."""


_noted_lock = threading.Lock()
_noted: set[str] = set()


def _note_once(key: str, message: str, *args: object) -> None:
    """Log *message* at info level the first time *key* is seen in this process."""
    with _noted_lock:
        if key in _noted:
            return
        _noted.add(key)
    logger.info(message, *args)


def _strictly_inside(child: str, parent: str) -> bool:
    """Whether the absolute path *child* lies strictly inside *parent*, never equal to it."""
    child, parent = os.path.normcase(child), os.path.normcase(parent)
    if child == parent:
        return False
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:  # another drive, or a relative and an absolute path
        return False


def scratch_path() -> Path:
    """The root of the clones and worktrees, without creating it.

    ``<data_dir>/scratch``, spelled on the resolved data directory. ``AUTO_IMPROVEMENT_SCRATCH``
    may name another folder: only an absolute path, with no ``..``, that still lies strictly
    inside the data directory once every link in it is resolved. Anything else, and a
    ``scratch`` that is a link out of the data directory, raises :class:`ScratchRootRefused`;
    nothing falls back to the default or to the old home-directory folder. The path is
    returned as spelled, so clone setup's own link checks still see a link planted at it.
    """
    data = os.path.realpath(data_dir())
    override = os.environ.get(SCRATCH_ENV, "").strip()
    if override:
        spelled = os.path.expanduser(override)
        if not os.path.isabs(spelled) or ".." in Path(spelled).parts:
            raise ScratchRootRefused(
                f"{SCRATCH_ENV} must be an absolute path with no '..' inside this app's data "
                f"folder ({data}), not {override!r}; set it to a folder there, or unset it"
            )
        root = os.path.abspath(spelled)
    else:
        root = os.path.join(data, SCRATCH_NAME)
    if not _strictly_inside(os.path.realpath(root), data):
        named = f"{SCRATCH_ENV} ({root})" if override else f"the scratch folder {root}"
        raise ScratchRootRefused(
            f"{named} does not lie inside this app's data folder ({data}), so no clone is "
            "made or used there"
        )
    legacy = Path.home() / LEGACY_SCRATCH_NAME
    if os.path.lexists(legacy):
        _note_once(
            "legacy-scratch",
            "%s: %s is no longer used; clones now live in %s. Nothing in it was moved or "
            "deleted: remove it by hand once no branch in it is needed",
            APP_NAME,
            legacy,
            root,
        )
    return Path(root)


def scratch_dir() -> Path:
    """:func:`scratch_path`, created owner-only on first use."""
    root = scratch_path()
    ensure_directory = _host.require_sdk("ensure_owner_only_dir")
    ensure_directory(root)
    return root


def lies_in_scratch(path: str | os.PathLike[str], root: Path | None = None) -> bool:
    """Whether *path* lies strictly inside the scratch root, by name and once resolved.

    *root* is :func:`scratch_path` unless given. ``False`` for a refused root, so a caller
    about to remove or reuse *path* leaves it alone.
    """
    try:
        base = root if root is not None else scratch_path()
    except ScratchRootRefused:
        return False
    named = os.path.abspath(os.fspath(path))
    return _strictly_inside(named, os.path.abspath(base)) and _strictly_inside(
        os.path.realpath(named), os.path.realpath(base)
    )


def recorded_clone(config: dict | None, root: Path | None = None) -> str:
    """The clone ``config["clone"]`` names, or ``""`` when none is usable here.

    Setup records the clone it made under the scratch root. A recorded path anywhere else
    (an earlier version's ``~/.autoimprove-scratch``, a hand-edited config, a link out of the
    scratch root, or any path under a refused root) reads as no clone at all: nothing is
    read, retired or removed there, and the next setup clones afresh.
    """
    recorded = str((config or {}).get("clone") or "").strip()
    if not recorded:
        return ""
    if lies_in_scratch(recorded, root):
        return recorded
    _note_once(
        f"outside:{recorded}",
        "%s: the recorded clone %s is outside the scratch root and is not used; "
        "connect the repository again",
        APP_NAME,
        recorded,
    )
    return ""


def _slugify(text: str) -> str:
    """A filesystem-safe workspace key from a repo display + branch.

    ``Zedmor/chess_test`` + ``origin/main`` -> ``zedmor_chess_test__main``. Empty
    input collapses to ``default`` so a run with no repo configured still has a
    home rather than writing to the data root.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")
    return slug or "default"


def workspace_key(config: dict | None = None) -> str:
    """The repository+branch this run's findings belong to.

    Findings, the ruler, the PR queue, and profiles are all scoped to ONE
    repository+branch: switching either must show a different set, not a mixed
    pile. The key is derived from the active config so callers do not thread it
    through every path helper. ``config`` may be passed to avoid re-reading the
    file in a hot loop; otherwise it is read fresh.
    """
    cfg = config if isinstance(config, dict) else read_json(config_path(), {}) or {}
    repo = str(cfg.get("target_display") or cfg.get("target_url") or "")
    # Strip the remote prefix so ``origin/main`` and a future local ``main`` key
    # the same workspace — the branch identity is the name, not the remote.
    branch = str(cfg.get("branch") or "")
    branch = branch.split("/", 1)[1] if branch.startswith("origin/") else branch
    readable = f"{_slugify(repo)}__{_slugify(branch)}" if branch else _slugify(repo)
    # The slug alone is NOT an identity. `_slugify` maps every non-alphanumeric run to `_`,
    # so measured, `owner/a-b`, `owner/a_b`, `owner/a.b`, `owner/a--b` and `owner/a b` all
    # produced `owner_a_b` — and GitHub allows both `-` and `_`, so those are different
    # repositories. They shared a ledger, a ruler and a PR QUEUE, which means a manual draft
    # could apply one repository's queued diff to another. The digest carries the distinction
    # the slug throws away; the slug stays in front so the directory is still recognizable.
    # Lower-cased before hashing because GitHub repository names are case-insensitive, so
    # `owner/A-B` and `owner/a-b` must keep sharing one workspace.
    digest = hashlib.sha256(f"{repo.lower()}\x00{branch}".encode("utf-8")).hexdigest()[:10]
    return f"{readable}__{digest}"


def workspace_dir() -> Path:
    """The per-repository+branch root all run artifacts hang off.

    Under ``data/repos/<key>/``. Top-level ``config.json`` (the active target) and
    ``sessions/`` (chat links, which span repositories) stay at the data root; the
    ruler, results, PR queue, profiles, and ledger move here so a repo/branch
    switch swaps the whole set atomically.
    """
    ensure_directory = _host.require_sdk("ensure_owner_only_dir")

    path = data_dir() / "repos" / workspace_key()
    ensure_directory(path)  # 0700 levels in the data home
    return path


def _sub(name: str) -> Path:
    ensure_directory = _host.require_sdk("ensure_owner_only_dir")

    path = workspace_dir() / name
    ensure_directory(path)  # 0700 levels in the data home
    return path


def ruler_dir() -> Path:
    return _sub("ruler")


def results_dir() -> Path:
    return _sub("results")


def pr_queue_dir() -> Path:
    """Durable draft-PR queue: ``<fp>.diff`` + ``<fp>.pr.md``."""
    return _sub("pr_queue")


def profiles_dir() -> Path:
    return _sub("profiles")


def sessions_dir() -> Path:
    """Chat-session records — one JSON file per linked session.

    Deliberately at the DATA ROOT, not per-workspace: a chat session is keyed by
    its own subject id and may reference any repo, so it is not scoped to the
    active one.
    """
    ensure_directory = _host.require_sdk("ensure_owner_only_dir")

    path = data_dir() / "sessions"
    ensure_directory(path)  # 0700 in the data home
    return path


def logs_dir() -> Path:
    return _sub("logs")


def config_path() -> Path:
    # At the data root: config names the ACTIVE repo+branch, so it cannot itself
    # live inside the per-repo subtree that name selects.
    return data_dir() / "config.json"


@contextmanager
def config_lock() -> Iterator[None]:
    """Hold the lock file every writer of ``config.json`` takes, Kiro Crew's own included.

    Blocking, and not re-entrant.
    """
    open_lock_file = _host.require_sdk("open_lock_file")
    file_lock = _host.require_sdk("file_lock")
    with open_lock_file(data_dir() / "config.json.lock") as fd, file_lock(fd, exclusive=True):
        yield


def ledger_path() -> Path:
    return workspace_dir() / "ledger.jsonl"


def ensure_layout() -> None:
    """Create every directory the app writes to. Idempotent."""
    for maker in (
        ruler_dir,
        results_dir,
        pr_queue_dir,
        profiles_dir,
        sessions_dir,
        logs_dir,
    ):
        maker()


# ── atomic JSON ──────────────────────────────────────────────────────────────


def write_json_atomic(path: Path, payload: Any) -> None:
    """Write JSON via tmpfile + ``os.replace``.

    Load-bearing, not stylistic: the original used a plain ``write_text`` for the
    ruler and readers caught it mid-truncate ~31% of the time, reporting a
    calibrated ruler as ``uncalibrated``. A rename is atomic, so a reader sees
    either the old file or the new one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path, default: Any = None) -> Any:
    """Read JSON, returning ``default`` on a missing or corrupt file.

    A dict ``default`` also means "an object is expected": a well-formed file holding
    a list or scalar reads as ``default``, not as something callers would ``.get()`` on.
    """
    data = read_json_or(path, default, logger=logger, what="auto-improvement record")
    if isinstance(default, dict) and not isinstance(data, dict):
        return default
    return data


class RecordUnreadable(Exception):
    """A record that exists but cannot be read as a JSON object.

    ``damaged`` is True when the bytes were read but are not a JSON object
    (safe to copy aside); False when the file could not be opened at all.
    """

    def __init__(self, path: Path, reason: str, *, damaged: bool) -> None:
        super().__init__(f"{path.name} is unreadable: {reason}")
        self.path = path
        self.damaged = damaged


def read_json_for_update(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    """Read the base of a read-modify-write: only an absent file gives ``default``.

    ``read_json`` answers the default for a damaged or unreadable file, which is right
    for display but wrong as the base of a rewrite: the save would replace the file
    with only the keys it sends. Raises ``RecordUnreadable`` for any other failure.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return dict(default)
    except OSError as exc:
        raise RecordUnreadable(path, type(exc).__name__, damaged=False) from exc
    except ValueError as exc:
        raise RecordUnreadable(path, "not UTF-8 text", damaged=True) from exc
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise RecordUnreadable(path, "not valid JSON", damaged=True) from exc
    if not isinstance(value, dict):
        raise RecordUnreadable(path, "not a JSON object", damaged=True)
    return value


def read_json_for_rewrite(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    """``read_json_for_update``, but a DAMAGED file is first copied aside and then
    read as ``default``, so the rewrite that follows cannot destroy its only copy.

    A file that cannot be opened at all still raises: there is nothing safe to copy.
    """
    try:
        return read_json_for_update(path, default)
    except RecordUnreadable as exc:
        if not exc.damaged:
            raise
        try:
            kept = keep_unreadable_copy(path)
        except OSError as copy_exc:
            raise RecordUnreadable(path, "could not copy it aside", damaged=False) from copy_exc
        logger.warning("%s was damaged; its bytes are kept in %s", path.name, kept.name)
        return dict(default)


def keep_unreadable_copy(path: Path) -> Path:
    """Copy ``path``'s bytes to the first free ``<name>.unreadable[.N]`` beside it.

    The destination is created exclusively, so a planted file or symlink there is
    never followed or overwritten: that name is skipped.
    """
    # Never copy through a symlink: it could point at a file the owner never meant
    # to duplicate. O_NOFOLLOW covers POSIX; is_symlink also covers Windows.
    if path.is_symlink():
        raise OSError(f"{path.name} is a symlink")
    src = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(src, "rb") as handle:
        data = handle.read()
    # O_BINARY: on Windows a text-mode descriptor would rewrite every LF as CRLF.
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    for n in range(100):
        dest = path.with_name(path.name + (".unreadable" if n == 0 else f".unreadable.{n}"))
        try:
            fd = os.open(dest, flags, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return dest
    raise FileExistsError(f"no free {path.name}.unreadable name")


# ── chat-session records (requirement 3) ─────────────────────────────────────


def _validate_key(key: str) -> str:
    # fullmatch, not match: `$` also matches just before a trailing newline, so
    # `match` admits "key\n", a file name Windows refuses with an OSError.
    if not _SAFE_KEY_RE.fullmatch(key or ""):
        raise ValueError(f"unsafe session record key: {key!r}")
    return key


def session_path(key: str) -> Path:
    return sessions_dir() / f"{_validate_key(key)}.json"


def load_session(key: str) -> dict[str, Any] | None:
    """The session record for a subject key, or None when unlinked."""
    record = read_json(session_path(key))
    return record if isinstance(record, dict) else None


def save_session(key: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge ``patch`` into the record for ``key`` and return the result.

    A merge rather than a write so a caller can touch one field (e.g. bump
    ``updated_at`` on resume) without having to resend the whole record.
    """
    with _SESSION_LOCK:
        # A damaged record is kept aside, never silently rebuilt over.
        current = read_json_for_rewrite(session_path(key), {"key": key})
        current.update({k: v for k, v in patch.items() if v is not None})
        write_json_atomic(session_path(key), current)
    return current


def delete_session(key: str) -> bool:
    """Forget a session link. True when a record was removed."""
    try:
        session_path(key).unlink()
        return True
    except FileNotFoundError:
        return False


def list_sessions() -> list[dict[str, Any]]:
    """Every linked session record."""
    out: list[dict[str, Any]] = []
    for path in sorted(sessions_dir().glob("*.json")):
        record = read_json(path)
        if isinstance(record, dict):
            out.append(record)
    return out
