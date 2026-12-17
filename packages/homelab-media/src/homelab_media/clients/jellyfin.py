"""Jellyfin REST API client for triggering library scans and reconciling metadata/images."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx
from homelab_core.services import make_jellyfin_auth_headers

from homelab_media.clients import DEFAULT_HTTP_TIMEOUT, get_ssl_context

if TYPE_CHECKING:
    from homelab_media.clients.tmdb import TmdbClient
    from homelab_media.clients.tvdb import TvdbClient

_APPLY_TIMEOUT = httpx.Timeout(30.0, connect=2.0)
_RAW_EP_NAME_RE = re.compile(r"^S(\d+)E(\d+)$", re.IGNORECASE)


def _series_provider_int_map(series_items: list[dict[str, Any]], provider_key: str) -> dict[str, int]:
    """Build `{series_id: int_provider_id}` while safely ignoring non-numeric IDs."""
    mapping: dict[str, int] = {}
    for item in series_items:
        if item.get("Type") != "Series" or not item.get("Id"):
            continue
        raw_val = (item.get("ProviderIds") or {}).get(provider_key)
        if raw_val and str(raw_val).isdigit():
            mapping[str(item["Id"])] = int(raw_val)
    return mapping


def _parse_raw_episode_numbers(ep: dict[str, Any]) -> tuple[int, int] | None:
    """Extract `(season_num, ep_num)` from a raw `SxxEyy`-named episode item."""
    match = _RAW_EP_NAME_RE.match(str(ep.get("Name") or ""))
    if not match:
        return None
    parent_idx = ep.get("ParentIndexNumber")
    ep_idx = ep.get("IndexNumber")
    season_num = parent_idx if isinstance(parent_idx, int) else int(match.group(1))
    ep_num = ep_idx if isinstance(ep_idx, int) else int(match.group(2))
    return season_num, ep_num


class _EpisodeFillCtx(NamedTuple):
    tmdb_by_series: dict[str, int]
    tvdb_by_series: dict[str, int]
    tmdb_client: TmdbClient | None
    tvdb_client: TvdbClient | None
    tmdb_cache: dict[tuple[int, int], dict[int, dict[str, Any]]]


def _resolve_episode_metadata(
    series_id: str,
    season_num: int,
    ep_num: int,
    ctx: _EpisodeFillCtx,
) -> dict[str, Any] | None:
    """Resolve episode metadata from TMDB first, falling back to TVDB when absent."""
    if ctx.tmdb_client is not None and ctx.tmdb_client.is_configured and series_id in ctx.tmdb_by_series:
        tmdb_id = ctx.tmdb_by_series[series_id]
        if (tmdb_id, season_num) not in ctx.tmdb_cache:
            ctx.tmdb_cache[(tmdb_id, season_num)] = ctx.tmdb_client.get_season_episodes(tmdb_id, season_num)
        if match := ctx.tmdb_cache[(tmdb_id, season_num)].get(ep_num):
            return match

    if ctx.tvdb_client is not None and ctx.tvdb_client.is_configured and series_id in ctx.tvdb_by_series:
        tvdb_id = ctx.tvdb_by_series[series_id]
        return ctx.tvdb_client.get_season_episodes(tvdb_id, season_num).get(ep_num)

    return None


def _apply_episode_metadata(
    client: httpx.Client,
    uid: str,
    ep_id: str,
    numbers: tuple[int, int],
    meta: dict[str, Any],
) -> bool:
    """Write episode Name, Overview, numbers, and Primary still image into Jellyfin."""
    season_num, ep_num = numbers
    try:
        dto = client.get(f"/Users/{uid}/Items/{ep_id}").json()
        dto["Name"] = meta["name"]
        dto["Overview"] = meta.get("overview") or ""
        if not isinstance(dto.get("ParentIndexNumber"), int):
            dto["ParentIndexNumber"] = season_num
        if not isinstance(dto.get("IndexNumber"), int):
            dto["IndexNumber"] = ep_num
        client.post(f"/Items/{ep_id}", json=dto).raise_for_status()
        image_url = (
            f"https://image.tmdb.org/t/p/original{still}"
            if (still := meta.get("still_path"))
            else meta.get("image_url")
        )
        if image_url:
            client.post(
                f"/Items/{ep_id}/RemoteImages/Download",
                params={"Type": "Primary", "ImageUrl": image_url},
            )
    except (httpx.HTTPError, ValueError):
        return False
    return True


def _first_source_streams(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return MediaStreams from the first MediaSource entry, if present."""
    return list(sources[0].get("MediaStreams") or []) if sources else []


