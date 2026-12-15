"""Bounded provider-native text edits for GTK entries and registered Qt controls."""

from __future__ import annotations

import hashlib
import secrets
import time
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from kwin_mcp.semantic_actions import (
    BLOCKED_STATES,
    ENTRY_ROLES,
    MAX_SNAPSHOTS,
    PRIVATE_ANCESTORS,
    TTL_SECONDS,
    report,
)
from kwin_mcp.window_accessibility import MAX_APPLICATIONS, MAX_TOP_LEVELS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

MAX_TEXT = 1024
MAX_LABEL = 160
MAX_NODES = 200
MAX_DEPTH = 12
VISIBLE = {"visible", "showing"}
WRITABLE = VISIBLE | {"enabled", "sensitive", "editable", "single-line"}
UNWRITABLE = BLOCKED_STATES | {"read-only", "multi-line"}
QT_LINE_MARKER = "jamesos.ax.single-line.v1"
KATE_EDITOR_CLASS = "KateViewInternal"


def valid_text(value: object, limit: int = MAX_TEXT, *, multiline: bool = False) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= limit
        and all(
            (multiline and char in "\n\t")
            or unicodedata.category(char) not in {"Cc", "Cs", "Zl", "Zp"}
            for char in value
        )
    )


def valid_range(start: object, end: object, expected: object, *, multiline: bool = False) -> bool:
    return (
        type(start) is int
        and type(end) is int
        and 0 <= start < end <= MAX_TEXT
        and isinstance(expected, str)
        and len(expected) == end - start
        and valid_text(expected, multiline=multiline)
    )


def valid_edit(
    operation: object,
    start: object,
    end: object,
    expected: object,
    replacement: object,
    *,
    exact: bool = False,
) -> bool:
    if operation == "set_value":
        return (
            start is None
            and end is None
            and isinstance(expected, str)
            and isinstance(replacement, str)
            and valid_text(expected, multiline=exact)
            and valid_text(replacement, multiline=exact)
            and expected != replacement
            and (exact or len(replacement) <= len(expected))
        )
    if not valid_range(start, end, expected, multiline=exact):
        return False
    if operation == "select":
        return replacement is None
    return (
        operation == "replace"
        and isinstance(expected, str)
        and valid_text(replacement, MAX_TEXT if exact else len(expected), multiline=exact)
        and replacement != expected
    )


def valid_target(target: dict) -> bool:
    pid = target.get("app_pid")
    return (
        type(pid) is int
        and 0 < pid < 2**32
        and all(
            valid_text(target.get(key), MAX_LABEL) and target[key]
            for key in ("window_title", "element_name")
        )
    )


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TextEditHandles:
    """Short-lived, session-bound receipts for a single edit attempt."""

    def __init__(self) -> None:
        self._receipts: dict[str, tuple[float, object, dict, dict]] = {}

    def clear(self) -> None:
        self._receipts.clear()

    def _prune(self, session: object) -> None:
        now = time.monotonic()
        for key, (expires, owning_session, _, _) in tuple(self._receipts.items()):
            if expires <= now or owning_session is not session:
                del self._receipts[key]

    def issue(self, session: object, target: dict, observation: dict) -> str:
        self._prune(session)
        if len(self._receipts) >= MAX_SNAPSHOTS:
            del self._receipts[next(iter(self._receipts))]
        handle = secrets.token_urlsafe(24)
        deadline = time.monotonic() + TTL_SECONDS
        if "binding" in target:
            observation = {**observation, "expires_at": deadline}
        self._receipts[handle] = (deadline, session, target, observation)
        return handle

    def take(self, session: object, handle: str) -> tuple[dict, dict] | None:
        self._prune(session)
        receipt = self._receipts.pop(handle, None)
        return (receipt[2], receipt[3]) if receipt is not None else None

    def binding(self, session: object, handle: str) -> tuple[dict, list]:
        """Private identity for comparing successive observations, never a write token."""
        self._prune(session)
        _, _, target, observation = self._receipts[handle]
        return target, observation["identity"]


class UnsupportedTextError(ValueError):
    """The requested provider object, text or state could not be established."""


