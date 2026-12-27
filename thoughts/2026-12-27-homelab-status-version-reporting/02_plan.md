# Plan: current-container version reporting

## Implementation checklist

- [x] Remove the persistent JSON version cache and its state, file helpers, imports, lookup, and writes from `StatusContext`.
- [x] Make `get_container_version()` inspect the current container with full configuration and read current labels/environment before any exec fallback.
- [x] Render Gluetun's `latest` label with the running image's short revision and build date when both OCI labels are available.
- [x] Preserve Samba and Glance in-container version fallbacks and all existing app API version checks.
- [x] Confirm the stale qBittorrent disk cache no longer affects reported status and that qBittorrent reports its current 5.3.2 version.
- [x] Run the full homelab status report locally on sp11 against m70q and directly on m70q; verify Samba, Glance, Gluetun, and app versions.
- [x] Invoke the remote-targeted status from raspy with its existing uv runtime and `HOMELAB_SSH_USER=ehtesh`; verify its SSH tunnel to m70q.
- [x] Commit the verified source change and bring the commit back to sp11 without disturbing the pre-existing `.bashrc` edit.

## Success criteria

- Version results come from the current Docker container/API responses, not persisted data under the invoking user's home directory.
- qBittorrent is reported as 5.3.2; Gluetun is not rendered as `vlatest`; Samba and Glance continue to report versions.
- Status can target m70q from sp11 and m70q local Docker, with identical source behavior. raspy can invoke the status tool against m70q when the required runtime is installed.
- Existing unrelated working-tree edits remain untouched.

## Verification scenarios

1. Run full status from sp11 with Docker targeted at m70q and check all services/versions.
2. Run full status on m70q using local Docker and compare version strings.
3. Invoke the same CLI from raspy targeting m70q via Docker SSH; if unavailable, report why and confirm the remote Docker connection separately.
4. Do not run/add tests; live status runs are the requested confirmation. All three live runs reported 16/16 healthy and the expected current versions.
