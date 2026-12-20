{ pkgs ? import <nixpkgs> {} }:
let
  python = pkgs.python3.withPackages (p: [ p.pygobject3 p.libvirt ]);
in pkgs.stdenvNoCC.mkDerivation {
  pname = "sona-virtual-machines";
  version = "0.1";
  src = ./.;
  nativeBuildInputs = [ pkgs.wrapGAppsHook3 pkgs.gobject-introspection ];
  buildInputs = [ pkgs.gtk3 pkgs.spice-gtk pkgs.gst_all_1.gstreamer pkgs.gst_all_1.gst-plugins-base pkgs.gst_all_1.gst-plugins-good python ];
  dontBuild = true;
  installPhase = ''
    install -Dm755 vm_window.py "$out/bin/sona-virtual-machines"
    substituteInPlace "$out/bin/sona-virtual-machines" \
      --replace-fail "/usr/bin/env python3" "${python}/bin/python3" \
      --replace-fail "@qemu@" "${pkgs.qemu_kvm}/bin/qemu-system-x86_64" \
      --replace-fail "@qemu-img@" "${pkgs.qemu_kvm}/bin/qemu-img"
    install -Dm644 sona-virtual-machines.desktop "$out/share/applications/sona-virtual-machines.desktop"
  '';
  preFixup = ''
    gappsWrapperArgs+=(--prefix PATH : "${pkgs.lib.makeBinPath [ pkgs.libvirt pkgs.qemu_kvm ]}")
  '';
}
