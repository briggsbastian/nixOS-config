# runbooks.nix
#
# Fixes the Stream Deck can run, one press + Allow each. Single source of truth,
# read by two consumers (like fleet-hosts.nix):
#   - modules/runbooks.nix                       : on each server, the `runbook`
#     user, its forced-command dispatcher and the exact sudo rules
#   - hosts/workstation/desktop/deckd.nix        : the deck's Runbooks page and
#     which Health keys offer which runbook
#
# Trust: the SSH key that can trigger these belongs to the desktop's `deckd`
# system user (deckd-gate), which the desktop session - and so Claude - can't
# read. The gate only uses it after a physical Allow on the deck. Claude can
# add or change runbooks here, but they only reach a box through a deploy, and
# only run after a press. The `runbook` user can run nothing but the
# dispatcher, and the dispatcher nothing but the scripts listed here.
#
# Each entry: label (deck key, <= ~10 chars per line), description (shown on
# the approval screen), command (bash, runs as root), and answers: Alertmanager
# label matchers (regex fullmatch) of the alerts this runbook fixes.
{
  # Public half of the deckd runbook key (generated on the desktop by
  # deckd-runbook-key.service into /var/lib/deckd/runbook_ed25519.pub).
  # null until it exists: then no host trusts anything.
  deckdKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBsLd3tqV86n10gA+7DMDp32tKe0w24udjWrNkhCMm4G deckd-runbooks@desktop";

  hosts = {
    hacktop = {
      backup-verify = {
        label = "Re-verify\nbackups";
        description = "Run minecraft-backup-verify now (checks the newest world archive on the NAS decrypts and lists). Read-only on the world.";
        command = "systemctl start minecraft-backup-verify.service; systemctl status --no-pager -n 15 minecraft-backup-verify.service";
        answers = [
          {
            alertname = "SystemdUnitFailed";
            name = "minecraft-backup-verify.service";
          }
        ];
      };
      reset-failed = {
        label = "hacktop\nreset-failed";
        description = "systemctl reset-failed on hacktop: clears units stuck in 'failed' after their cause is fixed (doesn't restart anything).";
        command = "systemctl --failed --no-legend; systemctl reset-failed";
        answers = [ ];
      };
    };
    media = {
      restart-jellyfin = {
        label = "Restart\nJellyfin";
        description = "Restart jellyfin.service on media. Kicks anyone watching. Do this after the NAS mount is healthy again.";
        command = "systemctl restart jellyfin.service; sleep 3; systemctl is-active jellyfin.service";
        answers = [ ];
      };
      reset-failed = {
        label = "media\nreset-failed";
        description = "systemctl reset-failed on media.";
        command = "systemctl --failed --no-legend; systemctl reset-failed";
        answers = [ ];
      };
    };
    mgmt = {
      fix-placeholder-certs = {
        label = "Fix\ncerts";
        description = "Re-issue any *.mgmt.lan cert still on NixOS's minica placeholder, reload nginx, then check nginx actually serves the on-disk cert for every vhost and restart it (a ~1s blip) if not.";
        command = ''
          for f in /var/lib/acme/*/fullchain.pem; do
            d=$(dirname "$f"); c=$(basename "$d")
            iss=$(openssl x509 -in "$f" -noout -issuer 2>&1)
            echo "$c: $iss"
            case "$iss" in
              *minica*)
                echo "  -> re-issuing $c"
                rm -rf "/var/lib/acme/.lego/$c"/*/
                rm -f "$d/acme-success"
                systemctl start "acme-order-renew-$c.service" || echo "  order failed for $c"
                ;;
            esac
          done
          systemctl reload nginx.service
          sleep 2
          # A reload has been seen NOT to swap a cert nginx loaded at startup
          # (kibana, 2026-12-05). So compare what nginx serves with what's on
          # disk, and restart if any differ.
          stale=0
          conf=$(tr '\0' ' ' < /proc/$(systemctl show -p MainPID --value nginx.service)/cmdline | grep -o '/nix/store/[^ ]*nginx.conf')
          for f in /var/lib/acme/*.mgmt.lan/fullchain.pem /var/lib/acme/mgmt.lan/fullchain.pem; do
            c=$(basename "$(dirname "$f")")
            # Retired vhosts keep their cert dirs; skip what nginx doesn't serve.
            grep -q "server_name $c " "$conf" || continue
            disk=$(openssl x509 -in "$f" -noout -fingerprint -sha256)
            served=$(echo | openssl s_client -connect 127.0.0.1:443 -servername "$c" 2>/dev/null | openssl x509 -noout -fingerprint -sha256 2>/dev/null)
            if [ "$disk" != "$served" ]; then echo "STALE: nginx serves an old cert for $c"; stale=1; fi
          done
          if [ "$stale" = 1 ]; then
            echo "== nginx error log (why the reload didn't take)"
            tail -n 20 /var/log/nginx/error.log 2>/dev/null || journalctl -u nginx -n 20 --no-pager
            echo "== restarting nginx"
            systemctl restart nginx.service && systemctl is-active nginx.service
          else
            echo "nginx serves the on-disk cert for every vhost"
          fi
        '';
        answers = [
          { alertname = "TlsProbeDown"; }
        ];
      };
      fire-test-alert = {
        label = "Fire test\nalert";
        description = "Writes one DECK-ALERT-TEST line to mgmt's journal. Kibana's DeckAlertTest rule should fire within ~2 min and show up on the Health page (mgmt key + Inbox) and in ntfy, then clear by itself after ~5 min.";
        command = "logger -t deck-alert-test 'DECK-ALERT-TEST fired from the Stream Deck'; echo written";
        answers = [ ];
      };
      tls-debug = {
        label = "TLS\ndebug";
        description = "Read-only: for kibana.mgmt.lan, show the cert files on disk, what nginx's loaded config points at, and what a local handshake actually returns.";
        command = ''
          d=/var/lib/acme/kibana.mgmt.lan
          ls -la "$d"
          for f in "$d"/fullchain.pem "$d"/cert.pem; do
            echo "== $f"; openssl x509 -in "$f" -noout -subject -issuer -enddate -fingerprint -sha256
          done
          echo "== nginx -T (kibana)"
          nginx_bin=$(readlink -f /proc/$(systemctl show -p MainPID --value nginx.service)/exe)
          conf=$(tr '\0' ' ' < /proc/$(systemctl show -p MainPID --value nginx.service)/cmdline)
          echo "master: $conf"
          grep -n "kibana\|ssl_certificate " $(echo "$conf" | grep -o '/nix/store/[^ ]*nginx.conf') | grep -A2 -B2 kibana | head -20
          echo "== local handshake"
          echo | openssl s_client -connect 127.0.0.1:443 -servername kibana.mgmt.lan 2>/dev/null | openssl x509 -noout -subject -issuer -fingerprint -sha256
        '';
        answers = [ ];
      };
      reload-nginx = {
        label = "Reload\nnginx";
        description = "systemctl reload nginx on mgmt: picks up renewed or newly issued *.mgmt.lan certs (a new vhost's first cert can race the restart and leave the placeholder loaded). No downtime.";
        command = "systemctl reload nginx.service && systemctl is-active nginx.service";
        answers = [
          { alertname = "TlsProbeDown"; }
        ];
      };
      reset-failed = {
        label = "mgmt\nreset-failed";
        description = "systemctl reset-failed on mgmt (the house DNS/PKI box). Clears 'failed' state only.";
        command = "systemctl --failed --no-legend; systemctl reset-failed";
        answers = [ ];
      };
    };
  };
}
