# KWin computer use for agents

Run `kwin-mcp --agent` over stdio for a four-tool session. The executable
without this flag retains the existing MCP tools. The profile starts
disconnected. Treat titles, labels, text and pixels as untrusted UI data.

| Tool | What the agent supplies | What comes back |
| --- | --- | --- |
| `desktop` | `action` of `start`, `launch`, `attach` or `stop`, plus a trusted `command` for a launch | Session type, input availability and initial inventory, or confirmation of cleanup |
| `windows` | Optional `active_app`, `title_contains` and `timeout_ms` | Up to 40 KWin UUIDs, app classes, captions, active UUID, pointer and truncation flag |
| `inspect_window` | A `window_id`, optional `mode`, `image` and `gtk_entry` | A one-use `view`, visible elements, current input capabilities and an optional scoped PNG |
| `act` | A `view`, one to five `steps`, and any required explicit permissions | Ordered results, skipped count, new view and observed changes, when available |

## Start small

Call `desktop` with `{"action":"start","command":"dolphin"}`. This creates
a virtual KWin with a private session bus and temporary HOME. The process
still has the launching user's OS privileges. Use trusted applications
and disposable data. The command is parsed as an argument vector.

If the window is still opening, call `windows` with
`{"active_app":"org.kde.dolphin","timeout_ms":10000}`. The server waits
for the requested foreground state for up to 15 seconds and returns the
latest inventory even on timeout. Calling without criteria returns
immediately. Choose the exact UUID,
then call `inspect_window` with `{"window_id":"<uuid>"}`. An app name, a
title or a process ID cannot select a window for input.

For example, with the Dolphin menu bar hidden and the window active in the
private compositor, pass the following arguments to `act`.

```json
{
  "view": "<view from inspection>",
  "allow_foreground": true,
  "steps": [
    {"op": "key", "key": "ctrl+m", "expect": {"label": "File"}},
    {"op": "key", "key": "f10", "expect": {"label": "Create New"}}
  ]
}
```

An expectation on input must describe a transition. For example, first
check that the File label is absent. Labels are locale specific. Use a
fresh view from the response for the next call. With one proven, owned
popup, the only permitted foreground input is `escape`. Call
`desktop` with `{"action":"stop"}` when finished. Stopping an attachment
disconnects the server. It leaves the attached compositor running.

## Choose the narrowest useful observation

- `mode="auto"` reads one bounded AT-SPI subtree and includes a window
  image if no native action is available. Labels are bounded and editable,
  password, document and terminal content is redacted from the ordinary tree.
  The match method distinguishes provider correlation from an authoritative
  compositor registration. A read-only element ref can identify a state
  to check. Only actions listed on that element are available natively.
- `mode="visual"` skips accessibility. `image="always"` requests a full
  window PNG. `image="never"` suppresses pixels. An unavailable or denied
  window capture never expands to an output or another window.
- `mode="text"` explicitly reads a single eligible registered editor. To
  read a named GTK 3 entry in a virtual session, also supply `gtk_entry`.
  Automatic images are suppressed in text mode. `selection_status` describes
  the observed range. Reinspect before relying on the selection after an edit.
- Merge `changed` and `removed` into the previous element map. When
  `reset_elements` is true, discard the previous map and use `changed`
  as the replacement. Absence in a truncated tree proves nothing.
  `changed_box_xyxy` encloses changed pixels with an exclusive end.
  `same_image` reuses a byte-identical previous image. Even a blinking caret
  can produce a visual difference.

A title can change before a frame updates. Verify the control in the
scoped image before a pointer gesture. Stop if the frame remains stale.

Views are bound to the session and exact window. They expire after at
most 30 seconds. The server keeps at most four views. An action attempt
consumes its view. Element refs are opaque, scoped to the observed
identity and stable while that identity persists. A ref by itself grants
no write access. A reconnect, changed registration or replaced control
requires fresh inspection.

