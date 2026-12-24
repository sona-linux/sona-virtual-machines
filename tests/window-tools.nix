# What tests/window-test.sh needs besides the program: keys (xdotool), a
# window manager (Marco), the accessibility bus (at-spi2-core) and a Python
# that reads it and asks libvirt, xorriso for a disc, and the small guest.
{ pkgs ? import <nixpkgs> { } }:
let
  python = pkgs.python3.withPackages (p: [ p.pygobject3 p.libvirt ]);
in
pkgs.symlinkJoin {
  name = "svm-window-test-tools";
  paths = [ pkgs.xdotool pkgs.marco pkgs.at-spi2-core pkgs.glib.out pkgs.gobject-introspection
            pkgs.xorriso python ];
  postBuild = ''
    ln -s ${import ./guest.nix { inherit pkgs; }} $out/guest
  '';
}
