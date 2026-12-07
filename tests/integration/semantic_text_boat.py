"""Run against the public MCP stdio entry point in the disposable Boat Fedora guest.

Pass the directory containing driver.py and start-registry.py from c644c62.
The same script is launched by MCP as a GTK fixture in its private session.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import shlex
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

ORIGINAL = "left 😀e\u0301 right"
OTHER = "peer stays whole"
TITLE = "Semantic text Alpha"
PEER = "Semantic text Bravo"
ENTRY = "Semantic editor"


def fixture(directory: Path) -> None:
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk  # ty: ignore[unresolved-import]

    GLib.set_prgname("kwin-semantic-text-fixture")
    widgets = {}
    changes = 0

    def changed(_entry: Any) -> None:
        nonlocal changes
        changes += 1

    def entry(name: str, value: str) -> Any:
        widget = Gtk.Entry(text=value)
        widget.get_accessible().set_name(name)
        return widget

    alpha = Gtk.Window(title=TITLE, default_width=480)
    panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    alpha.add(panel)

    def add_editor(value: str) -> None:
        editor = widgets["editor"] = entry(ENTRY, value)
        editor.set_max_length(len(ORIGINAL))
        editor.connect("changed", changed)
        panel.pack_start(editor, True, True, 0)
        editor.show()

    add_editor(ORIGINAL)
    widgets["password"] = entry("Protected editor", "fixture-password")
    widgets["password"].set_visibility(False)
    widgets["readonly"] = entry("Read-only editor", "readonly")
    widgets["readonly"].set_editable(False)
    widgets["disabled"] = entry("Disabled editor", "disabled")
    widgets["disabled"].set_sensitive(False)
    widgets["hidden"] = entry("Hidden editor", "hidden")
    widgets["hidden"].set_no_show_all(True)
    widgets["oversized"] = entry("Oversized editor", "x" * 1025)
    for key in ("password", "readonly", "disabled", "hidden", "oversized"):
        panel.pack_start(widgets[key], True, True, 0)
    alpha.show_all()

    bravo = Gtk.Window(title=PEER, default_width=360)
    widgets["peer"] = entry(ENTRY, OTHER)
    bravo.add(widgets["peer"])
    bravo.show_all()

    # These two separate windows are deliberately indistinguishable by AT-SPI title.
    twins = [Gtk.Window(title="Duplicate semantic title") for _ in range(2)]
    for twin in twins:
        twin.add(entry(ENTRY, "twin"))
        twin.show_all()

    request_path = directory / "fixture-command"
    state_path = directory / "fixture-state.json"
    previous = None
    ack = None

    def tick() -> bool:
        nonlocal previous, ack
        if request_path.exists():
            request = request_path.read_text()
            request_path.unlink()
            if request == "change":
                widgets["editor"].set_text("LEFT 😀e\u0301 right")
            elif request == "recreate":
                old = widgets["editor"]
                value = old.get_text()
                # Allocate first so the new accessible cannot reuse the old object.
                add_editor(value)
                old.destroy()
            ack = request
        state = {
            "text": widgets["editor"].get_text(),
            "selection": list(widgets["editor"].get_selection_bounds()),
            "peer": widgets["peer"].get_text(),
            "password_unchanged": widgets["password"].get_text() == "fixture-password",
            "readonly_unchanged": widgets["readonly"].get_text() == "readonly",
            "disabled_unchanged": widgets["disabled"].get_text() == "disabled",
            "changes": changes,
            "ack": ack,
        }
        if state != previous:
            temp = state_path.with_suffix(".tmp")
            temp.write_text(json.dumps(state))
            temp.replace(state_path)
            previous = state
        return True

    GLib.timeout_add(25, tick)
    Gtk.main()


def wait_for(poll: Callable[[], Any], ready: Callable[[Any], bool] = bool) -> Any:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        value = poll()
        if ready(value):
            return value
        time.sleep(0.1)
    raise AssertionError(f"Fixture wait expired, last result was {value!r}")


def exercise(scripts: Path, output: Path) -> None:
    driver = importlib.util.spec_from_file_location("boat_driver", scripts / "driver.py")
    assert driver is not None and driver.loader is not None
    module = importlib.util.module_from_spec(driver)
    driver.loader.exec_module(module)
    desktop = module.Desktop(output)
    results = []
    fixture_state = output / "fixture-state.json"
    fixture_command = output / "fixture-command"

    def state() -> dict:
        return json.loads(fixture_state.read_text()) if fixture_state.exists() else {}

    def text(operation: str, **args: Any) -> dict:
        reply = json.loads(desktop.call("semantic_text", operation=operation, **args))
        assert "rpcError" not in reply, reply
        return reply

    def inventory() -> list[dict]:
        reply = desktop.call("kwin_windows")
        return json.loads(reply.split("\n", 1)[-1])["windows"]

    def active() -> str | None:
        return next((row["window_id"] for row in inventory() if row["active"]), None)

    def record(case: str, **evidence: Any) -> None:
        result = {"case": case, "status": "pass", **evidence}
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)

    def refused(reply: dict) -> None:
        assert reply["status"] == "refused" and reply["dispatched"] is False, reply

    try:
        start = desktop.call(
            "session_start", isolate_home=True, screen_width=1440, screen_height=1000
        )
        assert "Session started" in start, start
        desktop.call(
            "launch_app", command=shlex.join([sys.executable, str(scripts / "start-registry.py")])
        )
        command = shlex.join(
            [sys.executable, str(Path(__file__).resolve()), "--fixture", str(output)]
        )
        launched = desktop.call("launch_app", command=command, env={"GDK_BACKEND": "wayland"})
        pid_match = re.search(r"PID=(\d+)", launched)
        assert pid_match is not None, launched
        pid = int(pid_match[1])
        wait_for(state)
        peer = wait_for(lambda: next((row for row in inventory() if row["caption"] == PEER), None))
        alpha = next(row for row in inventory() if row["caption"] == TITLE)
        desktop.call("activate_window", window_id=peer["window_id"])
        wait_for(active, lambda value: value == peer["window_id"])
        target = {"app_pid": pid, "window_title": TITLE, "element_name": ENTRY}

        def inspect() -> dict:
            got = text("inspect", **target)
            assert got["status"] == "ok", got
            return got

        desktop.case = "unicode selection in inactive window"
        obs = wait_for(lambda: text("inspect", **target), lambda got: got["status"] == "ok")
        assert obs["offset_unit"] == "unicode_code_point" and obs["untrusted_text"] == ORIGINAL
        result = text("select", handle=obs["handle"], start=5, end=8, expected="😀e\u0301")
        assert result["verified"], result
        first = wait_for(state, lambda row: row.get("selection") == [5, 8])
        assert first["text"] == ORIGINAL and first["peer"] == OTHER
        obs = inspect()
        result = text("select", handle=obs["handle"], start=7, end=8, expected="\u0301")
        assert result["verified"], result
        second = wait_for(state, lambda row: row.get("selection") == [7, 8])
        assert second["text"] == ORIGINAL and active() == peer["window_id"]
        record(
            desktop.case,
            first_selection=[5, 8],
            second_selection=[7, 8],
            text=second["text"],
            inactive_target=alpha["window_id"],
            active_peer=active(),
        )

        desktop.case = "unicode range replacement and deletion"
        obs = inspect()
        args = dict(
            handle=obs["handle"], start=5, end=8, expected="😀e\u0301", replacement="🌱o\u0301"
        )
        result = text("replace", **args)
        assert result["verified"], result
        refused(text("replace", **args))
        updated = wait_for(state, lambda row: row.get("text") == "left 🌱o\u0301 right")
        assert updated["peer"] == OTHER and active() == peer["window_id"]
        obs = inspect()
        result = text(
            "replace", handle=obs["handle"], start=6, end=8, expected="o\u0301", replacement=""
        )
        assert result["verified"], result
        deleted = wait_for(state, lambda row: row.get("text") == "left 🌱 right")
        assert deleted["peer"] == OTHER and active() == peer["window_id"]
        record(
            desktop.case,
            before=ORIGINAL,
            replaced=updated["text"],
            deleted=deleted["text"],
            peer=deleted["peer"],
            active_peer=active(),
        )

        desktop.case = "wrong offsets and unsafe growth"
        before = state()
        for args in (
            dict(start=6, end=7, expected="🌱", replacement="x"),
            dict(start=5, end=6, expected="🌱", replacement="grow"),
            dict(start=1023, end=1024, expected="x", replacement="y"),
        ):
            refused(text("replace", handle=inspect()["handle"], **args))
        assert state() == before
        record(desktop.case, refusals=3, value=before["text"])

        desktop.case = "stale neighboring text"
        # Restore using deliberate fixture-side change, then take an earlier receipt.
        changed_path = fixture_command.with_suffix(".tmp")
        changed_path.write_text("change")
        stale = inspect()
        changed_path.replace(fixture_command)
        changed = wait_for(state, lambda row: row.get("ack") == "change")
        # The stale handle cannot be used even for the unaffected leading character.
        refused(text("select", handle=stale["handle"], start=4, end=5, expected=" "))
        assert state() == changed
        record(desktop.case, previous=stale["untrusted_text"], current=changed["text"])

        desktop.case = "recreated accessible with same text and label"
        stale = inspect()
        changed_path.write_text("recreate")
        changed_path.replace(fixture_command)
        recreated = wait_for(state, lambda row: row.get("ack") == "recreate")
        assert stale["untrusted_text"] == recreated["text"]
        refused(text("select", handle=stale["handle"], start=0, end=1, expected="L"))
        assert state() == recreated
        record(desktop.case, value=recreated["text"])

        desktop.case = "protected inaccessible and ambiguous targets"
        before = state()
        for name in (
            "Protected editor",
            "Read-only editor",
            "Disabled editor",
            "Hidden editor",
            "Oversized editor",
            "Missing editor",
        ):
            reply = text("inspect", **{**target, "element_name": name})
            refused(reply)
            assert "untrusted_text" not in reply and "handle" not in reply
        refused(text("inspect", **{**target, "window_title": "Duplicate semantic title"}))
        assert state() == before
        assert all(
            before[key]
            for key in ("password_unchanged", "readonly_unchanged", "disabled_unchanged")
        )
        record(desktop.case, refusals=7)

        desktop.case = "exact KWin UUID request refuses a provider-only match"
        refused(text("inspect", **target, window_id=alpha["window_id"]))
        obs = inspect()
        refused(
            text(
                "replace",
                handle=obs["handle"],
                start=0,
                end=1,
                expected="L",
                replacement="x",
                window_id=peer["window_id"],
            )
        )
        assert state() == before and active() == peer["window_id"]
        record(desktop.case, refusals=2, requested=alpha["window_id"], active_peer=active())

        desktop.case = "bounded whole value on a GTK entry"
        obs = inspect()
        value = "GTK café 🧪"
        result = text(
            "set_value", handle=obs["handle"], expected=obs["untrusted_text"], replacement=value
        )
        assert result["verified"], result
        actual = wait_for(state, lambda row: row.get("text") == value)
        assert actual["peer"] == OTHER and active() == peer["window_id"]
        refused(
            text(
                "set_value",
                handle=inspect()["handle"],
                expected=value,
                replacement=value + " cannot grow",
            )
        )
        record(
            desktop.case,
            before=obs["untrusted_text"],
            after=actual["text"],
            peer=actual["peer"],
            active_peer=active(),
        )
    finally:
        desktop.close()
        (output / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--benchmark-scripts", type=Path)
    parser.add_argument("--fixture", action="store_true")
    args = parser.parse_args()
    if args.fixture:
        fixture(args.directory)
    else:
        if args.benchmark_scripts is None:
            parser.error("--benchmark-scripts is required")
        exercise(args.benchmark_scripts.resolve(), args.directory.resolve())


if __name__ == "__main__":
    main()
