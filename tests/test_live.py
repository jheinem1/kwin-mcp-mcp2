"""Guards on the opt-in attached route. No D-Bus or actual desktop access."""

from __future__ import annotations

import copy
import io
import os
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import test_input  # noqa: F401
from PIL import Image, ImageDraw

from kwin_mcp.agent import Agent
from kwin_mcp.agent_steps import preflight
from kwin_mcp.live import LIVE_VIEW_SECONDS, client_rect
from kwin_mcp.seat_idle import input_lease
from kwin_mcp.session import SessionType

WID = "92fc21c3-e689-4712-8c73-b19affaec7bc"
OTHER = "a214c3f0-777f-4291-b99b-e9889fc7ef21"
CLICK = {"op": "click", "x": 80, "y": 70, "expect": {"title_contains": "Updated"}}
KEY = {"op": "key", "key": "enter", "expect": CLICK["expect"]}
TYPE = {"op": "type", "text": "Boat 🧪", "expect": CLICK["expect"]}
DRAG = dict(CLICK, op="drag", to_x=160, to_y=120)
SCROLL = dict(CLICK, op="scroll", delta=-3)


def frame(box=None):
    img = Image.new("RGB", (200, 150), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((60, 50, 100, 90), "blue")
    if box:
        draw.rectangle(box, "red")
    stream = io.BytesIO()
    img.save(stream, "PNG")
    return {"pixel_width": 200, "pixel_height": 150}, stream.getvalue()


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.agent = Agent()
        self.engine = self.agent.engine
        self.session = Mock(is_running=True, info=SimpleNamespace(session_type=SessionType.LIVE))
        self.engine._session = self.session
        self.enterContext(patch.object(self.engine, "_session_env", return_value={}))
        self.enterContext(patch("kwin_mcp.agent.time.sleep"))
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=self.temp))
        self.target = {
            "window_id": WID,
            "pid": 123,
            "app": "fixture",
            "caption": "Initial",
            "active": WID,
            "pointer": [10, 15],
            "compositor_owner": ":1.9",
            "frame": {"x": 100, "y": 32.375, "width": 200, "height": 150},
            "client": {"x": 100, "y": 52.375, "width": 200, "height": 129.99999999999997},
            "hits": True,
            "popups": [],
            "owned_popup": False,
            "live_safe": True,
            "desktop": "one",
            "activity": "normal",
            "output": "Virtual-0",
            "scale": 1,
            "outputs": [{"name": "Virtual-0", "scale": 1}],
        }
        self.query = self.enterContext(patch.object(self.agent, "_compositor"))
        self.query.side_effect = lambda _, points=None: dict(
            copy.deepcopy(self.target), contacts=[[100 + x, 33 + y] for x, y in points or []]
        )
        self.capture = self.enterContext(patch.object(self.agent, "_capture"))
        self.capture.return_value = frame()
        self.epoch = 5
        self.grant = Mock(
            target=copy.deepcopy(self.target),
            lock=threading.RLock(),
            deadline=time.monotonic() + 100,
            idle=SimpleNamespace(idle=True),
        )
        self.grant.check.side_effect = lambda **_: self.epoch
        self.agent.live = self.grant
        self.sender = self.grant.sender
        self.sender.matches_outputs.return_value = True
        self.sender.can_type = True
        self.sender.pointer_move_absolute.side_effect = self.move
        self.sender.click_button.side_effect = self.button
        self.sender.key.side_effect = self.update
        self.sender.type_text.side_effect = self.update
        self.sender.scroll.side_effect = self.update

    def move(self, x, y):
        self.target["pointer"] = [x, y]
        self.epoch += 1

    def button(self, button, pressed):
        self.epoch += 1
        if not pressed:
            self.update()

    def update(self, *_):
        self.target["caption"] = "Updated"

    def inspect(self):
        result = self.agent.inspect(WID, "visual", "always", "")[0]
        self.assertEqual(result["client_xywh"], [0, 20, 200, 130])
        self.assertIs(result["live_foreground"], True)
        self.assertLessEqual(result["expires_in"], LIVE_VIEW_SECONDS)
        return result["view"]

    def act(self, token, step=CLICK):
        return self.agent.act(token, [step], False, False, None, True)[0]

    def assert_no_input(self):
        for action in ("key", "click_button", "scroll", "pointer_move_absolute", "type_text"):
            getattr(self.sender, action).assert_not_called()
        self.assertIsNone(self.engine._input)

    def test_authorization_requires_visible_active_exact_capture_before_prompt(self):
        self.agent.live = None
        with patch("kwin_mcp.agent.RemoteDesktop") as portal:
            for changes in (
                {"active": OTHER},
                {"live_safe": False},
                {"popups": [OTHER]},
                {"app": "org.freedesktop.impl.portal.desktop.kde"},
                {"app": "pinentry-qt"},
                {"app": ""},
            ):
                with (
                    self.subTest(changes=changes),
                    patch.dict(self.target, changes),
                    self.assertRaises(ValueError),
                ):
                    self.agent.desktop("authorize", window_id=WID)
            self.capture.side_effect = PermissionError
            with self.assertRaises(ValueError):
                self.agent.desktop("authorize", window_id=WID)
            portal.assert_not_called()
        self.assert_no_input()

    def test_authorization_rechecks_post_prompt_and_does_not_reuse_view(self):
        token = self.inspect()

        def focus_change(*_):
            self.target["active"] = OTHER
            return self.grant

        with (
            patch("kwin_mcp.agent.RemoteDesktop", side_effect=focus_change),
            self.assertRaises(ValueError),
        ):
            self.agent.desktop("authorize", window_id=WID)
        self.grant.arm.assert_not_called()
        self.assertIsNone(self.agent.live)
        self.assertNotIn(token, self.agent.views)
        self.assert_no_input()

    def test_disjoint_permissions_and_each_live_step_requires_verification(self):
        cases = [
            ([CLICK], False, False, False),
            ([CLICK], True, False, False),
            ([CLICK], False, False, "true"),
            ([CLICK], True, False, True),
            ([CLICK], False, True, True),
            ([KEY, CLICK], False, False, True),
            ([{"op": "key", "key": "enter"}], False, False, True),
            ([{"op": "assert", "expect": CLICK["expect"]}], False, False, True),
        ]
        for steps, fg, provider, live in cases:
            token = self.inspect()
            with (
                self.subTest(steps=steps, fg=fg, provider=provider, live=live),
                self.assertRaises(ValueError),
            ):
                self.agent.act(token, steps, fg, provider, None, live)
            self.assertNotIn(token, self.agent.views)
        with self.assertRaises(ValueError):
            self.agent.act(self.inspect(), [CLICK], False, False, "never", True)
        self.assert_no_input()

    def test_verified_click_then_key_runs_in_order(self):
        def second(key):
            self.assertEqual(key, "enter")
            self.assertEqual(self.target["caption"], "Updated")
            self.target["caption"] = "Finished"

        self.sender.key.side_effect = second
        key = dict(KEY, expect={"title_contains": "Finished"})
        result = self.agent.act(self.inspect(), [CLICK, key], False, False, None, True)[0]
        self.assertEqual(result["status"], "verified")
        self.assertEqual([step["status"] for step in result["steps"]], ["verified", "verified"])
        self.assertTrue(result["pointer_restored"])
        self.assertIn("view", result)

    def test_batch_stops_after_a_failed_transition_and_revokes_grant(self):
        self.sender.key.side_effect = lambda _: None
        key = dict(KEY, expect={"title_contains": "Finished"})
        result = self.agent.act(self.inspect(), [CLICK, key, TYPE], False, False, None, True)[0]
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["skipped"], 1)
        self.assertEqual([step["status"] for step in result["steps"]], ["verified", "unverified"])
        self.assertFalse(result["live_foreground"])
        self.assertNotIn("view", result)
        self.sender.type_text.assert_not_called()
        self.grant.close.assert_called_once()

    def test_validates_batch_tail_before_input(self):
        for steps in ([CLICK, CLICK], [KEY] * 4, [KEY, {"op": "key", "key": "enter"}]):
            with self.assertRaises(ValueError):
                self.agent.act(self.inspect(), steps, False, False, None, True)
        self.assert_no_input()

    def test_focus_requires_explicit_permission_and_does_not_grant_input(self):
        self.agent.live = None
        self.enterContext(patch.object(self.engine, "_attached_private_stage", return_value=False))
        prior = dict(self.target, active=OTHER, window_id=OTHER)
        desired = dict(self.target, active=OTHER, live_safe=False)
        self.query.side_effect = [prior, desired, desired, prior, self.target]
        with patch("kwin_mcp.agent.run_window_operation") as switch:
            with self.assertRaises(ValueError):
                self.agent.desktop("focus", window_id=WID, expected_active=OTHER)
            switch.assert_not_called()
            switch.return_value = {"action_status": "dispatched", "verified_active": True}
            with patch("kwin_mcp.agent.quiet_focus_seat", return_value=nullcontext(Mock())):
                result = self.agent.desktop(
                    "focus", window_id=WID, expected_active=OTHER, allow_focus=True
                )[0]
            self.assertEqual(result["previous_active"], OTHER)
            self.assertEqual(result["active"], WID)
            self.assertEqual(result["status"], "verified")
            self.assertEqual(switch.call_args.kwargs["focus_guard"]["active"], OTHER)
        self.assertIsNone(self.agent.live)
        self.assert_no_input()

    def test_focus_refuses_changed_active_window_and_existing_grant(self):
        self.enterContext(patch.object(self.engine, "_attached_private_stage", return_value=False))
        with patch("kwin_mcp.agent.run_window_operation") as switch:
            for grant in (self.grant, None):
                self.agent.live = grant
                with self.assertRaises(ValueError):
                    self.agent.desktop(
                        "focus", window_id=WID, expected_active=OTHER, allow_focus=True
                    )
            switch.assert_not_called()
        self.assert_no_input()

    def test_changed_title_during_consent_and_invalid_reauthorization(self):
        def changed_title(*_):
            self.target["caption"] = "Another page"
            return self.grant

        with (
            patch("kwin_mcp.agent.RemoteDesktop", side_effect=changed_title),
            self.assertRaisesRegex(ValueError, "title"),
        ):
            self.agent.desktop("authorize", window_id=WID)
        self.assertIsNone(self.agent.live)
        self.grant.arm.assert_not_called()
        self.agent.live = self.grant
        with self.assertRaises(ValueError):
            self.agent.desktop("authorize", window_id="Another page")
        self.assertIsNone(self.agent.live)
        self.assert_no_input()

    def test_no_promotion_of_read_only_or_nonvisual_views(self):
        self.agent.live = None
        token = self.agent.inspect(WID, "visual", "always", "")[0]["view"]
        self.agent.live = self.grant
        hidden = self.agent.inspect(WID, "visual", "never", "")[0]
        self.assertFalse(hidden["live_foreground"])
        for view in (token, hidden["view"]):
            with self.assertRaises(ValueError):
                self.act(view)
        self.assert_no_input()

    def test_expiry_and_revoke_clear_authority(self):
        token = self.inspect()
        self.agent.views[token].created -= LIVE_VIEW_SECONDS + 1
        result = self.act(token)
        self.assertFalse(result["dispatched"])
        self.grant.close.assert_called_once()
        self.assertIsNone(self.agent.live)
        self.agent.live = self.grant
        token = self.inspect()
        self.agent.desktop("revoke")
        with self.assertRaises(ValueError):
            self.act(token)
        self.assert_no_input()

    def test_conflicting_lease(self):
        token = self.inspect()
        with input_lease():
            result = self.act(token)
        self.assertEqual(result["status"], "refused")
        self.assertIn("lease", result["reason"])
        self.assert_no_input()

    def test_no_symlink_lease(self):
        fake = Path(self.temp) / "unrelated"
        fake.write_text("unchanged")
        (Path(self.temp) / "codex-background-window-control.lock").symlink_to(fake)
        result = self.act(self.inspect())
        self.assertIs(result["dispatched"], False)
        self.assertEqual(fake.read_text(), "unchanged")
        self.assert_no_input()

    def test_binding_changes_never_retarget_even_with_same_title_and_pid(self):
        for change in (
            {"window_id": OTHER},
            {"pid": 456},
            {"active": OTHER},
            {"pointer": [10, 16]},
            {"live_safe": False},
            {"app": "another"},
            {"caption": "changed"},
            {"scale": 1.25},
            {"frame": dict(self.target["frame"], y=32.4)},
            {"output": "wrong"},
            {"client": dict(self.target["client"], width=199)},
            {"desktop": "two"},
            {"activity": "different"},
            {"outputs": []},
            {"hits": False},
            {"compositor_owner": ":1.10"},
            {"popups": [OTHER], "owned_popup": True},
        ):
            self.agent.live = self.grant
            token = self.inspect()
            with self.subTest(change=change), patch.dict(self.target, change):
                self.assertFalse(self.act(token)["dispatched"])
        self.assert_no_input()

    def test_keyboard_activity_while_pointer_and_focus_unchanged(self):
        token = self.inspect()
        self.epoch += 1
        self.assertIs(self.act(token, TYPE)["dispatched"], False)
        self.assert_no_input()

    def test_revocation_or_lock_after_inspection(self):
        token = self.inspect()
        self.grant.check.side_effect = RuntimeError("locked")
        self.assertFalse(self.act(token, KEY)["dispatched"])
        self.assert_no_input()

    def test_portal_or_backend_unavailable_never_opens_direct_or_clipboard(self):
        self.agent.live = None
        with (
            patch("kwin_mcp.agent.RemoteDesktop", side_effect=RuntimeError),
            patch("kwin_mcp.core.InputBackend") as direct,
            self.assertRaises(ValueError),
        ):
            self.agent.desktop("authorize", window_id=WID)
        direct.assert_not_called()
        self.assertFalse(self.engine._clipboard_enabled)
        self.assert_no_input()

    def test_missing_text_device_or_wrong_absolute_layout(self):
        self.sender.can_type = False
        self.assertFalse(self.act(self.inspect(), TYPE)["dispatched"])
        self.agent.live = self.grant
        self.sender.matches_outputs.return_value = False
        self.assertFalse(self.act(self.inspect())["dispatched"])
        self.assert_no_input()

    def test_frame_changes_block_click_key_and_text(self):
        for step in (CLICK, KEY, TYPE):
            self.agent.live = self.grant
            self.capture.return_value = frame()
            token = self.inspect()
            self.capture.return_value = frame((60, 60, 96, 98))
            self.assertFalse(self.act(token, step)["dispatched"])
        self.assert_no_input()

    def test_no_keyboard_event_until_even_a_narrow_difference_matches_again(self):
        token = self.inspect()
        caret = frame((20, 30, 21, 56))
        self.capture.side_effect = [caret, caret, frame(), frame()]
        result = self.act(token, TYPE)
        self.assertEqual(result["status"], "verified")
        self.sender.type_text.assert_called_once_with(TYPE["text"])
        self.target["caption"] = "Initial"
        self.capture.side_effect = None
        token = self.inspect()
        self.capture.return_value = caret
        self.assertFalse(self.act(token, TYPE)["dispatched"])
        self.sender.type_text.assert_called_once()

    def test_live_click_receipt_rechecks_hit_after_move_and_restores_pointer(self):
        old = self.inspect()
        token = self.inspect()
        result = self.act(token)
        self.assertEqual(result["status"], "verified")
        self.assertTrue(result["pointer_restored"])
        self.assertEqual(result["route"], "live_portal_foreground")
        self.sender.pointer_move_absolute.assert_has_calls([call(180, 103), call(10, 15)])
        self.assertEqual(
            self.sender.click_button.call_args_list, [call("left", True), call("left", False)]
        )
        self.assertGreaterEqual(sum(c.args[-1] == [(80, 70)] for c in self.query.call_args_list), 3)
        for consumed in (old, token):
            with self.assertRaises(ValueError):
                self.act(consumed)

    def test_scroll_uses_only_the_portal_and_verifies(self):
        result = self.act(self.inspect(), SCROLL)
        self.assertTrue(result["verified"])
        self.assertTrue(result["pointer_restored"])
        self.sender.scroll.assert_called_once_with(-3)

    def test_pointer_user_race_does_not_press_or_steal_pointer_back(self):
        def move(x, y):
            self.move(x + 4, y)

        self.sender.pointer_move_absolute.side_effect = move
        result = self.act(self.inspect())
        self.assertEqual(result["status"], "unverified")
        self.assertTrue(result["dispatched"])
        self.assertFalse(result["pointer_restored"])
        self.sender.click_button.assert_not_called()
        self.sender.pointer_move_absolute.assert_called_once()

    def test_new_popup_after_hover_stops_contact(self):
        def popup(x, y):
            self.move(x, y)
            self.target["popups"] = [OTHER]

        self.sender.pointer_move_absolute.side_effect = popup
        result = self.act(self.inspect())
        self.assertFalse(result["verified"])
        self.sender.click_button.assert_not_called()
        self.sender.pointer_move_absolute.assert_called_once()

    def test_focus_switch_during_drag_releases_once_and_aborts(self):
        def relocate(x, y):
            self.move(x, y)
            if x > 180:
                self.target["active"] = OTHER

        self.sender.pointer_move_absolute.side_effect = relocate
        result = self.act(self.inspect(), DRAG)
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(self.sender.pointer_move_absolute.call_count, 2)
        self.assertEqual(
            self.sender.click_button.call_args_list, [call("left", True), call("left", False)]
        )
        self.grant.close.assert_called_once()
        self.assertFalse(self.agent.views)

    def test_sender_error_preserves_uncertainty_and_revokes(self):
        self.sender.key.side_effect = TimeoutError
        result = self.act(self.inspect(), KEY)
        self.assertIsNone(result["dispatched"])
        self.assertEqual(result["status"], "unverified")
        self.sender.key.assert_called_once()
        self.grant.close.assert_called_once()

    def test_no_false_verification_with_post_action_focus_change_or_lost_pixels(self):
        def changed(*_):
            self.update()
            self.capture.side_effect = PermissionError

        self.sender.key.side_effect = changed
        result = self.act(self.inspect(), KEY)
        self.assertTrue(result["dispatched"])
        self.assertEqual(result["status"], "unverified")
        self.assertNotIn("view", result)
        self.grant.close.assert_called_once()

    def test_changed_region_must_be_in_client_stable_then_actually_change(self):
        token = self.inspect()
        invalid = dict(CLICK, expect={"changed_region": [0, 0, 100, 100]})
        self.assertFalse(self.act(token, invalid)["dispatched"])
        self.assert_no_input()
        step = dict(KEY, expect={"changed_region": [90, 90, 60, 50]})
        for box, expected in [
            ((12, 24, 85, 100), False),
            ((100, 110, 101, 139), False),
            ((100, 110, 140, 139), True),
        ]:
            self.agent.live = self.grant
            self.capture.return_value = frame()
            self.sender.key.side_effect = lambda *_, box=box: setattr(
                self.capture, "return_value", frame(box)
            )
            result = self.act(self.inspect(), step)
            self.assertIs(result["verified"], expected)

    def test_delayed_change_only_repeats_observation(self):
        step = dict(CLICK, expect={"changed_region": [90, 90, 60, 50]})
        token = self.inspect()
        self.capture.side_effect = [frame()] * 6 + [frame((100, 110, 140, 139))]
        self.assertTrue(self.act(token, step)["verified"])
        self.assertEqual(
            self.sender.click_button.call_args_list, [call("left", True), call("left", False)]
        )

    def test_hover_alone_cannot_satisfy_visual_click_expectation(self):
        token = self.inspect()
        step = dict(CLICK, expect={"changed_region": [90, 90, 60, 50]})
        self.capture.side_effect = [frame(), frame((100, 110, 140, 139))]
        result = self.act(token, step)
        self.assertEqual(result["status"], "unverified")
        self.assertTrue(result["dispatched"])
        self.assertFalse(result["contact_attempted"])
        self.sender.click_button.assert_not_called()
        self.grant.close.assert_called_once()

    def test_same_surface_replacement_on_hover_blocks_even_a_title_expectation(self):
        token = self.inspect()
        self.capture.side_effect = [frame(), frame((75, 65, 85, 75))]
        result = self.act(token)
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(result["contact_attempted"])
        self.sender.click_button.assert_not_called()
        self.grant.close.assert_called_once()


