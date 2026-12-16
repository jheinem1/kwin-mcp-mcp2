"""Fixture implementation of the RemoteDesktop backend on a disposable VM bus.

This is not a mock inside kwin-mcp. The stock XDG portal owns all application
requests. Only the conformance runner's sibling virtual compositor and its
specific test client's one-use ticket can receive test input. Never install.
"""

from __future__ import annotations

import os
import socket
import struct
import sys
from pathlib import Path

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

FRONTEND = "org.freedesktop.portal.Desktop"
BACKEND = "org.freedesktop.impl.portal.RemoteDesktop"
KWIN = "org.kde.KWin"
REMOTE = KWIN + ".EIS.RemoteDesktop"


def require(ok):
    if not ok:
        raise PermissionError("Requires the private conformance runner and a matching test session")


def parent(pid):
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])


def argv(pid):
    return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")


def process(name):
    return int(
        bus.call_blocking(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            "s",
            (name,),
            timeout=1,
        )
    )


def private_compositor():
    require(bus.get_name_owner(KWIN) == owner and process(owner) == kwin)
    require(parent(kwin) == os.getppid() == runner)
    require(
        argv(kwin)[:4]
        == [b"/usr/bin/kwin_wayland", b"--virtual", b"--socket", b"wayland-conformance"]
    )
    require(bus.get_name_owner("org.freedesktop.ScreenSaver") == owner)


def test_client(sender, session):
    private_compositor()
    require(bus.get_name_owner(FRONTEND) == sender)
    frontend = process(sender)
    require(frontend == int((run / "portal.pid").read_text()) and parent(frontend) == runner)
    require(session.startswith("/org/freedesktop/portal/desktop/session/"))
    pid = process(":" + session.split("/")[-2].replace("_", "."))
    require(pid == int((run / "client.pid").read_text()))
    require(parent(parent(pid)) == runner and b"--agent" in argv(pid))
    return pid


class Session(dbus.service.Object):
    def __init__(self, path):
        super().__init__(bus, path)
        self.cookie = None
        self.stage = "created"

    @dbus.service.method("org.freedesktop.impl.portal.Session", in_signature="", out_signature="")
    def Close(self):  # noqa: N802
        print("CLOSED", self.cookie, flush=True)
        if self.cookie is not None:
            endpoint.disconnect(self.cookie, timeout=2)
        self.stage = "closed"
        self.remove_from_connection()


class Controller(dbus.service.Object):
    @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):  # noqa: N802
        if interface == BACKEND:
            return {"AvailableDeviceTypes": dbus.UInt32(3), "version": dbus.UInt32(2)}
        return {}

    @dbus.service.method(
        BACKEND, in_signature="oosa{sv}", out_signature="ua{sv}", sender_keyword="sender"
    )
    def CreateSession(self, handle, session, app, opts, sender=None):  # noqa: N802
        print("CREATE", test_client(sender, session), "app", str(app), flush=True)
        require(session not in sessions)
        sessions[session] = Session(session)
        return 0, {"session": str(session)}

    @dbus.service.method(
        BACKEND, in_signature="oosa{sv}", out_signature="ua{sv}", sender_keyword="sender"
    )
    def SelectDevices(self, handle, session, app, opts, sender=None):  # noqa: N802
        test_client(sender, session)
        require(sessions[session].stage == "created")
        require(opts == {"types": 3, "persist_mode": 0})
        print("SELECT", opts, flush=True)
        sessions[session].stage = "selected"
        return 0, {}

    @dbus.service.method(
        BACKEND, in_signature="oossa{sv}", out_signature="ua{sv}", sender_keyword="sender"
    )
    def Start(self, handle, session, app, parent_window, opts, sender=None):  # noqa: N802
        client = test_client(sender, session)
        require(sessions[session].stage == "selected" and not parent_window)
        ticket = run / "permit-next"
        if not ticket.is_file() or ticket.read_text() != str(client):
            print("PRIVATE TEST DENIED", client, flush=True)
            return 1, {}
        ticket.unlink()
        print("PRIVATE TEST GRANT", client, flush=True)
        sessions[session].stage = "authorized"
        return 0, {"devices": dbus.UInt32(3)}

    @dbus.service.method(
        BACKEND, in_signature="osa{sv}", out_signature="h", sender_keyword="sender"
    )
    def ConnectToEIS(self, session, app, opts, sender=None):  # noqa: N802
        client = test_client(sender, session)
        require(sessions[session].stage == "authorized" and not opts)
        sessions[session].stage = "connected"
        fd, cookie = endpoint.connectToEIS(dbus.Int32(3), timeout=2)
        sessions[session].cookie = cookie
        print("PRIVATE TEST EIS", client, cookie, flush=True)
        return fd


if __name__ == "__main__":
    require(Path("/sys/class/dmi/id/product_name").read_text().startswith("Standard PC (Q35"))
    run = Path(os.environ["XDG_RUNTIME_DIR"]).resolve()
    require(run.parent == Path("/tmp") and run.name.startswith("kwin-mcp-conformance-"))
    require(run.stat().st_uid == os.getuid() and not run.stat().st_mode & 0o077)
    require(os.environ["WAYLAND_DISPLAY"] == "wayland-conformance")
    runner = os.getppid()
    kwin = int(sys.argv[1])
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    owner = bus.get_name_owner(KWIN)
    private_compositor()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        probe.connect(str(run / "wayland-conformance"))
        creds = probe.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        require(struct.unpack("=iII", creds)[:2] == (kwin, os.getuid()))
    require(not bus.name_has_owner(FRONTEND))
    name = dbus.service.BusName(
        "org.freedesktop.impl.portal.desktop.Conformance", bus, do_not_queue=True
    )
    endpoint = dbus.Interface(
        bus.get_object(owner, "/org/kde/KWin/EIS/RemoteDesktop", introspect=False), REMOTE
    )
    sessions = {}
    controller = Controller(bus, "/org/freedesktop/portal/desktop")
    (run / "backend-ready").touch()
    GLib.MainLoop().run()
