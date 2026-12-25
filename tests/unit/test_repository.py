"""SQLiteコメント保存シナリオを検証するテストである。"""

from contextlib import ExitStack, closing
from pathlib import Path
import sqlite3

import pytest

from markup_diff_review.models import ReviewSettings
from markup_diff_review.repository import CommentRepository


@pytest.mark.scenario("ADR-SC-005")
def test_adr_sc_005_saves_lists_and_resolves_comments(tmp_path: Path) -> None:
    """ADR-SC-005: コメント保存、再取得、resolved切り替えを検証する。"""
    repository = CommentRepository(tmp_path / "review.sqlite3")

    comment = repository.add_comment(
        "component/page.html",
        "component/page.html:1:oldhash:newhash",
        "  Please check this paragraph.  ",
        author="Reviewer",
    )

    assert comment.id > 0
    assert comment.body == "Please check this paragraph."
    assert comment.status == "open"
    assert repository.list_comments("component/page.html") == (comment,)
    assert repository.list_comments(
        "component/page.html",
        "component/page.html:1:oldhash:newhash",
    ) == (comment,)

    resolved = repository.resolve_comment(comment.id)

    assert resolved.status == "resolved"
    assert resolved.updated_at >= resolved.created_at

    reopened = repository.resolve_comment(comment.id, resolved=False)

    assert reopened.status == "open"


