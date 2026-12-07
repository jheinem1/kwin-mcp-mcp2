"""Staging-only transport for a compositor-authoritative Qt AT-SPI root."""

from __future__ import annotations

import os
import re
import stat
import uuid
from pathlib import Path

_TEST_RUNTIME = re.compile(r"/tmp/kax-[A-Za-z0-9]{6}/r\Z")


def explicit_test_runtime_requested(env: dict[str, str]) -> bool:
    """Require explicit staging opt-in; never enable this on the live socket."""
    return (
        env.get("KWIN_MCP_EXPLICIT_AX_TEST") == "1"
        and env.get("XDG_RUNTIME_DIR") == env.get("AXLINK_PRIVATE_RUNTIME")
        and bool(_TEST_RUNTIME.fullmatch(env.get("XDG_RUNTIME_DIR", "")))
    )


def private_staging_socket(env: dict[str, str]) -> bool:
    """Check the actual private runtime and a directly named, owned Wayland socket."""
    if not explicit_test_runtime_requested(env):
        return False
    display = env.get("WAYLAND_DISPLAY", "")
    if display != "axlink-0" and not re.fullmatch(r"wayland-[A-Za-z0-9_.-]+", display):
        return False
    runtime = Path(env["XDG_RUNTIME_DIR"])
    try:
        if runtime.resolve() != runtime:
            return False
        for path in (runtime.parent, runtime):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return False
        socket = (runtime / display).lstat()
        return stat.S_ISSOCK(socket.st_mode) and socket.st_uid == os.getuid()
    except (OSError, RuntimeError):
        return False


def root_from_binding(binding: dict, *, window_id: str, pid: int) -> int | None:
    expected = str(uuid.UUID(window_id))
    value = binding.get("root")
    registered_pid = binding.get("pid")
    if (
        binding.get("window_id") != expected
        or type(registered_pid) is not int
        or registered_pid <= 0
        or registered_pid != pid
        or type(value) is not int
        or not 1 <= value <= (2**32 - 1)
    ):
        return None
    return value
