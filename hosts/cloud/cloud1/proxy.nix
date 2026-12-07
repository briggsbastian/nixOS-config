# hosts/cloud/cloud1/proxy.nix
#
# Public entry point for the Minecraft server on hacktop: players connect to
# cloud1:25565 and the kernel DNATs the flow down a WireGuard tunnel to
# hacktop. The home IP is never published, no home ports open (hacktop dials
# OUT to us with keepalives), and internet noise lands on the Linode.
#
# Path: player -> enp0s3:24799 -> DNAT 10.100.0.2:25565 (hacktop over wg-mc)
#       reply <- masquerade (postrouting) so hacktop answers back through the
#       tunnel instead of trying its own default route (asymmetric = broken).
# Measured cost: home<->cloud1 is ~6-11 ms; players see ~10-25 ms extra.
#
# The public port is 24799, NOT 25565: an SRV record
# (_minecraft._tcp.play.briggsbastian.com -> port 24799) lets players still
# type the bare hostname, while the constant internet-wide scans of 25565 see
# nothing. hacktop keeps listening on 25565 (LAN players connect direct).
#
# Trade: masquerade means every player appears to the server as 10.100.0.1 -
# IP bans/whitelists are meaningless, use the username whitelist instead.
#
# Counterpart: hosts/lan/hacktop/wg-proxy.nix (the dial-out peer).
# Linode Cloud Firewall opens 51820/udp + 24799/tcp (Code/Linode terraform).
{ config, ... }:

