"""Small, scoped agent interactions layered on the existing KWin and AT-SPI guards."""

from __future__ import annotations

import contextlib
import hmac
import io
import json
import math
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageChops

from kwin_mcp.agent_steps import EDITS, FOREGROUND, matches, path, preflight
from kwin_mcp.core import AutomationEngine
from kwin_mcp.input import MouseButton
from kwin_mcp.live import (
    LIVE_VIEW_SECONDS,
    LiveGesture,
    PossibleCaretChangeError,
    check_frame,
    client_rect,
    eligible,
    normal_app,
    pixels_changed,
)
from kwin_mcp.portal import RemoteDesktop, quiet_focus_seat
from kwin_mcp.screenshot import capture_window_dbus
from kwin_mcp.seat_idle import input_lease
from kwin_mcp.semantic_actions import MAX_SNAPSHOTS, OBSERVABLE_STATES, TTL_SECONDS, report
from kwin_mcp.session import SessionType
from kwin_mcp.windows import run_window_operation

if TYPE_CHECKING:
    from collections.abc import Iterator

Reply = tuple[dict, bytes | None]
_STATES = OBSERVABLE_STATES | {"focused", "pressed", "active", "indeterminate", "read-only"}
_IDENTITY = ("window_id", "pid", "app", "compositor_owner")


class _InMotionError(RuntimeError):
    """Discard partial observations when title, popup, focus or geometry changed."""


def _nodes(node: dict) -> Iterator[dict]:
    yield node
    for child in node.get("children", []):
        yield from _nodes(child)


def _guard(target: dict) -> dict:
    return {k: v for k, v in target.items() if k not in {"pointer", "hits", "contacts"}}


def _differences(before: bytes, after: bytes) -> list[int] | None:
    """An image-local bounding box. Even a blinking caret can cause a difference."""
    with Image.open(io.BytesIO(before)) as a, Image.open(io.BytesIO(after)) as b:
        if a.size != b.size:
            return [0, 0, b.width, b.height]
        box = ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox()
        return list(box) if box else None


@dataclass
class View:
    session: object
    target: dict
    mode: str
    image: str
    gtk_entry: str
    created: float = field(default_factory=time.monotonic)
    elements: dict[str, dict] = field(default_factory=dict)
    handles: dict[str, str] = field(default_factory=dict)
    semantics: str = "not_requested"
    reason: str = ""
    truncated: bool = False
    png: bytes | None = None
    size: tuple[int, int] | None = None
    image_error: bool = False
    live_frame: bool = False
    epoch: int | None = None

    @property
    def wid(self) -> str:
        return self.target["window_id"]

    @property
    def coordinates(self) -> bool:
        f = self.target["frame"]
        scale = self.target["scale"]
        return (
            self.png is not None
            and (scale == 1 or self.live_frame)
            and (self.live_frame or all(type(v) is int for v in f.values()))
            and client_rect(self.target) is not None
            and self.size == tuple(math.floor(f[k] * scale + 0.5) for k in ("width", "height"))
        )

    def state(self, old: View | None = None) -> dict:
        t = self.target
        state = {
            "window_id": self.wid,
            "app": t["app"][:100],
            "title": t["caption"][:240],
            "active": t["active"],
            "pointer": t["pointer"],
            "popup": bool(t["popups"]),
            "semantics": self.semantics,
            "truncated": self.truncated,
        }
        if self.reason:
            state["reason"] = self.reason
        if old is None:
            state["elements"] = self.elements
        else:
            state["changed"] = {k: v for k, v in self.elements.items() if v != old.elements.get(k)}
            if self.semantics == old.semantics and not self.truncated:
                state["removed"] = sorted(old.elements.keys() - self.elements.keys())
            else:
                state["reset_elements"] = True
                state["changed"] = self.elements
        if self.png is not None:
            state["image_px"] = self.size
            if self.coordinates:
                rect = client_rect(t)
                assert rect
                state["client_xywh"] = list(rect)
                state["image_scale"] = t["scale"]
            if old and old.png:
                state["changed_box_xyxy"] = _differences(old.png, self.png)
        if self.image_error:
            state["image_error"] = "Exact capture unavailable or denied"
        return state


