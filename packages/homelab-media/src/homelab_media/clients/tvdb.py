"""TheTVDB v4 API client for episode metadata fallback."""

from __future__ import annotations

from typing import Any

import httpx

_TVDB_BASE_URL = "https://api4.thetvdb.com/v4"
_TIMEOUT = 15.0


class TvdbClient:
    """Thin client for TheTVDB v4 API."""

    def __init__(self, api_key: str = "", base_url: str = _TVDB_BASE_URL) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._token: str | None = None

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

    def get_season_episodes(self, tvdb_id: int, season_num: int) -> dict[int, dict[str, Any]]:
        """Return `{episode_number: episode_dict}` for a TVDB series season."""
        if not self.api_key:
            return {}
        with httpx.Client(base_url=self.base_url, timeout=_TIMEOUT) as client:
            token = self._login(client)
            if not token:
                return {}
            headers = {"Authorization": f"Bearer {token}"}
            episodes: dict[int, dict[str, Any]] = {}
            page = 0
            while True:
                resp = client.get(
                    f"/series/{tvdb_id}/episodes/default",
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
                next_link = (payload.get("links") or {}).get("next")
                if not next_link:
                    break
                page += 1
            return episodes