def _collect_unpopulated_episodes(items: list[dict[str, Any]]) -> dict[str, int]:
    """Return `{series_name: count}` for episodes with raw `SxxEyy` names or missing numbers."""
    counts: dict[str, int] = {}
    for item in items:
        if item.get("Type") != "Episode":
            continue
        name = str(item.get("Name") or "")
        missing_nums = (
            not isinstance(item.get("ParentIndexNumber"), int)
            or not isinstance(item.get("IndexNumber"), int)
            or not item.get("SeriesId")
        )
        if _RAW_EP_NAME_RE.match(name) or missing_nums:
            series = str(item.get("SeriesName") or item.get("SeriesId") or "Unknown")
            counts[series] = counts.get(series, 0) + 1
    return counts


def _unprobed_item_label(item: dict[str, Any]) -> str:
    """Format a human-readable grouping label for an unprobed Episode or Movie."""
    if item.get("Type") == "Episode":
        return str(item.get("SeriesName") or item.get("SeriesId") or "Unknown")
    name = str(item.get("Name") or item.get("Id") or "Unknown")
    return f"{name} ({year})" if (year := item.get("ProductionYear")) else name


@dataclass(frozen=True, slots=True)
class JellyfinLibraryAudit:
    """Summary of Jellyfin episode metadata gaps and 0-MediaStreams items."""

    unpopulated_episodes: dict[str, int]
    unprobed_items: dict[str, int]


