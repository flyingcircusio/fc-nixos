<!--

A new changelog entry.

Delete placeholder items that do not apply. Empty sections will be removed
automatically during release.

Leave the XX.XX as is: this is a placeholder and will be automatically filled
correctly during the release and helps when backporting over multiple platform
branches.

-->

### Impact

### NixOS XX.XX platform

- configure-ipmi-controller: bound every `ipmitool` call with a 5 second
  timeout and log the step before running it. On some hosts the kernel finds
  the BMC but it does not answer yet; `ipmitool` then blocked until systemd
  killed the unit after 30 seconds, leaving no hint about the failing step in
  the journal. The unit now also retries for about an hour instead of six
  attempts within six minutes. (PL-133838)
