"""Public stdio app trials for one disposable, otherwise unused Fedora guest.

Use a fresh directory per run. Never point at an existing desktop session.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import time
from pathlib import Path

from agent_client import Client
from semantic_text_boat import ENTRY, ORIGINAL, OTHER, TITLE

HERE = Path(__file__).resolve().parent


def emit(case, **data):
    print(json.dumps({"case": case, **data}, ensure_ascii=False), flush=True)


def wait(probe, seconds=18):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(0.2)
    raise TimeoutError(f"Waiting for {probe}")


def active(client: Client, app: str):
    data = client.call("windows")
    return next(
        (w for w in data["windows"] if w["app"] == app and w["window_id"] == data["active"]), None
    )


def start(client: Client, command: list[str], app: str, title: str = ""):
    result = client.call("desktop", action="start", command=shlex.join(command))
    assert result["session"] == "virtual" and result["foreground_available"], result
    if not any(
        w["window_id"] == result["active"] and w["app"] == app and title in w["title"]
        for w in result["windows"]
    ):
        result = client.call("windows", active_app=app, title_contains=title, timeout_ms=15000)
    assert result["status"] == "ok" and result["active"], result
    assert result["windows"][0]["app"] == app and title in result["windows"][0]["title"]
    return result["active"]


def act(client: Client, view: dict, *steps: dict, **kwargs):
    result = client.call("act", view=view["view"], steps=list(steps), **kwargs)
    if result.get("window_id"):
        assert result["window_id"] == view["window_id"]
    return result


def gesture(client, view, op, expect=None, **fields):
    step = dict(op=op, **fields)
    if expect is not None:
        step["expect"] = expect
    result = act(client, view, step, allow_foreground=True)
    assert result["status"] == ("verified" if expect is not None else "observed"), result
    assert result["active"] == result["active_before"] == result["window_id"]
    assert result["steps"][0]["dispatched"] is True
    return result


def denied(result):
    step = result["steps"][-1] if "steps" in result else result
    assert step["status"] == "refused" and step["dispatched"] is False, result


def gtk(client: Client, out: Path):
    wid = start(
        client, ["/usr/bin/python3", str(HERE / "agent_gtk.py"), str(out)], "kwin-agent-gtk"
    )

    def events():
        return [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]

    def inspect():
        return client.call("inspect_window", window_id=wid, mode="visual")

    semantic = client.call("inspect_window", window_id=wid, image="never")
    assert "secret-fixture" not in json.dumps(semantic) and "old" not in json.dumps(semantic)
    [check] = [k for k, e in semantic["elements"].items() if e.get("label") == "Enable preview"]
    assert not semantic["elements"][check].get("actions")
    attempt = client.call("inspect_window", window_id=wid, mode="text", gtk_entry="Plain editor")
    assert attempt["semantics"] == "gtk3_provider_only", attempt
    [entry] = attempt["elements"]
    assert attempt["elements"][entry]["text"] == "A🧪|old|Z"
    denied(
        act(
            client,
            attempt,
            {
                "op": "replace",
                "ref": entry,
                "start": 3,
                "end": 6,
                "expected": "old",
                "replacement": "new",
            },
            allow_provider=True,
        )
    )
    emit("mixed-widget-text", semantics=attempt["semantics"], reason=attempt.get("reason"))
    view = inspect()
    left, top, w, h = view["client_xywh"]
    assert (w, h) == (640, 480) and view["pointer_input"]
    point = {"x": left + 100, "y": top + 45}
    click = {"op": "click", **point}
    denied(act(client, view, click))
    denied(act(client, view, click, allow_foreground=True))
    invalid = client.rpc(
        "tools/call",
        {
            "name": "act",
            "arguments": {"view": inspect()["view"], "steps": [click], "allow_foreground": "true"},
        },
    )
    assert (
        invalid.get("isError") or json.loads(invalid["content"][0]["text"])["dispatched"] is False
    )
    denied(act(client, inspect(), dict(click, x=1, y=1), allow_foreground=True))
    denied(
        act(
            client,
            inspect(),
            dict(click, expect={"title_contains": "Enabled"}),
            {"op": "key", "key": "ctrl+v"},
            allow_foreground=True,
        )
    )
    assert [e["event"] for e in events()] == ["Ready"]
    emit("input-preflight", permission=False, replay=False, decoration=False, invalid_tail=False)

    view = inspect()
    for i in range(10):
        wanted = "Enabled" if i % 2 == 0 else "Disabled"
        before = len(events())
        view = gesture(client, view, "click", {"title_contains": wanted}, **point)
        rows = events()
        assert len(rows) == before + 1 and rows[-1]["event"] == wanted
        assert rows[-1]["enabled"] == (i % 2 == 0)
        emit(
            "foreground-click",
            trial=i,
            calls=1,
            seconds=client.times[-1],
            title=view["title"],
            journal=rows[-1]["event"],
            pointer=view["pointer"],
            active=view["active"],
            focus_preserved=view["active"] == view["active_before"],
            pointer_changed=view["pointer"] != view["pointer_before"],
        )

    for i in range(10):
        wanted = "Enabled" if i % 2 == 0 else "Disabled"
        before = len(events())
        view = gesture(client, view, "key", {"title_contains": wanted}, key="enter")
        assert len(events()) == before + 1 and events()[-1]["event"] == wanted
        assert view["pointer"] == view["pointer_before"]
        emit(
            "foreground-key",
            trial=i,
            calls=1,
            seconds=client.times[-1],
            title=view["title"],
            journal=events()[-1]["event"],
            active=view["active"],
            pointer=view["pointer"],
        )

    for n in (0, 1):
        wanted = ["Enabled" if (i + n) % 2 == 0 else "Disabled" for i in range(5)]
        batch = [dict(op="key", key="enter", expect={"title_contains": title}) for title in wanted]
        before = len(events())
        view = act(client, view, *batch, allow_foreground=True)
        assert view["status"] == "verified" and view["active"] == wid, view
        observed = [event["event"] for event in events()[before:]]
        assert wanted == observed and view["pointer"] == view["pointer_before"]
        emit(
            "foreground-batch",
            calls=1,
            seconds=client.times[-1],
            journal=observed,
            active=view["active"],
            pointer=view["pointer"],
        )
    view = gesture(
        client,
        view,
        "drag",
        {"title_contains": "Dragged"},
        x=left + 37,
        y=top + 167,
        to_x=left + 420,
        to_y=top + 167,
    )
    assert events()[-1]["range"] > 60
    view = gesture(
        client, view, "scroll", {"title_contains": "Scrolled"}, x=left + 230, y=top + 314, delta=4
    )
    assert events()[-1]["scroll"] > 0
    view = gesture(
        client, view, "click", {"title_contains": "Options open"}, x=left + 400, y=top + 45
    )
    assert view["popup"] and not view["pointer_input"] and events()[-1]["menu"]
    denied(act(client, view, click, allow_foreground=True))
    view = gesture(client, inspect(), "key", {"title_contains": "Options closed"}, key="escape")
    assert not view["popup"] and not events()[-1]["menu"]
    emit("gesture-menu", journal=events()[-1], focus_preserved=view["active"] == wid)
    fresh = client.call("inspect_window", window_id=wid, mode="text", gtk_entry="Plain editor")
    [ref] = fresh["elements"]
    span = dict(ref=ref, start=3, end=6, expected="old")
    edited = act(
        client,
        fresh,
        dict(op="select", **span),
        dict(op="replace", replacement="é🧪", **span),
        allow_provider=True,
    )
    assert edited["verified"] and events()[-1]["value"] == "A🧪|é🧪|Z"
    emit("mixed-widget-edit", value=events()[-1]["value"], steps=edited["steps"])
    typed = {"op": "type", "text": "Boat 42"}
    denied(client.call("desktop", action="authorize", window_id=wid))
    denied(act(client, inspect(), typed, allow_live_foreground=True))
    denied(act(client, inspect(), dict(typed, text="é"), allow_foreground=True))
    assert events()[-1]["value"] == "A🧪|é🧪|Z"
    view = gesture(client, inspect(), "click", x=left + 126, y=top + 100)
    view = gesture(client, view, "key", key="ctrl+a")
    view = gesture(client, view, **typed)
    assert events()[-1]["value"] == typed["text"]
    emit("private-typing", status=view["status"], journal_value=events()[-1]["value"])
    arrived = client.call("desktop", action="launch", command="dolphin --new-window " + str(out))
    assert arrived["session"] == "virtual"
    assert client.call("windows", active_app="org.kde.dolphin")["status"] == "ok"
    before = events()
    denied(act(client, view, click, allow_foreground=True))
    assert active(client, "org.kde.dolphin") and events() == before
    emit("focus-changed", refused=True, journal_unchanged=True)


def gtk_text(client: Client, out: Path):
    cmd = ["/usr/bin/python3", str(HERE / "semantic_text_boat.py"), str(out), "--fixture"]
    start(client, cmd, "kwin-semantic-text-fixture")

    def state():
        return json.loads((out / "fixture-state.json").read_text())

    inventory = client.call("windows")
    windows = inventory["windows"]
    [wid] = [w["window_id"] for w in windows if w["title"] == TITLE]
    assert inventory["active"] != wid

    def inspect(name=ENTRY, target=wid):
        return client.call("inspect_window", window_id=target, mode="text", gtk_entry=name)

    for name in (
        "Protected editor",
        "Read-only editor",
        "Disabled editor",
        "Hidden editor",
        "Oversized editor",
    ):
        result = inspect(name)
        assert result["semantics"] == "unsupported" and not result["elements"] and not client.image
    twins = [w for w in windows if w["title"] == "Duplicate semantic title"]
    assert len(twins) == 2 and all(not inspect(target=w["window_id"])["elements"] for w in twins)
    view = inspect()
    [ref] = view["elements"]
    assert view["semantics"] == "gtk3_provider_only" and view["elements"][ref]["text"] == ORIGINAL
    sel = dict(op="select", ref=ref, start=5, end=8, expected="😀e\u0301")
    replace = dict(sel, op="replace", replacement="é🧪")
    denied(act(client, view, sel))
    denied(act(client, inspect(), dict(replace, replacement="longer"), allow_provider=True))
    assert state()["changes"] == 0
    stale = inspect()
    (out / "fixture-command").write_text("recreate")
    wait(lambda: state()["ack"] == "recreate")
    denied(act(client, stale, sel, allow_provider=True))
    view = inspect()
    [fresh] = view["elements"]
    assert fresh != ref
    result = act(client, view, dict(sel, ref=fresh), dict(replace, ref=fresh), allow_provider=True)
    assert result["status"] == "verified", result
    actual = wait(lambda: state() if state()["text"] == "left é🧪 right" else None)
    assert actual["text"] == result["changed"][fresh]["text"] and actual["peer"] == OTHER
    assert (
        result["active"] == result["active_before"]
        and result["pointer"] == result["pointer_before"]
    )
    result = act(
        client,
        result,
        dict(op="set_value", ref=fresh, expected=actual["text"], replacement="short"),
        allow_provider=True,
    )
    assert result["status"] == "verified" and state()["text"] == "short"
    assert (
        state()["password_unchanged"] and state()["readonly_unchanged"] and state()["peer"] == OTHER
    )
    emit(
        "gtk3-provider",
        before=ORIGINAL,
        after=actual,
        set_value=state()["text"],
        stale_refused=True,
        duplicate_refused=True,
        blocked_fields=5,
        active=result["active"],
    )


def dolphin(client: Client, out: Path):
    folder = out / "Files"
    (folder / "Ready").mkdir(parents=True)
    wid = start(client, ["dolphin", "--new-window", str(folder)], "org.kde.dolphin")
    view = client.call("inspect_window", window_id=wid)
    assert view["semantics"] == "pid_and_exact_title" and client.image
    [item] = [k for k, e in view["elements"].items() if e.get("label") == "Ready"]
    view = gesture(client, view, "key", {"label": "File"}, key="ctrl+m")
    view = gesture(client, view, "key", {"label": "Create New"}, key="f10")
    assert view["popup"] and view["keys_only"] == ["escape"]
    emit("dolphin-menu", labels=[e.get("label") for e in view["changed"].values()][:12])
    view = gesture(client, view, "key", key="escape")
    assert not view["popup"]
    view = act(
        client,
        view,
        {"op": "key", "key": "home", "expect": {"ref": item, "state": "selected", "present": True}},
        {"op": "key", "key": "enter", "expect": {"title_contains": "Ready — Dolphin"}},
        allow_foreground=True,
    )
    assert view["status"] == "verified" and view["active"] == wid, view
    emit("dolphin-open-folder", title=view["title"], steps=view["steps"], seconds=client.times[-1])


def code(client: Client, out: Path):
    profile = out / "profile"
    (profile / "User").mkdir(parents=True)
    (profile / "User/settings.json").write_text(
        json.dumps(
            {
                "workbench.startupEditor": "none",
                "workbench.editor.enablePreview": False,
                "editor.accessibilitySupport": "on",
                "telemetry.telemetryLevel": "off",
            }
        )
    )
    paths = [out / f"{letter}.txt" for letter in ("Alpha", "Bravo")]
    for path in paths:
        path.write_text(f"Disposable document {path.stem}\n")
    wid = start(
        client,
        [
            "code",
            "--user-data-dir=" + str(profile),
            "--extensions-dir=" + str(out / "extensions"),
            "--disable-extensions",
            "--disable-gpu",
            "--skip-welcome",
            "--force-renderer-accessibility",
            "--ozone-platform=wayland",
            "--new-window",
            *map(str, paths),
        ],
        "com.microsoft.VSCode",
        ".txt - Visual Studio Code",
    )
    view = client.call("inspect_window", window_id=wid)
    assert client.image and not any(e.get("actions") for e in view["elements"].values())
    before = view["title"]
    other = next(p.name for p in paths if p.name not in before)
    first = next(p.name for p in paths if p.name in before)
    view = gesture(client, view, "key", {"title_contains": other}, key="ctrl+pagedown")
    assert view["changed_box_xyxy"]
    view = gesture(client, view, "key", {"title_contains": first}, key="ctrl+pageup")
    assert view["title"] == before
    assert all(p.read_text() == f"Disposable document {p.stem}\n" for p in paths)
    emit(
        "vscode-tabs",
        semantics=view["semantics"],
        start=before,
        other=other,
        returned=view["title"],
        focus_preserved=view["active"] == wid,
    )


if __name__ == "__main__":
    apps = {"gtk": gtk, "gtk-text": gtk_text, "dolphin": dolphin, "code": code}
    args = argparse.ArgumentParser()
    args.add_argument("out", type=Path)
    args.add_argument("app", choices=apps)
    opts = args.parse_args()
    assert not any(
        os.environ.get(k) for k in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")
    )
    destination = opts.out.resolve() / opts.app
    destination.mkdir(parents=True)
    with Client(destination) as cli:
        apps[opts.app](cli, destination)
    emit("stopped", app=opts.app)
