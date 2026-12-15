"""Authorization and observation invariants independent of a graphical desktop."""

from __future__ import annotations

import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_input  # noqa: F401
from PIL import Image

from kwin_mcp.agent import Agent, View, _InMotionError
from kwin_mcp.agent_steps import matches, path, preflight
from kwin_mcp.session import SessionType
from kwin_mcp.windows import WindowReader

WID = "b10b556d-3336-4649-8d85-f57427c730e3"
OTHER = "6b3f3a62-1092-4927-ac93-4bf322b7ee72"
CLICK = {"op": "click", "x": 70, "y": 100}
KEY = {"op": "key", "key": "ctrl+f"}


def png(color: str) -> bytes:
    data = io.BytesIO()
    Image.new("RGB", (180, 150), color).save(data, "PNG")
    return data.getvalue()


class GrammarTests(unittest.TestCase):
    def test_rejects_unbounded_malformed_or_unverified_prefixes(self):
        for steps in (
            [],
            [KEY] * 6,
            [KEY, KEY],
            [dict(CLICK, x=True)],
            [dict(CLICK, y=4.5)],
            [dict(CLICK, op="scroll", delta=0)],
            [dict(CLICK, op="scroll", delta=-13)],
            [dict(CLICK, op="drag", to_x=10000, to_y=300)],
            [dict(CLICK, extra=True)],
            [dict(KEY, key="ctrl+v")],
            [dict(KEY, key="alt+f4")],
            [dict(KEY, key="a")],
            [dict(KEY, expect={"label": ""})],
            [dict(KEY, expect={"title_contains": "\n"})],
            [dict(KEY, expect={"title_contains": "Hi"}), CLICK],
            [{"op": "press", "ref": "a", "expect": {"label": "Open"}}],
        ):
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                preflight(steps, {}, foreground=True, provider=False)

    def test_missing_object_is_not_negative_state_evidence(self):
        expect = {"ref": "x", "state": "checked", "present": False}
        self.assertFalse(matches(expect, "", {}))
        self.assertFalse(matches(expect, "", {"x": {"text": "hello"}}))
        self.assertTrue(matches(expect, "", {"x": {"states": []}}))

    def test_path_includes_drag_intermediate_points(self):
        points = path(dict(CLICK, op="drag", to_x=150, to_y=60))
        self.assertEqual((points[0], points[-1]), ((70, 100), (150, 60)))
        self.assertIn((110, 80), points)

    def test_reader_has_no_activation_channel(self):
        with patch("kwin_mcp.windows.subprocess.Popen") as launch, self.assertRaises(ValueError):
            WindowReader().read({"op": "activate"}, {})
        launch.assert_not_called()


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.agent = Agent()
        self.engine = self.agent.engine
        self.session = Mock(is_running=True, info=SimpleNamespace(session_type=SessionType.VIRTUAL))
        self.engine._session = self.session
        self.input = self.engine._input = Mock()
        self.target = {
            "window_id": WID,
            "pid": 125,
            "app": "fixture",
            "caption": "Alpha",
            "scale": 1,
            "active": WID,
            "pointer": [7, 9],
            "compositor_owner": ":1.2",
            "frame": {"x": 10, "y": 20, "width": 180, "height": 150},
            "client": {"x": 10, "y": 40, "width": 180, "height": 130},
            "hits": True,
            "popups": [],
            "owned_popup": False,
        }
        self.query = self.enterContext(patch.object(self.agent, "_compositor"))
        self.query.side_effect = lambda *_: self.target.copy()
        self.capture = self.enterContext(patch.object(self.agent, "_capture"))
        self.capture.return_value = ({"pixel_width": 180, "pixel_height": 150}, png("red"))

    def inspect(self):
        return self.agent.inspect(WID, "visual", "auto", "")[0]

    def act(self, state, *steps, allow=True):
        return self.agent.act(state["view"], list(steps), allow, False, None)[0]

    def test_scoped_image_dispatches_in_global_logical_space_once(self):
        state = self.inspect()
        self.assertEqual(state["client_xywh"], [0, 20, 180, 130])
        result = self.act(state, CLICK)
        self.input.mouse_click.assert_called_once()
        self.assertEqual(self.input.mouse_click.call_args.args[:2], (80, 120))
        self.assertTrue(result["same_image"])
        self.assertFalse(result["verified"])
        self.assertTrue(result["dispatched"])
        with self.assertRaises(ValueError):
            self.act(state, CLICK)

    def test_wait_observes_the_active_window_without_authorizing_it(self):
        first = {
            "window_id": OTHER,
            "resource_class": "other",
            "caption": "Ready",
            "minimized": False,
        }
        match = dict(first, window_id=WID, resource_class="fixture")
        sample = {
            "active": OTHER,
            "pointer": [10, 15],
            "truncated": False,
            "windows": [first, match],
        }
        self.query.side_effect = [sample, dict(sample, active=WID)]
        with patch("kwin_mcp.agent.time.sleep"):
            data, _ = self.agent.windows("fixture", "Ready")
        self.assertEqual((data["status"], data["windows"][0]["window_id"]), ("ok", WID))
        self.assertFalse(self.input.mock_calls)
        self.assertEqual(self.agent.views, {})
        self.query.side_effect = [sample]
        late, _ = self.agent.windows("fixture", "Ready", 0)
        self.assertEqual((late["status"], late["active"]), ("timeout", OTHER))
        with self.assertRaises(ValueError):
            self.agent.windows(timeout_ms=15001)

    def test_permission_is_not_inferred_or_coerced(self):
        for allow in (False, 1, "true"):
            with self.assertRaises(ValueError):
                self.act(self.inspect(), KEY, allow=allow)
        self.session.info.session_type = SessionType.LIVE
        with self.assertRaises(ValueError):
            self.act(self.inspect(), KEY, allow=True)
        self.assertFalse(self.input.mock_calls)

    def test_attachments_do_not_request_eis(self):
        self.engine._session = None
        with (
            patch.object(self.engine, "session_connect") as connect,
            self.assertRaises(RuntimeError),
        ):
            self.agent.desktop("attach")
        connect.assert_called_once_with(enable_input=False)

    def test_displaced_focus_window_and_obscured_point_fail_closed(self):
        for change in (
            {"pid": 126},
            {"active": OTHER},
            {"caption": "Beta"},
            {"hits": False},
            {"compositor_owner": ":1.3"},
            {"popups": [OTHER]},
            {"frame": {**self.target["frame"], "y": 11}},
            {"scale": 1.25},
        ):
            state = self.inspect()
            with self.subTest(change=change), patch.dict(self.target, change):
                self.assertFalse(self.act(state, CLICK)["dispatched"])
        self.assertFalse(self.input.mock_calls)

    def test_non_native_or_denied_frame_has_no_pointer_authority(self):
        for size in ({"pixel_width": 360, "pixel_height": 300}, None):
            if size:
                self.capture.return_value = size, png("red")
            else:
                self.capture.side_effect = PermissionError
            state = self.inspect()
            self.assertFalse(state["pointer_input"])
            self.assertFalse(self.act(state, CLICK)["dispatched"])
        self.assertFalse(self.input.mock_calls)

    def test_pixels_changed_under_click(self):
        state = self.inspect()
        self.capture.return_value = self.capture.return_value[0], png("blue")
        self.assertFalse(self.act(state, CLICK)["dispatched"])
        self.assertFalse(self.input.mock_calls)

    def test_expiry_session_change_and_eviction(self):
        state = self.inspect()
        self.agent.views[state["view"]].created -= 31
        with self.assertRaises(ValueError):
            self.act(state, CLICK)
        states = [self.inspect() for _ in range(5)]
        with self.assertRaises(ValueError):
            self.act(states[0], CLICK)
        self.engine._session = Mock(is_running=True, info=self.session.info)
        self.assertFalse(self.act(states[-1], CLICK)["dispatched"])
        self.assertFalse(self.input.mock_calls)

    def test_dispatch_exception_never_retries(self):
        self.input.keyboard_key.side_effect = TimeoutError
        result = self.act(self.inspect(), KEY)
        self.assertEqual(result["status"], "unverified")
        self.assertIsNone(result["dispatched"])
        self.input.keyboard_key.assert_called_once()
        self.input.close.assert_called_once()
        self.assertIsNone(self.engine._input)

    def test_torn_observation_retries_only_the_read(self):
        state = self.inspect()
        fresh = View(self.session, dict(self.target, caption="Beta"), "visual", "never", "")
        with patch.object(self.agent, "_observe", side_effect=[_InMotionError, fresh]):
            result = self.act(state, dict(KEY, expect={"title_contains": "Beta"}))
        self.assertTrue(result["verified"])
        self.input.keyboard_key.assert_called_once()

    def test_incomplete_readback_preserves_dispatch_and_aborts(self):
        state = self.inspect()
        with patch.object(self.agent, "_after", side_effect=TimeoutError):
            result = self.act(state, dict(KEY, expect={"title_contains": "Beta"}), KEY)
        self.assertEqual((result["status"], result["skipped"]), ("unverified", 1))
        self.assertIs(result["dispatched"], True)
        self.input.keyboard_key.assert_called_once()

    def test_owned_popup_permits_only_explicit_escape(self):
        self.target.update(popups=[OTHER], owned_popup=True)
        state = self.inspect()
        self.assertFalse(state["pointer_input"])
        self.assertFalse(self.act(state, KEY)["dispatched"])
        self.assertTrue(self.act(self.inspect(), dict(KEY, key="escape"))["dispatched"])
        self.input.keyboard_key.assert_called_once_with("escape")

    def test_assert_failure_blocks_subsequent_input(self):
        result = self.act(
            self.inspect(), {"op": "assert", "expect": {"title_contains": "Beta"}}, KEY
        )
        self.assertEqual((result["status"], result["skipped"]), ("refused", 1))
        self.assertFalse(self.input.mock_calls)

    def test_element_refs_have_no_independent_authority(self):
        private = {"bus": ":1.4987", "path": "/internal/path"}
        view = View(self.session, self.target, "auto", "never", "")
        token = self.agent._ref(view, private)
        self.assertEqual(self.agent._ref(view, private), token)
        view.target = dict(view.target, window_id=OTHER)
        self.assertNotEqual(self.agent._ref(view, private), token)
        self.assertNotIn(private["path"], json.dumps(view.state()))
        with self.assertRaises(ValueError):
            self.agent.act(token, [KEY], True, False, None)
