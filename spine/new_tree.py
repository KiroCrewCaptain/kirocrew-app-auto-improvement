"""Copy files into a new folder below one that other processes can write.

Everything is made new and nothing is followed: each folder is opened right after it is made
and everything in it is made relative to that open handle, so a name that is already taken,
or a folder that is replaced by a link, ends the copy with an ``OSError``.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

#: Whether folders can be opened and used as handles here. Windows has none in Python: there
#: each path is checked for a link or a junction right before it is used, which does not cover
#: a folder replaced between that check and the use. A file is still only ever made new, so
#: nothing that exists is overwritten there either.
_HANDLES = {os.open, os.mkdir, os.unlink, os.rmdir} <= os.supports_dir_fd

_NEW_FILE = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
)


class _Folder(NamedTuple):
    path: Path
    handle: int | None

    def at(self, name: str) -> tuple[str, dict[str, Any]]:
        """*name* in this folder, as an ``os`` call's path and keywords."""
        if self.handle is not None:
            return name, {"dir_fd": self.handle}
        if self.path.is_symlink() or os.path.isjunction(self.path):
            raise OSError(f"{self.path} is a link")
        return str(self.path / name), {}


def _open_folder(path: Path, within: _Folder | None = None) -> _Folder:
    """The existing folder *path*, opened relative to *within*; a link there is refused."""
    if not _HANDLES:
        folder = _Folder(path, None)
        folder.at("")
        return folder
    spot, where = within.at(path.name) if within else (str(path), {})
    return _Folder(path, os.open(spot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, **where))


def copy_into_new_folder(source: Path, files: Iterable[str], parent: Path, prefix: str) -> Path:
    """Copy *files*, relative to *source*, into a new folder in *parent*, and return it.

    The folder's name starts with *prefix*. On any error what this call made is removed, and
    nothing else, and the error is raised.
    """
    opened: list[_Folder] = []
    made: list[tuple[Callable[..., None], _Folder, str]] = []

    def _new_folder(name: str, within: _Folder, mode: int) -> _Folder:
        spot, where = within.at(name)
        os.mkdir(spot, mode, **where)
        made.append((os.rmdir, within, name))
        opened.append(_open_folder(within.path / name, within))
        return opened[-1]

    try:
        opened.append(_open_folder(parent))
        root = _new_folder(f"{prefix}{secrets.token_hex(8)}", opened[0], 0o700)
        folders = {PurePosixPath("."): root}
        for file in map(PurePosixPath, files):
            for above in reversed(file.parents):
                if above not in folders:
                    folders[above] = _new_folder(above.name, folders[above.parent], 0o777)
            folder = folders[file.parent]
            spot, where = folder.at(file.name)
            handle = os.open(spot, _NEW_FILE, 0o666, **where)
            made.append((os.unlink, folder, file.name))
            with os.fdopen(handle, "wb") as copy, open(source / file, "rb") as original:
                shutil.copyfileobj(original, copy)
        return root.path
    except BaseException:
        for remove, folder, name in reversed(made):
            with contextlib.suppress(OSError):
                spot, where = folder.at(name)
                remove(spot, **where)
        raise
    finally:
        for folder in opened:
            if folder.handle is not None:
                os.close(folder.handle)
