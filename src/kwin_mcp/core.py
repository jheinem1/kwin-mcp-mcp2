"""Core automation engine for KDE Wayland GUI automation.

Contains all tool logic independent of the MCP transport layer.
Can be used directly from the CLI or wrapped by the MCP server.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from kwin_mcp.coordinates import map_point, native_size_matches, output_geometry
from kwin_mcp.input import InputBackend, MouseButton
from kwin_mcp.screenshot import (
    capture_frame_burst,
    capture_output_dbus,
    capture_screenshot_to_file,
    capture_window_dbus,
    screenshot_metadata,
)
from kwin_mcp.semantic_actions import TTL_SECONDS, SnapshotHandles, report, valid_request
from kwin_mcp.session import LiveSession, Session, SessionConfig, SessionType
from kwin_mcp.text_edit import TextEditHandles, fingerprint, valid_edit, valid_target, valid_text
from kwin_mcp.windows import WindowReader

# Install hints for external binaries
_INSTALL_HINTS: dict[str, str] = {
    "wl-paste": (
        "wl-paste not found. Install wl-clipboard "
        "(e.g. 'sudo pacman -S wl-clipboard' or 'sudo apt install wl-clipboard')."
    ),
    "wl-copy": (
        "wl-copy not found. Install wl-clipboard "
        "(e.g. 'sudo pacman -S wl-clipboard' or 'sudo apt install wl-clipboard')."
    ),
    "wtype": (
        "wtype not found. Install wtype "
        "(e.g. 'sudo pacman -S wtype' or build from https://github.com/atx/wtype)."
    ),
    "dbus-send": (
        "dbus-send not found. Install dbus (e.g. 'sudo pacman -S dbus' or 'sudo apt install dbus')."
    ),
    "spectacle": (
        "spectacle not found. Install spectacle "
        "(e.g. 'sudo pacman -S spectacle' or 'sudo apt install kde-spectacle')."
    ),
    "wayland-info": (
        "wayland-info not found. Install wayland-utils "
        "(e.g. 'sudo pacman -S wayland-utils' or 'sudo apt install wayland-utils')."
    ),
}
_MAX_MODEL_TEXT = 16_384


def _bounded_text(text: str, limit: int = _MAX_MODEL_TEXT) -> str:
    """Bound untrusted tool output before returning it to the model."""
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n… truncated {omitted} characters"


def _untrusted_text(source: str, text: str) -> str:
    """Mark and bound application-controlled model context."""
    return _bounded_text(f"[{source}; untrusted application output]\n{text}")


class AutomationEngine:
    """Core automation engine encapsulating all tool logic.

    Manages session lifecycle, input injection, screenshot capture,
    accessibility queries, and clipboard operations.
    """

    def __init__(self, *, reuse_window_reader: bool = False) -> None:
        self._window_reader = WindowReader() if reuse_window_reader else None
        self._session: Session | LiveSession | None = None
        self._input: InputBackend | None = None
        self._clipboard_enabled: bool = False
        self._wl_copy_proc: subprocess.Popen[bytes] | None = None
        self._keep_screenshots: bool = False
        self._captures: dict[str, dict] = {}
        self._semantic_handles = SnapshotHandles()
        self._semantic_lock = threading.RLock()
        self._text_handles = TextEditHandles()

    # ── Private helpers ───────────────────────────────────────────────────

    def _get_session(self) -> Session | LiveSession:
        if self._session is None or not self._session.is_running:
            msg = "No active session. Call session_start or session_connect first."
            raise RuntimeError(msg)
        return self._session

    def _get_input(self) -> InputBackend:
        if self._input is None:
            msg = "No input backend. Call session_start or session_connect first."
            raise RuntimeError(msg)
        return self._input

    def _session_env(self) -> dict[str, str]:
        """Build environment dict for tools that need the isolated session."""
        session = self._get_session()
        env = {**os.environ}
        info = session.info
        if info:
            if info.dbus_address:
                env["DBUS_SESSION_BUS_ADDRESS"] = info.dbus_address
            if info.atspi_bus_address:
                env["AT_SPI_BUS_ADDRESS"] = info.atspi_bus_address
            env["WAYLAND_DISPLAY"] = info.wayland_socket
            if info.home_dir:
                home = str(info.home_dir)
                env["HOME"] = home
                env["XDG_CONFIG_HOME"] = str(info.home_dir / ".config")
                env["XDG_DATA_HOME"] = str(info.home_dir / ".local" / "share")
                env["XDG_CACHE_HOME"] = str(info.home_dir / ".cache")
                env["XDG_STATE_HOME"] = str(info.home_dir / ".local" / "state")
        env["QT_QPA_PLATFORM"] = "wayland"
        env.pop("DISPLAY", None)
        return env

    def _run_atspi(
        self,
        op: str,
        *,
        retry: bool = True,
        session_env: dict[str, str] | None = None,
        **kwargs: object,
    ) -> dict:
        """Run an AT-SPI2 query in a subprocess with the isolated session's D-Bus address.

        The gi.repository.Atspi library caches the D-Bus connection process-wide,
        so we must run queries in a fresh subprocess that inherits the correct
        DBUS_SESSION_BUS_ADDRESS from the isolated dbus-run-session.

        Retries once on failure to handle transient AT-SPI2 bus instability.
        """
        env = self._session_env() if session_env is None else session_env
        if op in {"window_accessibility", "window_semantic_action"}:
            # Always resolve the accessibility bus through this selected session.
            env = {k: v for k, v in env.items() if k != "AT_SPI_BUS_ADDRESS"}
        # One wall-clock budget, including retry, not 30 seconds per attempt.
        timeout_ms = kwargs.get("timeout_ms", 5000)
        if not isinstance(timeout_ms, (int, float)) or not 0 <= timeout_ms <= 59000:
            raise ValueError("timeout_ms must be between 0 and 59000")
        budget = max(1.0, timeout_ms / 1000 + 1)
        deadline = time.monotonic() + budget
        payload = json.dumps({"op": op, "request_timeout_ms": int(budget * 1000), **kwargs})

        last_error = ""
        attempts = 2 if retry else 1
        for attempt in range(attempts):
            if attempt > 0:
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "kwin_mcp.accessibility"],
                    input=payload,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=remaining,
                )
            except subprocess.TimeoutExpired:
                last_error = f"AT-SPI2 operation deadline exceeded (op={op}); outcome unknown"
                continue

            if result.returncode != 0:
                stderr = _bounded_text(result.stderr, 4096)
                last_error = f"AT-SPI2 query failed (exit {result.returncode}): {stderr}"
                continue

            try:
                response = json.loads(result.stdout)
            except json.JSONDecodeError:
                last_error = f"AT-SPI2 query returned invalid JSON: {result.stdout[:200]}"
                continue
            if (
                not isinstance(response, dict)
                or type(response.get("ok")) is not bool
                or not isinstance(
                    response.get("result" if response["ok"] else "error"), (str, list)
                )
            ):
                last_error = "AT-SPI2 query returned an invalid response shape"
                continue
            return response

        suffix = (
            " Read retries are bounded by the original deadline."
            if retry
            else " Mutation outcome unknown; inspect current state before retrying."
        )
        msg = f"{last_error}.{suffix}"
        raise RuntimeError(msg)

    def _with_frame_capture(
        self,
        action_result: str,
        screenshot_after_ms: list[int] | None,
    ) -> str:
        """Append frame captures to an action result if requested."""
        if not screenshot_after_ms:
            return action_result

        # Input has already been dispatched. Never turn an observation failure
        # into an action error that might cause a client to repeat the input.
        try:
            session = self._get_session()
            info = session.info
            if info is None:
                raise RuntimeError("No session info available")
            frames = capture_frame_burst(
                dbus_address=info.dbus_address,
                output_dir=info.screenshot_dir,
                delays_ms=screenshot_after_ms,
                wayland_socket=info.wayland_socket,
            )
            lines = [
                action_result,
                "Action status: dispatched; effect not verified.",
                f"Observation status: captured {len(frames)} frames:",
            ]
            for delay_ms, path in zip(sorted(screenshot_after_ms), frames, strict=True):
                lines.append(f"  {delay_ms}ms: {path}")
                lines.append(json.dumps(screenshot_metadata(path)))
            return "\n".join(lines)
        except Exception as exc:
            return (
                f"{action_result}\nAction status: dispatched; effect not verified.\n"
                f"Observation status: failed ({_bounded_text(str(exc), 1024)}).\n"
                "Do not repeat the action because capture failed; inspect current state first."
            )

    # ── Session management ────────────────────────────────────────────────

    def session_start(
        self,
        app_command: str = "",
        screen_width: int = 1920,
        screen_height: int = 1080,
        enable_clipboard: bool = False,
        keep_screenshots: bool = False,
        isolate_home: bool = False,
        keep_home: bool = False,
        env: dict[str, str] | None = None,
    ) -> str:
        """Start an isolated KWin Wayland session, optionally launching an app."""
        if self._session is not None and self._session.is_running:
            return "Session already running. Call session_stop first."

        self._clipboard_enabled = enable_clipboard

        self._session = Session()
        config = SessionConfig(
            screen_width=screen_width,
            screen_height=screen_height,
            enable_clipboard=enable_clipboard,
            keep_screenshots=keep_screenshots,
            isolate_home=isolate_home,
            keep_home=keep_home,
        )
        info = self._session.start(config)

        result = f"Session started. Wayland socket: {info.wayland_socket}"
        if info.home_dir:
            result += f"\nIsolated home: {info.home_dir}"

        if app_command:
            cmd = shlex.split(app_command)
            app_info = self._session.launch_app(cmd, extra_env=env)
            result += f"\nApp launched (PID={app_info.pid})"
            result += f"\nApp log: {app_info.log_path}"

        # Set up input backend via KWin's EIS D-Bus interface
        time.sleep(0.5)
        try:
            self._input = InputBackend(info.dbus_address)
            input_status = "Input backend: KWin EIS"
        except (OSError, RuntimeError) as exc:
            self._input = None
            input_status = f"No input backend: {exc}"
        result += f"\n{input_status}"

        return result

    def session_connect(
        self,
        dbus_address: str = "",
        wayland_display: str = "",
        keep_screenshots: bool = False,
        *,
        enable_input: bool = True,
    ) -> str:
        """Connect to an existing KWin session (e.g. the real desktop)."""
        if self._session is not None and self._session.is_running:
            return "Session already running. Call session_stop first."

        dbus_addr = dbus_address or os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
        wayland_disp = wayland_display or os.environ.get("WAYLAND_DISPLAY", "")

        if not dbus_addr:
            return (
                "No D-Bus address available. Provide dbus_address parameter "
                "or ensure $DBUS_SESSION_BUS_ADDRESS is set."
            )
        if not wayland_disp:
            return (
                "No Wayland display available. Provide wayland_display parameter "
                "or ensure $WAYLAND_DISPLAY is set."
            )

        # Validate KWin is reachable on the given D-Bus
        import dbus as dbus_module
        import dbus.bus

        try:
            bus = dbus.bus.BusConnection(dbus_addr)
            bus.get_object("org.kde.KWin", "/org/kde/KWin")
        except dbus_module.DBusException as exc:
            return f"Cannot reach KWin on D-Bus ({dbus_addr}): {exc}"

        screenshot_dir = Path(tempfile.mkdtemp(prefix="kwin-mcp-screenshots-"))

        session = LiveSession(dbus_addr, wayland_disp, screenshot_dir)
        session._keep_screenshots = keep_screenshots
        self._session = session
        self._keep_screenshots = keep_screenshots

        result = f"Connected to live KWin session. D-Bus: {dbus_addr}, Wayland: {wayland_disp}"
        self._clipboard_enabled = enable_input
        if not enable_input:
            self._input = None
            return result + "\nInput and clipboard disabled."

        # Set up the KWin EIS input backend.
        time.sleep(0.3)
        try:
            self._input = InputBackend(dbus_addr)
            result += "\nInput backend: KWin EIS"
        except (OSError, RuntimeError) as exc:
            self._input = None
            result += f"\nNo input backend: {exc}. Observation tools remain available."

        return result

    def session_stop(self) -> str:
        """Stop the current session and clean up."""
        if self._window_reader is not None:
            self._window_reader.close()
        if self._session is None:
            return "No session running."

        # Clean up wl-copy process if active
        if self._wl_copy_proc is not None:
            self._wl_copy_proc.terminate()
            try:
                self._wl_copy_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._wl_copy_proc.kill()
            self._wl_copy_proc = None
        self._clipboard_enabled = False

        if self._input is not None:
            self._input.close()

        is_live = isinstance(self._session, LiveSession)
        if isinstance(self._session, LiveSession):
            self._session.stop(keep_screenshots=self._keep_screenshots)
        else:
            self._session.stop()
        self._session = None
        with self._semantic_lock:
            self._semantic_handles.clear()
            self._text_handles.clear()
        self._input = None
        self._keep_screenshots = False

        return "Disconnected from live session." if is_live else "Session stopped."

    # ── Screenshot / Accessibility ────────────────────────────────────────

    def screenshot(self, include_cursor: bool = False) -> str:
        """Capture a screenshot of the isolated session."""
        session = self._get_session()
        info = session.info
        if info is None:
            msg = "No session info available"
            raise RuntimeError(msg)

        path = capture_screenshot_to_file(
            dbus_address=info.dbus_address,
            wayland_socket=info.wayland_socket,
            include_cursor=include_cursor,
            output_dir=info.screenshot_dir,
        )
        size_kb = path.stat().st_size / 1024
        return f"Screenshot saved: {path} ({size_kb:.1f} KB)\n" + json.dumps(
            screenshot_metadata(path)
        )

    def kwin_windows(self) -> str:
        """List compositor window IDs and output geometry, not accessibility titles."""
        from kwin_mcp.windows import run_window_operation

        result = run_window_operation("list", env=self._session_env())
        return _untrusted_text("KWin window metadata", json.dumps(result))

    def activate_window(self, window_id: str) -> str:
        """Request exact-ID activation; report verification separately from dispatch."""
        from kwin_mcp.windows import run_window_operation

        result = run_window_operation("activate", window_id=window_id, env=self._session_env())
        return _untrusted_text("KWin activation", json.dumps(result))

    def window_accessibility(
        self,
        window_id: str,
        max_depth: int = 6,
        max_nodes: int = 100,
        include_labels: bool = False,
        include_action_handles: bool = False,
        include_text_handles: bool = False,
    ) -> str:
        """Get a bounded, read-only AT-SPI snapshot of one exact KWin window."""
        result = self._window_snapshot(
            window_id,
            max_depth,
            max_nodes,
            include_labels,
            include_action_handles,
            include_text_handles,
        )
        return _untrusted_text("Exact window accessibility", json.dumps(result))

    def _window_snapshot(
        self,
        window_id: str,
        max_depth: int,
        max_nodes: int,
        include_labels: bool,
        include_action_handles: bool,
        include_text_handles: bool,
        *,
        compact: bool = False,
    ) -> dict:
        """Internal snapshot before wire formatting. Never expose raw node identities."""
        from kwin_mcp.ax_link import explicit_test_runtime_requested, root_from_binding
        from kwin_mcp.windows import run_window_operation

        if type(max_depth) is not int or not 0 <= max_depth <= 12:
            raise ValueError("max_depth must be an integer from 0 to 12")
        if type(max_nodes) is not int or not 1 <= max_nodes <= 200:
            raise ValueError("max_nodes must be an integer from 1 to 200")
        if type(include_labels) is not bool or type(include_action_handles) is not bool:
            raise ValueError("Accessibility options must be boolean")
        if type(include_text_handles) is not bool or (
            include_text_handles and (include_labels or include_action_handles)
        ):
            raise ValueError("Text handle discovery is separate from labels and action handles")
        session = self._get_session()
        info = session.info
        if info is None:
            raise RuntimeError("No session info available")
        if info.session_type not in (SessionType.LIVE, SessionType.VIRTUAL):
            raise RuntimeError("Unrecognized session type")
        live = info.session_type is SessionType.LIVE
        env = self._session_env()
        if self._session is not session:
            raise RuntimeError("Selected session changed")

        exact_link = explicit_test_runtime_requested(env)
        staged = self._private_semantic_socket(env) and (
            not live or self._attached_private_stage(env)
        )
        can_issue = (include_action_handles or include_text_handles) and staged

        def compositor_target() -> dict:
            op = "atspi_explicit_target" if exact_link else "atspi_target"
            # A private compositor without a ScreenSaver service still checks
            # its own lock state inside the registered-root broker.
            target = run_window_operation(
                op,
                window_id=window_id,
                env=env,
                require_unlocked=live and not staged,
                reader=self._window_reader,
            )
            if exact_link:
                pid = target.get("pid")
                verified = {
                    "pid": pid,
                    "root": target.get("wayland_ax_root"),
                    "window_id": target.get("window_id"),
                }
                if (
                    type(pid) is not int
                    or root_from_binding(verified, window_id=window_id, pid=pid) is None
                ):
                    raise RuntimeError("Explicit accessibility root is unavailable")
            return target

        result: dict[str, Any]
        try:
            if include_text_handles and not staged:
                raise RuntimeError("Text handles require a private registered stage")
            target = compositor_target()
            response = self._run_atspi(
                "window_accessibility",
                session_env=env,
                target=target,
                max_depth=max_depth,
                max_nodes=max_nodes,
                include_labels=include_labels,
                include_action_handles=include_action_handles and staged,
                include_text_handles=include_text_handles,
                compact=compact,
            )
            if not response["ok"]:
                raise RuntimeError("AT-SPI snapshot not available")
            result = json.loads(response["result"])
            if not isinstance(result, dict) or result.get("status") not in ("ok", "unsupported"):
                raise RuntimeError("Invalid accessibility snapshot")
            if result["status"] == "ok" and (
                self._session is not session
                or compositor_target() != target
                or self._session is not session
            ):
                result = {"status": "unsupported", "reason": "KWin window identity changed"}
            if (
                can_issue
                and result["status"] == "ok"
                and result.get("match") == "compositor_registered_qt_root"
                and result.get("window_id") == target.get("window_id")
            ):
                with self._semantic_lock:
                    if self._session is not session:
                        raise RuntimeError("Selected session changed")
                    tree = result.get("tree")
                    if not isinstance(tree, dict):
                        raise RuntimeError("Malformed accessibility tree")
                    if self._semantic_handles.issue(tree, session, target, press_only=live):
                        result["action_handles_expire_in_seconds"] = TTL_SECONDS
                    elif include_text_handles:
                        result = {
                            "status": "unsupported",
                            "reason": "No supported text control in the bounded registered tree",
                        }
        except (RuntimeError, ValueError):
            result = {
                "status": "unsupported",
                "reason": "Window, accessibility bridge, or unlocked session could not be verified",
            }
        if can_issue and not compact and len(json.dumps(result)) > _MAX_MODEL_TEXT - 128:
            return {
                "status": "unsupported",
                "reason": "Actionable snapshot exceeds output budget; request lower max_nodes",
            }
        return result

    @staticmethod
    def _private_semantic_socket(env: dict[str, str]) -> bool:
        from kwin_mcp.ax_link import private_staging_socket

        return private_staging_socket(env)

    @staticmethod
    def _attached_private_stage(env: dict[str, str]) -> bool:
        """A public attachment must select the parent staging harness bus and socket."""
        address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        return (
            bool(address)
            and env.get("DBUS_SESSION_BUS_ADDRESS") == address
            and env.get("WAYLAND_DISPLAY") == os.environ.get("WAYLAND_DISPLAY") == "axlink-0"
        )

    def window_semantic_action(
        self,
        window_id: str,
        action_handle: str,
        action: str,
        text: str | None = None,
        verify_handle: str | None = None,
        verify_state: str | None = None,
        verify_present: bool | None = None,
    ) -> str:
        """Dispatch one verified semantic action in the private exact Qt staging runtime."""
        from kwin_mcp.windows import run_window_operation

        def render(status: str, dispatched: bool | None, reason: str) -> str:
            return _untrusted_text(
                "Exact window semantic action", json.dumps(report(status, dispatched, reason))
            )

        def refused(reason: str) -> str:
            return render("refused", False, reason)

        if not valid_request(action, text, verify_handle, verify_state, verify_present):
            return refused("Unsupported or incomplete semantic action")
        try:
            win_id = str(uuid.UUID(window_id))
        except (ValueError, TypeError, AttributeError):
            return refused("Invalid exact window UUID")

        with self._semantic_lock:
            try:
                session = self._get_session()
                info = session.info
                env = self._session_env()
                if (
                    info is None
                    or not (
                        info.session_type is SessionType.VIRTUAL
                        or (
                            info.session_type is SessionType.LIVE
                            and action == "press"
                            and self._attached_private_stage(env)
                        )
                    )
                    or not self._private_semantic_socket(env)
                    or self._session is not session
                ):
                    return refused(
                        "Only a private compositor-authoritative staging session is supported"
                    )
                refs = self._semantic_handles.take(action_handle, verify_handle, session, win_id)
                if refs is None:
                    return refused("Expired, used, or mismatched snapshot handles")
                expected, element, observer, expires_at = refs
                if action not in element.get("actions", []):
                    return refused("Snapshot element does not support the requested action")

                def anchor():
                    return run_window_operation(
                        "atspi_explicit_target",
                        window_id=win_id,
                        env=env,
                        reader=self._window_reader,
                    )

                if anchor() != expected or self._session is not session:
                    return refused("Compositor window registration changed")
            except (RuntimeError, ValueError, OSError):
                return refused("Compositor, staging session, or window registration unavailable")
            dispatched = None
            try:
                response = self._run_atspi(
                    "window_semantic_action",
                    retry=False,
                    session_env=env,
                    target=expected,
                    element_ref=element,
                    verify_ref=observer,
                    verify_state=verify_state,
                    verify_present=verify_present,
                    action=action,
                    text=text,
                    expires_at=expires_at,
                )
                if not response["ok"]:
                    raise RuntimeError("Worker result unavailable")
                result = json.loads(response["result"])
                dispatched = result["dispatched"]
                if result["status"] == "refused" and dispatched is False:
                    return refused(result["reason"])
                if (
                    result["status"] == "verified"
                    and dispatched is True
                    and self._session is session
                    and anchor() == expected
                ):
                    return render("verified", True, "Effect observed in the registered root")
            except (RuntimeError, ValueError, OSError, KeyError, TypeError):
                pass
            return render("unverified", dispatched, "Effect unverified; inspect without retrying")

    def file_manager_show(self, paths: list[str], action: str = "show_items") -> str:
        """Show local items/folders using the session's default FileManager1 provider."""
        from kwin_mcp.adapters import show_local_paths

        info = self._get_session().info
        if info is None:
            raise RuntimeError("No session info available")
        return json.dumps(show_local_paths(info.dbus_address, paths, action=action))

    def window_run_steps(self, window_id: str, steps: list[dict[str, object]]) -> str:
        """Run a bounded list of verified semantic steps on one exact window."""
        from kwin_mcp.window_steps import run_window_steps

        session = self._get_session()

        def scoped_reply(reply: str) -> dict:
            _heading, separator, payload = reply.partition("\n")
            if not separator:
                raise ValueError("Missing scoped reply")
            value = json.loads(payload)
            if not isinstance(value, dict):
                raise ValueError("Invalid scoped reply")
            return value

        def snapshot(wid: str) -> dict:
            if self._session is not session:
                raise RuntimeError("Selected session changed")
            reply = self.window_accessibility(
                wid, max_depth=8, max_nodes=96, include_action_handles=True
            )
            return scoped_reply(reply)

        def action(wid: str, handle: str, op: str, **kwargs: object) -> dict:
            if self._session is not session:
                return {"status": "refused", "dispatched": False, "verified": False}
            text = kwargs.get("text")
            verify_handle = kwargs.get("verify_handle")
            verify_state = kwargs.get("verify_state")
            verify_present = kwargs.get("verify_present")
            reply = self.window_semantic_action(
                wid,
                handle,
                op,
                text=text if isinstance(text, str) else None,
                verify_handle=verify_handle if isinstance(verify_handle, str) else None,
                verify_state=verify_state if isinstance(verify_state, str) else None,
                verify_present=verify_present if type(verify_present) is bool else None,
            )
            return scoped_reply(reply)

        result = run_window_steps(window_id, steps, snapshot=snapshot, action=action)
        return _untrusted_text("Scoped window steps", json.dumps(result))

    def screenshot_window(self, window_id: str) -> tuple[dict, bytes | None]:
        """Observe one exact eligible window; never issue input or infer a transform."""
        import dbus

        from kwin_mcp.windows import run_window_operation

        target = str(uuid.UUID(window_id.strip("{}")))
        session = self._get_session()
        info = session.info
        if info is None or info.session_type not in (SessionType.LIVE, SessionType.VIRTUAL):
            raise RuntimeError("No verified KWin session")
        env = self._session_env()

        def snapshot() -> dict:
            if self._session is not session:
                raise RuntimeError("Selected session changed")
            result = run_window_operation(
                "capture_target",
                window_id=target,
                env=env,
                timeout=3.0,
                require_unlocked=info.session_type is SessionType.LIVE,
            )
            if result.get("window_id") != target or "cleanup_warning" in result:
                raise RuntimeError("Could not verify capture target")
            return result

        try:
            before = snapshot()
            size, png = capture_window_dbus(
                info.dbus_address,
                target,
                owner=before["compositor_owner"],
            )
            if snapshot() != before or self._session is not session:
                raise RuntimeError("Capture target changed")
        except (dbus.DBusException, KeyError, RuntimeError, ValueError, OSError):
            return (
                {
                    "status": "unsupported",
                    "window_id": target,
                    "reason": "Window unavailable, changed, or exact capture not authorized",
                },
                None,
            )
        return (
            {
                "status": "ok",
                "window_id": target,
                **size,
                "coordinate_space": "window_image_pixels",
                "transform_available": False,
            },
            png,
        )

    def screenshot_output(self, output_name: str, include_cursor: bool = False) -> str:
        """Capture a named output and retain a short-lived, layout-checked mapping."""
        from kwin_mcp.windows import run_window_operation

        session = self._get_session()
        info = session.info
        if info is None:
            raise RuntimeError("No session info available")
        env = self._session_env()
        before = run_window_operation("list", env=env)
        geometry = output_geometry(before["outputs"], output_name)
        capture_id = uuid.uuid4().hex
        path = info.screenshot_dir / f"output_{capture_id}.png"
        capture_output_dbus(info.dbus_address, output_name, path, include_cursor=include_cursor)
        metadata = screenshot_metadata(path)
        after = run_window_operation("list", env=env)
        try:
            current = output_geometry(after["outputs"], output_name)
        except ValueError:
            current = None
        stable = geometry == current and native_size_matches(
            geometry, metadata["pixel_width"], metadata["pixel_height"]
        )
        metadata.update(
            capture_id=capture_id,
            output_name=output_name,
            transform_available=stable,
            origin=({key: geometry["geometry"][key] for key in ("x", "y")} if stable else None),
            scale=geometry["scale"] if stable else None,
            mapping_lifetime_seconds=60,
        )
        # Cap memory even if a client never uses or expires its receipts.
        now = time.monotonic()
        self._captures = {
            key: value for key, value in self._captures.items() if now - value["created"] <= 60
        }
        if len(self._captures) >= 32:
            del self._captures[next(iter(self._captures))]
        if stable:
            self._captures[capture_id] = {
                "created": now,
                "session": session,
                "output": geometry,
                "width": metadata["pixel_width"],
                "height": metadata["pixel_height"],
            }
        return f"Screenshot saved: {path}\n" + json.dumps(metadata)

    def map_screenshot_point(self, capture_id: str, x: float, y: float) -> str:
        """Map a recent named-output image point; does not dispatch any input."""
        from kwin_mcp.windows import run_window_operation

        session = self._get_session()
        receipt = self._captures.get(capture_id)
        if (
            receipt is None
            or receipt["session"] is not session
            or time.monotonic() - receipt["created"] > 60
        ):
            self._captures.pop(capture_id, None)
            raise ValueError("Unknown, expired or previous-session capture; capture again")
        current = run_window_operation("list", env=self._session_env())
        return json.dumps(
            map_point(
                x, y, receipt["width"], receipt["height"], receipt["output"], current["outputs"]
            )
        )

    def accessibility_tree(
        self,
        app_name: str = "",
        max_depth: int = 8,
        role: str = "",
        max_nodes: int = 200,
    ) -> str:
        """Get the accessibility tree of apps in the isolated session."""
        self._get_session()
        resp = self._run_atspi(
            "tree", app_name=app_name, max_depth=max_depth, role=role, max_nodes=max_nodes
        )
        return _untrusted_text("AT-SPI", resp["result"] if resp["ok"] else resp["error"])

    def find_ui_elements(
        self,
        query: str,
        app_name: str = "",
        states: list[str] | None = None,
        limit: int = 50,
    ) -> str:
        """Find UI elements matching a search query and/or required states."""
        self._get_session()
        resp = self._run_atspi("find", query=query, app_name=app_name, states=states, limit=limit)
        elements = resp["result"]

        # Build descriptive search summary
        criteria: list[str] = []
        if query:
            criteria.append(f"query='{query}'")
        if states:
            criteria.append(f"states={states}")
        search_desc = ", ".join(criteria) if criteria else "(all)"

        if not elements:
            return f"No elements found matching {search_desc}"

        lines = [f"{len(elements)} matches for {search_desc}"]
        for el in elements:
            actions_str = f" {{{','.join(el['actions'])}}}" if el["actions"] else ""
            name = json.dumps(el["name"][:160], ensure_ascii=False)
            lines.append(
                f"{el['role']} {name} {el['x']},{el['y']},{el['width']}x{el['height']}{actions_str}"
            )
        return _untrusted_text("AT-SPI", "\n".join(lines))

    def semantic_text(
        self,
        operation: str,
        *,
        app_pid: int | None = None,
        window_title: str | None = None,
        element_name: str | None = None,
        handle: str | None = None,
        start: int | None = None,
        end: int | None = None,
        expected: str | None = None,
        replacement: str | None = None,
        window_id: str | None = None,
        action_handle: str | None = None,
        require_selection: bool = False,
    ) -> str:
        """Observe or edit one provider-bound plain text entry."""

        def refused(reason: str) -> str:
            return json.dumps(report("refused", False, reason))

        inspect = operation == "inspect"
        exact = window_id is not None
        if window_id is not None:
            try:
                window_id = str(uuid.UUID(window_id))
            except (ValueError, TypeError, AttributeError):
                return refused("Invalid exact window UUID")
        target = {"app_pid": app_pid, "window_title": window_title, "element_name": element_name}
        if inspect:
            if any(arg is not None for arg in (handle, start, end, expected, replacement)):
                return refused("Inspection does not take edit arguments")
            if exact:
                if not action_handle or any(arg is not None for arg in target.values()):
                    return refused("Exact inspection requires the UUID and one snapshot handle")
            elif action_handle is not None or not valid_target(target):
                return refused("GTK inspection requires an explicit PID and two AT-SPI names")
        elif (
            not isinstance(handle, str)
            or len(handle) != 32
            or action_handle is not None
            or any(arg is not None for arg in target.values())
            or not valid_edit(operation, start, end, expected, replacement, exact=exact)
        ):
            return refused("Invalid text edit handle, range, or replacement")

        with self._semantic_lock:
            try:
                session = self._get_session()
                info = session.info
                if (
                    info is None
                    or (not exact and info.session_type is not SessionType.VIRTUAL)
                    or not info.dbus_address
                ):
                    return refused("Semantic text requires an isolated KWin session")
                env = self._session_env()
                if (
                    self._session is not session
                    or env.get("DBUS_SESSION_BUS_ADDRESS") != info.dbus_address
                ):
                    return refused("Selected session changed")
                if exact and not (
                    self._private_semantic_socket(env)
                    and (
                        info.session_type is SessionType.VIRTUAL
                        or self._attached_private_stage(env)
                    )
                ):
                    return refused("Exact text requires a private compositor-authoritative stage")
            except RuntimeError:
                return refused("Isolated KWin session is unavailable")
            env.pop("AT_SPI_BUS_ADDRESS", None)
            observation = None
            deadline = None
            if inspect and exact:
                assert action_handle is not None and window_id is not None
                refs = self._semantic_handles.take(action_handle, None, session, window_id)
                if refs is None:
                    return refused("Expired, used, or mismatched snapshot handle")
                binding, element, _, deadline = refs
                if "inspect_text" not in element.get("actions", []):
                    return refused("Snapshot control does not support text inspection")
                target = {"binding": binding, "element": element}
            if not inspect:
                assert handle is not None
                receipt = self._text_handles.take(session, handle)
                if receipt is None:
                    return refused("Text handle is expired, consumed, or from another session")
                target, observation = receipt
                if target.get("binding", {}).get("window_id") != window_id:
                    return refused("Text handle is bound to another target scope")
            try:
                response = self._run_atspi(
                    "registered_text" if exact else "semantic_text",
                    retry=False,
                    session_env=env,
                    operation=operation,
                    target=target,
                    observation=observation,
                    start=start,
                    end=end,
                    expected=expected,
                    replacement=replacement,
                    expires_at=deadline,
                    require_selection=require_selection,
                )
                if not response["ok"]:
                    raise RuntimeError("Text worker result unavailable")
                result = json.loads(response["result"])
                if self._session is not session or not session.is_running:
                    raise RuntimeError("Selected session changed")
                if result["status"] == "refused" and result["dispatched"] is False:
                    return json.dumps(result)
                if inspect and result["status"] == "ok":
                    value, identity = result["text"], result["_identity"]
                    if not valid_text(value, multiline=exact) or not isinstance(identity, list):
                        raise ValueError("Invalid text observation")
                    token = self._text_handles.issue(
                        session, target, {"identity": identity, "digest": fingerprint(value)}
                    )
                    payload: dict[str, Any] = {
                        "status": "ok",
                        "handle": token,
                        "expires_in_seconds": TTL_SECONDS,
                        "offset_unit": "unicode_code_point",
                        "untrusted_text": value,
                    }
                    if exact:
                        payload["window_id"] = window_id
                    if exact or require_selection:
                        payload.update(
                            selection=result["selection"],
                            selection_status=result["selection_status"],
                        )
                    return json.dumps(payload)
                if not inspect and result["status"] in {"verified", "unverified"}:
                    return json.dumps(result)
            except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                pass
            if inspect:
                return refused("Text observation unavailable")
            return json.dumps(
                report("unverified", None, "Effect unverified; inspect before retrying")
            )

    # ── Mouse tools ───────────────────────────────────────────────────────

    def mouse_click(
        self,
        x: int,
        y: int,
        button: str = "left",
        double: bool = False,
        triple: bool = False,
        modifiers: list[str] | None = None,
        hold_ms: int = 0,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Click at coordinates in the isolated session."""
        inp = self._get_input()
        btn = MouseButton(button)
        click_count = 3 if triple else (2 if double else 1)
        inp.mouse_click(x, y, btn, click_count=click_count, modifiers=modifiers, hold_ms=hold_ms)

        desc = f"Clicked {button} at ({x}, {y})"
        if triple:
            desc += " (triple)"
        elif double:
            desc += " (double)"
        if modifiers:
            desc += f" with {'+'.join(modifiers)}"
        if hold_ms > 0:
            desc += f" held {hold_ms}ms"

        return self._with_frame_capture(desc, screenshot_after_ms)

    def mouse_move(
        self,
        x: int,
        y: int,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Move the mouse cursor to coordinates without clicking."""
        inp = self._get_input()
        inp.mouse_move(x, y)
        result = f"Mouse moved to ({x}, {y})"
        return self._with_frame_capture(result, screenshot_after_ms)

    def mouse_move_relative(
        self,
        dx: float,
        dy: float,
        duration_ms: int = 0,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Move the focused session pointer by relative deltas, including mouse look."""
        self._get_input().mouse_move_relative(dx, dy, duration_ms)
        return self._with_frame_capture(
            f"Relative mouse motion sent: ({dx}, {dy}) over {duration_ms}ms",
            screenshot_after_ms,
        )

    def mouse_scroll(
        self,
        x: int,
        y: int,
        delta: int,
        horizontal: bool = False,
        discrete: bool = False,
        steps: int = 1,
    ) -> str:
        """Scroll at coordinates in the isolated session."""
        inp = self._get_input()
        inp.mouse_scroll(x, y, delta, horizontal=horizontal, discrete=discrete, steps=steps)
        direction = "horizontal" if horizontal else "vertical"
        mode = "discrete" if discrete else "smooth"
        desc = f"Scrolled {direction} ({mode}) by {delta} at ({x}, {y})"
        if steps > 1:
            desc += f" in {steps} steps"
        return desc

    def mouse_drag(
        self,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        button: str = "left",
        modifiers: list[str] | None = None,
        waypoints: list[list[int]] | None = None,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Drag from one point to another in the isolated session."""
        inp = self._get_input()
        btn = MouseButton(button)
        wp: list[tuple[int, int, int]] | None = None
        if waypoints:
            wp = [(w[0], w[1], w[2]) for w in waypoints]
        inp.mouse_drag(from_x, from_y, to_x, to_y, button=btn, modifiers=modifiers, waypoints=wp)

        desc = f"Dragged from ({from_x}, {from_y}) to ({to_x}, {to_y})"
        if modifiers:
            desc += f" with {'+'.join(modifiers)}"
        if waypoints:
            desc += f" via {len(waypoints)} waypoints"
        return self._with_frame_capture(desc, screenshot_after_ms)

    def mouse_button_down(
        self,
        x: int | None = None,
        y: int | None = None,
        button: str = "left",
    ) -> str:
        """Press a mouse button at coordinates without releasing."""
        inp = self._get_input()
        inp.mouse_button_down(x, y, MouseButton(button))
        return f"Button {button} pressed (coordinates: {x}, {y}; None means no movement)"

    def mouse_button_up(
        self,
        x: int | None = None,
        y: int | None = None,
        button: str = "left",
    ) -> str:
        """Release a mouse button at coordinates."""
        inp = self._get_input()
        inp.mouse_button_up(x, y, MouseButton(button))
        return f"Button {button} released (coordinates: {x}, {y}; None means no movement)"

    # ── Keyboard tools ────────────────────────────────────────────────────

    def keyboard_type(
        self,
        text: str,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Type ASCII text into the currently focused element."""
        inp = self._get_input()
        inp.keyboard_type(text)
        result = f"Typed {len(text)} characters"
        return self._with_frame_capture(result, screenshot_after_ms)

    def keyboard_type_unicode(
        self,
        text: str,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Type arbitrary Unicode text including non-ASCII characters."""
        if not shutil.which("wtype") and not shutil.which("wl-copy"):
            return (
                "Neither wtype nor wl-copy found. Install at least one: "
                "wtype (e.g. 'sudo pacman -S wtype') or "
                "wl-clipboard (e.g. 'sudo pacman -S wl-clipboard')."
            )
        inp = self._get_input()
        self._get_session()
        ok = inp.keyboard_type_unicode(text, env=self._session_env())
        result = f"Typed {len(text)} Unicode characters" if ok else "Unicode input failed"
        return self._with_frame_capture(result, screenshot_after_ms)

    def keyboard_key(
        self,
        key: str,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Press and release a key or key combination."""
        inp = self._get_input()
        inp.keyboard_key(key)
        result = f"Pressed: {key}"
        return self._with_frame_capture(result, screenshot_after_ms)

    def keyboard_key_down(self, key: str) -> str:
        """Press and hold a key without releasing."""
        inp = self._get_input()
        inp.keyboard_key_down(key)
        return f"Key down: {key}"

    def keyboard_key_up(self, key: str) -> str:
        """Release a previously held key."""
        inp = self._get_input()
        inp.keyboard_key_up(key)
        return f"Key up: {key}"

    # ── Touch tools ───────────────────────────────────────────────────────

    def touch_tap(
        self,
        x: int,
        y: int,
        hold_ms: int = 0,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Tap at coordinates using touch input."""
        inp = self._get_input()
        inp.touch_tap(x, y, hold_ms=hold_ms)
        desc = f"Touch tap at ({x}, {y})"
        if hold_ms > 0:
            desc += f" held {hold_ms}ms"
        return self._with_frame_capture(desc, screenshot_after_ms)

    def touch_swipe(
        self,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        duration_ms: int = 300,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Swipe from one point to another using single-finger touch input."""
        inp = self._get_input()
        inp.touch_swipe(from_x, from_y, to_x, to_y, duration_ms=duration_ms)
        desc = f"Touch swipe from ({from_x}, {from_y}) to ({to_x}, {to_y}) in {duration_ms}ms"
        return self._with_frame_capture(desc, screenshot_after_ms)

    def touch_pinch(
        self,
        center_x: int,
        center_y: int,
        start_distance: int,
        end_distance: int,
        duration_ms: int = 500,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Perform a two-finger pinch gesture."""
        inp = self._get_input()
        inp.touch_pinch(center_x, center_y, start_distance, end_distance, duration_ms=duration_ms)
        direction = "in" if end_distance < start_distance else "out"
        desc = f"Pinch {direction} at ({center_x}, {center_y}): {start_distance}→{end_distance}px"
        return self._with_frame_capture(desc, screenshot_after_ms)

    def touch_multi_swipe(
        self,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        fingers: int = 3,
        duration_ms: int = 300,
        screenshot_after_ms: list[int] | None = None,
    ) -> str:
        """Perform a multi-finger swipe gesture."""
        inp = self._get_input()
        inp.touch_multi_swipe(from_x, from_y, to_x, to_y, fingers=fingers, duration_ms=duration_ms)
        desc = (
            f"{fingers}-finger swipe from ({from_x}, {from_y}) "
            f"to ({to_x}, {to_y}) in {duration_ms}ms"
        )
        return self._with_frame_capture(desc, screenshot_after_ms)

    # ── Clipboard tools ───────────────────────────────────────────────────

    def clipboard_get(self) -> str:
        """Read the current clipboard content in the isolated session."""
        if not self._clipboard_enabled:
            return (
                "Clipboard not enabled. Pass enable_clipboard=True to session_start, "
                "or use session_connect (clipboard is always enabled for live sessions)."
            )

        env = self._session_env()
        try:
            result = subprocess.run(
                ["wl-paste", "--no-newline"],
                env=env,
                capture_output=True,
                timeout=5,
            )
        except FileNotFoundError:
            return _INSTALL_HINTS["wl-paste"]
        if result.returncode != 0:
            return _untrusted_text(
                "clipboard error",
                f"Failed to read clipboard: {result.stderr.decode(errors='replace')}",
            )
        return _untrusted_text("clipboard", result.stdout.decode(errors="replace"))

    def clipboard_set(self, text: str) -> str:
        """Set the clipboard content in the isolated session."""
        if not self._clipboard_enabled:
            return (
                "Clipboard not enabled. Pass enable_clipboard=True to session_start, "
                "or use session_connect (clipboard is always enabled for live sessions)."
            )

        # Terminate previous wl-copy process (replaced by new content)
        if self._wl_copy_proc is not None:
            self._wl_copy_proc.terminate()
            try:
                self._wl_copy_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._wl_copy_proc.kill()
            self._wl_copy_proc = None

        env = self._session_env()
        try:
            self._wl_copy_proc = subprocess.Popen(
                ["wl-copy", "--", text],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            return _INSTALL_HINTS["wl-copy"]
        time.sleep(0.1)  # Wait for fork to complete
        return f"Clipboard set ({len(text)} characters)"

    # ── Wait-for-UI tools ─────────────────────────────────────────────────

    def wait_for_element(
        self,
        query: str,
        app_name: str = "",
        timeout_ms: int = 5000,
        poll_interval_ms: int = 200,
        expected_states: list[str] | None = None,
        limit: int = 50,
    ) -> str:
        """Wait for a UI element to appear in the accessibility tree."""
        self._get_session()
        resp = self._run_atspi(
            "wait",
            query=query,
            app_name=app_name,
            timeout_ms=timeout_ms,
            poll_interval_ms=poll_interval_ms,
            states=expected_states,
            limit=limit,
        )
        if not resp["ok"]:
            return resp["error"]

        elements = resp["result"]

        # Build descriptive search summary
        criteria: list[str] = []
        if query:
            criteria.append(f"query='{query}'")
        if expected_states:
            criteria.append(f"states={expected_states}")
        search_desc = ", ".join(criteria) if criteria else "(all)"

        lines = [f"{len(elements)} matches for {search_desc}"]
        for el in elements:
            actions_str = f" {{{','.join(el['actions'])}}}" if el["actions"] else ""
            name = json.dumps(el["name"][:160], ensure_ascii=False)
            lines.append(
                f"{el['role']} {name} {el['x']},{el['y']},{el['width']}x{el['height']}{actions_str}"
            )
        return _untrusted_text("AT-SPI", "\n".join(lines))

    def invoke_ui_action(
        self,
        query: str,
        action: str = "click",
        app_name: str = "",
        match_index: int = 0,
        required_states: list[str] | None = None,
        verify_states: list[str] | None = None,
    ) -> str:
        """Invoke an AT-SPI action without compositor-global input."""
        self._get_session()
        resp = self._run_atspi(
            "invoke_action",
            retry=False,
            query=query,
            action=action,
            app_name=app_name,
            match_index=match_index,
            required_states=required_states,
            verify_states=verify_states,
        )
        return _untrusted_text("AT-SPI", resp["result"] if resp["ok"] else resp["error"])

    # ── Window management tools ───────────────────────────────────────────

    def launch_app(self, command: str, env: dict[str, str] | None = None) -> str:
        """Launch an application inside the running isolated session."""
        session = self._get_session()
        cmd = shlex.split(command)
        app_info = session.launch_app(cmd, extra_env=env)
        return f"App launched (PID={app_info.pid})\nApp log: {app_info.log_path}"

    def list_windows(self) -> str:
        """List accessible application windows in the isolated session."""
        self._get_session()
        resp = self._run_atspi("list_windows")
        return _untrusted_text("AT-SPI", resp["result"] if resp["ok"] else resp["error"])

    def focus_window(self, app_name: str, window_title: str = "") -> str:
        """Attempt to focus a window by application name."""
        self._get_session()
        resp = self._run_atspi(
            "focus_window", retry=False, app_name=app_name, window_title=window_title
        )
        return _untrusted_text("AT-SPI", resp["result"] if resp["ok"] else resp["error"])

    # ── D-Bus tools ───────────────────────────────────────────────────────

    def dbus_call(
        self,
        service: str,
        path: str,
        interface: str,
        method: str,
        args: list[str] | None = None,
    ) -> str:
        """Call a D-Bus method in the isolated session using dbus-send."""
        env = self._session_env()
        cmd = [
            "dbus-send",
            "--session",
            "--print-reply",
            f"--dest={service}",
            f"{path}",
            f"{interface}.{method}",
        ]
        if args:
            cmd.extend(args)

        try:
            result = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                timeout=10,
            )
        except FileNotFoundError:
            return _INSTALL_HINTS["dbus-send"]
        if result.returncode != 0:
            return _untrusted_text(
                "D-Bus error", f"D-Bus call failed: {result.stderr.decode(errors='replace')}"
            )
        return _untrusted_text("D-Bus reply", result.stdout.decode(errors="replace"))

    def read_app_log(self, pid: int, last_n_lines: int = 50) -> str:
        """Read stdout/stderr output of a launched app."""
        session = self._get_session()
        output = session.read_app_log(pid, last_n_lines=last_n_lines)
        return _untrusted_text("application log", output)

    def wayland_info(self, filter_protocol: str = "") -> str:
        """List Wayland protocols available in the isolated session."""
        env = self._session_env()
        try:
            result = subprocess.run(
                ["wayland-info"],
                env=env,
                capture_output=True,
                timeout=10,
            )
        except FileNotFoundError:
            return _INSTALL_HINTS["wayland-info"]
        if result.returncode != 0:
            return _untrusted_text(
                "wayland-info error",
                f"wayland-info failed: {result.stderr.decode(errors='replace')}",
            )

        output = result.stdout.decode(errors="replace")
        if filter_protocol:
            lines = [line for line in output.splitlines() if filter_protocol in line]
            if not lines:
                return f"No protocols matching '{filter_protocol}' found."
            return _untrusted_text("wayland-info", "\n".join(lines))
        return _untrusted_text("wayland-info", output)
