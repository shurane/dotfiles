from __future__ import annotations

from pathlib import Path

from homelab_media.executor import ExecutionSummary, _create_hardlink


def test_identity_mismatch_removes_link_created_by_attempt(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target" / "file"
    source.write_text("source")

    def changed_source_link(_source: Path, target_path: Path) -> None:
        target_path.write_text("replacement")

    monkeypatch.setattr("homelab_media.executor.os.link", changed_source_link)
    summary = ExecutionSummary()
    assert not _create_hardlink(source, target, (source.stat().st_dev, source.stat().st_ino), summary)
    assert not target.exists()
    assert any("identity mismatch" in error for error in summary.errors)
