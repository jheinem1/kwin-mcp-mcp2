"""Protocol tests for one-use portal requests, EIS and the Wayland idle observer."""

from __future__ import annotations

import io
import os
import struct
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import dbus
import test_input  # noqa: F401

from kwin_mcp import input as devices
from kwin_mcp import portal, portal_input, seat_idle


class PortalIdentityTests(unittest.TestCase):
    def test_optional_entry_must_match_and_respect_user_precedence(self):
        with TemporaryDirectory() as tmp:
            user, system = Path(tmp) / "user", Path(tmp) / "system"
            glib = Mock()
            glib.get_user_data_dir.return_value = str(user)
            glib.get_system_data_dirs.return_value = [str(system)]
            repo = SimpleNamespace(GLib=glib)
            with patch.dict(sys.modules, {"gi.repository": repo}):
                self.assertFalse(portal._has_desktop_entry())
                name = "io.github.jheinem1.KWinMCP.desktop"
                entry = system / "applications" / name
                entry.parent.mkdir(parents=True)
                contents = portal.files("kwin_mcp").joinpath(name).read_bytes()
                self.assertIn(b"Name=KWin MCP\n", contents)
                self.assertIn(b"NoDisplay=true\n", contents)
                self.assertNotIn(b"X-KDE-", contents)
                entry.write_bytes(contents)
                self.assertTrue(portal._has_desktop_entry())
                override = user / "applications" / name
                override.parent.mkdir(parents=True)
                override.write_bytes(contents.replace(b"KWin MCP", b"Another!"))
                with self.assertRaisesRegex(ValueError, "desktop entry differs"):
                    portal._has_desktop_entry()


