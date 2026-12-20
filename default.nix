{ pkgs ? import <nixpkgs> {} }:
let
  lib = pkgs.lib;
  python = pkgs.python3.withPackages (p: [ p.pygobject3 p.libvirt ]);
  # Programs the window and the libvirt session service it starts use:
  # QEMU for every architecture (qemu-system-*, qemu-img), the TPM
  # emulator, virtiofsd for shared folders, passt for port forwarding,
  # virsh for the text console, xorriso to make small discs,
  # lspci-style names from hwdata.
  tools = [ pkgs.libvirt pkgs.qemu pkgs.swtpm pkgs.virtiofsd pkgs.passt pkgs.xorriso ];
  firmware = "${pkgs.OVMFFull.fd}/share/qemu/firmware:${pkgs.qemu}/share/qemu/firmware";
in pkgs.stdenvNoCC.mkDerivation {
  pname = "sona-virtual-machines";
  version = "0.2";
  src = lib.cleanSourceWith {
    src = ./.;
    filter = path: type: lib.cleanSourceFilter path type
      && !(lib.hasPrefix "result" (baseNameOf path))
      && baseNameOf path != "__pycache__";
  };
  nativeBuildInputs = [ pkgs.wrapGAppsHook3 pkgs.gobject-introspection ];
  buildInputs = [
    pkgs.gtk3 pkgs.spice-gtk pkgs.gtk-vnc pkgs.vte
    pkgs.gst_all_1.gstreamer pkgs.gst_all_1.gst-plugins-base pkgs.gst_all_1.gst-plugins-good
    python
  ];
  dontBuild = true;
  doCheck = true;
  checkPhase = ''
    ${pkgs.python3}/bin/python3 -I tests/test_machinexml.py
  '';
  installPhase = ''
    runHook preInstall
    lib=$out/lib/sona-virtual-machines
    mkdir -p $lib $out/bin $out/libexec/sona-virtual-machines
    cp -r sonavm $lib/
    cat > $out/bin/sona-virtual-machines <<EOF
    #!${python}/bin/python3
    import sys
    sys.path.insert(0, "$lib")
    from sonavm.app import main
    sys.exit(main())
    EOF
    # The same Python and libraries, for the tests in tests/.
    cat > $out/libexec/sona-virtual-machines/python <<EOF
    #!${python}/bin/python3
    import runpy, sys
    sys.path.insert(0, "$lib")
    sys.argv = sys.argv[1:]
    runpy.run_path(sys.argv[0], run_name="__main__")
    EOF
    sed -i 's/^    //' $out/bin/sona-virtual-machines $out/libexec/sona-virtual-machines/python
    chmod 755 $out/bin/sona-virtual-machines $out/libexec/sona-virtual-machines/python
    install -Dm644 sona-virtual-machines.desktop "$out/share/applications/sona-virtual-machines.desktop"
    runHook postInstall
  '';
  preFixup = ''
    gappsWrapperArgs+=(
      --prefix PATH : "${lib.makeBinPath tools}"
      --set-default SONA_VM_FIRMWARE_PATH "${firmware}"
      --set-default SONA_VM_HWDATA "${pkgs.hwdata}/share/hwdata"
    )
  '';
}
