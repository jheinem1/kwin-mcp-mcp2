"""Read-only Wayland input activity for one KWin seat.

Only bind wl_seat and ext_idle_notifier_v1. There is no keyboard, pointer,
clipboard or surface object. In particular, this cannot read keystrokes.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import socket
import stat
import struct
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator


def runtime_dir() -> Path:
    directory = Path(os.environ.get("XDG_RUNTIME_DIR", ""))
    if not directory.is_absolute():
        raise ValueError("Requires the logged-in user's runtime directory")
    st = directory.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("Unsafe runtime directory")
    return directory


@contextlib.contextmanager
def input_lease() -> Generator[None, None, None]:
    """Share the nonblocking foreground lease with guarded_input.sh."""
    path = runtime_dir() / "codex-background-window-control.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise ValueError("Unsafe foreground lease")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another operation owns the desktop input lease") from exc
        if not os.path.samestat(st, path.lstat()):
            raise ValueError("Foreground lease changed")
        yield
    finally:
        os.close(fd)


def _uints(*values: int) -> bytes:
    return struct.pack(f"={len(values)}I", *values)


def _string(name: bytes) -> bytes:
    return _uints(len(name) + 1) + name + bytes(4 - len(name) % 4)


# Fixed object IDs on a separate connection. wl_display.sync is a one-shot
# callback, reused only after wl_display.delete_id acknowledges its destruction.
_DISPLAY, _REGISTRY, _SEAT, _NOTIFIER, _IDLE, _SYNC = range(1, 7)


class SeatIdle:
    """A bounded client for ext-idle-notify-v1 v2, including non-pointer activity.

    KWin on Wayland does not implement ScreenSaver.GetSessionIdleTime. This
    small fixed wire exchange needs only a Unix socket and no generated bindings.
    Each barrier drains activity ordered before the compositor's sync reply.
    """

    def __init__(self, display: str, compositor_pids: set[int]) -> None:
        path = runtime_dir() / display
        if path.parent != runtime_dir() or not stat.S_ISSOCK(path.lstat().st_mode):
            raise ValueError("Expected an inherited Wayland socket in the runtime directory")
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.idle = False
        self.epoch = 0
        self.seat_changes = 0
        self._globals: dict[bytes, int] = {}
        try:
            self._socket.settimeout(0.5)
            self._socket.connect(str(path))
            credentials = self._socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            pid, uid, _ = struct.unpack("=iII", credentials)
            if pid not in compositor_pids or uid != os.getuid():
                raise ValueError("Wayland and KWin D-Bus identities disagree")
            self._send(_DISPLAY, 1, _uints(_REGISTRY))  # get_registry
            # Allocate consecutive client IDs. Reuse 3 for wl_seat only
            # after the server releases this first callback.
            self._barrier(_SEAT)
            for name, version, obj in (
                (b"wl_seat", 1, _SEAT),
                (b"ext_idle_notifier_v1", 2, _NOTIFIER),
            ):
                if name not in self._globals:
                    raise ValueError("A single Wayland seat with input idle detection is required")
                self._send(
                    _REGISTRY, 0, _uints(self._globals[name]) + _string(name) + _uints(version, obj)
                )
            # Zero timeout rearms after each input burst. Time the quiet
            # interval separately so a resume followed by idle cannot be lost.
            self._send(_NOTIFIER, 2, _uints(_IDLE, 0, _SEAT))
            self.barrier()
        except BaseException:
            self.close()
            raise

    def _send(self, obj: int, opcode: int, args: bytes) -> None:
        self._socket.sendall(_uints(obj, ((8 + len(args)) << 16) | opcode) + args)

    def _read(self, size: int, deadline: float) -> bytes:
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Wayland activity check timed out")
            self._socket.settimeout(remaining)
            chunk = self._socket.recv(size - len(data))
            if not chunk:
                raise ConnectionError("Wayland seat closed")
            data.extend(chunk)
        return bytes(data)

    def _registry(self, opcode: int, args: bytes) -> None:
        if opcode == 1:
            if struct.unpack("=I", args)[0] in self._globals.values():
                raise ValueError("Wayland seat or activity observer removed")
            return
        if opcode != 0:
            raise ValueError("Unexpected Wayland registry event")
        num, size = struct.unpack_from("=II", args)
        if size < 2 or 12 + ((size + 3) & ~3) != len(args) or args[7 + size] != 0:
            raise ValueError("Malformed Wayland interface")
        name = args[8 : 7 + size]
        version = struct.unpack_from("=I", args, len(args) - 4)[0]
        if name in (b"wl_seat", b"ext_idle_notifier_v1"):
            if name in self._globals or version < (1 if name == b"wl_seat" else 2):
                raise ValueError("Ambiguous seat or unsupported idle protocol")
            self._globals[name] = num

    def barrier(self) -> int:
        return self._barrier(_SYNC)

    def _barrier(self, callback: int) -> int:
        self._send(_DISPLAY, 0, _uints(callback))
        deadline = time.monotonic() + 0.5
        done = False
        for _ in range(1024):
            obj, header = struct.unpack("=II", self._read(8, deadline))
            opcode, size = header & 0xFFFF, header >> 16
            if size < 8 or size > 4096 or size % 4:
                raise ValueError("Malformed Wayland event")
            args = self._read(size - 8, deadline)
            if obj == callback and opcode == 0 and len(args) == 4:
                done = True
            elif obj == _DISPLAY and opcode == 1 and args == _uints(callback) and done:
                return self.epoch
            elif obj == _REGISTRY:
                self._registry(opcode, args)
            elif obj == _IDLE and not args and opcode in (0, 1):
                if self.idle == (opcode == 0):
                    raise ValueError("Unexpected Wayland idle transition")
                self.idle = opcode == 0
                self.epoch += opcode
            elif obj == _SEAT and opcode == 0 and len(args) == 4:
                # A topology change can never be credited to our input burst.
                self.seat_changes += 1
            else:
                raise ValueError("Cannot confirm Wayland input activity")
        raise ValueError("Excessive Wayland events")

    def close(self) -> None:
        self._socket.close()
