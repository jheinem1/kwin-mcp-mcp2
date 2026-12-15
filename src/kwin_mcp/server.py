"""MCP server for KDE Wayland GUI automation.

Thin wrapper that registers MCP tools with parameter descriptions,
delegating all logic to AutomationEngine in core.py.

Supports ``--default-live-session`` flag to switch the default session mode
from virtual (isolated) to live (real desktop).
"""

from __future__ import annotations

import base64
import json
import sys
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.types import ImageContent, TextContent
from pydantic import Field

from kwin_mcp.core import AutomationEngine
from kwin_mcp.text_edit import MAX_LABEL, MAX_TEXT

mcp = MCPServer("kwin-mcp")
_engine = AutomationEngine()

# Detect --default-live-session flag early (before MCP framework consumes args)
_live_session_mode = "--default-live-session" in sys.argv


# ── Session management ──────────────────────────────────────────────────


@mcp.tool(description="Start a private virtual KWin session; optionally launch an app.")
def session_start(
    app_command: Annotated[
        str,
        Field(
            description='Command to launch (e.g. "kcalc" or "/path/to/app --arg"). '
            "Leave empty to start session without an app."
        ),
    ] = "",
    screen_width: Annotated[int, Field(description="Virtual screen width in pixels.")] = 1920,
    screen_height: Annotated[int, Field(description="Virtual screen height in pixels.")] = 1080,
    enable_clipboard: Annotated[
        bool,
        Field(
            description="Enable clipboard tools (wl-copy/wl-paste). Disabled by default "
            "because wl-copy can hang in isolated sessions."
        ),
    ] = False,
    keep_screenshots: Annotated[
        bool,
        Field(
            description="Keep screenshot files after session_stop instead of deleting them. "
            "Useful for debugging. Files must be cleaned up manually when enabled."
        ),
    ] = False,
    isolate_home: Annotated[
        bool,
        Field(description="Use temporary HOME/XDG directories; this is not filesystem isolation."),
    ] = False,
    keep_home: Annotated[
        bool,
        Field(
            description="Keep the isolated home directory after session_stop "
            "instead of deleting it. Only effective when isolate_home=true. "
            "Files must be cleaned up manually when enabled."
        ),
    ] = False,
    env: Annotated[
        dict[str, str] | None,
        Field(description="Extra environment variables to pass to the launched app."),
    ] = None,
) -> str:
    """Start an isolated KWin Wayland session, optionally launching an app.

    This must be called before any other tool. If a session is already running,
    call session_stop first. Returns session status including the Wayland socket
    path, launched app PID (if any), and input backend availability.
    """
    return _engine.session_start(
        app_command=app_command,
        screen_width=screen_width,
        screen_height=screen_height,
        enable_clipboard=enable_clipboard,
        keep_screenshots=keep_screenshots,
        isolate_home=isolate_home,
        keep_home=keep_home,
        env=env,
    )


@mcp.tool(description="Attach to an existing KWin session. Input affects that live session.")
def session_connect(
    dbus_address: Annotated[
        str,
        Field(
            description="D-Bus session bus address. Leave empty to use the current desktop "
            "session ($DBUS_SESSION_BUS_ADDRESS)."
        ),
    ] = "",
    wayland_display: Annotated[
        str,
        Field(
            description="Wayland display socket name. Leave empty to use the current desktop "
            "($WAYLAND_DISPLAY)."
        ),
    ] = "",
    keep_screenshots: Annotated[
        bool,
        Field(description="Keep screenshot files after session_stop instead of deleting them."),
    ] = False,
) -> str:
    """Connect to an existing KWin session (e.g. the real desktop or a container).

    Only use when explicitly asked to interact with a real/existing desktop session.
    For normal GUI automation, use session_start instead (creates an isolated virtual session).
    This connects to a KWin compositor that is already running. Clipboard is always available.
    Input injection uses KWin's private EIS interface when available.
    """
    return _engine.session_connect(
        dbus_address=dbus_address,
        wayland_display=wayland_display,
        keep_screenshots=keep_screenshots,
    )


@mcp.tool(description="Stop or disconnect the current session and clean temporary resources.")
def session_stop() -> str:
    """Stop the current session and clean up.

    For virtual sessions: terminates KWin, all launched apps, and the D-Bus session.
    For live sessions: disconnects without killing KWin or pre-existing apps.
    Cleans up temporary files and clipboard processes. Safe to call when
    no session is running (returns "No session running.").
    """
    return _engine.session_stop()


