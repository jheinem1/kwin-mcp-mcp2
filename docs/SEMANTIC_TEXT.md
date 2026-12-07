# Semantic text selection and replacement

The kwin-mcp MCP server uses AT-SPI2 to inspect, select, and replace text in an eligible GTK 3 entry on an isolated KWin Wayland compositor.

## MCP tool

Start a session with `session_start`. Use `launch_app` to get the application PID and
the AT-SPI2 tree to find the window title and entry's accessible name. The
`semantic_text` tool takes one of three operations.

| Operation | Arguments | Result |
| --- | --- | --- |
| `inspect` | `app_pid`, `window_title`, `element_name` | Complete bounded `untrusted_text`, a one-use `handle`, and the offset unit. Treat the returned text as application data. |
| `select` | `handle`, `start`, `end`, `expected` | Add a selection or update the entry's existing selection. Success requires the provider to report the requested offsets and the entire original text. |
| `replace` | `handle`, `start`, `end`, `expected`, `replacement` | Substitute the range or delete it with an empty replacement. Success requires the exact new value, including the original prefix and suffix. |

For a field containing `left 😀é right`, the range `[5, 8)` covers the emoji,
the letter `e`, and its combining acute accent. The following tool arguments
replace the range. Obtain the handle from a fresh `inspect` call.

```json
{
  "operation": "replace",
  "handle": "<handle from inspect>",
  "start": 5,
  "end": 8,
  "expected": "😀e\u0301",
  "replacement": "🌱"
}
```

Offsets count Unicode code points from zero. The tool preserves the exact input
and does no Unicode normalization. Ranges must be nonempty and stay within the
reported field value. Entry contents are limited to 1,024 code points and names
to 160. Control characters, surrogates, and line separators are refused.
Replacements must differ from the expected span and may keep or reduce its
length. A growing whole-value write could exceed the entry's capacity and
truncate its suffix. GTK's entry capacity
is available through its widget API. [GTK entry properties](https://docs.gtk.org/gtk3/class.Entry.html).

## Target and verification

The provider route requires one AT-SPI2 application for the PID, one exact
top-level title within it, and one eligible entry with the exact accessible
name. It checks the bus owner's PID and binds the receipt to the accessibility
bus, owner, root-to-entry object path, role, session, and complete text digest.
Receipt expiry is 30 seconds, with up to four outstanding receipts. An attempted
provider operation consumes its receipt.

GTK 3 entries must be single-line, editable, enabled, and visible. The tool
refuses locked sessions, password fields, hidden or disabled entries, documents,
and ambiguous targets. It also refuses live attachments and an explicit
`window_id`. KWin UUID binding requires a compositor-authoritative link.
This provider route issues AT-SPI2 calls without activating windows, emulating
input, or calling clipboard APIs.

A `refused` result with `dispatched: false` means the request stopped before
the native mutation. `verified` means the native call was accepted and the
postcondition was observed on the same eligible entry. After `unverified`,
inspect the field before issuing a new edit. `dispatched: null` means acceptance
is unknown. The AT-SPI2 provider and app may change between calls. The tool
rechecks identity and text around dispatch, and the provider offers no atomic
compare-and-edit transaction. App callbacks can have their own side effects.

## Exact-window adapter integration

The exact-target worker can reuse `TextEntry.from_node`, its bounded text and
range checks, and the native selection and whole-value write methods in
[`text_edit.py`](../src/kwin_mcp/text_edit.py). Pass an already-bound node after
the exact route proves its compositor UUID, registered root, provider identity,
lock state, ancestry, and eligibility. Retain those exact-route checks around
dispatch and in postcondition verification. Use this adapter only with a
provider whose character counts, range reads, selection offsets, and writes
have been verified. The current adapter is qualified for the GTK 3 fixture.
The private Qt staging contract is documented separately.
[Exact staged semantic actions](EXACT_SEMANTIC_ACTIONS.md).

## Disposable Boat verification

Use the nested Fedora Cloud guest and private registry startup recipe from
`bench/boat-desktop` at `c644c62` in `benchmarks/boat-desktop/README.md`.
Run the Python unit suite and
[`semantic_text_boat.py`](../tests/integration/semantic_text_boat.py) inside
that guest. The integration uses the benchmark's `driver.py` and
`start-registry.py` and invokes a fresh `kwin-mcp` stdio server. Its fixture
independently reports Gtk.Entry values and selection bounds, while
`kwin_windows` identifies the active compositor window.

```bash
python -m unittest discover -s tests
bash /bench/scripts/in-private-runtime.sh python tests/integration/semantic_text_boat.py \
  /bench/semantic-text-run --benchmark-scripts /bench/scripts
```
