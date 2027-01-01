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

- statshost-master/statshost-global: silence recurring Grafana warnings/logspam about
  an empty app manifest list. Grafana 13.3.x warns twice per minute when the
  in-process search manifest watcher lists no app manifests, which is the normal
  state on installs without app plugins. Configures `search-manifest-watcher` logger
  level to `error`. Caused by upstream: issue grafana/grafana#137058, fixed in Grafana 13.4. (PL-135915)