@pytest.mark.scenario("ADR-SC-005")
def test_adr_sc_005_closes_connections_after_repository_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-005: DBの初期化と読み書きの接続を操作終了時に閉じる。

    Args:
        tmp_path: コメントDBを作成する一時ディレクトリ。
        monkeypatch: 実際に作成した接続を記録するためのfixture。
    """
    db_path = tmp_path / "review.sqlite3"
    connect = sqlite3.connect
    connections: list[sqlite3.Connection] = []

    with ExitStack() as cleanup:

        def track_connection(path: Path) -> sqlite3.Connection:
            """pathを開き、closeの検証が終わるまで接続への参照を保持する。"""
            connection = connect(path)
            connections.append(connection)
            cleanup.callback(connection.close)
            return connection

        monkeypatch.setattr(sqlite3, "connect", track_connection)
        repository = CommentRepository(db_path)
        comment = repository.add_comment("page.html", "block-id", "Comment")
        assert repository.get_comment(comment.id) == comment
        assert repository.list_comments("page.html") == (comment,)
        assert repository.list_comments("page.html", "block-id") == (comment,)
        assert repository.resolve_comment(comment.id).status == "resolved"
        assert repository.update_comment(comment.id, "Updated").body == "Updated"
        assert repository.delete_comment(comment.id).id == comment.id
        assert repository.list_comments("page.html") == ()
        settings = ReviewSettings(detect_heading_number_changes=True)
        assert repository.save_review_settings(settings) == settings
        assert repository.get_review_settings() == settings

        # 参照を保持したまま、GCに依存せず実接続が閉じられたことを検証する。
        assert connections
        for connection in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                connection.execute("SELECT 1")
        db_path.unlink()


@pytest.mark.scenario("ADR-SC-005")
@pytest.mark.parametrize("fail_at_commit", [False, True], ids=["body", "commit"])
def test_adr_sc_005_rolls_back_and_closes_connection_on_failure(
    tmp_path: Path, fail_at_commit: bool
) -> None:
    """ADR-SC-005: 操作中の例外またはcommit失敗でrollbackし接続を閉じる。

    Args:
        tmp_path: コメントDBを作成する一時ディレクトリ。
        fail_at_commit: Trueなら遅延外部キー制約でcommitを失敗させる。
    """
    db_path = tmp_path / "review.sqlite3"
    repository = CommentRepository(db_path)
    with closing(sqlite3.connect(db_path)) as setup, setup:
        setup.executescript(
            "CREATE TABLE parent (id INTEGER PRIMARY KEY);"
            "CREATE TABLE child (parent_id INTEGER REFERENCES parent(id) "
            "DEFERRABLE INITIALLY DEFERRED);"
        )

    expected_error = sqlite3.IntegrityError if fail_at_commit else RuntimeError
    with pytest.raises(expected_error), repository._connect() as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("INSERT INTO child VALUES (1)")
        assert connection.in_transaction
        if not fail_at_commit:
            raise RuntimeError("operation failed")

    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        connection.execute("SELECT 1")
    with closing(sqlite3.connect(db_path)) as check:
        assert check.execute("SELECT COUNT(*) FROM child").fetchone() == (0,)


@pytest.mark.scenario("ADR-SC-042")
def test_adr_sc_042_switches_comment_status_without_changing_comment_identity(
    tmp_path: Path,
) -> None:
    """ADR-SC-042: 状態と更新日時だけを変更し別コメントを維持する。"""
    db_path = tmp_path / "review.sqlite3"
    repository = CommentRepository(db_path)
    target = repository.add_comment(
        "component/page.html",
        "component/page.html:1:oldhash:newhash",
        "Resolve this comment",
        author="Reviewer",
    )
    untouched = repository.add_comment(
        "component/page.html",
        "component/page.html:2:oldhash:newhash",
        "Keep this comment open",
        author="Another reviewer",
    )

    # 既存スキーマで作成したDBを開き直し、追加migrationなしで状態を更新する。
    repository = CommentRepository(db_path)
    resolved = repository.resolve_comment(target.id)

    assert resolved.status == "resolved"
    assert resolved.updated_at > target.updated_at
    assert (
        resolved.id,
        resolved.page_path,
        resolved.diff_block_id,
        resolved.author,
        resolved.body,
        resolved.created_at,
    ) == (
        target.id,
        target.page_path,
        target.diff_block_id,
        target.author,
        target.body,
        target.created_at,
    )
    assert repository.get_comment(untouched.id) == untouched

    reopened = CommentRepository(db_path).resolve_comment(target.id, resolved=False)

    assert reopened.status == "open"
    assert reopened.updated_at > resolved.updated_at
    assert (
        reopened.id,
        reopened.page_path,
        reopened.diff_block_id,
        reopened.author,
        reopened.body,
        reopened.created_at,
    ) == (
        target.id,
        target.page_path,
        target.diff_block_id,
        target.author,
        target.body,
        target.created_at,
    )
    assert repository.get_comment(untouched.id) == untouched

    with pytest.raises(KeyError, match="comment not found"):
        repository.resolve_comment(999_999)
    assert repository.get_comment(target.id) == reopened
    assert repository.get_comment(untouched.id) == untouched


@pytest.mark.scenario("ADR-SC-039")
def test_adr_sc_039_updates_and_deletes_only_target_comment(tmp_path: Path) -> None:
    """ADR-SC-039: 本文だけの更新と対象コメントだけの削除を検証する。"""
    db_path = tmp_path / "review.sqlite3"
    repository = CommentRepository(db_path)
    target = repository.add_comment(
        "component/page.html",
        "component/page.html:1:oldhash:newhash",
        "Original body",
        author="Reviewer",
    )
    untouched = repository.add_comment(
        "component/page.html",
        "component/page.html:2:oldhash:newhash",
        "Keep this comment",
        author="Another reviewer",
    )
    resolved = repository.resolve_comment(target.id)

    # 既存スキーマで初期化済みのDBを再度開き、migrationなしで操作できることを確認する。
    repository = CommentRepository(db_path)
    updated = repository.update_comment(
        target.id,
        "  <script>alert('safe')</script> edited  ",
    )

    assert updated.body == "<script>alert('safe')</script> edited"
    assert updated.updated_at > resolved.updated_at
    assert updated.created_at == target.created_at
    assert updated.page_path == target.page_path
    assert updated.diff_block_id == target.diff_block_id
    assert updated.author == target.author
    assert updated.status == "resolved"
    assert repository.get_comment(untouched.id) == untouched

    with pytest.raises(ValueError, match="must not be empty"):
        repository.update_comment(target.id, "   \n  ")
    assert repository.get_comment(target.id) == updated

    deleted = repository.delete_comment(target.id)

    assert deleted == updated
    assert repository.list_comments("component/page.html") == (untouched,)
    with pytest.raises(KeyError, match="comment not found"):
        repository.get_comment(target.id)
    with pytest.raises(KeyError, match="comment not found"):
        repository.update_comment(999_999, "missing")
    with pytest.raises(KeyError, match="comment not found"):
        repository.delete_comment(999_999)


@pytest.mark.scenario("ADR-SC-025")
def test_adr_sc_025_persists_review_settings_with_product_defaults(
    tmp_path: Path,
) -> None:
    """ADR-SC-025: 差分検出設定の製品初期値とSQLite永続化を検証する。

    Args:
        tmp_path: コメントDBを作成する一時ディレクトリ。
    """
    db_path = tmp_path / "review.sqlite3"
    repository = CommentRepository(db_path)

    assert repository.get_review_settings() == ReviewSettings(
        detect_heading_anchor_id_changes=False,
        detect_link_attribute_changes=True,
    )
    assert repository.get_review_settings().detect_heading_number_changes is False
    with closing(sqlite3.connect(db_path)) as connection, connection:
        columns = {
            row[1]: row
            for row in connection.execute("PRAGMA table_info(review_settings)")
        }
        assert columns["detect_heading_number_changes"][4] == "0"

    saved = repository.save_review_settings(
        ReviewSettings(
            detect_heading_anchor_id_changes=True,
            detect_link_attribute_changes=False,
        )
    )

    assert saved.detect_heading_anchor_id_changes is True
    assert saved.detect_link_attribute_changes is False
    assert CommentRepository(db_path).get_review_settings() == saved


@pytest.mark.scenario("ADR-SC-050")
@pytest.mark.parametrize("saved_number", [None, True, False])
def test_adr_sc_050_migrates_number_setting_without_losing_comments(
    tmp_path: Path, saved_number: bool | None
) -> None:
    """ADR-SC-050: 旧DBで欠けた番号設定をOFFにし、保存値とコメントを保つ。

    Args:
        tmp_path: 旧DBを作成する一時ディレクトリ。
        saved_number: 旧DBの保存値。Noneなら番号設定列のない旧DBである。
    """
    db_path = tmp_path / "legacy.sqlite3"
    # 初期値がONだった旧スキーマでも、明示的な保存値を維持する。
    number_column = (
        "detect_heading_number_changes INTEGER NOT NULL DEFAULT 1 "
        "CHECK (detect_heading_number_changes IN (0, 1)), "
        if saved_number is not None
        else ""
    )
    number_value = f"{int(saved_number)}, " if saved_number is not None else ""
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.executescript(
            "CREATE TABLE review_settings (id INTEGER PRIMARY KEY, "
            "detect_heading_anchor_id_changes INTEGER NOT NULL, "
            "detect_link_attribute_changes INTEGER NOT NULL, "
            f"{number_column}updated_at TEXT NOT NULL);"
            f"INSERT INTO review_settings VALUES (1, 1, 0, {number_value}'original-date');"
            "CREATE TABLE comments (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "page_path TEXT NOT NULL, diff_block_id TEXT NOT NULL, author TEXT, "
            "body TEXT NOT NULL, status TEXT NOT NULL, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
            "INSERT INTO comments VALUES "
            "(1, 'guide.html', 'original-id', 'Reviewer', '既存コメント', 'open', 'before', 'before');"
        )
    repository = CommentRepository(db_path)
    expected_number = saved_number if saved_number is not None else False
    assert repository.get_review_settings() == ReviewSettings(
        detect_heading_anchor_id_changes=True,
        detect_link_attribute_changes=False,
        detect_heading_number_changes=expected_number,
    )
    comment = repository.get_comment(1)
    assert comment.body == "既存コメント"
    assert comment.diff_block_id == "original-id"
    with closing(sqlite3.connect(db_path)) as connection, connection:
        assert connection.execute(
            "SELECT updated_at FROM review_settings"
        ).fetchone() == ("original-date",)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE review_settings SET detect_heading_number_changes = 2"
            )
    saved = repository.save_review_settings(
        ReviewSettings(detect_heading_number_changes=not expected_number)
    )
    assert saved.detect_heading_number_changes is not expected_number
    reopened = CommentRepository(db_path)
    assert reopened.get_review_settings() == saved
    assert reopened.get_comment(1) == comment
