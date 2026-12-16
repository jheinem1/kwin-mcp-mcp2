"""The bounded grammar and preflight checks for the agent profile."""

from __future__ import annotations

import math
from typing import Any

from kwin_mcp.semantic_actions import OBSERVABLE_STATES
from kwin_mcp.text_edit import valid_edit, valid_text

POINTER = frozenset({"click", "scroll", "drag"})
FOREGROUND = POINTER | {"key", "type"}
EDITS = frozenset({"select", "replace", "set_value"})
# No clipboard, shell or desktop/window management shortcuts.
KEYS = frozenset(
    {
        "escape",
        "tab",
        "shift+tab",
        "up",
        "down",
        "left",
        "right",
        "home",
        "end",
        "pageup",
        "pagedown",
        "f10",
        "menu",
        "enter",
        "ctrl+b",
        "ctrl+m",
        "ctrl+f",
        "ctrl+l",
        "ctrl+a",
        "space",
        "backspace",
        "ctrl+home",
        "ctrl+end",
        "ctrl+tab",
        "ctrl+shift+tab",
        "ctrl+pageup",
        "ctrl+pagedown",
    }
)
_REQUIRED = {
    "assert": {"expect"},
    "press": {"ref", "expect"},
    "key": {"key"},
    "type": {"text"},
    "click": {"x", "y"},
    "drag": {"x", "y", "to_x", "to_y"},
    "scroll": {"x", "y", "delta"},
    "select": {"ref", "start", "end", "expected"},
    "replace": {"ref", "start", "end", "expected", "replacement"},
    "set_value": {"ref", "expected", "replacement"},
}


def path(step: dict) -> list[tuple[int, int]]:
    """Image-local points used to check the exact KWin hit target before EIS."""
    if step["op"] not in POINTER:
        return []
    x, y = step["x"], step["y"]
    if step["op"] != "drag":
        return [(x, y)]
    dx, dy = step["to_x"] - x, step["to_y"] - y
    distance = math.hypot(dx, dy)
    if not 1 <= distance <= 1024:
        raise ValueError("Drag must span 1..1024 pixels")
    n = max(10, int(distance / 10))
    return [(round(x + dx * i / n), round(y + dy * i / n)) for i in range(n + 1)]


def _check_expect(expect: Any, elements: dict, *, native: bool, live: bool) -> None:
    if isinstance(expect, dict):
        if live and set(expect) == {"changed_region"}:
            rect = expect["changed_region"]
            if (
                isinstance(rect, list)
                and len(rect) == 4
                and all(type(v) is int and 0 <= v < 32768 for v in rect)
                and min(rect[2:]) >= 4
                and 48 <= rect[2] * rect[3] <= 1024 * 1024
            ):
                return
            raise ValueError("Use a bounded changed_region of [x,y,width,height] in the client")
        if set(expect) == {"ref", "state", "present"}:
            ref, state = expect["ref"], expect["state"]
            if (
                isinstance(ref, str)
                and "states" in elements.get(ref, {})
                and isinstance(state, str)
                and state in OBSERVABLE_STATES
                and type(expect["present"]) is bool
            ):
                return
        elif not native and set(expect) in ({"title_contains"}, {"label"}):
            value = next(iter(expect.values()))
            if valid_text(value, 120) and value:
                return
    raise ValueError("Expected a visible label, title_contains, or a known ref/state/present")


def matches(expect: dict, title: str, elements: dict[str, dict]) -> bool:
    if "changed_region" in expect:
        return False  # requires two independently captured frames
    if "title_contains" in expect:
        return expect["title_contains"] in title
    if "label" in expect:
        return any(e.get("label") == expect["label"] for e in elements.values())
    item = elements.get(expect["ref"])
    return (
        item is not None
        and "states" in item
        and (expect["state"] in item["states"]) is expect["present"]
    )


def preflight(
    steps: list[dict],
    elements: dict,
    *,
    foreground: bool,
    provider: bool,
    live: bool = False,
) -> None:
    """Reject malformed or unauthorized tails before any prefix is dispatched."""
    if not 1 <= len(steps) <= 5:
        raise ValueError("Use one to five steps")
    if live and len(steps) != 1:
        raise ValueError("Live permission is for one foreground step per view")
    for index, step in enumerate(steps):
        op = step.get("op")
        if not isinstance(op, str) or op not in _REQUIRED:
            raise ValueError("Unknown operation")
        required = _REQUIRED[op] | {"op"}
        allowed = required | ({"expect"} if op in FOREGROUND else set())
        if op == "click":
            allowed.add("button")
        if not required <= step.keys() <= allowed:
            raise ValueError(f"Invalid fields for {op}")
        if live and (op not in FOREGROUND or "expect" not in step):
            raise ValueError("Live input requires one foreground action and a verifiable expect")
        if "expect" in step:
            _check_expect(step["expect"], elements, native=op == "press", live=live)
        if "ref" in step:
            ref = step["ref"]
            if not isinstance(ref, str) or op not in elements.get(ref, {}).get("actions", []):
                raise ValueError("Unknown element or unsupported operation in this view")
        if op in EDITS and not valid_edit(
            op,
            step.get("start"),
            step.get("end"),
            step.get("expected"),
            step.get("replacement"),
            exact=not provider,
        ):
            raise ValueError("Unsupported native text edit or range")
        if op in FOREGROUND:
            if not foreground:
                raise ValueError("Requires explicit permission for the active foreground route")
            if "expect" not in step and index != len(steps) - 1:
                raise ValueError("Unverified input must be the last step")
            if op == "key" and (not isinstance(step["key"], str) or step["key"] not in KEYS):
                raise ValueError("Unsupported navigation key")
            if op == "type":
                text = step["text"]
                if (
                    not isinstance(text, str)
                    or not 1 <= len(text) <= 128
                    or not text.isprintable()
                    or (not live and not text.isascii())
                ):
                    raise ValueError("Use 1..128 printable characters (ASCII in virtual sessions)")
            if op in POINTER:
                if index:
                    raise ValueError("Pointer input requires a new, visible image for each gesture")
                for key in {"x", "y", "to_x", "to_y"} & step.keys():
                    if type(step[key]) is not int or not 0 <= step[key] < 32768:
                        raise ValueError("Expected integer image pixels")
                if step.get("button", "left") not in ("left", "right"):
                    raise ValueError("Expected a left or right click")
                if op == "scroll" and (
                    type(step["delta"]) is not int or not 1 <= abs(step["delta"]) <= 12
                ):
                    raise ValueError("Scroll delta must be ±1..12 steps")
                path(step)
