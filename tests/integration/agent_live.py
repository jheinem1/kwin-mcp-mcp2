"""Public MCP conformance on ordinary app windows. Disposable guest only.

A human handles the KDE prompt in a manual run. The optional ticket in the
private CI harness is specific to its synthetic portal provider and child PID.
No client code clicks an authorization dialog or injects input outside act.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from agent_client import Client
from PIL import Image

FIXTURES = Path(__file__).resolve().parent / "live"


def emit(label, **fields):
    print(json.dumps({"case": label, **fields}), flush=True)


def denied(result):
    assert result.get("status") == "refused" and result["dispatched"] is False, result


@contextmanager
def app(name, out):
    if name in {"qt", "gtk", "races"}:
        argv = [sys.executable, str(FIXTURES / "native.py"), name, str(out)]
    elif name == "electron":
        argv = [
            os.environ["ELECTRON"],
            "--ozone-platform=wayland",
            f"--user-data-dir={out / 'electron'}",
            str(FIXTURES / "electron.cjs"),
        ]
    else:
        profile = out / "ladybird"
        (profile / "config").mkdir(parents=True)
        (profile / "config/Settings.json").write_text('{"firstRunComplete":true}')
        argv = [
            "flatpak",
            "run",
            "--user",
            f"--filesystem={out}",
            f"--filesystem={FIXTURES}:ro",
            "org.ladybird.Ladybird",
            f"--profile-path={profile}",
            (FIXTURES / "page.html").as_uri(),
        ]
    with (out / "app.log").open("w") as log:
        proc = subprocess.Popen(argv, stdout=log, stderr=log)
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def markers(image: Path):
    # Locate the synthetic controls in the window PNG without querying the DOM.
    with Image.open(image) as png:
        pixels = png.convert("RGB")

        def point(color):
            samples = [
                (x, y)
                for y in range(0, png.height, 4)
                for x in range(0, png.width, 4)
                if pixels.getpixel((x, y)) == color
            ]
            assert len(samples) > 40, (color, image)
            xs, ys = zip(*samples, strict=True)
            return (min(xs) + max(xs)) // 2, (min(ys) + max(ys)) // 2

        return [
            point(c)
            for c in [
                (20, 62, 134),
                (115, 72, 117),
                (0, 119, 101),
                (156, 62, 36),
                (53, 86, 116),
                (66, 89, 112),
            ]
        ]


def ready_windows(client, count, *, inactive=None):
    # Electron can paint its first document before creating the other window.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        state = client.call("windows", title_contains="Boat window ready", timeout_ms=500)
        rows = [w for w in state["windows"] if "Boat window ready" in w["title"]]
        if state["status"] == "ok" and len(rows) == count and state["active"] != inactive:
            return state
        time.sleep(0.1)
    raise TimeoutError(f"Waiting for {count} visible fixture windows")


def run(client, out, name, ticket, expected_scale, outputs):
    from kwin_mcp.windows import run_window_operation

    observed = client.call("desktop", action="attach")
    assert observed.get("session") == "attached" and not observed["foreground_available"], observed
    assert observed["live_foreground_window"] is None
    count = 1 if name == "ladybird" and outputs == 1 else 2
    ready = ready_windows(client, count)
    emit("discovery", inventory=ready)
    wid = ready["active"]
    assert ready["status"] == "ok" and wid, ready
    siblings = [
        w for w in ready["windows"] if w["window_id"] != wid and "Boat window ready" in w["title"]
    ]
    if name != "ladybird" or outputs == 2:
        assert len(siblings) == 1
    if outputs == 2:
        # Independently confirm placement in the VM. All actual controls and
        # their readback go through the installed MCP entry point.
        window = run_window_operation(
            "agent_target", window_id=wid, env=os.environ.copy(), require_unlocked=True
        )
        emit("placement", **{k: window[k] for k in ("output", "outputs", "frame", "pointer")})
        assert len(window["outputs"]) == 2 and window["output"] == "Virtual-1"
        assert window["pointer"][0] < 1440 <= window["frame"]["x"]
        peer = run_window_operation(
            "agent_target",
            window_id=siblings[0]["window_id"],
            env=os.environ.copy(),
            require_unlocked=True,
        )
        assert peer["frame"] == window["frame"] and peer["caption"] == window["caption"]
        assert peer["pid"] != window["pid"]
    if ticket:
        (ticket / "client.pid").write_text(str(client.process.pid))

    def inspect(window=wid):
        return client.call("inspect_window", window_id=window, mode="visual", image="always")

    def authorize():
        if ticket:
            (ticket / "permit-next").write_text(str(client.process.pid))
        return client.call("desktop", action="authorize", window_id=wid)

    key = {"op": "key", "key": "enter", "expect": {"title_contains": "entered"}}
    for flags in ({"allow_foreground": True}, {"allow_live_foreground": True}):
        before = inspect()
        assert not before["live_foreground"] and not before["pointer_input"] and client.image
        denied(client.call("act", view=before["view"], steps=[key], **flags))
    if siblings:
        other = siblings[0]["window_id"]
        assert not inspect(other)["live_foreground"] and client.image
        denied(client.call("desktop", action="authorize", window_id=other))
    if ticket:
        denied(client.call("desktop", action="authorize", window_id=wid))
    emit("read-only-and-denied", ok=True, siblings=len(siblings))
    auth = authorize()
    emit("authority", result=auth)
    assert auth.get("live_foreground") and auth["pointer_input"] and auth["type_input"], auth
    assert auth["image_scale"] == expected_scale
    if siblings:
        decoy = inspect(siblings[0]["window_id"])
        assert not decoy["live_foreground"] and client.image
        denied(client.call("act", view=decoy["view"], steps=[key], allow_live_foreground=True))
    for flags in (
        {},
        {"allow_foreground": True},
        {"allow_foreground": True, "allow_live_foreground": True},
        {"allow_provider": True, "allow_live_foreground": True},
    ):
        denied(client.call("act", view=inspect()["view"], steps=[key], **flags))
    for value in (1, "true"):
        invalid = client.rpc(
            "tools/call",
            {
                "name": "act",
                "arguments": {
                    "view": inspect()["view"],
                    "steps": [key],
                    "allow_live_foreground": value,
                },
            },
        )
        assert invalid.get("isError") or not json.loads(invalid["content"][0]["text"])["dispatched"]
    view = inspect()
    assert client.image
    indicator = None
    if name in {"qt", "gtk"}:
        left, top, w, h = view["client_xywh"]
        scale = view["image_scale"]
        assert (w, h) == (640 * scale, 480 * scale)
        button, field, start, end, pane = [
            (left + round(x * scale), top + round(y * scale))
            for x, y in [(100, 45), (126, 110), (34, 167), (456, 167), (180, 300)]
        ]
    else:
        button, field, start, end, pane, indicator = markers(client.image)
    steps = [
        ("clicked", {"op": "click", "x": button[0], "y": button[1]}),
        ("editing", {"op": "click", "x": field[0], "y": field[1]}),
        ("typed", {"op": "type", "text": "Boat 42 é🧪"}),
        ("entered", {"op": "key", "key": "enter"}),
        ("dragged", {"op": "drag", "x": start[0], "y": start[1], "to_x": end[0], "to_y": end[1]}),
        ("scrolled", {"op": "scroll", "x": pane[0], "y": pane[1], "delta": 3}),
    ]
    for expected, fields in steps:
        step = dict(**fields, expect={"title_contains": "Boat window " + expected})
        if expected == "clicked" and indicator:
            # Exercise a visual transition separately from the title assertion below.
            step["expect"] = {"changed_region": [indicator[0] - 42, indicator[1] - 12, 84, 24]}
        args = dict(view=view["view"], steps=[step], allow_live_foreground=True)
        result = client.call("act", **args)
        emit(
            expected,
            status=result["status"],
            reason=result.get("reason"),
            sent=result.get("dispatched"),
            seconds=client.times[-1],
            title=result.get("title"),
        )
        assert result["status"] == "verified" and result["verified"] and result["dispatched"], (
            result
        )
        assert result["active_before"] == result["window_id"] == result["active"] == wid
        assert "Boat window " + expected in result["title"]
        assert result["pointer_before"] == result["pointer"] == ready["pointer"]
        assert result["route"] == "live_portal_foreground" and client.image
        if fields["op"] in {"click", "drag", "scroll"}:
            assert result["contact_attempted"] and result["pointer_restored"]
        denied(client.call("act", **args))
        view = result
    result = client.call("windows")
    assert all(w in result["windows"] for w in siblings)
    if ticket and siblings:
        # Simulate an independent focus change in the private fixture. Both
        # windows stay open. The old view must fail even after focus returns.
        for target in (siblings[0]["window_id"], wid):
            changed = run_window_operation("activate", window_id=target, env=os.environ.copy())
            assert changed["verified_active"]
        stale = client.call("act", view=view["view"], steps=[key], allow_live_foreground=True)
        denied(stale)
        assert not client.call("windows")["foreground_available"]
        emit("intervening-focus", status=stale["status"], sent=stale["dispatched"])
    assert client.call("desktop", action="revoke")["status"] == "revoked"
    denied(client.call("act", view=view["view"], steps=[key], allow_live_foreground=True))
    assert not inspect()["live_foreground"]
    if name in {"qt", "gtk"}:
        events = [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]
        assert len({e[0] for e in events}) == 1, events
        assert [e[1] for e in events] == [s[0] for s in steps], events
    emit("completed", toolkit=name, gestures=len(steps), unchanged_siblings=len(siblings))


def require_guest():
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    if (
        not runtime.name.startswith("kwin-mcp-conformance-")
        or os.environ.get("WAYLAND_DISPLAY") != "wayland-conformance"
        or not Path("/sys/class/dmi/id/product_name").read_text().startswith("Standard PC (Q35")
    ):
        raise SystemExit("Run in a dedicated, disposable Q35 VM conformance session only")
    return runtime


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name", choices=["qt", "gtk", "electron", "ladybird"])
    parser.add_argument("out", type=Path)
    parser.add_argument("--private-test-provider", action="store_true")
    parser.add_argument("--scale", type=float, default=1)
    parser.add_argument("--outputs", type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    runtime = require_guest()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    with ExitStack() as stack:
        if args.outputs == 2:
            assert args.name == "ladybird" and args.private_test_provider
            sibling = args.out / "sibling"
            sibling.mkdir()
            stack.enter_context(app(args.name, sibling))
        client = stack.enter_context(Client(args.out / "mcp"))
        if args.outputs == 2:
            client.call("desktop", action="attach")
            first = ready_windows(client, 1)
        stack.enter_context(app(args.name, args.out))
        if args.outputs == 2:
            ready_windows(client, 2, inactive=first["active"])
            client.call("desktop", action="stop")
        run(
            client,
            args.out,
            args.name,
            runtime if args.private_test_provider else None,
            args.scale,
            args.outputs,
        )
