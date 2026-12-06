# Forgejo Actions runner (Project 5) — runs the fleet's CI against the repos on
# git.mgmt.lan. Registered instance-wide, so it serves every repo.
#
# MOVED from hacktop to mgmt 2026-12-05: hacktop is Minecraft-only now. mgmt is
# also the house DNS + PKI, so CI here is fenced in:
#   - the runner AND nix-daemon (where the builds actually run) get low CPU/IO
#     weight and a hard memory cap, so a build only takes what's idle and can
#     never push mgmt into OOM;
#   - AdGuard, step-ca and nginx are made the last things the OOM killer picks.
#
# Token: `sops secrets/mgmt.yaml`, forgejo_runner_token = "TOKEN=<token>"
# (Forgejo -> Settings -> Actions -> Runners).
{ config, pkgs, ... }:

{
  # Loaded as a systemd EnvironmentFile, so the value must be `TOKEN=<token>`.
  sops.secrets.forgejo_runner_token.sopsFile = ../../../../secrets/mgmt.yaml;

  services.gitea-actions-runner = {
    package = pkgs.forgejo-runner;
    instances.mgmt = {
      enable = true;
      name = "mgmt";
      url = "https://git.mgmt.lan";
      tokenFile = config.sops.secrets.forgejo_runner_token.path;

      # Jobs run on the host (has Nix + KVM). Select with `runs-on: native` / `nix`.
      labels = [
        "native:host"
        "nix:host"
      ];

      # PATH for host jobs.
      hostPackages = with pkgs; [
        bash
        coreutils
        git
        gnused
        gnugrep
        gawk
        gnutar
        gzip
        nix
        nodejs
        cacert
        curl
        wget
        jq
      ];

      settings = {
        # Two jobs at once (was 4 on hacktop): mgmt has 6 cores and other work.
        runner.capacity = 2;
        cache.enabled = true;
      };
    };
  };

  # Fences (see header). The runner only orchestrates; builds happen in
  # nix-daemon, so that's the one that really needs the caps.
  systemd.services."gitea-runner-mgmt".serviceConfig = {
    CPUWeight = 20;
    IOWeight = 20;
    MemoryMax = "2G";
  };
  systemd.services.nix-daemon.serviceConfig = {
    CPUWeight = 20;
    IOWeight = 20;
    MemoryHigh = "5G";
    MemoryMax = "7G";
  };
  nix.settings.max-jobs = 2;
  nix.settings.cores = 4;
  systemd.services.adguardhome.serviceConfig.OOMScoreAdjust = -900;
  systemd.services.step-ca.serviceConfig.OOMScoreAdjust = -900;
  systemd.services.nginx.serviceConfig.OOMScoreAdjust = -500;

  # Let the nix daemon run NixOS VM tests on this box.
  nix.settings.system-features = [
    "nixos-test"
    "kvm"
    "big-parallel"
    "benchmark"
  ];

  # mgmt is the CA, so unlike the rest of the fleet it never imported
  # internal-ca.nix and didn't trust its own root: the runner failed with
  # "x509: certificate signed by unknown authority" against git.mgmt.lan.
  security.pki.certificateFiles = [ ../../../../modules/certs/mgmt-root.crt ];

  # Pin git.mgmt.lan to this box's LAN IP (nginx listens there), so the runner
  # doesn't depend on DNS; TLS still matches the step-ca cert.
  networking.hosts."192.168.1.222" = [ "git.mgmt.lan" ];
}