@dataclass(frozen=True)
class TextEntry:
    """A bound edit control with explicit provider offset semantics."""

    text_iface: Any
    editable_iface: Any
    atspi: Any
    utf16: bool = False
    multiline: bool = False

    @classmethod
    def from_node(
        cls, node: Any, role: str, states: set[str], atspi: Any, *, qt_profile: str | None = None
    ) -> TextEntry:
        if qt_profile is None and (
            role not in ENTRY_ROLES or not states >= WRITABLE or UNWRITABLE & states
        ):
            raise UnsupportedTextError(
                "Expected an enabled, visible, supported plain-text edit control"
            )
        text, editable = node.get_text_iface(), node.get_editable_text_iface()
        if text is None or editable is None:
            raise UnsupportedTextError("Provider does not expose both Text and EditableText")
        return cls(
            text,
            editable,
            atspi,
            utf16=qt_profile is not None,
            multiline=qt_profile == KATE_EDITOR_CLASS,
        )

    def offset(self, text: str) -> int:
        return len(text.encode("utf-16-le")) // 2 if self.utf16 else len(text)

    def read(self) -> str:
        text = self.atspi.Text
        count = text.get_character_count(self.text_iface)
        if not 0 <= count <= (2 * MAX_TEXT if self.utf16 else MAX_TEXT):
            raise UnsupportedTextError(
                "Provider character count is unavailable or exceeds the limit"
            )
        value = text.get_text(self.text_iface, 0, count)
        if (
            not isinstance(value, str)
            or not valid_text(value, multiline=self.multiline)
            or self.offset(value) != count
            or text.get_character_count(self.text_iface) != count
        ):
            raise UnsupportedTextError("Provider text and Unicode character count do not agree")
        return value

    def check_range(self, value: str, start: int, end: int, expected: str) -> None:
        if (
            end > len(value)
            or value[start:end] != expected
            or self.atspi.Text.get_text(
                self.text_iface, self.offset(value[:start]), self.offset(value[:end])
            )
            != expected
        ):
            raise UnsupportedTextError("Expected text does not match the provider range")

    def selection_count(self) -> int:
        count = self.atspi.Text.get_n_selections(self.text_iface)
        if count not in (0, 1):
            raise UnsupportedTextError("Provider must expose zero or one text selection")
        return count

    def selected(self, start: int, end: int) -> bool:
        if self.selection_count() != 1:
            return False
        selection = self.atspi.Text.get_selection(self.text_iface, 0)
        return selection is not None and (selection.start_offset, selection.end_offset) == (
            start,
            end,
        )

    def select(self, start: int, end: int, selections: int) -> bool:
        if selections:
            return self.atspi.Text.set_selection(self.text_iface, 0, start, end)
        return self.atspi.Text.add_selection(self.text_iface, start, end)

    def set_contents(self, value: str) -> bool:
        """Use one mutation instead of a partial DeleteText/InsertText sequence."""
        return self.atspi.EditableText.set_text_contents(self.editable_iface, value)

    def native_selection(self) -> tuple[int, int] | None:
        if self.selection_count() == 0:
            return None
        selection = self.atspi.Text.get_selection(self.text_iface, 0)
        if selection is None:
            raise UnsupportedTextError("Provider returned no selection range")
        return selection.start_offset, selection.end_offset

    def code_point_selection(self, value: str, native: tuple[int, int] | None) -> list[int] | None:
        if native is None:
            return None
        boundaries = {0: 0}
        offset = 0
        for index, char in enumerate(value, 1):
            offset += self.offset(char)
            boundaries[offset] = index
        start, end = (boundaries.get(offset) for offset in native)
        return [start, end] if start is not None and end is not None and start < end else None


def qt_text_profile(node: Any, role: str, states: set[str], *, allow_kate: bool) -> str | None:
    if (
        role not in ENTRY_ROLES
        or not (WRITABLE - {"single-line"}) <= states
        or (BLOCKED_STATES | {"read-only"}) & states
    ):
        return None
    marker = node.get_accessible_id() or ""
    if marker == QT_LINE_MARKER and "multi-line" not in states:
        return QT_LINE_MARKER
    if allow_kate and marker.rsplit(".", 1)[-1] == KATE_EDITOR_CLASS:
        return KATE_EDITOR_CLASS
    return None


