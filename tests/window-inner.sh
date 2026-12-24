#!/usr/bin/env bash
# Inside tests/private-env.sh (see tests/window-test.sh): the accessibility
# bus and a window manager of this test only, then tests/window-test.py.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
base=${SVM_TEST_DIR:?}
[ "$XDG_RUNTIME_DIR" = "$base/run" ] || { echo "XDG_RUNTIME_DIR is not private" >&2; exit 3; }
case "${DISPLAY:-}" in ""|:0|:0.0) echo "no private display" >&2; exit 3;; esac
export PATH="$base/stand-ins:$SVM_TOOLS/bin:$PATH"
export GI_TYPELIB_PATH="$SVM_TOOLS/lib/girepository-1.0"
# The window and the test read each other through the accessibility bus.
unset NO_AT_BRIDGE
[ "$(command -v spd-say)" = "$base/stand-ins/spd-say" ] || { echo "spd-say is not the stand-in" >&2; exit 3; }
"$SVM_TOOLS/libexec/at-spi-bus-launcher" --launch-immediately >"$base/a11y.log" 2>&1 &
bus=$!
marco --no-composite >"$base/marco.log" 2>&1 &
wm=$!
sleep 2
status=0
python3 -I "$here/window-test.py" || status=$?
kill "$wm" "$bus" 2>/dev/null || true
exit "$status"