{
  # First secret on this host: the tunnel's private key. cloud1 is scoped to
  # its own sops file only - see .sops.yaml (internet-facing box, no LAN
  # secrets).
  sops.defaultSopsFile = ../../../secrets/cloud1.yaml;
  sops.secrets.wg_private_key = { };

  networking.wireguard.interfaces.wg-mc = {
    ips = [ "10.100.0.1/24" ];
    listenPort = 51820;
    privateKeyFile = config.sops.secrets.wg_private_key.path;
    peers = [
      {
        # hacktop - carries the Minecraft DNAT traffic
        publicKey = "LnThq+lGAjbnT4cdST4cueGX1dv3icEqVZf9EwKiEH8=";
        allowedIPs = [ "10.100.0.2/32" ];
      }
      {
        # mgmt - Project 4C: node_exporter scrape, Loki shipping, Harmonia
        # cache access. Counterpart: hosts/lan/mgmt/modules/wg-cloud1.nix.
        publicKey = "XvnCJDH3VfJjIFTH6MqNcOAyAqBOnM/+l8AZISxf+C0=";
        allowedIPs = [ "10.100.0.3/32" ];
      }
    ];
  };

  # WG handshakes are silent to anyone without a valid peer key, so an open
  # 51820 leaks nothing. 25565 is NOT opened here on purpose: the DNAT in
  # prerouting rewrites those flows before they'd ever hit the input chain,
  # so the forwarded port needs no input-chain hole.
  networking.firewall.allowedUDPPorts = [ 51820 ];

  # Forwarding stays unfiltered (NixOS firewall filterForward defaults off):
  # the only route through this box is the single-peer tunnel, whose reach is
  # pinned by allowedIPs above.
  boot.kernel.sysctl."net.ipv4.ip_forward" = 1;

  networking.nftables.tables.minecraft-proxy = {
    family = "ip";
    content = ''
      chain prerouting {
        type nat hook prerouting priority dstnat; policy accept;
        iifname "enp0s3" tcp dport 24799 dnat to 10.100.0.2:25565
      }
      chain postrouting {
        type nat hook postrouting priority srcnat; policy accept;
        oifname "wg-mc" tcp dport 25565 masquerade
      }
      # Per-source-IP throttle on NEW connections into the tunnel. This is the
      # only place a per-IP limit can exist: hacktop sees every player as
      # 10.100.0.1 after the masquerade, but here (forward hook, post-DNAT)
      # the real source is still on the packet. 10 new conns/min with a
      # burst of 10 is generous for humans (a reconnect is rare) and starves
      # join-flood bots. Entries age out after a minute.
      set mc_ratelimit {
        type ipv4_addr
        flags dynamic
        timeout 1m
      }
      chain forward-limit {
        type filter hook forward priority filter; policy accept;

        # Attribution. This is the ONLY point on the estate where a player's
        # real address exists: the masquerade above rewrites it to 10.100.0.1
        # before hacktop ever sees it, so the game server can log a username
        # and nothing else. One kernel line per new connection, correlated to
        # a username by timestamp against "joined the game" on hacktop.
        #
        # This logs connection ATTEMPTS, not accepted connections - it sits
        # before the throttle deliberately, because during a flood the source
        # addresses being dropped are exactly what an investigation wants.
        #
        # The rate limit here throttles the LOGGING, not the traffic. `limit`
        # is a matcher, so once exceeded this rule simply stops matching and
        # the packet carries on to the throttle untouched. Without it a
        # connection flood would be amplified into a journald write storm and
        # a Loki ingest storm - turning a nuisance into an outage of the very
        # thing meant to observe it.
        oifname "wg-mc" tcp dport 25565 ct state new \
          limit rate 20/second burst 40 packets \
          log prefix "mc-conn " level notice

        # Unchanged throttle, now counted. Deliberately NOT logged per packet:
        # a drop storm is precisely when logging hurts most, and the attempts
        # were already recorded above. proxy-metrics.nix turns this counter
        # into minecraft_proxy_ratelimit_dropped_packets_total instead, which
        # is alertable and graphable without writing a single line.
        oifname "wg-mc" tcp dport 25565 ct state new \
          add @mc_ratelimit { ip saddr limit rate over 10/minute burst 10 packets } \
          counter drop
      }
    '';
  };

  # Public entry point for the Dragonwilds server on hacktop, down the same
  # tunnel. Deliberately a SECOND table rather than more rules in the one
  # above: proxy-metrics.nix parses `nft -j list chain ip minecraft-proxy
  # forward-limit` by name, so folding these in would either rename the table
  # out from under that scraper or leave a chain whose counters mean two
  # different games at once. Separate tables also mean a mistake here cannot
  # take the Minecraft path down. Multiple base chains may share a hook and
  # priority in nftables; both run.
  #
  # Path: player -> enp0s3:7777/udp -> DNAT 10.100.0.2:7777 (hacktop over wg-mc)
  #
  # THE PUBLIC PORT IS 7777, NOT OBSCURED, and that is a reluctant decision
  # rather than an oversight. Minecraft hides behind 24799 because an SRV
  # record (_minecraft._tcp) lets a player still type a bare hostname. There is
  # no SRV equivalent for this game: players join by address, the port is part
  # of what they type, and the Epic Online Services layer the server registers
  # with advertises the port it is bound to. So the choice was a non-default
  # port plus every player needing to get it right, or the default port plus
  # internet-wide scans finding it. The compensating control is the world
  # password (alcove.dragonwilds.worldPasswordFile) - which, unlike Minecraft,
  # is the ONLY control this server has: no whitelist, no username bans, and
  # the masquerade below makes every player 10.100.0.1 to hacktop, so IP bans
  # are as meaningless here as they are there.
  networking.nftables.tables.dragonwilds-proxy = {
    family = "ip";
    content = ''
      chain prerouting {
        type nat hook prerouting priority dstnat; policy accept;
        iifname "enp0s3" udp dport 7777 dnat to 10.100.0.2:7777
      }
      chain postrouting {
        type nat hook postrouting priority srcnat; policy accept;
        oifname "wg-mc" udp dport 7777 masquerade
      }

      # Same per-source throttle as the Minecraft chain, and the same reason
      # it can only live here: after the masquerade, hacktop sees one address
      # for everybody. UDP has no handshake, so `ct state new` here means "a
      # flow conntrack has not seen before" - one per joining client, not one
      # per packet, which is why a 10/minute budget does not touch a player
      # who is already in the world.
      set dw_ratelimit {
        type ipv4_addr
        flags dynamic
        timeout 1m
      }
      chain forward-limit {
        type filter hook forward priority filter; policy accept;

        # Attribution, exactly as in the Minecraft chain: this is the only
        # point on the estate where a player's real address still exists. The
        # rate limit throttles the LOGGING, not the traffic - `limit` is a
        # matcher, so once exceeded the rule stops matching and the packet
        # carries on untouched.
        oifname "wg-mc" udp dport 7777 ct state new \
          limit rate 20/second burst 40 packets \
          log prefix "dw-conn " level notice

        oifname "wg-mc" udp dport 7777 ct state new \
          add @dw_ratelimit { ip saddr limit rate over 10/minute burst 10 packets } \
          counter drop
      }
    '';
  };
}
