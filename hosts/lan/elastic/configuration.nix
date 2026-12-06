# hosts/lan/elastic - Elasticsearch + Kibana for the homelab (Phase 2 of the
# "deck-driven homelab" plan in ai-docs/50-roadmap.md). A VM on playground's
# Proxmox (VM 400, 4 vCPU / 8 GB), installed with nixos-anywhere like cloud1.
{ lib, ... }:
{
  imports = [
    ./disko.nix
    ./hardware-configuration.nix
    ./elastic.nix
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

  # Like media: no `briggs` account yet. A sops file needs this host's SSH host
  # key, which only exists after the install; add it then (secrets/elastic.yaml
  # + a .sops.yaml rule) and drop this line. Deploys use the `deploy` user.
  alcove.fleetUsers.enable = false;

  # Ship this box's journal to mgmt's Loki like the rest of the fleet (so the
  # thing replacing Loki is itself watched by the old stack during shadow mode).
  alcove.siemLite.agent.enable = true;

  system.stateVersion = "26.05";
}
