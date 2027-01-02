"""SQLiteによるコメントとレビュー全体設定の永続化を提供する。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from markup_diff_review.models import Comment, CommentStatus, ReviewSettings
from markup_diff_review.review_response import (
    ResponseBaseline,
    ResponseComment,
    ReviewResponse,
    ReviewResponseError,
)

COMMENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  page_path TEXT NOT NULL,
  diff_block_id TEXT NOT NULL,
  author TEXT,
  body TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_comments_page
ON comments(page_path);

CREATE INDEX IF NOT EXISTS idx_comments_block
ON comments(page_path, diff_block_id);

CREATE TABLE IF NOT EXISTS review_response_exports (
  comparison_id TEXT PRIMARY KEY,
  baseline_sha256 TEXT NOT NULL,
  baseline_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS review_response_receipts (
  comparison_id TEXT NOT NULL,
  operation_id TEXT NOT NULL,
  operation_sha256 TEXT NOT NULL,
  comment_id INTEGER NOT NULL,
  PRIMARY KEY (comparison_id, operation_id)
);

CREATE TABLE IF NOT EXISTS review_settings (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  detect_heading_number_changes INTEGER NOT NULL DEFAULT 0 CHECK (
    detect_heading_number_changes IN (0, 1)
  ),
  detect_heading_anchor_id_changes INTEGER NOT NULL CHECK (
    detect_heading_anchor_id_changes IN (0, 1)
  ),
  detect_link_attribute_changes INTEGER NOT NULL CHECK (
    detect_link_attribute_changes IN (0, 1)
  ),
  updated_at TEXT NOT NULL
);
"""


