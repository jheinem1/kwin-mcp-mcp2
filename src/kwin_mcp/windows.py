"""Exact compositor window IDs via transient KWin 6 scripts.

API references (Plasma/6.3): KDE/kwin src/scripting/{scripting.cpp,
workspace_wrapper.h,org.kde.kwin.Script.xml}, src/window.h and src/core/output.h.
Scripts use windowList/internalId, activeWindow, frameGeometry, and screens.
Output scale is exposed as devicePixelRatio, not a JavaScript `scale` property.
No lock-screen or input-security settings are changed.
"""

from __future__ import annotations

import json
import math
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

_MAX_RESPONSE = 1024 * 1024
_INTERFACE = "org.kwin_mcp.Result"
_PATH = "/org/kwin_mcp/Result"
_AX_LINK_SERVICE = "org.kde.KWin.AxLinkTest"
_OBSERVATIONS = frozenset({"agent_list", "agent_target", "atspi_target", "atspi_explicit_target"})


class WindowReader:
    """Reuse Python/GLib imports for serialized reads in one session only.

    Every request still opens a private bus, resolves the current owner, and
    unloads its unique script. There is no state cache or mutation channel.
    """

    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self.env: dict[str, str] = {}

    def close(self) -> None:
        if self.process is not None:
            self.pipe.close()
            try:
                self.process.wait(1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None
            self.env.clear()

    def read(self, payload: dict, env: dict[str, str]) -> dict:
        if payload["op"] not in _OBSERVATIONS:
            raise ValueError("Expected a read-only window operation")
        if self.process is None or self.env != env:
            self.close()
            self.pipe, peer = socket.socketpair()
            try:
                with peer:
                    self.process = subprocess.Popen(
                        [sys.executable, "-m", "kwin_mcp.windows", "--read"],
                        env=env,
                        stdin=peer.fileno(),
                        stdout=peer.fileno(),
                        stderr=subprocess.DEVNULL,
                    )
            except OSError:
                self.pipe.close()
                raise
            self.env = env.copy()
        deadline = time.monotonic() + payload["timeout"] + 2
        try:
            self.pipe.settimeout(_remaining(deadline))
            self.pipe.sendall(json.dumps(payload).encode() + b"\n")
            buf = bytearray()
            while not buf.endswith(b"\n"):
                self.pipe.settimeout(_remaining(deadline))
                chunk = self.pipe.recv(65536)
                if not chunk or len(buf) + len(chunk) > _MAX_RESPONSE:
                    raise RuntimeError("Missing or oversized KWin observation")
                buf.extend(chunk)
            return _result(buf)
        except (RuntimeError, OSError, ValueError):
            self.close()
            raise


def _validate(op: str, window_id: str, timeout: float) -> None:
    if op not in {
        "list",
        "activate",
        "geometry",
        "agent_focus",
        "atspi_target",
        "atspi_explicit_target",
        "capture_target",
        "agent_target",
        "agent_list",
    }:
        raise ValueError("Unknown KWin window operation")
    if isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 30:
        raise ValueError("timeout must be finite and between 0 and 30 seconds")
    if op not in {"list", "agent_list"}:
        try:
            uuid.UUID(window_id.strip("{}"))
        except (ValueError, AttributeError) as exc:
            raise ValueError("window_id must be an exact KWin internal UUID") from exc


def _script(
    op: str,
    window_id: str,
    destination: str,
    *,
    compositor_owner: str = "",
    focus_guard: dict | None = None,
    points: list[tuple[int, int]] | None = None,
) -> str:
    # Serialize parameters, never interpolate application text into JavaScript.
    params = json.dumps(
        {
            "op": op,
            "id": window_id,
            "destination": destination,
            "compositor": compositor_owner,
            "points": points or [],
            "focus": focus_guard,
        }
    )
    return (
        "const request = "
        + params
        + ";\n"
        + r"""
(function () {
    function rect(r) { return {x:r.x, y:r.y, width:r.width, height:r.height}; }
    function id(w) { return String(w.internalId).replace(/[{}]/g, "").toLowerCase(); }
    function windowInfo(w) {
        return {window_id:id(w), caption:String(w.caption).slice(0, 2048),
            resource_class:String(w.resourceClass).slice(0, 512), active:!!w.active,
            minimized:!!w.minimized, geometry:rect(w.frameGeometry),
            output:w.output ? String(w.output.name) : null};
    }
    var result;
    try {
        var windows = workspace.windowList();
        var outputs = workspace.screens.map(function (o) {
            return {name:String(o.name), geometry:rect(o.geometry), scale:o.devicePixelRatio};
        });
        var data = {coordinate_space:"global_logical", outputs:outputs};
        if (request.op === "list" || request.op === "agent_list") {
            data.windows = windows.slice(0, 512).map(windowInfo);
            data.truncated = windows.length > 512;
            if (request.op === "agent_list") {
                data.active = workspace.activeWindow ? id(workspace.activeWindow) : null;
                data.pointer = [workspace.cursorPos.x, workspace.cursorPos.y];
            }
        } else {
            var wanted = request.id.replace(/[{}]/g, "").toLowerCase();
            var matches = windows.filter(function (w) { return id(w) === wanted; });
            if (matches.length !== 1) {
                throw new Error("Exact window ID not found; refresh window list");
            }
            var w = matches[0];
            if (request.op === "capture_target" || request.op === "agent_target") {
                const g = w.frameGeometry;
                const pid = Number(w.pid);
                const desktop = workspace.currentDesktop;
                const activity = workspace.currentActivity;
                if (w.normalWindow !== true || w.deleted !== false || w.popupWindow !== false ||
                        w.minimized !== false || w.hidden !== false || w.opacity <= 0 ||
                        !Number.isInteger(pid) || pid <= 0 || !w.output ||
                        !desktop || typeof w.onAllDesktops !== "boolean" ||
                        !(w.onAllDesktops || w.desktops.indexOf(desktop) >= 0) ||
                        !(w.activities.length === 0 || w.activities.indexOf(activity) >= 0) ||
                        !g || ![g.x, g.y, g.width, g.height].every(Number.isFinite) ||
                        g.width <= 0 || g.height <= 0 || !outputs.some(function (o) {
                            const r = o.geometry;
                            return g.x < r.x + r.width && r.x < g.x + g.width &&
                                   g.y < r.y + r.height && r.y < g.y + g.height;
                        })) {
                    throw new Error("Window unavailable for exact capture");
                }
                var target = {window_id: id(w), pid: pid, frame: rect(g),
                    output: String(w.output.name), scale: w.output.devicePixelRatio,
                    desktop: String(desktop.id), activity: String(activity)};
                if (request.op === "agent_target") {
                    const c = w.clientGeometry;
                    target.client = rect(c);
                    target.caption = String(w.caption);
                    target.app = String(w.resourceClass);
                    target.active = workspace.activeWindow ? id(workspace.activeWindow) : null;
                    target.pointer = [workspace.cursorPos.x, workspace.cursorPos.y];
                    target.outputs = outputs;
                    // These checks are required only for the attached seat.
                    // Fail closed on compositors lacking the observations.
                    target.live_safe = !!(w.active === true && w.opacity === 1 &&
                        w.move === false && w.resize === false && w.modal === false &&
                        w.specialWindow === false && w.inputMethod === false &&
                        typeof workspace.isEffectActive === "function" &&
                        !["overview", "windowview", "desktopgrid", "presentwindows",
                          "screenedge", "slide", "zoom"].some(function (name) {
                              return workspace.isEffectActive(name);
                          }));
                    target.peers = windows.filter(function (other) {
                        return Number(other.pid) === pid &&
                               String(other.caption) === target.caption;
                    }).length;
                    const popups = windows.filter(function (other) {
                        return other.popupWindow && !other.deleted && !other.hidden;
                    });
                    target.popups = popups.map(id).sort();
                    target.owned_popup = popups.length === 1 && !!popups[0].transientFor &&
                        id(popups[0].transientFor) === wanted && Number(popups[0].pid) === pid;
                    // Reject decorations, off-screen points and obscuring surfaces.
                    target.contacts = [];
                    target.hits = request.points.every(function (p) {
                        // Choose the nearest logical integer to the center of
                        // the native pixel (lower on ties). The sender uses
                        // these very same hit-tested points, never a second map.
                        const x = Math.ceil(g.x + (p[0] + 0.5) / target.scale - 0.5);
                        const y = Math.ceil(g.y + (p[1] + 0.5) / target.scale - 0.5);
                        if (!(x >= c.x && y >= c.y && x < c.x + c.width && y < c.y + c.height)
                            || !outputs.some(function (o) {
                                const r = o.geometry;
                                return x >= r.x && y >= r.y && x < r.x+r.width && y < r.y+r.height;
                            })) return false;
                        const hit = workspace.windowAt({x:x, y:y}, 1);
                        target.contacts.push([x, y]);
                        return hit.length === 1 && id(hit[0]) === wanted;
                    });
                }
                return callDBus(request.destination, "/org/kwin_mcp/Result",
                    "org.kwin_mcp.Result", "Complete", JSON.stringify({ok:true,result:target}));
            }
            if (request.op === "atspi_explicit_target") {
                const pid = Number(w.pid), wid = id(w);
                if (!Number.isInteger(pid) || pid <= 0 || w.deleted || w.popupWindow) {
                    throw new Error("Window lacks supported live process identity");
                }
                return callDBus(request.compositor, "/org/kde/KWin/AxLinkTest",
                    "org.kde.KWin.AxLinkTest", "LookupInternal", wid, function(binding) {
                        const root = binding ? Number(binding.root) : 0;
                        const generation = binding ? String(binding.generation || "") : "";
                        const ok = !!binding && Number(binding.pid) === pid
                            && binding.window_id === wid
                            && Number.isInteger(root) && root > 0 && root < 4294967296
                            && /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(generation);
                        const result = ok
                            ? {ok:true,result:{window_id:wid,pid:pid,wayland_ax_root:root,
                                wayland_ax_generation:generation}}
                            : {ok:true,result:{window_id:wid,pid:pid,wayland_ax_root:null}};
                        callDBus(request.destination, "/org/kwin_mcp/Result",
                            "org.kwin_mcp.Result", "Complete", JSON.stringify(result));
                    });
            }
            if (request.op === "atspi_target") {
                var pid = Number(w.pid);
                var title = String(w.caption);
                if (!Number.isInteger(pid) || pid <= 0 || w.caption === undefined ||
                        !title || title.length > 2048 || w.deleted || w.popupWindow) {
                    throw new Error("Window lacks supported process/title identity");
                }
                var peers = windows.filter(function (peer) {
                    return Number(peer.pid) === pid && String(peer.caption) === title;
                });
                if (peers.length > 32 || peers.some(function (peer) {
                    return peer.deleted || peer.popupWindow;
                })) {
                    throw new Error("Same-process, same-title KWin cohort is unsupported");
                }
                return callDBus(request.destination, "/org/kwin_mcp/Result",
                    "org.kwin_mcp.Result", "Complete", JSON.stringify({ok:true, result:{
                        window_id:id(w), pid:pid, caption:title, peers:peers.map(function (peer) {
                            return {window_id:id(peer), client_geometry:
                                peer.clientGeometry ? rect(peer.clientGeometry) : null};
                        }).sort(function (a,b) { return a.window_id.localeCompare(b.window_id); })
                    }}));
            }
            if (request.op === "agent_focus") {
                const g = request.focus;
                const a = workspace.activeWindow;
                const desktop = workspace.currentDesktop;
                const activity = workspace.currentActivity;
                const safe = q => q && q.normalWindow === true && q.specialWindow === false &&
                    q.deleted === false && q.popupWindow === false && q.minimized === false &&
                    q.hidden === false && q.modal === false && q.inputMethod === false &&
                    q.move === false && q.resize === false && q.opacity === 1 &&
                    !!q.output && (q.onAllDesktops === true || q.desktops.includes(desktop)) &&
                    (!q.activities.length || q.activities.includes(activity));
                if (!g || request.compositor !== g.owner || !safe(a) || !safe(w) ||
                    id(a) !== g.active || Number(w.pid) !== g.pid ||
                    String(w.resourceClass) !== g.app || String(w.caption) !== g.caption ||
                    String(desktop.id) !== g.desktop || String(activity) !== g.activity ||
                    workspace.cursorPos.x !== g.pointer[0] ||
                    workspace.cursorPos.y !== g.pointer[1] ||
                    windows.some(q => q.popupWindow && !q.deleted && !q.hidden) ||
                    typeof workspace.isEffectActive !== "function" ||
                    ["overview", "windowview", "desktopgrid", "presentwindows",
                     "screenedge", "slide", "zoom"].some(name => workspace.isEffectActive(name))) {
                    data.action_status = "refused";
                } else {
                    workspace.activeWindow = w;
                    data.action_status = "dispatched";
                    data.verified_active = workspace.activeWindow === w;
                }
                return callDBus(request.destination, "/org/kwin_mcp/Result",
                    "org.kwin_mcp.Result", "Complete", JSON.stringify({ok:true, result:data}));
            }
            if (request.op === "activate") {
                workspace.activeWindow = w;
                data.action_status = "dispatched";
                data.verified_active = workspace.activeWindow === w;
            }
            data.window = windowInfo(w);
        }
        result = {ok:true, result:data};
    } catch (e) { result = {ok:false, error:String(e).slice(0, 2048)}; }
    callDBus(request.destination, "/org/kwin_mcp/Result", "org.kwin_mcp.Result",
             "Complete", JSON.stringify(result));
})();
"""
    )


def run_window_operation(
    op: str,
    *,
    window_id: str = "",
    env: dict[str, str],
    timeout: float = 5.0,
    require_unlocked: bool = False,
    points: list[tuple[int, int]] | None = None,
    reader: WindowReader | None = None,
    focus_guard: dict | None = None,
    inside_worker: bool = False,
) -> dict:
    """Return compositor state; never retry an activation with uncertain outcome.

    The subprocess isolates GLib and session-bus state. Its own operation and
    cleanup deadlines fit within the outer watchdog. Titles are untrusted data.
    """
    _validate(op, window_id, timeout)
    if op not in {"list", "agent_list"}:
        window_id = str(uuid.UUID(window_id.strip("{}")))
    with tempfile.TemporaryDirectory(prefix="kwin-mcp-window-") as directory:
        payload = {
            "op": op,
            "window_id": window_id,
            "timeout": timeout,
            "require_unlocked": require_unlocked or op == "agent_focus",
            "focus_guard": focus_guard,
            "points": points,
            "script_path": str(Path(directory) / "query.js"),
        }
        if reader is not None:
            return reader.read(payload, env)
        if inside_worker:
            # A one-shot AT-SPI worker already has the right session bus,
            # its own GLib context and an outer process watchdog.
            if op != "atspi_explicit_target":
                raise ValueError("Only registration checks can run inside an AT-SPI worker")
            try:
                return _result(json.dumps(_execute(payload)))
            except Exception as exc:
                raise RuntimeError("KWin registration check failed") from exc
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "kwin_mcp.windows"],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
                timeout=timeout + 2,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                "KWin operation timed out; outcome and script cleanup unknown. "
                "Inspect current state before retrying activation."
            ) from exc
    if proc.returncode:
        raise RuntimeError(f"KWin worker failed: {proc.stderr[:2048]}")
    return _result(proc.stdout)


