"""Qualify public MCP text editing against two stock Kate windows in Boat."""

from __future__ import annotations

import configparser
import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

import dbus

from kwin_mcp import windows

if TYPE_CHECKING:
    from collections.abc import Iterator

INITIAL = "A🧪|old|Z"
SIBLING = "B🧪|sibling|Z"


def seed_kate(stage: Path) -> tuple[Path, Path]:
    target = stage / "A" / "twin.txt"
    sibling = stage / "B" / "twin.txt - A"
    disambiguator = stage / "C" / "twin.txt"
    settings = ["[Open Documents]\nCount=3", "[Open MainWindows]\nCount=2"]
    # Kate suffixes A/twin.txt after opening C/twin.txt. Open the sibling's
    # literal filename first so both visible captions then become identical.
    for number, (path, value) in enumerate(
        ((sibling, SIBLING), (target, INITIAL), (disambiguator, "Unviewed fixture"))
    ):
        path.parent.mkdir()
        path.write_text(value, encoding="utf-8")
        settings.append(f"[Document {number}]\nURL={path.as_uri()}\nEncoding=UTF-8")
        if path == disambiguator:
            continue
        window = f"MainWindow{number}"
        settings.extend(
            (
                f"[{window}]\nActive ViewSpace=0",
                f"[{window}-Splitter 0]\nChildren={window}-ViewSpace 0\nOrientation=1\nSizes=580",
                f"[{window}-ViewSpace 0]\nActive View={number}\nDocuments={number}",
            )
        )
    sessions = stage / "data" / "kate" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "QAx.katesession").write_text("\n\n".join(settings) + "\n")
    (stage / "config" / "katerc").write_text("[General]\nClose documents with window=false\n")
    (stage / "config" / "kwinrulesrc").write_text(
        "[General]\ncount=1\nrules=1\n\n[1]\nDescription=Owned Kate twins\n"
        "wmclass=org.kde.kate\nwmclassmatch=1\nposition=76,72\npositionrule=2\n"
        "size=720,500\nsizerule=2\n"
    )
    return target, sibling


def nodes(tree: dict) -> Iterator[dict]:
    yield tree
    for child in tree["children"]:
        yield from nodes(child)


def pointer_and_active(stage: Path) -> dict:
    original = windows._script

    def script(*args, **kwargs):
        return (
            original(*args, **kwargs).splitlines()[0]
            + """
(function () {
    const p = workspace.cursorPos;
    const w = workspace.activeWindow;
    callDBus(request.destination, "/org/kwin_mcp/Result", "org.kwin_mcp.Result", "Complete",
        JSON.stringify({ok:true,result:{pointer:[p.x,p.y],
            active:w?String(w.internalId).replace(/[{}]/g, "").toLowerCase():null}}));
})();
"""
        )

    windows._script = script
    try:
        with tempfile.TemporaryDirectory(dir=stage) as scratch:
            response = windows._execute(
                {
                    "op": "list",
                    "window_id": "",
                    "timeout": 3,
                    "script_path": str(Path(scratch) / "observe.js"),
                }
            )
            assert response["ok"], response
            return response["result"]
    finally:
        windows._script = original


class TextMcp:
    def __init__(self, stage: Path, label: str) -> None:
        driver = Path(os.environ["AX_BOAT_DRIVER"])
        spec = importlib.util.spec_from_file_location("boat_desktop_driver", driver)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.client = module.Desktop(stage / label)
        assert self.client.call("session_connect").startswith("Connected to live KWin session.")

    def window(self, tool: str, **args) -> dict:
        return json.loads(self.client.call(tool, **args).split("\n", 1)[1])

    def text(self, operation: str, **args) -> dict:
        return json.loads(self.client.call("semantic_text", operation=operation, **args))

    def discover(self, wid: str) -> dict:
        return self.window(
            "window_accessibility",
            window_id=wid,
            include_text_handles=True,
            max_depth=12,
            max_nodes=200,
        )

    def _observe(self, wid: str) -> dict:
        snapshot = self.discover(wid)
        if snapshot.get("match") != "compositor_registered_qt_root":
            return snapshot
        handles = [
            node["action_handle"]
            for node in nodes(snapshot["tree"])
            if "inspect_text" in node.get("semantic_actions", [])
        ]
        assert len(handles) == 1, snapshot
        return self.text("inspect", window_id=wid, action_handle=handles[0])

    def inspect(self, wid: str) -> dict:
        result = self._observe(wid)
        assert result["status"] == "ok", result
        return result

    def wait_for_inspection(self, wid: str, until) -> dict:
        def attempt():
            result = self._observe(wid)
            return result if result["status"] == "ok" else None

        return until(attempt, "The reopened window never exposed an eligible text control")

    def activate(self, wid: str) -> None:
        assert self.window("activate_window", window_id=wid)["verified_active"]

    def key(self, key: str) -> None:
        assert "Pressed" in self.client.call("keyboard_key", key=key)

    def close(self) -> None:
        self.client.close()


