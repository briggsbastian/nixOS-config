# mgmt server - DNS filtering, reverse proxy, SIEM, monitoring
{ config, pkgs, ... }:

{
  imports = [
    ./hardware-configuration.nix
    ./modules/base.nix
    ./modules/step-ca.nix
    ./modules/adguard.nix
    ./modules/nginx.nix
    ./modules/monitoring.nix
    # ./modules/netbox.nix  # deferred until the Incus VMs are up (needs
    # secrets/mgmt.yaml's netbox_api_token_pepper set first); re-add + `sops
    # secrets/mgmt.yaml` to add that key when NetBox is actually being set up.
    ./modules/forgejo.nix
    ./modules/forgejo-runner.nix # CI, moved from hacktop 2026-12-05 (fenced: see the module)
    # ./modules/ntopng.nix  # retired 2026-12-05 (Elastic cleanup); data left on disk
    ./modules/harmonia.nix
    ./modules/netboot.nix
    # ./modules/snipe-it.nix  # retired 2026-12-05 (Elastic cleanup); data left on disk
    ./modules/backup.nix
    ./modules/newspaper.nix
    ./modules/budget-tracker.nix
    ./modules/landing-page.nix
    ./modules/wg-cloud1.nix
    ./modules/suricata.nix
  ];

  # Audit telemetry. mgmt holds every credential on the estate - step-ca's CA
  # key, the sops age key, Forgejo, the Grafana admin password - so a change to
  # who can log in, or who is in which group, matters more here than anywhere
  # else. See modules/audit.nix for why this is the kernel subsystem rather
  # than the auditd daemon, and why there is no blanket execve rule.
  alcove.audit.enable = true;

  boot.loader.grub.enable = true;
  boot.loader.grub.device = "/dev/sda";

  networking.hostName = "mgmt";
  networking.networkmanager.enable = true;
  # stop NetworkManager taking the DHCP hostname, else logs show "nixos"
  networking.networkmanager.settings.main.hostname-mode = "none";

  # This box serves DNS for the whole LAN - it must keep 192.168.1.222.
  # Preferred: add a DHCP reservation on the router. Alternatively go static:
  # networking.networkmanager.enable = lib.mkForce false;
  # networking.interfaces.eno1.ipv4.addresses = [ { address = "192.168.1.222"; prefixLength = 24; } ];
  # networking.defaultGateway = "192.168.1.1";
  # networking.nameservers = [ "127.0.0.1" "9.9.9.9" ];

  time.timeZone = "America/Los_Angeles";
  i18n.defaultLocale = "en_US.UTF-8";

  # The admin login is `briggs` (modules/users.nix, uid 1000) - the same account
  # and number as every other host. It replaces the old host-named `mgmt` user,
  # which held uid 1000 here and owned nothing but /home/mgmt. That directory is
  # left behind on purpose: NixOS does not delete home dirs, and after this
  # deploy it reads as owned by briggs (same uid). Remove it by hand once you
  # have confirmed there is nothing in it worth keeping.
  alcove.fleetUsers.passwordSopsFile = ../../../secrets/mgmt.yaml;
  users.users.briggs.extraGroups = [
    "networkmanager"
    "docker"
  ];

  # mgmt skips common.nix, so wire sops here (for the grafana password below)
  sops.age.sshKeyPaths = [ "/etc/ssh/ssh_host_ed25519_key" ];

  # central log + alerting server
  sops.secrets.grafana_admin_password = {
    sopsFile = ../../../secrets/mgmt.yaml;
    owner = "grafana";
  };
  alcove.siemLite.server = {
    enable = true;
    grafanaAdminPasswordFile = config.sops.secrets.grafana_admin_password.path;
    alertmanagerExternalUrl = "https://alerts.mgmt.lan"; # vhost in nginx.nix
    # alerts go to ntfy.mgmt.lan/homelab-alerts (subscribe a phone there)
  };

  system.stateVersion = "25.11";
}
