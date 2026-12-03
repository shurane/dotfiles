"""Jellyfin REST API client for triggering library scans and reconciling metadata/images."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import httpx
from homelab_core.services import make_jellyfin_auth_headers

from homelab_media.clients import DEFAULT_HTTP_TIMEOUT

if TYPE_CHECKING:
    from homelab_media.clients.tmdb import TmdbClient
    from homelab_media.clients.tvdb import TvdbClient

_APPLY_TIMEOUT = httpx.Timeout(30.0, connect=2.0)
_RAW_EP_NAME_RE = re.compile(r"^S(\d+)E(\d+)$", re.IGNORECASE)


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
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(url, headers=self._headers())
                resp.raise_for_status()
        except httpx.HTTPError as exc:
            return False, f"Jellyfin refresh failed: {exc}"
        return True, f"Triggered Jellyfin library refresh at {url}"

    def fetch_inventory_items(self) -> list[dict[str, Any]]:
        """Fetch all Movie and Episode items with MediaSources, SeriesName, and Path."""
        if not self.api_key:
            return []

        with httpx.Client(base_url=self.base_url, headers=self._headers(), timeout=_APPLY_TIMEOUT) as client:
            resp = client.get(
                "/Items",
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Movie,Episode",
                    "Fields": "MediaSources,SeriesName,Path,ImageTags",
                },
            )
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
            sources = item.get("MediaSources") or []
            streams = sources[0].get("MediaStreams") or [] if sources else []
            video = next((s for s in streams if s.get("Type") == "Video"), None)
            if video and video.get("Width"):
                continue
            if item_id := item.get("Id"):
                try:
                    if client.post(f"/Items/{item_id}/PlaybackInfo").is_success:
                        probed += 1
                except httpx.HTTPError:
                    continue
        return probed

    @staticmethod
    def _fill_episodes_from_tmdb(
        client: httpx.Client,
        series_items: list[dict[str, Any]],
        episodes: list[dict[str, Any]],
        tmdb_client: TmdbClient,
        tvdb_client: TvdbClient | None = None,
    ) -> list[str]:
        """Populate raw `S01E03` episodes' Name, Overview, and still from TMDB (or TVDB fallback)."""
        tmdb_by_series = {
            str(s["Id"]): int(s["ProviderIds"]["Tmdb"])
            for s in series_items
            if s.get("Type") == "Series" and (s.get("ProviderIds") or {}).get("Tmdb")
        }
        tvdb_by_series = {
            str(s["Id"]): int(s["ProviderIds"]["Tvdb"])
            for s in series_items
            if s.get("Type") == "Series" and (s.get("ProviderIds") or {}).get("Tvdb")
        }
        needs_fill = [
            ep
            for ep in episodes
            if ep.get("Type") == "Episode"
            and (
                ep.get("SeriesId") in tmdb_by_series
                or (tvdb_client is not None and ep.get("SeriesId") in tvdb_by_series)
            )
            and _RAW_EP_NAME_RE.match(str(ep.get("Name") or ""))
        ]
        if not needs_fill:
            return []

        try:
            uid = client.get("/Users").json()[0]["Id"]
        except (httpx.HTTPError, ValueError, IndexError, KeyError):
            return []

        tmdb_cache: dict[tuple[int, int], dict[int, dict[str, Any]]] = {}
        tvdb_cache: dict[tuple[int, int], dict[int, dict[str, Any]]] = {}
        filled_shows: set[str] = set()
        for ep in needs_fill:
            series_id = str(ep["SeriesId"])
            m = _RAW_EP_NAME_RE.match(str(ep.get("Name") or ""))
            if not m:
                continue
            season_num = ep["ParentIndexNumber"] if isinstance(ep.get("ParentIndexNumber"), int) else int(m.group(1))
            ep_num = ep["IndexNumber"] if isinstance(ep.get("IndexNumber"), int) else int(m.group(2))

            te: dict[str, Any] | None = None
            if series_id in tmdb_by_series:
                tmdb_id = tmdb_by_series[series_id]
                if (tmdb_id, season_num) not in tmdb_cache:
                    tmdb_cache[(tmdb_id, season_num)] = tmdb_client.get_season_episodes(tmdb_id, season_num)
                te = tmdb_cache[(tmdb_id, season_num)].get(ep_num)

            if not te and tvdb_client is not None and series_id in tvdb_by_series:
                tvdb_id = tvdb_by_series[series_id]
                if (tvdb_id, season_num) not in tvdb_cache:
                    tvdb_cache[(tvdb_id, season_num)] = tvdb_client.get_season_episodes(tvdb_id, season_num)
                te = tvdb_cache[(tvdb_id, season_num)].get(ep_num)

            if not te or not te.get("name"):
                continue
            try:
                dto = client.get(f"/Users/{uid}/Items/{ep['Id']}").json()
                dto["Name"] = te["name"]
                dto["Overview"] = te.get("overview") or ""
                if not isinstance(dto.get("ParentIndexNumber"), int):
                    dto["ParentIndexNumber"] = season_num
                if not isinstance(dto.get("IndexNumber"), int):
                    dto["IndexNumber"] = ep_num
                client.post(f"/Items/{ep['Id']}", json=dto).raise_for_status()
                image_url = (
                    f"https://image.tmdb.org/t/p/original{still}"
                    if (still := te.get("still_path"))
                    else te.get("image_url")
                )
                if image_url:
                    client.post(
                        f"/Items/{ep['Id']}/RemoteImages/Download",
                        params={"Type": "Primary", "ImageUrl": image_url},
                    )
                filled_shows.add(str(ep.get("SeriesName") or ep["SeriesId"]))
            except (httpx.HTTPError, ValueError):
                continue
        return sorted(filled_shows)

    def find_unpopulated_episodes(self) -> dict[str, int]:
        """Return `{series_name: count}` for Jellyfin episodes with raw `SxxEyy` names or missing numbers."""
        if not self.api_key:
            return {}
        try:
            items = self.fetch_inventory_items()
        except (httpx.HTTPError, ValueError):
            return {}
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

    def reconcile_library(
        self, *, tmdb_client: TmdbClient | None = None, tvdb_client: TvdbClient | None = None
    ) -> tuple[list[str], int]:
        """Reconcile unmatched items, missing posters, incomplete series, and unprobed media.

        When `tmdb_client` is provided, also fills raw `SxxEyy` episode metadata from TMDB.
        Returns (updated_names, probed_count).
        """
        if not self.api_key:
            return [], 0

        updated: list[str] = []
        with httpx.Client(base_url=self.base_url, headers=self._headers(), timeout=_APPLY_TIMEOUT) as client:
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
                media_items = self.fetch_inventory_items()
            except (httpx.HTTPError, ValueError):
                media_items = []

            updated.extend(self._refresh_incomplete_series(client, media_items))
            if tmdb_client is not None and tmdb_client.is_configured:
                updated.extend(
                    self._fill_episodes_from_tmdb(client, top_items, media_items, tmdb_client, tvdb_client=tvdb_client)
                )
            probed = self._probe_missing_media_info(client, media_items)

        return updated, probed
