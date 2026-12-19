"""利用者単位の全体設定と旧コメントDBからの一度だけの移行を提供する。"""

from __future__ import annotations

from contextlib import contextmanager, closing
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from typing import Literal

from markup_diff_review.localization import AUTOMATIC_LANGUAGE, LANGUAGE_NAMES
from markup_diff_review.models import ReviewSettings
from markup_diff_review.storage_paths import default_settings_path

OriginalCompareMode = Literal["standard", "focus"]


@dataclass(frozen=True, slots=True)
class ApplicationSettings:
    """固定DBへ保存する対象形式と全体の差分検出設定を表す。"""

    enable_asciidoc: bool = True
    enable_markdown: bool = True
    review_settings: ReviewSettings = ReviewSettings()

    @property
    def document_suffixes(self) -> frozenset[str]:
        """有効なGit文書の拡張子を返す。HTML比較はこの集合に依存しない。"""
        suffixes: set[str] = set()
        if self.enable_asciidoc:
            suffixes.add(".adoc")
        if self.enable_markdown:
            suffixes.update((".md", ".markdown"))
        return frozenset(suffixes)


SCHEMA = """
CREATE TABLE IF NOT EXISTS application_settings (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  enable_asciidoc INTEGER NOT NULL CHECK (enable_asciidoc IN (0, 1)),
  enable_markdown INTEGER NOT NULL CHECK (enable_markdown IN (0, 1)),
  detect_heading_number_changes INTEGER NOT NULL CHECK (detect_heading_number_changes IN (0, 1)),
  detect_heading_anchor_id_changes INTEGER NOT NULL CHECK (detect_heading_anchor_id_changes IN (0, 1)),
  detect_link_attribute_changes INTEGER NOT NULL CHECK (detect_link_attribute_changes IN (0, 1))
);
"""


def read_display_language(db_path: Path | None = None) -> str:
    """db_pathの設定を読み取り、既存DBや未設定なら自動選択へ戻す。"""
    path = (db_path or default_settings_path()).absolute()
    if not path.is_file():
        return AUTOMATIC_LANGUAGE
    try:
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        ) as connection:
            row = connection.execute(
                "SELECT language FROM display_language_preferences WHERE id = 1"
            ).fetchone()
    except sqlite3.Error:
        return AUTOMATIC_LANGUAGE
    return (
        row[0] if row is not None and row[0] in LANGUAGE_NAMES else AUTOMATIC_LANGUAGE
    )


