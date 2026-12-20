"""Nonpersistent, explicitly requested XDG RemoteDesktop input authorization."""

from __future__ import annotations

import contextlib
import json
import secrets
import tempfile
import threading
import time
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kwin_mcp.portal_input import PortalInput
from kwin_mcp.seat_idle import SeatIdle

if TYPE_CHECKING:
    from collections.abc import Callable

    from kwin_mcp.session import SessionInfo

PORTAL_TTL = 120
_PORTAL = "org.freedesktop.portal.Desktop"
_DESKTOP = "/org/freedesktop/portal/desktop"
_APP_ID = "io.github.jheinem1.KWinMCP"
_REGISTRY = "org.freedesktop.host.portal.Registry"
_REMOTE = "org.freedesktop.portal.RemoteDesktop"
_REQUEST = "org.freedesktop.portal.Request"
_SESSION = "org.freedesktop.portal.Session"
_LOCKER = "org.freedesktop.ScreenSaver"
_KWIN = "org.kde.KWin"
_DEVICES = 3  # keyboard and pointer only
_WATCH_PATH = "/org/kwin_mcp/Focus"
_WATCH_INTERFACE = "org.kwin_mcp.Focus"


def _has_desktop_entry() -> bool:
    """Only use our own optional desktop metadata for the consent UI."""
    from gi.repository import GLib

    name = f"{_APP_ID}.desktop"
    for root in (GLib.get_user_data_dir(), *GLib.get_system_data_dirs()):
        path = Path(root) / "applications" / name
        if not path.exists():
            continue
        expected = files("kwin_mcp").joinpath(name).read_bytes()
        if (
            not path.is_file()
            or path.stat().st_size != len(expected)
            or path.read_bytes() != expected
        ):
            raise ValueError("KWin MCP portal desktop entry differs from the installed package")
        return True
    return False


def _watch_script(owner: str, destination: str, name: str, wid: str) -> str:
    """Latch even a very brief focus loss between independent observations."""
    args = json.dumps([owner, destination, name, wid, PORTAL_TTL + 5])
    return (
        r"""
const timer = new QTimer();
(function (p) {
    timer.singleShot = true;
    timer.timeout.connect(function () {
        callDBus(p[0], "/Scripting", "org.kde.kwin.Scripting", "unloadScript", p[2]);
    });
    timer.start(p[4] * 1000);
    let failed = false;
    function send(event) {
        callDBus(p[1], "/org/kwin_mcp/Focus", "org.kwin_mcp.Focus", "Event", event);
    }
    function lost() {
        if (!failed) send("lost");
        failed = true;
    }
    try {
        const w = workspace.activeWindow;
        if (!w || String(w.internalId).replace(/[{}]/g, "").toLowerCase() !== p[3]) {
            return lost();
        }
        workspace.windowActivated.connect(function (other) { if (other !== w) lost(); });
        workspace.windowAdded.connect(function (other) {
            if (other.popupWindow || other.modal || other.inputMethod) lost();
        });
        workspace.windowRemoved.connect(function (other) { if (other === w) lost(); });
        workspace.currentDesktopChanged.connect(lost);
        workspace.currentActivityChanged.connect(lost);
        workspace.screensChanged.connect(lost);
        w.activeChanged.connect(lost);
        w.frameGeometryChanged.connect(lost);
        w.clientGeometryChanged.connect(lost);
        w.opacityChanged.connect(lost);
        w.hiddenChanged.connect(lost);
        w.minimizedChanged.connect(lost);
        w.moveResizedChanged.connect(lost);
        w.outputChanged.connect(lost);
        send("ready");
    } catch (e) { lost(); }
})("""
        + args
        + ");"
    )


def _compositor_pid(bus: Any, owner: str) -> int:
    return int(
        bus.call_blocking(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            "s",
            (owner,),
            timeout=1.0,
        )
    )


