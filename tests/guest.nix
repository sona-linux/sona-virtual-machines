# A very small guest for tests/window-test.py: a Linux kernel and an
# initrd whose only job is the shared folder. It mounts the share named
# "hostshare" (virtiofs), copies from-host.txt into from-guest.txt there,
# says so on the serial console, and powers the machine off.
{ pkgs ? import <nixpkgs> { } }:
let
  kernel = pkgs.linuxPackages.kernel;
  # virtio and virtiofs are modules in NixOS's kernel (compressed with xz,
  # so kmod's modprobe loads them, not busybox's).
  modules = pkgs.makeModulesClosure {
    kernel = kernel.modules or kernel;
    firmware = pkgs.emptyDirectory;
    rootModules = [ "virtio_pci" "virtiofs" ];
    allowMissing = true;
  };
  bb = "${pkgs.busybox}/bin/busybox";
  init = pkgs.writeScript "svm-test-guest-init" ''
    #!${bb} sh
    ${bb} mkdir -p /proc /sys /dev /mnt
    ${bb} mount -t proc proc /proc
    ${bb} mount -t sysfs sys /sys
    ${bb} mount -t devtmpfs dev /dev
    say() { echo "svm-guest: $*" > /dev/ttyS0; }
    for m in virtio_pci virtiofs; do
      ${pkgs.kmod}/bin/modprobe -d ${modules} "$m" || say "no module $m"
    done
    if ${bb} mount -t virtiofs hostshare /mnt; then
      { echo "the guest read:"; ${bb} cat /mnt/from-host.txt; } > /mnt/from-guest.txt
      ${bb} sync
      ${bb} umount /mnt
      say "shared folder written"
    else
      say "shared folder could not be mounted"
    fi
    ${bb} poweroff -f
  '';
  initrd = pkgs.makeInitrd {
    contents = [ { object = init; symlink = "/init"; } ];
    compressor = "gzip";
  };
in
pkgs.runCommand "svm-test-guest" { } ''
  mkdir $out
  ln -s ${kernel}/bzImage $out/bzImage
  ln -s ${initrd}/initrd $out/initrd
''