def record(case: str, **data) -> None:
    print(json.dumps({"case": case, **data}, ensure_ascii=False), flush=True)


def refused(result: dict) -> dict:
    assert result["status"] == "refused" and result["dispatched"] is False, result
    return result


def verified(result: dict) -> None:
    assert result["status"] == "verified" and result["dispatched"] is True, result


def verify_edits(
    test: TextMcp,
    stage: Path,
    target: str,
    sibling: str,
    undo,
    *,
    expect_undo: bool,
    multiline: bool = False,
) -> str:
    test.activate(sibling)
    state = pointer_and_active(stage)
    assert state["active"] == sibling
    original = test.inspect(target)
    assert original["untrusted_text"] == INITIAL and original["selection"] is None, original
    assert test.inspect(sibling)["untrusted_text"] == SIBLING
    test.client.case = "replacement-requires-native-selection"
    params = dict(window_id=target, start=3, end=6, expected="old")
    result = test.text("replace", handle=original["handle"], replacement="é🧪", **params)
    record("unselected-range-refused", result=refused(result))

    def change(before: str, span: str, replacement: str) -> str:
        start = before.index(span)
        end = start + len(span)
        args = dict(window_id=target, start=start, end=end, expected=span)
        observation = test.inspect(target)
        assert observation["untrusted_text"] == before
        verified(test.text("select", handle=observation["handle"], **args))
        selected = test.inspect(target)
        assert selected["selection"] == [start, end] and selected["untrusted_text"] == before
        verified(test.text("replace", handle=selected["handle"], replacement=replacement, **args))
        expected = before[:start] + replacement + before[end:]
        actual = test.inspect(target)
        assert actual["untrusted_text"] == expected, actual
        peer = test.inspect(sibling)
        assert peer["untrusted_text"] == SIBLING and peer["selection"] is None
        after = pointer_and_active(stage)
        assert after == state, (state, after)
        record(
            "background-selected-replacement",
            target=target,
            sibling=sibling,
            before=before,
            after=actual["untrusted_text"],
            selected=selected["selection"],
            selection_after=actual["selection"],
            selection_status=actual["selection_status"],
            peer=peer["untrusted_text"],
            kwin_before=state,
            kwin_after=after,
        )
        return expected

    test.client.case = "precomposed-accent-and-astral"
    first = change(INITIAL, "old", "é🧪")
    assert first == "A🧪|é🧪|Z"
    test.client.case = "decomposed-accent-and-longer"
    second = change(first, "é🧪", "e\u0301🧪-much-longer")
    assert second == "A🧪|e\u0301🧪-much-longer|Z"
    test.client.case = "native-undo-oracle"
    undo()
    restored = test.inspect(target)
    prior = first if expect_undo else second
    assert restored["untrusted_text"] == prior, restored
    assert test.inspect(sibling)["untrusted_text"] == SIBLING
    record(
        "one-native-undo",
        before=second,
        after=restored["untrusted_text"],
        selection_after=restored["selection"],
        restored_previous_value=expect_undo,
    )

    test.client.case = "background-whole-value"
    test.activate(sibling)
    before_set = pointer_and_active(stage)
    next_value = "A🧪|whole é e\u0301 and 🧪|Z"
    if multiline:
        next_value += "\nUntouched second line\n"
    receipt = test.inspect(target)
    verified(
        test.text(
            "set_value",
            window_id=target,
            handle=receipt["handle"],
            expected=prior,
            replacement=next_value,
        )
    )
    assert test.inspect(target)["untrusted_text"] == next_value
    assert test.inspect(sibling)["untrusted_text"] == SIBLING
    after_set = pointer_and_active(stage)
    assert before_set == after_set
    record(
        "background-set-value",
        before=prior,
        after=next_value,
        sibling=SIBLING,
        kwin_before=before_set,
        kwin_after=after_set,
    )
    if multiline:
        test.client.case = "multiline-document-keeps-neighbor-line"
        selected = "whole é e\u0301 and 🧪"
        return change(next_value, selected, "🚀 multiline replacement")
    return next_value


