"""Run via integrations/qt-axlink/private.sh agent in a disposable Fedora guest."""

from __future__ import annotations

import json
import os
import time
from typing import TYPE_CHECKING

from agent_client import Client
from registered_text_fixture import TextMcp, nodes, pointer_and_active

if TYPE_CHECKING:
    from pathlib import Path


class AgentEditor(TextMcp):
    """Reuse Kate's external copy/save/undo oracles, route all edits through --agent."""

    def __init__(self, stage: Path, label: str):
        super().__init__(stage, label)
        self.agent = Client(stage / "agent")
        assert self.agent.call("desktop", action="attach")["status"] == "ok"

    def _observe(self, wid: str):
        result = self.agent.call("inspect_window", window_id=wid, mode="text", image="never")
        if result.get("semantics") != "registered_qt":
            return {"status": "unsupported", "result": result}
        [(ref, item)] = result["elements"].items()
        return {
            "status": "ok",
            "handle": (result["view"], ref, wid),
            "untrusted_text": item["text"],
            "selection": item["selection"],
            "selection_status": item["selection_status"],
            "expires_in_seconds": result["expires_in"],
        }

    def text(self, operation, *, window_id, handle, **kwargs):
        token, ref, wid = handle
        assert window_id == wid
        result = self.agent.call("act", view=token, steps=[dict(op=operation, ref=ref, **kwargs)])
        return result["steps"][0] if "steps" in result else result

    def check_locked(self, wid):
        result = self.agent.call("inspect_window", window_id=wid, mode="text", image="always")
        assert result["status"] == "unavailable" and "view" not in result, result
        assert not self.agent.image and "elements" not in result

    def close(self):
        try:
            self.agent.__exit__(None, None, None)
        finally:
            super().close()


