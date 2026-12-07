# tests/minecraft-swap.nix
#
# hacktop hosts two modpack servers and must run exactly one at a time. Every
# guarantee that makes that safe fails SILENTLY if it regresses, which is why
# this test exists rather than a note in MAINTENANCE.md:
#
#   - Mutual exclusion. If `Conflicts=` stops holding, two servers come up with
#     12 GB of pre-touched heap each on a box with no swap and a CI runner
#     sharing it. Nothing errors; the OOM killer picks a victim, possibly sshd.
#   - Flip durability. If the state file stops being honoured, a reboot quietly
#     reverts to the other pack - and players land in the wrong world.
#   - Backup follow-through. If the archive prefix stops tracking the active
#     server, the nightly job files one pack's world under the other's name, or
#     keeps backing up the parked world. Both look like a healthy green job
#     right up until the restore.
#   - Deliberate shutdown. If `<alias>-down` does not stick, the nightly
#     restart or the next boot resurrects a server someone parked on purpose.
#
# Like tests/minecraft-console.nix, this stands up FAKE servers - a `while read`
# loop wired with the same unit and socket options nix-minecraft generates -
# rather than booting 433 mods in a VM. The switch mechanism never looks at what
# is behind the unit, so the fakes exercise every line of it.
{ pkgs, ... }:

let
  # One definition, instantiated per fake server, so the two cannot drift apart
  # and accidentally make the test pass for the wrong reason.
  fakeServer = name: {
    sockets."minecraft-server-${name}" = {
      # No wantedBy: both real servers set autoStart = false, and having
      # systemd start them at boot is exactly the behaviour under test.
      requires = [ "minecraft-server-${name}.service" ];
      partOf = [ "minecraft-server-${name}.service" ];
      socketConfig = {
        ListenFIFO = "/run/minecraft/${name}.stdin";
        SocketMode = "0660";
        SocketUser = "minecraft";
        SocketGroup = "minecraft";
        RemoveOnStop = true;
        FlushPending = true;
      };
    };

    services."minecraft-server-${name}" = {
      requires = [ "minecraft-server-${name}.socket" ];
      after = [ "minecraft-server-${name}.socket" ];
      serviceConfig = {
        Type = "simple";
        StandardInput = "socket";
        StandardOutput = "journal";
        StandardError = "journal";
        User = "minecraft";
        Group = "minecraft";
        RuntimeDirectory = "minecraft";
        RuntimeDirectoryPreserve = "yes";
        # Mirrors nix-minecraft. A Conflicts-driven stop is an ordinary clean
        # stop, so this must NOT bring the server back - if it did, a swap
        # would leave both running, which is the headline thing under test.
        Restart = "always";
      };
      script = ''
        echo 'Done (0.1s)! For help, type "help"'
        while read -r line; do
          case "$line" in
            'save-off')        echo 'Automatic saving is now disabled' ;;
            'save-on')         echo 'Automatic saving is now enabled' ;;
            'save-all flush')  echo 'Saving the game (this may take a moment!)'; echo 'Saved the game' ;;
            *)                 echo "Unknown command: $line" ;;
          esac
        done
      '';
    };
  };