def verify_kate(
    stage: Path, kate, files, *, until, kwin_list, lookup, close_exact, launch, env, bus,
    factory=TextMcp,
):
    test = factory(stage, "kate-mcp")
    try:

        def pair():
            rows = kwin_list(kate.pid, "twin.txt")
            return (
                rows if len(rows) == 2 and all(lookup(row["window_id"]) for row in rows) else None
            )

        rows = until(pair, "Two stock Kate document windows did not register", 25)
        observations = {test.inspect(row["window_id"])["untrusted_text"]: row for row in rows}
        assert set(observations) == {INITIAL, SIBLING}, observations
        target, sibling = observations[INITIAL], observations[SIBLING]
        wid, twin = target["window_id"], sibling["window_id"]
        assert target["caption"] == sibling["caption"], rows
        record("kate-identical-caption", pid=kate.pid, target=target, sibling=sibling)

        def undo():
            # Explicit test oracle for the app's ordinary undo. The background
            # edit MCP calls above use the provider route on an inactive window.
            test.activate(wid)
            test.key("ctrl+z")

        final_value = verify_edits(test, stage, wid, twin, undo, expect_undo=True, multiline=True)
        test.client.case = "save-oracle"
        test.activate(wid)
        test.key("ctrl+s")
        until(
            lambda: files[0].read_bytes() == final_value.encode(), "Kate target save bytes differ"
        )
        assert files[1].read_bytes() == SIBLING.encode()
        record(
            "kate-file-bytes",
            target_hex=files[0].read_bytes().hex(),
            sibling_hex=files[1].read_bytes().hex(),
        )

        test.client.case = "kate-close-reopen"
        before_close = time.monotonic()
        old = test.inspect(wid)
        # Only the original surface accepts an independent UUID on edit.
        wrong_uuid = test.inspect(wid) if factory is TextMcp else None
        close_exact(wid, kate.pid)
        until(lambda: lookup(wid) is None, "Closed Kate UUID still registered")
        test.activate(twin)
        test.key("ctrl+shift+n")

        def new_window():
            matches = [row for row in kwin_list(kate.pid) if row["window_id"] not in {wid, twin}]
            return matches[0] if len(matches) == 1 else None

        reopened = until(new_window, "Kate did not open a new window in the same process")
        new_uuid = reopened["window_id"]
        test.activate(new_uuid)
        opener = launch(
            ["/usr/bin/kate", "--pid", str(kate.pid), str(files[0])], "kate-reopen.log", env
        )
        assert opener.wait(timeout=8) == 0
        reopened, peer = until(pair, "Reopened Kate document did not register")
        if peer["window_id"] == new_uuid:
            reopened, peer = peer, reopened
        assert reopened["window_id"] == new_uuid and peer["window_id"] == twin
        assert reopened["caption"] == target["caption"], (target, reopened)
        assert reopened["geometry"] == target["geometry"], (target, reopened)

        args = {"expected": final_value, "replacement": "must not write"}
        old_result = refused(test.text("set_value", window_id=wid, handle=old["handle"], **args))
        new_result = None
        if wrong_uuid:
            new_result = refused(
                test.text("set_value", window_id=new_uuid, handle=wrong_uuid["handle"], **args)
            )
        age = time.monotonic() - before_close
        assert age < old["expires_in_seconds"] - 1, age
        assert "expired" not in old_result["reason"].casefold(), old_result
        assert test.wait_for_inspection(new_uuid, until)["untrusted_text"] == final_value
        assert test.inspect(twin)["untrusted_text"] == SIBLING
        record(
            "kate-stale-after-reopen",
            pid=kate.pid,
            old=target,
            reopened=reopened,
            seconds_since_close_request=round(age, 3),
            old_uuid_result=old_result,
            new_uuid_result=new_result,
        )

        test.client.case = "kate-locked-staging"
        receipt = test.inspect(new_uuid)
        locker_name = "org.freedesktop.ScreenSaver"
        owner = until(
            lambda: bus.name_has_owner(locker_name) and bus.get_name_owner(locker_name),
            "Private locker missing",
        )
        assert owner == bus.get_name_owner("org.kde.KWin")
        locker = dbus.Interface(bus.get_object(owner, "/ScreenSaver"), locker_name)
        locker.Lock(timeout=2)
        until(lambda: locker.GetActive(timeout=2), "Private KWin locker did not lock")
        if factory is TextMcp:
            assert test.discover(new_uuid)["status"] == "unsupported"
        else:
            test.check_locked(new_uuid)
        result = refused(
            test.text("set_value", window_id=new_uuid, handle=receipt["handle"], **args)
        )
        record("kate-locked-edit-refused", uuid=new_uuid, result=result)
    finally:
        test.close()


