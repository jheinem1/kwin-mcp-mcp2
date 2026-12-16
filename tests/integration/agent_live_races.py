"""Negative MCP cases on the CI fixture's private KWin and independent Qt event log."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import dbus
from agent_client import Client
from agent_live import app, denied, emit, require_guest

from kwin_mcp.seat_idle import input_lease
from kwin_mcp.windows import run_window_operation


def wait(condition, reason):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise TimeoutError(reason)


def run(out, client, runtime):
    client.call("desktop", action="attach")
    ready = client.call("windows", title_contains="Boat window ready", timeout_ms=10000)
    assert len(ready["windows"]) == 2 and ready["status"] == "ok"
    wid, peer = (w["window_id"] for w in ready["windows"])
    assert wid == ready["active"] and wid != peer
    first, second = [
        run_window_operation(
            "agent_target", window_id=w, env=os.environ.copy(), require_unlocked=True
        )
        for w in (wid, peer)
    ]
    assert first["pid"] == second["pid"] and first["caption"] == second["caption"]
    assert first["app"] == "kwin-mcp-qt-fixture"

    def journal():
        path = out / "events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def control(action):
        tmp = out / "request.new"
        tmp.write_text(action)
        tmp.rename(out / "request")
        wait(lambda: not (out / "request").exists(), action)
        time.sleep(0.22)

    def grant(actor=client):
        pid = str(actor.process.pid)
        (runtime / "client.pid").write_text(pid)
        (runtime / "permit-next").write_text(pid)
        view = actor.call("desktop", action="authorize", window_id=wid)
        assert view.get("live_foreground") and view["pointer_input"], view
        return view

    def activate(window):
        # Independent user-focus change in the owned fixture, never used
        # by the production foreground route.
        result = run_window_operation("activate", window_id=window, env=os.environ.copy())
        assert result["verified_active"]
        assert client.call("windows")["active"] == window

    def observe():
        return client.call("inspect_window", window_id=wid, mode="visual")

    def act(view, step, actor=client):
        return actor.call("act", view=view["view"], steps=[step], allow_live_foreground=True)

    def refusal(case, view, step):
        before = journal()
        result = act(view, step)
        emit(
            case,
            status=result.get("status"),
            sent=result.get("dispatched"),
            reason=result["reason"],
        )
        denied(result)
        assert before == journal()
        assert not client.call("windows").get("live_foreground_window")

    view = grant()
    x, y, w, h = view["client_xywh"]
    assert (w, h) == (640, 480)
    click = {"op": "click", "x": x + 100, "y": y + 45, "expect": {"title_contains": "clicked"}}
    key = {"op": "key", "key": "enter", "expect": {"title_contains": "entered"}}
    with input_lease():
        refusal("busy-lease", view, click)

    if sys.argv[2:] == ["expiry"]:
        view = grant()
        assert 0 < view["expires_in"] <= 15
        time.sleep(15.5)
        refusal("expired-view", view, click)
        view = grant()
        assert 0 < view["live_expires_in"] <= 120
        log = runtime / "backend.log"
        closed = log.read_text().count("CLOSED")
        start = time.monotonic()
        # No further MCP calls until the backend sees the session close.
        while time.monotonic() - start < 125 and log.read_text().count("CLOSED") == closed:
            time.sleep(0.25)
        elapsed = time.monotonic() - start
        emit("idle-teardown", seconds=elapsed)
        assert 118 <= elapsed <= 124 and log.read_text().count("CLOSED") == closed + 1
        assert not client.call("windows")["foreground_available"]
        assert not observe()["live_foreground"]
        refusal("expired-grant", view, click)
        assert not journal()
        return

    view = grant()
    # Switch away and straight back without any intervening agent requests.
    for window in (peer, wid):
        change = run_window_operation("activate", window_id=window, env=os.environ.copy())
        assert change["verified_active"]
    refusal("transient-focus-loss", view, click)
    assert client.call("windows")["active"] == wid

    view = grant()
    change = run_window_operation("activate", window_id=peer, env=os.environ.copy())
    assert change["verified_active"]
    refusal("same-title-sibling-active", view, key)
    assert client.call("windows")["active"] == peer
    activate(wid)

    # Each independent actor obtains its own, one-use fixture permission.
    # Both events leave the same active UUID, caption and pointer position.
    for what, step in (
        ("keyboard", dict(key, key="end")),
        ("pointer", dict(click, x=x + 608, y=y + 68)),
    ):
        view = grant()
        with Client(out / f"actor-{what}") as second_actor:
            second_actor.call("desktop", action="attach")
            other_view = grant(second_actor)
            result = act(other_view, step, second_actor)
            assert result["status"] == "unverified" and result["dispatched"] is True, result
            assert result["active"] == wid and result["pointer"] == view["pointer"], result
            assert result["title"] == view["title"]
        if what == "pointer":
            # A fresh observation cannot silently re-arm after a takeover.
            assert not observe()["live_foreground"]
        refusal(f"intervening-{what}", view, click)

    control("cover")
    activate(wid)
    hit = run_window_operation(
        "agent_target",
        window_id=wid,
        env=os.environ.copy(),
        require_unlocked=True,
        points=[(click["x"], click["y"])],
    )
    assert hit["active"] == wid and not hit["hits"] and not hit["popups"], hit
    view = grant()
    refusal("occluded-contact", view, click)
    control("hide")

    view = grant()
    control("change")
    refusal("changed-contact", view, click)

    view = grant()
    control("popup")
    assert observe()["popup"]
    refusal("unexpected-popup", view, key)
    control("hide")

    # A partial dispatch moved the cursor, then the application opened a
    # popup. No press may reach either window or the popup.
    view = grant()
    control("hover")
    before = journal()
    interrupted = act(view, click)
    added = journal()[len(before) :]
    emit(
        "popup-on-hover", status=interrupted["status"], sent=interrupted["dispatched"], events=added
    )
    assert interrupted["status"] == "unverified" and interrupted["dispatched"] is True, interrupted
    assert not interrupted["contact_attempted"] and not interrupted["pointer_restored"]
    assert [e[1] for e in added] == ["popup"], added
    control("hide")
    assert client.call("windows")["active"] == wid

    view = grant()
    control("mid-drag")
    before = journal()
    interrupted = act(
        view,
        dict(
            click,
            op="drag",
            x=x + 34,
            y=y + 167,
            to_x=x + 456,
            to_y=y + 167,
            expect={"title_contains": "dragged"},
        ),
    )
    added = journal()[len(before) :]
    emit(
        "popup-during-drag",
        status=interrupted["status"],
        sent=interrupted["dispatched"],
        events=added,
    )
    assert interrupted["status"] == "unverified" and interrupted["dispatched"] is True, interrupted
    assert interrupted["contact_attempted"] and not interrupted["pointer_restored"]
    assert "popup" in [e[1] for e in added]
    assert not {"dragged", "menu-activated", "clicked", "pressed"} & {e[1] for e in added}
    control("hide")
    control("input-state")
    state = json.loads((out / "input-state.json").read_text())
    emit("after-interrupted-drag", **state)
    assert state == {"buttons": 0, "modifiers": 0}, state

    view = grant()
    control("hover-replace")
    before = journal()
    interrupted = act(view, click)
    added = journal()[len(before) :]
    emit("replacement-on-hover", status=interrupted["status"], events=added)
    assert interrupted["status"] == "unverified" and interrupted["dispatched"] is True
    assert not interrupted["contact_attempted"]
    assert [e[1] for e in added] == ["replacement"], added

    view = grant()
    control("resize")
    refusal("resized", view, key)

    view = grant()
    control("close")
    refusal("closed-with-sibling", view, key)
    assert client.call("windows")["active"] == peer
    wid = peer
    view = grant()
    bus = dbus.SessionBus(private=True)
    locker = dbus.Interface(
        bus.get_object("org.freedesktop.ScreenSaver", "/ScreenSaver"), "org.freedesktop.ScreenSaver"
    )
    assert not locker.GetActive(timeout=1)
    locker.Lock(timeout=2)
    wait(lambda: bool(locker.GetActive(timeout=1)), "private KWin lock")
    locked = act(view, key)
    denied(locked)
    assert "windows" not in client.call("windows")
    assert not observe().get("view") and client.image is None
    assert locker.GetActive(timeout=1)
    client.call("desktop", action="stop")
    denied(client.call("desktop", action="attach"))
    emit(
        "locked",
        status=locked["status"],
        sent=locked["dispatched"],
        still_locked=bool(locker.GetActive(timeout=1)),
    )
    assert not any(e[1] in {"entered", "clicked", "pressed", "menu-activated"} for e in journal())
    bus.close()


if __name__ == "__main__":
    runtime = require_guest()
    assert (runtime / "backend-ready").is_file()
    destination = Path(sys.argv[1]).resolve()
    destination.mkdir(parents=True)
    with app("races", destination), Client(destination / "mcp") as client:
        run(destination, client, runtime)