def _identity(node: Any) -> tuple[str, str]:
    owner, path = node.app.bus_name, node.path
    if (
        not isinstance(owner, str)
        or not owner.startswith(":")
        or not isinstance(path, str)
        or not path.startswith("/")
        or len(path) > 512
    ):
        raise UnsupportedTextError("Provider has no bounded unique object reference")
    return owner, path


def _state(node: Any, atspi: Any) -> tuple[str, set[str]]:
    node.clear_cache()
    states = node.get_state_set()
    return (node.get_role_name() or "").casefold(), {
        state.value_nick for state in atspi.StateType if states.contains(state)
    }


def _children(parent: Any, limit: int) -> Iterator[Any]:
    count = parent.get_child_count()
    if not 0 <= count <= limit:
        raise UnsupportedTextError("Provider tree is unavailable or exceeds the search limit")
    for index in range(count):
        child = parent.get_child_at_index(index)
        if child is None:
            raise UnsupportedTextError("Provider tree changed during observation")
        yield child


def _unique[T](nodes: Iterator[T], reason: str) -> T:
    found = next(nodes, None)
    if found is None or next(nodes, None) is not None:
        raise UnsupportedTextError(reason)
    return found


def _resolve_entry(atspi: Any, accessibility_bus: Any, target: dict) -> tuple[TextEntry, list]:
    """Prove one provider object and its parent chain in the selected AT-SPI bus."""
    pid = target["app_pid"]
    desktop = atspi.get_desktop(0)
    if desktop is None:
        raise UnsupportedTextError("AT-SPI desktop is unavailable")
    app = _unique(
        (app for app in _children(desktop, MAX_APPLICATIONS) if app.get_process_id() == pid),
        "Expected one AT-SPI application for the PID",
    )
    toolkit = (app.get_toolkit_name() or "").casefold()
    version = app.get_toolkit_version() or ""
    if toolkit not in {"gtk", "gtk+"} or not version.startswith("3."):
        raise UnsupportedTextError("Text offsets and edits are supported for GTK 3 providers")

    owner, app_path = _identity(app)
    bus = accessibility_bus.get_object(
        "org.freedesktop.DBus", "/org/freedesktop/DBus", introspect=False
    )
    owner_pid = bus.GetConnectionUnixProcessID(
        owner, dbus_interface="org.freedesktop.DBus", timeout=0.5
    )
    if int(owner_pid) != pid:
        raise UnsupportedTextError("Provider bus owner disagrees with the application PID")

    window = _unique(
        (
            child
            for child in _children(app, MAX_TOP_LEVELS)
            if child.get_name() == target["window_title"]
        ),
        "Expected one AT-SPI window with the requested title",
    )
    remaining = MAX_NODES

    def candidates(
        node: Any, parent: Any, lineage: list[str], depth: int
    ) -> Iterator[tuple[Any, str, set[str], list[str]]]:
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > MAX_DEPTH:
            raise UnsupportedTextError("Provider tree exceeds the search limit")
        role, states = _state(node, atspi)
        node_owner, path = _identity(node)
        if node_owner != owner or path in lineage:
            raise UnsupportedTextError("Provider lineage changed")
        # A collapsed GTK3 MenuButton can list an item whose actual parent
        # is its detached popup. A non-showing item cannot supply an entry.
        # Never descend into it or accept that lineage for any visible node.
        if depth and role == "menu item" and "showing" not in states:
            return
        if node.get_parent() != parent:
            raise UnsupportedTextError("Provider lineage changed")
        lineage = [*lineage, path]
        if role in PRIVATE_ANCESTORS or states & BLOCKED_STATES or not VISIBLE.issubset(states):
            return
        if depth == 0 and role not in {"frame", "dialog", "window"}:
            raise UnsupportedTextError("AT-SPI window root is unsupported")
        if depth > 0 and role in ENTRY_ROLES:
            if node.get_name() == target["element_name"]:
                yield node, role, states, lineage
            return
        if "editable" not in states:
            for child in _children(node, remaining):
                yield from candidates(child, node, lineage, depth + 1)

    node, role, states, lineage = _unique(
        candidates(window, app, [app_path], 0),
        "Expected one accessible entry with the requested name",
    )
    bus_id = str(bus.GetId(dbus_interface="org.freedesktop.DBus", timeout=0.5))
    return TextEntry.from_node(node, role, states, atspi), [bus_id, owner, lineage, role]


