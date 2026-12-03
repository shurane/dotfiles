"""Unit and integration tests for POSIX media scanner and hardlink executor."""

from __future__ import annotations

import os
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from conftest import make_sparse_video as _make_dummy_video
from conftest import make_test_config as _make_config
from homelab_media.clients.qbittorrent import QBittorrentClient
from homelab_media.clients.tmdb import TmdbClient, TmdbMatch
from homelab_media.executor import execute_sync
from homelab_media.models import ActionType, TorrentItem
from homelab_media.renderer import render_gap_report
from homelab_media.scanner import scan_media_gaps
from rich.console import Console


def _force_scandir_order(
    monkeypatch: pytest.MonkeyPatch,
    directory: Path,
    names: list[str],
) -> None:
    real_scandir = os.scandir

    class OrderedScandir:
        def __init__(self, path: str | os.PathLike[str]) -> None:
            self.path = path

        def __enter__(self):
            with real_scandir(self.path) as entries:
                by_name = {entry.name: entry for entry in entries}
            return iter(by_name[name] for name in names)

        def __exit__(self, *_exc: object) -> None:
            return None

    def ordered_scandir(path: str | os.PathLike[str] = "."):
        if Path(path) == directory:
            return OrderedScandir(path)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", ordered_scandir)


def _force_same_inode_on_different_devices(monkeypatch: pytest.MonkeyPatch, config) -> None:
    real_stat = os.stat

    def device_stat(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> os.stat_result:
        result = real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        target_path = Path(os.fsdecode(os.fspath(path)))
        if target_path.is_relative_to(config.media_dir):
            device = 1
        elif target_path.is_relative_to(config.torrents_dir):
            device = 2
        else:
            return result
        values = list(result)
        values[2] = device
        return os.stat_result(values)

    monkeypatch.setattr(os, "stat", device_stat)


def test_inode_alias_discovery_marks_already_synced(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    src = cfg.torrents_tv_dir / "Anpanman (1988)" / "Anpanman.S01E01.mkv"
    dst = cfg.media_tv_dir / "Soreike! Anpanman (1988)" / "Season 01" / "S01E01.mkv"
    _make_dummy_video(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.link(src, dst)

    report = scan_media_gaps(cfg, use_qbittorrent=False)
    assert report.already_synced_count == 1
    assert report.ready_to_sync == []


def test_equal_inode_on_different_devices_is_a_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    source = cfg.torrents_movies_dir / "Supergirl.2026.1080p.mkv"
    target = cfg.media_movies_dir / "Supergirl (2026)" / "Supergirl (2026).mkv"
    _make_dummy_video(source)
    _make_dummy_video(target)
    _force_same_inode_on_different_devices(monkeypatch, cfg)

    report = scan_media_gaps(cfg, use_qbittorrent=False)

    assert report.already_synced_count == 0
    assert len(report.conflicts) == 1
    assert report.conflicts[0].target_file == target


def test_partial_season_fill_detects_missing_episode(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    show_dir = cfg.torrents_tv_dir / "Ramy.S01.1080p"
    ep5 = show_dir / "Ramy.S01E05.mkv"
    ep6 = show_dir / "Ramy.S01E06.mkv"
    _make_dummy_video(ep5)
    _make_dummy_video(ep6)

    media_season = cfg.media_tv_dir / "Ramy (2019)" / "Season 01"
    media_season.mkdir(parents=True)
    os.link(ep5, media_season / "S01E05.mkv")

    report = scan_media_gaps(cfg, use_qbittorrent=False)
    assert report.already_synced_count == 1
    assert len(report.ready_to_sync) == 1
    action = report.ready_to_sync[0]
    assert action.source_file == ep6
    assert action.target_file == media_season / "S01E06.mkv"
    assert action.episode == 6


def test_in_progress_torrents_protected(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    _make_dummy_video(cfg.torrents_tv_dir / "Journal.with.Witch.2026" / "Ep01.mkv")
    _make_dummy_video(cfg.torrents_movies_dir / "The.Lego.Movie.2014.mkv")

    mock_qb = MagicMock(spec=QBittorrentClient)
    mock_qb.fetch_torrents.return_value = (
        True,
        [
            TorrentItem(
                hash="aaa",
                name="Journal.with.Witch.2026",
                progress=0.45,
                state="downloading",
            ),
            TorrentItem(
                hash="bbb",
                name="The.Lego.Movie.2014.mkv",
                progress=1.0,
                state="stalledUP",
            ),
        ],
    )

    report = scan_media_gaps(cfg, qb_client=mock_qb, use_qbittorrent=True)
    assert report.qbittorrent_online is True
    assert len(report.in_progress) == 1
    assert report.in_progress[0].name == "Journal.with.Witch.2026"
    assert len(report.ready_to_sync) == 1
    assert report.ready_to_sync[0].torrent_name == "The.Lego.Movie.2014.mkv"


@pytest.mark.parametrize(
    "entry_order",
    [
        ["Show.Active.S01E02.mkv.!qB", ".syncignore", "Show.Active.S01E01.mkv", "Show.Active.S01E03.mkv"],
        [".syncignore", "Show.Active.S01E02.mkv.!qB", "Show.Active.S01E01.mkv", "Show.Active.S01E03.mkv"],
    ],
    ids=["partial-marker-first", "partial-marker-after-ignore"],
)
def test_in_progress_torrent_scans_completed_files_and_applies_syncignore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry_order: list[str],
) -> None:
    cfg = _make_config(tmp_path)
    torrent_name = "Show.Active.2026"
    show = cfg.torrents_tv_dir / torrent_name
    complete_keep = "Show.Active.S01E01.mkv"
    partial = "Show.Active.S01E02.mkv.!qB"
    complete_ignore = "Show.Active.S01E03.mkv"
    _make_dummy_video(show / complete_keep)
    (show / partial).write_bytes(b"partial")
    _make_dummy_video(show / complete_ignore)
    (show / ".syncignore").write_text("*E03*\n", encoding="utf-8")
    _force_scandir_order(monkeypatch, show, entry_order)

    mock_qb = MagicMock(spec=QBittorrentClient)
    mock_qb.fetch_torrents.return_value = (
        True,
        [TorrentItem(hash="active", name=torrent_name, progress=0.5, state="downloading")],
    )
    mock_qb.fetch_completed_files.return_value = (
        {f"{torrent_name}/{complete_keep}", f"{torrent_name}/{complete_ignore}"},
        3,
    )
    mock_qb.fetch_completed_files_many.return_value = {
        "active": ({f"{torrent_name}/{complete_keep}", f"{torrent_name}/{complete_ignore}"}, 3)
    }

    report = scan_media_gaps(cfg, qb_client=mock_qb)

    assert [action.source_file.name for action in report.ready_to_sync] == [complete_keep]
    assert [action.source_file.name for action in report.ignored_items] == [complete_ignore]
    assert not any(action.source_file.name == partial for action in report.ready_to_sync)


@pytest.mark.parametrize(
    "entry_order",
    [
        ["Show.Active.S01E02.mkv.!qB", ".syncignore", "Show.Active.S01E01.mkv"],
        [".syncignore", "Show.Active.S01E02.mkv.!qB", "Show.Active.S01E01.mkv"],
    ],
    ids=["partial-marker-first", "partial-marker-after-ignore"],
)
def test_in_progress_torrent_with_empty_syncignore_is_fully_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry_order: list[str],
) -> None:
    cfg = _make_config(tmp_path)
    torrent_name = "Show.Active.2026"
    show = cfg.torrents_tv_dir / torrent_name
    complete = "Show.Active.S01E01.mkv"
    partial = "Show.Active.S01E02.mkv.!qB"
    _make_dummy_video(show / complete)
    (show / partial).write_bytes(b"partial")
    (show / ".syncignore").write_text("# intentionally ignore the full torrent\n", encoding="utf-8")
    _force_scandir_order(monkeypatch, show, entry_order)

    mock_qb = MagicMock(spec=QBittorrentClient)
    mock_qb.fetch_torrents.return_value = (
        True,
        [TorrentItem(hash="active", name=torrent_name, progress=0.5, state="downloading")],
    )
    mock_qb.fetch_completed_files.return_value = ({f"{torrent_name}/{complete}"}, 2)
    mock_qb.fetch_completed_files_many.return_value = {"active": ({f"{torrent_name}/{complete}"}, 2)}

    report = scan_media_gaps(cfg, qb_client=mock_qb)

    assert report.ready_to_sync == []
    assert len(report.ignored_items) == 1
    assert report.ignored_items[0].source_file.name == ".syncignore"


def test_offline_qbittorrent_fallback_and_untracked_items(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    _make_dummy_video(cfg.torrents_movies_dir / "Ponyo.2008.1080p.mkv")

    mock_qb = MagicMock(spec=QBittorrentClient)
    mock_qb.fetch_torrents.return_value = (False, [])

    report = scan_media_gaps(cfg, qb_client=mock_qb, use_qbittorrent=True)
    assert report.qbittorrent_online is False
    assert len(report.ready_to_sync) == 1
    assert report.ready_to_sync[0].tracked_by_qbittorrent is False


def test_conflict_detection_never_overwrites(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    src = cfg.torrents_movies_dir / "Supergirl.2026.1080p.mkv"
    dst = cfg.media_movies_dir / "Supergirl (2026)" / "Supergirl (2026).mkv"
    _make_dummy_video(src)
    _make_dummy_video(dst)

    report = scan_media_gaps(cfg, use_qbittorrent=False)
    assert report.ready_to_sync == []
    assert len(report.conflicts) == 1
    assert report.conflicts[0].action_type == ActionType.CONFLICT
    assert report.conflicts[0].reason == "TARGET_EXISTS_DIFFERENT_INODE"

    forced = report.conflicts[0].model_copy(update={"action_type": ActionType.SYNC})
    summary = execute_sync([forced], cfg)
    assert summary.linked_count == 0
    assert len(summary.errors) == 1
    assert "Conflict" in summary.errors[0]


def test_symlink_refusal(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    real_file = tmp_path / "outside.mkv"
    _make_dummy_video(real_file)
    symlink_path = cfg.torrents_movies_dir / "Fake.Movie.2024.mkv"
    symlink_path.symlink_to(real_file)

    report = scan_media_gaps(cfg, use_qbittorrent=False)
    assert report.ready_to_sync == []


def test_execute_sync_and_idempotency(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    src = cfg.torrents_movies_dir / "The.Lego.Batman.Movie.2017.1080p.mkv"
    _make_dummy_video(src)

    report1 = scan_media_gaps(cfg, use_qbittorrent=False)
    assert len(report1.ready_to_sync) == 1

    dry_summary = execute_sync(report1.ready_to_sync, cfg, dry_run=True)
    assert dry_summary.linked_count == 1
    assert not (cfg.media_movies_dir / "The Lego Batman Movie (2017)").exists()

    real_summary = execute_sync(report1.ready_to_sync, cfg, dry_run=False)
    assert real_summary.linked_count == 1
    assert real_summary.errors == []
    target = cfg.media_movies_dir / "The Lego Batman Movie (2017)" / "The Lego Batman Movie (2017).mkv"
    assert target.exists()
    assert target.stat().st_ino == src.stat().st_ino

    report2 = scan_media_gaps(cfg, use_qbittorrent=False)
    assert report2.ready_to_sync == []
    assert report2.already_synced_count == 1


def test_tmdb_resolves_missing_year_show(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    src = cfg.torrents_tv_dir / "[SubsPlease] Kore Kaite Shine (01-12)" / "[SubsPlease] Kore Kaite Shine - 01.mkv"
    _make_dummy_video(src)

    mock_tmdb = MagicMock(spec=TmdbClient)
    mock_tmdb.is_configured = True
    mock_tmdb.resolve.return_value = (
        TmdbMatch(tmdb_id=99999, title="Kore Kaite Shine", original_title="これ描いて死ね", year=2026),
        [],
    )

    report = scan_media_gaps(cfg, tmdb_client=mock_tmdb, use_qbittorrent=False)
    assert report.flagged_for_review == []
    assert len(report.ready_to_sync) == 1
    assert report.ready_to_sync[0].reason == "TMDB_MATCH"
    assert (
        report.ready_to_sync[0].target_file
        == cfg.media_tv_dir / "Kore Kaite Shine (2026)" / "Season 01" / "S01E01.mkv"
    )


def test_tmdb_ambiguous_populates_review_candidates(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    src = cfg.torrents_movies_dir / "Dune.1080p.mkv"
    _make_dummy_video(src)

    mock_tmdb = MagicMock(spec=TmdbClient)
    mock_tmdb.is_configured = True
    mock_tmdb.resolve.return_value = (
        None,
        [
            TmdbMatch(tmdb_id=438631, title="Dune", original_title="Dune", year=2021),
            TmdbMatch(tmdb_id=841, title="Dune", original_title="Dune", year=1984),
        ],
    )

    report = scan_media_gaps(cfg, tmdb_client=mock_tmdb, use_qbittorrent=False)
    assert report.ready_to_sync == []
    assert len(report.flagged_for_review) == 1
    rev = report.flagged_for_review[0]
    assert len(rev.candidates) == 2
    assert "Dune (2021)" in rev.candidates[0].description
    assert "Dune (1984)" in rev.candidates[1].description


def test_pruned_extra_dirs_reported_in_skipped_extras(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    movie_dir = cfg.torrents_movies_dir / "Cars (2006)"
    _make_dummy_video(movie_dir / "Cars (2006).mkv")
    _make_dummy_video(movie_dir / "Featurettes" / "Deleted Scenes.mkv")

    report = scan_media_gaps(cfg, use_qbittorrent=False)
    assert len(report.ready_to_sync) == 1
    assert any(s.reason == "BLACKLISTED_DIR:Featurettes" for s in report.skipped_extras)


def test_end_to_end_realistic_library_sync_and_render(tmp_path: Path) -> None:
    """Anonymized end-to-end test covering reasons, conflicts, in-progress, and --verbose output."""
    cfg = _make_config(tmp_path)

    # 1. Existing synced movie + movie with pruned Featurettes and Sample
    existing_movie = cfg.torrents_movies_dir / "Movie.Existing.2012.1080p"
    _make_dummy_video(existing_movie / "Movie.Existing.2012.1080p.mkv")
    _make_dummy_video(existing_movie / "Movie.Existing.2012.Sample.mkv")
    _make_dummy_video(existing_movie / "Featurettes" / "MakingOf.mkv")
    (existing_movie / "readme.txt").write_text("info", encoding="utf-8")
    (cfg.media_movies_dir / "Movie Existing (2012)").mkdir(parents=True)
    os.link(
        existing_movie / "Movie.Existing.2012.1080p.mkv",
        cfg.media_movies_dir / "Movie Existing (2012)" / "Movie Existing (2012).mkv",
    )

    # 2. Unsynced movies (parsed) + 1 movie conflict (existing different inode)
    _make_dummy_video(cfg.torrents_movies_dir / "Movie One (2014) [2160p]" / "Movie.One.2014.mkv")
    _make_dummy_video(cfg.torrents_movies_dir / "Movie Two (2026) [1080p]" / "Movie.Two.2026.mp4")
    _make_dummy_video(cfg.torrents_movies_dir / "Movie.Conflict.2025.1080p.mkv")
    _make_dummy_video(cfg.media_movies_dir / "Movie Conflict (2025)" / "Movie Conflict (2025).mkv")

    # 3. Partial TV season missing 1 episode (existing)
    show_alpha = cfg.torrents_tv_dir / "Show.Alpha.2019.S01.1080p"
    alpha_media = cfg.media_tv_dir / "Show Alpha (2019)" / "Season 01"
    alpha_media.mkdir(parents=True)
    for ep in range(1, 6):
        src = show_alpha / f"Show.Alpha.S01E{ep:02d}.mkv"
        _make_dummy_video(src)
        os.link(src, alpha_media / f"S01E{ep:02d}.mkv")
    _make_dummy_video(show_alpha / "Show.Alpha.S01E06.mkv")

    # 4. Full season TV show with year in torrent name (parsed)
    show_beta = cfg.torrents_tv_dir / "Show.Beta.2026.S01.1080p"
    for ep in range(1, 5):
        _make_dummy_video(show_beta / f"Show.Beta.S01E{ep:02d}.mkv")

    # 5. Missing-year anime resolved via TMDB (including colon sanitization)
    show_gamma = cfg.torrents_tv_dir / "[Group] Show Gamma (01-03) [Batch]"
    for ep in range(1, 4):
        _make_dummy_video(show_gamma / f"[Group] Show Gamma - {ep:02d} (1080p).mkv")

    show_delta = cfg.torrents_tv_dir / "Show Delta"
    for ep in range(1, 3):
        _make_dummy_video(show_delta / f"Show.Delta.S01E{ep:02d}.mkv")

    # 6. Semi-complete in-progress torrent (E01 complete -> ready to sync; E02 downloading -> protected)
    show_active = cfg.torrents_tv_dir / "Show.Active.2026"
    _make_dummy_video(show_active / "Show.Active.S01E01.mkv")
    _make_dummy_video(show_active / "Show.Active.S01E02.mkv")

    # 7. .syncignore directory exclusion
    show_ignored = cfg.torrents_tv_dir / "Show.Ignored.2024"
    _make_dummy_video(show_ignored / "Show.Ignored.S01E01.mkv")
    (show_ignored / ".syncignore").write_text("# Ignore entire folder\n", encoding="utf-8")

    # 8. Ambiguous missing-year movie -> Flagged for Review
    _make_dummy_video(cfg.torrents_movies_dir / "Movie.Ambiguous.1080p.mkv")

    mock_qb = MagicMock(spec=QBittorrentClient)
    mock_qb.fetch_torrents.return_value = (
        True,
        [
            TorrentItem(hash="1", name="Show.Active.2026", progress=0.62, state="downloading"),
            TorrentItem(hash="2", name="Show.Alpha.2019.S01.1080p", progress=1.0, state="stalledUP"),
        ],
    )
    mock_qb.fetch_completed_files.side_effect = lambda h: (
        ({"Show.Active.2026/Show.Active.S01E01.mkv"}, 2) if h == "1" else (set(), 0)
    )
    mock_qb.fetch_completed_files_many.side_effect = lambda hs: {h: mock_qb.fetch_completed_files(h) for h in hs}

    def _tmdb_side_effect(_kind, q: str):
        if "Gamma" in q:
            return TmdbMatch(tmdb_id=101, title="Show Gamma", original_title="Show Gamma", year=2026), []
        if "Delta" in q:
            return TmdbMatch(tmdb_id=102, title="Show Delta: Subtitle", original_title="Show Delta", year=2026), []
        return (
            None,
            [
                TmdbMatch(tmdb_id=201, title="Movie Ambiguous", original_title="Movie Ambiguous", year=2024),
                TmdbMatch(tmdb_id=202, title="Movie Ambiguous", original_title="Movie Ambiguous", year=1998),
            ],
        )

    mock_tmdb = MagicMock(spec=TmdbClient)
    mock_tmdb.is_configured = True
    mock_tmdb.resolve.side_effect = _tmdb_side_effect

    report1 = scan_media_gaps(cfg, qb_client=mock_qb, tmdb_client=mock_tmdb, use_qbittorrent=True)
    assert report1.already_synced_count == 6  # 1 movie + 5 Show Alpha episodes
    assert len(report1.in_progress) == 1
    assert any(i.source_file.name == ".syncignore" for i in report1.ignored_items)
    assert len(report1.flagged_for_review) == 1
    assert len(report1.conflicts) == 1
    assert report1.conflicts[0].reason == "TARGET_EXISTS_DIFFERENT_INODE"
    assert len(report1.ready_to_sync) == 13  # 2 movies + 1 Alpha + 4 Beta + 3 Gamma + 2 Delta + 1 Active E01
    assert not any(a.source_file.name == "Show.Active.S01E02.mkv" for a in report1.ready_to_sync)
    assert len(report1.skipped_extras) == 3  # Sample.mkv, Featurettes/, readme.txt

    reasons_by_torrent = {a.torrent_name: a.reason for a in report1.ready_to_sync}
    assert reasons_by_torrent["Movie One (2014) [2160p]"] == "PARSED_TITLE_YEAR"
    assert reasons_by_torrent["Show.Alpha.2019.S01.1080p"] == "EXACT_EXISTING_MATCH"
    assert reasons_by_torrent["Show Delta"] == "TMDB_MATCH"

    buf = StringIO()
    render_gap_report(
        report1,
        console=Console(file=buf, force_terminal=True, color_system="truecolor", width=180),
        verbose=True,
    )
    rendered = buf.getvalue()
    print(f"\n{rendered}")
    assert "movies/Movie One (2014)" in rendered
    assert "parsed" in rendered
    assert "tv/Show Alpha (2019)" in rendered
    assert "existing" in rendered
    assert "S01E06" in rendered
    assert "tv/Show Beta (2026)" in rendered
    assert "S01E01-E04" in rendered
    assert "tv/Show Delta - Subtitle (2026)" in rendered
    assert "tmdb" in rendered
    assert "Flagged for Review" in rendered
    assert "Movie Ambiguous (2024)" in rendered
    assert "Conflicts" in rendered
    assert "TARGET_EXISTS_DIFFERENT_INODE" in rendered
    assert "Skipped Extras & Auxiliary Files" in rendered
    assert "Featurettes/" in rendered
    assert "pruned dir" in rendered
    assert "Movie.Existing.2012.Sample.mkv" in rendered
    assert "sample" in rendered
    assert "readme.txt" in rendered
    assert "non-video" in rendered
    assert "Show.Ignored.2024/" in rendered
    assert ".syncignore" in rendered

    summary = execute_sync(report1.ready_to_sync, cfg, dry_run=False)
    assert summary.linked_count == 13
    assert summary.errors == []
    assert (alpha_media / "S01E06.mkv").stat().st_ino == (show_alpha / "Show.Alpha.S01E06.mkv").stat().st_ino

    report2 = scan_media_gaps(cfg, qb_client=mock_qb, tmdb_client=mock_tmdb, use_qbittorrent=True)
    assert report2.ready_to_sync == []
    assert report2.already_synced_count == 19
    assert len(report2.conflicts) == 1


def test_incremental_in_progress_torrent_sync(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    show = cfg.torrents_tv_dir / "Incremental.Show.2026"
    for ep in range(1, 10):
        _make_dummy_video(show / f"Incremental.Show.2026.S01E{ep:02d}.mkv")

    completed_eps: set[int] = set()
    torrent_progress = 0.0
    torrent_state = "downloading"

    mock_qb = MagicMock(spec=QBittorrentClient)
    mock_qb.fetch_torrents.side_effect = lambda: (
        True,
        [TorrentItem(hash="inc", name="Incremental.Show.2026", progress=torrent_progress, state=torrent_state)],
    )
    mock_qb.fetch_completed_files.side_effect = lambda _h: (
        {f"Incremental.Show.2026/Incremental.Show.2026.S01E{ep:02d}.mkv" for ep in completed_eps},
        9,
    )
    mock_qb.fetch_completed_files_many.side_effect = lambda hs: {h: mock_qb.fetch_completed_files(h) for h in hs}

    # Initial: 0/9 complete -> all 9 protected
    r0 = scan_media_gaps(cfg, qb_client=mock_qb, use_qbittorrent=True)
    assert r0.ready_to_sync == []
    assert len(r0.in_progress) == 1

    # Incremental batches: +1, +2, +3, +2, +1 = 9 episodes
    batches = [(1,), (2, 3), (4, 5, 6), (7, 8), (9,)]
    synced_so_far = 0
    for batch in batches:
        completed_eps.update(batch)
        torrent_progress = len(completed_eps) / 9.0
        if len(completed_eps) == 9:
            torrent_state = "stalledUP"
        rep = scan_media_gaps(cfg, qb_client=mock_qb, use_qbittorrent=True)
        assert len(rep.ready_to_sync) == len(batch)
        assert rep.already_synced_count == synced_so_far
        summary = execute_sync(rep.ready_to_sync, cfg, dry_run=False)
        assert summary.linked_count == len(batch)
        synced_so_far += len(batch)

    # Final run: torrent 100% complete, all 9 already synced
    final = scan_media_gaps(cfg, qb_client=mock_qb, use_qbittorrent=True)
    assert final.ready_to_sync == []
    assert final.in_progress == []
    assert final.already_synced_count == 9