def _result(raw: str | bytearray) -> dict:
    if len(raw) > _MAX_RESPONSE:
        raise RuntimeError("KWin response exceeds size limit")
    try:
        response = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError("KWin worker returned invalid JSON") from exc
    if not isinstance(response, dict) or type(response.get("ok")) is not bool:
        raise RuntimeError("Invalid KWin response shape")
    if not response["ok"]:
        raise RuntimeError(str(response.get("error", "KWin operation failed"))[:2048])
    result = response.get("result")
    if not isinstance(result, dict):
        raise RuntimeError("Invalid KWin result shape")
    return result


def _execute(request: dict) -> dict:
    # Import only inside the isolated worker: unit tests and callers need no GLib.
    import dbus
    import dbus.service
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    _validate(request["op"], request["window_id"], request["timeout"])
    deadline = time.monotonic() + request["timeout"]
    bus = dbus.SessionBus(private=True, mainloop=DBusGMainLoop())
    loop = GLib.MainLoop()
    response: list[dict] = []
    owner = bus.get_name_owner("org.kde.KWin")
    if request["op"] == "atspi_explicit_target":
        try:
            if bus.get_name_owner(_AX_LINK_SERVICE) != owner:
                raise RuntimeError("The accessibility broker is not owned by the compositor")
        except (dbus.DBusException, RuntimeError):
            bus.close()
            raise
    if request["op"] in {
        "atspi_target",
        "atspi_explicit_target",
        "capture_target",
        "agent_target",
        "agent_list",
        "agent_focus",
    } and (
        request.get("require_unlocked") is True
        or (
            request["op"] in {"agent_target", "agent_list"}
            and bus.name_has_owner("org.freedesktop.ScreenSaver")
        )
    ):
        try:
            locker = bus.get_name_owner("org.freedesktop.ScreenSaver")
            proxy = bus.get_object(locker, "/ScreenSaver", introspect=False)
            active = dbus.Interface(proxy, "org.freedesktop.ScreenSaver").GetActive(
                timeout=min(1.0, _remaining(deadline))
            )
            if not isinstance(active, dbus.Boolean) or bool(active):
                raise RuntimeError("Session is locked or lock status is unavailable")
        except Exception as exc:
            bus.close()
            raise RuntimeError("Refusing to inspect a locked or unverifiable live session") from exc

    class Receiver(dbus.service.Object):
        @dbus.service.method(
            _INTERFACE, in_signature="s", out_signature="", sender_keyword="sender"
        )
        def Complete(self, value: str, sender: str = "") -> None:  # noqa: N802
            if sender != owner or response:
                return
            try:
                if len(value) > _MAX_RESPONSE:
                    raise ValueError("KWin response exceeds size limit")
                response.append(json.loads(value))
            except ValueError as exc:
                response.append({"ok": False, "error": str(exc)})
            loop.quit()

    receiver = Receiver(bus, _PATH)
    name = "kwin-mcp-" + uuid.uuid4().hex
    scripting = dbus.Interface(
        bus.get_object("org.kde.KWin", "/Scripting", introspect=False), "org.kde.kwin.Scripting"
    )
    path = Path(request["script_path"])
    path.write_text(
        _script(
            request["op"],
            request["window_id"],
            bus.get_unique_name(),
            compositor_owner=str(owner),
            points=request.get("points"),
            focus_guard=request.get("focus_guard"),
        )
    )
    timer = None
    try:
        script_id = int(scripting.loadScript(str(path), name, timeout=_remaining(deadline)))
        if script_id < 0:
            raise RuntimeError("KWin refused to load transient window script")
        script = dbus.Interface(
            bus.get_object("org.kde.KWin", f"/Scripting/Script{script_id}", introspect=False),
            "org.kde.kwin.Script",
        )
        script.run(timeout=_remaining(deadline))
        timer = GLib.timeout_add(
            max(1, int(_remaining(deadline) * 1000)), lambda: (loop.quit(), True)[1]
        )
        if not response:
            loop.run()
        if not response:
            raise TimeoutError("KWin callback timed out; activation outcome unknown")
        if request["op"] in {
            "capture_target",
            "atspi_explicit_target",
            "agent_target",
            "agent_list",
        } and response[0].get("ok"):
            # This sender was already verified by the callback receiver.
            response[0]["result"]["compositor_owner"] = str(owner)
        return response[0]
    finally:
        if timer is not None:
            GLib.source_remove(timer)
        try:
            scripting.unloadScript(name, timeout=1.0)
        except Exception as exc:
            # Do not turn a completed activation into an apparent failed action.
            if response and isinstance(response[0], dict) and response[0].get("ok"):
                response[0]["result"]["cleanup_warning"] = str(exc)[:512]
        finally:
            receiver.remove_from_connection()
            bus.close()


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("KWin operation deadline exceeded; activation outcome unknown")
    return remaining


def _respond(raw: str, *, read_only: bool) -> None:
    request = {}
    try:
        request = json.loads(raw)
        if read_only and request.get("op") not in _OBSERVATIONS:
            raise ValueError("Invalid observation")
        response = _execute(request)
    except Exception as exc:
        error = str(exc)[:2048]
        if isinstance(request, dict) and request.get("op") == "activate":
            error += "; activation outcome unknown. Inspect current state before retrying."
        response = {"ok": False, "error": error}
    print(json.dumps(response), flush=True)


def main() -> None:
    if sys.argv[1:] == ["--read"]:
        while line := sys.stdin.readline(65536):
            if not line.endswith("\n"):
                return
            _respond(line, read_only=True)
    else:
        _respond(sys.stdin.read(65536), read_only=False)


if __name__ == "__main__":
    main()
