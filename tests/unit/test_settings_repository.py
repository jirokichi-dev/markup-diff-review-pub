"""保存先、移行優先順位、並行保存を検証する。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import threading

import pytest

from markup_diff_review import storage_paths
from markup_diff_review.models import ReviewSettings
from markup_diff_review.repository import CommentRepository
from markup_diff_review.settings_repository import (
    ApplicationSettings,
    ApplicationSettingsRepository,
)


@pytest.mark.scenario("ADR-SC-054")
def test_adr_sc_054_persists_original_compare_mode_without_changing_settings(
    tmp_path: Path,
) -> None:
    """ADR-SC-054: 同じDBの別インスタンスで表示モードを復元できる。"""
    path = tmp_path / "settings.sqlite3"
    first = ApplicationSettingsRepository(path)
    assert first.get_original_compare_mode() == "standard"
    assert first.save_original_compare_mode("focus")
    restarted = ApplicationSettingsRepository(path)
    assert restarted.get_original_compare_mode() == "focus"
    legacy = CommentRepository(tmp_path / "legacy.sqlite3")
    previous = ReviewSettings(True, True, True)
    legacy.save_review_settings(previous)
    assert restarted.for_comparison(legacy.db_path).review_settings == previous
    assert restarted.save_original_compare_mode("standard")
    assert first.get_original_compare_mode() == "standard"
    assert first.get().review_settings == previous


@pytest.mark.scenario("ADR-SC-054")
def test_adr_sc_054_defaults_to_standard_for_invalid_or_unavailable_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-054: 不正な値と読み書き不可の状態から標準へ復帰する。"""
    repository = ApplicationSettingsRepository(tmp_path / "settings.sqlite3")
    with closing(sqlite3.connect(repository.db_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE original_compare_preferences (id INTEGER, mode TEXT)"
        )
        connection.execute(
            "INSERT INTO original_compare_preferences VALUES (1, 'title-hidden')"
        )
    assert repository.get_original_compare_mode() == "standard"

    def unavailable() -> None:
        """表示設定DBの接続エラーを再現する。"""
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(repository, "_connect", unavailable)
    assert repository.get_original_compare_mode() == "standard"
    assert not repository.save_original_compare_mode("focus")


@pytest.mark.scenario("ADR-SC-051")
def test_adr_sc_051_settings_persistence_and_one_time_migration(tmp_path: Path) -> None:
    """ADR-SC-051: 初期表示では未保存を保ち、最初の旧DBだけを引き継ぐ。"""
    legacy = CommentRepository(tmp_path / "chosen-comments.sqlite3")
    old_value = ReviewSettings(True, False, True)
    legacy.save_review_settings(old_value)
    comment = legacy.add_comment("guide.html", "unchanged-id", "保存済みコメント")
    original = legacy.db_path.read_bytes()
    settings_path = tmp_path / "settings.sqlite3"
    repository = ApplicationSettingsRepository(settings_path)
    assert repository.get() == ApplicationSettings()
    with closing(sqlite3.connect(settings_path)) as connection, connection:
        assert connection.execute(
            "SELECT count(*) FROM application_settings"
        ).fetchone() == (0,)
    migrated = repository.for_comparison(legacy.db_path)
    assert migrated.review_settings == old_value
    assert migrated.document_suffixes == frozenset((".adoc", ".md", ".markdown"))
    assert legacy.db_path.read_bytes() == original
    other = CommentRepository(tmp_path / "other-comments.sqlite3")
    other.save_review_settings(ReviewSettings())
    restarted = ApplicationSettingsRepository(settings_path)
    assert restarted.for_comparison(other.db_path) == migrated
    assert legacy.get_comment(comment.id).body == "保存済みコメント"


@pytest.mark.scenario("ADR-SC-051")
def test_adr_sc_051_saved_settings_win_over_legacy_database(tmp_path: Path) -> None:
    """ADR-SC-051: 保存が先でも移行が先でも、明示保存の値を維持する。"""
    legacy = CommentRepository(tmp_path / "old.sqlite3")
    legacy.save_review_settings(ReviewSettings(True, True, True))
    repository = ApplicationSettingsRepository(tmp_path / "settings.sqlite3")
    saved = ApplicationSettings(False, True, ReviewSettings(False, False, False))
    barrier = threading.Barrier(2)

    def migrate() -> None:
        """引数なしで旧DB移行と設定保存を同時に開始する。"""
        barrier.wait(timeout=5)
        repository.for_comparison(legacy.db_path)

    def save() -> None:
        """引数なしで明示保存を旧DB移行と競合させる。"""
        barrier.wait(timeout=5)
        repository.save(saved)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = (executor.submit(migrate), executor.submit(save))
        for future in futures:
            future.result(timeout=10)
    assert repository.get() == saved
    assert repository.for_comparison(legacy.db_path) == saved


def test_first_new_database_commits_defaults_without_later_import(
    tmp_path: Path,
) -> None:
    """tmp_pathで最初の新規比較を確定した後、別DBを自動移行しない。"""
    repository = ApplicationSettingsRepository(tmp_path / "settings.sqlite3")
    missing = tmp_path / "new-comments.sqlite3"
    assert repository.for_comparison(missing) == ApplicationSettings()
    assert not missing.exists()
    legacy = CommentRepository(tmp_path / "old.sqlite3")
    legacy.save_review_settings(ReviewSettings(True, False, True))
    assert repository.for_comparison(legacy.db_path) == ApplicationSettings()


def test_migrates_legacy_schema_without_adding_columns(tmp_path: Path) -> None:
    """tmp_pathの番号列がない旧DBを読み取り専用で取り込める。"""
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "CREATE TABLE review_settings (id INTEGER, detect_heading_anchor_id_changes INTEGER, detect_link_attribute_changes INTEGER)"
        )
        connection.execute("INSERT INTO review_settings VALUES (1,1,0)")
    original = path.read_bytes()
    repository = ApplicationSettingsRepository(tmp_path / "settings.sqlite3")
    assert repository.for_comparison(path).review_settings == ReviewSettings(
        True, False, False
    )
    assert path.read_bytes() == original


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_fixed_settings_paths_are_independent_of_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """tmp_path・monkeypatch・platformでOS別の固定名保存先を検証する。"""
    monkeypatch.setattr(storage_paths.sys, "platform", platform)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    expected = {
        "win32": tmp_path / "local" / "Markup Diff Review" / "settings.sqlite3",
        "darwin": tmp_path
        / "Library"
        / "Application Support"
        / "Markup Diff Review"
        / "settings.sqlite3",
        "linux": tmp_path / "config" / "markup-diff-review" / "settings.sqlite3",
    }[platform]
    assert storage_paths.default_settings_path() == expected
    monkeypatch.chdir(tmp_path)
    assert storage_paths.default_settings_path() == expected
    if platform == "linux":
        monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
        assert (
            storage_paths.default_settings_path()
            == tmp_path / ".config" / "markup-diff-review" / "settings.sqlite3"
        )


@pytest.mark.parametrize(
    "asciidoc,markdown", [(False, False), (True, False), (False, True), (True, True)]
)
def test_document_format_combinations(asciidoc: bool, markdown: bool) -> None:
    """asciidocとmarkdownの4通りで、Markdownの別拡張子を同時に制御する。"""
    suffixes = ApplicationSettings(asciidoc, markdown).document_suffixes
    assert (".adoc" in suffixes) == asciidoc
    assert (".md" in suffixes) == markdown
    assert (".markdown" in suffixes) == markdown