class PortalTests(unittest.TestCase):
    def setUp(self):
        self.bus = Mock()
        self.bus.activate_name_owner.return_value = ":1.41"
        self.desktop_entry = self.enterContext(
            patch.object(portal, "_has_desktop_entry", return_value=False)
        )
        self.grant = portal.RemoteDesktop.__new__(portal.RemoteDesktop)
        self.grant._closed = False
        self.grant._invalid = False
        self.grant._ready = False
        self.grant._bus = self.bus
        self.grant._portal_owner = ":1.41"
        self.grant.owner = ":1.15"
        self.grant._connection = "1_57"
        self.grant._remote = Mock()
        self.grant._context = Mock()
        self.grant._context.iteration.return_value = False
        self.grant._session = ""
        self.grant.lock = threading.RLock()
        self.enterContext(patch("kwin_mcp.portal.secrets.token_hex", return_value="one"))
        self.enterContext(
            patch.object(dbus, "Dictionary", lambda d=None, **_: d or {}, create=True)
        )
        self.enterContext(patch.object(dbus, "UInt32", int, create=True))
        self.enterContext(patch.object(dbus, "ObjectPath", str, create=True))
        self.enterContext(patch.object(dbus, "Boolean", bool, create=True))
        self.enterContext(
            patch.object(dbus, "Interface", return_value=self.grant._remote, create=True)
        )

    def test_start_must_have_matching_request_and_unique_sender(self):
        def request(*args, timeout):
            self.assertEqual(timeout, 3)
            recv = self.bus.add_signal_receiver.call_args
            self.assertEqual(
                recv.kwargs["path"], "/org/freedesktop/portal/desktop/request/1_57/kone"
            )
            self.assertEqual(recv.kwargs["bus_name"], ":1.41")
            self.assertEqual(args[-1], {"handle_token": "kone"})
            recv.args[0](0, {"devices": 7}, sender=":1.42")
            recv.args[0](0, {"devices": 3}, sender=":1.41")
            return recv.kwargs["path"]

        self.grant._remote.Start.side_effect = request
        self.assertEqual(self.grant._request("Start", "/test", ""), {"devices": 3})
        self.bus.add_signal_receiver.return_value.remove.assert_called_once()

    def test_wrong_handle_or_timeout_cancels_only_our_request(self):
        for handle in ("/wrong", "/org/freedesktop/portal/desktop/request/1_57/kone"):
            self.grant._remote.Start.return_value = handle
            with (
                patch.object(self.grant, "_wait", side_effect=ValueError),
                self.assertRaises(ValueError),
            ):
                self.grant._request("Start", "/test", "")
            self.bus.call_blocking.assert_called_with(
                ":1.41",
                "/org/freedesktop/portal/desktop/request/1_57/kone",
                "org.freedesktop.portal.Request",
                "Close",
                "",
                (),
                timeout=1,
            )
            self.grant._remote.ConnectToEIS.assert_not_called()

    def open(self, granted, handle=None):
        self.bus.call_blocking.return_value = 2
        self.bus.get_name_owner.return_value = ":1.41"
        self.grant._check_lock = Mock()
        self.grant._request = Mock(
            side_effect=[
                {"session_handle": handle or "/org/freedesktop/portal/desktop/session/1_57/kone"},
                {},
                granted,
            ]
        )
        self.grant._open()

    def test_only_portal_fd_and_ephemeral_pointer_and_keyboard(self):
        self.grant._remote.ConnectToEIS.return_value.take.return_value = 72
        with patch.object(portal, "PortalInput") as sender:
            self.open({"devices": 3})
            sender.assert_called_once_with(72)
        self.assertEqual(
            self.grant._request.call_args_list,
            [
                call("CreateSession", session_handle_token="kone"),
                call("SelectDevices", self.grant._session, types=3, persist_mode=0),
                call("Start", self.grant._session, ""),
            ],
        )
        self.grant._remote.ConnectToEIS.assert_called_once_with(self.grant._session, {}, timeout=3)
        self.grant._check_lock.assert_called()
        self.assertEqual(self.bus.call_blocking.call_count, 1)

    def test_named_peer_registers_before_any_portal_call(self):
        self.desktop_entry.return_value = True
        with patch.object(portal, "PortalInput"):
            self.open({"devices": 3})
        register, version = self.bus.call_blocking.call_args_list
        self.assertEqual(
            register,
            call(
                ":1.41",
                "/org/freedesktop/portal/desktop",
                "org.freedesktop.host.portal.Registry",
                "Register",
                "sa{sv}",
                ("io.github.jheinem1.KWinMCP", {}),
                timeout=3,
            ),
        )
        self.assertEqual(version.args[0], ":1.41")
        self.assertEqual(version.args[3], "Get")

    def test_failed_registration_does_not_retry_anonymously(self):
        self.desktop_entry.return_value = True
        self.bus.call_blocking.side_effect = RuntimeError("denied")
        with self.assertRaisesRegex(ValueError, "Cannot identify KWin MCP"):
            self.open({"devices": 3})
        self.bus.call_blocking.assert_called_once()
        self.grant._request.assert_not_called()

    def test_restarted_portal_does_not_inherit_identity(self):
        self.desktop_entry.return_value = True
        self.bus.activate_name_owner.return_value = ":1.40"
        with self.assertRaises(ValueError):
            self.open({"devices": 3})
        self.grant._request.assert_not_called()

    def test_overbroad_partial_or_persistent_grants_are_rejected(self):
        for results in (
            {},
            {"devices": 1},
            {"devices": 2},
            {"devices": 7},
            {"devices": 3, "restore_token": "persistent"},
            {"devices": 3, "clipboard_enabled": True},
            {"devices": 3, "streams": [1]},
        ):
            with self.subTest(results=results), self.assertRaises(ValueError):
                self.open(results)
        with self.assertRaises(ValueError):
            self.open({"devices": 3}, handle="/other")
        self.grant._remote.ConnectToEIS.assert_not_called()

    def test_unavailable_locked_or_displaced_locker_fails(self):
        self.bus.get_name_owner.return_value = self.grant.owner
        for status in (None, 0, "false", True):
            self.bus.call_blocking.return_value = status
            with self.assertRaises(ValueError):
                self.grant._check_lock()
        self.bus.call_blocking.return_value = False
        self.grant._check_lock()
        self.bus.get_name_owner.side_effect = [self.grant.owner, ":1.4"]
        with self.assertRaises(ValueError):
            self.grant._check_lock()

    def test_short_lock_even_if_already_unlocked_and_focus_loss_are_sticky(self):
        self.grant._ready = True
        self.grant._lock_changed(True)
        self.grant._lock_changed(False)
        with self.assertRaises(ValueError):
            self.grant._drain()
        self.grant._invalid = False
        self.grant._lost()
        with self.assertRaises(ValueError):
            self.grant._drain()

    def test_timer_releases_our_devices_before_the_session_once(self):
        observed = Mock()
        self.grant.sender = observed.sender
        self.grant.idle = observed.idle
        self.grant._scripting = observed.scripting
        self.grant._watch = "private-watch"
        self.grant._receiver = observed.receiver
        self.grant._session = "/test"
        self.grant._bus = observed.bus
        self.grant._timer = Mock()
        self.grant.close()
        self.grant.close()
        self.assertEqual(
            observed.mock_calls,
            [
                call.sender.close(),
                call.bus.call_blocking(
                    ":1.41", "/test", "org.freedesktop.portal.Session", "Close", "", (), timeout=1
                ),
                call.scripting.unloadScript("private-watch", timeout=1),
                call.receiver.remove_from_connection(),
                call.idle.close(),
                call.bus.close(),
            ],
        )
        with self.assertRaises(ValueError):
            self.grant.check()

    def test_expired_portal_does_not_touch_devices(self):
        self.grant.deadline = time.monotonic() - 1
        self.grant._ready = True
        self.grant.sender = Mock()
        with self.assertRaises(ValueError):
            self.grant.check()
        self.grant.sender.sync.assert_not_called()

    def test_only_our_input_can_advance_the_activity_counter(self):
        grant = self.grant
        grant._ready = True
        grant._epoch = grant._seat = 1
        grant.deadline = time.monotonic() + 10
        grant.sender = Mock()
        grant._check_lock = Mock()
        grant._scripting = Mock()
        grant._watch = "focus"
        grant.idle = Mock(seat_changes=1)
        self.bus.get_name_owner.return_value = grant._portal_owner
        grant.idle.barrier.return_value = 2
        self.assertEqual(grant.check(sent_frame=True), 2)
        self.assertEqual(grant.check(), 2)
        for epoch, seat, sent in ((3, 1, False), (4, 1, True), (2, 2, True)):
            grant._invalid = False
            grant.idle.seat_changes = seat
            grant.idle.barrier.return_value = epoch
            with self.subTest(epoch=epoch, seat=seat), self.assertRaises(ValueError):
                grant.check(sent_frame=sent)
            self.assertTrue(grant._invalid)
            self.assertEqual(grant._epoch, 2)