# ── Screenshot / Accessibility ───────────────────────────────────────────


@mcp.tool(description="Capture the current session screen to PNG.")
def screenshot(
    include_cursor: Annotated[
        bool,
        Field(description="If true, render the mouse cursor in the screenshot."),
    ] = False,
) -> str:
    """Capture a screenshot of the isolated session.

    Requires an active session. Returns the file path to the saved PNG image
    and its size in KB.
    """
    return _engine.screenshot(include_cursor=include_cursor)


@mcp.tool(description="Return a bounded AT-SPI tree; filter by app or role.")
def accessibility_tree(
    app_name: Annotated[
        str,
        Field(description="Filter to a specific app name (empty string = all apps)."),
    ] = "",
    max_depth: Annotated[int, Field(description="Maximum tree depth.", ge=0, le=32)] = 8,
    role: Annotated[
        str,
        Field(
            description='Filter to elements with this role (e.g. "push button", "text", '
            '"check box"). Empty string = show all roles. Non-matching elements are hidden '
            "but their children are still traversed to find deeper matches."
        ),
    ] = "",
    max_nodes: Annotated[int, Field(description="Maximum elements to scan.", ge=1, le=1000)] = 200,
) -> str:
    """Get the accessibility tree of apps in the isolated session.

    Returns a formatted text tree with each widget's role, name, states,
    and bounding box coordinates. Use this to understand UI structure before
    interacting with elements.
    """
    return _engine.accessibility_tree(
        app_name=app_name, max_depth=max_depth, role=role, max_nodes=max_nodes
    )


@mcp.tool(description="Find AT-SPI elements by text or state.")
def find_ui_elements(
    query: Annotated[
        str,
        Field(
            description="Search text (case-insensitive, matches names/roles/descriptions). "
            "Can be empty string when filtering by states only."
        ),
    ],
    app_name: Annotated[
        str,
        Field(description="Filter to a specific app name (empty string = all apps)."),
    ] = "",
    states: Annotated[
        list[str] | None,
        Field(
            description='Filter by AT-SPI2 states (e.g. ["focused"], ["active", "visible"]). '
            "Only elements matching ALL specified states are returned. "
            "Common states: active, focused, visible, enabled, checked, selected, expanded."
        ),
    ] = None,
    limit: Annotated[int, Field(description="Maximum matches to return.", ge=1, le=200)] = 50,
) -> str:
    """Find UI elements matching a search query and/or required AT-SPI2 states.

    Returns a list of matching elements with their role, name, bounding box
    (x, y, width, height), and available actions. Use this to locate specific
    buttons, inputs, or labels before clicking or interacting.
    """
    return _engine.find_ui_elements(query=query, app_name=app_name, states=states, limit=limit)


@mcp.tool(
    description="Inspect, select, replace or set bounded text in an eligible private edit control."
)
def semantic_text(
    operation: Literal["inspect", "select", "replace", "set_value"],
    app_pid: Annotated[
        int | None, Field(strict=True, description="AT-SPI app PID for inspect.")
    ] = None,
    window_title: Annotated[str | None, Field(max_length=MAX_LABEL)] = None,
    element_name: Annotated[str | None, Field(max_length=MAX_LABEL)] = None,
    handle: Annotated[str | None, Field(max_length=32)] = None,
    start: Annotated[int | None, Field(strict=True, ge=0, le=MAX_TEXT)] = None,
    end: Annotated[int | None, Field(strict=True, ge=0, le=MAX_TEXT)] = None,
    expected: Annotated[str | None, Field(max_length=MAX_TEXT)] = None,
    replacement: Annotated[str | None, Field(max_length=MAX_TEXT)] = None,
    window_id: Annotated[
        str | None, Field(max_length=36, description="Exact KWin UUID for registered Qt calls.")
    ] = None,
    action_handle: Annotated[str | None, Field(max_length=100)] = None,
) -> str:
    """Inspect with an exact UUID and an inspect_text handle from window_accessibility.

    For existing GTK 3 support, inspect with explicit PID and AT-SPI window and entry names
    instead. Inspection returns untrusted text and a one-use receipt. Select or replace a
    nonempty half-open code-point range with its expected substring. Exact replace also
    requires the matching native selection. Set_value requires the full expected text.
    A replacement may be empty. GTK writes are limited to no growth.
    """
    return _engine.semantic_text(
        operation,
        app_pid=app_pid,
        window_title=window_title,
        element_name=element_name,
        handle=handle,
        start=start,
        end=end,
        expected=expected,
        replacement=replacement,
        window_id=window_id,
        action_handle=action_handle,
    )


