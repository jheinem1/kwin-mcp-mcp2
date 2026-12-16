"""Single-view foreground actions on a portal-authorized, already active window."""

from __future__ import annotations

import io
import itertools
import math
import time
from typing import TYPE_CHECKING

from PIL import Image, ImageChops

from kwin_mcp.agent_steps import path

if TYPE_CHECKING:
    from collections.abc import Callable

    from kwin_mcp.agent import View
    from kwin_mcp.portal import RemoteDesktop

LIVE_VIEW_SECONDS = 15
QUIET_SECONDS = 0.750
_CHANNEL_CHANGE = 32
# A caption can legitimately change as a result of the action. Never loosen
# the UUID, process, owner, desktop, layout, client, focus or popup checks.
_BINDING = (
    "window_id",
    "pid",
    "app",
    "compositor_owner",
    "desktop",
    "activity",
    "output",
    "outputs",
    "scale",
    "client",
    "frame",
)


def eligible(target: dict, binding: dict) -> bool:
    # Never use a portal prompt, lock greeter or system authentication
    # assistant as the target of another foreground authorization.
    app = target["app"].casefold()
    return (
        target.get("live_safe") is True
        and bool(app)
        and not app.startswith(
            (
                "org.freedesktop.impl.portal.",
                "xdg-desktop-portal",
                "pinentry",
                "polkit-kde",
                "org.kde.polkit",
                "kscreenlocker",
                "org.kde.kscreenlocker",
                "org.kde.kwalletd",
            )
        )
        and target["active"] == target["window_id"]
        and not target["popups"]
        and all(target[k] == binding[k] for k in _BINDING)
        and len(target["pointer"]) == 2
        and all(type(n) is int for n in target["pointer"])
    )


def client_rect(target: dict) -> tuple[int, int, int, int] | None:
    """The inner client rectangle in pixels on a confirmed native frame."""
    client, frame = target["client"], target["frame"]
    scale = target["scale"]
    if type(scale) not in (int, float) or not 0 < scale <= 8:
        return None
    if any(
        type(n) not in (int, float) or not math.isfinite(n)
        for r in (client, frame)
        for n in r.values()
    ):
        return None
    left = (client["x"] - frame["x"]) * scale
    top = (client["y"] - frame["y"]) * scale
    # For example KWin can return 479.99999999999994 for a 480px client.
    if any(abs(n - round(n)) > 1e-7 for n in (left, top)):
        return None
    x, y = round(left), round(top)
    width = math.floor(client["width"] * scale + 1e-7)
    height = math.floor(client["height"] * scale + 1e-7)
    if not (
        0 <= x < x + width <= frame["width"] * scale + 1e-7
        and 0 <= y < y + height <= frame["height"] * scale + 1e-7
    ):
        return None
    return x, y, width, height


def _client(target: dict) -> tuple[int, int, int, int]:
    rect = client_rect(target)
    if not rect:
        raise ValueError("Unsupported client geometry")
    x, y, width, height = rect
    return x, y, x + width, y + height


def region(view: View, step: dict) -> tuple[int, int, int, int] | None:
    rect = step["expect"].get("changed_region")
    if rect is None:
        return None
    x, y, w, h = rect
    x1, y1, x2, y2 = _client(view.target)
    if not (x1 <= x < x + w <= x2 and y1 <= y < y + h <= y2):
        raise ValueError("Verification region is outside the observed window client")
    return x, y, x + w, y + h


def _significant(delta: Image.Image) -> Image.Image:
    return delta.point(lambda c: 255 if c >= _CHANNEL_CHANGE else 0)


def pixels_changed(before: View, after: View, step: dict) -> bool:
    """Verify only the specified visual transition. A difference is not intent."""
    box = region(before, step)
    if not box or not before.png or not after.png or before.size != after.size:
        return False
    with Image.open(io.BytesIO(before.png)) as a, Image.open(io.BytesIO(after.png)) as b:
        delta = ImageChops.difference(a.crop(box).convert("RGB"), b.crop(box).convert("RGB"))
        red, green, blue = delta.split()
        changed = _significant(ImageChops.lighter(ImageChops.lighter(red, green), blue))
        bounds = changed.getbbox()
        return bool(
            bounds
            and bounds[2] - bounds[0] >= 4
            and bounds[3] - bounds[1] >= 4
            and changed.histogram()[255] >= 48
        )


class PossibleCaretChangeError(ValueError):
    """Permit another observation, never dispatch on a different frame."""


def check_frame(view: View, png: bytes, step: dict, *, after_hover: bool = False) -> None:
    """Check the previously shown frame, including negative visual evidence."""
    if not view.png or not view.coordinates:
        raise ValueError("Live input needs a fresh, scale-verified window image")
    points = path(step)
    left, top, right, bottom = _client(view.target)
    if any(not (left <= x < right and top <= y < bottom) for x, y in points):
        raise ValueError("Gesture must stay inside the observed client")
    # Native controls can legitimately highlight on hover. A caller-specified
    # verification region, however, must still be unchanged before contact.
    boxes = [(x - 16, y - 16, x + 17, y + 17) for x, y in points] or [_client(view.target)]
    box = region(view, step)
    if box:
        boxes.append(box)
    with Image.open(io.BytesIO(view.png)) as a, Image.open(io.BytesIO(png)) as b:
        if a.size != b.size or a.mode != b.mode or a.size != view.size:
            raise ValueError("Window image changed size or format")
        for area in boxes:
            old, new = a.crop(area), b.crop(area)
            change = ImageChops.difference(old, new)
            delta = change.getbbox(alpha_only=False)
            if delta:
                if (
                    after_hover
                    and area != box
                    and not _significant(change).getbbox(alpha_only=False)
                ):
                    continue
                if not points and delta[2] - delta[0] <= 3 and delta[3] - delta[1] <= 64:
                    raise PossibleCaretChangeError(
                        "Client pixels changed; inspect the focused field"
                    )
                raise ValueError("Window control or verification pixels changed")