def verify_qt_fixture(stage: Path, trio, *, until, lookup, matched_rows) -> None:
    test = TextMcp(stage, "qt-text-mcp")
    try:
        first, peer = sorted(trio, key=lambda item: item[2]["token"])
        target, sibling = first[0]["window_id"], peer[0]["window_id"]
        assert first[1]["pid"] == peer[1]["pid"]

        def control(command: str) -> None:
            pending = stage / "cmd.new"
            pending.write_text(command)
            pending.rename(stage / "cmd")

        def undo() -> None:
            control("undo_a")
            until((stage / "cmd.undo").exists, "Qt fixture did not call QLineEdit::undo")

        final_value = verify_edits(test, stage, target, sibling, undo, expect_undo=False)
        old = test.inspect(target)
        control("close_a")
        until(lambda: lookup(target) is None, "Closed fixture UUID still registered")
        control("reopen_a")
        remapped = until(matched_rows, "Qt fixture did not register again")
        reopened = next(item for item in remapped if item[2]["token"] == "axfixtureC")
        new_uuid = reopened[0]["window_id"]
        assert reopened[1]["pid"] == first[1]["pid"]
        assert reopened[0]["caption"] == first[0]["caption"]
        assert new_uuid != target
        result = refused(
            test.text(
                "set_value",
                handle=old["handle"],
                window_id=target,
                expected=final_value,
                replacement="must not write",
            )
        )
        assert test.inspect(new_uuid)["untrusted_text"] == INITIAL
        assert test.inspect(sibling)["untrusted_text"] == SIBLING
        record("qt-line-edit-stale-after-reopen", old=target, reopened=new_uuid, result=result)
    finally:
        test.close()


def verify_text_capabilities(stage: Path, *, env, until, kwin_list, lookup, launch, stop) -> None:
    test = TextMcp(stage, "text-capabilities-mcp")
    reference = stage / "index.html"
    reference.write_text(
        "<title>Parity editor</title><textarea aria-label='Parity editor'>"
        "Synthetic browser text</textarea>"
    )
    firefox_profile = stage / "firefox-profile"
    firefox_profile.mkdir()
    (firefox_profile / "user.js").write_text(
        'user_pref("accessibility.force_disabled", -1);\n'
        'user_pref("browser.shell.checkDefaultBrowser", false);\n'
        'user_pref("browser.aboutwelcome.enabled", false);\n'
        'user_pref("datareporting.policy.dataSubmissionEnabled", false);\n'
    )
    cases = [
        ("gtk4", ["/usr/bin/python3", __file__, "gtk4"], "GTK 4 parity", False),
        (
            "firefox",
            [
                "/usr/bin/firefox",
                "--no-remote",
                "--profile",
                str(firefox_profile),
                reference.as_uri(),
            ],
            "Parity editor",
            False,
        ),
        ("qt-quick", ["/usr/bin/systemsettings"], "System Settings", True),
    ]
    if Path("/usr/bin/code").is_file():
        sample = stage / "example.txt"
        sample.write_text("Synthetic Electron text")
        cases.append(
            (
                "electron",
                [
                    "/usr/bin/code",
                    "--user-data-dir",
                    str(stage / "code-profile"),
                    "--extensions-dir",
                    str(stage / "code-extensions"),
                    "--disable-extensions",
                    "--skip-welcome",
                    "--ozone-platform=wayland",
                    "--force-renderer-accessibility",
                    str(sample),
                ],
                "example.txt",
                False,
            )
        )
    try:
        for label, command, caption, registered in cases:
            test.client.case = label
            existing = {row["window_id"] for row in kwin_list()}
            peer = launch(command, f"{label}.log", env)
            try:

                def window(caption=caption, existing=existing, registered=registered):
                    rows = [
                        row for row in kwin_list(title=caption) if row["window_id"] not in existing
                    ]
                    if len(rows) != 1:
                        return None
                    uid = rows[0]["window_id"]
                    return uid if not registered or lookup(uid) else None

                uid = until(window, f"{label} window did not appear", 20)
                if registered:
                    snapshot = test.window("window_accessibility", window_id=uid, max_nodes=32)
                    assert snapshot.get("match") == "compositor_registered_qt_root", snapshot
                else:
                    assert lookup(uid) is None
                text_snapshot = test.discover(uid)
                assert text_snapshot["status"] == "unsupported", text_snapshot
                invalid = refused(test.text("inspect", window_id=uid, action_handle="invalid"))
                record(
                    "family-text-target-unsupported",
                    family=label,
                    registered=registered,
                    uuid=uid,
                    discovery=text_snapshot,
                    inspection=invalid,
                )
            finally:
                stop(peer)
    finally:
        test.close()