# ── Mouse tools ──────────────────────────────────────────────────────────


@mcp.tool(description="Click session coordinates.")
def mouse_click(
    x: Annotated[
        int,
        Field(description="X coordinate in pixels (0 = left edge of virtual screen)."),
    ],
    y: Annotated[
        int,
        Field(description="Y coordinate in pixels (0 = top edge of virtual screen)."),
    ],
    button: Annotated[
        str, Field(description='Mouse button: "left", "right", or "middle".')
    ] = "left",
    double: Annotated[bool, Field(description="If true, double-click.")] = False,
    triple: Annotated[bool, Field(description="If true, triple-click (overrides double).")] = False,
    modifiers: Annotated[
        list[str] | None,
        Field(description='Modifier keys to hold during click (e.g. ["ctrl"], ["shift", "alt"]).'),
    ] = None,
    hold_ms: Annotated[
        int,
        Field(description="Duration to hold button pressed before release (ms, for long-press)."),
    ] = 0,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture frames after these delays (ms)."),
    ] = None,
) -> str:
    """Click at coordinates in the isolated session.

    Coordinates use the virtual screen pixel grid where (0, 0) is the top-left
    corner. Returns a description of the click performed. Optionally captures
    screenshot frames after the click for visual feedback.
    """
    return _engine.mouse_click(
        x=x,
        y=y,
        button=button,
        double=double,
        triple=triple,
        modifiers=modifiers,
        hold_ms=hold_ms,
        screenshot_after_ms=screenshot_after_ms,
    )


@mcp.tool(description="Move the session pointer.")
def mouse_move(
    x: Annotated[int, Field(description="X coordinate in pixels.")],
    y: Annotated[int, Field(description="Y coordinate in pixels.")],
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture frames after these delays (ms)."),
    ] = None,
) -> str:
    """Move the mouse cursor to coordinates without clicking.

    Use this to trigger hover effects, reveal tooltips, or position the
    cursor before a separate button-down action.
    """
    return _engine.mouse_move(x=x, y=y, screenshot_after_ms=screenshot_after_ms)


@mcp.tool(description="Send relative pointer motion for focused games and locked cursors.")
def mouse_move_relative(
    dx: Annotated[float, Field(description="Horizontal relative delta.", allow_inf_nan=False)],
    dy: Annotated[float, Field(description="Vertical relative delta.", allow_inf_nan=False)],
    duration_ms: Annotated[int, Field(ge=0, le=5000, description="Movement duration in ms.")] = 0,
    screenshot_after_ms: Annotated[
        list[int] | None, Field(description="Capture frames after these delays (ms).")
    ] = None,
) -> str:
    """Move by deltas, not screen coordinates. Input affects the focused session."""
    return _engine.mouse_move_relative(
        dx=dx, dy=dy, duration_ms=duration_ms, screenshot_after_ms=screenshot_after_ms
    )


@mcp.tool(description="Scroll at session coordinates.")
def mouse_scroll(
    x: Annotated[int, Field(description="X coordinate in pixels.")],
    y: Annotated[int, Field(description="Y coordinate in pixels.")],
    delta: Annotated[
        int,
        Field(
            description="Scroll amount (positive = down/right, negative = up/left). "
            "Typical values: 1-5 for discrete wheel ticks, 50-200 for smooth pixel scrolling."
        ),
    ],
    horizontal: Annotated[
        bool, Field(description="If true, scroll horizontally instead of vertically.")
    ] = False,
    discrete: Annotated[
        bool,
        Field(
            description="If true, use discrete scroll (wheel ticks) instead of smooth pixels. "
            "Most desktop apps expect discrete scrolling."
        ),
    ] = False,
    steps: Annotated[
        int,
        Field(
            description="Split total delta into this many increments for smooth animation. "
            "Only useful with discrete=false."
        ),
    ] = 1,
) -> str:
    """Scroll at coordinates in the isolated session.

    Moves the cursor to (x, y) and performs a scroll action. Returns a
    description of the scroll performed.
    """
    return _engine.mouse_scroll(
        x=x, y=y, delta=delta, horizontal=horizontal, discrete=discrete, steps=steps
    )