class PortalDeviceTests(unittest.TestCase):
    def setUp(self):
        # An implicit mock probes the lazy proxy and loads libei on a bare runner.
        self.lib = Mock()
        self.enterContext(patch.object(portal_input, "_libei", self.lib))
        self.enterContext(patch.object(devices, "_libei", self.lib))
        self.sender = portal_input.PortalInput.__new__(portal_input.PortalInput)
        self.sender._init_devices()
        self.sender._keyboard = 7
        self.sender._pointer = 8
        self.sender._text_device = 9
        self.sender._ready_devices = {7, 8, 9}
        self.sender._invalid = False

    def test_portal_construction_never_calls_direct_setup(self):
        with (
            patch.object(portal_input, "_configure"),
            patch.object(devices.EISClient, "_setup") as direct,
            patch.object(devices.EISClient, "_connect_fd") as connect,
            patch.object(portal_input.PortalInput, "sync"),
        ):
            sender = portal_input.PortalInput(45)
            direct.assert_not_called()
            connect.assert_called_once_with(45)
            self.assertNotIn(devices._EI_CAP_TOUCH, sender._capabilities)
            self.assertNotIn(devices._EI_CAP_POINTER, sender._capabilities)

    def test_utf8_dispatch_is_one_event_without_keys_or_paste(self):
        self.sender.type_text("B🧪")
        self.lib.ei_device_text_utf8.assert_called_once_with(9, b"B\xf0\x9f\xa7\xaa")
        self.lib.ei_device_keyboard_key.assert_not_called()
        self.lib.ei_device_frame.assert_called_once()
        self.sender._ready_devices.discard(9)
        with self.assertRaises(ValueError):
            self.sender.type_text("test")
        self.lib.ei_device_text_utf8.assert_called_once()

    def test_chord_and_wheel_are_bounded_frames(self):
        self.sender.key("ctrl+l")
        self.assertEqual(
            self.lib.ei_device_keyboard_key.call_args_list,
            [call(7, 29, 1), call(7, 38, 1), call(7, 38, 0), call(7, 29, 0)],
        )
        self.lib.ei_device_frame.assert_called_once()
        self.sender.scroll(-3)
        self.lib.ei_device_scroll_discrete.assert_called_once_with(8, 0, -360)

    def test_device_replaced_while_button_held(self):
        self.sender.click_button("left", True)
        self.sender._invalid = True
        with self.assertRaises(RuntimeError):
            self.sender.click_button("left", False)
        self.lib.ei_device_button_button.assert_called_once_with(8, 272, 1)

    def test_interrupted_chord_unwinds_all_keys_on_the_original_device(self):
        for failure in (3, 4):
            with self.subTest(failure=failure):
                self.lib.reset_mock()
                self.sender._keyboard = 7
                send = self.lib.ei_device_keyboard_key

                def interrupt(*_, index=failure, key=send):
                    if key.call_count == index:
                        self.sender._keyboard = 77
                        raise RuntimeError("interrupted")

                send.side_effect = interrupt
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    self.sender.key("ctrl+shift+tab")
                self.assertEqual(
                    send.call_args_list,
                    [
                        call(7, 29, 1),
                        call(7, 42, 1),
                        call(7, 15, 1),
                        call(7, 15, 0),
                        call(7, 42, 0),
                        call(7, 29, 0),
                    ],
                )
                self.lib.ei_device_frame.assert_called_once()
                self.assertEqual(self.lib.ei_device_frame.call_args.args[0], 7)
                self.lib.ei_dispatch.assert_called_once()

    def test_keyboard_unavailable_before_chord(self):
        self.sender._ready_devices.discard(7)
        with self.assertRaises(RuntimeError):
            self.sender.key("ctrl+l")
        self.lib.ei_device_keyboard_key.assert_not_called()
        self.lib.ei_device_frame.assert_not_called()

    def test_match_names_count_coordinates_and_scale(self):
        self.lib.ei_device_has_capability.return_value = True
        self.lib.ei_device_get_region.side_effect = lambda _, index: 51 if not index else 0
        self.lib.ei_region_get_mapping_id.return_value = b"eDP-1"
        self.lib.ei_region_get_physical_scale.return_value = 1.25
        geo = {"x": 1000, "y": 12, "width": 1200, "height": 960}
        for k, v in geo.items():
            getattr(self.lib, "ei_region_get_" + k).return_value = v
        output = {"name": "eDP-1", "scale": 1.25, "geometry": geo}
        self.assertTrue(self.sender.matches_outputs([output]))
        for outputs in (
            [],
            [output, output],
            [dict(output, scale=1)],
            [dict(output, geometry=dict(geo, x=0))],
            [dict(output, name="DP-2")],
        ):
            self.assertFalse(self.sender.matches_outputs(outputs))

    def test_pause_or_held_modifier_blocks_synchronized_send(self):
        self.sender._ei = 1
        self.lib.ei_new_ping.return_value = 81
        self.sender._dispatch_events = Mock(side_effect=lambda: setattr(self.sender, "_pong", 81))
        self.sender._modifiers = 1
        with self.assertRaises(ValueError):
            self.sender.sync()
        self.sender._invalid = True
        with self.assertRaises(RuntimeError):
            self.sender.sync()
        self.lib.ei_device_keyboard_key.assert_not_called()


