"""Identically titled sibling windows with independent event logs. Disposable VM only."""

from __future__ import annotations

import json
import sys
from pathlib import Path

out = Path(sys.argv[2])
TITLE = "Boat window "


def note(name: str, event: str) -> None:
    with (out / "events.jsonl").open("a") as stream:
        print(json.dumps([name, event]), file=stream)


def qt():
    from PyQt6.QtCore import QEvent, QPoint, Qt, QTimer
    from PyQt6.QtWidgets import (
        QApplication,
        QLineEdit,
        QMenu,
        QPushButton,
        QScrollArea,
        QSlider,
        QWidget,
    )

    app = QApplication([])
    app.setDesktopFileName("kwin-mcp-qt-fixture")

    class Window(QWidget):
        def __init__(self, name):
            super().__init__()
            self.name = name
            self.setWindowTitle(TITLE + "ready")
            self.setFixedSize(640, 480)
            button = QPushButton("Select preview", self)
            button.setGeometry(24, 20, 250, 50)
            button.clicked.connect(lambda: self.mark("clicked"))
            self.field = QLineEdit(self)
            self.field.setGeometry(24, 90, 280, 42)
            self.field.installEventFilter(self)
            self.field.textEdited.connect(lambda s: s == "Boat 42 é🧪" and self.mark("typed"))
            self.field.returnPressed.connect(
                lambda: self.field.text() == "Boat 42 é🧪" and self.mark("entered")
            )
            self.slider = QSlider(Qt.Orientation.Horizontal, self)
            self.slider.setRange(0, 100)
            self.slider.setGeometry(24, 140, 552, 54)
            self.slider.sliderReleased.connect(
                lambda: self.slider.value() > 40 and self.mark("dragged")
            )
            pane = QScrollArea(self)
            pane.setGeometry(24, 210, 560, 230)
            content = QWidget()
            content.setFixedSize(500, 1200)
            pane.setWidget(content)
            pane.verticalScrollBar().valueChanged.connect(lambda n: n > 0 and self.mark("scrolled"))
            self.show()

        def mark(self, event):
            self.setWindowTitle(TITLE + event)
            note(self.name, event)

        def eventFilter(self, obj, event):  # noqa: N802
            if obj == self.field and event.type() == QEvent.Type.FocusIn:
                self.mark("editing")
            if event.type() == QEvent.Type.Enter and isinstance(obj, QPushButton):
                if getattr(self, "hover_popup", None):
                    popup, self.hover_popup = self.hover_popup, None
                    popup.popup(self.mapToGlobal(QPoint(300, 180)))
                if getattr(self, "hover_replace", False):
                    self.hover_replace = False
                    obj.setStyleSheet("background-color: #1746b2")
                    obj.setText("Replacement")
                    note(self.name, "replacement")
            return False

    windows = [Window("first"), Window("second")]
    if sys.argv[1] == "races":
        # Trigger real surface and focus changes from the test application.
        target = windows[1]
        button = target.findChild(QPushButton)
        button.installEventFilter(target)
        menu = QMenu(target)
        menu.addAction("Unexpected")
        cover = QWidget(target, Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        cover.setWindowTitle("Overlapping tool")
        cover.resize(800, 660)
        pending = out / "request"

        def control():
            if not pending.exists():
                return
            action = pending.read_text()
            if action == "change":
                button.setText("Different")
                button.setStyleSheet("background-color: #de6542")
            elif action == "popup":
                menu.popup(target.mapToGlobal(QPoint(300, 180)))
            elif action == "hover":
                target.hover_popup = menu
            elif action == "hover-replace":
                target.hover_replace = True
            elif action == "mid-drag":
                target.slider.sliderMoved.connect(
                    lambda *_: menu.popup(target.mapToGlobal(QPoint(390, 190)))
                )
            elif action == "input-state":
                (out / "input-state.json").write_text(
                    json.dumps(
                        {
                            "buttons": app.mouseButtons().value,
                            "modifiers": app.keyboardModifiers().value,
                        }
                    )
                )
            elif action == "hide":
                menu.hide()
                cover.hide()
            elif action == "cover":
                cover.show()
            elif action == "resize":
                target.setFixedSize(680, 500)
            elif action == "close":
                target.close()
            else:
                raise ValueError(action)
            pending.unlink()

        timer = QTimer()
        timer.timeout.connect(control)
        timer.start(10)
        button.pressed.connect(lambda: note(target.name, "pressed"))
        target.slider.sliderPressed.connect(lambda: note(target.name, "slider-start"))
        target.slider.sliderReleased.connect(lambda: note(target.name, "slider-end"))
        menu.aboutToShow.connect(lambda: note(target.name, "popup"))
        menu.triggered.connect(lambda *_: note(target.name, "menu-activated"))
    app.exec()
    return windows


def gtk():
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk

    GLib.set_prgname("kwin-mcp-gtk-fixture")

    def window(name):
        win = Gtk.Window(title=TITLE + "ready", default_width=640, default_height=480)
        win.set_decorated(False)
        area = Gtk.Fixed()
        win.add(area)

        def mark(event):
            win.set_title(TITLE + event)
            note(name, event)
            return False

        def put(widget, x, y, w, h):
            area.put(widget, x, y)
            widget.set_size_request(w, h)
            return widget

        button = put(Gtk.Button(label="Select preview"), 24, 20, 250, 50)
        button.connect("clicked", lambda *_: mark("clicked"))
        field = put(Gtk.Entry(), 24, 90, 280, 42)
        field.connect("focus-in-event", lambda *_: mark("editing"))
        field.connect("changed", lambda w: w.get_text() == "Boat 42 é🧪" and mark("typed"))
        field.connect("activate", lambda w: w.get_text() == "Boat 42 é🧪" and mark("entered"))
        slider = put(
            Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1), 24, 140, 552, 54
        )
        slider.set_draw_value(False)
        slider.connect("button-release-event", lambda w, *_: w.get_value() > 40 and mark("dragged"))
        pane = put(Gtk.ScrolledWindow(), 24, 210, 560, 230)
        pane.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.ALWAYS)
        pane.add(Gtk.Label(label="line\n" * 64))
        pane.get_vadjustment().connect(
            "value-changed", lambda w: w.get_value() > 0 and mark("scrolled")
        )
        win.show_all()
        button.grab_focus()
        return win

    windows = [window("first"), window("second")]
    Gtk.main()
    return windows


if __name__ == "__main__":
    {"qt": qt, "gtk": gtk, "races": qt}[sys.argv[1]]()