@mcp.tool(description="Drag between session coordinates.")
def mouse_drag(
    from_x: Annotated[int, Field(description="Starting X coordinate in pixels.")],
    from_y: Annotated[int, Field(description="Starting Y coordinate in pixels.")],
    to_x: Annotated[int, Field(description="Ending X coordinate in pixels.")],
    to_y: Annotated[int, Field(description="Ending Y coordinate in pixels.")],
    button: Annotated[
        str, Field(description='Mouse button: "left", "right", or "middle".')
    ] = "left",
    modifiers: Annotated[
        list[str] | None,
        Field(description='Modifier keys to hold during drag (e.g. ["alt"], ["ctrl"]).'),
    ] = None,
    waypoints: Annotated[
        list[list[int]] | None,
        Field(
            description="Intermediate points as [[x, y, dwell_ms], ...]. "
            "The cursor pauses at each waypoint for dwell_ms milliseconds."
        ),
    ] = None,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture frames after these delays (ms)."),
    ] = None,
) -> str:
    """Drag from one point to another in the isolated session.

    Presses the mouse button at (from_x, from_y), moves to (to_x, to_y)
    optionally through waypoints, then releases. Returns a description of
    the drag performed.
    """
    return _engine.mouse_drag(
        from_x=from_x,
        from_y=from_y,
        to_x=to_x,
        to_y=to_y,
        button=button,
        modifiers=modifiers,
        waypoints=waypoints,
        screenshot_after_ms=screenshot_after_ms,
    )


@mcp.tool(description="Press and hold a pointer button.")
def mouse_button_down(
    x: Annotated[
        int | None, Field(description="Optional X; omit both coordinates for games.")
    ] = None,
    y: Annotated[
        int | None, Field(description="Optional Y; omit both coordinates for games.")
    ] = None,
    button: Annotated[
        str, Field(description='Mouse button: "left", "right", or "middle".')
    ] = "left",
) -> str:
    """Press a mouse button, optionally without moving the pointer.

    Use with mouse_button_up to perform custom drag sequences or
    hold-and-interact patterns. The button stays pressed until
    mouse_button_up is called.
    """
    return _engine.mouse_button_down(x=x, y=y, button=button)


@mcp.tool(description="Release a held pointer button.")
def mouse_button_up(
    x: Annotated[
        int | None, Field(description="Optional X; omit both coordinates for games.")
    ] = None,
    y: Annotated[
        int | None, Field(description="Optional Y; omit both coordinates for games.")
    ] = None,
    button: Annotated[
        str, Field(description='Mouse button: "left", "right", or "middle".')
    ] = "left",
) -> str:
    """Release a mouse button, optionally without moving the pointer.

    Pair with mouse_button_down. The release happens at the specified
    coordinates, which may differ from where the button was pressed.
    """
    return _engine.mouse_button_up(x=x, y=y, button=button)


# ── Keyboard tools ───────────────────────────────────────────────────────


@mcp.tool(description="Type US-QWERTY text into the focused element.")
def keyboard_type(
    text: Annotated[
        str,
        Field(
            description="ASCII text to type. For non-ASCII (Korean, CJK, emoji), "
            "use keyboard_type_unicode instead."
        ),
    ],
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture frames after these delays (ms)."),
    ] = None,
) -> str:
    """Type ASCII text into the currently focused element.

    Simulates individual key presses for each character. Only supports ASCII
    characters. For non-ASCII text (Korean, CJK, emoji, accented characters),
    use keyboard_type_unicode instead.
    """
    return _engine.keyboard_type(text=text, screenshot_after_ms=screenshot_after_ms)


@mcp.tool(description="Type Unicode text into the focused element.")
def keyboard_type_unicode(
    text: Annotated[
        str,
        Field(description="Unicode text to type (supports any script: Korean, CJK, emoji, etc.)."),
    ],
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture frames after these delays (ms)."),
    ] = None,
) -> str:
    """Type arbitrary Unicode text including non-ASCII characters.

    Uses wtype if available, otherwise falls back to clipboard injection
    (wl-copy + Ctrl+V). Requires wtype or wl-clipboard to be installed.
    Use this instead of keyboard_type when the text contains non-ASCII
    characters (e.g. Korean, CJK, emoji, accented characters).
    """
    return _engine.keyboard_type_unicode(text=text, screenshot_after_ms=screenshot_after_ms)


