"""地域付き言語タグ、カタログのフォールバック、表示設定を確認する。"""

from pathlib import Path

import pytest

from markup_diff_review.localization import (
    translate,
    ngettext,
    pgettext,
    resolve_language,
    use_language,
)
from markup_diff_review.settings_repository import (
    ApplicationSettings,
    ApplicationSettingsRepository,
    read_display_language,
)


@pytest.mark.scenario("ADR-SC-057")
def test_adr_sc_057_language_selection_and_fallback(tmp_path: Path) -> None:
    """ADR-SC-057: tmp_pathの設定DBと実カタログで表示言語を確認する。"""
    for header in ("en-US", "en-GB", "en-CA", "en-AU", "fr;q=1, en-NZ;q=0.8"):
        assert resolve_language("auto", header) == "en"
    for header in ("fr", "", "*", "en;q=0", "en;q=invalid", "en;q=0.5, ja;q=0.7"):
        assert resolve_language("auto", header) == "ja"
    assert resolve_language("invalid", "en-ZA") == "en"
    assert resolve_language("ja", "en-US") == "ja"
    assert resolve_language("en", "ja") == "en"
    with use_language("en"):
        assert translate("設定を保存") == "Save settings"
        assert pgettext("diff-status", "変更") == "Modified"
        assert translate("変更") == "Changed"
        assert pgettext("missing-context", "変更") == "変更"
        assert (
            translate("テスト用の未翻訳項目 %(count)d件", count=2)
            == "テスト用の未翻訳項目 2件"
        )
        original = "%(first)s ～ %(last)s（%(count)s箇所）"
        assert ngettext(original, original, 1).endswith("location)")
        assert ngettext(original, original, 2).endswith("locations)")
    assert translate("設定を保存") == "設定を保存"
    path = tmp_path / "settings.sqlite3"
    assert read_display_language(path) == "auto"
    assert not path.exists()
    repository = ApplicationSettingsRepository(path)
    assert read_display_language(path) == "auto"
    repository.save(ApplicationSettings(), display_language="ja")
    assert read_display_language(path) == "ja"
    repository.save(ApplicationSettings())
    assert read_display_language(path) == "ja"
    repository.save(ApplicationSettings(), display_language="auto")
    assert read_display_language(path) == "auto"


@pytest.mark.scenario("ADR-SC-057")
def test_adr_sc_057_cli_language_override(tmp_path: Path) -> None:
    """ADR-SC-057: CLIからtmp_pathに英語の閲覧専用ZIPを生成する。"""
    import zipfile

    import typer
    from typer.testing import CliRunner

    from markup_diff_review.cli import main

    for name in ("old", "new"):
        site = tmp_path / name
        site.mkdir()
        (site / "guide.html").write_text(
            f'<article class="doc"><p>{name} content</p></article>', encoding="utf-8"
        )
    app = typer.Typer()
    app.command()(main)
    archive_path = tmp_path / "review.zip"
    result = CliRunner().invoke(
        app,
        [
            str(tmp_path / "old"),
            str(tmp_path / "new"),
            "--db",
            str(tmp_path / "comments.sqlite3"),
            "--log-file",
            str(tmp_path / "cli.log"),
            "--export-zip",
            str(archive_path),
            "--lang",
            "en",
        ],
    )
    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(archive_path) as archive:
        index = archive.read("index.html")
        assert b'<html lang="en">' in index
        assert b"Editable review" in index
        assert "assets/review-response.js" in archive.namelist()
        javascript = archive.read("assets/review-package.js")
        assert b"globalThis.markupDiffMessages = " in javascript
        assert b"Count: %(count)s" in javascript
        assert b"function _" in javascript
    assert not (tmp_path / "settings.sqlite3").exists() or (
        read_display_language(tmp_path / "settings.sqlite3") == "auto"
    )


@pytest.mark.scenario("ADR-SC-057")
def test_adr_sc_057_checks_catalogs_with_crlf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-057: tmp_pathでWindowsのCRLFチェックアウトを再現する。"""
    import shutil

    import update_localization

    checkout = tmp_path / "locales"
    shutil.copytree(update_localization.LOCALES, checkout)
    text_assets = sorted(
        path for path in checkout.rglob("*") if path.suffix in {".po", ".pot", ".json"}
    )
    crlf_assets = {}
    for path in text_assets:
        crlf_assets[path] = (
            path.read_text(encoding="utf-8").encode().replace(b"\n", b"\r\n")
        )
        path.write_bytes(crlf_assets[path])
    monkeypatch.setattr(update_localization, "LOCALES", checkout)
    assert update_localization.update_assets(check=True) == 0
    assert all(path.read_bytes() == data for path, data in crlf_assets.items())