class GrammarTests(unittest.TestCase):
    def test_live_grammar_rejects_malformed_tail_multiline_and_binary(self):
        for step in (
            dict(KEY, key="alt+f4"),
            dict(TYPE, text=""),
            dict(TYPE, text=True),
            dict(TYPE, text="\n"),
            dict(TYPE, text="a\tb"),
            dict(TYPE, text="a\u200bb"),
            dict(TYPE, text="b" * 129),
            dict(TYPE, text="a\0b"),
            dict(CLICK, expect={"changed_region": [False, 0, 10, 20]}),
            dict(CLICK, expect={"changed_region": [50, 70, -5, 50]}),
            dict(CLICK, expect={"changed_region": [50, 70, 5000, 5000]}),
        ):
            with self.subTest(step=step), self.assertRaises(ValueError):
                preflight([step], {}, foreground=True, provider=False, live=True)
        with self.assertRaises(ValueError):
            preflight([TYPE], {}, foreground=True, provider=False)
        preflight([TYPE], {}, foreground=True, provider=False, live=True)
        preflight([dict(TYPE, text="ASCII")], {}, foreground=True, provider=False)

    def test_subpixel_placement_does_not_authorize_nonintegral_client_edges(self):
        target = {
            "scale": 1,
            "frame": {"x": 2.3, "y": 4, "width": 10, "height": 20},
            "client": {"x": 2.9, "y": 4, "width": 9, "height": 20},
        }
        self.assertIsNone(client_rect(target))
        target["client"]["x"] = 2.3
        self.assertEqual(client_rect(target), (0, 0, 9, 20))

    def test_native_client_rectangle_on_scaled_cascaded_window(self):
        target = {
            "scale": 1.25,
            "frame": {"x": 430, "y": 261.8333333333333, "width": 640, "height": 516.8},
            "client": {"x": 430, "y": 298.6333333333333, "width": 640, "height": 479.9999999999999},
        }
        self.assertEqual(client_rect(target), (0, 46, 800, 600))