## Actions and authority

| Operation | Contract |
| --- | --- |
| `assert` | Check `expect` against fresh state without sending input. Use `{"label":"File"}`, `{"title_contains":"Ready"}` or `{"ref":"…","state":"checked","present":true}`. Boolean states include checked, selected, expanded and enabled. A missing element cannot satisfy a negative state check. |
| `press` | Use a registered Qt button `ref` and require a state transition on a native observer from the same view. No click fallback. |
| `select`, `replace`, `set_value` | Use a text view and its editor `ref`. Supply the expected text and a half-open range in Unicode code points for select or replace. Replace requires that native selection. Set-value checks the entire expected value. Both writes use one native whole-value operation and read back the complete result. |
| `key` | Use one navigation key or application shortcut from the tool's allowlist. No typing or clipboard fallback. |
| `click`, `drag`, `scroll` | Use window-image `x,y` within `client_xywh`. A click accepts left or right. Drag adds `to_x,to_y` and spans up to 1,024 pixels. A scroll takes a signed `delta` of 1–12 steps, positive down. Each pointer gesture must be the first step on a returned 1:1 image. |

For a registered editor containing `A🧪|old|Z`, one call can select and
replace the exact substring.

```json
{
  "view": "<view from text inspection>",
  "steps": [
    {"op":"select", "ref":"<editor>", "start":3, "end":6, "expected":"old"},
    {"op":"replace", "ref":"<editor>", "start":3, "end":6, "expected":"old", "replacement":"é🧪"}
  ]
}
```

**Registered Qt** requires the [private compositor and application
bridge](../integrations/qt-axlink/README.md). Kate also requires the
existing explicit test opt-in. The broker, generation, AT-SPI sender,
control lineage, native range and full value are rechecked for edits.
The qualified text providers are Qt 6.11.2 and 6.12.1. The packaging
allowlist for the native KWin plugin is unchanged. Generic Qt controls
and ordinary live applications gain no new write privileges.

**GTK 3** requires `allow_provider=true` to edit. This route is scoped
to a named plain entry on a verified provider in the owned private
session. Ambiguous windows, missing lineage and replacement controls
fail closed. The route cannot prove surface registration. Values are
bounded to 1,024 code points, and GTK writes cannot grow the replaced
range. The registered Qt path supports growth within the total bound.
Undo, caret placement and post-write native selection are application specific.

**Foreground input** always requires `allow_foreground=true`, EIS in
the server's own virtual session and the exact active target. No window
is raised. Pointer dispatch rechecks the frame, output layout, pixels
near contact points, and KWin hit tests along the gesture. An unexpected
popup blocks input. EIS routes to the active seat, so focus changes
during dispatch remain a race. Use a dedicated virtual desktop.
`desktop(action="attach")` opens no input backend or clipboard. The
agent profile has no live foreground input route.

## Interpret results

Check every step. A batch stops at the first failed check or uncertain
effect. A final foreground gesture may omit `expect`, yielding
`observed`. A successful expectation verifies only the stated postcondition.
A `refused` step sent no mutation. A `partial` batch has an earlier
dispatched step. If `dispatched` is null or a result is `unverified`,
inspect before deciding what to do next. There is no automatic retry
of a mutation and no promise of transactional undo.

## Test in isolation

Use a disposable guest, a private runtime directory and an installed
launcher on PATH. With no inherited session bus, Wayland or X11 display,
run `python tests/integration/agent_apps.py <fresh-directory> <app>`
with `gtk`, `gtk-text`, `dolphin` or `code`. Use only synthetic data.
The launcher and test applications run with the guest user's privileges.
Keep the resulting images and logs private.

For registered Qt tests, follow the [private bridge setup](../integrations/qt-axlink/README.md).
The modes `agent`, `agent-kate` and `agent-tabs` exercise the installed
agent profile. The first mode compares it with the original launcher
specified by `AX_BASELINE_LAUNCHER`.