def qualify(stage: Path, trio, until, matched_rows):
    assert os.environ["AXLINK_PRIVATE_RUNTIME"] == str(stage / "r")
    assert os.environ["AX_BASELINE_LAUNCHER"]
    a, b = sorted(trio, key=lambda t: t[2]["token"])
    wid, peer = a[0]["window_id"], b[0]["window_id"]
    assert a[1]["pid"] == b[1]["pid"] and a[1]["root"] != b[1]["root"]
    assert a[0]["caption"] == b[0]["caption"]
    baseline = pointer_and_active(stage)
    assert baseline["active"] and baseline["active"] != wid, baseline

    def journal():
        return [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]

    def state(token="axfixtureA"):
        return next(e for e in reversed(journal()) if e["token"] == token)

    def emit(case, **data):
        print(json.dumps({"case": case, **data}, ensure_ascii=False), flush=True)

    def control(command):
        pending = stage / "cmd.new"
        pending.write_text(command)
        pending.rename(stage / "cmd")
        until(lambda: not (stage / "cmd").exists(), "missing fixture acknowledgement")

    with Client(stage / "baseline", legacy=True) as base, Client(stage / "agent") as agent:
        assert base.call("session_connect").startswith("Connected")
        inventory = agent.call("desktop", action="attach")
        assert inventory["active"] == baseline["active"] and not inventory["foreground_available"]
        emit(
            "init",
            focus=baseline,
            target=wid,
            peer=peer,
            legacy_tools=len(base.tools),
            agent_tools=len(agent.tools),
        )

        def inspect(window=wid, mode="auto"):
            data = agent.call("inspect_window", window_id=window, mode=mode, image="never")
            assert data["status"] == "ok" and data["elements"], data
            assert "private-fixture-value" not in json.dumps(data)
            return data

        def act(view, *steps, **kw):
            return agent.call("act", view=view["view"], steps=list(steps), **kw)

        def find(view, label):
            [ref] = [k for k, e in view["elements"].items() if e.get("label") == label]
            return ref

        legacy = base.call("window_accessibility", window_id=wid, include_action_handles=True)
        button = next(n for n in nodes(legacy["tree"]) if n["role"] in {"button", "push button"})
        observer = next(n for n in nodes(legacy["tree"]) if n["role"] == "check box")
        view = inspect()
        action, check = find(view, "Toggle verification"), find(view, "Verification state")
        assert not view["foreground"] and not view["pointer_input"]
        twin = inspect(peer)
        assert find(twin, "Toggle verification") != action

        def press(wanted):
            return {
                "op": "press",
                "ref": action,
                "expect": {"ref": check, "state": "checked", "present": wanted},
            }

        assert act(twin, press(True))["dispatched"] is False
        denied = act(inspect(), {"op": "key", "key": "ctrl+f"}, allow_foreground=True)
        assert denied["dispatched"] is False and not state()["checked"]
        emit("denied-foreign-ref-and-attached-input", passed=True)

        # Paired trials. Each gets a warm initial discovery and one tool call
        # per toggle. Read the application journal and KWin outside each timer.
        view = inspect()
        for pair in range(10):
            for profile in ["agent", "main"] if pair % 2 == 0 else ["main", "agent"]:
                before = pointer_and_active(stage)
                prior = len(journal())
                wanted = not state()["checked"]
                start = time.monotonic()
                if profile == "main":
                    result = base.call(
                        "window_run_steps",
                        window_id=wid,
                        steps=[
                            {
                                "op": "press",
                                "key": button["action_key"],
                                "verify_key": observer["action_key"],
                                "state": "checked",
                                "present": wanted,
                            }
                        ],
                    )
                else:
                    result = act(view, press(wanted))
                    view = result
                seconds = time.monotonic() - start
                after = pointer_and_active(stage)
                events = journal()[prior:]
                assert len(events) == 1 and events[0]["token"] == "axfixtureA", events
                assert result["status"] == "verified" and state()["checked"] == wanted, result
                if profile == "agent":
                    assert ("checked" in result["changed"][check]["states"]) == wanted, result
                assert not state("axfixtureB")["checked"] and before == after == baseline
                emit(
                    "toggle",
                    profile=profile,
                    pair=pair,
                    calls=1,
                    seconds=seconds,
                    expected=wanted,
                    actual=state()["checked"],
                    events=len(events),
                    verified=result["status"],
                    before=before,
                    after=after,
                )
                if profile == "main":
                    # Refresh outside timing: another client just mutated this window.
                    view = inspect()
        assert not state()["checked"]
        for n in (0, 1):
            wanted = [(i + n) % 2 == 0 for i in range(5)]
            prefix = len(journal())
            view = act(view, *(press(value) for value in wanted))
            assert view["verified"] and len(view["steps"]) == 5, view
            changes = journal()[prefix:]
            assert [e["checked"] for e in changes] == wanted
            assert all(e["token"] == "axfixtureA" for e in changes)
            assert pointer_and_active(stage) == baseline
            emit(
                "native-batch",
                calls=1,
                seconds=agent.times[-1],
                expected=wanted,
                actual=[e["checked"] for e in changes],
                focus=baseline,
            )
        prefix = len(journal())
        failed = act(
            view, press(True), {"op": "assert", "expect": press(False)["expect"]}, press(False)
        )
        assert [r["status"] for r in failed["steps"]] == ["verified", "refused"], failed
        assert failed["status"] == "partial" and failed["dispatched"] is True
        assert failed["skipped"] == 1 and len(journal()) == prefix + 1 and state()["checked"]
        assert act(view, press(False))["dispatched"] is False
        emit("abort-and-replay", steps=failed["steps"], skipped=failed["skipped"])

        text = inspect(mode="text")
        [ref] = text["elements"]
        expected = "A🧪|old|Z"
        assert text["elements"][ref]["text"] == expected
        selection = {"op": "select", "ref": ref, "start": 3, "end": 6, "expected": "old"}
        replacement = "e\u0301🧪-much-longer"
        change = {**selection, "op": "replace", "replacement": replacement}
        prefix = len(journal())
        result = act(text, selection, change)
        assert result["status"] == "verified", result
        assert any(e["selection"] == "old" for e in journal()[prefix:])
        assert result["changed"][ref]["text"] == state()["value"] == f"A🧪|{replacement}|Z"
        assert state("axfixtureB")["value"] == "B🧪|sibling|Z"
        assert pointer_and_active(stage) == baseline
        emit(
            "unicode-batch",
            before=expected,
            selected="old",
            target=state(),
            peer=state("axfixtureB"),
            steps=result["steps"],
            focus=baseline,
        )
        stale = inspect(mode="text")
        control("close_a")
        control("reopen_a")
        reopened = until(matched_rows, "missing replacement window")
        fresh = next(r for r in reopened if r[2]["token"] == "axfixtureC")
        assert fresh[0]["window_id"] != wid and fresh[0]["caption"] == a[0]["caption"]
        prefix = len(journal())
        refused = act(
            stale,
            {"op": "set_value", "ref": ref, "expected": state()["value"], "replacement": "never"},
        )
        assert refused["steps"][0]["dispatched"] is False and len(journal()) == prefix
        assert state("axfixtureC")["value"] == expected
        emit("stale-reopen", old=wid, new=fresh[0]["window_id"], result=refused["steps"][0])
