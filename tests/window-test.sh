#!/usr/bin/env bash
# The window test: the real window, used by its keys, the way a person
# with a screen reader uses it. It builds the program and its test tools,
# then runs tests/window-test.py in the private test world of
# tests/private-env.sh (own HOME, XDG folders, D-Bus, accessibility bus,
# libvirt session and hidden Xvfb display; spd-say and the rest are
# stand-ins that only write to a log).
#
#   tests/window-test.sh
#
# SVM_TEST_DIR (under /tmp) and SVM_TEST_DISPLAY choose the folder and
# the hidden display, as for tests/run-integration.sh.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
out=${SVM_TEST_RESULT:-/tmp/svm-window-result}
nix-build "$here" -o "$out" >/dev/null
nix-build "$here/tests/window-tools.nix" -o "$out-tools" >/dev/null
export SVM_PROGRAM="$out" SVM_TOOLS="$out-tools"
exec "$here/tests/private-env.sh" "$here/tests/window-inner.sh"