class SeatWireTests(unittest.TestCase):
    @staticmethod
    def message(obj, op, data=b""):
        return struct.pack("=II", obj, ((len(data) + 8) << 16) | op) + data

    def sync(self, number):
        return self.message(number, 0, struct.pack("=I", 1)) + self.message(
            1, 1, struct.pack("=I", number)
        )

    def connect(self, globals_, events, pid=89):
        self.sock = Mock()
        self.sock.getsockopt.return_value = struct.pack("=iII", pid, os.getuid(), os.getgid())
        packets = b""
        for i, (name, version) in enumerate(globals_):
            packets += self.message(
                2,
                0,
                struct.pack("=I", 100 + i) + seat_idle._string(name) + struct.pack("=I", version),
            )
        incoming = io.BytesIO(
            packets
            + self.sync(3)
            + self.message(3, 0, struct.pack("=I", 3))
            + self.message(5, 0)
            + self.sync(6)
            + events
        )
        self.sock.recv.side_effect = incoming.read
        with (
            patch.object(seat_idle.socket, "socket", return_value=self.sock),
            patch.object(seat_idle, "runtime_dir", return_value=seat_idle.Path("/run/test")),
            patch.object(seat_idle.Path, "lstat", return_value=SimpleNamespace(st_mode=0o140600)),
        ):
            return seat_idle.SeatIdle("wayland-qa", {89})

    def test_resume_and_reidle_in_a_single_read_is_still_activity(self):
        client = self.connect(
            [(b"wl_seat", 9), (b"ext_idle_notifier_v1", 2)],
            self.message(5, 1) + self.message(5, 0) + self.sync(6),
        )
        previous = client.epoch
        self.assertEqual(client.barrier(), previous + 1)
        self.assertTrue(client.idle)
        with self.assertRaises(ConnectionError):
            client.barrier()
        client.close()

    def test_wrong_peer_protocol_or_ambiguous_seat_cannot_arm(self):
        for globals_, pid in (
            ([], 34),
            ([], 89),
            ([(b"wl_seat", 4), (b"wl_seat", 2)], 89),
            ([(b"wl_seat", 9), (b"ext_idle_notifier_v1", 1)], 89),
        ):
            with self.assertRaises(ValueError):
                self.connect(globals_, b"", pid)
            self.sock.close.assert_called_once()

    def test_seat_removal_malformed_and_reordered_events_fail(self):
        for packet in (
            self.message(2, 1, struct.pack("=I", 100)),
            self.message(5, 0),
            struct.pack("=II", 5, 7 << 16),
            self.message(3, 1, b"bad!"),
        ):
            client = self.connect([(b"wl_seat", 7), (b"ext_idle_notifier_v1", 2)], packet)
            with self.assertRaises(ValueError):
                client.barrier()
            client.close()
