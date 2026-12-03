"""Tests for Sonarr and Prowlarr bootstrap configuration and reconciliation."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, override

import httpx

from homelab.sonarr.bootstrap import (
    check_preconditions,
    load_bootstrap_config,
    parse_env_file,
    read_xml_api_key,
    reconcile_sonarr_media_management,
    reconcile_sonarr_root_folder,
    run_reconciliation,
)


class _FakeServarrServer:
    """In-memory fake for Sonarr + Prowlarr REST endpoints used by unit tests."""

    def __init__(self) -> None:
        self.configs: dict[str, dict[str, Any]] = {
            "/api/v3/config/mediamanagement": {"copyUsingHardlinks": False},
            "/api/v3/config/naming": {
                "renameEpisodes": False,
                "seriesFolderFormat": "{Series Title}",
                "seasonFolderFormat": "Season {season}",
                "specialsFolderFormat": "Specials",
                "standardEpisodeFormat": "{Series Title} - S{season:00}E{episode:00} - {Episode Title}",
            },
            "/api/v3/config/indexer": {"rssSyncInterval": 15},
        }
        self.lists: dict[str, list[dict[str, Any]]] = {
            "/api/v3/rootfolder": [],
            "/api/v3/downloadclient": [],
            "/api/v3/notification": [],
            "/api/v1/applications": [],
            "/api/v1/indexer": [],
        }
        self.health: dict[str, list[dict[str, Any]]] = {"/api/v3/health": [], "/api/v1/health": []}
        self.commands: list[dict[str, Any]] = []
        self.test_calls = 0

    def handle(self, req: httpx.Request) -> httpx.Response:
        path, method = req.url.path, req.method
        if path in self.configs:
            if method == "PUT":
                self.configs[path] = json.loads(req.content)
            return httpx.Response(200, json=self.configs[path])
        if path in self.health:
            return httpx.Response(200, json=self.health[path])
        if path.endswith("/test"):
            self.test_calls += 1
            return httpx.Response(200, json={})
        if path == "/api/v1/indexer/schema":
            return httpx.Response(200, json=[{"definitionName": "nyaasi", "fields": []}])
        if path == "/api/v1/command" and method == "POST":
            self.commands.append(json.loads(req.content))
            return httpx.Response(201, json={})
        return self._handle_collection(path, method, req)

    def _handle_collection(self, path: str, method: str, req: httpx.Request) -> httpx.Response:
        if path in self.lists:
            if method == "GET":
                return httpx.Response(200, json=self.lists[path])
            if method == "POST":
                body = json.loads(req.content)
                body["id"] = len(self.lists[path]) + 1
                for field in body.get("fields", []):
                    if field["name"] in {"password", "apiKey"}:
                        field["value"] = "********"
                self.lists[path].append(body)
                return httpx.Response(201, json=body)
        base, _, raw_id = path.rpartition("/")
        if method == "PUT" and base in self.lists and raw_id.isdigit():
            body = json.loads(req.content)
            for field in body.get("fields", []):
                if field["name"] in {"password", "apiKey"}:
                    field["value"] = "********"
            self.lists[base] = [body if item["id"] == int(raw_id) else item for item in self.lists[base]]
            return httpx.Response(202, json=body)
        return httpx.Response(404)


class TestBootstrapArr(unittest.TestCase):
    """Unit tests for config loading, preconditions, and idempotent API reconciliation."""

    @override
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.homelab_dir = Path(self.temp_dir.name)
        (self.homelab_dir / "sonarr" / "config").mkdir(parents=True)
        (self.homelab_dir / "prowlarr" / "config").mkdir(parents=True)
        (self.homelab_dir / "sonarr" / "config" / "config.xml").write_text(
            "<Config><ApiKey>sonarr-key-1234</ApiKey></Config>",
            encoding="utf-8",
        )
        (self.homelab_dir / "prowlarr" / "config" / "config.xml").write_text(
            "<Config><ApiKey>prowlarr-key-5678</ApiKey></Config>",
            encoding="utf-8",
        )
        (self.homelab_dir / ".env").write_text(
            "HOSTNAME_BASE=example.com\n"
            "MEDIA_DIR=/srv/storage/media\n"
            "HOMELAB_USERNAME=admin\n"
            "HOMELAB_PASSWORD=secretpw\n"
            "JELLYFIN_API_KEY=jf-token-9999\n",
            encoding="utf-8",
        )

    @override
    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_load_bootstrap_config_respects_media_dir_and_xml(self) -> None:
        old_env = os.environ.copy()
        try:
            for k in ("MEDIA_DIR", "HOSTNAME_BASE", "SONARR_API_KEY", "PROWLARR_API_KEY"):
                os.environ.pop(k, None)
            cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)
            assert cfg.media_dir == "/srv/storage/media"
            assert cfg.tv_root_folder == "/srv/storage/media/tv"
            assert cfg.sonarr_url == "https://sonarr.example.com"
            assert cfg.prowlarr_url == "https://prowlarr.example.com"
            assert cfg.sonarr_api_key == "sonarr-key-1234"
            assert cfg.prowlarr_api_key == "prowlarr-key-5678"
            assert cfg.jellyfin_api_key == "jf-token-9999"
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_corrupted_xml_and_empty_env_handled_gracefully(self) -> None:
        (self.homelab_dir / "sonarr" / "config" / "config.xml").write_text("<<not-xml", encoding="utf-8")
        (self.homelab_dir / ".env").write_text("", encoding="utf-8")
        assert read_xml_api_key(self.homelab_dir / "sonarr" / "config" / "config.xml") is None
        assert parse_env_file(self.homelab_dir / ".env") == {}

    def test_preconditions_pass_and_fail_cleanly(self) -> None:
        cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)
        ok_routes: dict[str, httpx.Response] = {
            "/api/v3/system/status": httpx.Response(200, json={"version": "4.0.0"}),
            "/api/v1/system/status": httpx.Response(200, json={"version": "1.0.0"}),
            "/api/v2/auth/login": httpx.Response(200, text="Ok."),
            "/System/Info": httpx.Response(200, json={"ServerName": "JF"}),
        }
        checks = check_preconditions(
            cfg,
            transport=httpx.MockTransport(lambda r: ok_routes.get(r.url.path, httpx.Response(404))),
        )
        assert [c.name for c in checks] == ["Sonarr API", "Prowlarr API", "qBittorrent Auth", "Jellyfin API Key"]
        assert all(c.ok for c in checks)

        fail_routes = {**ok_routes, "/api/v2/auth/login": httpx.Response(200, text="Fails.")}
        checks_fail = check_preconditions(
            cfg,
            transport=httpx.MockTransport(lambda r: fail_routes.get(r.url.path, httpx.Response(404))),
        )
        qbit_res = next(c for c in checks_fail if c.name == "qBittorrent Auth")
        assert not qbit_res.ok
        assert "auth --apply --services qbittorrent" in qbit_res.detail

    def test_reconciliation_dry_run_is_pure_get_and_apply_is_idempotent(self) -> None:
        cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)
        server = _FakeServarrServer()
        transport = httpx.MockTransport(server.handle)

        # 1. Dry-run reports all 8 changes without mutating state
        dry_res = run_reconciliation(cfg, dry_run=True, transport=transport)
        assert len(dry_res) == 8
        assert all(r.changed for r in dry_res)
        assert server.lists["/api/v3/rootfolder"] == []
        assert server.test_calls == 0

        # 2. Apply mutates all 8 resources
        apply_res = run_reconciliation(cfg, dry_run=False, transport=transport)
        assert all(r.changed for r in apply_res)
        assert server.lists["/api/v3/rootfolder"][0]["path"] == cfg.tv_root_folder
        assert server.configs["/api/v3/config/naming"]["seriesFolderFormat"] == "{Series TitleYear}"
        assert server.configs["/api/v3/config/naming"]["seasonFolderFormat"] == "Season {season:00}"
        assert server.configs["/api/v3/config/naming"]["specialsFolderFormat"] == "Season 00"
        assert server.configs["/api/v3/config/naming"]["renameEpisodes"] is True
        assert len(server.commands) == 1

        # 3. Subsequent dry-run makes 0 POST /test calls and reports 0 changes
        dry_after = run_reconciliation(cfg, dry_run=True, transport=transport)
        assert all(not r.changed for r in dry_after)
        assert server.test_calls == 0

        # 4. Subsequent --apply runs /test verification and makes 0 mutations
        rerun_res = run_reconciliation(cfg, dry_run=False, transport=transport)
        assert all(not r.changed for r in rerun_res)
        assert server.test_calls == 3

        # 5. Health warning triggers drift detection in dry-run
        server.health["/api/v3/health"] = [{"source": "DownloadClientCheck", "type": "error"}]
        unhealthy_dry = run_reconciliation(cfg, dry_run=True, transport=transport)
        qbit_step = next(s for s in unhealthy_dry if s.name == "Sonarr -> qBittorrent")
        assert qbit_step.changed is True

    def test_shared_client_end_to_end(self) -> None:
        cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)
        server = _FakeServarrServer()
        seen_requests: list[tuple[str, str, str | None]] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen_requests.append((req.url.host, req.url.path, req.headers.get("X-Api-Key")))
            if req.url.path == "/api/v3/system/status":
                return httpx.Response(200, json={"version": "4.0.0"})
            if req.url.path == "/api/v1/system/status":
                return httpx.Response(200, json={"version": "1.0.0"})
            if req.url.path == "/api/v2/auth/login":
                return httpx.Response(200, text="Ok.")
            if req.url.path == "/System/Info":
                return httpx.Response(200, json={"ServerName": "JF"})
            return server.handle(req)

        with httpx.Client(transport=httpx.MockTransport(handler)) as shared_client:
            checks = check_preconditions(cfg, client=shared_client)
            assert all(c.ok for c in checks)
            steps = run_reconciliation(cfg, dry_run=False, client=shared_client)
            assert len(steps) == 8
            assert all(s.changed for s in steps)

        assert ("sonarr.example.com", "/api/v3/config/mediamanagement", "sonarr-key-1234") in seen_requests
        assert ("prowlarr.example.com", "/api/v1/applications", "prowlarr-key-5678") in seen_requests

    def test_malformed_json_payload_raises_runtime_error(self) -> None:
        for body in ("null", "[]", "{not-json"):
            transport = httpx.MockTransport(lambda _r, b=body: httpx.Response(200, text=b))
            err_msg = ""
            with httpx.Client(base_url="https://sonarr.example.com", transport=transport) as client:
                try:
                    reconcile_sonarr_media_management(client, dry_run=True)
                except RuntimeError as exc:
                    err_msg = str(exc)
            assert "Unexpected JSON payload" in err_msg

        list_bad_transport = httpx.MockTransport(lambda _r: httpx.Response(200, text="{}"))
        list_err = ""
        with httpx.Client(base_url="https://sonarr.example.com", transport=list_bad_transport) as client:
            try:
                reconcile_sonarr_root_folder(client, "/srv/storage/media/tv", dry_run=True)
            except RuntimeError as exc:
                list_err = str(exc)
        assert "Unexpected JSON payload" in list_err

    def test_invalid_utf8_bytes_in_env_and_xml(self) -> None:
        (self.homelab_dir / ".env").write_bytes(b"\xff\xfe\x00invalid")
        (self.homelab_dir / "sonarr" / "config" / "config.xml").write_bytes(b"\xff\xfe<Config/>")
        assert parse_env_file(self.homelab_dir / ".env") == {}
        assert read_xml_api_key(self.homelab_dir / "sonarr" / "config" / "config.xml") is None
