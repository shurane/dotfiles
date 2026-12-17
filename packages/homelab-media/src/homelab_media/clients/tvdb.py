"""TheTVDB v4 API client for episode metadata fallback."""

from __future__ import annotations

import threading
from typing import Any, Self

import httpx

from homelab_media.clients import DEFAULT_HTTP_TIMEOUT, get_ssl_context

_TVDB_BASE_URL = "https://api4.thetvdb.com/v4"


class TvdbClient:
    """Cached, connection-pooled client for TheTVDB v4 API."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = _TVDB_BASE_URL,
        *,
        timeout: httpx.Timeout = DEFAULT_HTTP_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._transport = transport
        self._token: str | None = None
        self._season_cache: dict[tuple[int, int], dict[int, dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._client: httpx.Client | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the pooled HTTP client if open."""
        if self._client is not None:
            self._client.close()
            self._client = None

    @property
    def is_configured(self) -> bool:
        """Return True if a TVDB API key is available."""
        return bool(self.api_key)

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                base_url=self.base_url,
                headers={"Accept": "application/json"},
                timeout=self.timeout,
                transport=self._transport,
                verify=get_ssl_context(),
            )
        return self._client

    def _login(self, client: httpx.Client) -> str | None:
        if self._token:
            return self._token
        if not self.api_key:
            return None
        resp = client.post("/login", json={"apikey": self.api_key})
        resp.raise_for_status()
        token = (resp.json().get("data") or {}).get("token")
        if not isinstance(token, str) or not token:
            raise ValueError("TVDB login response missing token")
        self._token = token
        return token

    @staticmethod
    def _fetch_season_from_endpoint(
        client: httpx.Client,
        headers: dict[str, str],
        endpoint: str,
        season_num: int,
    ) -> dict[int, dict[str, Any]]:
        """Paginate a TVDB series episodes endpoint and filter to `season_num`."""
        episodes: dict[int, dict[str, Any]] = {}
        page = 0
        while True:
            resp = client.get(
                endpoint,
                headers=headers,
                params={"season": season_num, "page": page},
            )
            if resp.status_code == 404:
                break
            resp.raise_for_status()
            payload = resp.json()
            ep_list = (payload.get("data") or {}).get("episodes") or []
            if not ep_list:
                break
            for ep in ep_list:
                ep_num = ep.get("number")
                if ep.get("seasonNumber") == season_num and isinstance(ep_num, int):
                    episodes[ep_num] = {
                        "episode_number": ep_num,
                        "name": ep.get("name") or "",
                        "overview": ep.get("overview") or "",
                        "image_url": ep.get("image") or "",
                    }
            if not (payload.get("links") or {}).get("next"):
                break
            page += 1
        return episodes

    def get_season_episodes(self, tvdb_id: int, season_num: int) -> dict[int, dict[str, Any]]:
        """Return `{episode_number: episode_dict}` for a TVDB series season."""
        if not self.is_configured or not tvdb_id:
            return {}
        cache_key = (tvdb_id, season_num)
        with self._lock:
            if cache_key in self._season_cache:
                return self._season_cache[cache_key]
            client = self._get_client()
            token = self._login(client)
        if not token:
            return {}

        headers = {"Authorization": f"Bearer {token}"}
        episodes = self._fetch_season_from_endpoint(
            client, headers, f"/series/{tvdb_id}/episodes/default/eng", season_num
        )
        if not episodes or any(not ep["name"] for ep in episodes.values()):
            default_episodes = self._fetch_season_from_endpoint(
                client, headers, f"/series/{tvdb_id}/episodes/default", season_num
            )
            for ep_num, fallback_ep in default_episodes.items():
                if ep_num not in episodes:
                    episodes[ep_num] = fallback_ep
                else:
                    for field in ("name", "overview", "image_url"):
                        if not episodes[ep_num][field]:
                            episodes[ep_num][field] = fallback_ep[field]

        with self._lock:
            self._season_cache[cache_key] = episodes
        return episodes
