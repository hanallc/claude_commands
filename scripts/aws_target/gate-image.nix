{ revision }:
let
  source = builtins.getFlake "github:NixOS/nixpkgs/${revision}";
  inherit (source) lib;
  system = "x86_64-linux";
  pkgs = source.legacyPackages.${system};
  packageLine = lib.findFirst (lib.hasPrefix "packages=") (throw "Missing gate packages")
    (lib.splitString "\n" (builtins.readFile ../../config/cloud_gate.conf));
  packages = lib.splitString " " (lib.removePrefix "packages=" packageLine);
  tools = lib.concatMap (package:
    lib.sort (left: right: toString left < toString right)
      (map (output: package.${output}) (package.meta.outputsToInstall or package.outputs))
  ) (map (name: pkgs.${name}) packages);
  metadata = pkgs.writeText "cpu-gate-tools.json" (builtins.toJSON { inherit revision packages; });
  profile = pkgs.runCommand "cpu-gate-tool-profile" { } ''
    mkdir -p "$out/bin"
    for path in ${lib.escapeShellArgs (lib.reverseList tools)}; do
      for tool in "$path"/bin/*; do
        if [ -x "$tool" ] && [ ! -d "$tool" ]; then
          ln -sf "$tool" "$out/bin/"
        fi
      done
    done
    {
      printf '%s\n' '<?xml version="1.0"?>' '<!DOCTYPE fontconfig SYSTEM "fonts.dtd">' '<fontconfig>'
      printf '%s\n' '  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>'
      for path in ${lib.escapeShellArgs tools}; do
        if [ -d "$path/share/fonts" ]; then
          printf '  <dir>%s/share/fonts</dir>\n' "$path"
        fi
      done
      printf '%s\n' '</fontconfig>'
    } > "$out/fonts.conf"
  '';
  guest = source.lib.nixosSystem {
    inherit system;
    modules = [
      ({ modulesPath, ... }: {
        imports = [ "${modulesPath}/virtualisation/amazon-image.nix" ];
        nixpkgs.hostPlatform = system;
        system.stateVersion = "26.05";
        networking.hostName = "cpu-gate";
        time.timeZone = "UTC";
        documentation.enable = false;
        image.modules.amazon.virtualisation.diskSize = "auto";
        environment.etc."gate-tools/profile".source = profile;
        system.extraDependencies = tools;
        services.openssh.enable = lib.mkForce false;
        services.amazon-ssm-agent.enable = lib.mkForce false;
      })
    ];
  };
in
{
  inherit profile tools;
  image = pkgs.runCommand "cpu-gate-amazon-image" { } ''
    mkdir -p "$out"
    ln -s ${guest.config.system.build.images.amazon} "$out/disk"
    ln -s ${metadata} "$out/tools.json"
  '';
}
