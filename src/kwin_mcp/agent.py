"""Small, scoped agent interactions layered on the existing KWin and AT-SPI guards."""

from __future__ import annotations

import contextlib
import hmac
import io
import json
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageChops

from kwin_mcp.agent_steps import EDITS, FOREGROUND, matches, path, preflight
from kwin_mcp.core import AutomationEngine
from kwin_mcp.input import MouseButton
from kwin_mcp.screenshot import capture_window_dbus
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
    return {k: v for k, v in target.items() if k not in {"pointer", "hits"}}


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

    @property
    def wid(self) -> str:
        return self.target["window_id"]

    @property
    def coordinates(self) -> bool:
        f = self.target["frame"]
        return (
            self.png is not None
            and self.target["scale"] == 1
            and self.size == (f["width"], f["height"])
            and all(type(v) is int for v in f.values())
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
                c, f = t["client"], t["frame"]
                state["client_xywh"] = [c["x"] - f["x"], c["y"] - f["y"], c["width"], c["height"]]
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

    def close(self) -> None:
        self.views.clear()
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

    def desktop(self, action: str, command: str = "") -> Reply:
        if command and action not in {"start", "launch"}:
            raise ValueError("Only start or launch accepts a command")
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
        return self.windows()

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
        return {
            "status": "ok" if ready else "timeout",
            "session": "virtual" if self._private() else "attached",
            "foreground_available": self._private() and self.engine._input is not None,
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

    def _capture(self, target: dict) -> tuple[dict, bytes]:
        info = self.engine._get_session().info
        if info is None:
            raise RuntimeError("No current session")
        return capture_window_dbus(
            info.dbus_address,
            target["window_id"],
            owner=target["compositor_owner"],
        )

    def _observe(self, wid: str, mode: str, image: str, gtk_entry: str) -> View:
        session = self.engine._get_session()
        view = View(session, self._compositor(wid), mode, image, gtk_entry)
        self._semantics(view)
        if image == "always" or (
            image == "auto"
            and mode != "text"
            and not any(e.get("actions") for e in view.elements.values())
        ):
            try:
                size, view.png = self._capture(view.target)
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
        state["foreground"] = self._foreground(view)
        state["pointer_input"] = state["foreground"] and view.coordinates and not state["popup"]
        if state["foreground"] and state["popup"]:
            state["keys_only"] = ["escape"]
        expires = int(view.created + TTL_SECONDS - time.monotonic())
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

    def _check(self, view: View, step: dict) -> None:
        if self.engine._get_session() is not view.session:
            raise ValueError("Session changed")
        expect = step.get("expect", {})
        if step["op"] in FOREGROUND and expect and "title_contains" not in expect:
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
        if points:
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
            if not self._foreground(view):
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
        deadline = time.monotonic() + 2.0
        if step["op"] in FOREGROUND:
            time.sleep(0.08)
        for attempt in range(4):
            try:
                current = self._observe(old.wid, old.mode, image, old.gtk_entry)
            except _InMotionError:
                # Applications can update a title or create a popup *during*
                # readback. Discard the torn sample, never repeat the action.
                if attempt >= 1 and time.monotonic() >= deadline:
                    raise
                continue
            if old.session is not current.session or any(
                current.target[k] != old.target[k] for k in _IDENTITY
            ):
                raise RuntimeError("Window identity changed")
            if (
                "expect" not in step
                or step["op"] not in FOREGROUND
                or matches(step["expect"], current.target["caption"], current.elements)
                or time.monotonic() >= deadline
                or attempt == 3
            ):
                return current
            time.sleep(0.05)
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

    def act(
        self,
        token: str,
        steps: list[dict],
        allow_foreground: bool,
        allow_provider: bool,
        image: str | None,
    ) -> Reply:
        old = self.views.pop(token, None)
        if old is None or time.monotonic() - old.created >= TTL_SECONDS:
            raise ValueError("Unknown, consumed or expired view; inspect again")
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
        try:
            state, png = self._publish(current, old) if current is not None else ({}, None)
        except Exception:
            # Never turn a malformed frame after dispatch into a retryable refusal.
            state, png = {"observation_error": "View could not be encoded; inspect again"}, None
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
