#!/usr/bin/env bash
# The shared folders in a real Windows guest (tests/windows-shares-test.py).
# Builds the program, then runs the test in the private test world of
# tests/private-env.sh. Long: the first run installs Windows by itself.
#
#   tests/windows-shares-test.sh WINDOWS.iso
#
# The drivers disc already downloaded by Sona Virtual Machines is used
# (read only) when it is there. The installed Windows is deleted at the
# end; SVM_WIN_KEEP=/tmp/svm-windows-keep keeps it for the next run.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
out=${SVM_TEST_RESULT:-/tmp/svm-windows-result}
nix-build "$here" -o "$out" >/dev/null
SVM_WINDOWS_ISO=$(realpath "${1:-}" 2>/dev/null || true)
export SVM_WINDOWS_ISO
export SVM_REAL_VIRTIO="${XDG_DATA_HOME:-$HOME/.local/share}/sona-virtual-machines/virtio-win.iso"
export SVM_TEST_DIR=${SVM_TEST_DIR:-/tmp/svmw} SVM_TEST_DISPLAY=${SVM_TEST_DISPLAY:-94}
qemu=$(nix-build '<nixpkgs>' -A qemu_kvm -o "$out-qemu")
export PATH="$qemu/bin:$PATH"
exec "$here/tests/private-env.sh" "$out/libexec/sona-virtual-machines/python" "$here/tests/windows-shares-test.py"