class JellyfinClient:
    """Thin wrapper around the Jellyfin REST API for library refresh and reconciliation."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float | httpx.Timeout = DEFAULT_HTTP_TIMEOUT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return make_jellyfin_auth_headers(token=self.api_key, client="homelab-media")

    def trigger_refresh(self) -> tuple[bool, str]:
        """Trigger a full Jellyfin library refresh.

        Returns (success, message).
        """
        if not self.api_key:
            return False, "JELLYFIN_API_KEY is not configured"

        url = f"{self.base_url}/Library/Refresh"
        try:
            with httpx.Client(timeout=self.timeout, verify=get_ssl_context()) as client:
                resp = client.post(url, headers=self._headers())
                resp.raise_for_status()
        except httpx.HTTPError as exc:
            return False, f"Jellyfin refresh failed: {exc}"
        return True, f"Triggered Jellyfin library refresh at {url}"

    def fetch_inventory_items(self, client: httpx.Client | None = None) -> list[dict[str, Any]]:
        """Fetch all Movie and Episode items with MediaSources, SeriesName, and Path."""
        if not self.api_key:
            return []

        params = {
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Episode",
            "Fields": "MediaSources,SeriesName,Path,ImageTags",
        }
        if client is not None:
            resp = client.get("/Items", params=params)
            resp.raise_for_status()
            return list(resp.json().get("Items", []))

        with httpx.Client(
            base_url=self.base_url,
            headers=self._headers(),
            timeout=_APPLY_TIMEOUT,
            verify=get_ssl_context(),
        ) as new_client:
            resp = new_client.get("/Items", params=params)
            resp.raise_for_status()
            return list(resp.json().get("Items", []))

    @staticmethod
    def _identify_item(client: httpx.Client, item: dict[str, Any]) -> bool:
        """Run RemoteSearch + Apply on a single unmatched Series or Movie."""
        search_info: dict[str, object] = {"Name": item["Name"]}
        if year := item.get("ProductionYear"):
            search_info["Year"] = year
        try:
            sr = client.post(
                f"/Items/RemoteSearch/{item['Type']}",
                json={"SearchInfo": search_info, "IncludeDisabledProviders": False},
            )
            sr.raise_for_status()
            results = sr.json()
        except (httpx.HTTPError, ValueError):
            return False
        if not results:
            return False
        try:
            ap = client.post(
                f"/Items/RemoteSearch/Apply/{item['Id']}",
                params={"ReplaceAllImages": "true"},
                json=results[0],
            )
            ap.raise_for_status()
        except httpx.HTTPError:
            # Jellyfin downloads images synchronously during Apply, which can
            # hit a proxy 502 or read timeout even though the apply succeeds.
            pass
        return True

    @staticmethod
    def _download_missing_poster(client: httpx.Client, item_id: str) -> bool:
        """Fetch the top Primary RemoteImage URL and download it directly."""
        try:
            imgs = client.get(f"/Items/{item_id}/RemoteImages", params={"Type": "Primary", "Limit": 1})
            if not imgs.is_success:
                return False
            img_list = imgs.json().get("Images") or []
            top_url = img_list[0].get("Url") if img_list else None
            if not top_url:
                return False
            dl = client.post(
                f"/Items/{item_id}/RemoteImages/Download",
                params={"Type": "Primary", "ImageUrl": top_url},
            )
            return dl.is_success
        except (httpx.HTTPError, ValueError):
            return False

    @staticmethod
    def _download_missing_episode_thumbnails(client: httpx.Client, episodes: list[dict[str, Any]]) -> list[str]:
        """Download a primary remote image for episodes that do not have one."""
        updated: set[str] = set()
        for episode in episodes:
            if episode.get("Type") != "Episode" or (episode.get("ImageTags") or {}).get("Primary"):
                continue
            item_id = episode.get("Id")
            if not item_id:
                continue
            try:
                response = client.get(
                    f"/Items/{item_id}/RemoteImages",
                    params={"Type": "Primary", "Limit": 1},
                )
                if not response.is_success:
                    continue
                images = response.json().get("Images") or []
                image_url = images[0].get("Url") if images else None
                if not image_url:
                    continue
                download = client.post(
                    f"/Items/{item_id}/RemoteImages/Download",
                    params={"Type": "Primary", "ImageUrl": image_url},
                )
                if download.is_success:
                    updated.add(str(episode.get("SeriesName") or episode.get("Name") or item_id))
            except (httpx.HTTPError, ValueError):
                continue
        return sorted(updated)

    @staticmethod
    def _refresh_incomplete_series(client: httpx.Client, episodes: list[dict[str, Any]]) -> list[str]:
        """Trigger FullRefresh on series with unnumbered episodes or duplicate/missing episode thumbs."""
        needs_refresh: dict[str, str] = {}
        thumbs_by_series: dict[str, list[str | None]] = {}
        series_names: dict[str, str] = {}

        for ep in episodes:
            if ep.get("Type") != "Episode":
                continue
            sid = ep.get("SeriesId")
            if not sid:
                continue
            sid_str = str(sid)
            sname = str(ep.get("SeriesName") or sid_str)
            series_names[sid_str] = sname
            if ep.get("ParentIndexNumber") is None or ep.get("IndexNumber") is None:
                needs_refresh[sid_str] = sname
            thumbs_by_series.setdefault(sid_str, []).append((ep.get("ImageTags") or {}).get("Primary"))

        for sid_str, tags in thumbs_by_series.items():
            if len(tags) > 1 and len({t for t in tags if t}) < len(tags):
                needs_refresh.setdefault(sid_str, series_names[sid_str])

        refreshed: list[str] = []
        for sid, sname in needs_refresh.items():
            try:
                r = client.post(
                    f"/Items/{sid}/Refresh",
                    params={
                        "MetadataRefreshMode": "FullRefresh",
                        "ImageRefreshMode": "FullRefresh",
                        "ReplaceAllImages": "true",
                    },
                )
                if r.is_success:
                    refreshed.append(sname)
            except httpx.HTTPError:
                continue
        return refreshed

    @staticmethod
    def _probe_missing_media_info(client: httpx.Client, items: list[dict[str, Any]]) -> int:
        """Trigger PlaybackInfo on Movie/Episode items lacking video stream metadata."""
        probed = 0
        for item in items:
            streams = _first_source_streams(item.get("MediaSources") or [])
            video = next((s for s in streams if s.get("Type") == "Video"), None)
            if video and video.get("Width"):
                continue
            if item_id := item.get("Id"):
                try:
                    resp = client.post(f"/Items/{item_id}/PlaybackInfo")
                    if not resp.is_success:
                        continue
                    payload = resp.json()
                    resp_sources = (payload.get("MediaSources") or []) if isinstance(payload, dict) else []
                    resp_streams = _first_source_streams(resp_sources)
                    if any(s.get("Type") == "Video" for s in resp_streams):
                        probed += 1
                except (httpx.HTTPError, ValueError):
                    continue
        return probed

    @staticmethod
    def _fill_episodes_from_tmdb(
        client: httpx.Client,
        series_items: list[dict[str, Any]],
        episodes: list[dict[str, Any]],
        tmdb_client: TmdbClient | None,
        tvdb_client: TvdbClient | None = None,
    ) -> list[str]:
        """Populate raw `S01E03` episodes' Name, Overview, and still from TMDB (or TVDB fallback)."""
        tmdb_ready = tmdb_client is not None and tmdb_client.is_configured
        tvdb_ready = tvdb_client is not None and tvdb_client.is_configured
        tmdb_by_series = _series_provider_int_map(series_items, "Tmdb") if tmdb_ready else {}
        tvdb_by_series = _series_provider_int_map(series_items, "Tvdb") if tvdb_ready else {}
        eligible_series = set(tmdb_by_series) | set(tvdb_by_series)
        if not eligible_series:
            return []

        candidates: list[tuple[dict[str, Any], tuple[int, int]]] = [
            (ep, parsed)
            for ep in episodes
            if ep.get("Type") == "Episode"
            and str(ep.get("SeriesId") or "") in eligible_series
            and (parsed := _parse_raw_episode_numbers(ep)) is not None
        ]
        if not candidates:
            return []

        try:
            uid = str(client.get("/Users").json()[0]["Id"])
        except (httpx.HTTPError, ValueError, IndexError, KeyError):
            return []

        ctx = _EpisodeFillCtx(
            tmdb_by_series=tmdb_by_series,
            tvdb_by_series=tvdb_by_series,
            tmdb_client=tmdb_client,
            tvdb_client=tvdb_client,
            tmdb_cache={},
        )
        filled_shows: set[str] = set()
        for ep, numbers in candidates:
            series_id = str(ep["SeriesId"])
            meta = _resolve_episode_metadata(series_id, numbers[0], numbers[1], ctx)
            if meta and meta.get("name") and _apply_episode_metadata(client, uid, str(ep["Id"]), numbers, meta):
                filled_shows.add(str(ep.get("SeriesName") or series_id))
        return sorted(filled_shows)

    def find_unpopulated_episodes(self) -> dict[str, int]:
        """Return `{series_name: count}` for Jellyfin episodes with raw `SxxEyy` names or missing numbers."""
        if not self.api_key:
            return {}
        audit_timeout = _APPLY_TIMEOUT if self.timeout is DEFAULT_HTTP_TIMEOUT else self.timeout
        try:
            with httpx.Client(
                base_url=self.base_url,
                headers=self._headers(),
                timeout=audit_timeout,
                verify=get_ssl_context(),
            ) as client:
                resp = client.get(
                    "/Items",
                    params={
                        "Recursive": "true",
                        "IncludeItemTypes": "Episode",
                        "EnableImages": "false",
                        "EnableUserData": "false",
                    },
                )
                resp.raise_for_status()
                items = resp.json().get("Items", [])
        except (httpx.HTTPError, ValueError):
            return {}

        return _collect_unpopulated_episodes(items)

    def audit_library_issues(self) -> JellyfinLibraryAudit:
        """Audit Jellyfin for unpopulated episodes and unprobed items in a single `/Items` query."""
        if not self.api_key:
            return JellyfinLibraryAudit({}, {})

        audit_timeout = _APPLY_TIMEOUT if self.timeout is DEFAULT_HTTP_TIMEOUT else self.timeout
        try:
            with httpx.Client(
                base_url=self.base_url,
                headers=self._headers(),
                timeout=audit_timeout,
                verify=get_ssl_context(),
            ) as client:
                resp = client.get(
                    "/Items",
                    params={
                        "Recursive": "true",
                        "IncludeItemTypes": "Episode,Movie",
                        "Fields": "MediaStreams",
                        "EnableImages": "false",
                        "EnableUserData": "false",
                    },
                )
                resp.raise_for_status()
                items: list[dict[str, Any]] = resp.json().get("Items", [])
        except (httpx.HTTPError, ValueError):
            return JellyfinLibraryAudit({}, {})

        unpopulated = _collect_unpopulated_episodes(items)
        unprobed: dict[str, int] = {}
        for item in items:
            if item.get("Type") not in ("Episode", "Movie"):
                continue
            if not item.get("MediaStreams") or not item.get("RunTimeTicks"):
                label = _unprobed_item_label(item)
                unprobed[label] = unprobed.get(label, 0) + 1
        return JellyfinLibraryAudit(unpopulated_episodes=unpopulated, unprobed_items=unprobed)

    def reconcile_library(
        self, *, tmdb_client: TmdbClient | None = None, tvdb_client: TvdbClient | None = None
    ) -> tuple[list[str], int]:
        """Reconcile unmatched items, missing posters, incomplete series, and unprobed media.

        When `tmdb_client` or `tvdb_client` is provided, also fills raw `SxxEyy` episode metadata.
        Returns (updated_names, probed_count).
        """
        if not self.api_key:
            return [], 0

        updated: list[str] = []
        with httpx.Client(
            base_url=self.base_url,
            headers=self._headers(),
            timeout=_APPLY_TIMEOUT,
            verify=get_ssl_context(),
        ) as client:
            try:
                resp = client.get(
                    "/Items",
                    params={
                        "Recursive": "true",
                        "IncludeItemTypes": "Series,Movie",
                        "Fields": "ProviderIds,ProductionYear,ImageTags",
                    },
                )
                resp.raise_for_status()
                top_items = resp.json().get("Items", [])
            except (httpx.HTTPError, ValueError):
                top_items = []

            for item in top_items:
                item_id = item.get("Id")
                name = item.get("Name")
                if not item_id or not name or item.get("Type") not in ("Series", "Movie"):
                    continue
                if not item.get("ProviderIds"):
                    if self._identify_item(client, item):
                        updated.append(str(name))
                elif not item.get("ImageTags") and self._download_missing_poster(client, str(item_id)):
                    updated.append(str(name))

            try:
                media_items = self.fetch_inventory_items(client=client)
            except (httpx.HTTPError, ValueError):
                media_items = []

            updated.extend(self._download_missing_episode_thumbnails(client, media_items))
            try:
                media_items = self.fetch_inventory_items(client=client)
            except (httpx.HTTPError, ValueError):
                media_items = []
            refreshed = self._refresh_incomplete_series(client, media_items)
            updated.extend(refreshed)
            if refreshed:
                refreshed_items = self.fetch_inventory_items(client=client)
                updated.extend(self._download_missing_episode_thumbnails(client, refreshed_items))
            if (tmdb_client is not None and tmdb_client.is_configured) or (
                tvdb_client is not None and tvdb_client.is_configured
            ):
                updated.extend(
                    self._fill_episodes_from_tmdb(client, top_items, media_items, tmdb_client, tvdb_client=tvdb_client)
                )
            probed = self._probe_missing_media_info(client, media_items)

        return list(dict.fromkeys(updated)), probed
