from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from typing import TypedDict
from unittest import mock

import test_input  # noqa: F401

from kwin_mcp import text_edit
from kwin_mcp.core import AutomationEngine, SessionType

ORIGINAL = "left 😀e\u0301 right"
START = 5
END = 8
SPAN = "😀e\u0301"
IDENTITY = ["bus", ":1.8", ["/app", "/window", "/entry"], "text"]


class Target(TypedDict):
    app_pid: int
    window_title: str
    element_name: str


TARGET: Target = {"app_pid": 25, "window_title": "Fixture", "element_name": "Editor"}


class BoundsTests(unittest.TestCase):
    def test_range_is_nonempty_half_open_and_measured_in_code_points(self) -> None:
        self.assertTrue(text_edit.valid_range(START, END, SPAN))
        for start, end, expected in (
            (True, 2, "a"),
            (0, 1.0, "a"),
            (3, 1, ""),
            (1, 1, ""),
            (-1, 1, "ab"),
            (0, 1025, "a" * 1025),
            (0, 1, "a\u0301"),
        ):
            with self.subTest(start=start, end=end):
                self.assertFalse(text_edit.valid_range(start, end, expected))

    def test_replacement_can_shorten_but_cannot_grow_or_use_controls(self) -> None:
        for value in ("X", "🌱o\u0301", ""):
            self.assertTrue(text_edit.valid_edit("replace", START, END, SPAN, value))
        for value in (SPAN, "abcd", "a\x00", "a\n", "\ud800", "\u2028", None):
            with self.subTest(value=value):
                self.assertFalse(text_edit.valid_edit("replace", START, END, SPAN, value))

    def test_target_requires_pid_and_bounded_exact_names(self) -> None:
        self.assertTrue(text_edit.valid_target(dict(TARGET)))
        for change in (
            {"app_pid": True},
            {"app_pid": -1},
            {"window_title": ""},
            {"element_name": "x" * 161},
        ):
            self.assertFalse(text_edit.valid_target({**TARGET, **change}))

    @mock.patch.object(text_edit.time, "monotonic")
    def test_handle_expiry_eviction_session_scope_and_consumption(self, clock) -> None:
        store = text_edit.TextEditHandles()
        session = object()
        clock.return_value = 1
        tokens = [store.issue(session, dict(TARGET), {}) for _ in range(5)]
        self.assertIsNone(store.take(session, tokens[0]))
        self.assertEqual(store.take(session, tokens[1]), (TARGET, {}))
        self.assertIsNone(store.take(session, tokens[1]))
        self.assertIsNone(store.take(object(), tokens[2]))
        token = store.issue(session, dict(TARGET), {})
        clock.return_value = 31
        self.assertIsNone(store.take(session, token))

    def test_count_mismatch_and_private_state_block_text_read(self) -> None:
        node = mock.Mock()
        atspi = mock.Mock()
        for role, states in (
            ("password text", text_edit.WRITABLE),
            ("text", text_edit.WRITABLE | {"protected"}),
            ("text", text_edit.WRITABLE | {"read-only"}),
            ("text", text_edit.WRITABLE - {"editable"}),
            ("text", text_edit.WRITABLE - {"enabled"}),
        ):
            with (
                self.subTest(role=role, states=states),
                self.assertRaises(text_edit.UnsupportedTextError),
            ):
                text_edit.TextEntry.from_node(node, role, set(states), atspi)
        node.get_text_iface.assert_not_called()
        atspi.Text.get_character_count.return_value = 1025
        entry = text_edit.TextEntry.from_node(node, "text", set(text_edit.WRITABLE), atspi)
        with self.assertRaises(text_edit.UnsupportedTextError):
            entry.read()
        atspi.Text.get_text.assert_not_called()
        atspi.Text.get_character_count.return_value = len(ORIGINAL) + 1  # UTF-16 units
        atspi.Text.get_text.return_value = ORIGINAL
        with self.assertRaises(text_edit.UnsupportedTextError):
            entry.read()


class WorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.value = ORIGINAL
        self.text = mock.Mock()
        self.editable = mock.Mock()
        self.text.get_text.side_effect = lambda _iface, start, end: self.value[start:end]
        self.text.get_character_count.side_effect = lambda _iface: len(self.value)
        self.text.get_n_selections.return_value = 0

        def replace(_iface: object, value: str) -> bool:
            self.value = value
            return True

        self.editable.set_text_contents.side_effect = replace
        api = SimpleNamespace(Text=self.text, EditableText=self.editable)
        self.entry = text_edit.TextEntry(object(), object(), api)
        self.resolve = self.enterContext(
            mock.patch.object(text_edit, "_resolve_entry", return_value=(self.entry, IDENTITY))
        )
        self.lock = self.enterContext(mock.patch.object(text_edit, "_require_unlocked"))
        session = mock.Mock()
        session.get_object.return_value.GetAddress.return_value = "unix:path=/test"
        self.enterContext(mock.patch("dbus.SessionBus", return_value=session, create=True))
        self.enterContext(mock.patch("dbus.bus.BusConnection", create=True))
        self.request = {
            "operation": "replace",
            "target": TARGET,
            "observation": {"identity": IDENTITY, "digest": text_edit.fingerprint(ORIGINAL)},
            "start": START,
            "end": END,
            "expected": SPAN,
            "replacement": "🌱",
        }

    def edit(self, **overrides) -> dict:
        return text_edit.run_text_edit({**self.request, **overrides}, None)

    def test_replace_preserves_full_neighbors_with_one_native_mutation(self) -> None:
        self.assertEqual(self.edit()["status"], "verified")
        self.editable.set_text_contents.assert_called_once_with(
            self.entry.editable_iface, "left 🌱 right"
        )

    def test_strict_provider_selection_is_read_and_revalidated(self) -> None:
        self.assertFalse(self.edit(require_selection=True)["dispatched"])
        self.text.get_n_selections.return_value = 1
        self.text.get_selection.return_value = SimpleNamespace(start_offset=START, end_offset=END)
        observed = self.edit(operation="inspect", require_selection=True)
        self.assertEqual(observed["selection"], [START, END])
        self.text.get_selection.return_value = SimpleNamespace(
            start_offset=START, end_offset=END + 1
        )
        self.assertFalse(self.edit(require_selection=True)["dispatched"])
        self.editable.set_text_contents.assert_not_called()
        self.text.get_selection.return_value = SimpleNamespace(start_offset=START, end_offset=END)
        self.assertTrue(self.edit(require_selection=True)["verified"])

    def test_stale_neighbor_fails_even_when_requested_span_still_matches(self) -> None:
        self.value = "LEFT 😀e\u0301 right"
        self.assertEqual(self.edit()["status"], "refused")
        self.editable.set_text_contents.assert_not_called()

    def test_same_length_but_wrong_expected_text_fails(self) -> None:
        self.assertFalse(self.edit(expected="xyz")["dispatched"])
        self.editable.set_text_contents.assert_not_called()

    def test_changed_identity_on_final_recheck_prevents_dispatch(self) -> None:
        self.resolve.side_effect = [
            (self.entry, IDENTITY),
            (self.entry, [*IDENTITY, "changed"]),
        ]
        self.assertFalse(self.edit()["dispatched"])
        self.editable.set_text_contents.assert_not_called()

    def test_observed_lock_prevents_any_provider_read(self) -> None:
        self.lock.side_effect = text_edit.UnsupportedTextError("Screen is locked")
        self.assertFalse(self.edit()["dispatched"])
        self.resolve.assert_not_called()

    def test_selection_replaces_existing_range_and_checks_full_readback(self) -> None:
        self.text.get_n_selections.return_value = 1
        self.text.get_selection.return_value = SimpleNamespace(start_offset=START, end_offset=END)
        self.assertEqual(self.edit(operation="select", replacement=None)["status"], "verified")
        self.text.set_selection.assert_called_once_with(self.entry.text_iface, 0, START, END)
        self.text.add_selection.assert_not_called()
        self.editable.set_text_contents.assert_not_called()

    def test_provider_changes_neighbor_cannot_verify_success(self) -> None:
        def rewrite(_iface: object, _value: str) -> bool:
            self.value = "left 🌱 wrong"
            return True

        self.editable.set_text_contents.side_effect = rewrite
        result = self.edit()
        self.assertEqual(result["status"], "unverified")
        self.assertIs(result["dispatched"], True)
        self.editable.set_text_contents.assert_called_once()

    def test_provider_exception_after_dispatch_has_unknown_effect(self) -> None:
        self.editable.set_text_contents.side_effect = TimeoutError
        result = self.edit()
        self.assertEqual(result["status"], "unverified")
        self.assertIsNone(result["dispatched"])
        self.editable.set_text_contents.assert_called_once()


class RegisteredTextWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.value = "A🧪|old|Z"
        self.text = mock.Mock()
        self.editable = mock.Mock()
        self.text.get_character_count.side_effect = lambda _: (
            len(self.value.encode("utf-16-le")) // 2
        )
        self.text.get_text.side_effect = lambda _, start, end: self.value.encode("utf-16-le")[
            2 * start : 2 * end
        ].decode("utf-16-le")
        self.text.get_n_selections.return_value = 1
        self.text.get_selection.return_value = SimpleNamespace(start_offset=4, end_offset=7)
        api = SimpleNamespace(Text=self.text, EditableText=self.editable)
        entry = text_edit.TextEntry(object(), object(), api, utf16=True)
        self.resolve = mock.Mock(return_value=(entry, IDENTITY))
        self.authorize = mock.Mock(return_value=True)

        def set_contents(_, value):
            self.value = value
            self.text.get_n_selections.return_value = 0
            return True

        self.editable.set_text_contents.side_effect = set_contents
        self.request = {
            "operation": "replace",
            "target": {"binding": {"window_id": "fixture"}, "element": {}},
            "observation": {
                "identity": IDENTITY,
                "digest": text_edit.fingerprint(self.value),
                "expires_at": text_edit.time.monotonic() + 30,
            },
            "start": 3,
            "end": 6,
            "expected": "old",
            "replacement": "e\u0301🧪 longer",
        }

    def edit(self, **overrides) -> dict:
        return text_edit.run_registered_text(
            {**self.request, **overrides}, self.resolve, self.authorize
        )

    def test_exact_replacement_checks_utf16_range_and_uses_one_native_mutation(self) -> None:
        self.assertEqual(self.edit()["status"], "verified")
        self.assertIn(mock.call(mock.ANY, 4, 7), self.text.get_text.call_args_list)
        self.editable.set_text_contents.assert_called_once_with(mock.ANY, "A🧪|e\u0301🧪 longer|Z")
        self.editable.insert_text.assert_not_called()
        self.editable.delete_text.assert_not_called()

    def test_wrong_selected_range_and_a_split_surrogate_refuse_before_dispatch(self) -> None:
        for start, end in ((4, 6), (2, 7)):
            with self.subTest(start=start, end=end):
                self.text.get_selection.return_value = SimpleNamespace(
                    start_offset=start, end_offset=end
                )
                self.assertIs(self.edit()["dispatched"], False)
        self.editable.set_text_contents.assert_not_called()

    def test_lock_change_before_dispatch_refuses(self) -> None:
        self.authorize.return_value = False
        self.assertIs(self.edit()["dispatched"], False)
        self.editable.set_text_contents.assert_not_called()

    def test_binding_change_after_dispatch_reports_unverified_effect(self) -> None:
        self.authorize.side_effect = [True, False]
        result = self.edit()
        self.assertEqual(result["status"], "unverified")
        self.assertIs(result["dispatched"], True)


class EntryPointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = AutomationEngine()
        self.info = SimpleNamespace(
            session_type=SessionType.VIRTUAL,
            dbus_address="unix:path=/test",
            atspi_bus_address="unix:path=/test-a11y",
            wayland_socket="test",
            home_dir=None,
        )
        self.engine._session = mock.Mock(info=self.info, is_running=True)
        self.worker = self.enterContext(mock.patch.object(self.engine, "_run_atspi"))

    def test_exact_id_or_live_session_fails_before_starting_worker(self) -> None:
        self.assertFalse(
            json.loads(self.engine.semantic_text("inspect", **TARGET, window_id="exact"))[
                "dispatched"
            ]
        )
        self.info.session_type = SessionType.LIVE
        self.assertFalse(json.loads(self.engine.semantic_text("inspect", **TARGET))["dispatched"])
        self.worker.assert_not_called()

    def test_missing_selected_session_bus_fails_closed(self) -> None:
        self.info.dbus_address = ""
        self.assertFalse(json.loads(self.engine.semantic_text("inspect", **TARGET))["dispatched"])
        self.worker.assert_not_called()

    def test_worker_crash_consumes_handle_and_never_retries(self) -> None:
        self.worker.side_effect = [
            {
                "ok": True,
                "result": json.dumps({"status": "ok", "text": ORIGINAL, "_identity": IDENTITY}),
            },
            RuntimeError("Worker timed out"),
        ]

        def replace(handle: str) -> dict:
            return json.loads(
                self.engine.semantic_text(
                    "replace", handle=handle, start=START, end=END, expected=SPAN, replacement="X"
                )
            )

        with mock.patch.dict("os.environ", {"AT_SPI_BUS_ADDRESS": "different"}):
            receipt = json.loads(self.engine.semantic_text("inspect", **TARGET))
            first = replace(receipt["handle"])
            second = replace(receipt["handle"])
        self.assertEqual(first["status"], "unverified")
        self.assertIsNone(first["dispatched"])
        self.assertFalse(second["dispatched"])
        self.assertEqual(self.worker.call_count, 2)
        for call in self.worker.call_args_list:
            self.assertFalse(call.kwargs["retry"])
            self.assertNotIn("AT_SPI_BUS_ADDRESS", call.kwargs["session_env"])
