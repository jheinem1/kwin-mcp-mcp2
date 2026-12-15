#!/usr/bin/env bash
# Only inside a disposable Fedora Q35 VM. No inherited desktop, persistent
# permission, user service configuration or installation of a portal backend.
set -euo pipefail
umask 077
[[ $EUID != 0 && $(< /sys/class/dmi/id/product_name) == 'Standard PC (Q35'* ]]
[[ ! -v KWIN_SCREENSHOT_NO_PERMISSION_CHECKS && ! -v KWIN_WAYLAND_NO_PERMISSION_CHECKS ]]
[[ ! -v PYTHONOPTIMIZE ]]
here=$(dirname -- "$(realpath -- "$0")")

if [[ ${1:-} != --isolated ]]; then
    if [[ $(loginctl show-session self -p LockedHint --value) == yes ]]; then
        echo 'The guest login is locked. End the trial.' >&2
        exit 1
    fi
    case "${1:-}" in
        qt|gtk|electron|ladybird|races|expiry) ;;
        *) echo "Usage: $0 qt|gtk|electron|ladybird|races|expiry fresh-directory [1|1.25|dual]" >&2
           exit 2 ;;
    esac
    [[ $# == 2 || $# == 3 ]]
    [[ ${3:-1} == 1 || ( $3 == 1.25 && $1 != races && $1 != expiry ) ||
        ( $3 == dual && $1 == ladybird ) ]]
    out=$(realpath -m -- "$2")
    [[ ! -e $out && ! -L $out ]]
    unset WAYLAND_DISPLAY WAYLAND_SOCKET DISPLAY DBUS_SESSION_BUS_ADDRESS AT_SPI_BUS_ADDRESS
    unset XDG_SESSION_ID DESKTOP_STARTUP_ID XDG_ACTIVATION_TOKEN
    runtime=$(mktemp -d /tmp/kwin-mcp-conformance-XXXXXXXX)
    export XDG_RUNTIME_DIR=$runtime XDG_CONFIG_HOME=$runtime/config
    export XDG_CURRENT_DESKTOP=Conformance XDG_SESSION_TYPE=wayland
    export XDG_DESKTOP_PORTAL_DIR=$runtime/providers
    export GDK_BACKEND=wayland QT_QPA_PLATFORM=wayland QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1
    mkdir -p "$XDG_CONFIG_HOME/xdg-desktop-portal" "$XDG_DESKTOP_PORTAL_DIR"
    if [[ ${3:-1} == 1.25 ]]; then
        # --scale alone can change buffer dimensions without logical scaling.
        cat > "$XDG_CONFIG_HOME/kwinoutputconfig.json" <<'JSON'
[
  {"name":"outputs","data":[{"connectorName":"Virtual-0","scale":1.25,
    "mode":{"basic":{"height":1250,"refreshRate":60000,"width":1800},"flags":1},
    "transform":"Normal"}]},
  {"name":"setups","data":[{"lidClosed":false,"outputs":[{"enabled":true,
    "outputIndex":0,"position":{"x":0,"y":0},"priority":0,"replicationSource":""}]}]}
]
JSON
    elif [[ ${3:-1} == dual ]]; then
        cat > "$XDG_CONFIG_HOME/kwinrulesrc" <<'RULE'
[General]
count=1
rules=1

[1]
Description=Disposable second monitor
wmclass=org.ladybird.Ladybird
wmclassmatch=1
position=1550,55
positionrule=2
RULE
    fi
    printf '[preferred]\ndefault=conformance\n' > "$XDG_CONFIG_HOME/xdg-desktop-portal/portals.conf"
    cat > "$XDG_DESKTOP_PORTAL_DIR/conformance.portal" <<'PORTAL'
[portal]
DBusName=org.freedesktop.impl.portal.desktop.Conformance
Interfaces=org.freedesktop.impl.portal.RemoteDesktop;
UseIn=Conformance
PORTAL
    echo "Private runtime and service logs in $runtime"
    exec dbus-run-session -- bash "$0" --isolated "$1" "$out" "${3:-1}"
fi

shift
run=$XDG_RUNTIME_DIR
[[ $run == /tmp/kwin-mcp-conformance-???????? && ! -v WAYLAND_DISPLAY && ! -v DISPLAY ]]
[[ -O $run && ! -e $run/wayland-conformance ]]
for name in org.kde.KWin org.freedesktop.ScreenSaver org.freedesktop.portal.Desktop; do
    gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
        --method org.freedesktop.DBus.NameHasOwner "$name" | grep -q false
done
children=()
cleanup() {
    trap - EXIT
    for pid in "${children[@]}"; do kill "$pid" 2>/dev/null || true; done
    wait || :
}
trap cleanup EXIT
outputs=1
scale=$3
if [[ $scale == dual ]]; then outputs=2; scale=1; fi
/usr/bin/kwin_wayland --virtual --socket wayland-conformance --width 1440 --height 1000 \
    --scale "$scale" --output-count "$outputs" \
    >"$run/kwin.log" 2>&1 &
kwin=$!
children+=("$kwin")
export WAYLAND_DISPLAY=wayland-conformance
for _ in {1..75}; do
    if [[ -S $run/$WAYLAND_DISPLAY ]] && gdbus call --session --dest org.freedesktop.ScreenSaver \
        --object-path /ScreenSaver --method org.freedesktop.ScreenSaver.GetActive \
        2>/dev/null | grep -q false; then break; fi
    sleep 0.1
done
[[ -S $run/$WAYLAND_DISPLAY ]]
gdbus call --session --dest org.freedesktop.ScreenSaver --object-path /ScreenSaver \
    --method org.freedesktop.ScreenSaver.GetActive | grep -q false
/usr/libexec/at-spi-bus-launcher --launch-immediately >"$run/atspi.log" 2>&1 &
children+=("$!")
python -u "$here/provider.py" "$kwin" >"$run/backend.log" 2>&1 &
children+=("$!")
for _ in {1..40}; do [[ -e $run/backend-ready ]] && break; sleep 0.1; done
[[ -e $run/backend-ready ]] || { cat "$run/backend.log" >&2; exit 1; }
/usr/libexec/xdg-desktop-portal -v >"$run/portal.log" 2>&1 &
children+=("$!")
echo "$!" > "$run/portal.pid"
gdbus wait --session --timeout 8 org.freedesktop.portal.Desktop
case $1 in
    qt|gtk|electron|ladybird)
        python -u "$here/../agent_live.py" "$1" "$2" --private-test-provider \
            --scale "$scale" --outputs "$outputs" ;;
    races|expiry)
        python -u "$here/../agent_live_races.py" "$2" "$1" ;;
    *) exit 2 ;;
esac
