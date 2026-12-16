"""A sender for an already authorized RemoteDesktop portal EIS descriptor."""

from __future__ import annotations

import ctypes
import os
import select
import time
from contextlib import ExitStack

from kwin_mcp.input import (
    _BTN_CODES,
    _EI_CAP_BUTTON,
    _EI_CAP_KEYBOARD,
    _EI_CAP_POINTER_ABSOLUTE,
    _EI_CAP_SCROLL,
    _EI_CAP_TEXT,
    _EI_EVENT_DEVICE_PAUSED,
    _EI_EVENT_DEVICE_REMOVED,
    _EI_EVENT_SEAT_ADDED,
    _EI_EVENT_SEAT_REMOVED,
    EISClient,
    MouseButton,
    _libei,
    _parse_key_combo,
)

_MODIFIERS = 9
_PONG = 90


def _configure() -> None:
    # Resolve optional live-only APIs lazily. Older private installations
    # can still load the server and use the existing private sender.
    ptr = ctypes.c_void_p
    for name, result, args in (
        ("ei_new_ping", ptr, [ptr]),
        ("ei_ping", None, [ptr]),
        ("ei_ping_unref", ptr, [ptr]),
        ("ei_event_pong_get_ping", ptr, [ptr]),
        ("ei_event_keyboard_get_xkb_mods_depressed", ctypes.c_uint32, [ptr]),
        ("ei_event_keyboard_get_xkb_mods_latched", ctypes.c_uint32, [ptr]),
        ("ei_device_get_region", ptr, [ptr, ctypes.c_size_t]),
        ("ei_region_get_mapping_id", ctypes.c_char_p, [ptr]),
        ("ei_region_get_x", ctypes.c_uint32, [ptr]),
        ("ei_region_get_y", ctypes.c_uint32, [ptr]),
        ("ei_region_get_width", ctypes.c_uint32, [ptr]),
        ("ei_region_get_height", ctypes.c_uint32, [ptr]),
        ("ei_region_get_physical_scale", ctypes.c_double, [ptr]),
    ):
        func = getattr(_libei, name)
        func.restype = result
        func.argtypes = args
    if hasattr(_libei, "ei_device_text_utf8"):
        _libei.ei_device_text_utf8.restype = None
        _libei.ei_device_text_utf8.argtypes = [ptr, ctypes.c_char_p]