in
pkgs.testers.runNixOSTest {
  name = "minecraft-swap";

  nodes.machine =
    { lib, ... }:
    {
      imports = [
        ../modules/config-revision.nix
        ../hosts/lan/hacktop/minecraft-active.nix
        ../hosts/lan/hacktop/mc-console.nix
        ../hosts/lan/hacktop/minecraft-backup.nix
        ../hosts/lan/hacktop/minecraft-restart.nix
      ];

      # The real thing from hosts/lan/hacktop/configuration.nix.
      alcove.minecraft = {
        servers = {
          atmons = "atmons";
          aero = "atm10aero";
        };
        default = "atmons";

        # What hosts/lan/hacktop/dragonwilds.nix sets. The Dragonwilds MODULE
        # is deliberately not imported here - it would drag steamcmd, an FHS
        # runtime and a 5.5 GB runtime download into a VM test. What needs
        # guarding is the switch contract, and that is indifferent to what is
        # behind the unit; the fake below is the same trick the two fake
        # Minecraft servers already use.
        exclusiveUnits = [ "dragonwilds.service" ];
        standDownFiles = [ "/var/lib/dragonwilds/autostart" ];
      };

      # Stand-in for the Dragonwilds server and its boot unit. Between them
      # they reproduce the only two things the cross-game contract relies on:
      # a long-running service that Conflicts= can stop, and a boot unit that
      # reads an autostart file and would start it again.
      systemd.tmpfiles.rules = [
        "d /var/lib/dragonwilds 0755 root root - -"
        "f /var/lib/dragonwilds/autostart 0644 root root - no"
      ];

      # Same mkVMOverride reasoning as tests/minecraft-console.nix: the qemu-vm
      # module applies priority 10 to `fileSystems`, outranking mkForce, so only
      # `virtualisation.fileSystems` can put a real mount at this path.
      virtualisation.fileSystems."/mnt/nas" = {
        device = "tmpfs";
        fsType = "tmpfs";
        options = [ "size=256m" ];
      };

      # Driven directly by the test; keep the timers out of the way.
      systemd.timers.minecraft-backup.wantedBy = lib.mkForce [ ];
      systemd.timers.minecraft-backup-verify.wantedBy = lib.mkForce [ ];
      systemd.timers.minecraft-restart.wantedBy = lib.mkForce [ ];

      # The backup encrypts to the host SSH key as a second recipient and the
      # verify job decrypts with it; sshd's preStart generates that keypair.
      services.openssh.enable = true;
      environment.systemPackages = [ pkgs.age ];

      users.groups.minecraft = { };
      users.users.minecraft = {
        isSystemUser = true;
        group = "minecraft";
      };

      systemd.sockets = (fakeServer "atmons").sockets // (fakeServer "atm10aero").sockets;
      systemd.services =
        (fakeServer "atmons").services
        // (fakeServer "atm10aero").services
        // {
          # No wantedBy, exactly like the real one: dragonwilds-active decides.
          dragonwilds = {
            description = "fake Dragonwilds server";
            serviceConfig.Type = "simple";
            # Mirrors the real unit. on-failure rather than always, but a
            # Conflicts-driven stop is a clean stop either way - and if that ever
            # stopped being true, this is where it would show up.
            serviceConfig.Restart = "on-failure";
            script = "while true; do sleep 86400; done";
          };

          dragonwilds-active = {
            description = "fake Dragonwilds boot unit";
            wantedBy = [ "multi-user.target" ];
            serviceConfig = {
              Type = "oneshot";
              RemainAfterExit = true;
            };
            script = ''
              autostart=no
              if [ -r /var/lib/dragonwilds/autostart ]; then
                autostart=$(tr -d '[:space:]' < /var/lib/dragonwilds/autostart)
              fi
              [ "$autostart" = yes ] || exit 0
              systemctl start dragonwilds.service
            '';
          };
        };
    };

  testScript = ''
    def running(unit):
        return machine.succeed(f"systemctl is-active {unit}.service || true").strip()

    def assert_only(up, down):
        assert running(f"minecraft-server-{up}") == "active", \
            f"expected {up} to be active, got {running(f'minecraft-server-{up}')}"
        assert running(f"minecraft-server-{down}") != "active", \
            f"{down} is ALSO active - mutual exclusion has regressed"

    machine.start()
    machine.wait_for_unit("multi-user.target")
    machine.wait_for_unit("mnt-nas.mount")

    with subtest("a fresh host boots the declared default"):
        machine.wait_for_unit("minecraft-active.service")
        machine.wait_for_unit("minecraft-server-atmons.service")
        assert machine.succeed("mc-active").strip() == "atmons"
        assert_only("atmons", "atm10aero")

    with subtest("aero-up swaps, and Conflicts= stops the other"):
        machine.succeed("aero-up")
        machine.wait_for_unit("minecraft-server-atm10aero.service")
        assert_only("atm10aero", "atmons")
        assert machine.succeed("mc-active").strip() == "atm10aero"
        assert machine.succeed("cat /var/lib/minecraft/active").strip() == "atm10aero"
        assert machine.succeed("cat /var/lib/minecraft/autostart").strip() == "yes"

        # Restart=always must not resurrect the conflicted-out server. Give it
        # a moment to do the wrong thing before believing it did not.
        machine.sleep(5)
        assert_only("atm10aero", "atmons")

    with subtest("exclusion holds even when the helper is bypassed"):
        # Someone typing systemctl by hand must not be able to land two heaps.
        machine.succeed("systemctl start minecraft-server-atmons.socket")
        machine.succeed("systemctl start minecraft-server-atmons.service")
        machine.wait_for_unit("minecraft-server-atmons.service")
        machine.sleep(5)
        assert_only("atmons", "atm10aero")
        # Put the flip back where the next subtest expects it.
        machine.succeed("aero-up")
        machine.wait_for_unit("minecraft-server-atm10aero.service")

    with subtest("the backup follows the active server"):
        for name in ("atmons", "atm10aero"):
            machine.succeed(f"mkdir -p /srv/minecraft/{name}/world/region")
            machine.succeed(f"echo LEVEL_{name} > /srv/minecraft/{name}/world/level.dat")
            machine.succeed(f"chown -R minecraft:minecraft /srv/minecraft/{name}")

        machine.succeed("systemctl start minecraft-backup.service")
        # The archive must be filed under the ACTIVE pack's prefix...
        machine.succeed("ls /mnt/nas/_backups/minecraft/atm10aero-world-*.tar.age")
        # ...and the parked pack must not have collected one.
        machine.fail("ls /mnt/nas/_backups/minecraft/atmons-world-*.tar.age")

        # And it must contain the active world, not the parked one.
        machine.succeed(
            "age -d -i /etc/ssh/ssh_host_ed25519_key "
            "$(ls -1t /mnt/nas/_backups/minecraft/atm10aero-world-*.tar.age | head -1) "
            "| tar -tf - > /tmp/listing"
        )
        machine.succeed("grep -q 'atm10aero/world/level.dat' /tmp/listing")
        machine.fail("grep -q 'atmons/world/level.dat' /tmp/listing")

        # The verify job keys off the same prefix; if it drifted it would
        # either find nothing or bless the wrong world.
        machine.succeed("systemctl start minecraft-backup-verify.service")

    with subtest("mc-console targets the active server, and -s the parked one"):
        machine.succeed("mc-console up")
        machine.succeed("mc-console send 'say hello'")
        # The parked server is genuinely down, so this must refuse rather than
        # create a regular file where its FIFO belongs.
        machine.fail("mc-console -s atmons up")
        machine.fail("mc-console -s atmons send 'say nope'")
        machine.fail("test -e /run/minecraft/atmons.stdin")

    with subtest("a flip survives a reboot"):
        machine.shutdown()
        machine.start()
        machine.wait_for_unit("multi-user.target")
        machine.wait_for_unit("minecraft-server-atm10aero.service")
        assert machine.succeed("mc-active").strip() == "atm10aero"
        assert_only("atm10aero", "atmons")

    with subtest("aero-down stays down across a reboot"):
        machine.succeed("aero-down")
        assert running("minecraft-server-atm10aero") != "active"
        assert machine.succeed("cat /var/lib/minecraft/autostart").strip() == "no"
        # `active` is deliberately NOT cleared - the world still belongs to
        # this pack and the backup must still be able to find it.
        assert machine.succeed("mc-active").strip() == "atm10aero"

        machine.shutdown()
        machine.start()
        machine.wait_for_unit("multi-user.target")
        machine.wait_for_unit("minecraft-active.service")
        machine.sleep(5)
        assert running("minecraft-server-atm10aero") != "active", \
            "a deliberately stopped server came back after a reboot"
        assert running("minecraft-server-atmons") != "active", \
            "autostart=no must not start the OTHER server either"

    with subtest("the nightly restart leaves a parked server alone"):
        # `systemctl restart` starts a stopped unit, so without the guard in
        # minecraft-restart.nix the timer would resurrect it.
        machine.succeed("systemctl start minecraft-restart.service")
        assert running("minecraft-server-atm10aero") != "active", \
            "the nightly restart resurrected a deliberately stopped server"

    with subtest("atmons-up brings the other pack back and re-arms autostart"):
        machine.succeed("atmons-up")
        machine.wait_for_unit("minecraft-server-atmons.service")
        assert_only("atmons", "atm10aero")
        assert machine.succeed("cat /var/lib/minecraft/autostart").strip() == "yes"
        assert machine.succeed("mc-active").strip() == "atmons"

    with subtest("a Minecraft pack and Dragonwilds cannot both be up"):
        # The RAM arithmetic that makes the two packs exclusive is about the
        # box, not about Minecraft: ~8-12 GB either way, 31 GiB total, no swap,
        # CI peaking near 9 GB alongside. A third game server that is merely
        # conventionally exclusive is the same OOM lottery.
        machine.succeed("systemctl start dragonwilds.service")
        machine.wait_for_unit("dragonwilds.service")
        machine.sleep(5)
        assert running("minecraft-server-atmons") != "active", \
            "Dragonwilds started while a Minecraft pack was still up"

        # ...and the reverse direction, which is the one systemd only gives
        # you implicitly. If the implicit reverse Conflicts ever stopped being
        # generated, this is what catches it.
        machine.succeed("atmons-up")
        machine.wait_for_unit("minecraft-server-atmons.service")
        machine.sleep(5)
        assert running("dragonwilds") != "active", \
            "a Minecraft pack started while Dragonwilds was still up"

    with subtest("starting a pack parks Dragonwilds for the NEXT boot too"):
        # Conflicts= stops what is running now and says nothing about boot.
        # Two autostart files reading "yes" is two servers racing for the same
        # RAM with the OOM killer as tiebreak, so `<alias>-up` writes "no" into
        # the other game's file. atmons-up ran just above.
        assert machine.succeed("cat /var/lib/dragonwilds/autostart").strip() == "no"
        assert machine.succeed("cat /var/lib/minecraft/autostart").strip() == "yes"

        machine.shutdown()
        machine.start()
        machine.wait_for_unit("multi-user.target")
        machine.wait_for_unit("minecraft-server-atmons.service")
        machine.wait_for_unit("dragonwilds-active.service")
        machine.sleep(5)
        assert running("dragonwilds") != "active", \
            "Dragonwilds came up alongside a Minecraft pack after a reboot"
        assert_only("atmons", "atm10aero")
  '';
}
