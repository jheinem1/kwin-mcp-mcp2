# Semantic text selection, replacement, and setting a value

`semantic_text` reads and edits bounded plain text through AT-SPI. Each edit
uses a fresh receipt for one eligible control and verifies the result on that
control. The tool uses the provider's text interfaces and leaves the compositor
pointer and active window alone.

## Registered Qt controls in the private stage

Start the MCP server inside the [opt-in private Qt stage](../integrations/qt-axlink/README.md)
and attach with `session_connect`. Use a KWin UUID from `kwin_windows`. Discover
eligible controls with `window_accessibility(window_id, include_text_handles=true)`.
This mode returns the matching branches with redacted edit controls and
`inspect_text` snapshot handles. Use `max_depth=12, max_nodes=200` for Kate.
Labels and legacy action handles are separate snapshot modes.

| Operation | Arguments beyond the operation and exact window UUID | Verification |
| --- | --- | --- |
| `inspect` | `action_handle` with `inspect_text` from the current snapshot | Bounded `untrusted_text`, a one-use text `handle`, and the observed selection. |
| `select` | Text `handle`, `start`, `end`, `expected` | Native selection equals the requested range and the original value is intact. |
| `replace` | Text `handle`, `start`, `end`, `expected`, `replacement` | The native selection and its text match before the edit. The complete resulting value, including prefix and suffix, matches afterward. An empty replacement deletes the selected range. |
| `set_value` | Text `handle`, full `expected` value and `replacement` | The complete preceding and resulting values match. This call requires no selected range. |

For `A🧪|old|Z`, first select code points `[3, 6)` with `expected: "old"`.
Take a new snapshot and inspect again before replacing that selection.

```json
{
  "operation": "replace",
  "window_id": "11111111-2222-4333-8444-555555555555",
  "handle": "<text handle from the new inspection>",
  "start": 3,
  "end": 6,
  "expected": "old",
  "replacement": "é🧪"
}
```

Offsets are zero-based Unicode code points with an exclusive end. They may
split a grapheme and never split a UTF-16 surrogate pair. The Qt 6.11.2 profile
converts offsets and checks the native range against the expected substring.
The API preserves the supplied Unicode sequence, including combining marks.
Values are capped at 1,024 code points. The Kate profile also allows LF and
tab in bounded documents. Other control characters, surrogates, and Unicode
line separators are refused.

The private stage supports Qt single-line controls explicitly marked
`jamesos.ax.single-line.v1` by their owning app. The opt-in contract expects
plain, unmasked text and sufficient capacity for bounded writes. It also
supports stock `/usr/bin/kate` with `KWIN_MCP_ENABLE_KATE_TEXT=1` in the MCP
process. The registered process and Qt accessibility ID must identify its
`KateViewInternal` text control. This option applies inside the private stage
with the Qt 6.11.2 provider. It leaves the application binary and UI unchanged.

The selection readback has a `selection_status` of `verified`, `none`, or
`unverified`. A provider can retain an unusable selection after rewriting
text. In that case, inspection returns the verified value and an unverified
selection. Request a new verified selection before replacing. Caret position
and selection after a text write are governed by the native control.

## GTK 3 provider-scoped entries

Use `session_start` with a private compositor. For `inspect`, provide the
explicit `app_pid`, exact AT-SPI `window_title`, and exact `element_name`
instead of a UUID and snapshot handle. This route requires a unique match at
each level and checks the AT-SPI bus owner. It binds only to the provider
object. A KWin UUID request needs an independent compositor registration.

Eligible GTK 3 entries are visible, enabled, editable, and single-line.
`replace` uses the verified range regardless of the current selection.
`replace` and `set_value` can keep or reduce the length because the GTK 3
accessibility interface does not expose the entry's capacity. GTK 3 uses
Unicode code-point offsets. The two provider routes preserve their own target
scopes and require fresh receipts after any edit.

## Dispatch and verification

The receipt is bound to the session, provider identity, element lineage, and
complete text digest. A registered Qt receipt also binds the compositor UUID
and registration generation. An edit attempt consumes the receipt. Receipts
expire after 30 seconds or eviction from the four newest observations. Locked
or unverifiable sessions, protected or password controls, stale identity,
invalid offsets, and ambiguous provider matches fail closed.

Both writers call `SetTextContents` once. They build the final value from a
freshly verified prefix, replacement, and suffix. Qt 6.11.2's `InsertText`
resizes its `QString` by UTF-16 units even though AT-SPI specifies a UTF-8 byte
length. The whole-value call writes no length parameter and avoids a
two-call delete/insert failure mode. This is a native write with full text
verification. The provider interfaces offer no atomic compare-and-set across
the compositor, accessibility bus, and application. Native undo history,
caret placement, rich formatting, marks, and other editor metadata require
their own verification. [Qt 6.11.2 adaptor](https://github.com/qt/qtbase/blob/v6.11.2/src/gui/accessible/linux/atspiadaptor.cpp#L2645-L2682)
[AT-SPI insertion contract](https://gnome.pages.gitlab.gnome.org/at-spi2-core/libatspi/method.EditableText.insert_text.html).

`refused` with `dispatched: false` means the native call was never made.
`verified` means the native call was accepted and its effect was observed
on the same eligible object. `unverified` means the caller should inspect
before making another edit. `dispatched: null` indicates that acceptance
could not be established.

See [Boat qualification and parity](MACOS_COMPUTER_USE_PARITY.md) for
test evidence and platform limits.
