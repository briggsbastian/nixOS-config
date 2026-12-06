# hosts/lan/elastic - Elasticsearch + Kibana for the homelab (Phase 2 of the
# "deck-driven homelab" plan in ai-docs/50-roadmap.md). A VM on playground's
# Proxmox (VM 400, 4 vCPU / 8 GB), installed with nixos-anywhere like cloud1.
{ lib, ... }:
{
  imports = [
    ./disko.nix
    ./hardware-configuration.nix
    ./elastic.nix
    ./minecraft.nix
  ];

  networking.hostName = "elastic";
  # Static, so Colmena (by IP) and the scrape config always find it.
  # Reserve 192.168.1.230 in UniFi so DHCP never hands it out.
  networking.useDHCP = false;
  networking.interfaces.ens18.ipv4.addresses = [
    {
      address = "192.168.1.230";
      prefixLength = 24;
    }
  ];
  networking.defaultGateway = "192.168.1.1";
  networking.nameservers = [
    "192.168.1.222"
    "1.1.1.1"
  ];

  boot.loader.grub = {
    enable = true;
    efiSupport = false;
  };
  zramSwap.enable = true;

  # The pinned-UID `briggs` admin (modules/users.nix). Its password hash is
  # in secrets/elastic.yaml, decrypted with this box's SSH host key. Like
  # hacktop it's the "." placeholder for now: key login works, sudo doesn't
  # (root stays with the deploy user).
  alcove.fleetUsers.passwordSopsFile = ../../../secrets/elastic.yaml;

  # Ship this box's journal to mgmt's Loki like the rest of the fleet (so the
  # thing replacing Loki is itself watched by the old stack during shadow mode).
  alcove.siemLite.agent.enable = true;

  system.stateVersion = "26.05";
}