def _seat_for(info: SessionInfo, bus: Any, owner: str) -> SeatIdle:
    if bus.get_name_owner(_KWIN) != owner:
        raise ValueError("Compositor changed")
    pid = _compositor_pid(bus, owner)
    allowed = {pid}
    if bus.name_has_owner("org.kde.KWinWrapper"):
        wrapper = _compositor_pid(bus, bus.get_name_owner("org.kde.KWinWrapper"))
        if int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1]) == wrapper:
            allowed.add(wrapper)
    return SeatIdle(info.wayland_socket, allowed)


@contextlib.contextmanager
def quiet_focus_seat(info: SessionInfo, owner: str):
    """Observe the same Wayland seat without opening a portal or enabling input."""
    import dbus.bus

    from kwin_mcp.live import QUIET_SECONDS

    with (
        contextlib.closing(dbus.bus.BusConnection(info.dbus_address)) as bus,
        contextlib.closing(_seat_for(info, bus, owner)) as idle,
    ):
        epoch, seat = idle.barrier(), idle.seat_changes

        def recheck() -> None:
            if (
                bus.get_name_owner(_KWIN) != owner
                or idle.barrier() != epoch
                or idle.seat_changes != seat
                or not idle.idle
            ):
                raise ValueError("Seat activity or compositor change before focus switch")

        time.sleep(QUIET_SECONDS)
        recheck()
        yield recheck


