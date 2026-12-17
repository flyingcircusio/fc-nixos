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
  new channel is persisted for subsequent builds. This is a regression in 26.11
  that broke manual updates of the channel outside of the maintenance mechanism
  (PL-135905)
