# Sona Virtual Machines, for Nix: pkgs.callPackage ./package.nix { }
# Sona builds it from here (Sona's flake.nix, sonaApps); default.nix and
# flake.nix build the same.
{ lib, stdenvNoCC, python3, wrapGAppsHook3, gobject-introspection
, gtk3, spice-gtk, gtk-vnc, vte, gst_all_1
, libvirt, qemu, swtpm, virtiofsd, passt, xorriso, OVMFFull, hwdata }:

let
  python = python3.withPackages (p: [ p.pygobject3 p.libvirt ]);
  # Programs the window and the libvirt session service it starts use:
  # QEMU for every architecture (qemu-system-*, qemu-img), the TPM
  # emulator, virtiofsd for shared folders, passt for the network,
  # virsh for the text console, xorriso to make small discs.
  tools = [ libvirt qemu swtpm virtiofsd passt xorriso ];
  # UEFI with and without Secure Boot (Microsoft's keys, for Windows 11),
  # and QEMU's own firmware for the other kinds of processor.
  firmware = "${OVMFFull.fd}/share/qemu/firmware:${qemu}/share/qemu/firmware";
in
stdenvNoCC.mkDerivation {
  pname = "sona-virtual-machines";
  version = "0.2";
  src = lib.cleanSourceWith {
    src = ./.;
    filter = path: type: lib.cleanSourceFilter path type
      && !(lib.hasPrefix "result" (baseNameOf path))
      && baseNameOf path != "__pycache__";
  };
  nativeBuildInputs = [ wrapGAppsHook3 gobject-introspection ];
  buildInputs = [
    gtk3 spice-gtk gtk-vnc vte
    gst_all_1.gstreamer gst_all_1.gst-plugins-base gst_all_1.gst-plugins-good
    python
  ];
  dontBuild = true;
  doCheck = true;
  checkPhase = ''
    runHook preCheck
    ${python3}/bin/python3 -I tests/test_machinexml.py
    ${python3}/bin/python3 -I tests/test_winshares.py
    ${python3}/bin/python3 -I tests/test_firstsetup.py
    ${python3}/bin/python3 -I tests/test_usb.py
    runHook postCheck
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
    install -Dm644 LICENSE "$out/share/licenses/sona-virtual-machines/LICENSE"
    install -Dm644 README.txt "$out/share/doc/sona-virtual-machines/README.txt"
    runHook postInstall
  '';
  preFixup = ''
    gappsWrapperArgs+=(
      --prefix PATH : "${lib.makeBinPath tools}"
      --set-default SONA_VM_FIRMWARE_PATH "${firmware}"
      --set-default SONA_VM_HWDATA "${hwdata}/share/hwdata"
    )
  '';

  meta = {
    description = "QEMU and KVM virtual machines by keyboard and screen reader";
    homepage = "https://github.com/sona-linux/sona-virtual-machines";
    license = lib.licenses.gpl3Plus;
    mainProgram = "sona-virtual-machines";
    platforms = lib.platforms.linux;
  };
}
