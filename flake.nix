{
  description = "Sona Virtual Machines: QEMU and KVM virtual machines by keyboard and screen reader";

  # The NixOS release Sona uses.
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
    in {
      packages.${system} = rec {
        sona-virtual-machines = pkgs.callPackage ./package.nix { };
        default = sona-virtual-machines;
      };
      apps.${system}.default = {
        type = "app";
        program = "${self.packages.${system}.default}/bin/sona-virtual-machines";
      };
      overlays.default = final: prev: {
        sona-virtual-machines = final.callPackage ./package.nix { };
      };
    };
}