class LiveGesture:
    """Guard every input boundary and distinguish refusal from partial delivery."""

    def __init__(self, grant: RemoteDesktop, view: View, query: Callable) -> None:
        self.grant = grant
        self.view = view
        self.query = query
        self.pointer = view.target["pointer"]
        self.epoch = view.epoch
        self.attempted = False
        self.dispatched = False
        self.contact_attempted: bool | None = None
        self.restored: bool | None = None
        self.deadline = min(view.created + LIVE_VIEW_SECONDS, grant.deadline)

    def _check(self, points: list[tuple[int, int]], *, after: bool = False) -> dict:
        current = self.query(self.view.wid, points)
        if (
            not eligible(current, self.grant.target)
            or current["hits"] is not True
            or len(current["contacts"]) != len(points)
            or any(len(p) != 2 or any(type(n) is not int for n in p) for p in current["contacts"])
            or current["pointer"] != self.pointer
            or (not after and current["caption"] != self.view.target["caption"])
        ):
            raise ValueError("Focus, pointer, window or hit target changed")
        if self.grant.check() != self.epoch or not self.grant.idle.idle:
            raise ValueError("Seat activity detected since inspection")
        if time.monotonic() >= self.deadline:
            raise ValueError("Expired live view or action deadline")
        return current

    def prepare(self) -> None:
        if self.epoch is None or not self.view.coordinates:
            raise ValueError("Live input requires a new authorized window image")
        elapsed = time.monotonic() - self.view.created
        if elapsed < QUIET_SECONDS:
            time.sleep(QUIET_SECONDS - elapsed)
        self._check([])

    def _send(self, send: Callable, *args: object, activity: bool = True) -> None:
        self.attempted = True
        send(*args)
        self.dispatched = True
        # KWin also sees our own framed input as activity. Accept only that
        # burst, ordered by an EIS ping and Wayland sync. Never wait out a user.
        self.epoch = self.grant.check(sent_frame=activity)

    def _move(self, point: list[int]) -> None:
        if self.pointer == point:
            return
        self._send(self.grant.sender.pointer_move_absolute, *point)
        self.pointer = point

    def dispatch(self, step: dict, check_hover: Callable[[], None]) -> None:
        sender = self.grant.sender
        points = path(step)
        op = step["op"]
        if not points:
            x, y, right, bottom = _client(self.view.target)
            self._check([((x + right) // 2, (y + bottom) // 2)])
            if op == "type":
                if not sender.can_type:
                    raise ValueError("Portal EIS text device unavailable")
                # KWin's text commit does not count as a physical input burst.
                self._send(sender.type_text, step["text"], activity=False)
            elif op == "key":
                self._send(sender.key, step["key"])
            else:
                raise ValueError("Unknown live input")
            return
        self.contact_attempted = False
        if not sender.matches_outputs(self.view.target["outputs"]):
            raise ValueError("EIS regions do not match the compositor layout")
        origin = self.pointer
        contacts = self._check(points)["contacts"]
        self.restored = False
        self._move(contacts[0])
        # Moving can redirect focus or open a popup. Check again before contact.
        if self.pointer != origin:
            time.sleep(0.05)
            self._check(points)
            check_hover()
        if self._check(points)["contacts"] != contacts:
            raise ValueError("Gesture mapping changed")
        if op == "scroll":
            self.contact_attempted = True
            self._send(sender.scroll, step["delta"])
        elif op in {"click", "drag"}:
            button = step.get("button", "left")
            # Limit the duration of a held button independently of readback.
            view_deadline = self.deadline
            self.deadline = min(view_deadline, time.monotonic() + 3.0)
            try:
                self.contact_attempted = True
                self._send(sender.click_button, button, True)
                for previous, point in itertools.pairwise(points):
                    segment = self._check([previous, point])["contacts"]
                    if segment[0] != self.pointer:
                        raise ValueError("Drag position changed")
                    self._move(segment[1])
                self._check([points[-1]], after=True)
            finally:
                # Even if focus or a device is lost, balance only our own
                # pending button. Never reactivate or aim at a different window.
                self._send(sender.click_button, button, False)
                self.deadline = view_deadline
        else:
            raise ValueError("Unknown live pointer input")
        # Do not steal the pointer back from a user or a new foreground window.
        self._check([points[-1]], after=True)
        self._move(origin)
        self._check([], after=True)
        self.restored = True

    def confirm(self, current: View) -> None:
        if (
            not current.coordinates
            or current.size != self.view.size
            or not eligible(current.target, self.grant.target)
            or current.target["pointer"] != self.pointer
            or current.epoch != self.epoch
        ):
            raise ValueError("Live effect could not be observed on the same active window")
        if self._check([], after=True)["caption"] != current.target["caption"]:
            raise ValueError("Caption changed during verification")
