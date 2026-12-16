"""Filesystem link checks that work on every supported Python version.

``Path.is_junction`` only exists on Python 3.12+.  On Python 3.11 a
``getattr(path, "is_junction", lambda: False)()`` silently reports every NTFS
junction as an ordinary directory, disabling the junction guards in this
package.  Fall back to the reparse tag from ``lstat`` instead.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def _junction_from_lstat(path: Path) -> bool:
    if os.name != "nt" or _MOUNT_POINT is None:
        return False
    try:
        result = path.lstat()
    except OSError:
        return False
    return getattr(result, "st_reparse_tag", None) == _MOUNT_POINT


def is_junction(path: Path) -> bool:
    """Return True only for an NTFS junction, including on Python 3.11."""
    checker = getattr(path, "is_junction", None)
    if checker is not None:
        try:
            return bool(checker())
        except OSError:
            return False
    return _junction_from_lstat(path)


def linked(path: Path) -> bool:
    """Return True for a symlink or NTFS junction."""
    return path.is_symlink() or is_junction(path)
