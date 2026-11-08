"""Read-only FUSE operations over a LazyTree."""

from __future__ import annotations

import errno
import os
import stat
import time


class FuseUnavailable(Exception):
    """Raised when the optional FUSE library cannot be loaded."""


def load_fuse():
    """Import and return the optional FUSE module."""
    try:
        import mfusepy
    except (ImportError, OSError) as exc:
        raise FuseUnavailable(
            "FUSE support is not installed; run "
            "pip install 'agentcommit[fuse]' and, on macOS, install macFUSE"
        ) from exc
    return mfusepy


def _raise_oserror(exc: BaseException) -> None:
    if isinstance(exc, FileNotFoundError):
        code = errno.ENOENT
    elif isinstance(exc, NotADirectoryError):
        code = errno.ENOTDIR
    elif isinstance(exc, IsADirectoryError):
        code = errno.EISDIR
    elif isinstance(exc, ValueError):
        code = errno.EINVAL
    else:
        raise exc
    raise OSError(code, os.strerror(code)) from exc


class LazyOps:
    """FUSE operation handlers backed by a LazyTree."""

    _WRITE_FLAGS = (
        os.O_WRONLY
        | os.O_RDWR
        | os.O_APPEND
        | os.O_CREAT
        | os.O_TRUNC
    )

    def __init__(self, tree, uid=None, gid=None, now=None) -> None:
        self.tree = tree
        self.uid = os.getuid() if uid is None else uid
        self.gid = os.getgid() if gid is None else gid
        self.now = time.time() if now is None else now

    def __call__(self, op, *args):
        if not op.startswith("_") and hasattr(self, op):
            method = getattr(self, op)
            if callable(method):
                return method(*args)
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))

    def getattr(self, path, fh=None) -> dict:
        try:
            attr = self.tree.stat(path)
        except Exception as exc:  # noqa: BLE001
            _raise_oserror(exc)

        if attr.kind in ("dir", "submodule"):
            mode = stat.S_IFDIR | 0o555
            nlink = 2
        elif attr.kind == "symlink":
            mode = stat.S_IFLNK | 0o777
            nlink = 1
        else:
            mode = stat.S_IFREG | (0o555 if attr.executable else 0o444)
            nlink = 1

        return {
            "st_mode": mode,
            "st_size": attr.size,
            "st_nlink": nlink,
            "st_uid": self.uid,
            "st_gid": self.gid,
            "st_atime": self.now,
            "st_mtime": self.now,
            "st_ctime": self.now,
        }

    def readdir(self, path, fh=None) -> list[str]:
        try:
            names = self.tree.listdir(path)
        except Exception as exc:  # noqa: BLE001
            _raise_oserror(exc)
        return [".", "..", *names]

    def open(self, path, flags) -> int:
        if flags & self._WRITE_FLAGS:
            raise OSError(errno.EROFS, os.strerror(errno.EROFS))
        try:
            attr = self.tree.stat(path)
        except Exception as exc:  # noqa: BLE001
            _raise_oserror(exc)
        if attr.kind in ("dir", "submodule"):
            raise OSError(errno.EISDIR, os.strerror(errno.EISDIR))
        return 0

    def read(self, path, size, offset, fh=None) -> bytes:
        try:
            return self.tree.read(path, size, offset)
        except Exception as exc:  # noqa: BLE001
            _raise_oserror(exc)

    def readlink(self, path) -> str:
        try:
            return self.tree.readlink(path)
        except Exception as exc:  # noqa: BLE001
            _raise_oserror(exc)

    def statfs(self, path) -> dict:
        return {
            "f_bsize": 4096,
            "f_frsize": 0,
            "f_blocks": 0,
            "f_bfree": 0,
            "f_bavail": 0,
            "f_files": 0,
            "f_ffree": 0,
            "f_favail": 0,
            "f_flag": 0,
            "f_namemax": 255,
        }

    def _read_only(self, *args, **kwargs):
        raise OSError(errno.EROFS, os.strerror(errno.EROFS))

    write = _read_only
    create = _read_only
    truncate = _read_only
    unlink = _read_only
    mkdir = _read_only
    rmdir = _read_only
    rename = _read_only
    symlink = _read_only
    link = _read_only
    chmod = _read_only
    chown = _read_only
    utimens = _read_only
    setxattr = _read_only
    removexattr = _read_only


def mount(tree, mountpoint, *, fuse=None, foreground: bool = True) -> None:
    """Mount ``tree`` at ``mountpoint`` read-only until unmounted."""
    fuse = fuse or load_fuse()
    fuse.FUSE(LazyOps(tree), str(mountpoint), foreground=foreground, ro=True)