class ApplicationSettingsRepository:
    """固定名SQLiteの全体設定を、コメントの保存処理から分離する。"""

    def __init__(self, db_path: Path | None = None) -> None:
        """db_pathを検証用に注入できる設定リポジトリを初期化する。

        Args:
            db_path: 検証時の保存先。通常はOS別の固定保存先を使用する。
        """
        self.db_path = db_path if db_path is not None else default_settings_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """引数なしで、commit・rollbackとcloseを保証した接続を提供する。"""
        with closing(sqlite3.connect(self.db_path, timeout=10)) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                yield connection

    def get(self) -> ApplicationSettings:
        """引数なしで現在値を返し、未保存の場合は移行可能な初期値を返す。"""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM application_settings WHERE id = 1"
            ).fetchone()
        return self._from_row(row)

    def save(
        self, settings: ApplicationSettings, *, display_language: str | None = None
    ) -> ApplicationSettings:
        """settingsを全体設定として保存し、以後の旧DB移行より優先する。

        Args:
            settings: 対象形式2項目と差分検出3項目の保存値。
            display_language: 保存する表示言語。省略時は現在値を引き継ぐ。
        """
        with self._connect() as connection:
            self._write(connection, settings)
            if display_language is not None:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS display_language_preferences (
                      id INTEGER PRIMARY KEY CHECK (id = 1),
                      language TEXT NOT NULL
                    )"""
                )
                connection.execute(
                    """INSERT INTO display_language_preferences (id, language) VALUES (1, ?)
                    ON CONFLICT (id) DO UPDATE SET language = excluded.language""",
                    (display_language,),
                )
        return settings

    def get_original_compare_mode(self) -> OriginalCompareMode:
        """元画面比較の保存済みモードを返し、設定が使えない場合は標準とする。"""
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT mode FROM original_compare_preferences WHERE id = 1"
                ).fetchone()
        except sqlite3.Error:
            return "standard"
        return "focus" if row is not None and row["mode"] == "focus" else "standard"

    def save_original_compare_mode(self, mode: OriginalCompareMode) -> bool:
        """元画面比較のモードだけを保存し、書き込めたかを返す。

        Args:
            mode: 標準または集中モード。
        """
        try:
            with self._connect() as connection:
                # 表示設定の初回保存で作成し、全体設定の旧DB移行と独立させる。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS original_compare_preferences (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    mode TEXT NOT NULL CHECK (mode IN ('standard', 'focus'))
                )"""
                )
                connection.execute(
                    """INSERT INTO original_compare_preferences (id, mode) VALUES (1, ?)
                    ON CONFLICT (id) DO UPDATE SET mode = excluded.mode""",
                    (mode,),
                )
        except sqlite3.Error:
            return False
        return True

    def for_comparison(self, legacy_db: Path) -> ApplicationSettings:
        """legacy_dbから未保存の全体設定を一度だけ確定して返す。

        Args:
            legacy_db: 最初の比較で利用するコメントDB。未作成でもよい。
        """
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM application_settings WHERE id = 1"
            ).fetchone()
            if row is not None:
                return self._from_row(row)
            # 設定画面の保存と初回移行を直列化し、後勝ちの移行を防ぐ。
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM application_settings WHERE id = 1"
            ).fetchone()
            if row is not None:
                return self._from_row(row)
            settings = ApplicationSettings(
                review_settings=self._legacy_review_settings(legacy_db)
            )
            self._write(connection, settings)
            return settings

    @staticmethod
    def _from_row(row: sqlite3.Row | None) -> ApplicationSettings:
        """rowを不変の設定値へ変換し、Noneなら製品初期値を返す。"""
        if row is None:
            return ApplicationSettings()
        return ApplicationSettings(
            enable_asciidoc=bool(row["enable_asciidoc"]),
            enable_markdown=bool(row["enable_markdown"]),
            review_settings=ReviewSettings(
                detect_heading_number_changes=bool(
                    row["detect_heading_number_changes"]
                ),
                detect_heading_anchor_id_changes=bool(
                    row["detect_heading_anchor_id_changes"]
                ),
                detect_link_attribute_changes=bool(
                    row["detect_link_attribute_changes"]
                ),
            ),
        )

    @staticmethod
    def _write(connection: sqlite3.Connection, settings: ApplicationSettings) -> None:
        """connectionへsettingsの固定5項目をバインドして保存する。"""
        connection.execute(
            """INSERT INTO application_settings VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              enable_asciidoc = excluded.enable_asciidoc,
              enable_markdown = excluded.enable_markdown,
              detect_heading_number_changes = excluded.detect_heading_number_changes,
              detect_heading_anchor_id_changes = excluded.detect_heading_anchor_id_changes,
              detect_link_attribute_changes = excluded.detect_link_attribute_changes""",
            (
                int(settings.enable_asciidoc),
                int(settings.enable_markdown),
                int(settings.review_settings.detect_heading_number_changes),
                int(settings.review_settings.detect_heading_anchor_id_changes),
                int(settings.review_settings.detect_link_attribute_changes),
            ),
        )

    @staticmethod
    def _legacy_review_settings(db_path: Path) -> ReviewSettings:
        """db_pathの旧設定だけを読み、コメントや旧DBスキーマを変更しない。"""
        if not db_path.is_file():
            return ReviewSettings()
        with closing(
            sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as connection:
            connection.row_factory = sqlite3.Row
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(review_settings)")
            }
            if (
                not {
                    "detect_heading_anchor_id_changes",
                    "detect_link_attribute_changes",
                }
                <= columns
            ):
                return ReviewSettings()
            row = connection.execute(
                "SELECT * FROM review_settings WHERE id = 1"
            ).fetchone()
            if row is None:
                return ReviewSettings()
            return ReviewSettings(
                detect_heading_number_changes=(
                    bool(row["detect_heading_number_changes"])
                    if "detect_heading_number_changes" in columns
                    else False
                ),
                detect_heading_anchor_id_changes=bool(
                    row["detect_heading_anchor_id_changes"]
                ),
                detect_link_attribute_changes=bool(
                    row["detect_link_attribute_changes"]
                ),
            )
