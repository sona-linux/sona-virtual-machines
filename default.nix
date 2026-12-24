# nix-build here builds the program (tests/run-integration.sh does).
# The recipe itself is package.nix.
{ pkgs ? import <nixpkgs> { } }:
pkgs.callPackage ./package.nix { }
