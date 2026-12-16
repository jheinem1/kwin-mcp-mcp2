# Staged Linux qualification for macOS Computer Use workflows

## Same-window text and actions

The integrated candidate covers semantic text editing in stock Kate and
cooperating Qt line editors, and verified button presses on registered Qt
Widgets. KWin authorizes the target through a surface registration and
hands out a UUID. The MCP server binds each one-use receipt to that UUID,
the registration generation, and the provider object and lineage. GTK 3
text editing has its own explicit AT-SPI provider route.

| Workflow | Boat result | Scope |
| --- | --- | --- |
| Select existing text and replace it in an inactive Kate window | **Pass.** Each run verified `A🧪\|old\|Z` → `A🧪\|é🧪\|Z` → `A🧪\|é🧪-much-longer\|Z`, including the decomposed accent. | The two open Kate windows shared a process, caption and full frame geometry. Both edit rounds checked exact native text and selection before dispatch. The sibling text, active UUID and pointer were unchanged. |
| Whole-value set, multiline replacement, and save in Kate | **Pass.** Readback matched both lines. The later range edit preserved the second line. The saved target and sibling files matched expected UTF-8 bytes. | The background write and range edit used stdio MCP. The harness explicitly activated the target for Kate's ordinary Save and Undo as independent verification. |
| Native Undo and selection in Kate | **Pass** for one Undo of the longer replacement. **Unverified** for post-write selection and caret placement. | Each run restored the preceding value with one native Undo. Kate reported an unusable selection after the full-value edit. A fresh select operation recovered an exact range. |
| Fresh stale receipt after real close/reopen | **Refused.** Both the closed UUID and the new UUID stopped before dispatch. | The same process reopened the same document at the same caption, position and size. The harness measured the old receipt within its 30-second lifetime and read the reopened value and sibling back. |
| Fresh stale receipt after switching Kate tabs in one window | **Refused before dispatch** on signed KWin `6.8.3-2.fc45`. A fresh B receipt succeeded. | With identical text and selected offsets in A and B, the switch preserved the UUID and compositor registration. Native Copy and saved UTF-8 bytes confirmed both documents stayed intact after refusal. The fresh receipt changed only B. [Tab regression evidence](evidence/boat-kate-tabs-2026-12-07/README.md). |
| Marked Qt 6.11.2 `QLineEdit` selection, replacement and set | **Pass** for text and inactive targeting. **Unsupported** for undoing provider writes in the tested line editor. | Verified composing/decomposing code points, growth, sibling, pointer, active UUID and stale receipt. Native `QLineEdit::undo()` left the new value in place. The Qt provider uses `QLineEdit::setText` for its accessible replacement. [Qt 6.11.2 line editor](https://github.com/qt/qtbase/blob/v6.11.2/src/widgets/accessible/simplewidgets.cpp#L841-L873). |
| GTK 3 `Gtk.Entry` selection, replacement, deletion and set | **Pass** within the provider scope. **Refused** for growth, protected/unavailable controls and ambiguous matches. Exact UUID editing is **unsupported**. | The separate route requires an explicitly supplied AT-SPI PID and exact window and entry names. It verifies Unicode code-point offsets and complete values. Undo and caret behavior are **unverified**. |
| Inactive exact Qt press and scoped verification | **Pass.** A test button changed its own checkbox with the sibling, active UUID and pointer unchanged. | The public stdio run also verified that a Qt remap revoked the old registration even when AT-SPI reused its object path. The existing scoped CLI conformance verified two effects and an assertion in one window. |
| Locked stage, wrong UUID, replay, mixed handles, protected Qt control | **Refused** before dispatch. | The private KWin locker was real. A deliberately marked password field remained redacted and could not supply an inspection handle. Unregistered identical twins issued no exact action handles. |
| GTK 4, Firefox and VS Code exact discovery | **Unsupported** in the tested windows. | The GTK 4 fixture, Firefox/Gecko page and Electron/VS Code editor had no registered exact root. Tests exercised the public unsupported/refused replies. |
| System Settings and the General Behavior module | **Pass** for exact reads and for the background Defaults and Apply buttons in the standalone module host. Text is **unsupported** in the sampled main window. The module's Qt Quick radio actions are **unverified**. | The stock dialog's two Qt Widgets buttons applied a change from `SingleClick=true` to `false` in the isolated config while preserving the active UUID and pointer. The full System Settings action snapshot exceeded its reply budget. |
| Physical JamesOS session, other applications and richer input | **Unverified** for live readiness and broader platform parity. | Gtk/Qt controls, provider behavior, app trust, portals, native menus, and undo or selection semantics vary. The exact routes remain private and opt-in. |

Kate's document-name disambiguation supplied the collision fixture without
editing its UI or binary. A third unopened-in-a-window document caused Kate
to display `A/twin.txt` as `twin.txt - A`. The other visible document had that
literal basename. A disposable KWin rule supplied the identical geometry
`x=76, y=72, width=720, height=500`. The test mapped the two windows through
their distinct synthetic buffer contents and used only UUIDs for subsequent
text dispatch.

## Platforms and build identity

One standard Boat trial sandbox had four vCPUs and 8 GB of RAM. It ran a
nested KVM Fedora Cloud 45 guest with three vCPUs, 6 GB of RAM, kernel
`7.2.11-300.fc45` and SELinux enforcing. Both passes used the same installed
PEP 517 MCP wheel, Python 3.15.0 and MCP 2.0.0. They ran against
`kwin-6.8.4-1.fc45` and separately against Fedora-signed
`kwin-6.8.3-2.fc45` with the matching common, library and development RPMs.
The guest's KWin 6.8.3 executable and private library matched the installed
JamesOS files byte for byte. Both private plugin builds used the internal
Wayland server header checked against the corresponding signed Fedora SRPM.
The guest retained Fedora's Plasma 6.8.4 libraries and virtual graphics.
This matches the named KWin ABI while leaving full JamesOS session
qualification open. The historical private package selector still pins
KWin 6.8.3-1. The runs used corresponding local private builds for both ABIs.

| Surface | Qualified guest version |
| --- | --- |
| Qt and Wayland client | Qt base `6.11.2-3.fc45`, Qt Wayland `6.11.2-1.fc45` |
| Kate | `26.08.3-1.fc45`, KTextEditor `6.32.0-1.fc45` |
| GTK and accessibility | GTK 3 `3.24.52-6.fc45`, GTK 4 `4.24.2-1.fc45`, AT-SPI `2.62.2-1.fc45` |
| Qt Quick System Settings | `6.8.4-1.fc45` |
| Gecko and Electron | Firefox `161.0`, VS Code `1.149.0`, Electron `43.8.13` |

Each ABI passed five fresh Kate workflows, one Qt line-editor workflow, the
public Qt button suite, the GTK 3 suite's eight cases, and both the legacy
semantic and scoped-action regressions. The standalone General Behavior
dialog and four other-app discovery probes ran on each ABI. All 153 Python
unit tests and Ruff checks passed on
each ABI. The source type check on both builds reported the same two
PyGObject dynamic imports and renamed-rule warning as the two-branch baseline.
[Run counts and MCP result breakdown](evidence/boat-parity-2026-12-07/summary.json).

Initial guest provisioning was missing the D-Bus typelib and Plasma theme
plugin. Both were installed in Boat. The GTK 3 `session_start` pilot had
crashed in Qt's fallback KDE theme before the native theme plugin was
installed. An early Kate reopen exposed empty child slots in its AT-SPI
tree. Text discovery now counts and skips those slots, marks the tree
truncated, and revalidates the complete lineage of a selected control before
reading or dispatching. Ordinary window snapshots retain their strict
collection behavior.

## Text transport

Qt's 6.11.2 `InsertText` resizes the inserted QString by UTF-16 units. The
AT-SPI contract specifies a UTF-8 byte length. The integrated writer calls
`SetTextContents` once with the verified complete value and compares its
exact readback. The code never sends a delete/insert pair. Kate's accessible
replacement enters one KTextEditor edit group. Its control can still change
other editor state. [Qt adaptor](https://github.com/qt/qtbase/blob/v6.11.2/src/gui/accessible/linux/atspiadaptor.cpp#L2645-L2682)
[AT-SPI insertion contract](https://gnome.pages.gitlab.gnome.org/at-spi2-core/libatspi/method.EditableText.insert_text.html)
[KTextEditor accessible view](https://github.com/KDE/ktexteditor/blob/v6.32.0/src/view/kateviewaccessible.h).

## Attached foreground workflows

The [four-tool profile](AGENT_WINDOW_CONTROL.md#control-an-already-active-live-window)
can observe one ordinary KWin window and, after explicit authorization,
click, drag, scroll, press a key or type in the active window. These
workflows use the shared seat. The registered Qt operations above retain
their separate window identity and background guarantees.

The [disposable guest tests](../tests/integration/live/README.md) cover
Ladybird, Qt, GTK 3 and Electron, including an identical-title browser
pair and focus changes between observations. The positive tests use a
fixture portal provider and real KWin EIS delivery. They establish
workflow coverage. A human-approved session on the physical desktop and
matched macOS timings require separate measurements.

## macOS comparison

OpenAI documents scoped background app use on macOS with app approval and
the operating system's accessibility and screen permissions. The published
client for the signed engine exposes app-scoped state, click, text selection
and set-value tools using indices within a fresh app snapshot. Its author
observed Calculator digit indices change with foreground state. An app
specifier and fresh index can identify a control in that snapshot. They
provide no evidence of a compositor UUID or an equivalent persistent
same-app window identifier. [OpenAI Computer Use](https://learn.chatgpt.com/docs/computer-use)
[Published signed-engine client and Calculator observation](https://github.com/manaflow-ai/codex-cua#element-indices-are-per-snapshot).

The earlier benchmark reported unmatched timings for KDE Keyboard Shortcuts
and VS Code minimap workflows and a macOS Firefox timeout. No same-title,
Unicode replacement, undo, or background pointer measurements from a
matched macOS run were furnished to this qualification. The selected Linux
cases cover the text and exact-background effects described above. Full
toolkit, menu, activation and capture parity remains unverified.
[Earlier benchmark](https://github.com/jheinem1/kwin-mcp-mcp2/blob/c644c62be516ee8edbc6b1680baf9ed8f9c7df0f/benchmarks/boat-desktop/REPORT.md)
[Matched macOS checklist](https://github.com/jheinem1/kwin-mcp-mcp2/blob/c644c62be516ee8edbc6b1680baf9ed8f9c7df0f/benchmarks/boat-desktop/MAC-CHECKLIST.md).

## Reproduction

Use the [disposable benchmark guest](https://github.com/jheinem1/kwin-mcp-mcp2/blob/c644c62be516ee8edbc6b1680baf9ed8f9c7df0f/benchmarks/boat-desktop/README.md)
and [private Qt harness](../integrations/qt-axlink/README.md). Open the suite
logs for per-run outcomes and the stdio transcripts for public tool requests
and responses. Fixtures use synthetic text and temporary application homes.
[Evidence contents](evidence/boat-parity-2026-12-07/README.md)
[Qualification archive](evidence/boat-parity-2026-12-07/qualification.tar.gz).