def _require_unlocked(session_bus: Any) -> None:
    # An isolated --no-lockscreen KWin session normally has no locker.
    service = "org.freedesktop.ScreenSaver"
    if session_bus.name_has_owner(service):
        owner = session_bus.get_name_owner(service)
        locker = session_bus.get_object(owner, "/ScreenSaver", introspect=False)
        if locker.GetActive(dbus_interface=service, timeout=0.5):
            raise UnsupportedTextError("Screen is locked")


def run_text_edit(request: dict[str, Any], atspi: Any) -> dict:
    """Resolve, dispatch once and verify inside the selected AT-SPI worker."""
    import dbus
    from dbus.bus import BusConnection

    operation = request.get("operation")
    target = request.get("target")
    start = request.get("start", -1)
    end = request.get("end", -1)
    expected = request.get("expected", "")
    replacement = request.get("replacement")
    observation = request.get("observation")
    dispatched = False

    try:
        if not isinstance(target, dict) or not valid_target(target):
            raise UnsupportedTextError("Invalid text target")
        if operation != "inspect" and (
            not isinstance(observation, dict)
            or not valid_edit(operation, start, end, expected, replacement)
        ):
            raise UnsupportedTextError("Invalid or unsupported text operation")

        session_bus = dbus.SessionBus(private=True)
        accessibility_bus = None
        try:
            _require_unlocked(session_bus)
            a11y = session_bus.get_object("org.a11y.Bus", "/org/a11y/bus", introspect=False)
            address = str(a11y.GetAddress(dbus_interface="org.a11y.Bus", timeout=1.0))
            if not address.startswith("unix:"):
                raise UnsupportedTextError("Expected a local, isolated AT-SPI bus")
            accessibility_bus = BusConnection(address)
            entry, identity = _resolve_entry(atspi, accessibility_bus, target)
            value = entry.read()
            _require_unlocked(session_bus)
            strict = request.get("require_selection") is True
            if operation == "inspect":
                if strict:
                    native = entry.native_selection()
                    selected = entry.code_point_selection(value, native)
                    if (native is not None and not selected) or entry.read() != value:
                        raise UnsupportedTextError("Invalid provider selection or unstable text")
                    return {
                        "status": "ok",
                        "text": value,
                        "_identity": identity,
                        "selection": selected,
                        "selection_status": "verified" if selected else "none",
                    }
                return {"status": "ok", "text": value, "_identity": identity}

            if observation != {"identity": identity, "digest": fingerprint(value)}:
                raise UnsupportedTextError(
                    "Observed provider object or complete field text changed"
                )
            if operation == "set_value":
                start, end = 0, len(value)
            entry.check_range(value, start, end, expected)
            selections = entry.selection_count() if operation == "select" else 0
            _require_unlocked(session_bus)

            # Re-resolve the object, eligibility and value immediately before the single write.
            latest, latest_identity = _resolve_entry(atspi, accessibility_bus, target)
            if latest_identity != identity or latest.read() != value:
                raise UnsupportedTextError("Provider object or text changed before dispatch")
            latest.check_range(value, start, end, expected)
            if operation == "select" and latest.selection_count() != selections:
                raise UnsupportedTextError("Provider selection state changed before dispatch")
            if strict and operation == "replace" and not latest.selected(start, end):
                raise UnsupportedTextError("Native selection does not equal the requested range")
            _require_unlocked(session_bus)

            dispatched = None
            if operation == "select":
                accepted = latest.select(start, end, selections)
                wanted = value
            else:
                assert isinstance(replacement, str)
                wanted = value[:start] + replacement + value[end:]
                accepted = latest.set_contents(wanted)
            if accepted:
                dispatched = True
                _require_unlocked(session_bus)
                after, after_identity = _resolve_entry(atspi, accessibility_bus, target)
                if (
                    after_identity == identity
                    and (operation != "select" or after.selected(start, end))
                    and after.read() == wanted
                ):
                    _require_unlocked(session_bus)
                    return report("verified", True, "Native effect verified on the same entry")
        finally:
            if accessibility_bus is not None:
                accessibility_bus.close()
            session_bus.close()
    except UnsupportedTextError as exc:
        if dispatched is False:
            return report("refused", False, str(exc))
    except Exception:
        if dispatched is False:
            return report("refused", False, "Text provider or session could not be verified")

    return report("unverified", dispatched, "Native effect unverified; inspect before retrying")


