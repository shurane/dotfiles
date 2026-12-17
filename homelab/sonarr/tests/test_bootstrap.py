"""Tests for the combined Sonarr, Radarr, and Prowlarr bootstrap."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, override
from unittest.mock import patch

import httpx

from homelab.sonarr.bootstrap import (
    _same_indexer,
    check_preconditions,
    load_bootstrap_config,
    run_reconciliation,
)


class _FakeServarrServer:
    def __init__(self) -> None:
        self.configs: dict[str, dict[str, dict[str, Any]]] = {}
        for service in ("sonarr", "radarr"):
            self.configs[service] = {
                "/api/v3/config/mediamanagement": {"copyUsingHardlinks": False},
                "/api/v3/config/naming": {"id": 1, "renameEpisodes": False, "renameMovies": False},
                "/api/v3/config/indexer": {"rssSyncInterval": 15},
            }
        self.lists: dict[str, dict[str, list[dict[str, Any]]]] = {
            "sonarr": {"/api/v3/rootfolder": [], "/api/v3/downloadclient": [], "/api/v3/notification": []},
            "radarr": {"/api/v3/rootfolder": [], "/api/v3/downloadclient": [], "/api/v3/notification": [], "/api/v3/indexer": []},
            "prowlarr": {"/api/v1/applications": [], "/api/v1/indexer": []},
        }
        self.health: dict[str, list[dict[str, Any]]] = []
        self.commands: list[dict[str, Any]] = []
        self.test_calls = 0
        self.writes = 0
        self.reject_tests = False
        self.next_command_status = "completed"

    def handle(self, req: httpx.Request) -> httpx.Response:
        service, path, method = req.url.host.split(".")[0], req.url.path, req.method
        if service in self.configs and path in self.configs[service]:
            if method == "PUT":
                self.writes += 1
                self.configs[service][path] = json.loads(req.content)
            return httpx.Response(200, json=self.configs[service][path])
        if service == "radarr" and path == "/api/v3/config/naming/examples":
            assert req.url.params.get("id") == "1"
            return httpx.Response(200, json={"movieExample": "Sample (2020) [tmdbid-123] - [WEBDL-1080p]", "movieFolderExample": "Sample (2020) [tmdbid-123]"})
        if path.endswith("/health"):
            return httpx.Response(200, json=self.health)
        if path.endswith("/test"):
            self.test_calls += 1
            return httpx.Response(500 if self.reject_tests else 200, json={})
        if path == "/api/v1/indexer/schema":
            return httpx.Response(200, json=[{"definitionName": "nyaasi", "fields": [], "categories": [2000]}])
        if path == "/api/v1/command" and method == "POST":
            self.writes += 1
            command = json.loads(req.content)
            command["id"] = len(self.commands) + 1
            command["status"] = self.next_command_status
            self.next_command_status = "completed"
            self.commands.append(command)
            if command["status"] == "completed":
                self.lists["radarr"]["/api/v3/indexer"] = [
                    {"name": item["name"]}
                    for item in self.lists["prowlarr"]["/api/v1/indexer"]
                    if item.get("categories", []) and 2000 in item["categories"]
                ]
                for item in self.lists["radarr"]["/api/v3/indexer"]:
                    item["name"] += " (Prowlarr)"
            return httpx.Response(201, json=command)
        if path.startswith("/api/v1/command/"):
            command_id = int(path.rsplit("/", 1)[-1])
            return httpx.Response(200, json=self.commands[command_id - 1])
        lists = self.lists.get(service, {})
        if path in lists:
            if method == "GET":
                return httpx.Response(200, json=lists[path])
            if method == "POST":
                self.writes += 1
                body = json.loads(req.content)
                body["id"] = len(lists[path]) + 1
                for field in body.get("fields", []):
                    if field["name"] in {"password", "apiKey"}:
                        field["value"] = "********"
                lists[path].append(body)
                return httpx.Response(201, json=body)
        base, _, raw_id = path.rpartition("/")
        if method == "PUT" and base in lists and raw_id.isdigit():
            self.writes += 1
            body = json.loads(req.content)
            for field in body.get("fields", []):
                if field["name"] in {"password", "apiKey"}:
                    field["value"] = "********"
            lists[base] = [body if item["id"] == int(raw_id) else item for item in lists[base]]
            return httpx.Response(202, json=body)
        return httpx.Response(404)


class TestBootstrapArr(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.mount_patch = patch("homelab.sonarr.bootstrap.os.path.ismount", return_value=True)
        self.mount_patch.start()
        self.homelab_dir = Path(self.temp_dir.name)
        media = self.homelab_dir / "media"
        (media / "movies").mkdir(parents=True)
        (media / "tv").mkdir()
        for service, key in (("sonarr", "sonarr-key-1234"), ("radarr", "radarr-key-2345"), ("prowlarr", "prowlarr-key-5678")):
            config_dir = self.homelab_dir / service / "config"
            config_dir.mkdir(parents=True)
            (config_dir / "config.xml").write_text(f"<Config><ApiKey>{key}</ApiKey></Config>", encoding="utf-8")
        (self.homelab_dir / ".env").write_text(
            f"HOSTNAME_BASE=example.com\nMEDIA_DIR={media}\nHOMELAB_USERNAME=admin\n"
            "HOMELAB_PASSWORD=secretpw\nJELLYFIN_API_KEY=jf-token-9999\n",
            encoding="utf-8",
        )

    @override
    def tearDown(self) -> None:
        self.mount_patch.stop()
        self.temp_dir.cleanup()

    def test_config_resolves_radarr_key_url_and_movie_root(self) -> None:
        cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)
        assert cfg.radarr_url == "https://radarr.example.com"
        assert cfg.radarr_api_key == "radarr-key-2345"
        assert cfg.movie_root_folder == f"{self.homelab_dir}/media/movies"
        old = os.environ.get("RADARR_URL")
        os.environ["RADARR_URL"] = "http://radarr-custom:7878/"
        try:
            assert load_bootstrap_config(homelab_dir=self.homelab_dir).radarr_url == "http://radarr-custom:7878"
        finally:
            if old is None:
                os.environ.pop("RADARR_URL", None)
            else:
                os.environ["RADARR_URL"] = old

    def test_radarr_preflight_requires_identity_version_key_and_root(self) -> None:
        cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/v3/system/status":
                return httpx.Response(200, json={"appName": "Sonarr", "version": "4.0.0"})
            if req.url.path == "/api/v1/system/status":
                return httpx.Response(200, json={"version": "1.0.0"})
            if req.url.path == "/api/v2/auth/login":
                return httpx.Response(200, text="Ok.")
            if req.url.path == "/System/Info":
                return httpx.Response(200, json={})
            return httpx.Response(404)
        checks = check_preconditions(cfg, transport=httpx.MockTransport(handler))
        radarr = next(result for result in checks if result.name == "Radarr API")
        assert not radarr.ok and "Expected Radarr" in radarr.detail
        assert [result.name for result in checks] == ["Sonarr API", "Radarr API", "Prowlarr API", "qBittorrent Auth", "Jellyfin API Key", "Radarr Movie Root"]

        for response in (httpx.Response(200, json={"appName": "Radarr"}), httpx.Response(200, text="bad-json"), httpx.Response(401)):
            def failing(req: httpx.Request, bad: httpx.Response = response) -> httpx.Response:
                if req.url.host.startswith("radarr") and req.url.path == "/api/v3/system/status":
                    return bad
                return handler(req)
            result = next(r for r in check_preconditions(cfg, transport=httpx.MockTransport(failing)) if r.name == "Radarr API")
            assert not result.ok

        def unreachable(req: httpx.Request) -> httpx.Response:
            if req.url.host.startswith("radarr") and req.url.path == "/api/v3/system/status":
                raise httpx.ConnectError("connection refused", request=req)
            return handler(req)
        result = next(r for r in check_preconditions(cfg, transport=httpx.MockTransport(unreachable)) if r.name == "Radarr API")
        assert not result.ok and "Unreachable" in result.detail

        missing_key = cfg._replace(radarr_api_key=None)
        result = next(r for r in check_preconditions(missing_key, transport=httpx.MockTransport(handler)) if r.name == "Radarr API")
        assert not result.ok and "start radarr" in result.detail
        missing_root = cfg._replace(movie_root_folder=f"{self.homelab_dir}/absent")
        result = next(r for r in check_preconditions(missing_root, transport=httpx.MockTransport(handler)) if r.name == "Radarr Movie Root")
        assert not result.ok and "Missing directory" in result.detail

    def test_dry_run_apply_idempotence_and_sync_recovery(self) -> None:
        cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)
        server = _FakeServarrServer()
        server.lists["prowlarr"]["/api/v1/indexer"] = [
            {"id": 1, "name": "Movie Tracker", "definitionName": "tracker", "enable": True, "categories": [2000]},
            {"id": 2, "name": "Nyaa.si", "definitionName": "nyaasi", "enable": True, "categories": [2000]},
        ]
        server.lists["radarr"]["/api/v3/indexer"] = [
            {"id": 1, "name": "Movie Tracker (Prowlarr)"},
            {"id": 2, "name": "Nyaa.si (Prowlarr)"},
        ]
        transport = httpx.MockTransport(server.handle)
        dry = run_reconciliation(cfg, dry_run=True, transport=transport)
        assert any(s.name == "Sonarr Episode Naming" and s.changed for s in dry)
        assert any(s.name == "Radarr Movie Naming" and s.changed for s in dry)
        assert "tmdbid-123" in next(s.summary for s in dry if s.name == "Radarr Movie Naming")
        assert any(s.name == "Radarr RSS Sync" and s.changed for s in dry)
        assert not next(s for s in dry if s.name == "Prowlarr -> Radarr Indexer Sync").changed
        assert server.writes == 0 and server.test_calls == 0 and server.commands == []

        applied = run_reconciliation(cfg, dry_run=False, transport=transport)
        sonarr_naming = server.configs["sonarr"]["/api/v3/config/naming"]
        assert sonarr_naming["seriesFolderFormat"] == "{Series TitleYear} [tvdbid-{TvdbId}]"
        assert sonarr_naming["seasonFolderFormat"] == "Season {season:00}"
        assert next(s for s in applied if s.name == "Sonarr Episode Naming").changed
        assert server.commands == []
        assert server.lists["radarr"]["/api/v3/rootfolder"][0]["path"] == cfg.movie_root_folder
        assert server.lists["radarr"]["/api/v3/downloadclient"][0]["fields"][-1]["value"] == "radarr"
        assert server.configs["radarr"]["/api/v3/config/indexer"]["rssSyncInterval"] == 60
        naming = server.configs["radarr"]["/api/v3/config/naming"]
        assert naming["renameMovies"] is True
        assert naming["movieFolderFormat"].endswith("[tmdbid-{TmdbId}]")
        assert next(s for s in applied if s.name == "Radarr Movie Naming").changed
        assert next(s for s in applied if s.name == "Radarr RSS Sync").changed
        assert not next(s for s in applied if s.name == "Prowlarr -> Radarr Indexer Sync").changed

        rerun = run_reconciliation(cfg, dry_run=False, transport=transport)
        assert all(not step.changed for step in rerun)
        assert len(server.commands) == 0

        # Simulate a missing synced record and a failed sync; the next run retries it.
        server.lists["radarr"]["/api/v3/indexer"].pop()
        server.next_command_status = "failed"
        with self.assertRaisesRegex(RuntimeError, "ApplicationIndexerSync command 1 failed"):
            run_reconciliation(cfg, dry_run=False, transport=transport)
        recovery = run_reconciliation(cfg, dry_run=False, transport=transport)
        assert next(s for s in recovery if s.name == "Prowlarr -> Radarr Indexer Sync").changed
        assert len(server.commands) == 2

    def test_indexer_matching_strips_only_the_exact_prowlarr_suffix(self) -> None:
        source = {"name": "The Pirate Bay"}
        assert _same_indexer(source, {"name": "The Pirate Bay (Prowlarr)"})
        assert not _same_indexer(source, {"name": "The Pirate Bay (Prowlarr Clone)"})
        assert not _same_indexer(source, {"name": "The Pirate Bay (Other)"})
        assert _same_indexer(
            {"name": "Indexer A", "definitionName": "stable-id"},
            {"name": "Indexer B", "definitionName": "stable-id"},
        )
        assert not _same_indexer(
            {"name": "Indexer A", "definitionName": "stable-id"},
            {"name": "Indexer A", "definitionName": "different-id"},
        )

    def test_reconciliation_requires_all_arr_keys_before_requests(self) -> None:
        cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)._replace(radarr_api_key=None)
        with self.assertRaisesRegex(RuntimeError, "Radarr.*API keys are required"):
            run_reconciliation(cfg, dry_run=True, transport=httpx.MockTransport(lambda _r: httpx.Response(500)))

    def test_rejected_provider_test_fails_without_echoing_credentials(self) -> None:
        cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)
        server = _FakeServarrServer()
        server.reject_tests = True
        with self.assertRaisesRegex(
            RuntimeError, r"Sonarr -> qBittorrent provider test failed \(HTTP 500\)"
        ) as error:
            run_reconciliation(cfg, dry_run=False, transport=httpx.MockTransport(server.handle))
        assert "secretpw" not in str(error.exception)


if __name__ == "__main__":
    unittest.main()