@mcp.tool(description="Press and release a key or key combination.")
def keyboard_key(
    key: Annotated[
        str,
        Field(
            description='Key or combination to press (e.g. "Return", "ctrl+c", '
            '"alt+F4", "Tab", "shift+ctrl+z").'
        ),
    ],
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture frames after these delays (ms)."),
    ] = None,
) -> str:
    """Press and release a key or key combination.

    Supports single keys and modifier combinations joined with "+".
    Returns a confirmation of the key pressed.
    """
    return _engine.keyboard_key(key=key, screenshot_after_ms=screenshot_after_ms)


@mcp.tool(description="Press and hold a key or combination.")
def keyboard_key_down(
    key: Annotated[
        str,
        Field(description='Key to press and hold (e.g. "ctrl", "shift", "alt").'),
    ],
) -> str:
    """Press and hold a key without releasing.

    Use with keyboard_key_up to hold modifier keys across multiple actions
    (e.g. hold Ctrl while clicking multiple items). The key stays pressed
    until keyboard_key_up is called with the same key.
    """
    return _engine.keyboard_key_down(key=key)


@mcp.tool(description="Release a held key or combination.")
def keyboard_key_up(
    key: Annotated[
        str,
        Field(description='Key to release (e.g. "ctrl", "shift", "alt").'),
    ],
) -> str:
    """Release a previously held key.

    Pair with keyboard_key_down. Must be called to release keys that
    were pressed with keyboard_key_down.
    """
    return _engine.keyboard_key_up(key=key)


# ── Touch tools ──────────────────────────────────────────────────────────


@mcp.tool(description="Tap session coordinates with emulated touch.")
def touch_tap(
    x: Annotated[int, Field(description="X coordinate in pixels.")],
    y: Annotated[int, Field(description="Y coordinate in pixels.")],
    hold_ms: Annotated[
        int,
        Field(
            description="Duration to hold before lifting (ms). Use >500 for long-press gestures."
        ),
    ] = 0,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture frames after these delays (ms)."),
    ] = None,
) -> str:
    """Tap at coordinates using touch input.

    Simulates a single finger touch-and-release. Set hold_ms > 0 for
    long-press gestures. Returns a description of the tap performed.
    """
    return _engine.touch_tap(x=x, y=y, hold_ms=hold_ms, screenshot_after_ms=screenshot_after_ms)


@mcp.tool(description="Perform a single-finger touch swipe.")
def touch_swipe(
    from_x: Annotated[int, Field(description="Starting X coordinate in pixels.")],
    from_y: Annotated[int, Field(description="Starting Y coordinate in pixels.")],
    to_x: Annotated[int, Field(description="Ending X coordinate in pixels.")],
    to_y: Annotated[int, Field(description="Ending Y coordinate in pixels.")],
    duration_ms: Annotated[int, Field(description="Duration of the swipe in milliseconds.")] = 300,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture frames after these delays (ms)."),
    ] = None,
) -> str:
    """Swipe from one point to another using single-finger touch input.

    Returns a description of the swipe performed.
    """
    return _engine.touch_swipe(
        from_x=from_x,
        from_y=from_y,
        to_x=to_x,
        to_y=to_y,
        duration_ms=duration_ms,
        screenshot_after_ms=screenshot_after_ms,
    )


@mcp.tool(description="Perform a two-finger pinch gesture.")
def touch_pinch(
    center_x: Annotated[int, Field(description="Center X coordinate of the pinch gesture.")],
    center_y: Annotated[int, Field(description="Center Y coordinate of the pinch gesture.")],
    start_distance: Annotated[
        int, Field(description="Initial distance between two fingers in pixels.")
    ],
    end_distance: Annotated[
        int,
        Field(
            description="Final distance between two fingers in pixels. "
            "Smaller than start_distance = pinch in (zoom out), "
            "larger = pinch out (zoom in)."
        ),
    ],
    duration_ms: Annotated[
        int, Field(description="Duration of the gesture in milliseconds.")
    ] = 500,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture frames after these delays (ms)."),
    ] = None,
) -> str:
    """Perform a two-finger pinch gesture.

    Simulates two fingers moving symmetrically toward or away from the
    center point. Returns a description of the pinch performed.
    """
    return _engine.touch_pinch(
        center_x=center_x,
        center_y=center_y,
        start_distance=start_distance,
        end_distance=end_distance,
        duration_ms=duration_ms,
        screenshot_after_ms=screenshot_after_ms,
    )


