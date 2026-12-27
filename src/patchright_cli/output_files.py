"""Where the daemon writes the files it names itself."""

from __future__ import annotations

import contextlib
import itertools
import time
from pathlib import Path


@contextlib.contextmanager
def output_file(directory: Path, prefix: str, suffix: str, given: str | Path | None = None, siblings: tuple = ()):
    """`given`, a path the caller named, as it is; else a new `<prefix>-<milliseconds><suffix>` in `directory`.

    The new name is claimed with an exclusive create, so no other writer, in this process or another, gets it.
    A taken millisecond moves on to the next, which keeps the names sorting by time. The file is removed again
    if the block fails or writes nothing to it. `siblings` are the suffixes of other files the block names after
    this one; a millisecond where one of those exists is taken too.
    """
    if given:
        yield given
        return
    directory.mkdir(parents=True, exist_ok=True)
    for ms in itertools.count(int(time.time() * 1000)):
        path = directory / f"{prefix}-{ms}{suffix}"
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            continue
        if not any((directory / f"{prefix}-{ms}{other}").exists() for other in siblings):
            break
        path.unlink()
    written = False
    try:
        yield path
        written = True
    finally:
        with contextlib.suppress(OSError):
            if not written or not path.stat().st_size:
                path.unlink()
