"""Minimal ctypes binding for Linux inotify.

Using ctypes (instead of a third-party package) keeps the runtime image small
and means the actual ``inotify_init1`` / ``inotify_add_watch`` syscalls are
visible to ``strace`` in the demo.
"""
from __future__ import annotations

import ctypes
import os
import select
import struct
from collections import namedtuple

# inotify event masks (linux/inotify.h)
IN_ACCESS = 0x00000001
IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_CLOSE_NOWRITE = 0x00000010
IN_OPEN = 0x00000020
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_UNMOUNT = 0x00002000
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000

IN_CLOEXEC = 0o2000000
IN_NONBLOCK = 0o4000

_EVENT_STRUCT = struct.Struct("iIII")  # wd, mask, cookie, len
_EVENT_HEADER = _EVENT_STRUCT.size

MASK_NAMES: dict[int, str] = {
    IN_ACCESS: "IN_ACCESS",
    IN_MODIFY: "IN_MODIFY",
    IN_ATTRIB: "IN_ATTRIB",
    IN_CLOSE_WRITE: "IN_CLOSE_WRITE",
    IN_CLOSE_NOWRITE: "IN_CLOSE_NOWRITE",
    IN_OPEN: "IN_OPEN",
    IN_MOVED_FROM: "IN_MOVED_FROM",
    IN_MOVED_TO: "IN_MOVED_TO",
    IN_CREATE: "IN_CREATE",
    IN_DELETE: "IN_DELETE",
    IN_DELETE_SELF: "IN_DELETE_SELF",
    IN_MOVE_SELF: "IN_MOVE_SELF",
    IN_UNMOUNT: "IN_UNMOUNT",
    IN_Q_OVERFLOW: "IN_Q_OVERFLOW",
    IN_IGNORED: "IN_IGNORED",
}

InotifyEvent = namedtuple("InotifyEvent", ["wd", "mask", "cookie", "name"])

# Wait implementations for ``Inotify.wait_readable``:
#   poll   - ``select.poll()``; works with ANY fd number (the fix).
#   select - historical ``select.select()``; raises ``ValueError:
#            filedescriptor out of range in select()`` once the inotify fd is
#            >= FD_SETSIZE (1024).  Kept ONLY so the local reproduction sample
#            can demonstrate the original fault; never use in production.
WAIT_IMPLS = ("poll", "select")


def mask_names(mask: int) -> list[str]:
    names = [label for bit, label in MASK_NAMES.items() if mask & bit]
    if mask & ~sum(MASK_NAMES):
        names.append(f"0x{mask & ~sum(MASK_NAMES):x}")
    return names or [f"0x{mask:x}"]


class InotifyError(OSError):
    pass


class Inotify:
    """Thin blocking-ish wrapper around inotify fds.

    ``wait_impl="poll"`` (default) is the fixed wait path: ``select.poll()``
    has no FD_SETSIZE limit, so an inotify fd numbered >= 1024 (common in a
    busy API process) is waited on correctly.  ``wait_impl="select"``
    reproduces the historical defect for the demo scripts.
    """

    def __init__(self, flags: int = IN_CLOEXEC, wait_impl: str = "poll") -> None:
        if wait_impl not in WAIT_IMPLS:
            raise ValueError(f"unknown wait_impl {wait_impl!r}; expected one of {WAIT_IMPLS}")
        self.wait_impl = wait_impl
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)
        self._libc.inotify_init1.argtypes = [ctypes.c_int]
        self._libc.inotify_init1.restype = ctypes.c_int
        self._libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self._libc.inotify_add_watch.restype = ctypes.c_int
        self._libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        self._libc.inotify_rm_watch.restype = ctypes.c_int
        self.fd = self._libc.inotify_init1(flags)
        if self.fd < 0:
            err = ctypes.get_errno()
            raise InotifyError(err, os.strerror(err))
        self._poller: select.poll | None = None
        if self.wait_impl == "poll":
            self._poller = select.poll()
            self._poller.register(self.fd, select.POLLIN)

    def add_watch(self, path: str | os.PathLike[str], mask: int) -> int:
        wd = self._libc.inotify_add_watch(self.fd, os.fsencode(os.fspath(path)), ctypes.c_uint32(mask))
        if wd < 0:
            err = ctypes.get_errno()
            raise InotifyError(err, f"inotify_add_watch({path!r}, {mask:#x}): {os.strerror(err)}")
        return int(wd)

    def rm_watch(self, wd: int) -> None:
        self._libc.inotify_rm_watch(self.fd, wd)

    def wait_readable(self, timeout_s: float) -> bool:
        if self.fd < 0:
            raise InotifyError(9, "inotify instance is closed")
        if self.wait_impl == "select":
            # Historical path: select() cannot watch fds >= FD_SETSIZE (1024)
            # and raises ValueError here, which used to kill the watcher loop
            # AFTER the hot-switch had already reported success.
            readable, _, _ = select.select([self.fd], [], [], max(0.0, timeout_s))
            return bool(readable)
        assert self._poller is not None
        events = self._poller.poll(int(max(0.0, timeout_s) * 1000))
        return bool(events)

    def self_test(self) -> None:
        """Prove the wait mechanism works for THIS fd number.

        Called by watcher setup so a broken wait path (e.g. select() with an
        fd >= 1024) fails the switch synchronously instead of silently killing
        the watcher loop one iteration later.
        """
        self.wait_readable(0.0)

    def read_events(self) -> list[InotifyEvent]:
        if self.fd < 0:
            raise InotifyError(9, "inotify instance is closed")
        data = os.read(self.fd, 65536)
        events: list[InotifyEvent] = []
        offset = 0
        while offset + _EVENT_HEADER <= len(data):
            wd, mask, cookie, name_len = _EVENT_STRUCT.unpack_from(data, offset)
            offset += _EVENT_HEADER
            name_bytes = data[offset : offset + name_len]
            offset += name_len
            name = name_bytes.split(b"\0", 1)[0].decode("utf-8", errors="replace")
            events.append(InotifyEvent(wd=wd, mask=mask, cookie=cookie, name=name))
        return events

    def close(self) -> None:
        """Idempotent close; the fd is forgotten so a reused fd number is
        never closed by accident."""
        fd, self.fd = self.fd, -1
        self._poller = None
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