@mcp.tool(description="Perform a parallel multi-finger swipe.")
def touch_multi_swipe(
    from_x: Annotated[
        int, Field(description="Starting X coordinate (center of finger group) in pixels.")
    ],
    from_y: Annotated[
        int, Field(description="Starting Y coordinate (center of finger group) in pixels.")
    ],
    to_x: Annotated[int, Field(description="Ending X coordinate in pixels.")],
    to_y: Annotated[int, Field(description="Ending Y coordinate in pixels.")],
    fingers: Annotated[int, Field(description="Number of fingers (2-5).")] = 3,
    duration_ms: Annotated[int, Field(description="Duration of the swipe in milliseconds.")] = 300,
    screenshot_after_ms: Annotated[
        list[int] | None,
        Field(description="Capture frames after these delays (ms)."),
    ] = None,
) -> str:
    """Perform a multi-finger swipe gesture.

    All fingers move in parallel from the start to end coordinates.
    Returns a description of the swipe performed.
    """
    return _engine.touch_multi_swipe(
        from_x=from_x,
        from_y=from_y,
        to_x=to_x,
        to_y=to_y,
        fingers=fingers,
        duration_ms=duration_ms,
        screenshot_after_ms=screenshot_after_ms,
    )


# ── Clipboard tools ──────────────────────────────────────────────────────


@mcp.tool(description="Read bounded text from the session clipboard.")
def clipboard_get() -> str:
    """Read the current clipboard content in the isolated session.

    Requires enable_clipboard=true in session_start and wl-clipboard
    installed. Returns the clipboard text or an error message if clipboard
    is not enabled or empty.
    """
    return _engine.clipboard_get()


@mcp.tool(description="Replace the session clipboard text.")
def clipboard_set(
    text: Annotated[str, Field(description="Text to copy to clipboard.")],
) -> str:
    """Set the clipboard content in the isolated session.

    Requires enable_clipboard=true in session_start and wl-clipboard
    installed. The content remains available until replaced by another
    clipboard_set call or the session ends.
    """
    return _engine.clipboard_set(text=text)


# ── Wait-for-UI tools ───────────────────────────────────────────────────


@mcp.tool(description="Wait for matching AT-SPI elements.")
def wait_for_element(
    query: Annotated[
        str,
        Field(
            description="Search text (case-insensitive, matches names/roles/descriptions). "
            "Can be empty string when waiting for state changes only."
        ),
    ],
    app_name: Annotated[
        str,
        Field(description="Filter to a specific app name (empty string = all apps)."),
    ] = "",
    timeout_ms: Annotated[
        int, Field(description="Maximum wait time in milliseconds.", ge=0, le=60_000)
    ] = 5000,
    poll_interval_ms: Annotated[
        int, Field(description="Polling interval in milliseconds.", ge=10, le=5000)
    ] = 200,
    expected_states: Annotated[
        list[str] | None,
        Field(
            description='Wait until elements also have these AT-SPI2 states (e.g. ["active"]). '
            "Useful for waiting until a window becomes active or a checkbox becomes checked. "
            "Common states: active, focused, visible, enabled, checked, selected, expanded."
        ),
    ] = None,
    limit: Annotated[int, Field(description="Maximum matches to return.", ge=1, le=200)] = 50,
) -> str:
    """Wait for a UI element matching query and/or states to appear.

    Polls repeatedly until a matching element is found or the timeout expires.
    Returns matching elements in the same format as find_ui_elements, or a
    timeout error message.
    """
    return _engine.wait_for_element(
        query=query,
        app_name=app_name,
        timeout_ms=timeout_ms,
        poll_interval_ms=poll_interval_ms,
        expected_states=expected_states,
        limit=limit,
    )


