# Attached desktop conformance

Run this suite **only in a disposable, otherwise unused Fedora Q35 VM**.
The runner creates an independent session bus, runtime, portal configuration
and ordinary lock-capable virtual KWin. It never needs access to a physical
seat. Put the race test last in its own disposable guest login. It locks
its own compositor and the guest login can retain the locked state after
teardown. Leave it locked. Keep all logs, screenshots and profiles private
and destroy the VM when done.

Use a non-root test user. Install the candidate as `kwin-mcp` on PATH.
The driver Python needs the matching package, D-Bus Python, PyGObject,
Pillow and PyQt6. Expose GTK 3, the AT-SPI bus launcher, dbus-daemon,
dbus-run-session, gdbus, KWin, libei with text support, and the stock
xdg-desktop-portal frontend. Install the Ladybird Flatpak for this test
user. Set `ELECTRON` to the absolute path of a sandbox-capable Electron
executable. Keep all normal compositor permission checks enabled.

From the checkout, choose a fresh output directory per experiment.

```sh
run=tests/integration/live/run-guest.sh
out=$(mktemp -d)
for toolkit in qt gtk electron ladybird; do
    "$run" "$toolkit" "$out/$toolkit" 1
    "$run" "$toolkit" "$out/$toolkit-scaled" 1.25
done
"$run" ladybird "$out/twin-browsers" dual
"$run" expiry "$out/expiry"
```

In a separate, disposable login in that VM, run
`tests/integration/live/run-guest.sh races "$(mktemp -d)/races"`.

The runner prints the path to its private service logs. The requested
output contains a separate MCP transcript, scoped images and synthetic
app logs. Calls use `kwin-mcp --agent` over stdio and check the four tool
names. The test driver drops its own PYTHONPATH for the launcher. An
independent compositor query confirms secondary-screen placement in the
dual run. The test fixture can also switch focus between its own windows.
Those operations are never part of the agent's foreground route.

## Authorization boundary

The stock frontend runs with a **fixture provider on the new bus only**.
The provider checks the Q35 guest, private runtime, parent process, virtual
KWin PID, Wayland socket peer, bus names, foreground client PID and a
single-use ticket. It rejects requests without the expected keyboard
and pointer mask and nonpersistent mode. The frontend forwards the
compositor's real EIS descriptor. No application-facing test hook, mock
sender or permission store edit is required. Keep this provider out of
installed services and out of personal sessions.

The success cases exercise the public portal client, EIS negotiation,
actual app behavior and window readback. They cannot qualify a positive
interactive KDE consent decision. For that separate check use a fresh,
disposable graphical session with the distribution's normal portal
configuration. Launch only disposable data, attach read-only, then request
authorization for the exact active UUID. Let the person operating the VM
decide at the prompt. On refusal or timeout check for no input, no grant
and no lingering request. Never drive the prompt or modify portal policy.

## Expected checks

- Each application must click a button, focus its field, accept the exact
  string `Boat 42 é🧪`, handle Enter, drag right, and scroll down. Each step
  changes the synthetic title only on the corresponding application event.
  Qt and GTK also have independent event journals. Ladybird and Electron
  load a local HTML fixture with no remote debugging. Controls are found
  in the returned window image.
- Attachment, a denied ticket, wrong permission flags, inactive decoys,
  consumed views, focus loss and revocation must not deliver a gesture.
  The two-monitor trial puts two separate browser profiles at the same
  coordinates on the second output with identical titles. The pointer
  starts on the first output. Each browser has its own anonymous temporary
  Wayland trace. Both must first show keyboard focus. The test counts
  pointer motion, buttons, axes, key events and text commits. It requires
  balanced button and key events on the target and zero input events on
  the overlapping sibling. Only the counts go into the transcript.
- The Qt race tests cover an occupied lease, a same-process peer, focus
  away and back, independent keyboard and pointer activity, obstruction,
  changed pixels, popups, control replacement on hover, resize, closure
  and lock. Interrupted motion must be reported as uncertain. The popup
  must receive no activation. The fixture also checks that Qt sees no
  button or modifier held after an interrupted drag.
- The expiry test takes over two minutes. It checks that an expired
  image cannot send input and that the backend sees session closure after
  120 seconds without another MCP request.