class Agent:
    """One server, one selected session. The transport serializes all calls."""

    def __init__(self) -> None:
        self.engine = AutomationEngine(reuse_window_reader=True)
        self.views: dict[str, View] = {}
        self.secret = secrets.token_bytes(32)
        self.live: RemoteDesktop | None = None

    def _revoke(self) -> None:
        self.views.clear()
        grant, self.live = self.live, None
        if grant:
            grant.close()

    def close(self) -> None:
        self._revoke()
        self.secret = secrets.token_bytes(32)
        self.engine.session_stop()

    def _private(self) -> bool:
        info = self.engine._get_session().info
        if info is None:
            raise RuntimeError("Session unavailable")
        return info.session_type is SessionType.VIRTUAL

    def _compositor(self, wid: str = "", points: list[tuple[int, int]] | None = None) -> dict:
        env = self.engine._session_env()
        stage = self.engine._private_semantic_socket(env) and self.engine._attached_private_stage(
            env
        )
        result = run_window_operation(
            "agent_target" if wid else "agent_list",
            window_id=wid,
            env=env,
            require_unlocked=not self._private() and not stage,
            points=points,
            timeout=3,
            reader=self.engine._window_reader,
        )
        if (
            "cleanup_warning" in result
            or not result.get("compositor_owner")
            or (wid and result.get("window_id") != wid)
        ):
            raise RuntimeError("Compositor observation not confirmed")
        return result

    def _authorize(self, window_id: str) -> Reply:
        session = self.engine._get_session()
        info = session.info
        if (
            info is None
            or self._private()
            or self.engine._input is not None
            or self.engine._attached_private_stage(self.engine._session_env())
        ):
            raise ValueError("Requires a read-only attachment to ordinary KWin")
        self._revoke()
        wid = str(uuid.UUID(window_id))
        with input_lease():
            prior = self._observe(wid, "visual", "always", "", live_frame=True)
            if not eligible(prior.target, prior.target) or not prior.coordinates:
                raise ValueError("Requires an active normal window with a scale-verified image")

            def recheck() -> None:
                if session is not self.engine._get_session() or prior.target != self._compositor(
                    wid
                ):
                    raise ValueError("Target changed before authorization")

            try:
                grant = RemoteDesktop(info, prior.target, recheck)
                self.live = grant
                with grant.lock:
                    # The portal can take focus and the user's consent can
                    # move the pointer. Never reuse the pre-consent frame.
                    current = self._compositor(wid)
                    if not eligible(current, prior.target) or (
                        current["caption"] != prior.target["caption"]
                    ):
                        raise ValueError("Target, focus or title changed during consent")
                    grant.arm()
                    view = self._observe(wid, "visual", "always", "")
                    if view.epoch is None or not view.coordinates:
                        raise ValueError("Could not bind a fresh live window view")
                    state, png = self._publish(view)
                    state.update(status="ok", session="attached")
                    return state, png
            except Exception as exc:
                self._revoke()
                if isinstance(exc, ValueError):
                    raise
                raise ValueError(
                    "Desktop portal, activity monitor or exact view unavailable"
                ) from exc

    def _focus(self, window_id: str, expected_active: str) -> Reply:
        info = self.engine._get_session().info
        if (
            info is None
            or self._private()
            or self.live is not None
            or self.engine._input is not None
            or self.engine._attached_private_stage(self.engine._session_env())
        ):
            raise ValueError("Focus requires a read-only attachment without an input grant")
        wid, active = (str(uuid.UUID(value)) for value in (window_id, expected_active))
        with input_lease():
            prior = self._compositor(active)
            target = self._compositor(wid)
            if (
                not eligible(prior, prior)
                or not normal_app(target)
                or target["active"] != active
                or target["popups"]
                or target["compositor_owner"] != prior["compositor_owner"]
            ):
                raise ValueError("Expected active window or requested target is unavailable")
            if wid == active:
                return {"status": "already_active", "active": wid, "dispatched": False}, None
            self.views.clear()
            with quiet_focus_seat(info, target["compositor_owner"]) as recheck:
                if self._compositor(wid) != target or self._compositor(active) != prior:
                    raise ValueError("Focus, pointer or window changed before activation")
                recheck()
                try:
                    result = run_window_operation(
                        "agent_focus",
                        window_id=wid,
                        env=self.engine._session_env(),
                        timeout=3,
                        focus_guard={
                            **{
                                k: target[k]
                                for k in (
                                    "active",
                                    "pid",
                                    "app",
                                    "caption",
                                    "pointer",
                                    "desktop",
                                    "activity",
                                )
                            },
                            "owner": target["compositor_owner"],
                        },
                    )
                    if result.get("action_status") == "refused":
                        return report("refused", False, "Compositor refused the focus switch"), None
                    current = self._compositor(wid)
                    if (
                        result.get("verified_active") is True
                        and "cleanup_warning" not in result
                        and eligible(current, target)
                    ):
                        return dict(
                            report("verified", True, "Exact window is active"),
                            active=wid,
                            previous_active=active,
                        ), None
                except Exception:
                    pass
                return report("unverified", None, "Focus outcome uncertain; inspect again"), None

    def desktop(
        self,
        action: str,
        command: str = "",
        window_id: str = "",
        expected_active: str = "",
        allow_focus: bool = False,
    ) -> Reply:
        if action == "focus":
            if allow_focus is not True or not window_id or not expected_active or command:
                raise ValueError("Focus needs explicit permission, target UUID and active UUID")
            return self._focus(window_id, expected_active)
        if expected_active or allow_focus:
            raise ValueError("Focus-only arguments require the focus action")
        if window_id and action != "authorize":
            raise ValueError("Only focus and authorize accept a window_id")
        if command and action not in {"start", "launch"}:
            raise ValueError("Only start or launch accepts a command")
        if action == "authorize":
            return self._authorize(window_id)
        if action == "revoke":
            self._revoke()
            return {"status": "revoked"}, None
        if action == "stop":
            self.close()
            return {"status": "stopped"}, None
        if action == "launch":
            if not self._private() or not command:
                raise ValueError("Launch requires an owned virtual session and command")
            self.engine.launch_app(command)
        else:
            if self.engine._session is not None:
                raise ValueError("Stop the current session first")
            try:
                if action == "start":
                    self.engine.session_start(command, 1280, 800, isolate_home=True)
                elif action == "attach":
                    self.engine.session_connect(enable_input=False)
                else:
                    raise ValueError("Unknown session operation")
                self.engine._get_session()
            except Exception:
                self.close()
                raise
        try:
            return self.windows()
        except Exception as exc:
            if action == "attach":
                self.close()
                raise ValueError("Cannot verify an unlocked inherited KWin session") from exc
            raise

    def windows(
        self, active_app: str = "", title_contains: str = "", timeout_ms: int = 5000
    ) -> Reply:
        """Wait on inventory only. An app or caption match never grants an input capability."""
        if type(timeout_ms) is not int or not 0 <= timeout_ms <= 15000:
            raise ValueError("Expected a discovery timeout in 0..15000 ms")
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            data = self._compositor()
            rows = sorted(data["windows"], key=lambda w: w["window_id"] != data["active"])
            ready = not (active_app or title_contains) or any(
                w["window_id"] == data["active"]
                and not w["minimized"]
                and (not active_app or w["resource_class"] == active_app)
                and title_contains in w["caption"]
                for w in rows
            )
            remaining = deadline - time.monotonic()
            if ready or remaining <= 0:
                break
            time.sleep(min(0.2, remaining))
        live = self._available_grant()
        return {
            "status": "ok" if ready else "timeout",
            "session": "virtual" if self._private() else "attached",
            "foreground_available": (self._private() and self.engine._input is not None)
            or (live is not None and live.target["window_id"] == data["active"]),
            "live_foreground_window": live.target["window_id"] if live else None,
            "active": data["active"],
            "pointer": data["pointer"],
            "windows": [
                {
                    "window_id": w["window_id"],
                    "app": w["resource_class"][:100],
                    "title": w["caption"][:160],
                    "minimized": w["minimized"],
                }
                for w in rows[:40]
            ],
            "truncated": data["truncated"] or len(data["windows"]) > 40,
        }, None

    def _ref(self, view: View, identity: object) -> str:
        key = [view.target["compositor_owner"], view.wid, identity]
        return hmac.digest(self.secret, json.dumps(key, sort_keys=True).encode(), "sha256").hex()[
            :16
        ]

    def _text(self, view: View, **target: Any) -> None:
        result = json.loads(self.engine.semantic_text("inspect", require_selection=True, **target))
        if result["status"] != "ok":
            view.reason = result.get("reason", "Unsupported plain editor")
            return
        handle = result["handle"]
        ref = self._ref(view, self.engine._text_handles.binding(view.session, handle))
        view.handles[ref] = handle
        view.semantics = "gtk3_provider_only" if view.gtk_entry else "registered_qt"
        view.elements[ref] = {
            "role": "text",
            "actions": sorted(EDITS),
            "text": result["untrusted_text"],
            "selection": result.get("selection"),
            "selection_status": result.get("selection_status", "unavailable"),
            "offsets": "unicode_code_points",
        }

    def _semantics(self, view: View) -> None:
        if view.mode == "visual":
            return
        view.semantics = "unsupported"
        if view.gtk_entry:
            if self._private() and view.target["peers"] == 1:
                self._text(
                    view,
                    app_pid=view.target["pid"],
                    window_title=view.target["caption"],
                    element_name=view.gtk_entry,
                )
            return
        text = view.mode == "text"
        snapshot = self.engine._window_snapshot(
            view.wid,
            12,
            200,
            not text,
            not text,
            text,
            compact=True,
        )
        if snapshot["status"] != "ok":
            return
        view.truncated = snapshot["truncated"]
        nodes = list(_nodes(snapshot["tree"]))
        if text:
            controls = [n for n in nodes if "inspect_text" in n.get("semantic_actions", [])]
            if len(controls) == 1:
                self._text(view, window_id=view.wid, action_handle=controls[0]["action_handle"])
            return
        view.semantics = snapshot["match"]
        for node in nodes:
            identity = node.get("action_key") or node.get("_node")
            states = set(node["states"])
            if not identity or not {"visible", "showing"} <= states:
                continue
            actions = [a for a in node.get("semantic_actions", []) if a == "press"]
            if not (actions or node.get("label") or node.get("redacted") or "focused" in states):
                continue
            ref = self._ref(view, identity)
            if ref in view.elements:
                raise ValueError("Ambiguous accessibility node identity")
            if len(view.elements) == 40:
                view.truncated = True
                break
            item = {"role": node["role"], "states": sorted(states & _STATES)}
            if node.get("redacted"):
                item["redacted"] = True
            elif "label" in node:
                item["label"] = node["label"]
            if actions:
                item["actions"] = actions
            if "action_handle" in node:
                view.handles[ref] = node["action_handle"]
            view.elements[ref] = item

    def _capture(self, target: dict, *, live_frame: bool = False) -> tuple[dict, bytes]:
        info = self.engine._get_session().info
        if info is None:
            raise RuntimeError("No current session")
        return capture_window_dbus(
            info.dbus_address,
            target["window_id"],
            owner=target["compositor_owner"],
            expected_scale=target["scale"] if live_frame else None,
        )

    def _available_grant(self) -> RemoteDesktop | None:
        grant = self.live
        if grant:
            try:
                with grant.lock:
                    grant.check()
            except Exception:
                self._revoke()
                return None
        return grant

    def _observe(
        self, wid: str, mode: str, image: str, gtk_entry: str, *, live_frame: bool = False
    ) -> View:
        session = self.engine._get_session()
        grant = self._available_grant()
        view = View(session, self._compositor(wid), mode, image, gtk_entry)
        view.live_frame = live_frame
        if grant and mode != "text" and eligible(view.target, grant.target):
            with grant.lock:
                view.epoch = grant.check()
                view.live_frame = True
        self._semantics(view)
        if image == "always" or (
            image == "auto"
            and mode != "text"
            and not any(e.get("actions") for e in view.elements.values())
        ):
            try:
                size, view.png = self._capture(view.target, live_frame=view.live_frame)
                view.size = size["pixel_width"], size["pixel_height"]
            except Exception:
                # A denied window capture must never expand to an output/desktop.
                view.image_error = True
        after = self._compositor(wid)
        if self.engine._get_session() is not session or any(
            view.target[k] != after[k] for k in _IDENTITY
        ):
            raise RuntimeError("Session or target changed")
        if _guard(view.target) != _guard(after):
            raise _InMotionError
        if grant and view.epoch is not None:
            with grant.lock:
                if (
                    view.epoch != grant.check()
                    or after["pointer"] != view.target["pointer"]
                    or not view.coordinates
                ):
                    view.epoch = None
        view.target = after
        return view

    def _foreground(self, view: View) -> bool:
        return (
            self._private()
            and self.engine._input is not None
            and view.target["active"] == view.wid
            and (not view.target["popups"] or view.target["owned_popup"])
            and view.mode != "text"
        )

    def _publish(self, view: View, old: View | None = None) -> Reply:
        state = view.state(old)
        live = self.live if view.epoch is not None else None
        state["foreground"] = bool(live) or self._foreground(view)
        state["live_foreground"] = bool(live)
        state["pointer_input"] = state["foreground"] and view.coordinates and not state["popup"]
        deadline = view.created + TTL_SECONDS
        if live:
            with live.lock:
                if live.check() != view.epoch:
                    raise ValueError("Seat changed during observation")
                deadline = min(view.created + LIVE_VIEW_SECONDS, live.deadline)
                state["live_expires_in"] = max(0, int(live.deadline - time.monotonic()))
                state["pointer_input"] = live.sender.matches_outputs(view.target["outputs"])
                state["type_input"] = live.sender.can_type
                state["route"] = "live_portal_foreground"
        if state["foreground"] and state["popup"]:
            state["keys_only"] = ["escape"]
        expires = int(deadline - time.monotonic())
        if expires > 0:
            if len(self.views) >= MAX_SNAPSHOTS:
                del self.views[next(iter(self.views))]
            token = secrets.token_urlsafe(16)
            self.views[token] = view
            state.update(view=token, expires_in=expires)
        # A byte-identical automatic frame can be referenced without paying
        # for another image. "always" is an explicit request for a full PNG.
        if view.image == "auto" and old and view.png and view.png == old.png:
            state["same_image"] = True
            return state, None
        return state, view.png

    def inspect(self, window_id: str, mode: str, image: str, gtk_entry: str) -> Reply:
        if gtk_entry and (mode != "text" or not self._private()):
            raise ValueError("gtk_entry requires text mode in an owned virtual session")
        wid = str(uuid.UUID(window_id))
        try:
            view = self._observe(wid, mode, image, gtk_entry)
        except _InMotionError:
            view = self._observe(wid, mode, image, gtk_entry)
        state, png = self._publish(view)
        state["status"] = "ok"
        return state, png

    def _check(self, view: View, step: dict, *, after_hover: bool = False) -> None:
        if self.engine._get_session() is not view.session:
            raise ValueError("Session changed")
        expect = step.get("expect", {})
        if step["op"] in FOREGROUND and ("label" in expect or "ref" in expect):
            if view.mode != "auto":
                raise ValueError("A semantic transition requires auto inspection")
            # Use fresh negative evidence. A stale or incomplete view cannot
            # prove that a label just appeared as a result of the input.
            prior = View(view.session, view.target, view.mode, "never", "")
            self._semantics(prior)
            if (
                prior.semantics == "unsupported"
                or prior.semantics != view.semantics
                or ("label" in expect and prior.truncated)
                or ("ref" in expect and expect["ref"] not in prior.elements)
                or matches(expect, prior.target["caption"], prior.elements)
            ):
                raise ValueError("Expected transition already present or not observable")
        if step["op"] == "replace":
            item = view.elements.get(step["ref"])
            if not item or item.get("selection") != [step["start"], step["end"]]:
                raise ValueError("Select the exact replacement range first")
        points = path(step)
        if view.epoch is not None and step["op"] in FOREGROUND:
            for attempt in range(6):
                _, png = self._capture(view.target, live_frame=True)
                try:
                    check_frame(view, png, step, after_hover=after_hover)
                    break
                except PossibleCaretChangeError:
                    if attempt == 5:
                        raise
                    time.sleep(0.1)
                    if self._compositor(view.wid) != view.target:
                        raise ValueError("Target changed during inspection") from None
        elif points:
            if not view.coordinates or not view.png:
                raise ValueError("Requires a 1:1 scoped window image")
            _, png = self._capture(view.target)
            # Never click a changed control. Ignore unrelated animations outside
            # the contact area, e.g. a blinking caret elsewhere in the window.
            with Image.open(io.BytesIO(view.png)) as a, Image.open(io.BytesIO(png)) as b:
                if a.size != b.size:
                    raise ValueError("Window image resized")
                for x, y in points:
                    box = (x - 16, y - 16, x + 17, y + 17)
                    if a.crop(box).tobytes() != b.crop(box).tobytes():
                        raise ValueError("Pixels under the gesture changed")
        current = self._compositor(view.wid, points)
        if _guard(current) != _guard(view.target) or current["hits"] is not True:
            raise ValueError("View changed, point obscured or outside the window client")
        if time.monotonic() - view.created >= TTL_SECONDS:
            raise ValueError("Expired view")
        if step["op"] in FOREGROUND:
            if view.epoch is None and not self._foreground(view):
                raise ValueError("No active private foreground target")
            if current["popups"] and step.get("key") != "escape":
                raise ValueError("Only escape can dismiss an owned popup")
            if expect and matches(expect, current["caption"], view.elements):
                raise ValueError("Expected effect already present")

    def _dispatch(self, view: View, step: dict) -> dict:
        op = step["op"]
        if op == "press":
            expect = step["expect"]
            result = self.engine.window_semantic_action(
                view.wid,
                view.handles[step["ref"]],
                "press",
                verify_handle=view.handles[expect["ref"]],
                verify_state=expect["state"],
                verify_present=expect["present"],
            )
            return json.loads(result.split("\n", 1)[1])
        if op in EDITS:
            return json.loads(
                self.engine.semantic_text(
                    op,
                    handle=view.handles[step["ref"]],
                    window_id=None if view.gtk_entry else view.wid,
                    require_selection=True,
                    start=step.get("start"),
                    end=step.get("end"),
                    expected=step["expected"],
                    replacement=step.get("replacement"),
                )
            )
        inp = self.engine._get_input()
        if op == "key":
            inp.keyboard_key(step["key"])
        elif op == "type":
            inp.keyboard_type(step["text"])
        else:
            f = view.target["frame"]
            x, y = f["x"] + step["x"], f["y"] + step["y"]
            if op == "click":
                inp.mouse_click(x, y, MouseButton(step.get("button", "left")))
            elif op == "scroll":
                inp.mouse_scroll(x, y, step["delta"])
            elif op == "drag":
                inp.mouse_drag(x, y, f["x"] + step["to_x"], f["y"] + step["to_y"])
            else:
                raise ValueError("Unknown action")
        return report("observed", True, "Foreground input sent; effect not verified")

    def _after(self, old: View, step: dict, image: str) -> View:
        live = old.epoch is not None and step["op"] in FOREGROUND
        deadline = time.monotonic() + (3.0 if live else 2.0)
        attempts = 11 if live else 4
        if step["op"] in FOREGROUND:
            # The caption can precede GTK's focus ring and Chromium's
            # inline spelling feedback. Return a settled image for the next
            # live gesture, keeping its exact pre-dispatch pixel check.
            delay = 0.08
            if live:
                delay = 1.35 if step["op"] == "type" else 0.22
            time.sleep(delay)
        for attempt in range(attempts):
            try:
                current = self._observe(old.wid, old.mode, image, old.gtk_entry)
            except _InMotionError:
                # Applications can update a title or create a popup *during*
                # readback. Discard the torn sample, never repeat the action.
                if (live and not self._available_grant()) or (
                    attempt >= 1 and time.monotonic() >= deadline
                ):
                    raise
                continue
            if old.session is not current.session or any(
                current.target[k] != old.target[k] for k in _IDENTITY
            ):
                raise RuntimeError("Window identity changed")
            if live and current.epoch is None:
                raise RuntimeError("Lost live authorization or exact image during readback")
            if (
                "expect" not in step
                or step["op"] not in FOREGROUND
                or matches(step["expect"], current.target["caption"], current.elements)
                or pixels_changed(old, current, step)
                or time.monotonic() >= deadline
                or attempt + 1 == attempts
            ):
                return current
            # A game or browser can animate for a second before the requested
            # region changes. Poll observations only, with a bounded backoff.
            time.sleep(min(0.35, 0.1 * (attempt + 1)) if live else 0.05)
        raise _InMotionError

    @staticmethod
    def _verify(prior: View, current: View, step: dict, outcome: dict) -> dict:
        """Cross-check the primitive receipt against the state returned to the agent."""
        op = step["op"]
        if op in FOREGROUND:
            if current.target["active"] != current.wid:
                return report("unverified", True, "Foreground target changed")
            if "expect" not in step:
                return outcome
            if matches(step["expect"], current.target["caption"], current.elements):
                return report("verified", True, "Expected transition observed")
            return report("unverified", True, "Expected transition not observed")
        if not outcome["verified"]:
            return outcome
        if any(prior.target[k] != current.target[k] for k in ("active", "pointer")):
            return report("unverified", True, "Native effect observed but focus or pointer changed")
        if op == "press":
            if not matches(step["expect"], current.target["caption"], current.elements):
                return report("unverified", True, "Native state changed during readback")
            return outcome
        ref = step["ref"]
        expected = prior.elements[ref]["text"]
        if op == "set_value":
            expected = step["replacement"]
        elif op == "replace":
            expected = expected[: step["start"]] + step["replacement"] + expected[step["end"] :]
        item = current.elements.get(ref, {})
        if item.get("text") != expected or (
            op == "select" and item.get("selection") != [step["start"], step["end"]]
        ):
            return report("unverified", True, "Editor or native readback changed")
        return outcome

    def _act_live(self, old: View, steps: list[dict], image: str | None) -> Reply:
        grant = self.live
        if (
            not grant
            or self._private()
            or old.epoch is None
            or not old.coordinates
            or not eligible(old.target, grant.target)
            or image == "never"
        ):
            raise ValueError("Requires an authorized live foreground view and window image")
        preflight(steps, old.elements, foreground=True, provider=False, live=True)
        state: dict = {}
        png = None
        current = old
        results = []
        deadline = min(old.created + LIVE_VIEW_SECONDS, grant.deadline)
        self.views.clear()

        def run(step: dict) -> dict:
            nonlocal current
            prior = current
            gesture = LiveGesture(grant, prior, self._compositor)
            gesture.deadline = min(gesture.deadline, deadline)
            try:
                gesture.prepare()
                self._check(prior, step)
                gesture.dispatch(step, lambda: self._check(prior, step, after_hover=True))
                observed = self._after(prior, step, "always")
                gesture.confirm(observed)
                current = observed
                if "changed_region" in step["expect"]:
                    ok = pixels_changed(prior, current, step)
                    reason = "Specified region changed; only the visual difference was verified"
                else:
                    ok = matches(step["expect"], current.target["caption"], current.elements)
                    reason = "Expected transition observed on the same active window"
                outcome = (
                    report("verified", True, reason)
                    if ok
                    else report("unverified", True, "Expected transition not observed")
                )
            except Exception as error:
                if gesture.attempted:
                    reason = "Foreground input or readback interrupted. Inspect before retrying"
                    if gesture.contact_attempted is False and gesture.dispatched:
                        reason = (
                            "Pointer moved but the guard stopped contact. Inspect before retrying"
                        )
                    outcome = report("unverified", True if gesture.dispatched else None, reason)
                else:
                    reason = (
                        str(error) if isinstance(error, ValueError) else "Live guard unavailable"
                    )
                    outcome = report("refused", False, reason)
            outcome["pointer_restored"] = gesture.restored
            if gesture.contact_attempted is not None:
                outcome["contact_attempted"] = gesture.contact_attempted
            return {"op": step["op"], **outcome}

        try:
            with input_lease(), grant.lock:
                for step in steps:
                    results.append(run(step))
                    if not results[-1]["verified"]:
                        break
                if results[-1]["verified"]:
                    try:
                        state, png = self._publish(current, old)
                    except Exception:
                        results[-1].update(
                            report("unverified", True, "Final live view unavailable; inspect again")
                        )
                elif current is not old:
                    state, png = current.state(old), current.png
        except Exception as error:
            reason = str(error) if isinstance(error, ValueError) else "Live guard unavailable"
            if not results:
                results.append(
                    {
                        "op": steps[0]["op"],
                        **report("refused", False, reason),
                        "pointer_restored": None,
                    }
                )
            else:
                results[-1].update(
                    report(
                        "unverified",
                        results[-1]["dispatched"],
                        "Live readback interrupted; inspect again",
                    )
                )
        last = results[-1]
        if not last["verified"]:
            self._revoke()
            state.update(
                foreground=False, live_foreground=False, pointer_input=False, type_input=False
            )
        dispatched = [r["dispatched"] for r in results]
        state.update(
            status=last["status"] if last["verified"] or True not in dispatched[:-1] else "partial",
            verified=last["verified"],
            dispatched=True if True in dispatched else (None if None in dispatched else False),
            reason=last["reason"],
            route="live_portal_foreground",
            steps=results,
            skipped=len(steps) - len(results),
            active_before=old.target["active"],
            pointer_before=old.target["pointer"],
            pointer_restored=next(
                (r["pointer_restored"] for r in results if r["pointer_restored"] is not None), None
            ),
        )
        if "contact_attempted" in results[0]:
            state["contact_attempted"] = results[0]["contact_attempted"]
        return state, png

    def act(
        self,
        token: str,
        steps: list[dict],
        allow_foreground: bool,
        allow_provider: bool,
        image: str | None,
        allow_live_foreground: bool = False,
    ) -> Reply:
        old = self.views.pop(token, None)
        if old is None or time.monotonic() - old.created >= TTL_SECONDS:
            raise ValueError("Unknown, consumed or expired view; inspect again")
        if allow_live_foreground is True:
            if allow_foreground is not False or allow_provider is not False:
                raise ValueError("Never combine live, private foreground or provider permissions")
            return self._act_live(old, steps, image)
        if old.gtk_entry and allow_provider is not True:
            raise ValueError("GTK entry edits require allow_provider for provider-only scope")
        preflight(
            steps,
            old.elements,
            foreground=allow_foreground is True and self._foreground(old),
            provider=bool(old.gtk_entry),
        )
        if old.mode == "text" and any(s["op"] not in EDITS for s in steps):
            raise ValueError("Use text views only for native edits")
        current = old
        results = []
        for step in steps:
            assert current is not None
            op = step["op"]
            attempted = False
            outcome = None
            try:
                self._check(current, step)
                if time.monotonic() >= old.created + TTL_SECONDS:
                    raise ValueError("Batch deadline expired")
                if op == "assert":
                    current = self._after(current, step, image or old.image)
                    ok = matches(step["expect"], current.target["caption"], current.elements)
                    outcome = report(
                        "verified" if ok else "refused",
                        False,
                        "Assertion matched" if ok else "Assertion failed",
                    )
                else:
                    if step.get("ref") and step["ref"] not in current.handles:
                        raise ValueError("Element identity changed")
                    if op == "press" and step["expect"]["ref"] not in current.handles:
                        raise ValueError("No native verification handle")
                    attempted = True
                    outcome = self._dispatch(current, step)
                    prior = current
                    current = self._after(prior, step, image or old.image)
                    outcome = self._verify(prior, current, step, outcome)
            except Exception as error:
                if attempted:
                    if op in FOREGROUND and outcome is None:
                        # A device error may have interrupted a press/release pair.
                        # Disconnect the virtual seat before accepting another call.
                        backend, self.engine._input = self.engine._input, None
                        if backend:
                            with contextlib.suppress(Exception):
                                backend.close()
                    outcome = report(
                        "unverified",
                        outcome["dispatched"] if outcome else None,
                        "Dispatch or readback incomplete; inspect before retrying",
                    )
                else:
                    reason = str(error) if isinstance(error, ValueError) else "Target unavailable"
                    outcome = report("refused", False, reason)
                current = None
            results.append({"op": op, **outcome})
            if not outcome["verified"]:
                break
        state: dict
        try:
            state, png = self._publish(current, old) if current is not None else ({}, None)
        except Exception:
            # Never turn a malformed frame after dispatch into a retryable refusal.
            state, png = (
                dict[str, Any](observation_error="View could not be encoded; inspect again"),
                None,
            )
        dispatched = [r["dispatched"] for r in results]
        status = results[-1]["status"]
        if status in {"refused", "unverified"} and True in dispatched[:-1]:
            status = "partial"
        state.update(
            status=status,
            steps=results,
            skipped=len(steps) - len(results),
            verified=status == "verified",
            dispatched=True if True in dispatched else (None if None in dispatched else False),
            active_before=old.target["active"],
            pointer_before=old.target["pointer"],
        )
        return state, png
