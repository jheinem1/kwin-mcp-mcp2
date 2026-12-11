# Exact staged semantic actions

Exact native actions require the **opt-in Qt staging runtime** for KWin/Wayland.
Start the MCP server inside the private harness environment and use
`session_connect` with its inherited D-Bus address and `axlink-0` socket.
This attachment supports verified button presses on registered Qt Widgets.
Use [semantic text](SEMANTIC_TEXT.md) for registered Qt selection and nonempty
content updates.
Regular desktop connections and unregistered providers are unsupported for
exact actions. GTK, Chromium/Electron, Gecko, and X11 clients have no supported
write identity on this route. Qt Quick action coverage is unverified.

KWin must own the accessibility broker. A write requires the same compositor
UUID, registration generation, AT-SPI provider and descendant lineage
observed in the snapshot. The dispatch calls the native action on that
descendant directly, without changing focus or using the seat, coordinates,
keyboard, pointer, clipboard or generic `invoke_ui_action`. Call
`invoke_ui_action` explicitly for legacy application/query/index actions. The
PID, title and GTK 3 client-size matches in ordinary `window_accessibility`
are read-only observations and never issue write handles.

1. Request `window_accessibility(window_id, include_action_handles=true)`.
   Eligible nodes include an opaque `action_handle` and `semantic_actions`.
   A verification-only node may have a handle with an empty actions list.
   Use a lower `max_nodes` if the actionable output exceeds the reply budget.
2. Call `window_semantic_action(window_id, action_handle, action, ...)`:
   - `press`: supply a `verify_handle` from the same snapshot,
     `verify_state` (`checked`, `expanded`, `selected`, or `enabled`), and
     `verify_present` (boolean). The condition must be different before
     dispatch and match afterward. This verifies the observed condition,
     not causation or an application's other side effects.
   - `set_text` remains available in the original virtual staging workflow.
     Supply `text` for an initially empty editable, single-line
     and non-password field. The worker checks the resulting exact text
     without returning either value. Only disposable, non-secret text is
     appropriate; the caller still supplies text to the tool. When Qt
     does not publish the AT-SPI single-line state, the application must
     explicitly opt that widget in with the accessible identifier
     `jamesos.ax.single-line.v1`. Unmarked Qt fields are refused.
3. After an accepted invocation, even if its result is uncertain, take a
   fresh snapshot. Do not retry an `unverified` result blindly. A worker
   failure can leave `dispatched: null`; `refused` means no dispatch.
   A consumed snapshot cannot supply another action. Unused handles
   expire after 30 seconds, session changes, or eviction from the four
   most recent actionable snapshots. The worker checks expiration again
   immediately before dispatch.

Nodes also carry `action_key` in actionable snapshots. This is a non-actionable
correlation key, stable within one engine/session while the registration,
provider, role, and ancestor paths and indices match. It must not be
used if absent or after an identity change. Provider paths and app-reported
metadata are not a security boundary against malicious same-user code.
Compositor identity, lock, and accessibility cannot be read or changed
atomically across independent buses; the implementation rechecks immediately
around dispatch and does not claim a verified effect after an observed change.

The opt-in integration modes `semantic` and `semantic-lock` in the
[Qt staging instructions](../integrations/qt-axlink/README.md) use disposable
same-process, same-title and same-size Qt windows. They do not access personal
apps or modify the physical desktop. The `exact-mcp` mode uses the regular MCP
stdio entry point and checks the inactive target’s effect, sibling state,
active UUID and pointer coordinates. It also checks stale handles across a
real remap, replay, cross-window and mixed handles, unregistered twins,
heuristic GTK observations and private compositor locking.