@mcp.tool(description="Invoke a semantic AT-SPI action without global pointer input.")
def invoke_ui_action(
    query: Annotated[str, Field(description="Element name, role, or description text.")],
    action: Annotated[str, Field(description='AT-SPI action name, usually "click".')] = "click",
    app_name: Annotated[str, Field(description="Optional application-name filter.")] = "",
    match_index: Annotated[int, Field(description="Zero-based match to invoke.")] = 0,
    required_states: Annotated[
        list[str] | None,
        Field(description="States required before dispatch; unmet states prevent the action."),
    ] = None,
    verify_states: Annotated[
        list[str] | None,
        Field(
            description="States to observe on the same element after dispatch; no automatic retry."
        ),
    ] = None,
) -> str:
    """Invoke a widget's native accessibility action, optionally verifying states."""
    return _engine.invoke_ui_action(
        query=query,
        action=action,
        app_name=app_name,
        match_index=match_index,
        required_states=required_states,
        verify_states=verify_states,
    )


# ── Window management tools ──────────────────────────────────────────────


@mcp.tool(description="Launch an application in the current session.")
def launch_app(
    command: Annotated[
        str,
        Field(description='Command to launch (e.g. "kcalc" or "/path/to/app --arg").'),
    ],
    env: Annotated[
        dict[str, str] | None,
        Field(description="Extra environment variables to pass to the app."),
    ] = None,
) -> str:
    """Launch an application inside the running isolated session.

    Requires an active session. Returns the app PID (for use with read_app_log)
    and the log file path.
    """
    return _engine.launch_app(command=command, env=env)


@mcp.tool(description="List AT-SPI-visible application windows.")
def list_windows() -> str:
    """List accessible application windows in the isolated session.

    Uses AT-SPI2 to enumerate top-level applications and their window count.
    Applications that do not support accessibility (AT-SPI2) may not appear.
    Returns a formatted list of app names with window counts.
    """
    return _engine.list_windows()


@mcp.tool(description="Focus an unambiguous AT-SPI window and check its focused state.")
def focus_window(
    app_name: Annotated[
        str,
        Field(description="Application name to focus (case-insensitive substring match)."),
    ],
    window_title: Annotated[str, Field(description="Optional exact AT-SPI window title.")] = "",
) -> str:
    """Focus a unique window; ambiguous matches fail without dispatching input."""
    return _engine.focus_window(app_name=app_name, window_title=window_title)


@mcp.tool(description="List exact KWin window IDs and logical output geometry.")
def kwin_windows() -> str:
    """Inspect compositor windows; application labels are untrusted data."""
    return _engine.kwin_windows()


@mcp.tool(description="Activate an exact KWin window ID and report observed activation.")
def activate_window(window_id: str) -> str:
    """No title guessing or automatic mutation retry."""
    return _engine.activate_window(window_id)


@mcp.tool(description="Read a bounded AT-SPI subtree for one exact KWin window UUID.")
def window_accessibility(
    window_id: str,
    max_depth: int = 6,
    max_nodes: int = 100,
    include_labels: bool = False,
    include_action_handles: bool = False,
    include_text_handles: bool = False,
) -> str:
    """Read without focus or input. Text-handle mode returns only registered edit branches."""
    return _engine.window_accessibility(
        window_id,
        max_depth,
        max_nodes,
        include_labels,
        include_action_handles,
        include_text_handles,
    )


@mcp.tool(description="Dispatch one verified semantic action in an exact private Qt window.")
def window_semantic_action(
    window_id: str,
    action_handle: str,
    action: str,
    text: str | None = None,
    verify_handle: str | None = None,
    verify_state: str | None = None,
    verify_present: bool | None = None,
) -> str:
    """Use window_accessibility handles. Private attachment supports verified button presses."""
    return _engine.window_semantic_action(
        window_id, action_handle, action, text, verify_handle, verify_state, verify_present
    )


@mcp.tool(description="Show local items or folders through the default desktop file manager.")
def file_manager_show(paths: list[str], action: str = "show_items") -> str:
    """Dispatch FileManager1 navigation; acceptance does not verify visible selection."""
    return _engine.file_manager_show(paths, action)


@mcp.tool(description="Run a bounded sequence of verified semantic steps in one exact window.")
def window_run_steps(window_id: str, steps: list[dict[str, object]]) -> str:
    """Accept only typed actions and assertions; stop on ambiguity without retrying."""
    return _engine.window_run_steps(window_id, steps)


