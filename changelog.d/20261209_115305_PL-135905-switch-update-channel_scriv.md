<!--

A new changelog entry.

Delete placeholder items that do not apply. Empty sections will be removed
automatically during release.

Leave the XX.XX as is: this is a placeholder and will be automatically filled
correctly during the release and helps when backporting over multiple platform
branches.

-->

### NixOS XX.XX platform

- `fc-manage switch --update-channel` updates the NixOS channel again, so the
  new channel is persisted for subsequent builds. Since 26.11 the channel was
  only used for the current build and never written to `nix-channel`. (PL-135905)