class PortalInput(EISClient):
    """Never open KWin's direct endpoint or bind touch or relative motion."""

    _capabilities = (
        _EI_CAP_POINTER_ABSOLUTE,
        _EI_CAP_BUTTON,
        _EI_CAP_SCROLL,
        _EI_CAP_KEYBOARD,
        _EI_CAP_TEXT,
    )

    def __init__(self, fd: int) -> None:
        self._init_devices()
        self._seat_seen = False
        self._pong = None
        self._modifiers = 0
        self._invalid = False
        try:
            _configure()
            if not hasattr(_libei, "ei_device_text_utf8"):
                self._capabilities = tuple(c for c in self._capabilities if c != _EI_CAP_TEXT)
        except BaseException:
            os.close(fd)
            raise
        try:
            self._connect_fd(fd)
            self.sync()
        except BaseException:
            self.close()
            raise

    def _handle_event(self, event: int, etype: int) -> None:
        if etype == _PONG:
            self._pong = _libei.ei_event_pong_get_ping(event)
        elif etype == _MODIFIERS:
            self._modifiers = _libei.ei_event_keyboard_get_xkb_mods_depressed(
                event
            ) | _libei.ei_event_keyboard_get_xkb_mods_latched(event)
        elif etype == _EI_EVENT_SEAT_ADDED:
            if self._seat_seen:
                raise RuntimeError("Ambiguous portal input seat")
            self._seat_seen = True
        elif etype in (_EI_EVENT_SEAT_REMOVED, _EI_EVENT_DEVICE_REMOVED, _EI_EVENT_DEVICE_PAUSED):
            self._invalid = True
        super()._handle_event(event, etype)

    def sync(self) -> None:
        """Wait for processing, including modifier updates. Never retry an event."""
        if not self._ei:
            raise RuntimeError("Portal sender closed")
        self._pong = None
        ping = _libei.ei_new_ping(self._ei)
        if not ping:
            raise RuntimeError("No EIS synchronization available")
        try:
            _libei.ei_ping(ping)
            deadline = time.monotonic() + 0.4
            while True:
                self._dispatch_events()
                if self._pong == ping:
                    break
                remaining = deadline - time.monotonic()
                if (
                    remaining <= 0
                    or not select.select([_libei.ei_get_fd(self._ei)], [], [], remaining)[0]
                ):
                    raise TimeoutError("EIS round trip timed out")
        finally:
            _libei.ei_ping_unref(ping)
        if self._invalid or not {self._pointer, self._keyboard} <= self._ready_devices:
            raise RuntimeError("Portal device changed or paused")
        if self._modifiers:
            raise ValueError("Seat modifiers are active")

    @property
    def can_type(self) -> bool:
        return self._text_device in self._ready_devices and hasattr(_libei, "ei_device_text_utf8")

    def matches_outputs(self, outputs: list[dict]) -> bool:
        """Require KWin's named global logical regions, including offsets and scale."""
        if (
            not self._pointer
            or self._pointer not in self._ready_devices
            or not outputs
            or len(outputs) > 32
            or not all(
                _libei.ei_device_has_capability(self._pointer, c)
                for c in (_EI_CAP_SCROLL, _EI_CAP_BUTTON)
            )
        ):
            return False
        remaining = {o["name"]: o for o in outputs}
        if len(remaining) != len(outputs):
            return False
        for i in range(len(outputs)):
            region = _libei.ei_device_get_region(self._pointer, i)
            if not region:
                return False
            name = _libei.ei_region_get_mapping_id(region)
            output = remaining.pop(name.decode() if name else "", None)
            if output is None or output["scale"] != _libei.ei_region_get_physical_scale(region):
                return False
            geometry = {
                "x": _libei.ei_region_get_x(region),
                "y": _libei.ei_region_get_y(region),
                "width": _libei.ei_region_get_width(region),
                "height": _libei.ei_region_get_height(region),
            }
            if output["geometry"] != geometry:
                return False
        return not _libei.ei_device_get_region(self._pointer, len(outputs))

    def click_button(self, button: str, pressed: bool) -> None:
        if self._invalid or not self._pointer or self._pointer not in self._ready_devices:
            raise RuntimeError("Original button device was removed or paused")
        self.pointer_button(_BTN_CODES[MouseButton(button)], int(pressed))

    def scroll(self, delta: int) -> None:
        self.pointer_scroll_discrete(0, delta * 120)

    def key(self, key: str) -> None:
        """One balanced chord in one frame, with no inter-key sleeps."""
        modifiers, code = _parse_key_combo(key)
        if code is None:
            raise ValueError("Unknown key")
        keyboard = self._keyboard
        if self._invalid or not keyboard or keyboard not in self._ready_devices:
            raise RuntimeError("Original keyboard was removed or paused")
        # Keep unwinding this chord even if one release raises. Always use
        # the original device and propagate the error without replaying it.
        with ExitStack() as cleanup:
            cleanup.callback(self._flush)
            cleanup.callback(lambda: _libei.ei_device_frame(keyboard, self._now_us()))
            for value in [*modifiers, code]:
                cleanup.callback(_libei.ei_device_keyboard_key, keyboard, value, 0)
                _libei.ei_device_keyboard_key(keyboard, value, 1)

    def type_text(self, text: str) -> None:
        """One bounded UTF-8 event. Never paste or simulate individual characters."""
        if not self.can_type:
            raise ValueError("Portal EIS text device unavailable")
        _libei.ei_device_text_utf8(self._text_device, text.encode("utf-8"))
        _libei.ei_device_frame(self._text_device, self._now_us())
        self._flush()
