{
  config,
  lib,
  pkgs,
  ...
}:

with lib;

let
  cfg = config.flyingcircus;
  fclib = config.fclib;

  ipmi_interface = cfg.enc.parameters.interfaces.ipmi;
  ipmi_v4_network_cidr = head (filter fclib.isIp4 (attrNames ipmi_interface.networks));

  ipmi_addr = head ipmi_interface.networks.${ipmi_v4_network_cidr};
  ipmi_netmask = fclib.netmaskFromCIDR ipmi_v4_network_cidr;
  ipmi_gw = ipmi_interface.gateways.${ipmi_v4_network_cidr};

  # The IPMI device is not necessarily available yet when this unit runs during
  # boot (PL-133838). Retry with exponential backoff (5s, 10s, 20s, 40s, then
  # 60s) for about an hour.
  #
  # A BMC that the kernel has already found can still be unresponsive for
  # minutes. ipmitool then blocks in the KCS driver and systemd kills the unit
  # after TimeoutStartSec without any hint about the failing step, so bound
  # every ipmitool call and log the step before running it.
  ipmi_configure_attempts = 60;
  ipmi_configure_retry_delay = 5;
  ipmi_configure_retry_steps = 4;
  ipmi_configure_retry_max_delay = 60;
  ipmi_configure_command_timeout = 5;
  # Worst case: 9 calls with a 5s timeout plus 6s of sleeps between them.
  ipmi_configure_attempt_timeout = 90;
  ipmi_configure_retry_window = 3600;

  ipmi_step = step: cmd: ''
    echo "ipmi-step: ${step}"
    ${pkgs.coreutils}/bin/timeout ${toString ipmi_configure_command_timeout} ipmitool ${cmd}
  '';

in
{

  options = {
    flyingcircus.ipmi = {
      enable = mkOption {
        default = false;
        description = "Manage the IPMI controller.";
        type = types.bool;
      };
      watchdogTimeout = mkOption {
        default = 300;
        description = "Watchdog timeout (0 = off)";
        type = types.int;
      };
      check_additional_options = mkOption {
        default = "";
        description = "Additional options to pass to `check_ipmi_sensor`.";
        type = types.str;
      };
      manageAdminUserName = mkOption {
        default = true;
        description = "Manage the admin user name (setting it to `ADMIN`).";
        type = types.bool;
      };
    };
  };

  config = mkIf cfg.ipmi.enable {

    environment.systemPackages = [
      pkgs.ipmitool
      pkgs.fc.ipmitool
    ];

    boot.blacklistedKernelModules = [ "wdat_wdt" ];
    boot.kernelModules = [ "ipmi_watchdog" ];

    systemd.settings.Manager = {
      RuntimeWatchdogSec = toString cfg.ipmi.watchdogTimeout;
    };

    services.udev.extraRules = ''
      KERNEL=="ipmi[0-9]", GROUP="adm", MODE="0660"
    '';

    systemd.timers.ipmi-log = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "1m";
        OnUnitActiveSec = "10m";
      };
    };

    systemd.services.ipmi-log = {
      description = "Export (and clear) the ipmi log.";
      serviceConfig.Type = "oneshot";
      script = ''
        ${pkgs.ipmitool}/bin/ipmitool sel elist
        echo "=== watchdog details ==="
        ${pkgs.freeipmi}/bin/bmc-watchdog --get
        # reset watchdog-triggered flags, as `sel clear` does not clear them
        ${pkgs.freeipmi}/bin/bmc-watchdog --set -F -P -L -S -O -m 1
        ${pkgs.ipmitool}/bin/ipmitool sel clear
      '';
    };

    systemd.services.configure-ipmi-controller = {
      description = "Configure IPMI controller";
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        Restart = "on-failure";
        RestartSec = ipmi_configure_retry_delay;
        # Does exponential backoff
        RestartSteps = ipmi_configure_retry_steps;
        RestartMaxDelaySec = ipmi_configure_retry_max_delay;
        TimeoutStartSec = ipmi_configure_attempt_timeout;
      };
      startLimitBurst = ipmi_configure_attempts;
      startLimitIntervalSec = ipmi_configure_retry_window;
      path = [
        pkgs.ipmitool
        pkgs.coreutils
      ];
      wantedBy = [ "basic.target" ];
      script = ''
        ${ipmi_step "lan-ipsrc" "lan set 1 ipsrc static"}
        sleep 1
        ${ipmi_step "lan-ipaddr" "lan set 1 ipaddr ${ipmi_addr}"}
        sleep 1
        ${ipmi_step "lan-netmask" "lan set 1 netmask ${ipmi_netmask}"}
        sleep 1
        ${ipmi_step "lan-defgw" "lan set 1 defgw ipaddr ${ipmi_gw}"}
        sleep 1
        ${ipmi_step "sol-non-volatile-bit-rate" "sol set non-volatile-bit-rate 115.2 1"}
        sleep 1
        ${ipmi_step "sol-volatile-bit-rate" "sol set volatile-bit-rate 115.2 1"}
        sleep 1
      ''
      + (lib.optionalString cfg.ipmi.manageAdminUserName ''
        ${ipmi_step "user-admin-name" "user set name 2 ADMIN"}
      '')
      + ''
        # See https://serverfault.com/questions/361940/configuring-supermicro-ipmi-to-use-one-of-the-lan-interfaces-instead-of-the-ipmi/677087
        # Ensure BMC is set to failover (SuperMicro only)
        if ${ipmi_step "mc-info" "mc info"} | grep Supermicro > /dev/null ; then
          ${ipmi_step "supermicro-failover" "raw 0x30 0x70 0x0c 1 2"} || true
        fi
      '';
    };

    flyingcircus.passwordlessSudoPackages = [
      {
        commands = [ "bin/check_ipmi_sensor" ];
        package = pkgs.check_ipmi_sensor;
        groups = [ "sensuclient" ];
      }
    ];

    flyingcircus.services.sensu-client.checks = {
      IPMI-sensors = {
        notification = "IPMI sensors";
        command = "sudo ${pkgs.check_ipmi_sensor}/bin/check_ipmi_sensor --noentityabsent ${cfg.ipmi.check_additional_options}";
      };
    };

  };

}
