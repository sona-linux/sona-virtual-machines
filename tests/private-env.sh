#!/usr/bin/env bash
# Run a command in a private test world, never the person's own:
# own HOME and XDG folders, own D-Bus session, own libvirt session
# daemon (started on first use, its socket under the private
# XDG_RUNTIME_DIR), own hidden Xvfb display, no sound, no system bus.
# Afterwards only the process numbers this script started are stopped.
#
#   tests/private-env.sh PROGRAM [ARGS...]
#
# SVM_TEST_DIR picks the folder (default /tmp/svmt, kept short because a
# socket path may be 108 characters at most). SVM_TEST_DISPLAY picks the
# hidden display number (default 93). At the end the folder, with the
# test machines and their disks, is deleted to give the space back;
# SVM_KEEP_TEST_DIR=1 keeps it to look into after a failure.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
base=${SVM_TEST_DIR:-/tmp/svmt}
display=":${SVM_TEST_DISPLAY:-93}"
case "$base" in /tmp/?*) ;; *) echo "SVM_TEST_DIR must be under /tmp" >&2; exit 2;; esac
if [ "$display" = ":0" ]; then echo "Never :0" >&2; exit 2; fi

if [ -z "${SVM_INNER:-}" ]; then
  # The previous run's daemons must be gone before the folder is reused.
  for pidfile in "$base"/run/libvirt/*.pid; do
    [ -e "$pidfile" ] || continue
    pid=$(cat "$pidfile")
    if [ -r "/proc/$pid/environ" ] && tr '\0' '\n' < "/proc/$pid/environ" | grep -qx "XDG_RUNTIME_DIR=$base/run"; then
      kill "$pid" 2>/dev/null || true
    fi
  done
  rm -rf "$base"
  mkdir -p "$base"/{run,home,config,data,cache,state,stand-ins,work}
  chmod 700 "$base"/run "$base"
  for name in spd-say paplay pactl linda sona-reader sudo pkexec systemctl loginctl xdg-open; do
    printf '#!/bin/sh\necho "$(date +%%T) %s $*" >> "%s/stand-ins.log"\n' "$name" "$base" > "$base/stand-ins/$name"
    chmod 755 "$base/stand-ins/$name"
  done
  export SVM_INNER=1
  status=0
  env -u DISPLAY -u WAYLAND_DISPLAY -u DBUS_SESSION_BUS_ADDRESS \
    -u SESSION_MANAGER -u XAUTHORITY -u LIBVIRT_DEFAULT_URI \
    HOME="$base/home" XDG_RUNTIME_DIR="$base/run" \
    XDG_CONFIG_HOME="$base/config" XDG_DATA_HOME="$base/data" \
    XDG_CACHE_HOME="$base/cache" XDG_STATE_HOME="$base/state" \
    PATH="$base/stand-ins:$PATH" \
    DBUS_SYSTEM_BUS_ADDRESS="unix:path=$base/run/no-system-bus" \
    PULSE_SERVER="unix:/nonexistent" GSETTINGS_BACKEND=memory \
    GIO_USE_VFS=local NO_AT_BRIDGE=1 SVM_TEST_DIR="$base" \
    dbus-run-session -- "$here/private-env.sh" "$@" || status=$?
  # The inner part stopped every process of the test world; only then is
  # its folder deleted (never while a daemon of it still runs).
  if [ -z "${SVM_KEEP_TEST_DIR:-}" ]; then
    busy=""
    for dir in /proc/[0-9]*; do
      { tr '\0' '\n' < "$dir/environ" | grep -q "^XDG_RUNTIME_DIR=$base/"; } 2>/dev/null && busy=1
      { tr '\0' '\n' < "$dir/cmdline" | grep -q "^[^ ]*$base/"; } 2>/dev/null && busy=1
    done
    if [ -n "$busy" ]; then
      echo "Kept $base: a process of the test world still runs" >&2
    else
      chmod -R u+w "$base" 2>/dev/null || true
      rm -rf "$base"
    fi
  fi
  exit "$status"
fi

# Inside the private D-Bus session. Prove the world is private first.
[ "$XDG_RUNTIME_DIR" = "$base/run" ] || { echo "XDG_RUNTIME_DIR is not private" >&2; exit 3; }
[ "$HOME" = "$base/home" ] || { echo "HOME is not private" >&2; exit 3; }
case "${DBUS_SESSION_BUS_ADDRESS:-}" in
  *"/run/user/"*) echo "D-Bus session is the real one" >&2; exit 3;;
esac
for name in spd-say linda sudo; do
  [ "$(command -v "$name")" = "$base/stand-ins/$name" ] || { echo "stand-in $name not first" >&2; exit 3; }
done

Xvfb "$display" -screen 0 1280x800x24 -nolisten tcp >"$base/xvfb.log" 2>&1 &
xvfb=$!
# Ours: a process whose environment or command line points into the
# private folder. Only this test can have such a process. libvirt starts
# QEMU with a cleaned environment, so QEMU is known by its command line.
ours() {
  # The session bus belongs to dbus-run-session, which stops it itself.
  [ "$(awk '{print $4}' "/proc/$1/stat" 2>/dev/null)" = "$PPID" ] && return 1
  { tr '\0' '\n' < "/proc/$1/environ" | grep -q "^XDG_RUNTIME_DIR=$base/"; } 2>/dev/null && return 0
  { tr '\0' '\n' < "/proc/$1/cmdline" | grep -q "$base/"; } 2>/dev/null && return 0
  return 1
}
cleanup() {
  status=$?
  for pidfile in "$base"/run/libvirt/qemu/*.pid "$base"/run/libvirt/*.pid; do
    [ -e "$pidfile" ] || continue
    pid=$(cat "$pidfile" 2>/dev/null || true)
    [ -n "$pid" ] || continue
    if ours "$pid"; then kill "$pid" 2>/dev/null || true; fi
  done
  kill "$xvfb" 2>/dev/null || true
  wait "$xvfb" 2>/dev/null || true
  sleep 1
  left=""
  for dir in /proc/[0-9]*; do
    pid=${dir#/proc/}
    case "$pid" in "$$"|"$PPID"|"$BASHPID") continue;; esac
    if ours "$pid"; then left="$left $pid($(cat "$dir/comm" 2>/dev/null))"; kill "$pid" 2>/dev/null || true; fi
  done
  if [ -n "$left" ]; then
    echo "Stopped leftover test processes:$left" >&2
    sleep 2
    for dir in /proc/[0-9]*; do
      pid=${dir#/proc/}
      case "$pid" in "$$"|"$PPID"|"$BASHPID") continue;; esac
      if ours "$pid"; then echo "STILL RUNNING: $pid $(cat "$dir/comm" 2>/dev/null)" >&2; kill -9 "$pid" 2>/dev/null || true; fi
    done
  fi
  exit $status
}
trap cleanup EXIT
export DISPLAY="$display"
for _ in $(seq 50); do
  if xdpyinfo >/dev/null 2>&1 || xprop -root >/dev/null 2>&1; then break; fi
  sleep 0.1
done
"$@"
