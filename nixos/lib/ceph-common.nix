# common value constants and functions used by several ceph roles
{ lib, pkgs }:

with lib;
let
  # supported ceph release codenames, from newest to oldest
  # TODO: Once all ceph packages have a similar structure, those can be
  # generated from this list (let's wait for pacific to see if the structure holds)
  releaseOrder = [
    "pacific"
  ];
  cephReleaseType = types.enum releaseOrder;
  defaultRelease = "pacific";
in
rec {
  # constants
  inherit defaultRelease;
  releaseOption = lib.mkOption {
    type = cephReleaseType;
    # centrally manage the default release for all roles here
    default = defaultRelease;
  };

  mkPkgs = release: rec {
    ceph = pkgs."ceph-${release}".ceph;
    ceph-client = pkgs."ceph-${release}".ceph-client;
    libceph = pkgs."ceph-${release}".libceph;

    fc-ceph = pkgs.fc.ceph;
    fc-ceph-path = lib.makeBinPath [
      ceph
      ceph-client
      pkgs.xfsprogs
      pkgs.e2fsprogs # mkfs.ext4 for the key stick
      pkgs.lvm2
      pkgs.util-linux
      pkgs.systemd
      pkgs.gptfdisk
      pkgs.coreutils
      pkgs.lz4 # required by image loading task
      pkgs.cryptsetup # full-disk encryption
      pkgs.mdadm # fc-luks, backup RAID
      pkgs.parted # partprobe

      # ceph daemons (mon, osd) call these device diagnostic tools via sudo.
      # The daemons have fc-ceph as their ExecStart, hence the PATH is set by fc-ceph.
      "/run/wrappers"
      pkgs.smartmontools
      pkgs.nvme-cli
    ];

    fc-qemu = pkgs.fc."qemu-${release}";
    qemu = pkgs."qemu-ceph-${release}";
    deprecated-rbd-locktool = pkgs."ceph-${release}".deprecated-rbd-locktool;
  };

  # helper functions

  # returns the highest supported release encountered in any of the active roles
  # utilising that option type
  highestCephReleaseType = cephReleaseType // {
    merge =
      let
        # test the elements of a precedence list from start to end, one by one, whether
        # that element appears in `vals`, if yes return that.
        selectFirst =
          precedenceList: vals:
          if precedenceList == [ ] then
            abort "Unsupported ceph release"
          else
            (
              if (builtins.any (r: r == builtins.head precedenceList) vals) then
                builtins.head precedenceList
              # recursion step
              else
                selectFirst (builtins.tail precedenceList) vals
            );
      in
      _: definitionAttrs: selectFirst releaseOrder (builtins.catAttrs "value" definitionAttrs);
  };
  # returns true if the provided current release is the target release or newer
  releaseAtLeast =
    targetRelease: currentRelease:
    let
      _releaseRecurser =
        rList: acc:
        if rList == [ ] then
          false # exit condition 1
        # order matters here, do not consume the list head but only set to true and re-call
        else if (builtins.head rList == targetRelease && !acc) then
          _releaseRecurser rList true
        # this advances the list consumption but then also catches the case currentRelease == targetRelease
        else if builtins.head rList == currentRelease then
          acc # exit condition 2
        else
          _releaseRecurser (builtins.tail rList) acc;
    in
    _releaseRecurser (lib.reverseList releaseOrder) false;

  # Ceph option names, quoting https://docs.ceph.com/en/latest/rados/configuration/ceph-conf/
  # For the sake of clarity and convenience, we suggest that you consistently use underscores […]
  # When option names are specified on the command line or in persisted configuration, underscore (_) and dash (-) characters can be used interchangeably […]
  # When option names appear in configuration files, spaces can also be used in place of underscores or dashes.

  # function that translates "camelCaseOptions" to "camel case options", credits to tilpner in #nixos@freenode
  normaliseCephOptionName =
    let
      camelCaseIn = lib.upperChars;
      camelCaseOut = (map (s: "_${s}") lib.lowerChars);
      dashesIn = [ "-" ];
      spacesIn = [ " " ];
    in
    builtins.replaceStrings (camelCaseIn ++ dashesIn ++ spacesIn) (
      camelCaseOut
      ++ [
        "_"
        "_"
      ]
    );
  normaliseCephOptionAttrs = lib.mapAttrs' (
    name: value: lib.nameValuePair (normaliseCephOptionName name) value
  );
  normaliseCephOptionSection = lib.mapAttrs' (
    sectName: sectSettings: lib.nameValuePair sectName (normaliseCephOptionAttrs sectSettings)
  );
}
