# Research: homelab-status version reporting

## Goal and scope

Make container version reporting reflect the currently inspected container regardless of which machine runs `homelab-status`. Remove the persistent version cache that can return a value from an older mutable image tag. Preserve each service's current preferred version source and use targeted in-container commands only where no usable metadata exists.

## Current implementation

`packages/homelab-status/src/homelab_status/models.py` stores `_version_cache` in `~/.cache/homelab/image_versions.json`, keyed by Docker image ID, and checks it before current container labels. The helper also reads OCI/generic labels, selected environment variables, and uses `smbd -V` / `/app/glance --version` as fallbacks. Container inventory comes from one sparse Docker list; full inspection can reload the container to obtain environment variables.

## Inventory findings

Version sources were checked for the active homelab stack:

- Prowlarr, Radarr, Sonarr, Jellyfin: existing app API version endpoints.
- Byparr: existing `/health` response.
- qBittorrent, Caddy, Withings Sync, Arcane, BookOrbit, PostgreSQL, Qui, rclone: current container labels/environment metadata.
- Samba: `smbd -V` fallback, observed 4.23.15.
- Glance: `/app/glance --version` fallback, observed v0.8.8.
- Gluetun: OCI version label is `latest`; current running image also has revision and created labels. Render the running image identity as `latest · <short revision> · built <YYYY-MM-DD>` rather than `vlatest`.

The stale persisted value for qBittorrent was v5.3.0 despite the current binary being 5.3.2. No other container requires the persistent cache for its source.

## Invocation portability

`StatusContext` receives a Docker client from configuration and the same version helper is used across service checks. Removing `Path.home()` cache dependence makes the result independent of whether the caller is sp11, m70q, or raspy, and whether Docker is local or accessed over SSH. Existing Docker host configuration supports `ssh://user@host`.

During this research, raspy's local Docker socket was present but the daemon did not answer. raspy's checkout is at 1b3137a and has a pre-existing edit in `nvim/lua/plugins/git.lua`; preserve it. m70q's dotfiles checkout is clean at 42ebb7d. sp11's checkout is also 42ebb7d with a pre-existing `.bashrc` edit; preserve it.

## Constraints

- Remove the persistent version cache and its helper methods/imports.
- Always use current container inspection data; request full inspection when environment data is needed.
- Keep API-driven app versions as-is.
- Do not add a regression test, per user instruction.
- Confirm with live `homelab-status` runs from sp11 against m70q, and on m70q itself. Attempt raspy-origin invocation against m70q if its installed runtime permits it; local raspy Docker is currently unavailable.