class RemoteDesktop:
    """One KWin owner, one active window, one expiring portal session.

    Signal filters and requests live on a private bus connection. No restore
    token, clipboard, screen stream, alternative input service or auto-approval.
    """

    def __init__(self, info: SessionInfo, target: dict, recheck: Callable[[], None]) -> None:
        import dbus
        import dbus.bus
        from dbus.mainloop.glib import DBusGMainLoop
        from gi.repository import GLib

        from kwin_mcp.live import QUIET_SECONDS

        self._context = GLib.MainContext.default()
        self.lock = threading.RLock()
        self.target = target
        self.owner = target["compositor_owner"]
        self._bus = dbus.bus.BusConnection(info.dbus_address, mainloop=DBusGMainLoop())
        self._connection = self._bus.get_unique_name().lstrip(":").replace(".", "_")
        self._session = ""
        self._watch = ""
        self._receiver: Any = None
        self._ready = self._invalid = self._closed = False
        self.deadline = 0.0
        self._timer: threading.Timer | None = None
        try:
            self._check_lock()
            self.idle = _seat_for(info, self._bus, self.owner)
            self._bus.add_signal_receiver(
                self._lock_changed,
                signal_name="ActiveChanged",
                dbus_interface=_LOCKER,
                bus_name=self.owner,
                path="/ScreenSaver",
            )
            epoch = self.idle.barrier()
            seat = self.idle.seat_changes
            time.sleep(QUIET_SECONDS)
            recheck()
            if epoch != self.idle.barrier() or seat != self.idle.seat_changes or not self.idle.idle:
                raise ValueError("Seat activity detected before the permission request")
            self._open()
            self.deadline = time.monotonic() + PORTAL_TTL
            self._timer = threading.Timer(PORTAL_TTL, self.close)
            self._timer.daemon = True
            self._timer.start()
        except BaseException:
            self.close()
            raise

    def _lock_changed(self, active: object) -> None:
        if active:
            self._invalid = True

    def _lost(self, *_: object) -> None:
        self._invalid = True

    def _check_lock(self) -> None:
        import dbus

        if (
            self._bus.get_name_owner(_KWIN) != self.owner
            or self._bus.get_name_owner(_LOCKER) != self.owner
        ):
            raise ValueError("Cannot prove the active compositor and lock service")
        value = self._bus.call_blocking(
            self.owner,
            "/ScreenSaver",
            _LOCKER,
            "GetActive",
            "",
            (),
            timeout=0.6,
        )
        if not isinstance(value, dbus.Boolean) or value:
            raise ValueError("The desktop is locked or lock status is unavailable")

    def _drain(self) -> None:
        # The stdio transport serializes calls. Pump queued signals even when
        # KWin lost and regained focus before the latest observation.
        for _ in range(256):
            if not self._context.iteration(False):
                break
        else:
            raise ValueError("Unable to drain pending desktop notifications")
        if self._invalid or self._closed:
            if not self._ready:
                raise ValueError("Desktop permission denied, closed or interrupted")
            raise ValueError("Foreground grant lost focus, locked or was revoked")

    def _wait(self, complete: Any, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            self._drain()
            if complete():
                return
            if time.monotonic() >= deadline:
                raise ValueError("Desktop authorization or observation timed out")
            time.sleep(0.01)

    def _request(self, method: str, *params: Any, **extra: Any) -> dict:
        import dbus

        token = "k" + secrets.token_hex(12)
        path = f"{_DESKTOP}/request/{self._connection}/{token}"
        replies = []

        def response(code, results, sender=None):
            if sender == self._portal_owner:
                replies.append((code, results))

        match = self._bus.add_signal_receiver(
            response,
            signal_name="Response",
            dbus_interface=_REQUEST,
            path=path,
            bus_name=self._portal_owner,
            sender_keyword="sender",
        )
        try:
            options = dbus.Dictionary({"handle_token": token, **extra}, signature="sv")
            handle = getattr(self._remote, method)(*params, options, timeout=3)
            if handle != path:
                raise ValueError("Unexpected desktop portal request identity")
            self._wait(lambda: bool(replies), 35 if method == "Start" else 5)
            if len(replies) != 1 or replies[0][0] != 0:
                raise ValueError("Remote Desktop permission denied or cancelled")
            return replies[0][1]
        finally:
            match.remove()
            if not replies:
                with contextlib.suppress(Exception):
                    self._bus.call_blocking(
                        self._portal_owner,
                        path,
                        _REQUEST,
                        "Close",
                        "",
                        (),
                        timeout=1,
                    )

    def _open(self) -> None:
        import dbus

        # Register this private peer before the first portal call. Registration
        # supplies a display name, never a permission or a reusable token.
        self._portal_owner = self._bus.activate_name_owner(_PORTAL)
        if _has_desktop_entry():
            try:
                self._bus.call_blocking(
                    self._portal_owner,
                    _DESKTOP,
                    _REGISTRY,
                    "Register",
                    "sa{sv}",
                    (_APP_ID, dbus.Dictionary({}, signature="sv")),
                    timeout=3,
                )
            except Exception as exc:
                raise ValueError("Cannot identify KWin MCP to the desktop portal") from exc
        version = self._bus.call_blocking(
            self._portal_owner,
            _DESKTOP,
            "org.freedesktop.DBus.Properties",
            "Get",
            "ss",
            (_REMOTE, "version"),
            timeout=5,
        )
        if int(version) < 2 or self._bus.get_name_owner(_PORTAL) != self._portal_owner:
            raise ValueError("Remote Desktop portal with ConnectToEIS is required")
        self._remote = dbus.Interface(
            self._bus.get_object(self._portal_owner, _DESKTOP, introspect=False),
            _REMOTE,
        )
        token = "k" + secrets.token_hex(12)
        expected = f"{_DESKTOP}/session/{self._connection}/{token}"
        self._bus.add_signal_receiver(
            self._lost,
            signal_name="Closed",
            dbus_interface=_SESSION,
            path=expected,
            bus_name=self._portal_owner,
        )
        created = self._request("CreateSession", session_handle_token=token)
        if created.get("session_handle") != expected:
            raise ValueError("Unexpected desktop portal session identity")
        self._session = expected
        session = dbus.ObjectPath(expected)
        self._request(
            "SelectDevices", session, types=dbus.UInt32(_DEVICES), persist_mode=dbus.UInt32(0)
        )
        self._check_lock()
        granted = self._request("Start", session, "")
        if (
            granted.get("devices") != _DEVICES
            or granted.get("streams")
            or granted.get("clipboard_enabled")
            or granted.get("restore_token")
        ):
            raise ValueError("Portal did not grant exactly keyboard and pointer input")
        self._check_lock()
        self._drain()
        fd = self._remote.ConnectToEIS(session, dbus.Dictionary({}, signature="sv"), timeout=3)
        self.sender = PortalInput(fd.take())

    def arm(self) -> None:
        import dbus
        import dbus.service

        grant = self

        class Watch(dbus.service.Object):
            @dbus.service.method(
                _WATCH_INTERFACE,
                in_signature="s",
                out_signature="",
                sender_keyword="sender",
            )
            def Event(self, event: str, sender: str = "") -> None:  # noqa: N802
                if sender == grant.owner:
                    if event == "ready":
                        grant._ready = True
                    else:
                        grant._lost()

        self._receiver = Watch(self._bus, _WATCH_PATH)
        # Consent may itself involve input and new devices. From here on,
        # unsolicited activity invalidates the whole grant, even if the next
        # request is a fresh inspection with the same pointer and active UUID.
        self._epoch = self.idle.barrier()
        self._seat = self.idle.seat_changes
        self._watch = "kwin-mcp-focus-" + secrets.token_hex(12)
        self._scripting = dbus.Interface(
            self._bus.get_object(self.owner, "/Scripting", introspect=False),
            "org.kde.kwin.Scripting",
        )
        with tempfile.TemporaryDirectory(prefix="kwin-mcp-focus-") as folder:
            path = Path(folder) / "watch.js"
            path.write_text(
                _watch_script(
                    self.owner,
                    self._bus.get_unique_name(),
                    self._watch,
                    self.target["window_id"],
                )
            )
            number = int(self._scripting.loadScript(str(path), self._watch, timeout=1))
            if number < 0:
                raise ValueError("KWin refused the focus guard")
            self._bus.call_blocking(
                self.owner,
                f"/Scripting/Script{number}",
                "org.kde.kwin.Script",
                "run",
                "",
                (),
                timeout=1,
            )
            self._wait(lambda: self._ready, 1.0)
        self.check()

    def check(self, *, sent_frame: bool = False) -> int:
        """Call with lock held. Fail closed on loss of any observer or sender."""
        if self._closed or not self._ready or time.monotonic() >= self.deadline:
            raise ValueError("Expired or inactive live permission")
        self.sender.sync()
        self._check_lock()
        if self._bus.get_name_owner(
            _PORTAL
        ) != self._portal_owner or not self._scripting.isScriptLoaded(self._watch, timeout=0.5):
            raise ValueError("Desktop portal or focus guard changed")
        epoch = self.idle.barrier()
        self._drain()
        if self._seat != self.idle.seat_changes or not 0 <= epoch - self._epoch <= int(sent_frame):
            self._invalid = True
            raise ValueError("Unexpected seat activity or device change")
        self._epoch = epoch
        if time.monotonic() >= self.deadline:
            raise ValueError("Expired live permission")
        return epoch

    def close(self) -> None:
        with self.lock:
            if self._closed:
                return
            self._closed = True
            if self._timer:
                self._timer.cancel()
            if hasattr(self, "sender"):
                with contextlib.suppress(Exception):
                    self.sender.close()
            if self._session:
                with contextlib.suppress(Exception):
                    self._bus.call_blocking(
                        self._portal_owner,
                        self._session,
                        _SESSION,
                        "Close",
                        "",
                        (),
                        timeout=1,
                    )
            if self._watch:
                with contextlib.suppress(Exception):
                    self._scripting.unloadScript(self._watch, timeout=1)
            if self._receiver is not None:
                with contextlib.suppress(Exception):
                    self._receiver.remove_from_connection()
            if hasattr(self, "idle"):
                self.idle.close()
            self._bus.close()