class CommentRepository:
    """SQLiteコメントDBとレビュー全体設定の永続化を担当する。"""

    def __init__(self, db_path: Path, *, initialize: bool = True) -> None:
        """リポジトリを初期化し、コメントと設定のテーブルを作成する。

        Args:
            db_path: コメントDBのSQLiteファイルパス。
            initialize: Falseの場合は既存DBの照合・取込だけを行う。
        """
        self.db_path = db_path
        self._create_database = initialize
        if initialize:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.initialize()

    def initialize(self) -> None:
        """SQLiteスキーマを作成する。

        Args:
            なし。
        """
        with self._connect() as connection:
            connection.executescript(COMMENT_SCHEMA)
            # 保存済みの値とコメントを残し、欠けた番号設定だけを初期OFFにする。
            connection.execute("BEGIN IMMEDIATE")
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(review_settings)")
            }
            if "detect_heading_number_changes" not in columns:
                connection.execute(
                    "ALTER TABLE review_settings ADD COLUMN "
                    "detect_heading_number_changes INTEGER NOT NULL DEFAULT 0 "
                    "CHECK (detect_heading_number_changes IN (0, 1))"
                )

    def add_comment(
        self,
        page_path: str,
        diff_block_id: str,
        body: str,
        *,
        author: str | None = None,
    ) -> Comment:
        """差分ブロックへコメントを追加する。

        Args:
            page_path: old/newサイトからのページ相対パス。
            diff_block_id: 差分ブロックID。
            body: コメント本文。
            author: 投稿者名。

        Raises:
            ValueError: bodyが空文字または空白のみの場合。

        Returns:
            保存済みコメント。
        """
        stripped_body = body.strip()
        if not stripped_body:
            raise ValueError("comment body must not be empty")

        now = _utc_now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO comments (
                  page_path,
                  diff_block_id,
                  author,
                  body,
                  status,
                  created_at,
                  updated_at
                )
                VALUES (?, ?, ?, ?, 'open', ?, ?)
                """,
                (page_path, diff_block_id, author, stripped_body, now, now),
            )
            comment_id = cursor.lastrowid
        if comment_id is None:
            raise RuntimeError("failed to create comment")
        return self.get_comment(comment_id)

    def get_comment(self, comment_id: int) -> Comment:
        """コメントIDでコメントを1件取得する。

        Args:
            comment_id: comments.idの値。

        Raises:
            KeyError: comment_idに対応するコメントが存在しない場合。

        Returns:
            取得したコメント。
        """
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM comments WHERE id = ?",
                (comment_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"comment not found: {comment_id}")
        return _row_to_comment(row)

    def list_comments(
        self,
        page_path: str,
        diff_block_id: str | None = None,
    ) -> tuple[Comment, ...]:
        """ページ単位または差分ブロック単位でコメントを取得する。

        Args:
            page_path: old/newサイトからのページ相対パス。
            diff_block_id: 差分ブロックID。Noneの場合はページ内の全コメント。

        Returns:
            作成日時順のコメント一覧。
        """
        if diff_block_id is None:
            query = """
                SELECT * FROM comments
                WHERE page_path = ?
                ORDER BY created_at ASC, id ASC
            """
            params = (page_path,)
        else:
            query = """
                SELECT * FROM comments
                WHERE page_path = ? AND diff_block_id = ?
                ORDER BY created_at ASC, id ASC
            """
            params = (page_path, diff_block_id)

        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return tuple(_row_to_comment(row) for row in rows)

    def update_comment(self, comment_id: int, body: str) -> Comment:
        """コメント本文と更新日時だけを更新する。

        Args:
            comment_id: comments.idの値。
            body: 更新後のコメント本文。

        Raises:
            ValueError: bodyが空文字または空白のみの場合。
            KeyError: comment_idに対応するコメントが存在しない場合。

        Returns:
            更新後のコメント。
        """
        stripped_body = body.strip()
        if not stripped_body:
            raise ValueError("comment body must not be empty")

        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE comments
                SET body = ?, updated_at = ?
                WHERE id = ?
                """,
                (stripped_body, _utc_now(precise=True), comment_id),
            )
        if cursor.rowcount == 0:
            raise KeyError(f"comment not found: {comment_id}")
        return self.get_comment(comment_id)

    def delete_comment(self, comment_id: int) -> Comment:
        """コメントIDに一致する1件だけを削除する。

        Args:
            comment_id: comments.idの値。

        Raises:
            KeyError: comment_idに対応するコメントが存在しない場合。

        Returns:
            削除したコメント。
        """
        comment = self.get_comment(comment_id)
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM comments WHERE id = ?",
                (comment_id,),
            )
        if cursor.rowcount == 0:
            raise KeyError(f"comment not found: {comment_id}")
        return comment

    def resolve_comment(self, comment_id: int, *, resolved: bool = True) -> Comment:
        """コメントの解決状態を切り替える。

        Args:
            comment_id: comments.idの値。
            resolved: Trueの場合はresolved、Falseの場合はopenへ更新する。

        Raises:
            KeyError: comment_idに対応するコメントが存在しない場合。

        Returns:
            更新後のコメント。
        """
        status: CommentStatus = "resolved" if resolved else "open"
        updated_at = _utc_now(precise=True)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE comments
                SET status = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, updated_at, comment_id),
            )
        if cursor.rowcount == 0:
            raise KeyError(f"comment not found: {comment_id}")
        return self.get_comment(comment_id)

    def register_review_export(self, baseline: ResponseBaseline) -> None:
        """編集可能ZIPのbaselineを出力元のDBに登録する。"""
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO review_response_exports VALUES (?, ?, ?)",
                (baseline.comparison_id, baseline.sha256, baseline.serialized()),
            )

    def cancel_review_export(self, comparison_id: str) -> None:
        """出力に失敗したcomparison_idの未使用登録を取り消す。"""
        with self._connect() as connection:
            connection.execute(
                """DELETE FROM review_response_exports WHERE comparison_id = ?
                AND NOT EXISTS (SELECT 1 FROM review_response_receipts WHERE comparison_id = ?)""",
                (comparison_id, comparison_id),
            )

    def import_review_response(self, response: ReviewResponse) -> tuple[int, int]:
        """responseの変更を一括適用し、新規適用数と再取込の省略数を返す。"""
        applied = skipped = 0
        with self._connect() as connection:
            # 通常のコメント操作と競合検証・更新を同じ書込トランザクションに置く。
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'review_response_exports'"
                ).fetchone()
                is None
            ):
                raise ReviewResponseError(
                    "Response does not belong to this comment database."
                )
            registered = connection.execute(
                "SELECT * FROM review_response_exports WHERE comparison_id = ?",
                (response.comparison_id,),
            ).fetchone()
            if (
                registered is None
                or registered["baseline_sha256"] != response.baseline_sha256
            ):
                raise ReviewResponseError(
                    "Response does not belong to this comment database."
                )
            baseline = ResponseBaseline.from_serialized(registered["baseline_json"])
            changes = response.changes(baseline)
            for change in changes:
                op = change.operation
                receipt = connection.execute(
                    "SELECT * FROM review_response_receipts WHERE comparison_id = ? AND operation_id = ?",
                    (response.comparison_id, op.operation_id),
                ).fetchone()
                if receipt is not None:
                    if receipt["operation_sha256"] != op.sha256:
                        raise ReviewResponseError(
                            "An imported operation has different content."
                        )
                    skipped += 1
                    continue
                after = change.after
                if change.before is None:
                    cursor = connection.execute(
                        """INSERT INTO comments (page_path, diff_block_id, author, body, status, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (
                            after.page_path,
                            after.diff_block_id,
                            after.author,
                            after.body,
                            after.status,
                            after.created_at,
                            after.updated_at,
                        ),
                    )
                    comment_id = cursor.lastrowid
                else:
                    comment_id = self._response_comment_id(
                        connection, response.comparison_id, op.comment_key
                    )
                    row = connection.execute(
                        "SELECT * FROM comments WHERE id = ?", (comment_id,)
                    ).fetchone()
                    if (
                        row is None
                        or replace(
                            ResponseComment.from_comment(_row_to_comment(row)),
                            comment_key=op.comment_key,
                        )
                        != change.before
                    ):
                        raise ReviewResponseError(
                            "A target comment has changed or been deleted."
                        )
                    connection.execute(
                        "UPDATE comments SET body = ?, updated_at = ? WHERE id = ?",
                        (after.body, after.updated_at, comment_id),
                    )
                if comment_id is None:
                    raise ReviewResponseError(
                        "Failed to identify the imported comment."
                    )
                connection.execute(
                    "INSERT INTO review_response_receipts VALUES (?, ?, ?, ?)",
                    (response.comparison_id, op.operation_id, op.sha256, comment_id),
                )
                applied += 1
        return applied, skipped

    @staticmethod
    def _response_comment_id(
        connection: sqlite3.Connection, comparison_id: str, comment_key: str
    ) -> int:
        """connection内のcomparison_idのcomment_keyを実際のDB IDへ解決する。"""
        if comment_key.startswith("base-"):
            return int(comment_key.removeprefix("base-"))
        receipt = connection.execute(
            "SELECT comment_id FROM review_response_receipts WHERE comparison_id = ? AND operation_id = ?",
            (comparison_id, comment_key.removeprefix("new-")),
        ).fetchone()
        if receipt is None:
            raise ReviewResponseError("The new comment has not been imported.")
        return int(receipt["comment_id"])

    def get_review_settings(self) -> ReviewSettings:
        """レビュー全体の差分検出設定を取得する。

        Args:
            なし。

        Returns:
            保存値。未保存の場合は製品初期値。
        """
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM review_settings WHERE id = 1"
            ).fetchone()
        if row is None:
            return ReviewSettings()
        return ReviewSettings(
            detect_heading_anchor_id_changes=bool(
                row["detect_heading_anchor_id_changes"]
            ),
            detect_link_attribute_changes=bool(row["detect_link_attribute_changes"]),
            detect_heading_number_changes=bool(row["detect_heading_number_changes"]),
        )

    def save_review_settings(self, settings: ReviewSettings) -> ReviewSettings:
        """レビュー全体の差分検出設定を保存する。

        Args:
            settings: 保存する固定3項目の真偽値。

        Returns:
            保存後に再取得した設定。
        """
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO review_settings (
                  id,
                  detect_heading_anchor_id_changes,
                  detect_link_attribute_changes,
                  detect_heading_number_changes,
                  updated_at
                )
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  detect_heading_anchor_id_changes = excluded.detect_heading_anchor_id_changes,
                  detect_link_attribute_changes = excluded.detect_link_attribute_changes,
                  detect_heading_number_changes = excluded.detect_heading_number_changes,
                  updated_at = excluded.updated_at
                """,
                (
                    int(settings.detect_heading_anchor_id_changes),
                    int(settings.detect_link_attribute_changes),
                    int(settings.detect_heading_number_changes),
                    _utc_now(),
                ),
            )
        return self.get_review_settings()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """SQLite接続を提供し、commit・rollbackの後にcloseする。

        Args:
            なし。

        Yields:
            sqlite3.Rowを返すよう設定済みのSQLite接続。
        """
        # トランザクション終了時も接続が残るため、外側で明示的に閉じる。
        # 通常の接続契約を維持し、返却専用の既存DB接続だけ作成を禁止する。
        opened = (
            sqlite3.connect(self.db_path)
            if self._create_database
            else sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=rw", uri=True)
        )
        with closing(opened) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                yield connection


def _row_to_comment(row: sqlite3.Row) -> Comment:
    """SQLiteの行をCommentへ変換する。

    Args:
        row: commentsテーブルから取得したSQLite行。

    Returns:
        Commentデータ構造。
    """
    return Comment(
        id=int(row["id"]),
        page_path=str(row["page_path"]),
        diff_block_id=str(row["diff_block_id"]),
        author=cast(str | None, row["author"]),
        body=str(row["body"]),
        status=cast(CommentStatus, row["status"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _utc_now(*, precise: bool = False) -> str:
    """UTC現在時刻をISO 8601形式で返す。

    Args:
        precise: Trueの場合は同一秒内の更新を識別できるマイクロ秒精度にする。

    Returns:
        UTCタイムゾーン付きの日時文字列。
    """
    timespec = "microseconds" if precise else "seconds"
    return datetime.now(UTC).isoformat(timespec=timespec)