def verify_quick_press(stage: Path, *, env, until, kwin_list, lookup, launch) -> None:
    test = TextMcp(stage, "quick-press-mcp")
    try:
        config = stage / "config" / "kdeglobals"
        config.write_text("[KDE]\nSingleClick=true\n")
        app = launch(["/usr/bin/kcmshell6", "kcm_workspace"], "quick-press.log", env)
        sibling = launch(["/usr/bin/python3", __file__, "gtk4"], "quick-peer.log", env)

        def exact_window(process, title):
            def window():
                rows = kwin_list(process.pid, title)
                return rows[0]["window_id"] if len(rows) == 1 else None

            return until(window, f"{title} test window did not appear")

        target = exact_window(app, "General Behavior")
        peer = exact_window(sibling, "GTK 4 parity")
        until(lambda: lookup(target), "System Settings has no registered Qt Quick root")
        test.activate(peer)
        before = pointer_and_active(stage)
        assert before["active"] == peer

        def controls():
            snapshot = test.window(
                "window_accessibility",
                window_id=target,
                include_labels=True,
                include_action_handles=True,
                max_depth=10,
                max_nodes=60,
            )
            assert snapshot.get("match") == "compositor_registered_qt_root", snapshot
            return {
                node.get("label"): node
                for node in nodes(snapshot["tree"])
                if "press" in node.get("semantic_actions", [])
            }

        def press(label, witness, state, present):
            items = controls()
            assert label in items and witness in items, list(items)
            test.client.case = label
            return test.window(
                "window_semantic_action",
                window_id=target,
                action="press",
                action_handle=items[label]["action_handle"],
                verify_handle=items[witness]["action_handle"],
                verify_state=state,
                verify_present=present,
            )

        def single_click() -> bool:
            settings = configparser.ConfigParser(interpolation=None, strict=False)
            settings.read(config)
            return settings.getboolean("KDE", "SingleClick", fallback=False)

        assert single_click()
        defaults = press("Defaults", "Apply", "enabled", True)
        verified(defaults)
        assert single_click()
        applied = press("Apply", "Apply", "enabled", False)
        verified(applied)
        until(lambda: not single_click(), "The KDE default did not reach the isolated config")
        after = pointer_and_active(stage)
        assert before == after, (before, after)
        record(
            "qt-quick-host-press-and-apply",
            title="General Behavior",
            target=target,
            peer=peer,
            single_click=[True, False],
            defaults=defaults,
            apply=applied,
            kwin_before=before,
            kwin_after=after,
        )
    finally:
        test.close()


if __name__ == "__main__" and sys.argv[1:] == ["gtk4"]:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    def show(app):
        window = Gtk.ApplicationWindow(application=app, title="GTK 4 parity")
        entry = Gtk.Entry(text="Synthetic GTK 4 text")
        window.set_child(entry)
        window.present()

    application = Gtk.Application(application_id="org.kwin_mcp.BoatGtk4")
    application.connect("activate", show)
    application.run([])