def run_registered_text(
    request: dict[str, Any],
    resolve: Callable[[dict, dict], tuple[TextEntry, list]],
    authorized: Callable[[dict], bool],
) -> dict:
    """Check a registered target and use one provider mutation with full readback."""
    dispatched = False
    try:
        operation = request["operation"]
        observation = request.get("observation")
        binding, element = request["target"]["binding"], request["target"]["element"]
        if operation == "inspect":
            deadline = request["expires_at"]
        elif isinstance(observation, dict):
            deadline = observation["expires_at"]
        else:
            raise UnsupportedTextError("Missing exact text observation")
        start, end = request.get("start"), request.get("end")
        expected, replacement = request.get("expected"), request.get("replacement")
        if operation != "inspect" and not valid_edit(
            operation, start, end, expected, replacement, exact=True
        ):
            raise UnsupportedTextError("Invalid exact text operation")

        if not time.monotonic() < deadline:
            raise UnsupportedTextError("Text handle expired")
        entry, identity = resolve(binding, element)
        value = entry.read()
        native = entry.native_selection()
        selection = entry.code_point_selection(value, native)
        if operation == "inspect":
            after, after_identity = resolve(binding, element)
            if (
                after_identity != identity
                or after.read() != value
                or after.native_selection() != native
                or not authorized(binding)
                or not time.monotonic() < deadline
            ):
                raise UnsupportedTextError("Exact text control changed during inspection")
            selection_status = (
                "verified" if selection else "none" if native is None else "unverified"
            )
            return {
                "status": "ok",
                "text": value,
                "_identity": identity,
                "selection": selection,
                "selection_status": selection_status,
            }

        assert isinstance(observation, dict)
        if observation["identity"] != identity or observation["digest"] != fingerprint(value):
            raise UnsupportedTextError("Observed text or exact provider identity changed")
        if operation == "set_value":
            start, end = 0, len(value)
        assert isinstance(start, int) and isinstance(end, int) and isinstance(expected, str)
        entry.check_range(value, start, end, expected)
        if operation == "replace" and selection != [start, end]:
            raise UnsupportedTextError("Native selection does not equal the requested range")
        wanted = value
        if operation != "select":
            assert isinstance(replacement, str)
            wanted = value[:start] + replacement + value[end:]
        if not valid_text(wanted, multiline=entry.multiline):
            raise UnsupportedTextError("Result would exceed bounded plain text")

        latest, latest_identity = resolve(binding, element)
        if (
            latest_identity != identity
            or latest.read() != value
            or latest.native_selection() != native
        ):
            raise UnsupportedTextError("Text control or native selection changed before dispatch")
        latest.check_range(value, start, end, expected)
        if not authorized(binding):
            raise UnsupportedTextError("Window registration or lock changed before dispatch")
        if not time.monotonic() < deadline:
            raise UnsupportedTextError("Text handle expired before dispatch")

        dispatched = None
        if operation == "select":
            accepted = latest.select(
                latest.offset(value[:start]), latest.offset(value[:end]), int(native is not None)
            )
        else:
            accepted = latest.set_contents(wanted)
        if accepted:
            dispatched = True
            after, after_identity = resolve(binding, element)
            if (
                after_identity == identity
                and after.read() == wanted
                and (
                    operation != "select"
                    or after.code_point_selection(wanted, after.native_selection()) == [start, end]
                )
                and authorized(binding)
            ):
                return report("verified", True, "Native effect verified in the registered window")
    except UnsupportedTextError as exc:
        if dispatched is False:
            return report("refused", False, str(exc))
    except Exception:
        if dispatched is False:
            return report(
                "refused", False, "Exact provider or staging session could not be verified"
            )
    return report("unverified", dispatched, "Native effect unverified; inspect before retrying")