@mcp.tool(description="Observe one exact window as pixels when accessibility is insufficient.")
def screenshot_window(window_id: str) -> list[TextContent | ImageContent]:
    """Read only, no focus change, pointer, coordinate mapping, or broader capture."""
    metadata, png = _engine.screenshot_window(window_id)
    content: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps(metadata))
    ]
    if png is not None:
        content.append(
            ImageContent(
                type="image", data=base64.b64encode(png).decode("ascii"), mime_type="image/png"
            )
        )
    return content


@mcp.tool(description="Capture one named output with layout-checked coordinate metadata.")
def screenshot_output(output_name: str, include_cursor: bool = False) -> str:
    """Uses authorized ScreenShot2 capture; never falls back to a different output scope."""
    return _engine.screenshot_output(output_name, include_cursor)


@mcp.tool(description="Map a recent named-output screenshot pixel to global logical coordinates.")
def map_screenshot_point(capture_id: str, x: float, y: float) -> str:
    """Checks output geometry again and returns a point without clicking it."""
    return _engine.map_screenshot_point(capture_id, x, y)


# ── D-Bus tools ──────────────────────────────────────────────────────────


@mcp.tool(description="Call session D-Bus. On live sessions this can affect the desktop.")
def dbus_call(
    service: Annotated[str, Field(description='D-Bus service name (e.g. "org.kde.KWin").')],
    path: Annotated[str, Field(description='Object path (e.g. "/org/kde/KWin").')],
    interface: Annotated[str, Field(description='Interface name (e.g. "org.kde.KWin.Scripting").')],
    method: Annotated[str, Field(description="Method name to call.")],
    args: Annotated[
        list[str] | None,
        Field(
            description="Method arguments in dbus-send format "
            '(e.g. ["string:hello", "int32:42", "boolean:true"]).'
        ),
    ] = None,
) -> str:
    """Call a D-Bus method in the isolated session using dbus-send.

    Executes a D-Bus method call and returns the reply. Arguments must use
    dbus-send type notation (e.g. "string:value", "int32:42", "boolean:true").
    """
    return _engine.dbus_call(
        service=service, path=path, interface=interface, method=method, args=args
    )


@mcp.tool(description="Read bounded output from an application launched by this server.")
def read_app_log(
    pid: Annotated[
        int,
        Field(description="PID of the app (returned by launch_app or session_start)."),
    ],
    last_n_lines: Annotated[
        int,
        Field(description="Number of trailing lines to return (0 = all output)."),
    ] = 50,
) -> str:
    """Read stdout/stderr output of a launched app.

    Returns the combined stdout and stderr text captured since the app was
    launched. Use the PID from launch_app or session_start to identify the app.
    """
    return _engine.read_app_log(pid=pid, last_n_lines=last_n_lines)


@mcp.tool(description="List bounded Wayland protocol information.")
def wayland_info(
    filter_protocol: Annotated[
        str,
        Field(
            description="Substring to filter protocol names "
            '(e.g. "plasma_window_management"). Empty = show all.'
        ),
    ] = "",
) -> str:
    """List Wayland protocols available in the isolated session.

    Runs wayland-info to enumerate all exposed Wayland globals. Useful for
    verifying that restricted protocols are accessible. Returns the full
    output or only lines matching the filter.
    """
    return _engine.wayland_info(filter_protocol=filter_protocol)


def _apply_live_session_mode() -> None:
    """Swap tool descriptions when --default-live-session is active."""
    if not _live_session_mode:
        return

    # Update session_start to indicate it's NOT the default
    tools = mcp._tool_manager._tools
    if "session_start" in tools:
        tools[
            "session_start"
        ].description = "Start a private virtual KWin session; live mode is currently the default."
    if "session_connect" in tools:
        tools[
            "session_connect"
        ].description = (
            "Attach to the default existing KWin session. Input affects that live session."
        )


def main() -> None:
    """Run the MCP server.

    Supports ``--default-live-session`` flag to make session_connect the default
    session tool instead of session_start.
    """
    if "--agent" in sys.argv[1:]:
        if sys.argv[1:] != ["--agent"]:
            raise SystemExit("Use kwin-mcp --agent without other options")
        from kwin_mcp.agent_server import run

        sys.argv.pop()
        run()
        return
    # Remove our custom flag before MCP framework parses args
    if "--default-live-session" in sys.argv:
        sys.argv.remove("--default-live-session")
    _apply_live_session_mode()
    mcp.run()


if __name__ == "__main__":
    main()
