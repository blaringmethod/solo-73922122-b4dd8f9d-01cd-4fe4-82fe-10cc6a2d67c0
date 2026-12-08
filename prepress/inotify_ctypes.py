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


def mask_names(mask: int) -> list[str]:
    names = [label for bit, label in MASK_NAMES.items() if mask & bit]
    if mask & ~sum(MASK_NAMES):
        names.append(f"0x{mask & ~sum(MASK_NAMES):x}")
    return names or [f"0x{mask:x}"]


class InotifyError(OSError):
    pass


class Inotify:
    """Thin blocking-ish wrapper around inotify fds."""

    def __init__(self, flags: int = IN_CLOEXEC) -> None:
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

    def add_watch(self, path: str | os.PathLike[str], mask: int) -> int:
        wd = self._libc.inotify_add_watch(self.fd, os.fsencode(os.fspath(path)), ctypes.c_uint32(mask))
        if wd < 0:
            err = ctypes.get_errno()
            raise InotifyError(err, f"inotify_add_watch({path!r}, {mask:#x}): {os.strerror(err)}")
        return int(wd)

    def rm_watch(self, wd: int) -> None:
        self._libc.inotify_rm_watch(self.fd, wd)

    def wait_readable(self, timeout_s: float) -> bool:
        readable, _, _ = select.select([self.fd], [], [], max(0.0, timeout_s))
        return bool(readable)

    def read_events(self) -> list[InotifyEvent]:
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
        try:
            os.close(self.fd)
        except OSError:
            pass
