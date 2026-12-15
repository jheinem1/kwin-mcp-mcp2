"""Synthetic GTK3 UI with native widgets and an independent event journal."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

GLib.set_prgname("kwin-agent-gtk")
out = Path(sys.argv[1])
win = Gtk.Window(title="Private GTK", default_width=640, default_height=480)
win.set_decorated(False)
area = Gtk.Fixed()
win.add(area)


def put(widget, x, y, w, h):
    area.put(widget, x, y)
    widget.set_size_request(w, h)
    return widget


toggle = put(Gtk.CheckButton(label="Enable preview"), 24, 20, 260, 50)
editor = put(Gtk.Entry(text="A🧪|old|Z"), 24, 80, 280, 42)
editor.get_accessible().set_name("Plain editor")
password = put(Gtk.Entry(text="secret-fixture"), 324, 80, 260, 42)
password.set_visibility(False)
password.get_accessible().set_name("Protected editor")
menu = Gtk.Menu()
menu.append(Gtk.MenuItem(label="Preview settings"))
menu.show_all()
button = put(Gtk.MenuButton(label="Options"), 324, 20, 260, 50)
button.set_popup(menu)
slider = put(Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1), 24, 140, 552, 54)
slider.set_draw_value(False)
pane = put(Gtk.ScrolledWindow(), 24, 210, 560, 230)
pane.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.ALWAYS)
rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
for i in range(32):
    rows.add(Gtk.Label(label=f"Review row {i + 1}"))
pane.add(rows)


def note(event):
    with (out / "events.jsonl").open("a") as stream:
        print(
            json.dumps(
                {
                    "event": event,
                    "enabled": toggle.get_active(),
                    "value": editor.get_text(),
                    "selection": editor.get_selection_bounds(),
                    "range": slider.get_value(),
                    "scroll": pane.get_vadjustment().get_value(),
                    "menu": menu.get_visible(),
                },
                ensure_ascii=False,
            ),
            file=stream,
        )


def change(event):
    note(event)
    win.set_title("Private GTK — " + event)


toggle.connect("toggled", lambda w: change("Enabled" if w.get_active() else "Disabled"))
editor.connect("changed", lambda *_: note("edited"))
editor.connect("notify::selection-bound", lambda *_: note("selection"))
menu.connect("show", lambda *_: change("Options open"))
menu.connect("hide", lambda *_: change("Options closed"))
slider.connect("value-changed", lambda w: change("Dragged") if w.get_value() > 40 else None)
pane.get_vadjustment().connect(
    "value-changed", lambda w: change("Scrolled") if w.get_value() > 0 else None
)
win.connect("destroy", Gtk.main_quit)
win.show_all()
toggle.set_can_default(True)
toggle.grab_default()
toggle.grab_focus()
note("Ready")
Gtk.main()
