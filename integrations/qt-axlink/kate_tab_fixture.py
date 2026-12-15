"""Check an unused public text receipt across a user-visible Kate tab switch."""

from __future__ import annotations

import subprocess
import time
from typing import TYPE_CHECKING

from registered_text_fixture import TextMcp, pointer_and_active, record, refused, verified

if TYPE_CHECKING:
    from pathlib import Path

ORIGINAL = "A🧪|old|Z\n"
REPLACEMENT = "e\u0301🧪-longer"
SPAN = {"start": 3, "end": 6, "expected": "old"}


def seed_tabs(stage: Path) -> tuple[Path, Path]:
    a, b = (stage / f"kate-tab-{name}.txt" for name in ("A", "B"))
    for path in (a, b):
        path.write_bytes(ORIGINAL.encode("utf-8"))
    assert not a.samefile(b)
    sessions = stage / "data" / "kate" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "QAx.katesession").write_text(
        "[Open Documents]\nCount=2\n"
        f"[Document 0]\nURL={a.as_uri()}\nEncoding=UTF-8\n"
        f"[Document 1]\nURL={b.as_uri()}\nEncoding=UTF-8\n"
        "[Open MainWindows]\nCount=1\n"
        "[MainWindow0]\nActive ViewSpace=0\n"
        "[MainWindow0-Splitter 0]\nChildren=MainWindow0-ViewSpace 0\nOrientation=1\nSizes=580\n"
        "[MainWindow0-ViewSpace 0]\nActive View=0\nDocuments=0,1\n",
        encoding="utf-8",
    )
    return a, b


def verify_tabs(
    stage: Path, files: tuple[Path, Path], *, env, until, inventory, lookup, factory=TextMcp
) -> None:
    a, b = files
    test = factory(stage, "kate-tab-mcp")
    try:

        def active_document(path: Path) -> dict | None:
            rows = inventory()
            if len(rows) == 1 and rows[0]["active"] and path.name in rows[0]["caption"]:
                return rows[0]
            return None

        before = until(lambda: active_document(a), "Kate did not open tab A in a single window")
        uid = before["window_id"]
        binding = until(lambda: lookup(uid), "Kate window was not registered")
        observer = pointer_and_active(stage)
        assert observer["active"] == uid

        def switch(path: Path, key: str) -> dict:
            test.key(key)
            row = until(lambda: active_document(path), f"Kate did not switch to {path.name}")
            assert row["window_id"] == uid, row
            return row

        def copy_selection() -> str:
            # Independent oracle for the owned guest only. Clear first so
            # the copy cannot accidentally read a previous tab's selection.
            subprocess.run(["wl-copy", "--clear"], check=True, timeout=3, env=env)
            test.key("ctrl+c")

            def paste() -> bytes | None:
                response = subprocess.run(
                    ["wl-paste", "--no-newline"], capture_output=True, timeout=2, env=env
                )
                return response.stdout if response.returncode == 0 else None

            return until(paste, "Kate Copy did not populate the clipboard").decode("utf-8")

        def select_range() -> dict:
            inspection = test.wait_for_inspection(uid, until)
            assert inspection["untrusted_text"] == ORIGINAL, inspection
            result = test.text("select", window_id=uid, handle=inspection["handle"], **SPAN)
            verified(result)
            selection = test.inspect(uid)
            assert selection["untrusted_text"] == ORIGINAL, selection
            assert selection["selection"] == [SPAN["start"], SPAN["end"]], selection
            return selection

        def read_and_save(path: Path) -> dict:
            assert active_document(path)
            test.key("ctrl+a")
            buffer = copy_selection()
            test.key("ctrl+s")
            until(
                lambda: path.read_bytes() == buffer.encode("utf-8"),
                f"Saved bytes differ for {path.name}",
            )
            return {"file": path.name, "buffer": buffer, "saved_hex": path.read_bytes().hex()}

        test.client.case = "prime-tab-b"
        switch(b, "ctrl+pagedown")
        initial_b = select_range()
        assert copy_selection() == SPAN["expected"]

        test.client.case = "capture-tab-a"
        switch(a, "ctrl+pageup")
        capture_started = time.monotonic()
        stale = select_range()
        assert copy_selection() == SPAN["expected"]

        test.client.case = "submit-original-receipt-on-tab-b"
        after = switch(b, "ctrl+pagedown")
        # This Copy check observes the native selection. No MCP accessibility
        # snapshot or text inspection occurs between the tab switch and edit.
        selected_b = copy_selection()
        assert selected_b == SPAN["expected"], selected_b
        stale_result = test.text(
            "replace", window_id=uid, handle=stale["handle"], replacement=REPLACEMENT, **SPAN
        )
        age = time.monotonic() - capture_started
        assert age < stale["expires_in_seconds"] - 1, age
        assert lookup(uid) == binding
        assert pointer_and_active(stage) == observer
        record(
            "kate-stale-receipt-after-tab-switch",
            before=before,
            after=after,
            registration=binding,
            selection_a=stale["selection"],
            selection_b=initial_b["selection"],
            selected_text_b=selected_b,
            receipt_age_upper_bound_seconds=round(age, 3),
            result=stale_result,
        )

        test.client.case = "independent-buffers-and-files-after-stale"
        stale_b = read_and_save(b)
        switch(a, "ctrl+pageup")
        stale_a = read_and_save(a)
        record("kate-tab-values-after-stale", a=stale_a, b=stale_b)
        assert stale_a["buffer"] == stale_b["buffer"] == ORIGINAL
        refused(stale_result)
        assert "expired" not in stale_result["reason"].casefold(), stale_result

        test.client.case = "fresh-receipt-on-tab-b"
        switch(b, "ctrl+pagedown")
        fresh = select_range()
        result = test.text(
            "replace", window_id=uid, handle=fresh["handle"], replacement=REPLACEMENT, **SPAN
        )
        verified(result)
        wanted = ORIGINAL.replace(SPAN["expected"], REPLACEMENT)
        assert test.inspect(uid)["untrusted_text"] == wanted

        test.client.case = "independent-buffers-and-files-after-fresh"
        fresh_b = read_and_save(b)
        switch(a, "ctrl+pageup")
        fresh_a = read_and_save(a)
        assert fresh_b["buffer"] == wanted and fresh_a["buffer"] == ORIGINAL
        assert pointer_and_active(stage) == observer
        record("kate-fresh-tab-b-only", window_id=uid, result=result, a=fresh_a, b=fresh_b)
    finally:
        test.close()
