"""Verify private exact presses through the benchmark's real MCP stdio client."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import dbus

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def nodes(tree: dict) -> Iterator[dict]:
    yield tree
    for child in tree["children"]:
        yield from nodes(child)


def single_node(tree: dict, *roles: str) -> dict:
    (node,) = [item for item in nodes(tree) if item["role"] in roles]
    return node


def verify_exact_mcp_fixture(
    target: tuple[dict, dict, dict],
    sibling: tuple[dict, dict, dict],
    *,
    observer: Callable[[], dict],
    control: Callable[[str], None],
    lookup: Callable[[str], dict | None],
    matched_rows: Callable[..., Any],
    until: Callable[..., Any],
    bus: Any,
    start_fixture: Callable[..., Any],
    kwin_list: Callable[..., list[dict]],
    source: str,
    stage: Path,
) -> None:
    driver = Path(os.environ["AX_BOAT_DRIVER"])
    spec = importlib.util.spec_from_file_location("boat_desktop_driver", driver)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    a, reg, peer = target
    b, twin_reg, _ = sibling
    wid, twin = a["window_id"], b["window_id"]
    assert reg["pid"] == twin_reg["pid"]
    assert reg["root"] != twin_reg["root"]
    client = mod.Desktop(stage / "exact-mcp")

    def call(client: Any, tool: str, **args: Any) -> dict:
        return json.loads(client.call(tool, **args).split("\n", 1)[1])

    def snapshot(client: Any, uuid: str) -> dict:
        return call(client, "window_accessibility", window_id=uuid, include_action_handles=True)

    def press_args(tree: dict, uuid: str) -> dict:
        button = single_node(tree, "push button", "button")
        check = single_node(tree, "check box")
        assert "press" in button["semantic_actions"]
        return {
            "window_id": uuid,
            "action": "press",
            "action_handle": button["action_handle"],
            "verify_handle": check["action_handle"],
            "verify_state": "checked",
            "verify_present": "checked" not in check["states"],
        }

    def refuses(client: Any, args: dict) -> dict:
        result = call(client, "window_semantic_action", **args)
        assert result["status"] == "refused" and result["dispatched"] is False, result
        return result

    def record(case: str, **data: Any) -> None:
        print(json.dumps({"case": case, **data}), flush=True)

    try:
        assert client.call("session_connect").startswith("Connected to live KWin session.")
        assert call(client, "activate_window", window_id=twin)["verified_active"]
        state = observer()
        assert state["active"].strip("{}").lower() == twin
        assert all(isinstance(value, (int, float)) for value in state["pointer"])
        target_before, sibling_before = snapshot(client, wid), snapshot(client, twin)
        for snap in (target_before, sibling_before):
            assert snap["match"] == "compositor_registered_qt_root"
            assert all(
                "set_text" not in node.get("semantic_actions", []) for node in nodes(snap["tree"])
            )
        args = press_args(target_before["tree"], wid)
        other_args = press_args(sibling_before["tree"], twin)
        wrong = refuses(client, {**args, "window_id": twin})
        mixed = refuses(client, {**args, "verify_handle": other_args["verify_handle"]})
        assert args["verify_present"] is other_args["verify_present"] is True
        record("wrong-window-and-mixed-snapshot-refused", wrong_uuid=wrong, mixed_handles=mixed)

        result = call(client, "window_semantic_action", **args)
        assert result["status"] == "verified" and result["dispatched"] is True, result
        target_after, sibling_after = snapshot(client, wid), snapshot(client, twin)
        assert "checked" in single_node(target_after["tree"], "check box")["states"]
        assert (
            single_node(sibling_after["tree"], "check box")["states"]
            == single_node(sibling_before["tree"], "check box")["states"]
        )
        afterward = observer()
        assert afterward == state, (state, afterward)
        record(
            "inactive-target-only",
            target=wid,
            sibling=twin,
            pid=reg["pid"],
            caption=a["caption"],
            action=result,
            target_checked=[False, True],
            sibling_checked=[False, False],
            before=state,
            after=afterward,
        )
        record("replay-refused", result=refuses(client, args))

        # Use an unused handle and replace the actual Wayland registration.
        stale = press_args(target_after["tree"], wid)
        control("hide_a")
        until(lambda: lookup(wid) is None, "hidden fixture retained its registration")
        control("show_a")
        remapped = until(matched_rows, "remapped fixture registration not ready")
        row, new_reg, new_peer = next(
            item for item in remapped if item[2]["token"] == peer["token"]
        )
        assert new_reg["generation"] != reg["generation"]
        assert new_peer["path"] == peer["path"] and new_peer["bus"] == peer["bus"]
        stale_result = refuses(client, stale)
        assert (
            "checked"
            in single_node(snapshot(client, row["window_id"])["tree"], "check box")["states"]
        )
        record(
            "stale-registration-refused",
            old_uuid=wid,
            remapped=row["window_id"],
            same_provider_path=True,
            dispatch=stale_result,
        )

        unregistered = start_fixture(
            [source, str(stage / "unregistered-cmd"), "unboundA", "unboundB", "unboundC"],
            "unregistered.log",
        )

        def pair() -> list[dict] | None:
            rows = kwin_list(unregistered.pid, a["caption"])
            return rows if len(rows) == 2 else None

        ambiguous = until(pair, "same-process unregistered twin windows missing")
        unsupported = []
        for window in ambiguous:
            view = snapshot(client, window["window_id"])
            assert view["status"] == "unsupported" and "tree" not in view
            unsupported.append(window["window_id"])
            refuses(client, {**other_args, "window_id": window["window_id"]})
        record("unregistered-identical-twins-refused", uuids=unsupported, pid=unregistered.pid)

        with patch.dict(os.environ, {"KWIN_MCP_EXPLICIT_AX_TEST": "0"}):
            legacy = mod.Desktop(stage / "heuristic-mcp")
        try:
            assert legacy.call("session_connect").startswith("Connected to live KWin session.")
            for uid in unsupported:
                view = snapshot(legacy, uid)
                assert view["status"] == "unsupported" and "tree" not in view
            record("ordinary-read-rejects-indistinguishable-twins", uuids=unsupported)

            marker = stage / "gtk-mutation"
            gtk = start_fixture(
                ["/usr/bin/python3", os.environ["AX_BOAT_GTK_FIXTURE"], str(marker)], "gtk.log"
            )

            def gtk_pair() -> list[dict] | None:
                rows = kwin_list(gtk.pid, "Identical GTK fixture")
                return rows if len(rows) == 2 else None

            def gtk_snapshot(uid: str) -> dict | None:
                view = snapshot(legacy, uid)
                return view if view["status"] == "ok" else None

            rows = until(gtk_pair, "GTK twins missing")
            for window in rows:
                uid = window["window_id"]
                view = until(
                    lambda uid=uid: gtk_snapshot(uid), "GTK accessible peer inventory not ready"
                )
                assert view["match"] == "pid_title_and_unique_gtk3_client_size", view
                assert all("action_handle" not in node for node in nodes(view["tree"]))
                assert snapshot(client, uid)["status"] == "unsupported"
                refuses(client, {**other_args, "window_id": uid})
            assert not marker.exists()
            record("gtk3-heuristic-read-only", uuids=[row["window_id"] for row in rows])
            explicit_legacy = legacy.call(
                "invoke_ui_action",
                query="Alpha toggle",
                app_name="kwin-benchmark-gtk",
                action="click",
                verify_states=["checked"],
            )
            assert explicit_legacy.endswith("requested states verified"), explicit_legacy
            assert marker.read_text() == "Alpha=True\n"
            record("explicit-legacy-route", result=explicit_legacy.split("\n", 1)[1])
        finally:
            legacy.close()

        lock_args = press_args(snapshot(client, twin)["tree"], twin)
        locker_name = "org.freedesktop.ScreenSaver"
        owner = until(
            lambda: bus.get_name_owner(locker_name) if bus.name_has_owner(locker_name) else None,
            "private locker missing",
        )
        assert owner == bus.get_name_owner("org.kde.KWin")
        locker = dbus.Interface(bus.get_object(owner, "/ScreenSaver"), locker_name)
        locker.Lock(timeout=2)
        until(lambda: locker.GetActive(timeout=2), "private KWin locker did not lock")
        assert snapshot(client, twin)["status"] == "unsupported"
        record("locked-private-compositor-refused", result=refuses(client, lock_args))
    finally:
        client.close()
