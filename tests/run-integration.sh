#!/usr/bin/env bash
# Build the program, then run tests/integration.py in the private test
# world of tests/private-env.sh (own HOME, XDG folders, D-Bus, libvirt
# session and Xvfb; no sound, no real display, no real machines).
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
out=${SVM_TEST_RESULT:-/tmp/svm-result}
nix-build "$here" -o "$out" >/dev/null
# A PipeWire of its own for the sound test (never the person's).
export SVM_PIPEWIRE=${SVM_PIPEWIRE:-$(nix-build '<nixpkgs>' -A pipewire -o "$out-pipewire" 2>/dev/null)/bin}
exec "$here/tests/private-env.sh" "$out/libexec/sona-virtual-machines/python" "$here/tests/integration.py"
