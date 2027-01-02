"""FastAPIによるローカルWeb UIを提供する。"""

from __future__ import annotations

import base64
import binascii
import atexit
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from difflib import SequenceMatcher
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import platform
import re
import secrets
import sqlite3
import subprocess
import tempfile
import threading
from time import perf_counter
from typing import Literal, TypedDict
from urllib.parse import (
    parse_qs,
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urlsplit,
    urlunsplit,
)

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from markup_diff_review.oss_licenses import load_oss_notices
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from markup_diff_review import __version__
from markup_diff_review.asciidoctor_runtime import AsciidoctorRuntimeError
from markup_diff_review.comparison_job import (
    ComparisonFailureKind,
    ComparisonJobCancelled,
    ComparisonJobContext,
    ComparisonJobError,
    ComparisonJobFailure,
    ComparisonJobManager,
    ComparisonJobResult,
    ComparisonJobSnapshot,
    ComparisonOperationError,
    ComparisonSide,
    current_job_context,
)
from markup_diff_review.comparison_session import (
    ComparisonSession,
    ComparisonSessionStore,
    ConversionReport,
    GitChangeStatus,
    GitPageChange,
)
from markup_diff_review.differ import blocks_equal_for_review, diff_blocks
from markup_diff_review.heading_numbers import (
    heading_number_neutral_text,
    without_heading_number,
)
from markup_diff_review.extractor import annotate_original_html, extract_blocks
from markup_diff_review.fingerprint import (
    FileFingerprintCache,
    compare_page_fingerprints,
    fingerprint_file,
    image_reference_kind,
    resolve_local_image_path,
)
from markup_diff_review.localization import (
    AUTOMATIC_LANGUAGE,
    LANGUAGE_NAMES,
    N_,
    translate,
    javascript_messages,
    language,
    ngettext,
    pgettext,
    resolve_language,
    use_language,
)
from markup_diff_review.logging_config import get_logger
from markup_diff_review.git_asciidoc import GitAsciidocError
from markup_diff_review.git_capability import GitCapability, inspect_git_capability
from markup_diff_review.git_comparison import prepare_git_comparison
from markup_diff_review.git_revision_comparison import prepare_git_revision_comparison
from markup_diff_review.models import (
    DEFAULT_USER,
    BlockKind,
    BlockStructureMetadata,
    BlockStructureMetadataKey,
    CodeLineStatus,
    Comment,
    ContentBlock,
    DiffBlock,
    DiffStatus,
    HeadingLevel,
    ImageDependency,
    InlineComparisonSegment,
    InlineDiffStatus,
    InlineDisplaySegment,
    InlineReference,
    InlineReferenceKind,
    ListKind,
    PageStatus,
    ReviewSettingOverride,
    ReviewSettings,
    SitePage,
    SourceNodeCodeLine,
    SourceNodeDiffAnnotation,
    SourceNodeDiffReason,
    SourceNodeGapAnnotation,
    SourceNodeTableCell,
    SourceNodeTextDiffSegment,
    TableCellRole,
)
from markup_diff_review.japanese_inline_diff import WordDiffs, build_word_diffs
from markup_diff_review.repository import CommentRepository
from markup_diff_review.document_conversion import DOCUMENT_SUFFIXES
from markup_diff_review.settings_repository import (
    ApplicationSettings,
    ApplicationSettingsRepository,
    read_display_language,
    OriginalCompareMode,
)
from markup_diff_review.review_package import (
    REVIEW_PACKAGE_FORMAT_VERSION,
    ReviewPackageError,
    write_review_package,
)
from markup_diff_review.review_package_original import (
    build_original_srcdoc,
    package_original_html,
)
from markup_diff_review.review_response import (
    EDITABLE_PACKAGE_FORMAT_VERSION,
    MAX_RESPONSE_BYTES,
    ResponseBaseline,
    ResponseComment,
    ResponsePage,
    ReviewResponse,
    ReviewResponseError,
)
from markup_diff_review.scanner import scan_sites
from markup_diff_review.storage_paths import default_db_path

COMMENT_DISPLAY_TIMEZONE = timezone(timedelta(hours=9), name="JST")


def format_comment_datetime(value: str) -> str:
    """UTCのISO 8601コメント日時をJSTの画面表示へ変換する。

    Args:
        value: コメントDBに保存したタイムゾーン付きISO 8601日時。

    Returns:
        ``YYYY/MM/DD HH:mm JST``形式の日時。不正値は元の文字列。
    """
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    if parsed.tzinfo is None:
        return value
    return parsed.astimezone(COMMENT_DISPLAY_TIMEZONE).strftime("%Y/%m/%d %H:%M JST")


PACKAGE_DIR = Path(__file__).parent
TEMPLATES = Jinja2Templates(directory=PACKAGE_DIR / "templates")
TEMPLATES.env.add_extension("jinja2.ext.i18n")
getattr(TEMPLATES.env, "install_gettext_callables")(
    translate, ngettext, pgettext=pgettext
)
TEMPLATES.env.globals.update(
    display_language=language,
    javascript_messages=javascript_messages,
    language_names=LANGUAGE_NAMES,
)
# 全画面で同じパッケージバージョンを表示し、テンプレートごとの重複定義を避ける。
TEMPLATES.env.globals["app_version"] = __version__
# コメント日時の機械可読値を維持しつつ、全表示で同じJST表記を再利用する。
TEMPLATES.env.filters["comment_datetime"] = format_comment_datetime
# 同一バージョンの再ビルドでも変更済みstaticを取得できるよう内容をURLへ反映する。
TEMPLATES.env.globals["static_asset_versions"] = {
    name: hashlib.sha256((PACKAGE_DIR / "static" / name).read_bytes()).hexdigest()[:12]
    for name in (
        "app.css",
        "app.js",
        "diff-controls.js",
        "file-switch.js",
        "i18n.js",
        "original-overlay.css",
        "settings.js",
    )
}
DEFAULT_DB_PATH = default_db_path()
LOGGER = get_logger(__name__)
SLOW_PAGE_SUMMARY_LOG_LIMIT = 5
FOLDER_SELECTION_UNAVAILABLE_MESSAGE = N_(
    "フォルダー選択を開けません。パスを直接入力してください。"
)
FILE_SELECTION_UNAVAILABLE_MESSAGE = N_(
    "ファイル選択を開けません。パスを直接入力してください。"
)
WINDOWS_FOLDER_DIALOG_SCRIPT = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = 'Select Antora site folder.'
$dialog.ShowNewFolderButton = $false
try {
    $result = $dialog.ShowDialog()
    if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
        Write-Output $dialog.SelectedPath
    }
}
finally {
    $dialog.Dispose()
}
""".strip()
WINDOWS_FILE_DIALOG_SCRIPT = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$dialog = New-Object System.Windows.Forms.OpenFileDialog
$dialog.Title = 'Select Git-managed document file.'
$dialog.Filter = 'Documents (*.adoc;*.md;*.markdown)|*.adoc;*.md;*.markdown|All files (*.*)|*.*'
$dialog.CheckFileExists = $true
try {
    $result = $dialog.ShowDialog()
    if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
        Write-Output $dialog.FileName
    }
}
finally {
    $dialog.Dispose()
}
""".strip()
ORIGINAL_FILE_SUFFIXES = frozenset(
    {
        ".apng",
        ".avif",
        ".css",
        ".eot",
        ".gif",
        ".html",
        ".ico",
        ".jpeg",
        ".jpg",
        ".js",
        ".json",
        ".map",
        ".mjs",
        ".png",
        ".svg",
        ".ttf",
        ".webp",
        ".woff",
        ".woff2",
    }
)
IMAGE_PREVIEW_SUFFIXES = frozenset(
    {
        ".apng",
        ".avif",
        ".gif",
        ".jpeg",
        ".jpg",
        ".png",
        ".svg",
        ".webp",
    }
)
PAGE_STATUS_FILTER_OPTIONS: tuple[PageStatus, ...] = (
    "added",
    "deleted",
    "modified",
    "unchanged",
)
GIT_REVISION_PAGE_STATUS_FILTER_OPTIONS: tuple[PageStatus, ...] = (
    *PAGE_STATUS_FILTER_OPTIONS,
    "conversion_failed",
)
PAGE_STATUS_LABELS: dict[PageStatus, str] = {
    "added": "added",
    "deleted": "deleted",
    "modified": "modified",
    "unchanged": "unchanged",
    "conversion_failed": N_("判定不能"),
}
DEFAULT_PAGE_STATUS_FILTER: tuple[PageStatus, ...] = (
    "added",
    "deleted",
    "modified",
)
INLINE_DIFF_BLOCK_KINDS: frozenset[BlockKind] = frozenset(
    ("heading", "paragraph", "list_item")
)
INLINE_DIFF_TOKEN_PATTERN = re.compile(r"\s+|[^\s]+")
CODE_LINE_SIMILARITY_MAX_MATRIX_SIZE = 10_000
CODE_LINE_SIMILARITY_MAX_LINE_LENGTH = 1_000
CODE_LINE_SIMILARITY_MAX_TOTAL_CHARACTERS = 20_000
CODE_LINE_SEQUENCE_MATCHER_MAX_LINES = 2_000
JAPANESE_CHARACTER_PATTERN = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f]"
)
URL_LIKE_TEXT_PATTERN = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]*:|www\.|"
    r"(?:[a-z0-9-]+\.)+[a-z]{2,}(?=$|[/:?#])|"
    r"^(?:\.\.?/|[/#?])|(?:^|/)[a-z0-9._~%+-]+/|\?[a-z0-9._~-]+=)"
)
REFERENCE_DIFF_ATTRIBUTES = ("href", "title", "target", "rel", "download", "type")
REVIEW_PACKAGE_REDACTED_LOCAL_PATH = N_("ローカルパス（非表示）")
REVIEW_PACKAGE_URL_ATTRIBUTE_NAMES = frozenset(
    {"background", "data", "href", "poster", "src", "xlink:href"}
)
REVIEW_PACKAGE_QUOTED_URL_VALUE_PATTERN = re.compile(
    r'(?P<prefix>\b(?P<name>[A-Za-z][\w:-]*)=")' r'(?P<value>(?:\\.|[^"])*)"'
)
REVIEW_PACKAGE_SOURCE_FIELD_PATTERN = re.compile(
    r"(?P<prefix>\bsource=)(?P<value>.*?)(?=,\s(?:state|sha256|size|reason)=)"
)
REVIEW_PACKAGE_EMBEDDED_LOCAL_PATH_PATTERN = re.compile(
    r"(?i)(?:^|[\s'\"=(])(?:file:(?://)?|[A-Z]:[\\/]|\\\\|(?<!:)/)"
)
ReferenceChangeStatus = Literal["changed", "added", "deleted"]
DiffDisplayMode = Literal["side-by-side", "unified"]
DEFAULT_DIFF_DISPLAY_MODE: DiffDisplayMode = "side-by-side"
DIFF_DISPLAY_MODES: tuple[DiffDisplayMode, ...] = ("side-by-side", "unified")
ReviewInfoVisibility = Literal["visible", "hidden"]
DEFAULT_REVIEW_INFO_VISIBILITY: ReviewInfoVisibility = "hidden"
REVIEW_INFO_VISIBILITIES: tuple[ReviewInfoVisibility, ...] = ("visible", "hidden")
STRUCTURE_METADATA_LABELS: dict[BlockStructureMetadataKey, str] = {
    "list_kind": N_("リスト種別"),
    "code_title": N_("コードタイトル"),
    "code_language": N_("コード言語"),
    "table_title": N_("表タイトル"),
    "table_column_count": N_("表の列数"),
    "cell_role": N_("セル種別"),
    "cell_rowspan": N_("行結合"),
    "cell_colspan": N_("列結合"),
    "separator_kind": N_("区切り種別"),
}
STRUCTURE_METADATA_VALUE_LABELS: dict[tuple[BlockStructureMetadataKey, str], str] = {
    ("list_kind", "unordered"): N_("箇条書き"),
    ("list_kind", "ordered"): N_("番号付きリスト"),
    ("cell_role", "header"): N_("ヘッダー"),
    ("cell_role", "data"): N_("データ"),
    ("separator_kind", "horizontal_rule"): N_("水平線"),
    ("separator_kind", "page_break"): N_("改ページ"),
}
ComparisonMode = Literal["generated_sites", "git_asciidoc", "git_revisions"]
DEFAULT_COMPARISON_MODE: ComparisonMode = "generated_sites"
COMPARISON_MODES: tuple[ComparisonMode, ...] = (
    "generated_sites",
    "git_asciidoc",
    "git_revisions",
)
COMPARISON_JOB_STEPS: dict[ComparisonMode, tuple[str, ...]] = {
    "generated_sites": (
        N_("入力確認"),
        N_("比較対象ページの確認"),
        N_("ページ比較"),
        N_("結果準備"),
    ),
    "git_asciidoc": (
        N_("入力・Git確認"),
        N_("HEAD/現在版スナップショット作成"),
        N_("比較用HTML生成"),
        N_("ページ比較"),
        N_("結果準備"),
    ),
    "git_revisions": (
        N_("入力・リビジョン確認"),
        N_("変更文書抽出"),
        N_("両リビジョンのスナップショット作成"),
        N_("比較用HTML生成"),
        N_("ページ比較"),
        N_("結果準備"),
    ),
}
COMPARISON_MODE_LABELS: dict[ComparisonMode, str] = {
    "generated_sites": N_("生成済みサイトを比較"),
    "git_asciidoc": N_("Git管理の文書を比較"),
    "git_revisions": N_("Gitの2リビジョンを比較"),
}


class _RevisionFormatOptions(TypedDict, total=False):
    """既存のGit比較呼出しへ必要な場合だけ渡す形式選定オプションである。"""

    enabled_suffixes: frozenset[str]


@dataclass(frozen=True, slots=True)
class ReviewState:
    """画面遷移で持ち回る比較条件を表す。"""

    old_site: Path | None
    new_site: Path | None
    db_path: Path
    user: str
    comparison_mode: ComparisonMode = DEFAULT_COMPARISON_MODE
    adoc_file: Path | None = None
    git_repository: Path | None = None
    before_ref: str | None = None
    after_ref: str | None = None
    before_commit: str | None = None
    after_commit: str | None = None
    comparison_session: str | None = None
    page_paths: tuple[str, ...] | None = None
    git_changes: tuple[GitPageChange, ...] = ()
    conversion_reports: tuple[ConversionReport, ...] = ()
    # 一覧の再表示とファイル切り替えで保持済みのページ要約を参照する。
    comparison_job: str | None = None
    # 全体設定の保存先と比較開始時の形式を、URLへ露出せず保持する。
    settings_path: Path | None = None
    document_suffixes: frozenset[str] = DOCUMENT_SUFFIXES
    japanese_inline_beta: bool = False

    @property
    def has_degraded_conversion(self) -> bool:
        """回復可能なERROR診断を含む変換があるか返す。

        Returns:
            一つでもdegradedの変換がある場合はTrue。
        """
        return any(report.status == "degraded" for report in self.conversion_reports)

    @property
    def has_failed_conversion(self) -> bool:
        """文書固有の変換失敗があるか返す。

        Returns:
            一つでもfailedの変換がある場合はTrue。
        """
        return any(report.status == "failed" for report in self.conversion_reports)

    @property
    def conversion_reports_with_diagnostics(self) -> tuple[ConversionReport, ...]:
        """画面へ表示する診断付き変換だけを返す。

        Returns:
            診断が一つ以上ある変換レポート。
        """
        return tuple(report for report in self.conversion_reports if report.diagnostics)

    @property
    def conversion_reports_with_details(self) -> tuple[ConversionReport, ...]:
        """画面へ表示する診断または失敗理由付き変換だけを返す。

        Returns:
            診断または失敗理由を一つ以上持つ変換レポート。
        """
        return tuple(
            report
            for report in self.conversion_reports
            if report.diagnostics or report.failure_reason
        )


@dataclass(frozen=True, slots=True)
class PageStatusFilter:
    """ページ一覧に表示する状態の絞り込み条件を表す。"""

    statuses: tuple[PageStatus, ...]
    applied: bool = False


@dataclass(frozen=True, slots=True)
class PageReviewSettingsOverride:
    """対象ページの詳細系画面だけに一時適用する差分検出設定を表す。"""

    heading_anchor_id: ReviewSettingOverride = "inherit"
    link_attributes: ReviewSettingOverride = "inherit"
    # 詳細、元画面、コメント復帰で番号設定を一時継承する。
    heading_numbers: ReviewSettingOverride = "inherit"


@dataclass(frozen=True, slots=True)
class _FolderSelectionResult:
    """フォルダー選択APIが画面へ返す内部結果を表す。"""

    path: str
    message: str = ""


@dataclass(frozen=True, slots=True)
class PageSummary:
    """ページ一覧に表示する比較結果の要約を表す。"""

    relative_path: str
    status: PageStatus
    diff_count: int
    comment_count: int
    git_change: GitChangeStatus | None = None


class ReviewPackageInputError(ValueError):
    """ZIPを生成できる比較結果が得られなかったことを表す。"""


@dataclass(frozen=True, slots=True)
class ReviewPackagePageView:
    """閲覧専用パッケージのページ一覧へ渡す表示情報である。"""

    relative_path: str
    status: PageStatus
    diff_count: int | None
    comment_count: int | None
    git_change: GitChangeStatus | None
    detail_url: str | None


@dataclass(slots=True)
class _ComparisonJobPayload:
    """完了した比較ジョブが結果URLの再表示に使用する内部データである。"""

    state: ReviewState
    all_pages: tuple[PageSummary, ...]
    review_settings: ReviewSettings = ReviewSettings()
    # 差分検出3項目の組合せは最大8件。文書変換を繰り返さず一覧を再分類する。
    reclassified_pages: dict[ReviewSettings, tuple[PageSummary, ...]] = field(
        default_factory=dict
    )
    reclassification_lock: threading.Lock = field(default_factory=threading.Lock)
    list_refresh_requested: bool = False

    def pages_for(
        self, settings: ReviewSettings, *, refresh_list: bool = False
    ) -> tuple[PageSummary, ...]:
        """settings別の一覧を使い、refresh_list時に保留中の一覧更新を適用する。"""
        with self.reclassification_lock:
            if refresh_list and self.list_refresh_requested:
                self.all_pages = build_page_summaries(
                    self.state, review_settings=settings
                )
                self.review_settings = settings
                self.reclassified_pages.clear()
                self.list_refresh_requested = False
            if settings == self.review_settings:
                return self.all_pages
            if settings not in self.reclassified_pages:
                self.reclassified_pages[settings] = build_page_summaries(
                    self.state, review_settings=settings
                )
            return self.reclassified_pages[settings]

    def request_list_refresh(self) -> None:
        """コメント操作後の一覧表示で件数とページ状態を更新できるようにする。"""
        with self.reclassification_lock:
            self.list_refresh_requested = True


@dataclass(frozen=True, slots=True)
class PageDetail:
    """差分詳細画面に表示するページ単位の情報を表す。"""

    summary: PageSummary
    source_path: str
    diff_blocks: tuple[DiffBlock, ...]
    display_items: tuple["DetailDisplayItem", ...]
    comments_by_block: dict[str, tuple[Comment, ...]]
    old_original_url: str | None
    new_original_url: str | None
    old_original_overlay_url: str | None
    new_original_overlay_url: str | None
    global_review_settings: ReviewSettings
    effective_review_settings: ReviewSettings
    settings_override: PageReviewSettingsOverride
    global_diff_count: int
    canonical_diff_count: int
    settings_overridden: bool
    japanese_word_diffs: WordDiffs | None = None


@dataclass(frozen=True, slots=True)
class OriginalDiffTarget:
    """元画面のナビゲーションとコメント表示に使う差分対象を表す。"""

    target_index: int
    block_id: str
    status: DiffStatus
    comments: tuple[Comment, ...]
    location: "DetailDocumentLocation"


@dataclass(frozen=True, slots=True)
class DetailDocumentLocation:
    """差分ブロックのファイルと変更前後の見出し位置を表す。"""

    file_path: str
    old_heading_paths: tuple[str, ...]
    new_heading_paths: tuple[str, ...]

    @property
    def navigation_label(self) -> str:
        """ナビゲーションと支援技術へ渡す省略なしの位置名を返す。"""
        return f"{self.file_path} / {self.heading_label}"

    @property
    def heading_label(self) -> str:
        """元画面でファイル名と並べる変更前後の見出し名を返す。"""
        if self.old_heading_paths == self.new_heading_paths:
            return _heading_range_label(self.old_heading_paths)
        if not self.old_heading_paths:
            return translate(
                "追加後: %(new_heading_paths)s",
                new_heading_paths=_heading_range_label(self.new_heading_paths),
            )
        if not self.new_heading_paths:
            return translate(
                "削除前: %(old_heading_paths)s",
                old_heading_paths=_heading_range_label(self.old_heading_paths),
            )
        return translate(
            "更新前: %(old_heading_paths)s / 更新後: %(new_heading_paths)s",
            old_heading_paths=_heading_range_label(self.old_heading_paths),
            new_heading_paths=_heading_range_label(self.new_heading_paths),
        )


@dataclass(frozen=True, slots=True)
class DetailTableCell:
    """差分詳細画面の表セル表示を表す。"""

    text: str
    role: TableCellRole
    status: DiffStatus
    old_text: str | None = None
    new_text: str | None = None
    segments: tuple[InlineDisplaySegment, ...] = ()
    old_segments: tuple[InlineDisplaySegment, ...] = ()
    new_segments: tuple[InlineDisplaySegment, ...] = ()
    structure_changes: tuple["DetailStructureChange", ...] = ()


@dataclass(frozen=True, slots=True)
class DetailTableRow:
    """差分詳細画面の表行表示を表す。"""

    cells: tuple[DetailTableCell, ...]
    status: DiffStatus
    block_id: str | None
    location: DetailDocumentLocation | None = None


@dataclass(frozen=True, slots=True)
class DetailTable:
    """差分詳細画面で表全体を表示するための情報を表す。"""

    status: DiffStatus
    rows: tuple[DetailTableRow, ...]
    diff_blocks: tuple[DiffBlock, ...]
    location: DetailDocumentLocation | None = None
    title: str | None = None
    reference_changes: tuple["DetailReferenceChange", ...] = ()
    technical_reference_changes: tuple["DetailReferenceChange", ...] = ()
    old_image_dependencies: tuple["DetailImageDependency", ...] = ()
    new_image_dependencies: tuple["DetailImageDependency", ...] = ()
    structure_changes: tuple["DetailStructureChange", ...] = ()


@dataclass(frozen=True, slots=True)
class DetailTextSegment:
    """通常文章の細粒度差分セグメントを表す。"""

    text: str
    status: InlineDiffStatus


@dataclass(frozen=True, slots=True)
class DetailCodeLine:
    """コードブロックの表示用1行と変更状態を表す。"""

    text: str
    line_number: int | None
    status: CodeLineStatus


@dataclass(frozen=True, slots=True)
class DetailReferenceAttributeChange:
    """リンク属性1項目の変更前後を表す。"""

    name: str
    old_value: str | None
    new_value: str | None


@dataclass(frozen=True, slots=True)
class DetailReferenceChange:
    """差分詳細画面へ表示するリンク追加・削除・属性変更を表す。"""

    status: ReferenceChangeStatus
    kind: InlineReferenceKind
    label: str
    occurrence: int | None
    attributes: tuple[DetailReferenceAttributeChange, ...]
    old_summary: str | None
    new_summary: str | None
    table_index: int | None = None
    row_index: int | None = None
    cell_index: int | None = None


@dataclass(frozen=True, slots=True)
class DetailHeadingAnchorChange:
    """見出しアンカーIDの変更前後を安全な表示用文字列として表す。"""

    old_value: str | None
    new_value: str | None


@dataclass(frozen=True, slots=True)
class DetailStructureChange:
    """差分詳細へ表示する構造メタデータ1項目の変更を表す。"""

    label: str
    old_value: str | None
    new_value: str | None


@dataclass(frozen=True, slots=True)
class DetailAssetPreview:
    """差分詳細画面で表示する画像プレビュー情報を表す。"""

    kind: Literal["image"]
    source: str
    alt: str
    title: str
    caption: str
    url: str | None = None
    reason: str | None = None
    binary_sha256: str | None = None
    binary_size: int | None = None
    side: Literal["old", "new"] | None = None


@dataclass(frozen=True, slots=True)
class DetailImageDependency:
    """差分詳細で表示する画像ファイル参照と比較メタデータを表す。"""

    source: str
    attribute: str
    ordinal: int
    state: str
    binary_sha256: str | None = None
    binary_size: int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class DetailContentBlock:
    """差分詳細画面に表示する本文ブロックを表す。"""

    kind: BlockKind
    text: str
    heading_anchor_id: str | None = None
    heading_level: HeadingLevel | None = None
    list_kind: ListKind | None = None
    list_depth: int | None = None
    list_path: tuple[int, ...] = ()
    cells: tuple[str, ...] = ()
    cell_roles: tuple[TableCellRole, ...] = ()
    display_segments: tuple[InlineDisplaySegment, ...] = ()
    segments: tuple[DetailTextSegment, ...] = ()
    code_lines: tuple[DetailCodeLine, ...] = ()
    asset_preview: DetailAssetPreview | None = None
    image_dependencies: tuple[DetailImageDependency, ...] = ()


@dataclass(frozen=True, slots=True)
class DetailAssetAttributeChange:
    """画像assetの通常表示へ出す属性1項目の変更前後を表す。"""

    name: Literal["src", "alt", "title", "caption"]
    old_value: str | None
    new_value: str | None


@dataclass(frozen=True, slots=True)
class DetailAssetChange:
    """画像assetの変更要約と折りたたみ技術詳細を表す。"""

    summary: str
    source: str
    attributes: tuple[DetailAssetAttributeChange, ...]
    old_block: DetailContentBlock | None
    new_block: DetailContentBlock | None


@dataclass(frozen=True, slots=True)
class DetailChangeBlock:
    """差分詳細画面に表示する通常差分ブロックを表す。"""

    block_id: str
    status: DiffStatus
    old_blocks: tuple[DetailContentBlock, ...]
    new_blocks: tuple[DetailContentBlock, ...]
    location: DetailDocumentLocation | None = None
    heading_anchor_changes: tuple[DetailHeadingAnchorChange, ...] = ()
    reference_changes: tuple[DetailReferenceChange, ...] = ()
    technical_reference_changes: tuple[DetailReferenceChange, ...] = ()
    asset_changes: tuple[DetailAssetChange, ...] = ()
    structure_changes: tuple[DetailStructureChange, ...] = ()
    show_comments: bool = True


@dataclass(frozen=True, slots=True)
class DetailDisplayItem:
    """差分詳細画面の本文表示単位を表す。"""

    kind: Literal["content", "change", "table"]
    blocks: tuple[DetailContentBlock, ...] = ()
    diff: DetailChangeBlock | None = None
    table: DetailTable | None = None


@dataclass(frozen=True, slots=True)
class _AlignedBlock:
    """差分結果を表示用に1ブロック単位へ展開した内部表現である。"""

    status: DiffStatus
    block_id: str | None
    old_block: ContentBlock | None
    new_block: ContentBlock | None


NO_HEADING_LOCATION = N_("文書冒頭（見出しなし）")


def _detail_document_location(
    blocks: Sequence[_AlignedBlock],
    file_path: str,
) -> DetailDocumentLocation:
    """整列済み差分から変更前後の見出し位置を重複なく作る。

    Args:
        blocks: 同じ表示単位に含まれる整列済み差分列。
        file_path: 画面へ表示するサイトまたはGitの相対パス。

    Returns:
        ファイルと両側の完全な見出し位置列。
    """
    return DetailDocumentLocation(
        file_path=file_path,
        old_heading_paths=_heading_path_labels(blocks, "old"),
        new_heading_paths=_heading_path_labels(blocks, "new"),
    )


def _heading_path_labels(
    blocks: Sequence[_AlignedBlock],
    side: Literal["old", "new"],
) -> tuple[str, ...]:
    """指定側のh1-h6階層を全文の表示ラベルへ変換する。

    Args:
        blocks: 表示位置を求める整列済み差分列。
        side: 変更前または変更後。

    Returns:
        DOM順を維持して重複を除いた見出し位置列。
    """
    labels: list[str] = []
    seen: set[str] = set()
    for aligned in blocks:
        block = aligned.old_block if side == "old" else aligned.new_block
        if block is None:
            continue
        label = " › ".join(block.heading_path) or NO_HEADING_LOCATION
        if label not in seen:
            labels.append(label)
            seen.add(label)
    return tuple(labels)


def _heading_range_label(paths: Sequence[str]) -> str:
    """ナビゲーション用に全見出し位置を欠落なく連結する。

    Args:
        paths: 表示順の見出し位置列。

    Returns:
        全位置を区切った文字列。空の場合は見出しなし位置。
    """
    return " / ".join(paths) if paths else NO_HEADING_LOCATION


@dataclass(frozen=True, slots=True)
class _PageSummaryTiming:
    """ページ一覧要約1件の処理時間を表す内部計測値である。"""

    relative_path: str
    status: PageStatus
    diff_count: int
    comment_count: int
    total_seconds: float
    old_blocks_seconds: float
    new_blocks_seconds: float
    diff_seconds: float
    comments_seconds: float
    html_hash_seconds: float
    image_hash_seconds: float
    hash_checked: bool
    fast_skipped: bool
    hash_fallback: bool


def create_app(
    *,
    initial_old_site: Path | None = None,
    initial_new_site: Path | None = None,
    initial_db_path: Path = DEFAULT_DB_PATH,
    initial_settings_path: Path | None = None,
    initial_user: str = DEFAULT_USER,
    initial_adoc_file: Path | None = None,
    initial_git_repository: Path | None = None,
    initial_before_ref: str | None = None,
    initial_after_ref: str | None = None,
    comparison_store: ComparisonSessionStore | None = None,
    comparison_job_manager: ComparisonJobManager | None = None,
    git_capability: GitCapability | None = None,
) -> FastAPI:
    """Markup Diff ReviewのFastAPIアプリを作成する。

    Args:
        initial_old_site: CLI引数で指定された比較元フォルダー。
        initial_new_site: CLI引数で指定された比較先フォルダー。
        initial_db_path: CLI引数で指定されたコメントDBパス。
        initial_settings_path: 検証用の全体設定DBパス。通常は利用者領域の固定名。
        initial_user: CLI引数で指定されたレビュー担当者名。
        initial_adoc_file: CLI引数で指定されたGit管理文書ファイル。
        initial_git_repository: CLI引数で指定されたGitリポジトリ。
        initial_before_ref: CLI引数で指定された比較元リビジョン。
        initial_after_ref: CLI引数で指定された比較先リビジョン。
        comparison_store: Git比較生成物を所有するセッションストア。
        comparison_job_manager: 比較実行と進捗状態を所有するジョブmanager。
        git_capability: 起動時に固定するシステムGitの利用可否。

    Returns:
        FastAPIアプリ。
    """
    app = FastAPI(title="Markup Diff Review")
    settings_repository = ApplicationSettingsRepository(initial_settings_path)
    app.state.settings_repository = settings_repository
    display_preference = read_display_language(settings_repository.db_path)
    settings_save_lock = threading.Lock()

    def save_application_settings(
        values: ApplicationSettings, preference: str | None
    ) -> None:
        """valuesとpreferenceを確定した順に、実行中の全体設定へ適用する。"""
        nonlocal display_preference
        with settings_save_lock:
            settings_repository.save(values, display_language=preference)
            if preference is not None:
                display_preference = preference

    session_store = comparison_store or ComparisonSessionStore()
    job_manager = comparison_job_manager or ComparisonJobManager()
    resolved_git_capability = git_capability or inspect_git_capability()

    def close_runtime_state() -> None:
        """比較ジョブを止めてから一時比較セッションを破棄する。"""
        job_manager.close()
        session_store.close()

    atexit.register(close_runtime_state)
    app.router.add_event_handler("shutdown", close_runtime_state)
    app.state.comparison_session_store = session_store
    app.state.comparison_job_manager = job_manager
    app.state.git_capability = resolved_git_capability
    static_dir = PACKAGE_DIR / "static"
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    # WebとZIP描画を、同時に処理されるブラウザごとの表示言語に結び付ける。
    @app.middleware("http")
    async def apply_display_language(request: Request, call_next) -> Response:
        """requestの保存値とブラウザ言語を解決してcall_nextに渡す。"""
        if request.url.path.startswith("/static/"):
            return await call_next(request)
        value = resolve_language(
            display_preference, ",".join(request.headers.getlist("accept-language"))
        )
        with use_language(value):
            response = await call_next(request)
        if not request.url.path.startswith("/original/"):
            response.headers.setdefault("Content-Language", value)
        response.headers.add_vary_header("Accept-Language")
        return response

    # 比較実行前にも、コメントDBと独立した全体設定を編集する。
    @app.get("/settings", response_class=HTMLResponse)
    def application_settings(
        request: Request, return_to: str | None = None, saved: str | None = None
    ) -> HTMLResponse:
        """requestへ全体設定を表示し、return_toを検証して保存完了savedを示す。"""
        return TEMPLATES.TemplateResponse(
            request,
            "settings.html",
            {
                "settings": settings_repository.get(),
                "return_to": _validated_oss_return_url(return_to),
                "saved": saved == "1",
                "language_preference": display_preference,
                "error": None,
            },
        )

    @app.post("/settings")
    async def update_application_settings(request: Request) -> Response:
        """requestの固定設定だけを検証・保存し、同じ設定画面へ戻す。"""
        form = await _read_urlencoded_form(request)
        return_to = _validated_oss_return_url(form.get("return_to"))
        fields = (
            "detect_heading_number_changes",
            "detect_heading_anchor_id_changes",
            "detect_link_attribute_changes",
        )
        submitted_preference = form.get("display_language")
        if (
            (
                submitted_preference is not None
                and submitted_preference not in (AUTOMATIC_LANGUAGE, *LANGUAGE_NAMES)
            )
            or any(form.get(name) not in {"on", "off"} for name in fields)
            or any(
                form.get(name, "off") not in {"on", "off"}
                for name in ("enable_asciidoc", "enable_markdown")
            )
        ):
            return TEMPLATES.TemplateResponse(
                request,
                "settings.html",
                {
                    "settings": settings_repository.get(),
                    "return_to": return_to,
                    "saved": False,
                    "language_preference": display_preference,
                    "error": translate("設定の値が正しくない。選択し直して保存する。"),
                },
                status_code=400,
            )
        values = ApplicationSettings(
            enable_asciidoc=form.get("enable_asciidoc") == "on",
            enable_markdown=form.get("enable_markdown") == "on",
            review_settings=ReviewSettings(
                **{name: form[name] == "on" for name in fields}
            ),
        )
        await run_in_threadpool(save_application_settings, values, submitted_preference)
        return RedirectResponse(
            "/settings?" + urlencode({"return_to": return_to, "saved": "1"}),
            status_code=303,
        )

    @app.put("/settings/original-compare-mode", status_code=204)
    def save_original_compare_mode(mode: OriginalCompareMode) -> Response:
        """modeだけを全体設定に保存し、比較の再実行や遷移を伴わず応答する。"""
        if not settings_repository.save_original_compare_mode(mode):
            raise HTTPException(
                503, translate("元画面比較の表示モードを保存できない。")
            )
        return Response(status_code=204)

    # 比較前でも同梱したOSS通知を確認できる入口を提供する。
    @app.get("/licenses", response_class=HTMLResponse)
    def oss_licenses(request: Request) -> HTMLResponse:
        """requestに対し比較データやDBを読み書きせずOSS通知を表示する。"""
        return_url = _validated_oss_return_url(request.query_params.get("return_to"))
        try:
            notices, error = load_oss_notices(PACKAGE_DIR), None
        except (OSError, ValueError, KeyError):
            notices, error = [], translate("OSSのライセンス情報を読み込めない。")
        return TEMPLATES.TemplateResponse(
            request,
            "oss_licenses.html",
            {
                "notices": notices,
                "error": error,
                "oss_return_url": return_url,
            },
            status_code=503 if error else 200,
        )

    @app.get("/", response_class=HTMLResponse)
    def index(
        request: Request,
        old_site: str | None = Query(default=None),
        new_site: str | None = Query(default=None),
        db_path: str | None = Query(default=None),
        user: str | None = Query(default=None),
        status: list[str] | None = Query(default=None),
        status_filter_applied: str | None = Query(default=None),
        display_mode: str | None = Query(default=None),
        review_info: str | None = Query(default=None),
        comparison_mode: str | None = Query(default=None),
        adoc_file: str | None = Query(default=None),
        git_repository: str | None = Query(default=None),
        before_ref: str | None = Query(default=None),
        after_ref: str | None = Query(default=None),
        comparison_session: str | None = Query(default=None),
        comparison_job: str | None = Query(default=None),
        restore_only: str | None = Query(default=None),
        comparison_error: str | None = Query(default=None),
    ) -> HTMLResponse:
        """初期画面とページ一覧を表示する。

        Args:
            request: FastAPIのリクエスト。
            old_site: 比較元フォルダーの入力値。
            new_site: 比較先フォルダーの入力値。
            db_path: コメントDBパスの入力値。
            user: レビュー担当者名の入力値。
            status: ページ一覧に表示する状態のクエリ値。
            status_filter_applied: 状態フィルターが明示的に送信されたことを示す値。
            display_mode: 差分詳細のchanged表示モード。
            review_info: 元画面の変更理由・コメント表示状態。
            comparison_mode: 比較対象の入力モード。
            adoc_file: Git管理文書ファイルの入力値。
            git_repository: Gitの2リビジョン比較のリポジトリ入力値。
            before_ref: Gitの2リビジョン比較の比較元入力値。
            after_ref: Gitの2リビジョン比較の比較先入力値。
            comparison_session: 作成済みGit比較セッションID。
            comparison_job: 完了済み比較ジョブID。
            restore_only: 比較を開始せず入力値だけ復元する場合の値。
            comparison_error: 通常フォーム送信から復元する同期検証エラー。

        Returns:
            初期画面またはページ一覧のHTMLレスポンス。
        """
        requested_mode = _comparison_mode(
            comparison_mode,
            adoc_file=adoc_file,
            initial_adoc_file=initial_adoc_file,
            git_repository=git_repository,
            initial_git_repository=initial_git_repository,
        )
        git_mode_rejected = (
            requested_mode in {"git_asciidoc", "git_revisions"}
            and not resolved_git_capability.available
        )
        # Gitを利用できない初期HTMLにはGit方式の状態や入力を残さない。
        selected_mode: ComparisonMode = (
            DEFAULT_COMPARISON_MODE if git_mode_rejected else requested_mode
        )
        state = _state_from_values(
            old_site=old_site,
            new_site=new_site,
            db_path=db_path,
            user=user,
            initial_old_site=initial_old_site,
            initial_new_site=initial_new_site,
            initial_db_path=initial_db_path,
            initial_settings_path=settings_repository.db_path,
            initial_user=initial_user,
            comparison_mode=selected_mode,
            adoc_file=adoc_file,
            initial_adoc_file=initial_adoc_file,
            git_repository=git_repository,
            initial_git_repository=initial_git_repository,
            before_ref=before_ref,
            initial_before_ref=initial_before_ref,
            after_ref=after_ref,
            initial_after_ref=initial_after_ref,
            comparison_session=comparison_session,
        )
        status_filter = _page_status_filter(
            status,
            filter_applied=status_filter_applied is not None,
        )
        if (
            selected_mode == "git_revisions"
            and status is None
            and status_filter_applied is None
        ):
            status_filter = PageStatusFilter(
                statuses=GIT_REVISION_PAGE_STATUS_FILTER_OPTIONS
            )
        diff_display_mode = _diff_display_mode(display_mode)
        review_info_visibility = _review_info_visibility(review_info)
        pages: tuple[PageSummary, ...] = ()
        all_pages: tuple[PageSummary, ...] = ()
        error: str | None = comparison_error or (
            resolved_git_capability.error_message if git_mode_rejected else None
        )
        comparison_requested = False
        stored_result = False
        if comparison_job:
            completed_result = job_manager.get_result(comparison_job)
            if completed_result is None:
                error = translate(
                    "この比較ジョブは存在しないか期限切れです。比較条件を入力して再度実行してください。"
                )
            else:
                _, payload = completed_result
                if isinstance(payload, _ComparisonJobPayload):
                    state = payload.state
                    selected_mode = state.comparison_mode
                    if (
                        selected_mode == "git_revisions"
                        and status is None
                        and status_filter_applied is None
                    ):
                        status_filter = PageStatusFilter(
                            statuses=GIT_REVISION_PAGE_STATUS_FILTER_OPTIONS
                        )
                    effective_review_settings = (
                        settings_repository.get().review_settings
                    )
                    all_pages = payload.all_pages
                    error = None
                    try:
                        all_pages = payload.pages_for(
                            effective_review_settings, refresh_list=True
                        )
                    except (OSError, ValueError, ComparisonOperationError):
                        # 設定変更時にも、失われた比較HTMLを500応答へ漏らさない。
                        error = translate(
                            "保持した比較結果を読み取れない。比較条件を確認して再度比較する。"
                        )
                    pages = _filter_page_summaries(all_pages, status_filter)
                    comparison_requested = True
                    stored_result = True
                else:
                    error = translate(
                        "比較結果を読み取れません。比較を再度実行してください。"
                    )
        elif restore_only is None:
            comparison_requested = _comparison_requested(
                old_site=old_site,
                new_site=new_site,
                initial_old_site=initial_old_site,
                initial_new_site=initial_new_site,
                comparison_mode=selected_mode,
                adoc_file=adoc_file,
                initial_adoc_file=initial_adoc_file,
                git_repository=git_repository,
                initial_git_repository=initial_git_repository,
                before_ref=before_ref,
                initial_before_ref=initial_before_ref,
                after_ref=after_ref,
                initial_after_ref=initial_after_ref,
                comparison_session=comparison_session,
            )
        # 保存済みジョブの一覧もセッションのHTML欠落を確認する。
        if (
            comparison_requested
            and not stored_result
            and error is None
            and not state.comparison_session
        ):
            error = _comparison_job_input_error(state)
        if (
            selected_mode in {"git_asciidoc", "git_revisions"}
            and comparison_requested
            and error is None
        ):
            try:
                state = _git_comparison_state(state, session_store)
            except (
                GitAsciidocError,
                AsciidoctorRuntimeError,
                OSError,
                ValueError,
            ) as exc:
                error = str(exc)
        if (
            not stored_result
            and error is None
            and comparison_requested
            and (state.old_site is None or state.new_site is None)
        ):
            error = (
                translate("文書ファイルを指定してください。")
                if selected_mode == "git_asciidoc"
                else (
                    translate("Gitリポジトリ、比較元、比較先を指定してください。")
                    if selected_mode == "git_revisions"
                    else translate("old-siteとnew-siteを指定してください。")
                )
            )
        elif (
            not stored_result
            and comparison_requested
            and error is None
            and state.old_site is not None
            and state.new_site is not None
        ):
            try:
                applied_review_settings = _application_settings(
                    state, migrate=True
                ).review_settings
                all_pages = build_page_summaries(
                    state, review_settings=applied_review_settings
                )
                pages = _filter_page_summaries(all_pages, status_filter)
                if comparison_requested and not all_pages:
                    error = (
                        translate("比較対象のHTMLファイルが見つからない。")
                        if selected_mode == "git_asciidoc"
                        else (
                            None
                            if selected_mode == "git_revisions"
                            else (
                                translate(
                                    "HTMLファイルが見つかりません。Antoraで生成済みのHTML出力フォルダーを指定してください。"
                                )
                            )
                        )
                    )
            except (FileNotFoundError, NotADirectoryError) as exc:
                error = translate("フォルダーを読み取れません: %(exc)s", exc=exc)
            except OSError as exc:
                error = translate("比較中にエラーが発生しました: %(exc)s", exc=exc)

        # CLI初期値・従来URLの同期比較も、OSSとの往復で再計算しない結果として保持する。
        if comparison_requested and error is None:
            if not stored_result:

                def retain_result(context: ComparisonJobContext) -> ComparisonJobResult:
                    """contextへ比較済みデータを登録し、比較処理は実行しない。"""
                    context.begin_step(1, total_units=0)
                    return ComparisonJobResult(
                        result_url=_comparison_result_url(
                            context.job_id,
                            status_filter,
                            diff_display_mode,
                            review_info_visibility,
                        ),
                        payload=_ComparisonJobPayload(
                            state=state,
                            all_pages=all_pages,
                            review_settings=applied_review_settings,
                        ),
                    )

                retained, _ = job_manager.start(
                    secrets.token_urlsafe(24),
                    selected_mode,
                    (translate("結果準備"),),
                    retain_result,
                    retry_url=_comparison_retry_url(state, diff_display_mode),
                    run_inline=True,
                )
                comparison_job = retained.job_id
            state = replace(state, comparison_job=comparison_job)

        # ページ一覧の表示設定は保持済みの比較結果とは独立してURLから取得する。
        state = replace(
            state,
            japanese_inline_beta=request.query_params.get("japanese_inline") == "beta",
        )
        return TEMPLATES.TemplateResponse(
            request,
            "index.html",
            {
                "state": state,
                "pages": pages,
                "error": error,
                "query": _state_query(
                    state,
                    status_filter,
                    diff_display_mode,
                    review_info_visibility,
                ),
                "show_page_list": bool(all_pages) and error is None,
                "status_filter": status_filter,
                "status_options": _page_status_options(selected_mode),
                "status_labels": PAGE_STATUS_LABELS,
                # 絞り込み前の比較対象全体から状態別件数を集計する。
                "status_counts": Counter(page.status for page in all_pages),
                "display_mode": diff_display_mode,
                "review_info": review_info_visibility,
                "comparison_modes": COMPARISON_MODES,
                "git_capability": resolved_git_capability,
                "git_no_diff": bool(all_pages)
                and selected_mode == "git_asciidoc"
                and all(page.status == "unchanged" for page in all_pages),
                "git_revision_empty": comparison_requested
                and selected_mode == "git_revisions"
                and not all_pages
                and error is None,
                "review_settings": settings_repository.get().review_settings,
                "japanese_inline_toggle_url": _oss_return_url(
                    replace(state, japanese_inline_beta=not state.japanese_inline_beta),
                    status_filter,
                    diff_display_mode,
                    review_info_visibility,
                ),
                "application_settings": settings_repository.get(),
                "document_comparison_enabled": resolved_git_capability.available
                and bool(settings_repository.get().document_suffixes),
                "settings_url": "/settings?"
                + urlencode(
                    {
                        "return_to": _oss_return_url(
                            state,
                            status_filter,
                            diff_display_mode,
                            review_info_visibility,
                        )
                    }
                ),
                "comparison_request_id": secrets.token_urlsafe(24),
                "oss_return_url": _oss_return_url(
                    state, status_filter, diff_display_mode, review_info_visibility
                ),
            },
        )

    @app.post("/comparison-jobs")
    async def start_comparison_job(request: Request) -> Response:
        """比較フォームを冪等なバックグラウンドジョブとして開始する。

        Args:
            request: request IDと比較条件を含むフォーム要求。

        Returns:
            ジョブID、現在状態、および進捗画面URL。
        """
        form = await _read_urlencoded_form(request)

        def form_text(name: str) -> str | None:
            """フォームの文字列値だけを返す。

            Args:
                name: 取得するフォーム項目名。

            Returns:
                文字列値。未指定またはファイル値の場合はNone。
            """
            return form.get(name)

        requested_mode = _comparison_mode(
            form_text("comparison_mode"),
            adoc_file=form_text("adoc_file"),
            initial_adoc_file=initial_adoc_file,
            git_repository=form_text("git_repository"),
            initial_git_repository=initial_git_repository,
        )
        state = _state_from_values(
            old_site=form_text("old_site"),
            new_site=form_text("new_site"),
            db_path=form_text("db_path"),
            user=form_text("user"),
            initial_old_site=initial_old_site,
            initial_new_site=initial_new_site,
            initial_db_path=initial_db_path,
            initial_settings_path=settings_repository.db_path,
            initial_user=initial_user,
            comparison_mode=requested_mode,
            adoc_file=form_text("adoc_file"),
            initial_adoc_file=initial_adoc_file,
            git_repository=form_text("git_repository"),
            initial_git_repository=initial_git_repository,
            before_ref=form_text("before_ref"),
            initial_before_ref=initial_before_ref,
            after_ref=form_text("after_ref"),
            initial_after_ref=initial_after_ref,
        )
        display_mode = _diff_display_mode(form_text("display_mode"))
        if (
            requested_mode in {"git_asciidoc", "git_revisions"}
            and not resolved_git_capability.available
        ):
            return _comparison_start_error_response(
                request,
                state,
                display_mode,
                resolved_git_capability.error_message
                or translate("Gitを使用する比較を利用できません。"),
            )
        validation_error = _comparison_job_input_error(state)
        if validation_error is not None:
            return _comparison_start_error_response(
                request,
                state,
                display_mode,
                validation_error,
            )
        retry_url = _comparison_retry_url(state, display_mode)

        def run_job(context: ComparisonJobContext) -> ComparisonJobResult:
            """登録済み条件で比較し、結果画面用payloadを返す。

            Args:
                context: 工程、件数、および中止を管理するジョブcontext。

            Returns:
                保存済み一覧と結果URL。
            """
            return _run_comparison_job(
                context,
                state,
                session_store,
                display_mode=display_mode,
            )

        try:
            snapshot, created = job_manager.start(
                form_text("request_id") or "",
                requested_mode,
                COMPARISON_JOB_STEPS[requested_mode],
                run_job,
                retry_url=retry_url,
            )
        except ComparisonJobError as exc:
            return _comparison_start_error_response(
                request,
                state,
                display_mode,
                str(exc),
            )
        progress_url = f"/comparison-jobs/{snapshot.job_id}"
        if _comparison_job_prefers_html(request):
            return RedirectResponse(progress_url, status_code=303)
        return JSONResponse(
            {
                **_comparison_job_json(snapshot),
                "progress_url": progress_url,
                "created": created,
            },
            status_code=202 if created else 200,
        )

    @app.get("/comparison-jobs/{job_id}", response_class=HTMLResponse)
    def comparison_job_progress(request: Request, job_id: str) -> HTMLResponse:
        """再読み込み可能な比較進捗画面を表示する。

        Args:
            request: FastAPIのリクエスト。
            job_id: 状態を取得する比較ジョブID。

        Returns:
            ポーリング設定と初期状態を含むHTMLレスポンス。
        """
        snapshot = job_manager.get(job_id)
        return TEMPLATES.TemplateResponse(
            request,
            "comparison_progress.html",
            {
                "job_id": job_id,
                "job": _comparison_job_json(snapshot) if snapshot is not None else None,
                "comparison_mode_labels": COMPARISON_MODE_LABELS,
            },
        )

    @app.get("/api/comparison-jobs/{job_id}")
    def comparison_job_state(job_id: str) -> JSONResponse:
        """比較ジョブの現在状態を返して最終参照時刻を更新する。

        Args:
            job_id: 状態を取得する比較ジョブID。

        Returns:
            公開可能な状態。存在しないか期限切れの場合は404。
        """
        snapshot = job_manager.get(job_id)
        if snapshot is None:
            return JSONResponse(
                {
                    "error": (
                        translate(
                            "この比較ジョブは存在しないか期限切れです。比較条件を入力して再度実行してください。"
                        )
                    )
                },
                status_code=404,
            )
        return JSONResponse(_comparison_job_json(snapshot))

    @app.post("/api/comparison-jobs/{job_id}/cancel")
    def cancel_comparison_job(job_id: str) -> JSONResponse:
        """利用者の明示操作で比較ジョブへ冪等な中止を要求する。

        Args:
            job_id: 中止対象の比較ジョブID。

        Returns:
            中止要求設定後の公開可能な状態。
        """
        snapshot = job_manager.cancel(job_id)
        if snapshot is None:
            return JSONResponse(
                {"error": translate("中止する比較ジョブが存在しないか期限切れです。")},
                status_code=404,
            )
        return JSONResponse(_comparison_job_json(snapshot))

    @app.get("/page", response_class=HTMLResponse)
    def page_detail(
        request: Request,
        page_path: str,
        old_site: str | None = None,
        new_site: str | None = None,
        db_path: str = str(DEFAULT_DB_PATH),
        user: str = DEFAULT_USER,
        status: list[str] | None = Query(default=None),
        status_filter_applied: str | None = Query(default=None),
        display_mode: str | None = Query(default=None),
        review_info: str | None = Query(default=None),
        comparison_mode: str | None = Query(default=None),
        adoc_file: str | None = Query(default=None),
        comparison_session: str | None = Query(default=None),
        comparison_job: str | None = Query(default=None),
        heading_anchor_detection: str | None = Query(default=None),
        link_attribute_detection: str | None = Query(default=None),
        heading_number_detection: str | None = Query(default=None),
    ) -> HTMLResponse:
        """ページ単位の差分詳細を表示する。

        Args:
            request: FastAPIのリクエスト。
            page_path: old/newサイトからのページ相対パス。
            old_site: 比較元フォルダーの入力値。
            new_site: 比較先フォルダーの入力値。
            db_path: コメントDBパスの入力値。
            user: レビュー担当者名の入力値。
            status: ページ一覧に表示する状態のクエリ値。
            status_filter_applied: 状態フィルターが明示的に送信されたことを示す値。
            display_mode: changedブロックの表示モード。
            review_info: 元画面の変更理由・コメント表示状態。
            comparison_mode: 比較対象の入力モード。
            adoc_file: Git管理AsciiDocの表示用入力値。
            comparison_session: 作成済みGit比較セッションID。
            comparison_job: OSS画面から一覧へ戻るための保存結果ID。
            heading_anchor_detection: ページ限定のアンカーID検出設定値。
            link_attribute_detection: ページ限定のリンク先・属性検出設定値。
            heading_number_detection: ページ限定の章・節番号検出設定値。

        Returns:
            差分詳細画面のHTMLレスポンス。
        """
        state = _request_review_state(
            old_site=old_site,
            new_site=new_site,
            db_path=db_path,
            user=user,
            comparison_mode=comparison_mode,
            adoc_file=adoc_file,
            comparison_session=comparison_session,
            session_store=session_store,
            git_capability=resolved_git_capability,
            settings_path=settings_repository.db_path,
        )
        state = replace(
            state,
            comparison_job=comparison_job,
            japanese_inline_beta=request.query_params.get("japanese_inline") == "beta",
        )
        status_filter = _page_status_filter(
            status,
            filter_applied=status_filter_applied is not None,
        )
        diff_display_mode = _diff_display_mode(display_mode)
        review_info_visibility = _review_info_visibility(review_info)
        settings_override = _page_review_settings_override(
            heading_anchor_detection,
            link_attribute_detection,
            heading_number_detection,
        )
        detail = build_page_detail(state, page_path, settings_override)
        return TEMPLATES.TemplateResponse(
            request,
            "page.html",
            {
                "state": state,
                "detail": detail,
                "file_switch_entries": _file_switch_entries(
                    job_manager, state, status_filter, detail
                ),
                "oss_return_url": _oss_return_url(
                    state, status_filter, diff_display_mode, review_info_visibility
                ),
                "original_compare_url": _original_compare_url(
                    page_path,
                    state,
                    status_filter,
                    diff_display_mode,
                    settings_override,
                    review_info_visibility,
                ),
                "query": _state_query(
                    state,
                    status_filter,
                    diff_display_mode,
                    review_info_visibility,
                ),
                "status_filter": status_filter,
                "display_mode": diff_display_mode,
                "review_info": review_info_visibility,
                "side_by_side_url": _page_url(
                    page_path,
                    state,
                    status_filter,
                    "side-by-side",
                    settings_override,
                    review_info_visibility,
                ),
                "unified_url": _page_url(
                    page_path,
                    state,
                    status_filter,
                    "unified",
                    settings_override,
                    review_info_visibility,
                ),
                "japanese_inline_toggle_url": _page_url(
                    page_path,
                    replace(state, japanese_inline_beta=not state.japanese_inline_beta),
                    status_filter,
                    diff_display_mode,
                    settings_override,
                    review_info_visibility,
                ),
                "settings_reset_url": _page_url(
                    page_path,
                    state,
                    status_filter,
                    diff_display_mode,
                    review_info=review_info_visibility,
                ),
            },
        )

    @app.get("/page/original-compare", response_class=HTMLResponse)
    def original_compare(
        request: Request,
        page_path: str,
        old_site: str | None = None,
        new_site: str | None = None,
        db_path: str = str(DEFAULT_DB_PATH),
        user: str = DEFAULT_USER,
        status: list[str] | None = Query(default=None),
        status_filter_applied: str | None = Query(default=None),
        display_mode: str | None = Query(default=None),
        review_info: str | None = Query(default=None),
        comparison_mode: str | None = Query(default=None),
        adoc_file: str | None = Query(default=None),
        comparison_session: str | None = Query(default=None),
        comparison_job: str | None = Query(default=None),
        heading_anchor_detection: str | None = Query(default=None),
        link_attribute_detection: str | None = Query(default=None),
        heading_number_detection: str | None = Query(default=None),
    ) -> HTMLResponse:
        """変更前後のオリジナルHTML画面を左右に並べて表示する。

        Args:
            request: FastAPIのリクエスト。
            page_path: old/newサイトからのページ相対パス。
            old_site: 比較元フォルダーの入力値。
            new_site: 比較先フォルダーの入力値。
            db_path: コメントDBパスの入力値。
            user: レビュー担当者名の入力値。
            status: ページ一覧に表示する状態のクエリ値。
            status_filter_applied: 状態フィルターが明示的に送信されたことを示す値。
            display_mode: 差分詳細へ戻る際に維持する表示モード。
            review_info: 変更理由・コメントの表示状態。
            comparison_mode: 比較対象の入力モード。
            adoc_file: Git管理AsciiDocの表示用入力値。
            comparison_session: 作成済みGit比較セッションID。
            comparison_job: OSS画面から一覧へ戻るための保存結果ID。
            heading_anchor_detection: 差分詳細へ戻る際に維持するアンカーID検出設定値。
            link_attribute_detection: 差分詳細へ戻る際に維持するリンク先・属性検出設定値。
            heading_number_detection: ページ限定の章・節番号検出設定値。

        Returns:
            元画面比較画面のHTMLレスポンス。
        """
        state = _request_review_state(
            old_site=old_site,
            new_site=new_site,
            db_path=db_path,
            user=user,
            comparison_mode=comparison_mode,
            adoc_file=adoc_file,
            comparison_session=comparison_session,
            session_store=session_store,
            git_capability=resolved_git_capability,
            settings_path=settings_repository.db_path,
        )
        state = replace(
            state,
            comparison_job=comparison_job,
            japanese_inline_beta=request.query_params.get("japanese_inline") == "beta",
        )
        status_filter = _page_status_filter(
            status,
            filter_applied=status_filter_applied is not None,
        )
        diff_display_mode = _diff_display_mode(display_mode)
        review_info_visibility = _review_info_visibility(review_info)
        settings_override = _page_review_settings_override(
            heading_anchor_detection,
            link_attribute_detection,
            heading_number_detection,
        )
        detail = build_page_detail(state, page_path, settings_override)
        original_diff_targets = _original_diff_targets(detail)
        requested_mode = request.query_params.get("original_mode")
        return TEMPLATES.TemplateResponse(
            request,
            "original_compare.html",
            {
                "state": state,
                "detail": detail,
                "file_switch_entries": _file_switch_entries(
                    job_manager, state, status_filter, detail
                ),
                "oss_return_url": _oss_return_url(
                    state, status_filter, diff_display_mode, review_info_visibility
                ),
                "original_diff_targets": original_diff_targets,
                "original_mode": (
                    requested_mode
                    if requested_mode in {"focus", "standard"}
                    else settings_repository.get_original_compare_mode()
                ),
                "page_detail_url": _page_url(
                    page_path,
                    state,
                    status_filter,
                    diff_display_mode,
                    settings_override,
                    review_info_visibility,
                ),
                "query": _state_query(
                    state,
                    status_filter,
                    diff_display_mode,
                    review_info_visibility,
                ),
                "status_filter": status_filter,
                "display_mode": diff_display_mode,
                "review_info": review_info_visibility,
            },
        )

    @app.get("/original/{side}/{site_token}/{file_path:path}")
    def original_file(
        request: Request,
        side: Literal["old", "new"],
        site_token: str,
        file_path: str,
        diff_overlay: str | None = Query(default=None),
        old_site: str | None = Query(default=None),
        new_site: str | None = Query(default=None),
        db_path: str = str(DEFAULT_DB_PATH),
        user: str = DEFAULT_USER,
        comparison_mode: str | None = Query(default=None),
        adoc_file: str | None = Query(default=None),
        comparison_session: str | None = Query(default=None),
        heading_anchor_detection: str | None = Query(default=None),
        link_attribute_detection: str | None = Query(default=None),
        heading_number_detection: str | None = Query(default=None),
    ) -> Response:
        """変更前または変更後の元ファイルか注釈付きHTMLを表示する。

        Args:
            request: 元画面の表示条件を含むHTTP要求。
            side: 表示対象。変更前はold、変更後はnew。
            site_token: 対象サイトルートを表すURL-safeトークン。
            file_path: old/newサイトからのファイル相対パス。
            diff_overlay: 元画面差分注釈を有効にする表示専用値。
            old_site: 比較元フォルダーの入力値。
            new_site: 比較先フォルダーの入力値。
            db_path: コメントDBパスの入力値。
            user: レビュー担当者名の入力値。
            comparison_mode: 比較対象の入力モード。
            adoc_file: Git管理AsciiDocの表示用入力値。
            comparison_session: 作成済みGit比較セッションID。
            heading_anchor_detection: ページ単位のアンカーID検出設定値。
            link_attribute_detection: ページ単位のリンク属性検出設定値。
            heading_number_detection: ページ限定の章・節番号検出設定値。

        Raises:
            HTTPException: 対象ファイルが存在しない、または安全に配信できない場合。

        Returns:
            元ファイルまたは差分注釈付きHTMLのレスポンス。
        """
        try:
            site_root = _original_site_root(
                side,
                site_token,
                session_store=session_store,
            )
            original_path = _resolve_original_file_path(site_root, file_path)
        except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if diff_overlay != "1" or original_path.suffix.lower() != ".html":
            return FileResponse(original_path)

        state = _request_review_state(
            old_site=old_site,
            new_site=new_site,
            db_path=db_path,
            user=user,
            comparison_mode=comparison_mode,
            adoc_file=adoc_file,
            comparison_session=comparison_session,
            session_store=session_store,
            git_capability=resolved_git_capability,
            settings_path=settings_repository.db_path,
        )
        expected_root = state.old_site if side == "old" else state.new_site
        if expected_root is None or expected_root.resolve() != site_root.resolve():
            raise HTTPException(
                status_code=404,
                detail="original site token does not match comparison state",
            )
        settings_override = _page_review_settings_override(
            heading_anchor_detection,
            link_attribute_detection,
            heading_number_detection,
        )
        state = replace(
            state,
            japanese_inline_beta=request.query_params.get("japanese_inline") == "beta",
        )
        detail = build_page_detail(state, file_path, settings_override)
        annotated_html = annotate_original_html(
            original_path.read_text(encoding="utf-8", errors="replace"),
            _original_diff_annotations(detail, side),
            stylesheet_url=(
                "/static/original-overlay.css?v="
                f"{TEMPLATES.env.globals['static_asset_versions']['original-overlay.css']}"
            ),
        )
        return HTMLResponse(
            annotated_html,
            headers={
                "Content-Security-Policy": (
                    "default-src 'self' data: blob:; "
                    "script-src 'none'; connect-src 'none'; object-src 'none'; "
                    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                    "font-src 'self' data:; media-src 'self' data: blob:; "
                    "frame-src 'none'; base-uri 'self'; form-action 'none'"
                )
            },
        )

    @app.post("/comments")
    async def add_comment(request: Request) -> RedirectResponse:
        """差分ブロックへコメントを保存する。

        Args:
            request: FastAPIのリクエスト。

        Returns:
            保存元に応じた差分詳細または元画面比較へのリダイレクト。
        """
        form = await _read_urlencoded_form(request)
        page_path = _required_comment_form_value(form, "page_path")
        diff_block_id = _required_comment_form_value(form, "diff_block_id")
        body = form.get("body")
        if body is None:
            raise HTTPException(
                status_code=400, detail=translate("コメント本文が必要です。")
            )
        state = _request_review_state(
            old_site=form.get("old_site"),
            new_site=form.get("new_site"),
            db_path=form.get("db_path") or str(DEFAULT_DB_PATH),
            user=form.get("user") or DEFAULT_USER,
            comparison_mode=form.get("comparison_mode"),
            adoc_file=form.get("adoc_file"),
            comparison_session=form.get("comparison_session"),
            session_store=session_store,
            git_capability=resolved_git_capability,
            settings_path=settings_repository.db_path,
        )
        repository = CommentRepository(state.db_path)
        try:
            repository.add_comment(
                page_path,
                diff_block_id,
                body,
                author=state.user,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=translate("コメント本文が必要です。")
            ) from exc
        return RedirectResponse(
            _comment_return_url(form, state, job_manager),
            status_code=303,
        )

    @app.post("/comments/{comment_id}/edit")
    async def edit_comment(comment_id: int, request: Request) -> RedirectResponse:
        """選択中DBのコメント本文だけを更新する。

        Args:
            comment_id: 更新対象のcomments.id。
            request: FastAPIのリクエスト。

        Returns:
            操作元の差分詳細または元画面比較へのリダイレクト。
        """
        form = await _read_urlencoded_form(request)
        body = form.get("body")
        if body is None:
            raise HTTPException(
                status_code=400, detail=translate("コメント本文が必要です。")
            )
        state = _request_review_state(
            old_site=form.get("old_site"),
            new_site=form.get("new_site"),
            db_path=form.get("db_path") or str(DEFAULT_DB_PATH),
            user=form.get("user") or DEFAULT_USER,
            comparison_mode=form.get("comparison_mode"),
            adoc_file=form.get("adoc_file"),
            comparison_session=form.get("comparison_session"),
            session_store=session_store,
            git_capability=resolved_git_capability,
            settings_path=settings_repository.db_path,
        )
        repository = CommentRepository(state.db_path)
        _comment_for_mutation(repository, comment_id, form)
        try:
            repository.update_comment(comment_id, body)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=translate("コメント本文が必要です。")
            ) from exc
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=translate("コメントが見つかりません。")
            ) from exc
        return RedirectResponse(
            _comment_return_url(form, state, job_manager), status_code=303
        )

    @app.post("/comments/{comment_id}/status")
    async def change_comment_status(
        comment_id: int, request: Request
    ) -> RedirectResponse:
        """選択中DBのコメント状態だけをopenまたはresolvedへ更新する。

        Args:
            comment_id: 状態変更対象のcomments.id。
            request: FastAPIのリクエスト。

        Returns:
            操作元の差分詳細または元画面比較へのリダイレクト。
        """
        form = await _read_urlencoded_form(request)
        status = _required_comment_form_value(form, "status")
        if status not in {"open", "resolved"}:
            raise HTTPException(
                status_code=400,
                detail=translate(
                    "コメント状態はopenまたはresolvedで指定してください。"
                ),
            )
        state = _request_review_state(
            old_site=form.get("old_site"),
            new_site=form.get("new_site"),
            db_path=form.get("db_path") or str(DEFAULT_DB_PATH),
            user=form.get("user") or DEFAULT_USER,
            comparison_mode=form.get("comparison_mode"),
            adoc_file=form.get("adoc_file"),
            comparison_session=form.get("comparison_session"),
            session_store=session_store,
            git_capability=resolved_git_capability,
            settings_path=settings_repository.db_path,
        )
        repository = CommentRepository(state.db_path)
        _comment_for_mutation(repository, comment_id, form)
        try:
            repository.resolve_comment(comment_id, resolved=status == "resolved")
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=translate("コメントが見つかりません。")
            ) from exc
        return RedirectResponse(
            _comment_return_url(form, state, job_manager), status_code=303
        )

    @app.post("/comments/{comment_id}/delete")
    async def delete_comment(comment_id: int, request: Request) -> RedirectResponse:
        """選択中DBの対象コメント1件だけを削除する。

        Args:
            comment_id: 削除対象のcomments.id。
            request: FastAPIのリクエスト。

        Returns:
            操作元の差分詳細または元画面比較へのリダイレクト。
        """
        form = await _read_urlencoded_form(request)
        state = _request_review_state(
            old_site=form.get("old_site"),
            new_site=form.get("new_site"),
            db_path=form.get("db_path") or str(DEFAULT_DB_PATH),
            user=form.get("user") or DEFAULT_USER,
            comparison_mode=form.get("comparison_mode"),
            adoc_file=form.get("adoc_file"),
            comparison_session=form.get("comparison_session"),
            session_store=session_store,
            git_capability=resolved_git_capability,
            settings_path=settings_repository.db_path,
        )
        repository = CommentRepository(state.db_path)
        _comment_for_mutation(repository, comment_id, form)
        try:
            repository.delete_comment(comment_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=translate("コメントが見つかりません。")
            ) from exc
        return RedirectResponse(
            _comment_return_url(form, state, job_manager), status_code=303
        )

    @app.post("/review-package")
    async def export_review_package(request: Request) -> FileResponse:
        """完了済み比較を自己完結したレビューZIPとして返す。

        Args:
            request: ページ一覧のURLエンコード済みフォーム要求。

        Raises:
            HTTPException: 比較条件、セッション、または出力処理が不正な場合。

        Returns:
            応答完了後に一時領域を削除するZIPダウンロード応答。
        """
        form = await _read_urlencoded_form(request)
        state = _request_review_state(
            old_site=form.get("old_site"),
            new_site=form.get("new_site"),
            db_path=form.get("db_path") or str(DEFAULT_DB_PATH),
            user=form.get("user") or DEFAULT_USER,
            comparison_mode=form.get("comparison_mode"),
            adoc_file=form.get("adoc_file"),
            comparison_session=form.get("comparison_session"),
            session_store=session_store,
            git_capability=resolved_git_capability,
            settings_path=settings_repository.db_path,
        )
        comparison_id = f"cmp_{secrets.token_hex(16)}"
        temporary_directory = tempfile.TemporaryDirectory(
            prefix="markup-diff-review-package-"
        )
        archive_path = (
            Path(temporary_directory.name) / f"markup-diff-review-{comparison_id}.zip"
        )
        try:
            await run_in_threadpool(
                export_review_package_to_path,
                archive_path,
                state,
                comparison_id=comparison_id,
                editable=form.get("editable") == "1",
            )
        except ReviewPackageInputError as exc:
            temporary_directory.cleanup()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            temporary_directory.cleanup()
            LOGGER.exception(
                "Review package export failed mode=%s", state.comparison_mode
            )
            raise HTTPException(
                status_code=500,
                detail=translate("レビューZIPを作成できませんでした。"),
            ) from exc

        return FileResponse(
            archive_path,
            media_type="application/zip",
            filename=archive_path.name,
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(temporary_directory.cleanup),
        )

    @app.post("/review-response")
    async def import_review_response(
        request: Request, db_path: str, comparison_job: str | None = None
    ) -> JSONResponse:
        """requestのJSONをdb_pathへ取り込み、comparison_jobの一覧を更新する。"""
        path = Path(db_path).expanduser()
        if not path.is_file():
            raise HTTPException(
                400, detail=translate("出力元のコメントDBを指定してください。")
            )
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise HTTPException(
                    413, detail=translate("コメントJSONが大きすぎます。")
                )
        try:
            response = ReviewResponse.parse(bytes(raw))
            applied, skipped = await run_in_threadpool(
                lambda: CommentRepository(
                    path, initialize=False
                ).import_review_response(response)
            )
        except ReviewResponseError as exc:
            raise HTTPException(
                409,
                detail=translate(
                    "コメントJSONを取り込めません。対象や変更内容を確認してください。"
                )
                + f" ({exc})",
            ) from exc
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(
                400, detail=translate("出力元のコメントDBを指定してください。")
            ) from exc
        completed = job_manager.get_result(comparison_job) if comparison_job else None
        if completed is not None:
            _, payload = completed
            if (
                isinstance(payload, _ComparisonJobPayload)
                and payload.state.db_path.resolve() == path.resolve()
            ):
                payload.request_list_refresh()
        return JSONResponse({"applied": applied, "skipped": skipped})

    @app.post("/review-settings")
    async def save_review_settings(request: Request) -> RedirectResponse:
        """旧フォーム要求の差分検出設定を全体設定DBへ保存する。

        Args:
            request: FastAPIのURLエンコード済みフォーム要求。

        Returns:
            同じ比較条件のページ一覧へのリダイレクト。
        """
        form = await _read_urlencoded_form(request)
        state = _request_review_state(
            old_site=form.get("old_site"),
            new_site=form.get("new_site"),
            db_path=form.get("db_path") or str(DEFAULT_DB_PATH),
            user=form.get("user") or DEFAULT_USER,
            comparison_mode=form.get("comparison_mode"),
            adoc_file=form.get("adoc_file"),
            comparison_session=form.get("comparison_session"),
            session_store=session_store,
            git_capability=resolved_git_capability,
            settings_path=settings_repository.db_path,
        )
        settings_repository.save(
            replace(
                settings_repository.get(),
                review_settings=ReviewSettings(
                    detect_heading_anchor_id_changes=(
                        form.get("detect_heading_anchor_id_changes") == "on"
                    ),
                    detect_link_attribute_changes=(
                        form.get("detect_link_attribute_changes") == "on"
                    ),
                    detect_heading_number_changes=(
                        form.get("detect_heading_number_changes") == "on"
                    ),
                ),
            )
        )
        status_filter = _page_status_filter(
            _split_status_filter_value(form.get("selected_statuses")),
            filter_applied=bool(form.get("status_filter_applied")),
        )
        return RedirectResponse(
            f"/?{_state_query(state, status_filter)}",
            status_code=303,
        )

    @app.get("/api/select-folder")
    async def select_folder(target: str = "old_site") -> JSONResponse:
        """OSフォルダー選択ダイアログを開き、選択パスを返す。

        Args:
            target: 呼び出し元の入力欄名。

        Returns:
            選択されたフォルダーパス。ダイアログを使えない場合は空文字とメッセージ。
        """
        LOGGER.info("Folder selection requested target=%s", target)
        selection = _select_folder()
        if selection.path:
            LOGGER.info(
                "Folder selection completed target=%s path=%s",
                target,
                selection.path,
            )
        elif selection.message:
            LOGGER.warning("Folder selection unavailable target=%s", target)
        else:
            LOGGER.info("Folder selection cancelled target=%s", target)
        return JSONResponse(
            {
                "target": target,
                "path": selection.path,
                "message": selection.message,
            }
        )

    @app.get("/api/select-file")
    async def select_file(target: str = "adoc_file") -> JSONResponse:
        """OSファイル選択ダイアログを開き、選択パスを返す。

        Args:
            target: 呼び出し元の入力欄名。

        Returns:
            選択されたファイルパス。ダイアログを使えない場合は手入力案内。
        """
        LOGGER.info("File selection requested target=%s", target)
        selection = _select_file()
        return JSONResponse(
            {
                "target": target,
                "path": selection.path,
                "message": selection.message,
            }
        )

    return app


def _comparison_job_input_error(state: ReviewState) -> str | None:
    """バックグラウンド開始前に方式別の必須入力を検証する。

    Args:
        state: 比較フォームから構築した比較条件。

    Returns:
        入力不足の利用者向けメッセージ。必須入力が揃う場合はNone。
    """
    if (
        state.comparison_mode in {"git_asciidoc", "git_revisions"}
        and not state.document_suffixes
    ):
        return translate(
            "文書比較は設定で無効になっている。設定でAsciiDocまたはMarkdownを有効にする。"
        )
    if state.comparison_mode == "git_asciidoc":
        if state.adoc_file is None:
            return translate("文書ファイルを指定してください。")
        suffix = state.adoc_file.suffix.lower()
        if suffix in DOCUMENT_SUFFIXES and suffix not in state.document_suffixes:
            return translate(
                "この文書形式は設定で無効になっている。比較対象の形式を設定で変更する。"
            )
        return None
    if state.comparison_mode == "git_revisions":
        if state.git_repository is None or not state.before_ref or not state.after_ref:
            return translate("Gitリポジトリ、比較元、比較先を指定してください。")
        return None
    if state.old_site is None or state.new_site is None:
        return translate("old-siteとnew-siteを指定してください。")
    return None


def _comparison_result_url(
    job_id: str,
    status_filter: PageStatusFilter | None = None,
    display_mode: DiffDisplayMode = DEFAULT_DIFF_DISPLAY_MODE,
    review_info: ReviewInfoVisibility = DEFAULT_REVIEW_INFO_VISIBILITY,
    *,
    japanese_inline_beta: bool = False,
) -> str:
    """保存済み結果と表示条件だけを含む一覧URLを返す。

    Args:
        job_id: 再利用する保存結果の識別子。
        status_filter: ページ一覧の状態フィルター。
        display_mode: 差分詳細の表示モード。
        review_info: 元画面の変更理由・コメント表示状態。
        japanese_inline_beta: 日本語の語句単位表示を利用するか。

    Returns:
        比較を再実行せず保存結果を表示するローカルURL。
    """
    items = [("comparison_job", job_id), ("display_mode", display_mode)]
    if status_filter is not None and (
        status_filter.applied or status_filter.statuses != DEFAULT_PAGE_STATUS_FILTER
    ):
        items.append(("status_filter_applied", "1"))
        items.extend(("status", status) for status in status_filter.statuses)
    if review_info != DEFAULT_REVIEW_INFO_VISIBILITY:
        items.append(("review_info", review_info))
    if japanese_inline_beta:
        items.append(("japanese_inline", "beta"))
    return f"/?{urlencode(items)}"


def _oss_return_url(
    state: ReviewState,
    status_filter: PageStatusFilter,
    display_mode: DiffDisplayMode,
    review_info: ReviewInfoVisibility,
) -> str:
    """比較状態と表示条件からOSS画面の再比較しない戻り先を返す。

    Args:
        state: 保存結果IDを含む現在の比較状態。
        status_filter: 一覧の状態フィルター。
        display_mode: 差分詳細の表示モード。
        review_info: 元画面の変更理由・コメント表示状態。
    """
    if state.comparison_job:
        return _comparison_result_url(
            state.comparison_job,
            status_filter,
            display_mode,
            review_info,
            japanese_inline_beta=state.japanese_inline_beta,
        )
    return _comparison_retry_url(state, display_mode)


def _validated_oss_return_url(value: str | None) -> str:
    """valueを比較の自動開始や外部遷移のないOSS戻り先へ制限する。"""
    fallback = "/?restore_only=1"
    if not value:
        return fallback
    try:
        target = urlsplit(value)
        query = parse_qs(target.query)
    except ValueError:
        return fallback
    if (
        target.scheme
        or target.netloc
        or target.path != "/"
        or "\\" in value
        or not (query.get("comparison_job") or query.get("restore_only") == ["1"])
    ):
        return fallback
    return urlunsplit(("", "", "/", target.query, ""))


def _comparison_retry_url(
    state: ReviewState,
    display_mode: DiffDisplayMode,
    *,
    error: str | None = None,
) -> str:
    """比較を自動再開せずフォーム値だけ復元するローカルURLを返す。

    Args:
        state: ジョブへ登録した比較条件。
        display_mode: 入力画面へ維持するchanged表示モード。
        error: 入力画面へ表示する同期検証エラー。

    Returns:
        `restore_only=1`を含むレビュー対象入力画面URL。
    """
    input_state = replace(state, comparison_session=None, japanese_inline_beta=False)
    items = _state_query_items(input_state, display_mode=display_mode)
    items.append(("restore_only", "1"))
    if error is not None:
        items.append(("comparison_error", error))
    return f"/?{urlencode(items)}"


def _comparison_job_prefers_html(request: Request) -> bool:
    """比較開始要求がブラウザのHTML遷移を要求するか判定する。

    Args:
        request: 比較開始要求。

    Returns:
        Acceptヘッダーにtext/htmlが含まれる場合はTrue。
    """
    return "text/html" in request.headers.get("accept", "").lower()


def _comparison_start_error_response(
    request: Request,
    state: ReviewState,
    display_mode: DiffDisplayMode,
    error: str,
) -> Response:
    """比較開始時のエラーを要求形式に合うレスポンスへ変換する。

    Args:
        request: 比較開始要求。
        state: 入力値から構築した比較条件。
        display_mode: 入力画面へ維持するchanged表示モード。
        error: 利用者へ返す同期検証エラー。

    Returns:
        HTML要求には入力画面へのリダイレクト、API要求にはJSONエラー。
    """
    if _comparison_job_prefers_html(request):
        return RedirectResponse(
            _comparison_retry_url(state, display_mode, error=error),
            status_code=303,
        )
    return JSONResponse({"error": error}, status_code=400)


def _run_comparison_job(
    context: ComparisonJobContext,
    initial_state: ReviewState,
    session_store: ComparisonSessionStore,
    *,
    display_mode: DiffDisplayMode,
) -> ComparisonJobResult:
    """一つの比較方法を固定工程で実行し、再利用可能な一覧を返す。

    Args:
        context: 工程、件数、および中止状態を管理するジョブcontext。
        initial_state: 開始APIで検証した比較条件。
        session_store: Git比較の一時スナップショットを所有するストア。
        display_mode: 完了後の差分詳細へ維持するchanged表示モード。

    Returns:
        完了結果URL、画面payload、および完了直前中止用cleanup。
    """
    state = initial_state
    created_session_id: str | None = None
    try:
        if state.comparison_mode == "generated_sites":
            context.begin_step(1)
            validation_error = _comparison_job_input_error(state)
            if validation_error is not None:
                validation_exception = ValueError(validation_error)
                raise ComparisonOperationError(
                    "input",
                    N_("比較条件の確認"),
                    validation_exception,
                ) from validation_exception
            assert state.old_site is not None
            assert state.new_site is not None
            context.begin_step(2)
            site_pages = _scan_sites_for_comparison_job(state)
            if not site_pages:
                no_pages_exception = ValueError(
                    N_(
                        "HTMLファイルが見つかりません。Antoraで生成済みのHTML出力フォルダーを指定してください。"
                    )
                )
                raise ComparisonOperationError(
                    "target_scan",
                    N_("比較対象ページの列挙"),
                    no_pages_exception,
                ) from no_pages_exception
            context.begin_step(3, total_units=len(site_pages))
            result_step = 4
        else:
            try:
                state = _git_comparison_state(state, session_store)
            except AsciidoctorRuntimeError as exc:
                raise ComparisonOperationError(
                    "asciidoc",
                    N_("文書変換"),
                    exc,
                ) from exc
            except GitAsciidocError as exc:
                raise ComparisonOperationError("git", N_("Git処理"), exc) from exc
            except OSError as exc:
                raise ComparisonOperationError(
                    "file_io",
                    N_("比較用ファイルの読み取り"),
                    exc,
                ) from exc
            except ValueError as exc:
                raise ComparisonOperationError(
                    "input",
                    N_("比較条件の確認"),
                    exc,
                ) from exc
            created_session_id = state.comparison_session
            assert state.old_site is not None
            assert state.new_site is not None
            page_step = 4 if state.comparison_mode == "git_asciidoc" else 5
            expected_page_count = len(state.page_paths or ())
            context.begin_step(page_step, total_units=expected_page_count)
            site_pages = _scan_sites_for_comparison_job(state)
            if len(site_pages) != expected_page_count:
                incomplete_html_exception = ValueError(
                    N_("比較用HTMLを読み取れません。比較を再度実行してください。")
                )
                raise ComparisonOperationError(
                    "file_io",
                    N_("比較用HTMLの読み取り"),
                    incomplete_html_exception,
                ) from incomplete_html_exception
            if state.comparison_mode == "git_asciidoc" and not site_pages:
                missing_html_exception = ValueError(
                    N_("比較対象のHTMLファイルが見つからない。")
                )
                raise ComparisonOperationError(
                    "file_io",
                    N_("比較用HTMLの読み取り"),
                    missing_html_exception,
                ) from missing_html_exception
            result_step = 5 if state.comparison_mode == "git_asciidoc" else 6

        applied_review_settings = _application_settings(
            state, migrate=True
        ).review_settings
        all_pages = build_page_summaries(
            state, site_pages=site_pages, review_settings=applied_review_settings
        )
        context.begin_step(result_step)
        context.raise_if_cancelled()
        cleanup_on_cancel: Callable[[], None] | None = None
        if created_session_id is not None:

            def discard_unused_session() -> None:
                """完了確定前に中止されたGit比較セッションを破棄する。"""
                session_store.discard(created_session_id)

            cleanup_on_cancel = discard_unused_session
        return ComparisonJobResult(
            result_url=_comparison_result_url(
                context.job_id, display_mode=display_mode
            ),
            payload=_ComparisonJobPayload(
                state=state,
                all_pages=all_pages,
                review_settings=applied_review_settings,
            ),
            cleanup_on_cancel=cleanup_on_cancel,
        )
    except Exception:
        if created_session_id is not None:
            session_store.discard(created_session_id)
        raise


def _scan_sites_for_comparison_job(state: ReviewState) -> tuple[SitePage, ...]:
    """比較側を特定できる確認後にジョブ用サイト列を取得する。

    Args:
        state: old/newサイトと対象相対パスを持つ比較条件。

    Returns:
        比較対象ページの突き合わせ結果。
    """
    assert state.old_site is not None
    assert state.new_site is not None
    comparison_roots: tuple[tuple[ComparisonSide, Path], ...] = (
        ("old", state.old_site),
        ("new", state.new_site),
    )
    for comparison_side, site_root in comparison_roots:
        with _comparison_operation(
            "target_scan",
            N_("比較フォルダーの確認"),
            comparison_side=comparison_side,
        ):
            if not site_root.exists():
                raise FileNotFoundError(site_root)
            if not site_root.is_dir():
                raise NotADirectoryError(site_root)

    with _comparison_operation("target_scan", N_("比較対象ページの列挙")):
        return scan_sites(
            state.old_site,
            state.new_site,
            relative_paths=state.page_paths,
        )


@contextmanager
def _comparison_operation(
    kind: ComparisonFailureKind,
    operation: str,
    *,
    target_page: str | None = None,
    comparison_side: ComparisonSide | None = None,
) -> Iterator[None]:
    """ジョブ内の処理例外へ安全な分類と対象位置を付与する。

    Args:
        kind: 利用者向け文言へ変換する失敗分類。
        operation: 固定した詳細処理名。
        target_page: old/newサイトからの相対対象ページ。
        comparison_side: 変更前または変更後。

    Yields:
        呼び出し元が実行する処理境界。
    """
    try:
        yield
    except (ComparisonJobCancelled, ComparisonOperationError):
        raise
    except Exception as exc:
        if current_job_context() is None:
            raise
        raise ComparisonOperationError(
            kind,
            operation,
            exc,
            target_page=target_page,
            comparison_side=comparison_side,
        ) from exc


def _comparison_job_json(snapshot: ComparisonJobSnapshot) -> dict[str, object]:
    """ジョブ状態をローカルパスを含まないJSONへ変換する。

    Args:
        snapshot: managerから取得したimmutableなジョブ状態。

    Returns:
        進捗画面へ公開できるJSONオブジェクト。
    """
    failure = snapshot.failure
    return {
        "job_id": snapshot.job_id,
        "status": snapshot.status,
        "comparison_mode": snapshot.comparison_mode,
        "comparison_mode_label": translate(
            COMPARISON_MODE_LABELS[snapshot.comparison_mode]
        ),
        "step_number": snapshot.step_number,
        "total_steps": snapshot.total_steps,
        "step_name": translate(snapshot.step_name),
        "step_names": [translate(name) for name in snapshot.step_names],
        "completed_units": snapshot.completed_units,
        "total_units": snapshot.total_units,
        "started_at": snapshot.started_at.isoformat(),
        "last_accessed_at": snapshot.last_accessed_at.isoformat(),
        "elapsed_seconds": round(snapshot.elapsed_seconds, 3),
        "result_url": snapshot.result_url,
        "retry_url": (
            _comparison_failure_retry_url(snapshot.retry_url, failure)
            if failure is not None
            else snapshot.retry_url
        ),
        "error": translate(snapshot.error) if snapshot.error is not None else None,
        "failure": _comparison_failure_json(failure),
        "cancel_requested": snapshot.cancel_requested,
    }


def _comparison_failure_json(
    failure: ComparisonJobFailure | None,
) -> dict[str, str | None] | None:
    """安全な失敗モデルを進捗画面用JSONへ変換する。

    Args:
        failure: managerが正規化した失敗情報。

    Returns:
        固定フィールドのJSONオブジェクト。失敗していない場合はNone。
    """
    if failure is None:
        return None
    side_labels: dict[ComparisonSide, str] = {
        "old": translate("変更前"),
        "new": translate("変更後"),
    }
    return {
        "summary": translate(failure.summary),
        "step_name": translate(failure.step_name),
        "target_page": failure.target_page,
        "comparison_side": failure.comparison_side,
        "comparison_side_label": (
            side_labels[failure.comparison_side]
            if failure.comparison_side is not None
            else None
        ),
        "operation": translate(failure.operation),
        "cause": translate(failure.cause),
        "action": translate(failure.action),
        "error_id": failure.error_id,
    }


def _comparison_failure_retry_url(
    retry_url: str,
    failure: ComparisonJobFailure,
) -> str:
    """入力復帰URLへ安全なエラー概要だけを追加する。

    Args:
        retry_url: 入力値と``restore_only``を持つローカルURL。
        failure: managerが正規化した失敗情報。

    Returns:
        自動再開せず入力値と失敗概要を復元するURL。
    """
    split_url = urlsplit(retry_url)
    query_items = [
        (key, value)
        for key, value in parse_qsl(split_url.query, keep_blank_values=True)
        if key != "comparison_error"
    ]
    target = failure.target_page or translate("特定前")
    query_items.append(
        (
            "comparison_error",
            translate(
                "%(summary)s 対象: %(target)s。処理: %(operation)s。エラーID: %(error_id)s",
                summary=translate(failure.summary),
                target=target,
                operation=translate(failure.operation),
                error_id=failure.error_id,
            ),
        )
    )
    return urlunsplit(
        (
            split_url.scheme,
            split_url.netloc,
            split_url.path,
            urlencode(query_items),
            split_url.fragment,
        )
    )


def _application_settings(
    state: ReviewState, *, migrate: bool = False
) -> ApplicationSettings:
    """stateの固定設定を読み、migrate時だけ初回の旧コメントDB設定を確定する。"""
    repository = ApplicationSettingsRepository(state.settings_path)
    return repository.for_comparison(state.db_path) if migrate else repository.get()


def build_page_summaries(
    state: ReviewState,
    *,
    site_pages: Sequence[SitePage] | None = None,
    review_settings: ReviewSettings | None = None,
) -> tuple[PageSummary, ...]:
    """比較条件からページ一覧の要約を組み立てる。

    Args:
        state: 比較条件。
        site_pages: 比較ジョブが先に確定したページ列。Noneの場合は走査する。
        review_settings: 同じ結果・パッケージ内で固定する全体検出設定。

    Raises:
        ValueError: old_siteまたはnew_siteが未指定の場合。
        OSError: 入力フォルダーの読み取りに失敗した場合。

    Returns:
        ページ一覧表示用の要約。
    """
    if state.old_site is None or state.new_site is None:
        raise ValueError("old_site and new_site are required")

    started_at = perf_counter()
    LOGGER.info(
        "Page summary build started old_site=%s new_site=%s db=%s",
        state.old_site,
        state.new_site,
        state.db_path,
    )
    with _comparison_operation("comment_database", N_("コメントDBの準備")):
        repository = CommentRepository(state.db_path)
        review_settings = (
            review_settings
            or _application_settings(state, migrate=True).review_settings
        )
    pages = (
        tuple(site_pages)
        if site_pages is not None
        else scan_sites(
            state.old_site,
            state.new_site,
            relative_paths=state.page_paths,
        )
    )
    # 走査中に失われたHTMLも空結果や片側差分に置き換えない。
    _validate_git_revision_html(state, site_pages=pages)
    fingerprint_cache = FileFingerprintCache()
    summaries: list[PageSummary] = []
    timings: list[_PageSummaryTiming] = []
    job_context = current_job_context()
    for page in pages:
        if job_context is not None:
            job_context.raise_if_cancelled()
        summary, timing = _timed_page_summary(
            page,
            repository,
            state,
            fingerprint_cache,
            review_settings,
        )
        summaries.append(summary)
        timings.append(timing)
        if job_context is not None:
            job_context.advance()
    _log_page_summary_timings(timings, total_seconds=perf_counter() - started_at)
    summaries.extend(_failed_conversion_page_summaries(state))
    return tuple(sorted(summaries, key=lambda summary: summary.relative_path))


def _review_package_site_pages_and_summaries(
    state: ReviewState,
    *,
    review_settings: ReviewSettings | None = None,
) -> tuple[tuple[SitePage, ...], tuple[PageSummary, ...]]:
    """ZIP出力で共有するサイト走査結果とページ要約を一度に作る。

    Args:
        state: 検証済みの比較条件。

    Raises:
        ValueError: old_siteまたはnew_siteが未指定の場合。
        OSError: 入力フォルダーの読み取りに失敗した場合。

    Returns:
        一度だけ走査したサイトページ列と、それを使ったページ要約。
    """
    if state.old_site is None or state.new_site is None:
        raise ValueError("old_site and new_site are required")
    site_pages = scan_sites(
        state.old_site,
        state.new_site,
        relative_paths=state.page_paths,
    )
    return site_pages, build_page_summaries(
        state, site_pages=site_pages, review_settings=review_settings
    )


def _failed_conversion_page_summaries(
    state: ReviewState,
) -> tuple[PageSummary, ...]:
    """Gitの2リビジョン比較でHTML状態を判定できない文書を返す。

    Args:
        state: 変換レポートとGit変更を保持する比較条件。

    Returns:
        一側以上がfailedになった文書ごとの判定不能要約。
    """
    if state.comparison_mode != "git_revisions":
        return ()
    failed_sources = {
        report.source_path
        for report in state.conversion_reports
        if report.status == "failed"
    }
    return tuple(
        PageSummary(
            relative_path=change.html_path,
            status="conversion_failed",
            diff_count=0,
            comment_count=0,
            git_change=change.status,
        )
        for change in state.git_changes
        if change.source_path in failed_sources
    )


def _diff_display_mode(value: str | None) -> DiffDisplayMode:
    """クエリまたはフォーム値をchanged表示モードへ正規化する。

    Args:
        value: 利用者が選択した表示モード文字列。

    Returns:
        許可済みの表示モード。未指定または未定義の場合は左右比較。
    """
    if value in DIFF_DISPLAY_MODES:
        return value
    return DEFAULT_DIFF_DISPLAY_MODE


def _review_info_visibility(value: str | None) -> ReviewInfoVisibility:
    """元画面の変更理由・コメント表示状態を許可値へ正規化する。

    Args:
        value: URLクエリまたはフォームから受け取った表示状態。

    Returns:
        許可済みの表示状態。未指定または未定義の場合は非表示。
    """
    if value in REVIEW_INFO_VISIBILITIES:
        return value
    return DEFAULT_REVIEW_INFO_VISIBILITY


def _page_status_filter(
    status_values: Sequence[str] | None,
    *,
    filter_applied: bool = False,
) -> PageStatusFilter:
    """クエリまたはフォーム値からページ状態フィルターを作る。

    Args:
        status_values: 利用者が選択したページ状態の文字列列。
        filter_applied: 状態フィルターが明示的に送信された場合はTrue。

    Returns:
        ページ一覧表示用の状態フィルター。
    """
    if status_values is None and not filter_applied:
        return PageStatusFilter(statuses=DEFAULT_PAGE_STATUS_FILTER)
    return PageStatusFilter(
        statuses=_normalize_page_statuses(status_values or ()),
        applied=filter_applied,
    )


def _normalize_page_statuses(status_values: Sequence[str]) -> tuple[PageStatus, ...]:
    """ページ状態の文字列列を重複なしの有効な状態列へ正規化する。

    Args:
        status_values: クエリまたはフォームから受け取った状態文字列列。

    Returns:
        Gitの2リビジョン比較で利用する判定不能を含む許可済み状態列。
    """
    normalized: list[PageStatus] = []
    for option in GIT_REVISION_PAGE_STATUS_FILTER_OPTIONS:
        if option in status_values:
            normalized.append(option)
    return tuple(normalized)


def _page_status_options(comparison_mode: ComparisonMode) -> tuple[PageStatus, ...]:
    """比較方式に応じた状態フィルター選択肢を返す。

    Args:
        comparison_mode: 現在の比較方式。

    Returns:
        Gitの2リビジョン比較だけ判定不能を含む状態列。
    """
    if comparison_mode == "git_revisions":
        return GIT_REVISION_PAGE_STATUS_FILTER_OPTIONS
    return PAGE_STATUS_FILTER_OPTIONS


def _filter_page_summaries(
    pages: Sequence[PageSummary],
    status_filter: PageStatusFilter,
) -> tuple[PageSummary, ...]:
    """ページ一覧を状態フィルターで絞り込む。

    Args:
        pages: 全ページの一覧要約。
        status_filter: 表示対象のページ状態。

    Returns:
        フィルター条件に一致するページ一覧要約。
    """
    selected = set(status_filter.statuses)
    return tuple(page for page in pages if page.status in selected)


def _matching_comparison_payload(
    jobs: ComparisonJobManager, state: ReviewState
) -> _ComparisonJobPayload | None:
    """jobsからstateと同じサイト・セッション・コメントDBの完了結果を取得する。"""
    result = jobs.get_result(state.comparison_job) if state.comparison_job else None
    if result is None or not isinstance(payload := result[1], _ComparisonJobPayload):
        return None
    saved = payload.state
    if (
        saved.comparison_mode != state.comparison_mode
        or saved.comparison_session != state.comparison_session
        or (saved.old_site, saved.new_site) != (state.old_site, state.new_site)
        or saved.db_path != state.db_path
    ):
        return None
    return payload


def _file_switch_entries(
    jobs: ComparisonJobManager,
    state: ReviewState,
    status_filter: PageStatusFilter,
    detail: PageDetail,
) -> list[tuple[str, PageStatus, int]]:
    """現在の比較で開ける別ページの相対パス、状態、差分件数を返す。

    Args:
        jobs: 完了した比較結果のストア。
        state: 現在の詳細画面の比較条件。
        status_filter: 一覧で有効な状態フィルター。
        detail: 現在のページと全体の検出設定。
    """
    payload = _matching_comparison_payload(jobs, state)
    if payload is None:
        return []
    try:
        pages = payload.pages_for(detail.global_review_settings)
    except (OSError, ValueError, ComparisonOperationError):
        # 詳細を表示できる場合は、候補一覧の再分類に失敗しても詳細表示を継続する。
        return []
    return [
        (page.relative_path, page.status, page.diff_count)
        for page in _filter_page_summaries(pages, status_filter)
        if page.status != "conversion_failed"
        and page.relative_path != detail.summary.relative_path
    ]


def _review_setting_override(value: str | None) -> ReviewSettingOverride:
    """クエリ値を許可済みのページ設定へ正規化する。

    Args:
        value: クエリまたはフォームから受け取った値。

    Returns:
        `inherit`、`on`、`off`のいずれか。
    """
    if value == "on":
        return "on"
    if value == "off":
        return "off"
    return "inherit"


def _page_review_settings_override(
    heading_anchor_detection: str | None,
    link_attribute_detection: str | None,
    heading_number_detection: str | None = None,
) -> PageReviewSettingsOverride:
    """3つのクエリ値からページ単位設定を作る。

    Args:
        heading_anchor_detection: 見出しアンカーID設定値。
        link_attribute_detection: リンク先・属性設定値。
        heading_number_detection: 章・節番号設定値。

    Returns:
        許可済み値だけを持つページ単位設定。
    """
    return PageReviewSettingsOverride(
        heading_anchor_id=_review_setting_override(heading_anchor_detection),
        link_attributes=_review_setting_override(link_attribute_detection),
        heading_numbers=_review_setting_override(heading_number_detection),
    )


def _effective_review_settings(
    global_settings: ReviewSettings,
    settings_override: PageReviewSettingsOverride,
) -> ReviewSettings:
    """全体設定とページ上書きから有効設定を解決する。

    Args:
        global_settings: コメントDBへ保存された全体設定。
        settings_override: ページ単位の一時設定。

    Returns:
        差分分類へ使用する有効設定。
    """
    return ReviewSettings(
        detect_heading_anchor_id_changes=_resolve_review_setting(
            global_settings.detect_heading_anchor_id_changes,
            settings_override.heading_anchor_id,
        ),
        detect_link_attribute_changes=_resolve_review_setting(
            global_settings.detect_link_attribute_changes,
            settings_override.link_attributes,
        ),
        detect_heading_number_changes=_resolve_review_setting(
            global_settings.detect_heading_number_changes,
            settings_override.heading_numbers,
        ),
    )


def _resolve_review_setting(
    global_value: bool,
    override: ReviewSettingOverride,
) -> bool:
    """全体の真偽値へ1項目のページ上書きを適用する。

    Args:
        global_value: 全体設定値。
        override: `inherit`、`on`、`off`のいずれか。

    Returns:
        ページで有効な真偽値。
    """
    if override == "on":
        return True
    if override == "off":
        return False
    return global_value


def build_page_detail(
    state: ReviewState,
    page_path: str,
    settings_override: PageReviewSettingsOverride | None = None,
    *,
    site_page: SitePage | None = None,
    review_settings: ReviewSettings | None = None,
) -> PageDetail:
    """比較条件とページ相対パスから差分詳細を組み立てる。

    Args:
        state: 比較条件。
        page_path: old/newサイトからのページ相対パス。
        settings_override: このページだけの差分検出設定。
        site_page: 呼び出し元が既に走査した対象ページ。Noneの場合は走査する。
        review_settings: ZIP内で固定する全体検出設定。未指定時は現在値。

    Raises:
        ValueError: old_siteまたはnew_siteが未指定の場合。
        FileNotFoundError: page_pathに対応するページが存在しない場合。

    Returns:
        差分詳細表示用の情報。
    """
    if state.old_site is None or state.new_site is None:
        raise ValueError("old_site and new_site are required")

    # 片側HTMLの欠落をadded/deletedの差分として扱わない。
    _validate_git_revision_html(state)
    if site_page is None:
        pages = {
            page.relative_path: page
            for page in scan_sites(
                state.old_site,
                state.new_site,
                relative_paths=state.page_paths,
            )
        }
        _validate_git_revision_html(state, site_pages=tuple(pages.values()))
        page = pages.get(page_path)
        if page is None:
            raise FileNotFoundError(page_path)
    else:
        if site_page.relative_path != page_path:
            raise FileNotFoundError(page_path)
        page = site_page

    repository = CommentRepository(state.db_path)
    global_settings = (
        review_settings or _application_settings(state, migrate=True).review_settings
    )
    normalized_override = settings_override or PageReviewSettingsOverride()
    effective_settings = _effective_review_settings(
        global_settings,
        normalized_override,
    )
    old_blocks = _blocks_from_path(
        page.old_path,
        site_root=state.old_site,
        page_path=page.relative_path,
    )
    new_blocks = _blocks_from_path(
        page.new_path,
        site_root=state.new_site,
        page_path=page.relative_path,
    )
    blocks = _diff_for_blocks(
        page.relative_path,
        old_blocks,
        new_blocks,
        include_unchanged=True,
    )
    comment_count = _current_diff_comment_count(
        repository,
        page.relative_path,
        blocks,
    )
    summary = _page_summary_from_blocks(
        page,
        blocks,
        comment_count,
        review_settings=effective_settings,
        git_change=_git_change_for_path(state, page.relative_path),
    )
    global_summary = _page_summary_from_blocks(
        page,
        blocks,
        comment_count,
        review_settings=global_settings,
        git_change=_git_change_for_path(state, page.relative_path),
    )
    comments_by_block = {
        block.block_id: repository.list_comments(page.relative_path, block.block_id)
        for block in blocks
        if block.status != "unchanged"
    }
    source_path = _display_source_path(state, page.relative_path)
    # βの表示用区間をページ単位で集約し、元画面の注釈にも使う。
    word_diffs = (
        build_word_diffs(_japanese_replacement_regions(blocks, effective_settings))
        if state.japanese_inline_beta
        else None
    )
    return PageDetail(
        japanese_word_diffs=word_diffs,
        summary=summary,
        source_path=source_path,
        diff_blocks=blocks,
        display_items=_detail_display_items(
            blocks,
            page.relative_path,
            state,
            effective_settings,
            word_diffs,
        ),
        comments_by_block=comments_by_block,
        old_original_url=(
            _original_page_url("old", page.relative_path, state)
            if page.old_path is not None
            else None
        ),
        new_original_url=(
            _original_page_url("new", page.relative_path, state)
            if page.new_path is not None
            else None
        ),
        old_original_overlay_url=(
            _original_overlay_url(
                "old",
                page.relative_path,
                state,
                normalized_override,
            )
            if page.old_path is not None
            else None
        ),
        new_original_overlay_url=(
            _original_overlay_url(
                "new",
                page.relative_path,
                state,
                normalized_override,
            )
            if page.new_path is not None
            else None
        ),
        global_review_settings=global_settings,
        effective_review_settings=effective_settings,
        settings_override=normalized_override,
        global_diff_count=global_summary.diff_count,
        canonical_diff_count=_canonical_diff_count(blocks),
        settings_overridden=effective_settings != global_settings,
    )


def export_comparison_to_path(
    destination: Path, state: ReviewState, *, editable: bool = False
) -> None:
    """CLIの比較入力から閲覧専用ZIPを同期的に生成する。

    Args:
        destination: 完成ZIPの出力先。
        state: CLI引数で指定された比較条件。
        editable: Trueの場合はコメント編集と返却に対応する。
    """
    # Web UIと同じ形式設定を適用し、CLIが作ったセッションだけを閉じる。
    settings = _application_settings(state)
    state = replace(state, document_suffixes=settings.document_suffixes)
    if error := _comparison_job_input_error(state):
        raise ReviewPackageInputError(error)
    session_store = ComparisonSessionStore(max_sessions=1)
    try:
        if state.comparison_mode != "generated_sites":
            state = _git_comparison_state(state, session_store)
        export_review_package_to_path(
            destination,
            state,
            allow_empty=state.comparison_mode == "git_revisions",
            editable=editable,
        )
    finally:
        session_store.close()


def export_review_package_to_path(
    destination: Path,
    state: ReviewState,
    *,
    comparison_id: str | None = None,
    allow_empty: bool = False,
    editable: bool = False,
) -> None:
    """Web UIとCLIで共通する比較結果の読み込みとZIP生成を行う。

    Args:
        destination: 完成ZIPの出力先。
        state: サイトルートとコメントDBを含む比較条件。
        comparison_id: HTTPのダウンロード名と共有する任意の比較識別子。
        allow_empty: 正常な空結果もZIPへ出力する場合はTrue。
        editable: Trueの場合は出力元DBに基準情報を登録する編集可能形式。
    """
    try:
        review_settings = _application_settings(state, migrate=True).review_settings
        site_pages, pages = _review_package_site_pages_and_summaries(
            state, review_settings=review_settings
        )
    except OSError as exc:
        raise ReviewPackageInputError(
            translate("比較結果を読み取れません: %(exc)s", exc=exc)
        ) from exc
    if not pages and not allow_empty:
        raise ReviewPackageInputError(translate("出力できる比較結果がありません。"))

    comparison_id = comparison_id or f"cmp_{secrets.token_hex(16)}"
    created_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    _write_review_package_archive(
        destination,
        state=state,
        pages=pages,
        site_pages=site_pages,
        comparison_id=comparison_id,
        created_at=created_at,
        review_settings=review_settings,
        editable=editable,
    )
    LOGGER.info(
        "Review package export completed mode=%s pages=%d comparison=%s",
        state.comparison_mode,
        len(pages),
        comparison_id,
    )


def _write_review_package_archive(
    destination: Path,
    *,
    state: ReviewState,
    pages: Sequence[PageSummary],
    site_pages: Sequence[SitePage],
    comparison_id: str,
    created_at: str,
    review_settings: ReviewSettings | None = None,
    editable: bool = False,
) -> None:
    """比較状態から閲覧専用HTML、画像、manifestを持つZIPを作る。

    Args:
        destination: 完成ZIPの出力先。
        state: 既存の検証済み比較状態。
        pages: 状態フィルター適用前の全ページ要約。
        site_pages: ページ要約作成時に一度だけ走査したサイトページ列。
        comparison_id: パッケージ内で不変の比較識別子。
        created_at: UTCのISO 8601作成日時。
        review_settings: 一覧・詳細・manifestで共有する検出設定。
        editable: 編集可能形式を生成する場合はTrue。
    """
    # 同梱ページの候補一覧を共通資産に1回だけ持たせる。
    page_stems = {
        page.relative_path: _review_package_page_stem(index, page.relative_path)
        for index, page in enumerate(pages, start=1)
        if page.status != "conversion_failed"
    }
    switch_entries = [
        (
            page.relative_path,
            page.status,
            page.diff_count,
            page_stems[page.relative_path],
        )
        for page in pages
        if page.relative_path in page_stems
    ]
    static = PACKAGE_DIR / "static"
    files: dict[str, bytes] = {
        "assets/favicon.png": (PACKAGE_DIR / "static" / "favicon.png").read_bytes(),
        "assets/app.css": (PACKAGE_DIR / "static" / "app.css").read_bytes(),
        "assets/original-overlay.css": (
            PACKAGE_DIR / "static" / "original-overlay.css"
        ).read_bytes(),
        "assets/review-package.js": b"\n".join(
            (
                f"globalThis.markupDiffMessages = {json.dumps(javascript_messages(language()))};".encode(),
                (static / "i18n.js").read_bytes(),
                f"const reviewPackageSwitchEntries = {json.dumps(switch_entries)};".encode(),
                (static / "review-package.js").read_bytes(),
                (static / "diff-controls.js").read_bytes(),
                (static / "file-switch.js").read_bytes(),
            )
        ),
        "assets/review-package-original.js": (_review_package_original_javascript()),
    }
    manifest_pages: list[dict[str, object]] = []
    response_pages: list[ResponsePage] = []
    page_views: list[ReviewPackagePageView] = []
    site_pages_by_path = {page.relative_path: page for page in site_pages}

    for summary in pages:
        detail_url: str | None = None
        manifest_page: dict[str, object] = {
            "page_path": summary.relative_path,
            "status": summary.status,
            "git_change": summary.git_change,
            "diff_count": None,
            "comment_count": None,
            "detail_pages": None,
            "original_pages": None,
            "diff_block_ids": [],
            "comments": [],
        }
        view_diff_count: int | None = None
        view_comment_count: int | None = None
        if summary.status != "conversion_failed":
            site_page = site_pages_by_path.get(summary.relative_path)
            if site_page is None:
                raise FileNotFoundError(summary.relative_path)
            detail = build_page_detail(
                state,
                summary.relative_path,
                site_page=site_page,
                review_settings=review_settings,
            )
            page_stem = page_stems[summary.relative_path]
            side_by_side_path = f"pages/{page_stem}-side-by-side.html"
            unified_path = f"pages/{page_stem}-unified.html"
            original_compare_path = f"pages/{page_stem}-original-compare.html"
            original_paths = _review_package_original_views(
                detail,
                state=state,
                page_path=summary.relative_path,
                page_stem=page_stem,
                files=files,
            )
            export_detail = replace(
                _review_package_detail_with_images(
                    detail,
                    state=state,
                    page_path=summary.relative_path,
                    files=files,
                ),
                old_original_url=(
                    f"../{original_paths['old']}"
                    if original_paths["old"] is not None
                    else None
                ),
                new_original_url=(
                    f"../{original_paths['new']}"
                    if original_paths["new"] is not None
                    else None
                ),
                old_original_overlay_url=(
                    f"../{original_paths['old_overlay']}"
                    if original_paths["old_overlay"] is not None
                    else None
                ),
                new_original_overlay_url=(
                    f"../{original_paths['new_overlay']}"
                    if original_paths["new_overlay"] is not None
                    else None
                ),
            )
            detail_url = side_by_side_path
            template = TEMPLATES.env.get_template("page.html")
            for display_mode, detail_path in (
                ("side-by-side", side_by_side_path),
                ("unified", unified_path),
            ):
                html = template.render(
                    export_mode=True,
                    editable_review=editable,
                    review_page_path=detail.summary.relative_path,
                    asset_prefix="../assets",
                    index_url="../index.html",
                    state=state,
                    detail=export_detail,
                    query="",
                    status_filter=PageStatusFilter(statuses=()),
                    display_mode=display_mode,
                    review_info=DEFAULT_REVIEW_INFO_VISIBILITY,
                    file_switch_entries=len(switch_entries) > 1,
                    original_compare_url=(
                        f"{Path(original_compare_path).name}?display_mode=unified"
                        if display_mode == "unified"
                        else Path(original_compare_path).name
                    ),
                    side_by_side_url=Path(side_by_side_path).name,
                    unified_url=Path(unified_path).name,
                    settings_reset_url="",
                )
                files[detail_path] = html.encode("utf-8")

            original_compare_html = TEMPLATES.env.get_template(
                "original_compare.html"
            ).render(
                export_mode=True,
                editable_review=editable,
                review_page_path=detail.summary.relative_path,
                export_allows_frames=True,
                asset_prefix="../assets",
                index_url="../index.html",
                state=state,
                detail=export_detail,
                original_diff_targets=_original_diff_targets(detail),
                page_detail_url=Path(side_by_side_path).name,
                query="",
                status_filter=PageStatusFilter(statuses=()),
                display_mode="side-by-side",
                file_switch_entries=len(switch_entries) > 1,
                review_info=DEFAULT_REVIEW_INFO_VISIBILITY,
                original_mode="standard",
                old_original_overlay_srcdoc=_review_package_original_srcdoc(
                    files,
                    original_paths["old_overlay"],
                ),
                new_original_overlay_srcdoc=_review_package_original_srcdoc(
                    files,
                    original_paths["new_overlay"],
                ),
            )
            files[original_compare_path] = original_compare_html.encode("utf-8")

            diff_block_ids = _review_package_diff_block_ids(export_detail)
            manifest_page.update(
                {
                    "diff_count": export_detail.summary.diff_count,
                    "comment_count": export_detail.summary.comment_count,
                    "detail_pages": {
                        "side_by_side": side_by_side_path,
                        "unified": unified_path,
                    },
                    "original_pages": {
                        "compare": original_compare_path,
                        **original_paths,
                    },
                    "diff_block_ids": list(diff_block_ids),
                    "comments": _review_package_comments(
                        export_detail, editable=editable
                    ),
                }
            )
            if editable:
                response_pages.append(
                    ResponsePage(
                        summary.relative_path,
                        diff_block_ids,
                        tuple(
                            ResponseComment.from_comment(comment)
                            for diff_id in diff_block_ids
                            for comment in detail.comments_by_block.get(diff_id, ())
                        ),
                    )
                )
            view_diff_count = export_detail.summary.diff_count
            view_comment_count = export_detail.summary.comment_count

        manifest_pages.append(manifest_page)
        page_views.append(
            ReviewPackagePageView(
                relative_path=summary.relative_path,
                status=summary.status,
                diff_count=view_diff_count,
                comment_count=view_comment_count,
                git_change=summary.git_change,
                detail_url=detail_url,
            )
        )

    comparison_metadata, comparison_metadata_items = (
        _review_package_comparison_metadata(state, review_settings=review_settings)
    )
    index_html = TEMPLATES.env.get_template("review_package_index.html").render(
        export_mode=True,
        editable_review=editable,
        asset_prefix="assets",
        comparison_id=comparison_id,
        created_at=created_at,
        comparison_mode_label=translate(COMPARISON_MODE_LABELS[state.comparison_mode]),
        comparison_metadata_items=comparison_metadata_items,
        format_version=(
            EDITABLE_PACKAGE_FORMAT_VERSION
            if editable
            else REVIEW_PACKAGE_FORMAT_VERSION
        ),
        pages=tuple(page_views),
        total_diffs=sum(page.diff_count or 0 for page in page_views),
        total_comments=sum(page.comment_count or 0 for page in page_views),
        show_git_change=state.comparison_mode == "git_revisions",
        status_labels=PAGE_STATUS_LABELS,
    )
    files["index.html"] = index_html.encode("utf-8")

    baseline_sha256 = None
    repository = None
    if editable:
        baseline = ResponseBaseline(comparison_id, tuple(response_pages))
        baseline_sha256 = baseline.sha256
        files["assets/review-response-data.js"] = (
            "globalThis.reviewResponseBaseline = "
            + json.dumps(
                {
                    **json.loads(baseline.serialized()),
                    "baseline_sha256": baseline_sha256,
                },
                ensure_ascii=True,
            )
            + ";\n"
        ).encode("utf-8")
        files["assets/review-response.js"] = (
            static / "review-response.js"
        ).read_bytes()
        repository = CommentRepository(state.db_path)
        repository.register_review_export(baseline)
    try:
        write_review_package(
            destination,
            comparison_id=comparison_id,
            created_at=created_at,
            comparison_mode=state.comparison_mode,
            comparison_metadata=comparison_metadata,
            pages=manifest_pages,
            files=files,
            baseline_sha256=baseline_sha256,
        )
    except Exception:
        if repository is not None:
            repository.cancel_review_export(comparison_id)
        raise


def _review_package_original_javascript() -> bytes:
    """通常UIの元画面比較処理だけを閲覧専用JavaScriptとして取り出す。

    Returns:
        外部通信やフォーム処理を含まない元画面比較用JavaScript。

    Raises:
        ReviewPackageError: 通常UIの抽出境界を検出できない場合。
    """
    source = (PACKAGE_DIR / "static" / "app.js").read_text(encoding="utf-8")
    marker = (
        'const originalCompare = document.querySelector("[data-original-compare]");'
    )
    marker_index = source.find(marker)
    if marker_index < 0:
        raise ReviewPackageError("original comparison JavaScript marker is missing")
    original_javascript = source[marker_index:]
    if re.search(r"\b(?:fetch|localStorage|sessionStorage)\b", original_javascript):
        raise ReviewPackageError(
            "original comparison JavaScript contains an offline-unsafe API"
        )
    return original_javascript.encode("utf-8")


def _review_package_original_srcdoc(
    files: dict[str, bytes],
    overlay_path: str | None,
) -> str:
    """注釈HTMLを元画面比較のsrcdoc向け資産参照へ変換する。

    `file` URLでは別ディレクトリのiframeが親画面と同一originにならないため、
    安全化済みHTMLをsrcdocへ埋め込む。元画面ファイル基準の2階層上参照だけを、
    `pages`ディレクトリにある親画面基準の1階層上参照へ変更する。

    Args:
        files: 構築中のパッケージファイル辞書。
        overlay_path: 注釈HTMLのパッケージ内相対パス。

    Returns:
        Jinja2が属性値としてエスケープする安全化済みHTML。片側欠落時は空文字列。
    """
    if overlay_path is None:
        return ""
    return build_original_srcdoc(files[overlay_path])


def _review_package_original_views(
    detail: PageDetail,
    *,
    state: ReviewState,
    page_path: str,
    page_stem: str,
    files: dict[str, bytes],
) -> dict[str, str | None]:
    """変更前後の単独元画面と注釈付き元画面を安全に格納する。

    Args:
        detail: 通常UI向けのページ詳細。
        state: old/newサイトルートを持つ比較状態。
        page_path: サイトルート基準のHTML相対パス。
        page_stem: 利用者パスを含まないパッケージ内ページ名。
        files: ZIPへ追加する内部ファイル辞書。

    Returns:
        manifestとテンプレートで使う元画面4ファイルの相対パス。
    """
    paths: dict[str, str | None] = {
        "old": None,
        "old_overlay": None,
        "new": None,
        "new_overlay": None,
    }
    for side in ("old", "new"):
        site_root = state.old_site if side == "old" else state.new_site
        original_url = (
            detail.old_original_url if side == "old" else detail.new_original_url
        )
        if site_root is None or original_url is None:
            continue
        original_path = _resolve_original_file_path(site_root, page_path)
        source_html = original_path.read_text(encoding="utf-8", errors="replace")
        direct_path = f"original/{side}/{page_stem}.html"
        overlay_path = f"original/{side}/{page_stem}-overlay.html"
        files[direct_path] = package_original_html(
            source_html,
            site_root=site_root,
            page_path=page_path,
            files=files,
        )
        files[overlay_path] = package_original_html(
            source_html,
            site_root=site_root,
            page_path=page_path,
            files=files,
            annotations=_review_package_original_annotations(
                detail,
                side,
            ),
        )
        paths[side] = direct_path
        paths[f"{side}_overlay"] = overlay_path
    return paths


def _review_package_original_annotations(
    detail: PageDetail,
    side: Literal["old", "new"],
) -> tuple[SourceNodeDiffAnnotation | SourceNodeGapAnnotation, ...]:
    """元画面注釈の構造メタデータからローカル絶対パスを除去する。

    Args:
        detail: ローカルWeb UI向けに構築済みのページ詳細。
        side: 注釈を生成する変更前または変更後の側。

    Returns:
        利用者本文を維持し、参照メタデータだけを正規化した注釈列。
    """
    return tuple(
        replace(
            annotation,
            reasons=tuple(
                _review_package_original_reason(reason) for reason in annotation.reasons
            ),
        )
        for annotation in _original_diff_annotations(detail, side)
    )


def _review_package_original_reason(
    reason: SourceNodeDiffReason,
) -> SourceNodeDiffReason:
    """一つの元画面変更理由から参照メタデータのローカルパスを除く。

    Args:
        reason: 通常表示または技術詳細へ渡す変更理由。

    Returns:
        本文理由は維持し、参照情報だけを正規化した変更理由。
    """
    # URL属性の判定は訳文から独立させ、ZIPでは参照値を常に正規化する。
    if not reason.reference_metadata:
        return reason
    return replace(
        reason,
        old_value=_review_package_original_metadata_text(reason.old_value),
        new_value=_review_package_original_metadata_text(reason.new_value),
    )


def _review_package_original_metadata_text(value: str | None) -> str | None:
    """元画面注釈用の構造メタデータから埋め込みパスも除去する。

    Args:
        value: 注釈理由の更新前または更新後値。

    Returns:
        URL属性を正規化し、診断内にもパスを残さない文字列。
    """
    return _review_package_reason_text(_review_package_metadata_text(value))


def _review_package_page_stem(page_index: int, page_path: str) -> str:
    """利用者ディレクトリ名を含まない固定ページHTML名を作る。

    Args:
        page_index: 全ページ一覧内の1始まり位置。
        page_path: 比較対象のページ相対パス。

    Returns:
        一覧位置とページ相対パスの短縮ハッシュからなるファイル名部分。
    """
    digest = hashlib.sha256(page_path.encode("utf-8")).hexdigest()[:12]
    return f"page-{page_index:04d}-{digest}"


def _review_package_comparison_metadata(
    state: ReviewState,
    *,
    review_settings: ReviewSettings | None = None,
) -> tuple[dict[str, object], tuple[tuple[str, str], ...]]:
    """ローカルパスを除いたmanifest用比較情報と表示項目を作る。

    Args:
        state: 検証済み比較状態。

    Returns:
        manifest用辞書と閲覧用の日本語ラベル・値の組。
    """
    review_settings = (
        review_settings or _application_settings(state, migrate=True).review_settings
    )
    metadata: dict[str, object] = {
        "label": COMPARISON_MODE_LABELS[state.comparison_mode],
        "review_settings": {
            "detect_heading_anchor_id_changes": (
                review_settings.detect_heading_anchor_id_changes
            ),
            "detect_link_attribute_changes": (
                review_settings.detect_link_attribute_changes
            ),
            "detect_heading_number_changes": review_settings.detect_heading_number_changes,
        },
    }
    display_items: list[tuple[str, str]] = []
    if state.comparison_mode == "git_revisions":
        revision_sides = (
            ("before", translate("比較元"), state.before_ref, state.before_commit),
            ("after", translate("比較先"), state.after_ref, state.after_commit),
        )
        for side, label, ref, commit in revision_sides:
            if ref:
                metadata[f"{side}_ref"] = ref
                display_items.append((label, ref))
            if commit:
                metadata[f"{side}_commit"] = commit
                # 同じIDはmanifestの両項目に残し、一覧では1回だけ表示する。
                if commit != ref:
                    display_items.append((f"{label}commit", commit))
    return metadata, tuple(display_items)


def _review_package_diff_block_ids(detail: PageDetail) -> tuple[str, ...]:
    """ページの正規差分IDを文書順で重複なく返す。

    Args:
        detail: エクスポート対象のページ詳細。

    Returns:
        unchangedを除いた正規差分ID列。
    """
    return tuple(
        dict.fromkeys(
            block.block_id
            for block in detail.diff_blocks
            if block.status != "unchanged"
        )
    )


def _review_package_comments(
    detail: PageDetail, *, editable: bool = False
) -> list[dict[str, object]]:
    """ページ内コメントを差分ID付きの保存形式へ変換する。

    Args:
        detail: エクスポート対象のページ詳細。
        editable: 編集可能形式では既存コメントのIDも含める。

    Returns:
        作成順を維持したコメントレコード列。
    """
    records: list[dict[str, object]] = []
    for diff_block_id in _review_package_diff_block_ids(detail):
        for comment in detail.comments_by_block.get(diff_block_id, ()):
            records.append(
                {
                    **({"comment_id": str(comment.id)} if editable else {}),
                    "diff_block_id": diff_block_id,
                    "body": comment.body,
                    "author": comment.author,
                    "status": comment.status,
                    "created_at": comment.created_at,
                    "updated_at": comment.updated_at,
                }
            )
    return records


def _review_package_detail_with_images(
    detail: PageDetail,
    *,
    state: ReviewState,
    page_path: str,
    files: dict[str, bytes],
) -> PageDetail:
    """ページ詳細内の安全な画像をコピーし、URLを相対参照へ置換する。

    Args:
        detail: ローカルWeb UI向けに構築済みのページ詳細。
        state: old/newサイトルートを内部だけに持つ比較状態。
        page_path: 対象ページのサイトルート相対パス。
        files: パッケージへ追加する内部ファイル辞書。

    Returns:
        元画面URLを除き、画像URLをパッケージ内へ置換したページ詳細。
    """
    return replace(
        detail,
        display_items=tuple(
            _review_package_display_item_with_images(
                item,
                state=state,
                page_path=page_path,
                files=files,
            )
            for item in detail.display_items
        ),
        old_original_url=None,
        new_original_url=None,
        old_original_overlay_url=None,
        new_original_overlay_url=None,
    )


def _review_package_display_item_with_images(
    item: DetailDisplayItem,
    *,
    state: ReviewState,
    page_path: str,
    files: dict[str, bytes],
) -> DetailDisplayItem:
    """一つの表示単位に含まれる画像URLをパッケージ用へ置換する。

    Args:
        item: 本文、差分、または表の表示単位。
        state: 比較状態。
        page_path: 対象ページ相対パス。
        files: パッケージ内部ファイル辞書。

    Returns:
        画像プレビューを置換した表示単位。
    """
    blocks = _review_package_content_blocks_with_images(
        item.blocks,
        state=state,
        page_path=page_path,
        files=files,
    )
    diff = item.diff
    if diff is not None:
        diff = replace(
            diff,
            old_blocks=_review_package_content_blocks_with_images(
                diff.old_blocks,
                state=state,
                page_path=page_path,
                files=files,
            ),
            new_blocks=_review_package_content_blocks_with_images(
                diff.new_blocks,
                state=state,
                page_path=page_path,
                files=files,
            ),
            reference_changes=_review_package_reference_changes(diff.reference_changes),
            technical_reference_changes=_review_package_reference_changes(
                diff.technical_reference_changes
            ),
            asset_changes=tuple(
                _review_package_asset_change(
                    change,
                    state=state,
                    page_path=page_path,
                    files=files,
                )
                for change in diff.asset_changes
            ),
        )
    table = item.table
    if table is not None:
        table = replace(
            table,
            reference_changes=_review_package_reference_changes(
                table.reference_changes
            ),
            technical_reference_changes=_review_package_reference_changes(
                table.technical_reference_changes
            ),
            old_image_dependencies=_review_package_image_dependencies(
                table.old_image_dependencies
            ),
            new_image_dependencies=_review_package_image_dependencies(
                table.new_image_dependencies
            ),
        )
    return replace(item, blocks=blocks, diff=diff, table=table)


def _review_package_reference_changes(
    changes: Sequence[DetailReferenceChange],
) -> tuple[DetailReferenceChange, ...]:
    """リンク差分の参照メタデータからローカル絶対パスを除去する。

    Args:
        changes: 通常表示または技術詳細用のリンク差分列。

    Returns:
        表示文字列を維持して参照値だけを正規化したリンク差分列。
    """
    return tuple(
        replace(
            change,
            attributes=tuple(
                replace(
                    attribute,
                    old_value=(
                        _review_package_reference_value(attribute.old_value)
                        if attribute.name in REVIEW_PACKAGE_URL_ATTRIBUTE_NAMES
                        else attribute.old_value
                    ),
                    new_value=(
                        _review_package_reference_value(attribute.new_value)
                        if attribute.name in REVIEW_PACKAGE_URL_ATTRIBUTE_NAMES
                        else attribute.new_value
                    ),
                )
                for attribute in change.attributes
            ),
            old_summary=_review_package_metadata_text(change.old_summary),
            new_summary=_review_package_metadata_text(change.new_summary),
        )
        for change in changes
    )


def _review_package_asset_change(
    change: DetailAssetChange,
    *,
    state: ReviewState,
    page_path: str,
    files: dict[str, bytes],
) -> DetailAssetChange:
    """画像変更情報のローカルパスを除き、主画像を同梱する。

    Args:
        change: ローカルWeb UI向け画像変更情報。
        state: 比較状態。
        page_path: 対象ページ相対パス。
        files: パッケージ内部ファイル辞書。

    Returns:
        参照メタデータを正規化した画像変更情報。
    """
    return replace(
        change,
        source=_review_package_reference_value(change.source) or "",
        attributes=tuple(
            replace(
                attribute,
                old_value=(
                    _review_package_reference_value(attribute.old_value)
                    if attribute.name == "src"
                    else attribute.old_value
                ),
                new_value=(
                    _review_package_reference_value(attribute.new_value)
                    if attribute.name == "src"
                    else attribute.new_value
                ),
            )
            for attribute in change.attributes
        ),
        old_block=(
            _review_package_content_block_with_image(
                change.old_block,
                state=state,
                page_path=page_path,
                files=files,
            )
            if change.old_block is not None
            else None
        ),
        new_block=(
            _review_package_content_block_with_image(
                change.new_block,
                state=state,
                page_path=page_path,
                files=files,
            )
            if change.new_block is not None
            else None
        ),
    )


def _review_package_content_blocks_with_images(
    blocks: Sequence[DetailContentBlock],
    *,
    state: ReviewState,
    page_path: str,
    files: dict[str, bytes],
) -> tuple[DetailContentBlock, ...]:
    """本文ブロック列の画像プレビューをパッケージ用へ置換する。

    Args:
        blocks: 表示用本文ブロック列。
        state: 比較状態。
        page_path: 対象ページ相対パス。
        files: パッケージ内部ファイル辞書。

    Returns:
        画像プレビューを置換した本文ブロック列。
    """
    return tuple(
        _review_package_content_block_with_image(
            block,
            state=state,
            page_path=page_path,
            files=files,
        )
        for block in blocks
    )


def _review_package_content_block_with_image(
    block: DetailContentBlock,
    *,
    state: ReviewState,
    page_path: str,
    files: dict[str, bytes],
) -> DetailContentBlock:
    """一つの本文ブロックの主画像プレビューをパッケージ用へ置換する。

    Args:
        block: 表示用本文ブロック。
        state: 比較状態。
        page_path: 対象ページ相対パス。
        files: パッケージ内部ファイル辞書。

    Returns:
        相対画像URLを持つ本文ブロック。
    """
    preview = block.asset_preview
    export_preview = preview
    if preview is not None:
        export_preview = replace(
            preview,
            source=_review_package_reference_value(preview.source) or "",
            reason=_review_package_reason_text(preview.reason),
        )
    if preview is not None and preview.url is not None:
        if preview.side is None:
            raise ReviewPackageError("image preview side is missing")
        site_root = state.old_site if preview.side == "old" else state.new_site
        relative_path = _resolve_image_preview_path(
            site_root=site_root,
            page_path=page_path,
            source=preview.source,
        )
        if site_root is None:
            raise ReviewPackageError("image preview site root is missing")
        image_path = (site_root.resolve() / relative_path).resolve()
        content = image_path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        if preview.binary_sha256 is not None and preview.binary_sha256 != digest:
            raise ReviewPackageError(
                "image changed while the review package was created"
            )
        suffix = image_path.suffix.lower()
        asset_path = f"assets/images/{digest}{suffix}"
        existing_content = files.setdefault(asset_path, content)
        if existing_content != content:
            raise ReviewPackageError(f"conflicting review package image: {asset_path}")
        if export_preview is None:
            raise ReviewPackageError("image preview metadata is missing")
        export_preview = replace(
            export_preview,
            url=f"../{asset_path}",
        )
    return replace(
        block,
        text=(
            _review_package_metadata_text(block.text) or ""
            if block.kind == "asset"
            else block.text
        ),
        asset_preview=export_preview,
        image_dependencies=_review_package_image_dependencies(block.image_dependencies),
    )


def _review_package_image_dependencies(
    dependencies: Sequence[DetailImageDependency],
) -> tuple[DetailImageDependency, ...]:
    """画像依存情報からローカル絶対パスを除去する。

    Args:
        dependencies: 差分詳細へ表示する画像依存列。

    Returns:
        相対参照を維持し、ローカル絶対パスを正規化した依存列。
    """
    return tuple(
        replace(
            dependency,
            source=_review_package_reference_value(dependency.source) or "",
            reason=_review_package_reason_text(dependency.reason),
        )
        for dependency in dependencies
    )


def _review_package_reference_value(value: str | None) -> str | None:
    """参照値がローカル絶対パスなら固定の非表示表現へ変換する。

    Args:
        value: HTML属性または画像依存に由来する参照値。

    Returns:
        相対参照などは元の値、ローカル絶対パスは固定文字列、NoneはNone。
    """
    if value is None:
        return None
    candidate = value.strip().replace("\\\\", "\\")
    if (
        candidate.lower().startswith("file:")
        or PurePosixPath(candidate).is_absolute()
        or PureWindowsPath(candidate).is_absolute()
        or candidate.startswith("\\")
    ):
        return REVIEW_PACKAGE_REDACTED_LOCAL_PATH
    return value


def _review_package_metadata_text(value: str | None) -> str | None:
    """構造メタデータ文字列内の参照値からローカルパスを除去する。

    Args:
        value: 属性サマリーまたは画像依存サマリー。

    Returns:
        URL属性とsourceフィールドだけを正規化した文字列。NoneはNone。
    """
    direct_value = _review_package_reference_value(value)
    if direct_value is None or direct_value == REVIEW_PACKAGE_REDACTED_LOCAL_PATH:
        return direct_value

    def replace_quoted_url(match: re.Match[str]) -> str:
        """引用符付きURL属性値だけを正規化する。"""
        if match.group("name").lower() not in REVIEW_PACKAGE_URL_ATTRIBUTE_NAMES:
            return match.group(0)
        normalized = _review_package_reference_value(match.group("value"))
        return f'{match.group("prefix")}{normalized or ""}"'

    def replace_source_field(match: re.Match[str]) -> str:
        """画像依存サマリーのsource値だけを正規化する。"""
        normalized = _review_package_reference_value(match.group("value"))
        return f'{match.group("prefix")}{normalized or ""}'

    normalized_value = REVIEW_PACKAGE_QUOTED_URL_VALUE_PATTERN.sub(
        replace_quoted_url,
        direct_value,
    )
    return REVIEW_PACKAGE_SOURCE_FIELD_PATTERN.sub(
        replace_source_field,
        normalized_value,
    )


def _review_package_reason_text(value: str | None) -> str | None:
    """診断理由にローカル絶対パスが含まれる場合は理由全体を固定化する。

    Args:
        value: 画像参照の利用不能理由。

    Returns:
        ローカルパスを含まない理由。NoneはNone。
    """
    if value is None:
        return None
    if REVIEW_PACKAGE_EMBEDDED_LOCAL_PATH_PATTERN.search(value):
        return translate("ローカルパスを含む診断は非表示である")
    return value


def _state_from_values(
    *,
    old_site: str | None,
    new_site: str | None,
    db_path: str | None,
    user: str | None,
    initial_old_site: Path | None,
    initial_new_site: Path | None,
    initial_db_path: Path,
    initial_user: str,
    comparison_mode: ComparisonMode = DEFAULT_COMPARISON_MODE,
    adoc_file: str | None = None,
    initial_adoc_file: Path | None = None,
    git_repository: str | None = None,
    initial_git_repository: Path | None = None,
    before_ref: str | None = None,
    initial_before_ref: str | None = None,
    after_ref: str | None = None,
    initial_after_ref: str | None = None,
    comparison_session: str | None = None,
    initial_settings_path: Path | None = None,
) -> ReviewState:
    """クエリ入力とCLI初期値から比較条件を作る。

    Args:
        old_site: クエリ指定の比較元フォルダー。
        new_site: クエリ指定の比較先フォルダー。
        db_path: クエリ指定のコメントDBパス。
        user: クエリ指定のレビュー担当者名。
        initial_old_site: CLI指定の比較元フォルダー。
        initial_new_site: CLI指定の比較先フォルダー。
        initial_db_path: CLI指定のコメントDBパス。
        initial_user: CLI指定のレビュー担当者名。
        comparison_mode: 選択された比較入力モード。
        adoc_file: クエリ指定のGit管理文書ファイル。
        initial_adoc_file: CLI指定のGit管理文書ファイル。
        git_repository: クエリ指定のGitリポジトリ。
        initial_git_repository: CLI指定のGitリポジトリ。
        before_ref: クエリ指定の比較元リビジョン。
        initial_before_ref: CLI指定の比較元リビジョン。
        after_ref: クエリ指定の比較先リビジョン。
        initial_after_ref: CLI指定の比較先リビジョン。
        comparison_session: 作成済みGit比較セッションID。
        initial_settings_path: 比較で共有する全体設定DBパス。

    Returns:
        画面表示に使う比較条件。
    """
    return ReviewState(
        old_site=(
            _optional_path(old_site) if old_site is not None else initial_old_site
        ),
        new_site=(
            _optional_path(new_site) if new_site is not None else initial_new_site
        ),
        db_path=Path(db_path) if db_path else initial_db_path,
        settings_path=initial_settings_path,
        document_suffixes=ApplicationSettingsRepository(initial_settings_path)
        .get()
        .document_suffixes,
        user=user or initial_user or DEFAULT_USER,
        comparison_mode=comparison_mode,
        adoc_file=(
            _optional_path(adoc_file) if adoc_file is not None else initial_adoc_file
        ),
        git_repository=(
            _optional_path(git_repository)
            if git_repository is not None
            else initial_git_repository
        ),
        before_ref=(before_ref if before_ref is not None else initial_before_ref),
        after_ref=(after_ref if after_ref is not None else initial_after_ref),
        comparison_session=comparison_session,
    )


def _validate_git_revision_html(
    state: ReviewState,
    *,
    site_pages: Sequence[SitePage] | None = None,
) -> None:
    """Git変更種別に応じて成功文書の必要な側のHTMLを検証する。

    Args:
        state: 成功文書のHTML相対パス、Git変更、スナップショットを持つ条件。
        site_pages: 走査済みページ列。指定時は走査結果の必要な側も確認する。

    Raises:
        OSError: 必要なHTMLが通常ファイルでないか、存在を確認できない場合。
    """
    if state.comparison_mode != "git_revisions" or not state.page_paths:
        return
    assert state.old_site is not None
    assert state.new_site is not None
    changes = {change.html_path: change.status for change in state.git_changes}
    scanned = (
        {page.relative_path: page for page in site_pages}
        if site_pages is not None
        else None
    )
    roots: tuple[tuple[ComparisonSide, str, Path], ...] = (
        ("old", translate("比較元"), state.old_site),
        ("new", translate("比較先"), state.new_site),
    )
    for relative_path in state.page_paths:
        job_context = current_job_context()
        if job_context is not None:
            job_context.raise_if_cancelled()
        change = changes.get(relative_path, "modified")
        for side, label, root in roots:
            if (change == "added" and side == "old") or (
                change == "deleted" and side == "new"
            ):
                continue
            with _comparison_operation(
                "file_io",
                N_("比較用HTMLの確認"),
                target_page=relative_path,
                comparison_side=side,
            ):
                # 一時絶対パスを画面へ出さず、欠落・確認失敗を送出する。
                message = translate(
                    "比較用HTMLを読み取れない: %(label)s %(relative_path)s。再度比較する。",
                    label=label,
                    relative_path=relative_path,
                )
                try:
                    exists = (root / relative_path).is_file()
                except OSError as exc:
                    raise OSError(message) from exc
                if scanned is not None:
                    page = scanned.get(relative_path)
                    exists = (
                        exists
                        and page is not None
                        and (
                            page.old_path is not None
                            if side == "old"
                            else page.new_path is not None
                        )
                    )
                if not exists:
                    raise OSError(message)


def _git_comparison_state(
    state: ReviewState,
    session_store: ComparisonSessionStore,
) -> ReviewState:
    """入力またはセッションIDからGit比較用の画面状態を構築する。

    Args:
        state: フォームまたはURLから作成した比較条件。
        session_store: Git比較生成物を所有するストア。

    Raises:
        ValueError: 入力不足またはセッション期限切れの場合。
        OSError: 成功文書に必要な生成HTMLが失われた場合。

    Returns:
        一時サイトルートと対象ページを内部だけに保持する比較条件。
    """
    session: ComparisonSession | None
    if state.comparison_session:
        session = session_store.get(state.comparison_session)
        if session is None:
            raise ValueError(
                translate("比較セッションの有効期限が切れた。文書を再度比較する。")
            )
        if session.mode != state.comparison_mode:
            raise ValueError(
                translate("比較方法と比較セッションが一致しない。再度比較する。")
            )
    elif state.comparison_mode == "git_asciidoc":
        if state.adoc_file is None:
            raise ValueError(translate("文書ファイルを指定してください。"))
        error = _comparison_job_input_error(state)
        if error:
            raise ValueError(error)
        session = prepare_git_comparison(state.adoc_file, session_store)
    else:
        if state.git_repository is None or not state.before_ref or not state.after_ref:
            raise ValueError(
                translate("Gitリポジトリ、比較元、比較先を指定してください。")
            )
        # 形式制限がある場合だけ、型付けした追加オプションを渡す。
        format_options: _RevisionFormatOptions = {}
        if state.document_suffixes != DOCUMENT_SUFFIXES:
            format_options["enabled_suffixes"] = state.document_suffixes
        session = prepare_git_revision_comparison(
            state.git_repository,
            state.before_ref,
            state.after_ref,
            session_store,
            **format_options,
        )
    resolved_state = replace(
        state,
        old_site=session.snapshot.head_root,
        new_site=session.snapshot.current_root,
        adoc_file=session.source_file,
        git_repository=session.repository_root,
        before_ref=session.before_ref,
        after_ref=session.after_ref,
        before_commit=session.before_commit,
        after_commit=session.after_commit,
        comparison_session=session.session_id,
        page_paths=session.relative_html_paths,
        git_changes=session.git_changes,
        conversion_reports=session.conversion_reports,
    )
    try:
        _validate_git_revision_html(resolved_state)
    except Exception:
        # 新規作成後の検証失敗でも一時セッションを残さない。
        if not state.comparison_session:
            session_store.discard(session.session_id)
        raise
    return resolved_state


def _request_review_state(
    *,
    old_site: str | None,
    new_site: str | None,
    db_path: str,
    user: str,
    comparison_mode: str | None,
    adoc_file: str | None,
    comparison_session: str | None,
    session_store: ComparisonSessionStore,
    git_capability: GitCapability,
    settings_path: Path | None = None,
) -> ReviewState:
    """詳細・コメント要求の入力から有効な比較状態を復元する。

    Args:
        old_site: 生成済みサイト比較の変更前ルート。
        new_site: 生成済みサイト比較の変更後ルート。
        db_path: コメントDBパス。
        user: レビュー担当者名。
        comparison_mode: 比較入力モード。
        adoc_file: Git管理AsciiDocの表示用入力値。
        comparison_session: Git比較セッションID。
        session_store: Git比較生成物を所有するストア。
        git_capability: 起動時に固定したシステムGitの利用可否。
        settings_path: アプリで共有する全体設定の保存先。

    Raises:
        HTTPException: 比較条件が不足または期限切れの場合。

    Returns:
        詳細表示に利用できる比較条件。
    """
    mode = _comparison_mode(comparison_mode, adoc_file=adoc_file)
    if mode in {"git_asciidoc", "git_revisions"} and not git_capability.available:
        raise HTTPException(
            status_code=404,
            detail=git_capability.error_message
            or translate("Gitを使用する比較を利用できません。"),
        )
    state = ReviewState(
        old_site=_optional_path(old_site),
        new_site=_optional_path(new_site),
        db_path=Path(db_path),
        settings_path=settings_path,
        document_suffixes=ApplicationSettingsRepository(settings_path)
        .get()
        .document_suffixes,
        user=user or DEFAULT_USER,
        comparison_mode=mode,
        adoc_file=_optional_path(adoc_file),
        comparison_session=comparison_session,
    )
    try:
        if mode in {"git_asciidoc", "git_revisions"}:
            return _git_comparison_state(state, session_store)
        if state.old_site is None or state.new_site is None:
            raise ValueError(translate("old-siteとnew-siteを指定してください。"))
        return state
    except (GitAsciidocError, AsciidoctorRuntimeError, OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _comparison_mode(
    value: str | None,
    *,
    adoc_file: str | None = None,
    initial_adoc_file: Path | None = None,
    git_repository: str | None = None,
    initial_git_repository: Path | None = None,
) -> ComparisonMode:
    """入力値とCLI初期値から許可済み比較モードを返す。

    Args:
        value: クエリまたはフォームの比較モード。
        adoc_file: クエリまたはフォームのAsciiDoc入力値。
        initial_adoc_file: CLI指定のAsciiDoc入力値。
        git_repository: クエリまたはフォームのGitリポジトリ入力値。
        initial_git_repository: CLI指定のGitリポジトリ入力値。

    Returns:
        許可済みの比較モード。
    """
    if value in COMPARISON_MODES:
        return value
    if adoc_file or initial_adoc_file is not None:
        return "git_asciidoc"
    if git_repository or initial_git_repository is not None:
        return "git_revisions"
    return DEFAULT_COMPARISON_MODE


def _comparison_requested(
    *,
    old_site: str | None,
    new_site: str | None,
    initial_old_site: Path | None,
    initial_new_site: Path | None,
    comparison_mode: ComparisonMode = DEFAULT_COMPARISON_MODE,
    adoc_file: str | None = None,
    initial_adoc_file: Path | None = None,
    git_repository: str | None = None,
    initial_git_repository: Path | None = None,
    before_ref: str | None = None,
    initial_before_ref: str | None = None,
    after_ref: str | None = None,
    initial_after_ref: str | None = None,
    comparison_session: str | None = None,
) -> bool:
    """ページ一覧の比較を実行するべきリクエストかどうかを判定する。

    Args:
        old_site: クエリ指定の比較元フォルダー。
        new_site: クエリ指定の比較先フォルダー。
        initial_old_site: CLI指定の比較元フォルダー。
        initial_new_site: CLI指定の比較先フォルダー。
        comparison_mode: 選択された比較入力モード。
        adoc_file: クエリ指定の文書ファイル。
        initial_adoc_file: CLI指定の文書ファイル。
        git_repository: クエリ指定のGitリポジトリ。
        initial_git_repository: CLI指定のGitリポジトリ。
        before_ref: クエリ指定の比較元リビジョン。
        initial_before_ref: CLI指定の比較元リビジョン。
        after_ref: クエリ指定の比較先リビジョン。
        initial_after_ref: CLI指定の比較先リビジョン。
        comparison_session: 作成済みGit比較セッションID。

    Returns:
        比較フォーム送信またはCLI初期値により比較対象がある場合はTrue。
    """
    if comparison_mode == "git_asciidoc":
        return (
            adoc_file is not None
            or initial_adoc_file is not None
            or comparison_session is not None
        )
    if comparison_mode == "git_revisions":
        return any(
            value is not None
            for value in (
                git_repository,
                initial_git_repository,
                before_ref,
                initial_before_ref,
                after_ref,
                initial_after_ref,
                comparison_session,
            )
        )
    return (
        old_site is not None
        or new_site is not None
        or (initial_old_site is not None and initial_new_site is not None)
    )


def _optional_path(value: str | None) -> Path | None:
    """空文字をNoneとしてPathへ変換する。

    Args:
        value: 入力されたパス文字列。

    Returns:
        PathまたはNone。
    """
    if value is None or not value.strip():
        return None
    return Path(value)


def _current_diff_comment_count(
    repository: CommentRepository,
    page_path: str,
    blocks: Sequence[DiffBlock],
) -> int:
    """現在の正規差分IDに紐づくページコメント数を返す。

    Args:
        repository: コメントを取得するRepository。
        page_path: old/newサイトからのページ相対パス。
        blocks: 差分検出設定を適用する前の正規差分ブロック列。

    Returns:
        unchanged以外の正規差分IDに紐づく保存済みコメント数。
    """
    current_diff_ids = {
        block.block_id for block in blocks if block.status != "unchanged"
    }
    return sum(
        comment.diff_block_id in current_diff_ids
        for comment in repository.list_comments(page_path)
    )


def _page_summary(
    page: SitePage,
    repository: CommentRepository,
    state: ReviewState,
    review_settings: ReviewSettings | None = None,
) -> PageSummary:
    """ページ突き合わせ結果から一覧要約を作る。

    Args:
        page: HTMLページの突き合わせ結果。
        repository: コメントDBリポジトリ。
        state: 比較条件。
        review_settings: 適用する差分検出設定。

    Returns:
        ページ一覧表示用の要約。
    """
    blocks = _diff_for_page(page, state=state)
    comment_count = _current_diff_comment_count(
        repository,
        page.relative_path,
        blocks,
    )
    return _page_summary_from_blocks(
        page,
        blocks,
        comment_count,
        review_settings=review_settings
        or _application_settings(state, migrate=True).review_settings,
        git_change=_git_change_for_path(state, page.relative_path),
    )


def _timed_page_summary(
    page: SitePage,
    repository: CommentRepository,
    state: ReviewState,
    fingerprint_cache: FileFingerprintCache,
    review_settings: ReviewSettings,
) -> tuple[PageSummary, _PageSummaryTiming]:
    """ページ一覧要約を作り、主要フェーズの処理時間を返す。

    Args:
        page: HTMLページの突き合わせ結果。
        repository: コメントDBリポジトリ。
        state: 比較条件。
        fingerprint_cache: 比較実行内で共有するファイルハッシュキャッシュ。
        review_settings: レビュー全体の差分検出設定。

    Returns:
        ページ一覧表示用の要約と処理時間。
    """
    started_at = perf_counter()
    assert state.old_site is not None
    assert state.new_site is not None
    with _comparison_operation(
        "image_inspection",
        N_("HTML・参照画像の事前確認"),
        target_page=page.relative_path,
    ):
        fingerprint = compare_page_fingerprints(
            page,
            old_site=state.old_site,
            new_site=state.new_site,
            cache=fingerprint_cache,
        )

    old_blocks_seconds = 0.0
    new_blocks_seconds = 0.0
    diff_seconds = 0.0
    blocks: tuple[DiffBlock, ...] = ()
    if fingerprint.outcome != "match":
        old_blocks_started_at = perf_counter()
        old_blocks = _blocks_from_path(
            page.old_path,
            site_root=state.old_site,
            page_path=page.relative_path,
            fingerprint_cache=fingerprint_cache,
            comparison_side="old",
        )
        old_blocks_seconds = perf_counter() - old_blocks_started_at
        new_blocks_started_at = perf_counter()
        new_blocks = _blocks_from_path(
            page.new_path,
            site_root=state.new_site,
            page_path=page.relative_path,
            fingerprint_cache=fingerprint_cache,
            comparison_side="new",
        )
        new_blocks_seconds = perf_counter() - new_blocks_started_at
        diff_started_at = perf_counter()
        with _comparison_operation(
            "diff_calculation",
            N_("本文ブロックの差分計算"),
            target_page=page.relative_path,
        ):
            blocks = _diff_for_blocks(page.relative_path, old_blocks, new_blocks)
        diff_seconds = perf_counter() - diff_started_at

    comments_started_at = perf_counter()
    with _comparison_operation(
        "comment_database",
        N_("ページコメントの取得"),
        target_page=page.relative_path,
    ):
        comment_count = _current_diff_comment_count(
            repository,
            page.relative_path,
            blocks,
        )
    comments_seconds = perf_counter() - comments_started_at
    summary = _page_summary_from_blocks(
        page,
        blocks,
        comment_count,
        review_settings=review_settings,
        git_change=_git_change_for_path(state, page.relative_path),
    )
    timing = _PageSummaryTiming(
        relative_path=summary.relative_path,
        status=summary.status,
        diff_count=summary.diff_count,
        comment_count=summary.comment_count,
        total_seconds=perf_counter() - started_at,
        old_blocks_seconds=old_blocks_seconds,
        new_blocks_seconds=new_blocks_seconds,
        diff_seconds=diff_seconds,
        comments_seconds=comments_seconds,
        html_hash_seconds=fingerprint.html_seconds,
        image_hash_seconds=fingerprint.image_seconds,
        hash_checked=fingerprint.outcome != "not_applicable",
        fast_skipped=fingerprint.outcome == "match",
        hash_fallback=fingerprint.outcome == "fallback",
    )
    return summary, timing


def _page_summary_from_blocks(
    page: SitePage,
    blocks: Sequence[DiffBlock],
    comment_count: int,
    *,
    review_settings: ReviewSettings = ReviewSettings(),
    git_change: GitChangeStatus | None = None,
) -> PageSummary:
    """差分ブロック列からページ一覧要約を作る。

    Args:
        page: HTMLページの突き合わせ結果。
        blocks: ページ内の変更差分ブロック列。
        comment_count: 現在の正規差分IDに紐づくコメント数。
        review_settings: レビュー対象の差分種別。
        git_change: Gitの2リビジョン比較における直接変更種別。

    Returns:
        ページ一覧表示用の要約。
    """
    review_diff_count = _review_diff_count(blocks, review_settings)
    if page.presence == "added":
        status: PageStatus = "added"
    elif page.presence == "deleted":
        status = "deleted"
    elif review_diff_count:
        status = "modified"
    else:
        status = "unchanged"
    return PageSummary(
        relative_path=page.relative_path,
        status=status,
        diff_count=review_diff_count,
        comment_count=comment_count,
        git_change=git_change,
    )


def _git_change_for_path(
    state: ReviewState,
    relative_path: str,
) -> GitChangeStatus | None:
    """ページに対応するGit変更種別を返す。

    Args:
        state: 比較条件。
        relative_path: HTML相対パス。

    Returns:
        Git変更種別。Gitの2リビジョン比較以外または対象外ではNone。
    """
    return next(
        (
            change.status
            for change in state.git_changes
            if change.html_path == relative_path
        ),
        None,
    )


def _display_source_path(state: ReviewState, page_path: str) -> str:
    """比較方式に応じた差分位置の相対ファイルパスを返す。

    Args:
        state: 比較条件とGit変換情報。
        page_path: 生成済みHTMLのサイト相対パス。

    Returns:
        生成済みサイトではHTMLパス、Git比較では対応するAsciiDocパス。
        相対パスとして安全に確認できない値はHTMLパスへ戻す。
    """
    if state.comparison_mode == "git_revisions":
        for change in state.git_changes:
            if change.html_path == page_path:
                return _safe_display_relative_path(change.source_path, page_path)

    if state.comparison_mode == "git_asciidoc":
        report_paths = tuple(
            dict.fromkeys(
                report.source_path
                for report in state.conversion_reports
                if report.source_path
            )
        )
        if len(report_paths) == 1:
            return _safe_display_relative_path(report_paths[0], page_path)
        if state.adoc_file is not None and state.git_repository is not None:
            try:
                relative = state.adoc_file.resolve().relative_to(
                    state.git_repository.resolve()
                )
            except ValueError:
                pass
            else:
                return _safe_display_relative_path(relative.as_posix(), page_path)
    return _safe_display_relative_path(page_path, page_path)


def _safe_display_relative_path(candidate: str, fallback: str) -> str:
    """絶対パスや親参照を画面へ出さず、安全な相対パスだけを返す。

    Args:
        candidate: 表示候補のファイルパス。
        fallback: 候補が不正な場合に使う検証済みHTML相対パス。

    Returns:
        POSIX区切りへ正規化した相対パス。
    """
    normalized = candidate.replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not normalized
        or path.is_absolute()
        or ".." in path.parts
        or PureWindowsPath(candidate).is_absolute()
    ):
        return fallback.replace("\\", "/")
    return path.as_posix()


def _log_page_summary_timings(
    timings: Sequence[_PageSummaryTiming],
    *,
    total_seconds: float,
) -> None:
    """ページ一覧要約作成の処理時間をログに出力する。

    Args:
        timings: ページごとの処理時間。
        total_seconds: ページ一覧要約作成全体の処理時間。
    """
    status_counts: dict[PageStatus, int] = {
        "added": 0,
        "deleted": 0,
        "modified": 0,
        "unchanged": 0,
        "conversion_failed": 0,
    }
    diff_count = 0
    comment_count = 0
    old_blocks_seconds = 0.0
    new_blocks_seconds = 0.0
    diff_seconds = 0.0
    comments_seconds = 0.0
    html_hash_seconds = 0.0
    image_hash_seconds = 0.0
    hash_checked = 0
    fast_skipped = 0
    hash_fallback = 0
    for timing in timings:
        status_counts[timing.status] += 1
        diff_count += timing.diff_count
        comment_count += timing.comment_count
        old_blocks_seconds += timing.old_blocks_seconds
        new_blocks_seconds += timing.new_blocks_seconds
        diff_seconds += timing.diff_seconds
        comments_seconds += timing.comments_seconds
        html_hash_seconds += timing.html_hash_seconds
        image_hash_seconds += timing.image_hash_seconds
        hash_checked += int(timing.hash_checked)
        fast_skipped += int(timing.fast_skipped)
        hash_fallback += int(timing.hash_fallback)

    LOGGER.info(
        (
            "Page summaries completed pages=%d added=%d deleted=%d "
            "modified=%d unchanged=%d diff_blocks=%d comments=%d "
            "hash_checked=%d fast_skipped=%d hash_fallback=%d "
            "html_hash_ms=%.1f image_hash_ms=%.1f "
            "old_blocks_ms=%.1f new_blocks_ms=%.1f diff_ms=%.1f "
            "comments_ms=%.1f total_elapsed_ms=%.1f"
        ),
        len(timings),
        status_counts["added"],
        status_counts["deleted"],
        status_counts["modified"],
        status_counts["unchanged"],
        diff_count,
        comment_count,
        hash_checked,
        fast_skipped,
        hash_fallback,
        _seconds_to_ms(html_hash_seconds),
        _seconds_to_ms(image_hash_seconds),
        _seconds_to_ms(old_blocks_seconds),
        _seconds_to_ms(new_blocks_seconds),
        _seconds_to_ms(diff_seconds),
        _seconds_to_ms(comments_seconds),
        _seconds_to_ms(total_seconds),
    )
    if not timings:
        return

    slowest = sorted(timings, key=lambda timing: timing.total_seconds, reverse=True)[
        :SLOW_PAGE_SUMMARY_LOG_LIMIT
    ]
    LOGGER.info(
        "Slowest page summary calculations limit=%d pages=%s",
        len(slowest),
        "; ".join(_format_page_summary_timing(timing) for timing in slowest),
    )


def _format_page_summary_timing(timing: _PageSummaryTiming) -> str:
    """ページ単位の処理時間をログ向け文字列へ変換する。

    Args:
        timing: ページ一覧要約1件の処理時間。

    Returns:
        ログへ埋め込む処理時間文字列。
    """
    return (
        f"{timing.relative_path} status={timing.status} "
        f"diff_blocks={timing.diff_count} comments={timing.comment_count} "
        f"total_ms={_seconds_to_ms(timing.total_seconds):.1f} "
        f"hash_checked={str(timing.hash_checked).lower()} "
        f"fast_skipped={str(timing.fast_skipped).lower()} "
        f"hash_fallback={str(timing.hash_fallback).lower()} "
        f"html_hash_ms={_seconds_to_ms(timing.html_hash_seconds):.1f} "
        f"image_hash_ms={_seconds_to_ms(timing.image_hash_seconds):.1f} "
        f"old_blocks_ms={_seconds_to_ms(timing.old_blocks_seconds):.1f} "
        f"new_blocks_ms={_seconds_to_ms(timing.new_blocks_seconds):.1f} "
        f"diff_ms={_seconds_to_ms(timing.diff_seconds):.1f} "
        f"comments_ms={_seconds_to_ms(timing.comments_seconds):.1f}"
    )


def _seconds_to_ms(seconds: float) -> float:
    """秒をミリ秒へ変換する。

    Args:
        seconds: 秒単位の時間。

    Returns:
        ミリ秒単位の時間。
    """
    return seconds * 1000


def _diff_for_page(
    page: SitePage,
    *,
    state: ReviewState,
    include_unchanged: bool = False,
) -> tuple[DiffBlock, ...]:
    """ページ突き合わせ結果から差分ブロック列を作る。

    Args:
        page: HTMLページの突き合わせ結果。
        state: 比較条件。
        include_unchanged: Trueの場合、変更なしブロックも結果へ含める。

    Returns:
        差分ブロック列。
    """
    old_blocks = _blocks_from_path(
        page.old_path,
        site_root=state.old_site,
        page_path=page.relative_path,
    )
    new_blocks = _blocks_from_path(
        page.new_path,
        site_root=state.new_site,
        page_path=page.relative_path,
    )
    return _diff_for_blocks(
        page.relative_path,
        old_blocks,
        new_blocks,
        include_unchanged=include_unchanged,
    )


def _diff_for_blocks(
    page_path: str,
    old_blocks: Sequence[ContentBlock],
    new_blocks: Sequence[ContentBlock],
    *,
    include_unchanged: bool = False,
) -> tuple[DiffBlock, ...]:
    """本文ブロック列から差分ブロック列を作る。

    Args:
        page_path: old/newサイトからのページ相対パス。
        old_blocks: 比較元ページの本文ブロック列。
        new_blocks: 比較先ページの本文ブロック列。
        include_unchanged: Trueの場合、変更なしブロックも結果へ含める。

    Returns:
        差分ブロック列。
    """
    return diff_blocks(
        page_path,
        old_blocks,
        new_blocks,
        include_unchanged=include_unchanged,
    )


def _detail_display_items(
    diff_blocks: Sequence[DiffBlock],
    page_path: str,
    state: ReviewState,
    review_settings: ReviewSettings = ReviewSettings(),
    word_diffs: WordDiffs | None = None,
) -> tuple[DetailDisplayItem, ...]:
    """差分ブロック列を差分詳細画面の表示単位へ変換する。

    Args:
        diff_blocks: `include_unchanged=True`で作成した差分ブロック列。
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。
        review_settings: 適用する差分検出設定。
        word_diffs: βの表示用語句比較結果。

    Returns:
        通常本文、通常差分、表全体差分に分けた表示単位。
    """
    aligned_blocks = _review_aligned_blocks(diff_blocks, review_settings)
    source_path = _display_source_path(state, page_path)
    items: list[DetailDisplayItem] = []
    rendered_comment_diff_ids: set[str] = set()
    index = 0
    while index < len(aligned_blocks):
        block = aligned_blocks[index]
        if _is_table_aligned_block(block):
            table_end = _next_table_end(aligned_blocks, index)
            table = _detail_table(
                aligned_blocks[index:table_end],
                review_settings,
                file_path=source_path,
            )
            table = replace(
                table,
                diff_blocks=tuple(
                    diff
                    for diff in table.diff_blocks
                    if diff.block_id not in rendered_comment_diff_ids
                ),
            )
            rendered_comment_diff_ids.update(
                diff.block_id for diff in table.diff_blocks
            )
            items.append(
                DetailDisplayItem(
                    kind="table",
                    table=table,
                )
            )
            index = table_end
            continue

        if block.status == "unchanged":
            content_end = _next_content_end(aligned_blocks, index)
            items.append(
                DetailDisplayItem(
                    kind="content",
                    blocks=_display_blocks(
                        aligned_blocks[index:content_end],
                        page_path,
                        state,
                    ),
                )
            )
            index = content_end
            continue

        change_end = _next_change_end(aligned_blocks, index)
        detail_change = _detail_change_block(
            aligned_blocks[index:change_end],
            page_path,
            state,
            review_settings,
            word_diffs,
        )
        detail_change = replace(
            detail_change,
            show_comments=(detail_change.block_id not in rendered_comment_diff_ids),
        )
        rendered_comment_diff_ids.add(detail_change.block_id)
        items.append(
            DetailDisplayItem(
                kind="change",
                diff=detail_change,
            )
        )
        index = change_end
    return tuple(item for item in items if item.blocks or item.diff or item.table)


def _aligned_blocks(diff_blocks: Sequence[DiffBlock]) -> tuple[_AlignedBlock, ...]:
    """差分ブロック列を1ブロック単位の表示用差分へ展開する。

    Args:
        diff_blocks: 差分ブロック列。

    Returns:
        1ブロック単位へ展開した差分列。
    """
    aligned: list[_AlignedBlock] = []
    for diff in diff_blocks:
        region_alignment = _aligned_changed_regions(diff)
        if region_alignment is not None:
            aligned.extend(region_alignment)
            continue
        if diff.status == "unchanged":
            pair_count = min(len(diff.old_blocks), len(diff.new_blocks))
            for index in range(pair_count):
                aligned.append(
                    _AlignedBlock(
                        status="unchanged",
                        block_id=None,
                        old_block=diff.old_blocks[index],
                        new_block=diff.new_blocks[index],
                    )
                )
            continue

        if diff.status == "changed":
            pair_count = min(len(diff.old_blocks), len(diff.new_blocks))
            for index in range(pair_count):
                aligned.append(
                    _AlignedBlock(
                        status="changed",
                        block_id=diff.block_id,
                        old_block=diff.old_blocks[index],
                        new_block=diff.new_blocks[index],
                    )
                )
            aligned.extend(
                _AlignedBlock("deleted", diff.block_id, old_block, None)
                for old_block in diff.old_blocks[pair_count:]
            )
            aligned.extend(
                _AlignedBlock("added", diff.block_id, None, new_block)
                for new_block in diff.new_blocks[pair_count:]
            )
            continue

        if diff.status == "deleted":
            aligned.extend(
                _AlignedBlock("deleted", diff.block_id, old_block, None)
                for old_block in diff.old_blocks
            )
            continue

        aligned.extend(
            _AlignedBlock("added", diff.block_id, None, new_block)
            for new_block in diff.new_blocks
        )
    return tuple(aligned)


def _review_aligned_blocks(
    diff_blocks: Sequence[DiffBlock],
    review_settings: ReviewSettings,
) -> tuple[_AlignedBlock, ...]:
    """正規差分を有効設定に基づくレビュー表示状態へ変換する。

    Args:
        diff_blocks: アンカーIDとリンク属性を含む正規差分。
        review_settings: 有効な差分検出設定。

    Returns:
        入力の正規差分を変更せず、無効な変更の表示用IDを外してunchangedにした
        整列列。
    """
    reviewed: list[_AlignedBlock] = []
    for block in _aligned_blocks(diff_blocks):
        if (
            block.status == "changed"
            and block.old_block is not None
            and block.new_block is not None
            and blocks_equal_for_review(
                block.old_block,
                block.new_block,
                detect_heading_anchor_id_changes=(
                    review_settings.detect_heading_anchor_id_changes
                ),
                detect_link_attribute_changes=(
                    review_settings.detect_link_attribute_changes
                ),
                detect_heading_number_changes=review_settings.detect_heading_number_changes,
            )
        ):
            reviewed.append(replace(block, status="unchanged", block_id=None))
            continue
        reviewed.append(block)
    return tuple(reviewed)


def _review_diff_count(
    diff_blocks: Sequence[DiffBlock],
    review_settings: ReviewSettings,
) -> int:
    """有効設定でレビュー対象となる正規差分ID数を返す。

    Args:
        diff_blocks: 正規差分ブロック列。
        review_settings: 有効な差分検出設定。

    Returns:
        レビュー表示に残る一意な差分ID数。
    """
    return len(
        {
            block.block_id
            for block in _review_aligned_blocks(diff_blocks, review_settings)
            if block.status != "unchanged" and block.block_id is not None
        }
    )


def _canonical_diff_count(diff_blocks: Sequence[DiffBlock]) -> int:
    """差分検出設定を適用する前の一意な正規差分ID数を返す。

    Args:
        diff_blocks: 変更なしを含んでもよい正規差分ブロック列。

    Returns:
        変更なしを除いた一意な正規差分ID数。
    """
    return len({block.block_id for block in diff_blocks if block.status != "unchanged"})


def _aligned_changed_regions(diff: DiffBlock) -> tuple[_AlignedBlock, ...] | None:
    """複数表を含むchangedを表行区間と通常区間に分けて再整列する。

    Args:
        diff: 再整列候補の差分ブロック。

    Returns:
        複数表を含む場合は区間種別を整列した表示用差分列。対象でなければNone。
    """
    if diff.status != "changed" or not diff.old_blocks or not diff.new_blocks:
        return None
    old_regions = _table_presence_runs(diff.old_blocks)
    new_regions = _table_presence_runs(diff.new_blocks)
    has_multiple_tables = any(
        is_table and len(_table_runs(region)) > 1
        for is_table, region in (*old_regions, *new_regions)
    )
    if not has_multiple_tables:
        return None

    aligned: list[_AlignedBlock] = []
    region_matcher = SequenceMatcher(
        a=[is_table for is_table, _ in old_regions],
        b=[is_table for is_table, _ in new_regions],
        autojunk=False,
    )
    for tag, old_start, old_end, new_start, new_end in region_matcher.get_opcodes():
        if tag == "equal":
            for old_region, new_region in zip(
                old_regions[old_start:old_end],
                new_regions[new_start:new_end],
                strict=True,
            ):
                if old_region[0]:
                    aligned.extend(
                        _aligned_table_runs(
                            diff.block_id,
                            old_region[1],
                            new_region[1],
                        )
                    )
                else:
                    aligned.extend(
                        _realigned_blocks(
                            diff.block_id,
                            old_region[1],
                            new_region[1],
                        )
                    )
            continue
        if tag in {"delete", "replace"}:
            for _, old_region in old_regions[old_start:old_end]:
                aligned.extend(_realigned_blocks(diff.block_id, old_region, ()))
        if tag in {"insert", "replace"}:
            for _, new_region in new_regions[new_start:new_end]:
                aligned.extend(_realigned_blocks(diff.block_id, (), new_region))
    return tuple(aligned)


def _aligned_table_runs(
    block_id: str,
    old_blocks: Sequence[ContentBlock],
    new_blocks: Sequence[ContentBlock],
) -> tuple[_AlignedBlock, ...]:
    """複数表をまたぐchangedを表境界ごとに分けて行整列する。

    Args:
        block_id: 元changed opcodeの差分ID。
        old_blocks: 変更前の連続する表行列。
        new_blocks: 変更後の連続する表行列。

    Returns:
        同じ順番の表同士だけで再整列し、元の差分IDを保った表示用差分列。
    """
    old_runs = _table_runs(old_blocks)
    new_runs = _table_runs(new_blocks)
    aligned: list[_AlignedBlock] = []
    for index in range(max(len(old_runs), len(new_runs))):
        old_run = old_runs[index] if index < len(old_runs) else ()
        new_run = new_runs[index] if index < len(new_runs) else ()
        aligned.extend(_realigned_blocks(block_id, old_run, new_run))
    return tuple(aligned)


def _realigned_blocks(
    block_id: str,
    old_blocks: Sequence[ContentBlock],
    new_blocks: Sequence[ContentBlock],
) -> tuple[_AlignedBlock, ...]:
    """元の差分IDを保って指定範囲だけを再整列する。

    Args:
        block_id: 元changed opcodeの差分ID。
        old_blocks: 再整列する変更前ブロック列。
        new_blocks: 再整列する変更後ブロック列。

    Returns:
        変更なしではIDを外し、変更行では元IDを付けた表示用差分列。
    """
    nested_diffs = diff_blocks(
        "__display_alignment__",
        old_blocks,
        new_blocks,
        include_unchanged=True,
    )
    return tuple(
        replace(
            block,
            block_id=None if block.status == "unchanged" else block_id,
        )
        for block in _aligned_blocks(nested_diffs)
    )


def _table_presence_runs(
    blocks: Sequence[ContentBlock],
) -> tuple[tuple[bool, tuple[ContentBlock, ...]], ...]:
    """ブロック列を表行か否かが同じ連続区間へ分割する。

    Args:
        blocks: changed opcodeの片側に含まれるブロック列。

    Returns:
        表行区間かどうかと、その連続ブロック列の組。
    """
    runs: list[tuple[bool, list[ContentBlock]]] = []
    for block in blocks:
        is_table = block.kind == "table_row"
        if not runs or runs[-1][0] != is_table:
            runs.append((is_table, []))
        runs[-1][1].append(block)
    return tuple((is_table, tuple(run)) for is_table, run in runs)


def _table_runs(
    blocks: Sequence[ContentBlock],
) -> tuple[tuple[ContentBlock, ...], ...]:
    """連続する表行をtable_indexが同じrunへ分割する。

    Args:
        blocks: 同じchanged opcodeに含まれる表行列。

    Returns:
        DOM順の表行run列。
    """
    runs: list[list[ContentBlock]] = []
    current_index: int | None = None
    for block in blocks:
        if not runs or block.table_index != current_index:
            runs.append([])
            current_index = block.table_index
        runs[-1].append(block)
    return tuple(tuple(run) for run in runs)


def _next_table_end(blocks: Sequence[_AlignedBlock], start: int) -> int:
    """連続する表行表示ブロックの終端を返す。

    Args:
        blocks: 表示用差分列。
        start: 開始位置。

    Returns:
        表行が連続する範囲の終端インデックス。
    """
    old_table_index, new_table_index = _aligned_table_indexes(blocks[start])
    end = start + 1
    while end < len(blocks) and _is_table_aligned_block(blocks[end]):
        candidate_old_index, candidate_new_index = _aligned_table_indexes(blocks[end])
        shares_known_side = False
        if old_table_index is not None and candidate_old_index is not None:
            if old_table_index != candidate_old_index:
                break
            shares_known_side = True
        if new_table_index is not None and candidate_new_index is not None:
            if new_table_index != candidate_new_index:
                break
            shares_known_side = True
        if not shares_known_side:
            break
        if old_table_index is None:
            old_table_index = candidate_old_index
        if new_table_index is None:
            new_table_index = candidate_new_index
        end += 1
    return end


def _next_content_end(blocks: Sequence[_AlignedBlock], start: int) -> int:
    """連続する変更なし通常ブロックの終端を返す。

    Args:
        blocks: 表示用差分列。
        start: 開始位置。

    Returns:
        変更なし通常ブロックが連続する範囲の終端インデックス。
    """
    end = start
    while (
        end < len(blocks)
        and blocks[end].status == "unchanged"
        and not _is_table_aligned_block(blocks[end])
    ):
        end += 1
    return end


def _next_change_end(blocks: Sequence[_AlignedBlock], start: int) -> int:
    """連続する同一差分IDの通常差分ブロックの終端を返す。

    Args:
        blocks: 表示用差分列。
        start: 開始位置。

    Returns:
        同じ差分ID、同じ状態の通常差分が連続する範囲の終端インデックス。
    """
    start_block = blocks[start]
    end = start
    while (
        end < len(blocks)
        and blocks[end].status == start_block.status
        and blocks[end].block_id == start_block.block_id
        and not _is_table_aligned_block(blocks[end])
    ):
        end += 1
    return end


def _detail_change_block(
    blocks: Sequence[_AlignedBlock],
    page_path: str,
    state: ReviewState,
    review_settings: ReviewSettings,
    word_diffs: WordDiffs | None = None,
) -> DetailChangeBlock:
    """表示用通常差分ブロックを作る。

    Args:
        blocks: 同一差分IDの表示用差分列。
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。
        review_settings: 有効な差分検出設定。
        word_diffs: βの表示用語句比較結果。

    Returns:
        テンプレートで通常差分表示に使う表示用ブロック。
    """
    first = blocks[0]
    visible_changes: list[DetailReferenceChange] = []
    technical_changes: list[DetailReferenceChange] = []
    for block in blocks:
        changes = (
            _reference_changes_for_aligned_block(block)
            if review_settings.detect_link_attribute_changes
            else ()
        )
        display_block = _display_block(block)
        if (
            block.status in {"added", "deleted"}
            and display_block is not None
            and display_block.kind != "reference"
        ):
            technical_changes.extend(changes)
        else:
            visible_changes.extend(changes)
    code_line_pairs = tuple(_code_line_diff_pair(block) for block in blocks)
    old_blocks = _detail_content_blocks(
        blocks,
        "old",
        page_path,
        state,
        tuple(pair[0] for pair in code_line_pairs),
        review_settings,
        word_diffs,
    )
    new_blocks = _detail_content_blocks(
        blocks,
        "new",
        page_path,
        state,
        tuple(pair[1] for pair in code_line_pairs),
        review_settings,
        word_diffs,
    )
    return DetailChangeBlock(
        block_id=first.block_id or "",
        status=first.status,
        old_blocks=old_blocks,
        new_blocks=new_blocks,
        location=_detail_document_location(
            blocks,
            _display_source_path(state, page_path),
        ),
        heading_anchor_changes=(
            _detail_heading_anchor_changes(blocks)
            if review_settings.detect_heading_anchor_id_changes
            else ()
        ),
        reference_changes=tuple(visible_changes),
        technical_reference_changes=tuple(technical_changes),
        asset_changes=_detail_asset_changes(
            blocks,
            page_path,
            state,
        ),
        structure_changes=_detail_structure_changes(blocks),
    )


def _detail_heading_anchor_changes(
    blocks: Sequence[_AlignedBlock],
) -> tuple[DetailHeadingAnchorChange, ...]:
    """対応付け済み見出しからアンカーID変更だけを表示用に抽出する。

    Args:
        blocks: 同一差分IDの表示用差分列。

    Returns:
        本文が対応付けられた見出しのアンカーID変更列。
    """
    changes: list[DetailHeadingAnchorChange] = []
    for block in blocks:
        old_block = block.old_block
        new_block = block.new_block
        if (
            block.status != "changed"
            or old_block is None
            or new_block is None
            or old_block.kind != "heading"
            or new_block.kind != "heading"
            or old_block.heading_anchor_id == new_block.heading_anchor_id
        ):
            continue
        changes.append(
            DetailHeadingAnchorChange(
                old_value=old_block.heading_anchor_id,
                new_value=new_block.heading_anchor_id,
            )
        )
    return tuple(changes)


def _detail_structure_changes(
    blocks: Sequence[_AlignedBlock],
) -> tuple[DetailStructureChange, ...]:
    """対応付け済みブロックから変更された構造情報だけを作る。

    Args:
        blocks: 同一差分IDまたは表に含まれる表示用差分列。

    Returns:
        日本語ラベルと更新前後値を持つ構造変更列。
    """
    changes: list[DetailStructureChange] = []
    for block in blocks:
        if (
            block.status != "changed"
            or block.old_block is None
            or block.new_block is None
        ):
            continue
        for change in _structure_metadata_changes(
            block.old_block.structure_metadata,
            block.new_block.structure_metadata,
        ):
            if change not in changes:
                changes.append(change)
    return tuple(changes)


def _structure_metadata_changes(
    old_metadata: Sequence[BlockStructureMetadata],
    new_metadata: Sequence[BlockStructureMetadata],
) -> tuple[DetailStructureChange, ...]:
    """構造メタデータをキーで対応付け、人が読める変更項目へ変換する。

    Args:
        old_metadata: 変更前の正規化済み構造メタデータ。
        new_metadata: 変更後の正規化済み構造メタデータ。

    Returns:
        値が異なる項目だけの表示用構造変更列。
    """
    old_values: dict[BlockStructureMetadataKey, str] = {
        metadata.key: metadata.value for metadata in old_metadata
    }
    new_values: dict[BlockStructureMetadataKey, str] = {
        metadata.key: metadata.value for metadata in new_metadata
    }
    keys: list[BlockStructureMetadataKey] = []
    for metadata in (*old_metadata, *new_metadata):
        if metadata.key not in keys:
            keys.append(metadata.key)
    changes: list[DetailStructureChange] = []
    for key in keys:
        old_value = old_values.get(key)
        new_value = new_values.get(key)
        if old_value == new_value:
            continue
        changes.append(
            DetailStructureChange(
                label=translate(STRUCTURE_METADATA_LABELS[key]),
                old_value=_structure_metadata_display_value(key, old_value),
                new_value=_structure_metadata_display_value(key, new_value),
            )
        )
    return tuple(changes)


def _structure_metadata_display_value(
    key: BlockStructureMetadataKey,
    value: str | None,
) -> str | None:
    """構造メタデータの固定ラベルを差分詳細用に翻訳する。

    Args:
        key: 固定の構造メタデータキー。
        value: 正規化済み値。欠落側はNone。

    Returns:
        固定マッピングがあれば翻訳した値、それ以外は元の正規化値。
    """
    if value is None:
        return None
    label = STRUCTURE_METADATA_VALUE_LABELS.get((key, value))
    return translate(label) if label is not None else value


def _detail_asset_changes(
    blocks: Sequence[_AlignedBlock],
    page_path: str,
    state: ReviewState,
) -> tuple[DetailAssetChange, ...]:
    """画像assetの変更を通常表示用の要約と技術詳細へ変換する。

    Args:
        blocks: 同一差分IDの表示用差分列。
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。

    Returns:
        画像assetだけを抽出した変更表示列。
    """
    changes: list[DetailAssetChange] = []
    for block in blocks:
        old_source = block.old_block if _is_image_asset(block.old_block) else None
        new_source = block.new_block if _is_image_asset(block.new_block) else None
        if old_source is None and new_source is None:
            continue
        old_detail = (
            _detail_content_block(old_source, "old", page_path, state)
            if old_source is not None
            else None
        )
        new_detail = (
            _detail_content_block(new_source, "new", page_path, state)
            if new_source is not None
            else None
        )
        changes.append(
            _detail_asset_change(
                block.status,
                old_source,
                new_source,
                old_detail,
                new_detail,
            )
        )
    return tuple(changes)


def _is_image_asset(block: ContentBlock | None) -> bool:
    """本文ブロックが主画像プレビューを持つ画像assetか判定する。

    Args:
        block: 判定対象の本文ブロック。存在しない側はNone。

    Returns:
        画像assetの場合はTrue。
    """
    return block is not None and block.kind == "asset" and block.asset_kind == "image"


def _detail_asset_change(
    status: DiffStatus,
    old_source: ContentBlock | None,
    new_source: ContentBlock | None,
    old_detail: DetailContentBlock | None,
    new_detail: DetailContentBlock | None,
) -> DetailAssetChange:
    """対応付け済み画像assetから段階表示用の変更情報を作る。

    Args:
        status: 画像ブロックの差分状態。
        old_source: 比較に使った変更前画像ブロック。
        new_source: 比較に使った変更後画像ブロック。
        old_detail: テンプレートへ渡す変更前画像ブロック。
        new_detail: テンプレートへ渡す変更後画像ブロック。

    Returns:
        通常表示する要約、変更属性、および技術詳細用ブロック。
    """
    old_preview = old_detail.asset_preview if old_detail is not None else None
    new_preview = new_detail.asset_preview if new_detail is not None else None
    old_source_value = old_preview.source if old_preview is not None else ""
    new_source_value = new_preview.source if new_preview is not None else ""
    if status == "added":
        return DetailAssetChange(
            summary=translate("追加された画像"),
            source=new_source_value,
            attributes=(),
            old_block=None,
            new_block=new_detail,
        )
    if status == "deleted":
        return DetailAssetChange(
            summary=translate("削除された画像"),
            source=old_source_value,
            attributes=(),
            old_block=old_detail,
            new_block=None,
        )

    attributes = _detail_asset_attribute_changes(old_preview, new_preview)
    binary_changed = _asset_binary_changed(old_preview, new_preview)
    if binary_changed:
        summary = translate("画像ファイルの内容が変更された")
    elif attributes:
        summary = translate("画像の属性が変更された")
    elif (
        old_source is not None
        and new_source is not None
        and old_source.image_dependencies != new_source.image_dependencies
    ):
        summary = translate("画像の参照情報が変更された")
    else:
        summary = translate("画像が変更された")
    return DetailAssetChange(
        summary=summary,
        source=old_source_value if old_source_value == new_source_value else "",
        attributes=attributes,
        old_block=old_detail,
        new_block=new_detail,
    )


def _detail_asset_attribute_changes(
    old_preview: DetailAssetPreview | None,
    new_preview: DetailAssetPreview | None,
) -> tuple[DetailAssetAttributeChange, ...]:
    """画像プレビューの変更されたレビュー向け属性だけを返す。

    Args:
        old_preview: 変更前の画像プレビュー情報。
        new_preview: 変更後の画像プレビュー情報。

    Returns:
        `src`、`alt`、`title`、`caption`の変更項目。
    """
    attributes: list[DetailAssetAttributeChange] = []
    attribute_names: tuple[
        tuple[str, Literal["src", "alt", "title", "caption"]],
        ...,
    ] = (
        ("source", "src"),
        ("alt", "alt"),
        ("title", "title"),
        ("caption", "caption"),
    )
    for preview_name, display_name in attribute_names:
        old_value = getattr(old_preview, preview_name, "") or None
        new_value = getattr(new_preview, preview_name, "") or None
        if old_value == new_value:
            continue
        attributes.append(
            DetailAssetAttributeChange(
                name=display_name,
                old_value=old_value,
                new_value=new_value,
            )
        )
    return tuple(attributes)


def _asset_binary_changed(
    old_preview: DetailAssetPreview | None,
    new_preview: DetailAssetPreview | None,
) -> bool:
    """同じ`src`の主画像ファイル内容が変わったか判定する。

    Args:
        old_preview: 変更前の画像プレビュー情報。
        new_preview: 変更後の画像プレビュー情報。

    Returns:
        同じ参照先でSHA-256またはバイトサイズが変わった場合はTrue。
    """
    if old_preview is None or new_preview is None:
        return False
    if not old_preview.source or old_preview.source != new_preview.source:
        return False
    old_binary = (old_preview.binary_sha256, old_preview.binary_size)
    new_binary = (new_preview.binary_sha256, new_preview.binary_size)
    return (
        old_binary != (None, None)
        and new_binary != (None, None)
        and (old_binary != new_binary)
    )


def _detail_content_blocks(
    blocks: Sequence[_AlignedBlock],
    side: Literal["old", "new"],
    page_path: str,
    state: ReviewState,
    code_lines_by_block: Sequence[Sequence[DetailCodeLine]],
    review_settings: ReviewSettings = ReviewSettings(),
    word_diffs: WordDiffs | None = None,
) -> tuple[DetailContentBlock, ...]:
    """表示用通常差分ブロック列を作る。

    Args:
        blocks: 同一差分IDの表示用差分列。
        side: 変更前または変更後の表示側。
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。
        code_lines_by_block: 各差分ブロックで1回だけ生成した指定側のコード行。
        review_settings: 番号変更などの表示に適用する検出設定。
        word_diffs: βの表示用語句比較結果。

    Returns:
        細粒度差分セグメントを含む本文表示ブロック列。
    """
    detail_blocks: list[DetailContentBlock] = []
    for index, block in enumerate(blocks):
        source_block = block.old_block if side == "old" else block.new_block
        if source_block is None:
            continue
        # 本文とコードのchanged表示へ、比較キーとは独立した細粒度表示を付与する。
        detail_blocks.append(
            _detail_content_block(
                source_block,
                side,
                page_path,
                state,
                segments=_inline_diff_segments(
                    block, side, review_settings, word_diffs
                ),
                code_lines=code_lines_by_block[index],
            )
        )
    return tuple(detail_blocks)


def _detail_content_block(
    block: ContentBlock,
    side: Literal["old", "new"],
    page_path: str,
    state: ReviewState,
    *,
    segments: Sequence[DetailTextSegment] = (),
    code_lines: Sequence[DetailCodeLine] = (),
) -> DetailContentBlock:
    """本文ブロックを差分詳細画面の表示用ブロックへ変換する。

    Args:
        block: 抽出済み本文ブロック。
        side: 変更前または変更後の表示側。
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。
        segments: 通常文章に付与する細粒度差分セグメント。
        code_lines: コードブロックに付与する行単位差分。

    Returns:
        テンプレートに渡す表示用本文ブロック。
    """
    return DetailContentBlock(
        kind=block.kind,
        text=_block_display_text(block),
        heading_anchor_id=block.heading_anchor_id,
        heading_level=block.heading_level,
        list_kind=block.list_kind,
        list_depth=block.list_depth,
        list_path=block.list_path,
        cells=_block_display_cells(block),
        cell_roles=block.cell_roles,
        display_segments=block.display_segments,
        segments=tuple(segments),
        code_lines=tuple(code_lines),
        asset_preview=_detail_asset_preview(block, side, page_path, state),
        image_dependencies=tuple(
            _detail_image_dependency(dependency)
            for dependency in _supplemental_image_dependencies(block)
        ),
    )


def _supplemental_image_dependencies(
    block: ContentBlock,
) -> tuple[ImageDependency, ...]:
    """主画像プレビューと重複しない補足画像依存だけを返す。

    Args:
        block: 差分詳細へ表示する本文ブロック。

    Returns:
        インライン画像、srcset候補、posterなどの補足画像依存。
    """
    if block.kind != "asset" or block.asset_kind != "image":
        return block.image_dependencies
    primary_source = (block.asset_src or "").strip()
    return tuple(
        dependency
        for dependency in block.image_dependencies
        if not (dependency.source == primary_source and dependency.attribute == "src")
    )


def _detail_image_dependency(
    dependency: ImageDependency,
) -> DetailImageDependency:
    """画像依存を差分詳細テンプレート向けの表示データへ変換する。

    Args:
        dependency: 解決済みまたは対象外の画像依存。

    Returns:
        テンプレートへ渡す画像依存情報。
    """
    return DetailImageDependency(
        source=dependency.source,
        attribute=dependency.attribute,
        ordinal=dependency.ordinal,
        state=dependency.state,
        binary_sha256=dependency.binary_sha256,
        binary_size=dependency.binary_size,
        reason=dependency.reason,
    )


def _inline_diff_text_pair(
    block: _AlignedBlock,
    review_settings: ReviewSettings,
) -> tuple[str, str, str, str] | None:
    """細粒度比較用の本文と変更なしの見出し接頭辞を返す。

    Args:
        block: 変更前後を対応付けた表示用差分。
        review_settings: 章・節番号の扱いを決める検出設定。
    """
    old_block, new_block = block.old_block, block.new_block
    if block.status != "changed" or old_block is None or new_block is None:
        return None
    if not _is_inline_diff_text_pair(old_block, new_block):
        return None
    old_text, new_text = _block_display_text(old_block), _block_display_text(new_block)
    if review_settings.detect_heading_number_changes:
        return old_text, new_text, "", ""
    # 無視した章・節番号は差分を計算した後に表示へ戻す。
    old_neutral = heading_number_neutral_text(old_block, old_text)
    new_neutral = heading_number_neutral_text(new_block, new_text)
    return (
        old_neutral,
        new_neutral,
        old_text[: len(old_text) - len(old_neutral)],
        new_text[: len(new_text) - len(new_neutral)],
    )


def _japanese_replacement_regions(
    blocks: Sequence[DiffBlock], review_settings: ReviewSettings
) -> Iterator[tuple[str, str]]:
    """ページ内の日本語語分割対象の置換区間を出現順に返す。

    Args:
        blocks: 正規差分の列。
        review_settings: ページで有効な検出設定。
    """
    for block in _review_aligned_blocks(blocks, review_settings):
        texts = _inline_diff_text_pair(block, review_settings)
        if texts is None:
            continue
        for tag, before, after in _inline_token_operations(texts[0], texts[1]):
            if tag == "replace" and _uses_japanese_character_diff(before, after):
                yield "".join(before), "".join(after)


def _inline_diff_segments(
    block: _AlignedBlock,
    side: Literal["old", "new"],
    review_settings: ReviewSettings = ReviewSettings(),
    word_diffs: WordDiffs | None = None,
) -> tuple[DetailTextSegment, ...]:
    """表示側の本文に付与する細粒度差分セグメントを返す。

    Args:
        block: 変更前後を対応付けた表示用差分。
        side: 変更前または変更後の表示側。
        review_settings: 章・節番号の扱いを決める検出設定。
        word_diffs: βの表示用語句比較結果。
    """
    texts = _inline_diff_text_pair(block, review_settings)
    if texts is None:
        return ()
    old_text, new_text, old_prefix, new_prefix = texts
    prefix = old_prefix if side == "old" else new_prefix
    segments = (
        _text_diff_segments(old_text, new_text, side)
        if word_diffs is None
        else _text_diff_segments(old_text, new_text, side, word_diffs)
    )
    if prefix and segments:
        return (DetailTextSegment(status="unchanged", text=prefix), *segments)
    return segments


def _block_display_text(block: ContentBlock) -> str:
    """本文ブロックの表示専用テキストを返す。

    Args:
        block: 表示対象の本文ブロック。

    Returns:
        表示専用テキスト。未設定の場合は比較用テキスト。
    """
    # codeのdisplay_textは可視文字列正規化で改行が失われるため、抽出した本文を使う。
    if block.kind == "code":
        return block.text
    return block.display_text if block.display_text is not None else block.text


def _code_line_diff(
    block: _AlignedBlock,
    side: Literal["old", "new"],
) -> tuple[DetailCodeLine, ...]:
    """changedコードブロックの指定側へ行単位差分を付与する。

    Args:
        block: 変更前後を対応付けた表示用差分。
        side: 変更前または変更後の表示側。

    Returns:
        元行番号と状態を持つコード行。反対側だけの行にはplaceholderを返す。
    """
    old_lines, new_lines = _code_line_diff_pair(block)
    return old_lines if side == "old" else new_lines


def _code_line_diff_pair(
    block: _AlignedBlock,
) -> tuple[tuple[DetailCodeLine, ...], tuple[DetailCodeLine, ...]]:
    """changedコードブロックの変更前後の行差分を1回で生成する。

    Args:
        block: 変更前後を対応付けた表示用差分。

    Returns:
        変更前と変更後のコード行差分の組。対象外では両側とも空列。
    """
    empty_pair: tuple[tuple[DetailCodeLine, ...], tuple[DetailCodeLine, ...]] = (
        (),
        (),
    )
    if block.status != "changed":
        return empty_pair
    old_block = block.old_block
    new_block = block.new_block
    if old_block is None or new_block is None:
        return empty_pair
    if old_block.kind != "code" or new_block.kind != "code":
        return empty_pair
    if old_block.text == new_block.text:
        return empty_pair

    old_lines = tuple(old_block.text.splitlines())
    new_lines = tuple(new_block.text.splitlines())
    if max(len(old_lines), len(new_lines)) > CODE_LINE_SEQUENCE_MATCHER_MAX_LINES:
        alignment = _align_large_code_line_sequences(old_lines, new_lines)
    else:
        alignment_rows: list[tuple[int | None, int | None]] = []
        matcher = SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
        for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
            if tag == "equal":
                alignment_rows.extend(
                    (old_start + offset, new_start + offset)
                    for offset in range(old_end - old_start)
                )
                continue
            old_changed = old_lines[old_start:old_end]
            new_changed = new_lines[new_start:new_end]
            local_alignment = (
                _align_replaced_code_lines(old_changed, new_changed)
                if tag == "replace"
                else tuple((index, None) for index in range(len(old_changed)))
                + tuple((None, index) for index in range(len(new_changed)))
            )
            alignment_rows.extend(
                (
                    old_start + old_offset if old_offset is not None else None,
                    new_start + new_offset if new_offset is not None else None,
                )
                for old_offset, new_offset in local_alignment
            )
        alignment = tuple(alignment_rows)

    return _detail_code_lines_from_alignment(old_lines, new_lines, alignment)


def _align_large_code_line_sequences(
    old_lines: Sequence[str],
    new_lines: Sequence[str],
) -> tuple[tuple[int | None, int | None], ...]:
    """大きいコード列を共通接頭辞・接尾辞と位置順の中間部へ線形整列する。

    Args:
        old_lines: 変更前の全コード行。
        new_lines: 変更後の全コード行。

    Returns:
        変更前と変更後の0始まり行番号の組。片側だけの行はNoneを持つ。
    """
    prefix_length = 0
    common_limit = min(len(old_lines), len(new_lines))
    while (
        prefix_length < common_limit
        and old_lines[prefix_length] == new_lines[prefix_length]
    ):
        prefix_length += 1

    suffix_length = 0
    while (
        suffix_length < common_limit - prefix_length
        and old_lines[len(old_lines) - suffix_length - 1]
        == new_lines[len(new_lines) - suffix_length - 1]
    ):
        suffix_length += 1

    old_middle_end = len(old_lines) - suffix_length
    new_middle_end = len(new_lines) - suffix_length
    middle_alignment = _align_replaced_code_lines(
        old_lines[prefix_length:old_middle_end],
        new_lines[prefix_length:new_middle_end],
    )
    return (
        tuple((index, index) for index in range(prefix_length))
        + tuple(
            (
                prefix_length + old_index if old_index is not None else None,
                prefix_length + new_index if new_index is not None else None,
            )
            for old_index, new_index in middle_alignment
        )
        + tuple(
            (
                len(old_lines) - suffix_length + index,
                len(new_lines) - suffix_length + index,
            )
            for index in range(suffix_length)
        )
    )


def _detail_code_lines_from_alignment(
    old_lines: Sequence[str],
    new_lines: Sequence[str],
    alignment: Sequence[tuple[int | None, int | None]],
) -> tuple[tuple[DetailCodeLine, ...], tuple[DetailCodeLine, ...]]:
    """行番号の対応から変更前後の表示用コード行を生成する。

    Args:
        old_lines: 変更前の全コード行。
        new_lines: 変更後の全コード行。
        alignment: 変更前後の0始まり行番号の対応。

    Returns:
        行番号、状態、placeholderを持つ変更前後の表示用コード行。
    """
    old_result: list[DetailCodeLine] = []
    new_result: list[DetailCodeLine] = []
    for old_index, new_index in alignment:
        if old_index is None:
            assert new_index is not None
            old_result.append(DetailCodeLine("", None, "placeholder"))
            new_result.append(
                DetailCodeLine(new_lines[new_index], new_index + 1, "added")
            )
            continue
        if new_index is None:
            old_result.append(
                DetailCodeLine(old_lines[old_index], old_index + 1, "deleted")
            )
            new_result.append(DetailCodeLine("", None, "placeholder"))
            continue
        status: CodeLineStatus = (
            "unchanged" if old_lines[old_index] == new_lines[new_index] else "changed"
        )
        old_result.append(DetailCodeLine(old_lines[old_index], old_index + 1, status))
        new_result.append(DetailCodeLine(new_lines[new_index], new_index + 1, status))
    return tuple(old_result), tuple(new_result)


def _align_replaced_code_lines(
    old_lines: Sequence[str],
    new_lines: Sequence[str],
) -> tuple[tuple[int | None, int | None], ...]:
    """置換区間の行を順序と類似度に基づいて対応付ける。

    Args:
        old_lines: 変更前の置換区間。
        new_lines: 変更後の置換区間。

    Returns:
        変更前と変更後の相対行番号の組。片側だけの行はNoneを持つ。
    """
    if not old_lines:
        return tuple((None, index) for index in range(len(new_lines)))
    if not new_lines:
        return tuple((index, None) for index in range(len(old_lines)))

    if len(old_lines) <= len(new_lines):
        selected_new = _best_code_line_positions(old_lines, new_lines)
        pairs = {
            new_index: old_index for old_index, new_index in enumerate(selected_new)
        }
        return tuple(
            (pairs[new_index], new_index) if new_index in pairs else (None, new_index)
            for new_index in range(len(new_lines))
        )

    selected_old = _best_code_line_positions(new_lines, old_lines)
    pairs = {old_index: new_index for new_index, old_index in enumerate(selected_old)}
    return tuple(
        (old_index, pairs[old_index]) if old_index in pairs else (old_index, None)
        for old_index in range(len(old_lines))
    )


def _best_code_line_positions(
    shorter_lines: Sequence[str],
    longer_lines: Sequence[str],
) -> tuple[int, ...]:
    """短い行列を長い行列へ順序を保って最も似る位置に対応付ける。

    Args:
        shorter_lines: 全行を対応付ける短い側の行列。
        longer_lines: 余剰行を許す長い側の行列。

    Returns:
        短い側の各行に対応する長い側の0始まり位置。
    """
    if len(shorter_lines) == len(longer_lines):
        # 全行を順序どおり使う同数行では対応が1通りなので、類似度計算は不要である。
        return tuple(range(len(shorter_lines)))
    line_lengths = tuple(len(line) for line in (*shorter_lines, *longer_lines))
    if (
        len(shorter_lines) * len(longer_lines) > CODE_LINE_SIMILARITY_MAX_MATRIX_SIZE
        or max(line_lengths, default=0) > CODE_LINE_SIMILARITY_MAX_LINE_LENGTH
        or sum(line_lengths) > CODE_LINE_SIMILARITY_MAX_TOTAL_CHARACTERS
    ):
        # 大きい置換では高コストな文字比較を避け、決定的な位置順対応へ戻す。
        return tuple(range(len(shorter_lines)))

    negative_infinity = float("-inf")
    previous_scores = [0.0] * (len(longer_lines) + 1)
    decisions: list[list[bool]] = []
    for shorter_index, shorter_line in enumerate(shorter_lines, start=1):
        current_scores = [negative_infinity] * (len(longer_lines) + 1)
        current_decisions = [False] * (len(longer_lines) + 1)
        for longer_index, longer_line in enumerate(longer_lines, start=1):
            skip_score = current_scores[longer_index - 1]
            pair_score = (
                previous_scores[longer_index - 1]
                + SequenceMatcher(
                    a=shorter_line,
                    b=longer_line,
                    autojunk=False,
                ).ratio()
            )
            if pair_score > skip_score:
                current_scores[longer_index] = pair_score
                current_decisions[longer_index] = True
            else:
                current_scores[longer_index] = skip_score
        decisions.append(current_decisions)
        previous_scores = current_scores

    positions: list[int] = []
    shorter_index = len(shorter_lines)
    longer_index = len(longer_lines)
    while shorter_index:
        if decisions[shorter_index - 1][longer_index]:
            positions.append(longer_index - 1)
            shorter_index -= 1
        longer_index -= 1
    positions.reverse()
    return tuple(positions)


def _block_display_cells(block: ContentBlock | None) -> tuple[str, ...]:
    """表行ブロックの表示専用セル文字列を返す。

    Args:
        block: 表示対象の表行ブロック。存在しない場合はNone。

    Returns:
        表示専用セル文字列。未設定の場合は比較用セル文字列。
    """
    if block is None:
        return ()
    return block.display_cells or block.cells or (block.text,)


def _block_cell_display_segments(
    block: ContentBlock | None,
) -> tuple[tuple[InlineDisplaySegment, ...], ...]:
    """表行ブロックのセル別表示セグメントを返す。

    Args:
        block: 表示対象の表行ブロック。存在しない場合はNone。

    Returns:
        セル別の表示セグメント列。
    """
    if block is None:
        return ()
    return block.cell_display_segments


def _block_cell_inline_comparison_segments(
    block: ContentBlock | None,
) -> tuple[tuple[InlineComparisonSegment, ...], ...]:
    """表行ブロックのセル別比較専用インラインセグメントを返す。

    Args:
        block: 表示対象の表行ブロック。存在しない場合はNone。

    Returns:
        セル別の比較専用インラインセグメント列。
    """
    if block is None:
        return ()
    return block.cell_inline_comparison_segments


def _block_cell_structure_metadata(
    block: ContentBlock | None,
) -> tuple[tuple[BlockStructureMetadata, ...], ...]:
    """表行ブロックのセル別構造メタデータを返す。

    Args:
        block: 表示対象の表行ブロック。存在しない場合はNone。

    Returns:
        セル別の正規化済み構造メタデータ列。
    """
    if block is None:
        return ()
    return block.cell_structure_metadata


def _reference_changes_for_aligned_block(
    block: _AlignedBlock,
) -> tuple[DetailReferenceChange, ...]:
    """対応付け済み本文ブロックから表示対象のリンク差分を作る。

    Args:
        block: 変更前後を対応付けた本文ブロック。

    Returns:
        変更属性、追加リンク、削除リンクだけを含む表示用差分。
    """
    old_references, new_references = _aligned_table_inline_references(block)
    changes: list[DetailReferenceChange] = []
    for old_reference, new_reference in _match_inline_references(
        old_references,
        new_references,
    ):
        attributes = _reference_attribute_changes(old_reference, new_reference)
        if old_reference is not None and new_reference is not None and not attributes:
            # 表示文字列だけの変更ではリンク属性差分を表示しない。
            continue
        status: ReferenceChangeStatus
        if old_reference is None:
            status = "added"
        elif new_reference is None:
            status = "deleted"
        else:
            status = "changed"
        reference = new_reference or old_reference
        if reference is None:
            continue
        changes.append(
            DetailReferenceChange(
                status=status,
                kind=reference.kind,
                label=reference.text or translate("（表示文字列なし）"),
                occurrence=_reference_occurrence(
                    old_reference,
                    new_reference,
                    old_references,
                    new_references,
                ),
                attributes=attributes,
                old_summary=_reference_summary(old_reference),
                new_summary=_reference_summary(new_reference),
                table_index=reference.table_index,
                row_index=reference.row_index,
                cell_index=reference.cell_index,
            )
        )
    return tuple(changes)


def _aligned_table_inline_references(
    block: _AlignedBlock,
) -> tuple[tuple[InlineReference, ...], tuple[InlineReference, ...]]:
    """表の列追加・削除後も同じセルのリンクを対応付けられる位置へ正規化する。

    Args:
        block: 変更前後を対応付けた本文ブロック。

    Returns:
        整列後セル位置を持つ変更前リンク列と変更後リンク列。
    """
    old_references = block.old_block.inline_references if block.old_block else ()
    new_references = block.new_block.inline_references if block.new_block else ()
    display_block = block.new_block or block.old_block
    if display_block is None or display_block.kind != "table_row":
        return old_references, new_references

    cell_indexes = _aligned_table_cell_indexes(
        _block_cells(block.old_block),
        _block_cells(block.new_block),
    )
    old_display_indexes = {
        old_index: display_index
        for display_index, (old_index, _new_index) in enumerate(cell_indexes)
        if old_index is not None
    }
    new_display_indexes = {
        new_index: display_index
        for display_index, (_old_index, new_index) in enumerate(cell_indexes)
        if new_index is not None
    }

    def align_reference(
        reference: InlineReference,
        display_indexes: dict[int, int],
    ) -> InlineReference:
        """リンクのセル番号を整列後の表示位置へ変換する。

        Args:
            reference: 変換する表セル内リンク。
            display_indexes: 元のセル番号から表示位置への対応。

        Returns:
            表示位置へ正規化したリンク。
        """
        if reference.cell_index is None:
            return reference
        display_index = display_indexes.get(reference.cell_index)
        if display_index is None or display_index == reference.cell_index:
            return reference
        return replace(reference, cell_index=display_index)

    return (
        tuple(
            align_reference(reference, old_display_indexes)
            for reference in old_references
        ),
        tuple(
            align_reference(reference, new_display_indexes)
            for reference in new_references
        ),
    )


def _match_inline_references(
    old_references: Sequence[InlineReference],
    new_references: Sequence[InlineReference],
) -> tuple[tuple[InlineReference | None, InlineReference | None], ...]:
    """リンクを同じ親ブロック、表セル内で決定的に対応付ける。

    Args:
        old_references: 変更前リンク列。
        new_references: 変更後リンク列。

    Returns:
        変更前後リンクの対応。未対応要素は片側をNoneにする。
    """
    contexts: list[tuple[int | None, int | None, int | None]] = []
    for reference in (*old_references, *new_references):
        context = _reference_context(reference)
        if context not in contexts:
            contexts.append(context)

    pairs: list[tuple[InlineReference | None, InlineReference | None]] = []
    for context in contexts:
        old_context = tuple(
            reference
            for reference in old_references
            if _reference_context(reference) == context
        )
        new_context = tuple(
            reference
            for reference in new_references
            if _reference_context(reference) == context
        )
        pairs.extend(_match_reference_context(old_context, new_context))
    return tuple(pairs)


def _match_reference_context(
    old_references: Sequence[InlineReference],
    new_references: Sequence[InlineReference],
) -> tuple[tuple[InlineReference | None, InlineReference | None], ...]:
    """同じ親または表セル内のリンクを段階的に対応付ける。

    Args:
        old_references: 同じ表示コンテキストの変更前リンク列。
        new_references: 同じ表示コンテキストの変更後リンク列。

    Returns:
        HTML出現順を基準に並べたリンク対応。
    """
    old_values = tuple(old_references)
    new_values = tuple(new_references)
    unmatched_old = list(range(len(old_values)))
    unmatched_new = list(range(len(new_values)))
    matched: list[tuple[int, int]] = []

    def match_by(key_name: Literal["exact", "text", "href"]) -> None:
        """未対応リンクを指定キーと出現順で対応付ける。"""
        for old_index in tuple(unmatched_old):
            old_reference = old_values[old_index]
            for new_index in tuple(unmatched_new):
                new_reference = new_values[new_index]
                if _reference_match_key(
                    old_reference, key_name
                ) != _reference_match_key(
                    new_reference,
                    key_name,
                ):
                    continue
                matched.append((old_index, new_index))
                unmatched_old.remove(old_index)
                unmatched_new.remove(new_index)
                break

    match_by("exact")
    match_by("text")
    match_by("href")
    if len(unmatched_old) == 1 and len(unmatched_new) == 1:
        old_index = unmatched_old[0]
        new_index = unmatched_new[0]
        if old_values[old_index].kind == new_values[new_index].kind:
            matched.append((old_index, new_index))
            unmatched_old.clear()
            unmatched_new.clear()

    ordered_matches = sorted(matched)
    if any(
        current[1] >= following[1]
        for current, following in zip(ordered_matches, ordered_matches[1:])
    ):
        # 移動検出は行わず、並べ替えがあれば安全側で全件を削除・追加にする。
        return tuple(
            [(reference, None) for reference in old_values]
            + [(None, reference) for reference in new_values]
        )

    pair_by_old = {old_index: new_index for old_index, new_index in matched}
    pairs: list[tuple[InlineReference | None, InlineReference | None]] = []
    for old_index, old_reference in enumerate(old_values):
        new_index = pair_by_old.get(old_index)
        if new_index is None:
            pairs.append((old_reference, None))
            continue
        pairs.append((old_reference, new_values[new_index]))
    pairs.extend((None, new_values[index]) for index in unmatched_new)
    return tuple(pairs)


def _reference_match_key(
    reference: InlineReference,
    key_name: Literal["exact", "text", "href"],
) -> object:
    """リンク対応付けの段階別キーを返す。

    Args:
        reference: キーを作るリンク。
        key_name: 完全一致、表示文字列一致、href一致の区分。

    Returns:
        リンク種別を含む段階別の比較キー。
    """
    if key_name == "text":
        return reference.kind, reference.text
    if key_name == "href":
        return reference.kind, reference.href
    return (
        reference.kind,
        reference.text,
        *(getattr(reference, name) for name in REFERENCE_DIFF_ATTRIBUTES),
    )


def _reference_context(
    reference: InlineReference,
) -> tuple[int | None, int | None, int | None]:
    """リンク対応付けを親ブロック内の同じ表セルへ限定するキーを返す。

    Args:
        reference: 表示用リンク情報。

    Returns:
        表外ではすべてNone、表内ではセル番号だけを持つキー。
    """
    if reference.cell_index is None:
        return None, None, None
    # この関数は対応付け済みの同一ContentBlock内で呼ばれるため、表と行の
    # 絶対位置が挿入行でずれても、同じ列のセル同士を比較できるようにする。
    return None, None, reference.cell_index


def _reference_attribute_changes(
    old_reference: InlineReference | None,
    new_reference: InlineReference | None,
) -> tuple[DetailReferenceAttributeChange, ...]:
    """変更されたリンク属性だけを抽出する。

    Args:
        old_reference: 変更前リンク。追加の場合はNone。
        new_reference: 変更後リンク。削除の場合はNone。

    Returns:
        値が異なる属性だけの変更前後。
    """
    changes: list[DetailReferenceAttributeChange] = []
    for name in REFERENCE_DIFF_ATTRIBUTES:
        old_value = getattr(old_reference, name) if old_reference else None
        new_value = getattr(new_reference, name) if new_reference else None
        if old_value == new_value:
            continue
        changes.append(
            DetailReferenceAttributeChange(
                name=name,
                old_value=old_value,
                new_value=new_value,
            )
        )
    return tuple(changes)


def _reference_occurrence(
    old_reference: InlineReference | None,
    new_reference: InlineReference | None,
    old_references: Sequence[InlineReference],
    new_references: Sequence[InlineReference],
) -> int | None:
    """同じ表示文字列が重複する場合だけ1始まり出現番号を返す。

    Args:
        old_reference: 変更前リンク。追加の場合はNone。
        new_reference: 変更後リンク。削除の場合はNone。
        old_references: 親ブロック内の変更前リンク列。
        new_references: 親ブロック内の変更後リンク列。

    Returns:
        重複表示文字列の出現番号。重複がない場合はNone。
    """
    reference = new_reference or old_reference
    if reference is None:
        return None
    context = _reference_context(reference)
    old_matches = tuple(
        value
        for value in old_references
        if value.text == reference.text and _reference_context(value) == context
    )
    new_matches = tuple(
        value
        for value in new_references
        if value.text == reference.text and _reference_context(value) == context
    )
    if max(len(old_matches), len(new_matches)) <= 1:
        return None
    side_matches = new_matches if new_reference is not None else old_matches
    side_reference = new_reference or old_reference
    return (
        side_matches.index(side_reference) + 1
        if side_reference in side_matches
        else None
    )


def _reference_summary(reference: InlineReference | None) -> str | None:
    """折りたたみ技術詳細用の完全なリンク属性サマリーを作る。

    Args:
        reference: 表示対象リンク。存在しない側はNone。

    Returns:
        `[link ...]`または`[attachment ...]`形式の文字列。
    """
    if reference is None:
        return None
    fragments: list[str] = []
    if reference.text:
        fragments.append(f'text="{_reference_summary_value(reference.text)}"')
    for name in REFERENCE_DIFF_ATTRIBUTES:
        value = getattr(reference, name)
        if value is None:
            continue
        fragments.append(f'{name}="{_reference_summary_value(value)}"')
    suffix = f" {' '.join(fragments)}" if fragments else ""
    return f"[{reference.kind}{suffix}]"


def _reference_summary_value(value: str) -> str:
    """技術詳細の属性値を比較用サマリーと同じ規則で正規化する。

    Args:
        value: 正規化する属性値。

    Returns:
        空白、バックスラッシュ、二重引用符を正規化した文字列。
    """
    return " ".join(value.split()).replace("\\", "\\\\").replace('"', '\\"')


def _detail_asset_preview(
    block: ContentBlock,
    side: Literal["old", "new"],
    page_path: str,
    state: ReviewState,
) -> DetailAssetPreview | None:
    """本文ブロックから画像プレビュー情報を作る。

    Args:
        block: 抽出済み本文ブロック。
        side: 変更前または変更後の表示側。
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。

    Returns:
        画像プレビュー情報。画像assetでない場合はNone。
    """
    if block.kind != "asset" or block.asset_kind != "image":
        return None

    source = block.asset_src or ""
    alt = block.asset_alt or ""
    title = block.asset_title or ""
    caption = block.asset_caption or ""
    try:
        image_path = _resolve_image_preview_path(
            site_root=state.old_site if side == "old" else state.new_site,
            page_path=page_path,
            source=source,
        )
    except ValueError as exc:
        return DetailAssetPreview(
            kind="image",
            source=source,
            alt=alt,
            title=title,
            caption=caption,
            binary_sha256=block.asset_binary_sha256,
            binary_size=block.asset_binary_size,
            reason=str(exc),
            side=side,
        )

    return DetailAssetPreview(
        kind="image",
        source=source,
        alt=alt,
        title=title,
        caption=caption,
        url=_original_page_url(side, image_path, state),
        binary_sha256=block.asset_binary_sha256,
        binary_size=block.asset_binary_size,
        side=side,
    )


def _resolve_image_preview_path(
    *,
    site_root: Path | None,
    page_path: str,
    source: str,
) -> str:
    """画像プレビュー用のサイトルート相対パスを安全に解決する。

    Args:
        site_root: old-siteまたはnew-siteのルートフォルダー。
        page_path: old/newサイトからのページ相対パス。
        source: HTMLの画像参照値。

    Raises:
        ValueError: ローカルサイト配下の画像として安全に解決できない場合。

    Returns:
        サイトルートからの正規化済み相対パス。
    """
    if site_root is None:
        raise ValueError(translate("サイトルートが未指定である"))
    if not source.strip():
        raise ValueError(translate("画像srcが空である"))

    split_source = urlsplit(source)
    if split_source.scheme or split_source.netloc:
        raise ValueError(translate("外部画像はプレビュー対象外である"))

    decoded_path = unquote(split_source.path)
    if not decoded_path.strip():
        raise ValueError(translate("画像srcが空である"))

    source_path = Path(decoded_path)
    if source_path.is_absolute():
        relative_path = Path(*source_path.parts[1:])
    else:
        relative_path = Path(page_path).parent / source_path

    if relative_path.suffix.lower() not in IMAGE_PREVIEW_SUFFIXES:
        raise ValueError(translate("プレビュー対象外の画像形式である"))

    root = site_root.resolve()
    resolved_path = (root / relative_path).resolve()
    try:
        safe_relative_path = resolved_path.relative_to(root)
    except ValueError as exc:
        raise ValueError(translate("ローカルサイト配下の画像ではない")) from exc

    if not resolved_path.is_file():
        raise ValueError(translate("画像ファイルが見つからない"))

    return safe_relative_path.as_posix()


def _is_inline_diff_text_pair(
    old_block: ContentBlock,
    new_block: ContentBlock,
) -> bool:
    """通常文章として細粒度差分を表示できるブロック対か判定する。

    Args:
        old_block: 変更前の本文ブロック。
        new_block: 変更後の本文ブロック。

    Returns:
        見出し、段落、リスト項目同士の比較であればTrue。
    """
    return (
        old_block.kind in INLINE_DIFF_BLOCK_KINDS
        and new_block.kind in INLINE_DIFF_BLOCK_KINDS
    )


def _inline_token_operations(
    old_text: str, new_text: str
) -> Iterator[tuple[str, tuple[str, ...], tuple[str, ...]]]:
    """現行の空白区切りによる比較区間を返す。

    Args:
        old_text: 変更前の本文。
        new_text: 変更後の本文。
    """
    old_tokens = _inline_diff_tokens(old_text)
    new_tokens = _inline_diff_tokens(new_text)
    matcher = SequenceMatcher(a=old_tokens, b=new_tokens, autojunk=False)
    for tag, a1, a2, b1, b2 in matcher.get_opcodes():
        yield tag, old_tokens[a1:a2], new_tokens[b1:b2]


def _text_diff_segments(
    old_text: str,
    new_text: str,
    side: Literal["old", "new"],
    word_diffs: WordDiffs | None = None,
) -> tuple[DetailTextSegment, ...]:
    """変更前後テキストから表示側の細粒度差分セグメントを作る。

    Args:
        old_text: 変更前テキスト。
        new_text: 変更後テキスト。
        side: 変更前または変更後の表示側。
        word_diffs: βの表示用比較結果。未指定なら標準の表示を返す。
    """
    segments: list[DetailTextSegment] = []
    for tag, before, after in _inline_token_operations(old_text, new_text):
        if tag == "replace" and _uses_japanese_character_diff(before, after):
            region = ("".join(before), "".join(after))
            if word_diffs is None or region in word_diffs:
                word_operations = (
                    word_diffs.get(region) if word_diffs is not None else None
                )
                if word_operations is None:
                    _append_character_diff_segments(segments, *region, side)
                else:
                    for operation, old_word, new_word in word_operations:
                        _append_inline_operation(
                            segments, operation, (old_word,), (new_word,), side
                        )
                continue
        _append_inline_operation(segments, tag, before, after, side)

    if any(segment.status != "unchanged" for segment in segments):
        return tuple(segments)
    return ()


def _append_inline_operation(
    segments: list[DetailTextSegment],
    tag: str,
    before: Sequence[str],
    after: Sequence[str],
    side: Literal["old", "new"],
) -> None:
    """比較区間を表示側の強調セグメントとして追加する。

    Args:
        segments: 表示用の追加先。
        tag: 比較区間の種類。
        before: 変更前の区間。
        after: 変更後の区間。
        side: 変更前または変更後の表示側。
    """
    if tag == "equal":
        _append_text_segment(segments, before, "unchanged")
    elif side == "old" and tag in {"delete", "replace"}:
        _append_text_segment(segments, before, "deleted")
    elif side == "new" and tag in {"insert", "replace"}:
        _append_text_segment(segments, after, "added")


def _inline_diff_tokens(text: str) -> tuple[str, ...]:
    """細粒度差分に使うテキストトークンへ分割する。

    Args:
        text: 分割対象の本文テキスト。

    Returns:
        空白を保持した語句または短いテキスト片の列。
    """
    return tuple(match.group(0) for match in INLINE_DIFF_TOKEN_PATTERN.finditer(text))


def _uses_japanese_character_diff(
    old_tokens: Sequence[str],
    new_tokens: Sequence[str],
) -> bool:
    """置換区間へ日本語の文字単位フォールバックを適用するか判定する。

    Args:
        old_tokens: 空白ベース比較で置換された変更前トークン列。
        new_tokens: 空白ベース比較で置換された変更後トークン列。

    Returns:
        両側が空白なしの日本語本文であり、URL形式でなければTrue。
    """
    old_text = "".join(old_tokens)
    new_text = "".join(new_tokens)
    if not old_text or not new_text:
        return False
    if any(character.isspace() for character in old_text + new_text):
        return False
    if URL_LIKE_TEXT_PATTERN.search(old_text) or URL_LIKE_TEXT_PATTERN.search(new_text):
        return False
    return bool(
        JAPANESE_CHARACTER_PATTERN.search(old_text)
        and JAPANESE_CHARACTER_PATTERN.search(new_text)
    )


def _append_character_diff_segments(
    segments: list[DetailTextSegment],
    old_text: str,
    new_text: str,
    side: Literal["old", "new"],
) -> None:
    """日本語の置換区間を文字単位で再比較して表示セグメントへ追加する。

    Args:
        segments: 追加先の細粒度差分セグメント列。
        old_text: 空白を含まない変更前の置換文字列。
        new_text: 空白を含まない変更後の置換文字列。
        side: 変更前または変更後の表示側。
    """
    matcher = SequenceMatcher(a=old_text, b=new_text, autojunk=False)
    for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if tag == "equal":
            _append_text_segment(
                segments,
                (old_text[old_start:old_end],),
                "unchanged",
            )
            continue
        if side == "old" and tag in {"delete", "replace"}:
            _append_text_segment(
                segments,
                (old_text[old_start:old_end],),
                "deleted",
            )
        if side == "new" and tag in {"insert", "replace"}:
            _append_text_segment(
                segments,
                (new_text[new_start:new_end],),
                "added",
            )


def _append_text_segment(
    segments: list[DetailTextSegment],
    tokens: Sequence[str],
    status: InlineDiffStatus,
) -> None:
    """隣接する同種セグメントをまとめて追加する。

    Args:
        segments: 追加先の細粒度差分セグメント列。
        tokens: セグメントに含めるトークン列。
        status: セグメントの差分状態。
    """
    text = "".join(tokens)
    if not text:
        return
    if segments and segments[-1].status == status:
        previous = segments[-1]
        segments[-1] = DetailTextSegment(
            text=previous.text + text,
            status=status,
        )
        return
    segments.append(DetailTextSegment(text=text, status=status))


def _detail_table(
    blocks: Sequence[_AlignedBlock],
    review_settings: ReviewSettings = ReviewSettings(),
    *,
    file_path: str = "",
) -> DetailTable:
    """連続する表行の表示情報を作る。

    Args:
        blocks: 連続する表行の表示用差分列。
        review_settings: 表示に適用する差分検出設定。
        file_path: 差分位置へ表示するサイトまたはGitの相対パス。

    Returns:
        表全体の表示情報。
    """
    visible_changes: list[DetailReferenceChange] = []
    technical_changes: list[DetailReferenceChange] = []
    if review_settings.detect_link_attribute_changes:
        for block in blocks:
            changes = _reference_changes_for_aligned_block(block)
            if block.status == "changed":
                visible_changes.extend(changes)
            else:
                technical_changes.extend(changes)
    return DetailTable(
        status=_combined_status(block.status for block in blocks),
        rows=tuple(
            _detail_table_row(block, review_settings, file_path=file_path)
            for block in blocks
        ),
        diff_blocks=_table_diff_blocks(blocks),
        location=_detail_document_location(blocks, file_path) if file_path else None,
        title=_detail_table_title(blocks),
        reference_changes=tuple(visible_changes),
        technical_reference_changes=tuple(technical_changes),
        old_image_dependencies=tuple(
            _detail_image_dependency(dependency)
            for block in blocks
            if block.old_block is not None
            for dependency in block.old_block.image_dependencies
        ),
        new_image_dependencies=tuple(
            _detail_image_dependency(dependency)
            for block in blocks
            if block.new_block is not None
            for dependency in block.new_block.image_dependencies
        ),
        structure_changes=_detail_structure_changes(blocks),
    )


def _detail_table_row(
    block: _AlignedBlock,
    review_settings: ReviewSettings = ReviewSettings(),
    *,
    file_path: str = "",
) -> DetailTableRow:
    """表行の表示情報を作る。

    Args:
        block: 表行の表示用差分。
        review_settings: 表示に適用する差分検出設定。
        file_path: 差分位置へ表示するサイトまたはGitの相対パス。

    Returns:
        表行の表示情報。
    """
    return DetailTableRow(
        cells=_detail_table_cells(block, review_settings),
        status=_detail_table_row_status(block, review_settings),
        block_id=block.block_id,
        location=(
            _detail_document_location((block,), file_path)
            if file_path and block.block_id is not None
            else None
        ),
    )


def _detail_table_row_status(
    block: _AlignedBlock,
    review_settings: ReviewSettings = ReviewSettings(),
) -> DiffStatus:
    """表全体の構造変更だけでは個別行を連鎖強調しない状態を返す。

    Args:
        block: 表行の表示用差分。
        review_settings: 表示に適用する差分検出設定。

    Returns:
        有効設定を適用した本文・インライン意味・セル構造・画像依存が同じ場合は
        unchanged、それ以外は元の差分状態。
    """
    old_block = block.old_block
    new_block = block.new_block
    if (
        block.status == "changed"
        and old_block is not None
        and new_block is not None
        and old_block.kind == "table_row"
        and new_block.kind == "table_row"
        and _block_review_text(old_block, review_settings)
        == _block_review_text(new_block, review_settings)
        and _review_inline_comparison_segments(
            old_block.inline_comparison_segments,
            review_settings,
        )
        == _review_inline_comparison_segments(
            new_block.inline_comparison_segments,
            review_settings,
        )
        and old_block.cell_structure_metadata == new_block.cell_structure_metadata
        and old_block.image_dependencies == new_block.image_dependencies
    ):
        return "unchanged"
    return block.status


def _detail_table_cells(
    block: _AlignedBlock,
    review_settings: ReviewSettings = ReviewSettings(),
) -> tuple[DetailTableCell, ...]:
    """表行に含まれるセルの表示情報を作る。

    Args:
        block: 表行の表示用差分。
        review_settings: 表示に適用する差分検出設定。

    Returns:
        表セルの表示情報。
    """
    return tuple(
        cell for _, _, cell in _aligned_detail_table_cells(block, review_settings)
    )


def _aligned_detail_table_cells(
    block: _AlignedBlock,
    review_settings: ReviewSettings = ReviewSettings(),
) -> tuple[tuple[int | None, int | None, DetailTableCell], ...]:
    """表セルの元インデックスと表示状態を同じ整列結果から作る。

    Args:
        block: 表行の表示用差分。
        review_settings: 表示に適用する差分検出設定。

    Returns:
        変更前セル番号、変更後セル番号、表示用セルの組。
    """
    old_cells = _block_review_cells(block.old_block, review_settings)
    new_cells = _block_review_cells(block.new_block, review_settings)
    old_display_cells = _block_display_cells(block.old_block)
    new_display_cells = _block_display_cells(block.new_block)
    old_cell_segments = _block_cell_display_segments(block.old_block)
    new_cell_segments = _block_cell_display_segments(block.new_block)
    old_cell_comparison_segments = tuple(
        _review_inline_comparison_segments(segments, review_settings)
        for segments in _block_cell_inline_comparison_segments(block.old_block)
    )
    new_cell_comparison_segments = tuple(
        _review_inline_comparison_segments(segments, review_settings)
        for segments in _block_cell_inline_comparison_segments(block.new_block)
    )
    old_cell_structure_metadata = _block_cell_structure_metadata(block.old_block)
    new_cell_structure_metadata = _block_cell_structure_metadata(block.new_block)
    old_roles = _block_cell_roles(block.old_block, len(old_cells))
    new_roles = _block_cell_roles(block.new_block, len(new_cells))
    cells: list[tuple[int | None, int | None, DetailTableCell]] = []
    for old_index, new_index in _aligned_table_cell_indexes(old_cells, new_cells):
        old_text = old_cells[old_index] if old_index is not None else None
        new_text = new_cells[new_index] if new_index is not None else None
        old_display_text = (
            old_display_cells[old_index]
            if old_index is not None and old_index < len(old_display_cells)
            else None
        )
        new_display_text = (
            new_display_cells[new_index]
            if new_index is not None and new_index < len(new_display_cells)
            else None
        )
        old_segments = (
            old_cell_segments[old_index]
            if old_index is not None and old_index < len(old_cell_segments)
            else ()
        )
        new_segments = (
            new_cell_segments[new_index]
            if new_index is not None and new_index < len(new_cell_segments)
            else ()
        )
        old_comparison_segments = (
            old_cell_comparison_segments[old_index]
            if old_index is not None and old_index < len(old_cell_comparison_segments)
            else ()
        )
        new_comparison_segments = (
            new_cell_comparison_segments[new_index]
            if new_index is not None and new_index < len(new_cell_comparison_segments)
            else ()
        )
        old_structure_metadata = (
            old_cell_structure_metadata[old_index]
            if old_index is not None and old_index < len(old_cell_structure_metadata)
            else ()
        )
        new_structure_metadata = (
            new_cell_structure_metadata[new_index]
            if new_index is not None and new_index < len(new_cell_structure_metadata)
            else ()
        )
        role = _cell_role(
            old_index,
            new_index,
            old_roles,
            new_roles,
        )
        cells.append(
            (
                old_index,
                new_index,
                _detail_table_cell(
                    old_text,
                    new_text,
                    old_display_text,
                    new_display_text,
                    role,
                    old_segments=old_segments,
                    new_segments=new_segments,
                    old_comparison_segments=old_comparison_segments,
                    new_comparison_segments=new_comparison_segments,
                    old_structure_metadata=old_structure_metadata,
                    new_structure_metadata=new_structure_metadata,
                ),
            )
        )
    return tuple(cells)


def _aligned_table_cell_indexes(
    old_cells: Sequence[str],
    new_cells: Sequence[str],
) -> tuple[tuple[int | None, int | None], ...]:
    """変更前後の表セルを完全一致セルを基準に整列する。

    Args:
        old_cells: 変更前の比較用セル文字列。
        new_cells: 変更後の比較用セル文字列。

    Returns:
        表示順に並べた変更前セル番号と変更後セル番号の組。
    """
    matcher = SequenceMatcher(a=old_cells, b=new_cells, autojunk=False)
    aligned: list[tuple[int | None, int | None]] = []
    for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if tag == "equal":
            aligned.extend(
                zip(
                    range(old_start, old_end),
                    range(new_start, new_end),
                    strict=True,
                )
            )
            continue
        if tag == "delete":
            aligned.extend((index, None) for index in range(old_start, old_end))
            continue
        if tag == "insert":
            aligned.extend((None, index) for index in range(new_start, new_end))
            continue

        pair_count = min(old_end - old_start, new_end - new_start)
        aligned.extend(
            (old_start + offset, new_start + offset) for offset in range(pair_count)
        )
        aligned.extend(
            (index, None) for index in range(old_start + pair_count, old_end)
        )
        aligned.extend(
            (None, index) for index in range(new_start + pair_count, new_end)
        )
    return tuple(aligned)


def _detail_table_cell(
    old_text: str | None,
    new_text: str | None,
    old_display_text: str | None,
    new_display_text: str | None,
    role: TableCellRole,
    *,
    old_segments: Sequence[InlineDisplaySegment] = (),
    new_segments: Sequence[InlineDisplaySegment] = (),
    old_comparison_segments: Sequence[InlineComparisonSegment] = (),
    new_comparison_segments: Sequence[InlineComparisonSegment] = (),
    old_structure_metadata: Sequence[BlockStructureMetadata] = (),
    new_structure_metadata: Sequence[BlockStructureMetadata] = (),
) -> DetailTableCell:
    """表セルの差分表示情報を作る。

    Args:
        old_text: 変更前セル文字列。
        new_text: 変更後セル文字列。
        old_display_text: 変更前セルの自然な表示文字列。
        new_display_text: 変更後セルの自然な表示文字列。
        role: セルの見出し/データ区分。
        old_segments: 変更前セルの表示セグメント。
        new_segments: 変更後セルの表示セグメント。
        old_comparison_segments: 変更前セルの比較専用インラインセグメント。
        new_comparison_segments: 変更後セルの比較専用インラインセグメント。
        old_structure_metadata: 変更前セルの比較用構造メタデータ。
        new_structure_metadata: 変更後セルの比較用構造メタデータ。

    Returns:
        表セルの表示情報。
    """
    if old_text is None and new_text is not None:
        return DetailTableCell(
            text=new_display_text or "",
            role=role,
            status="added",
            segments=tuple(new_segments),
        )
    if new_text is None and old_text is not None:
        return DetailTableCell(
            text=old_display_text or "",
            role=role,
            status="deleted",
            segments=tuple(old_segments),
        )
    structure_changes = _structure_metadata_changes(
        old_structure_metadata,
        new_structure_metadata,
    )
    if (
        old_text != new_text
        or tuple(old_comparison_segments) != tuple(new_comparison_segments)
        or structure_changes
    ):
        if old_display_text == new_display_text and tuple(old_segments) == tuple(
            new_segments
        ):
            return DetailTableCell(
                text=new_display_text or old_display_text or "",
                role=role,
                status="changed",
                segments=tuple(new_segments or old_segments),
                structure_changes=structure_changes,
            )
        return DetailTableCell(
            text=new_display_text or "",
            role=role,
            status="changed",
            old_text=old_display_text,
            new_text=new_display_text,
            old_segments=tuple(old_segments),
            new_segments=tuple(new_segments),
            structure_changes=structure_changes,
        )
    return DetailTableCell(
        text=new_display_text or old_display_text or "",
        role=role,
        status="unchanged",
        segments=tuple(new_segments or old_segments),
    )


def _table_diff_blocks(blocks: Sequence[_AlignedBlock]) -> tuple[DiffBlock, ...]:
    """表差分内のコメント紐付け対象差分ブロックを作る。

    Args:
        blocks: 連続する表行の表示用差分列。

    Returns:
        変更がある表行に対応する差分ブロック列。
    """
    grouped: dict[str, list[_AlignedBlock]] = {}
    for block in blocks:
        if block.status == "unchanged" or block.block_id is None:
            continue
        grouped.setdefault(block.block_id, []).append(block)

    return tuple(
        DiffBlock(
            block_id=block_id,
            status=_combined_status(block.status for block in block_group),
            old_blocks=tuple(
                block.old_block for block in block_group if block.old_block
            ),
            new_blocks=tuple(
                block.new_block for block in block_group if block.new_block
            ),
        )
        for block_id, block_group in grouped.items()
    )


def _combined_status(statuses: Iterable[DiffStatus]) -> DiffStatus:
    """複数の差分状態を表示用の代表状態へまとめる。

    Args:
        statuses: 差分状態列。

    Returns:
        代表差分状態。
    """
    status_set = set(statuses)
    if "changed" in status_set or {"added", "deleted"} <= status_set:
        return "changed"
    if "added" in status_set:
        return "added"
    if "deleted" in status_set:
        return "deleted"
    return "unchanged"


def _block_cells(block: ContentBlock | None) -> tuple[str, ...]:
    """表行ブロックからセル文字列を取得する。

    Args:
        block: 表行ブロック。

    Returns:
        セル文字列列。
    """
    if block is None:
        return ()
    return block.cells or (block.text,)


def _block_review_text(
    block: ContentBlock,
    review_settings: ReviewSettings,
) -> str:
    """リンクの有無・リンク先・属性の検出設定を適用した文字列を返す。

    Args:
        block: 比較対象の本文ブロック。
        review_settings: 表示に適用する差分検出設定。

    Returns:
        リンク情報を含む正規文字列、またはリンク情報を除いた意味文字列。
    """
    # 表示値を保持し、番号検出OFFの比較だけに中立本文を使う。
    if not review_settings.detect_heading_number_changes:
        block = without_heading_number(block)
    if (
        not review_settings.detect_link_attribute_changes
        and block.link_neutral_text is not None
    ):
        return block.link_neutral_text
    return block.text


def _block_review_cells(
    block: ContentBlock | None,
    review_settings: ReviewSettings,
) -> tuple[str, ...]:
    """リンクの有無・リンク先・属性の検出設定を適用した表セル文字列を返す。

    Args:
        block: 比較対象の表行ブロック。
        review_settings: 表示に適用する差分検出設定。

    Returns:
        検出設定に応じたセル比較文字列。
    """
    if block is None:
        return ()
    if not review_settings.detect_link_attribute_changes and block.link_neutral_cells:
        return block.link_neutral_cells
    return _block_cells(block)


def _review_inline_comparison_segments(
    segments: Sequence[InlineComparisonSegment],
    review_settings: ReviewSettings,
) -> tuple[InlineComparisonSegment, ...]:
    """リンク属性の検出設定をインライン比較列へ適用する。

    Args:
        segments: 正規差分用のインライン比較列。
        review_settings: 表示に適用する差分検出設定。

    Returns:
        リンク属性検出がOFFの場合はリンク境界を除いた比較列。
    """
    if review_settings.detect_link_attribute_changes:
        return tuple(segments)
    return tuple(
        segment
        for segment in segments
        if segment.kind not in {"reference_start", "reference_end"}
    )


def _block_cell_roles(
    block: ContentBlock | None, cell_count: int
) -> tuple[TableCellRole, ...]:
    """表行ブロックからセル区分を取得する。

    Args:
        block: 表行ブロック。
        cell_count: セル数。

    Returns:
        セルの見出し/データ区分。
    """
    if block is None:
        return ()
    if len(block.cell_roles) == cell_count:
        return block.cell_roles
    return tuple("data" for _ in range(cell_count))


def _cell_role(
    old_index: int | None,
    new_index: int | None,
    old_roles: Sequence[TableCellRole],
    new_roles: Sequence[TableCellRole],
) -> TableCellRole:
    """変更前後のセル区分から表示用セル区分を選ぶ。

    Args:
        old_index: 変更前セルのインデックス。追加セルではNone。
        new_index: 変更後セルのインデックス。削除セルではNone。
        old_roles: 変更前セル区分列。
        new_roles: 変更後セル区分列。

    Returns:
        表示用セル区分。
    """
    if new_index is not None and new_index < len(new_roles):
        return new_roles[new_index]
    if old_index is not None and old_index < len(old_roles):
        return old_roles[old_index]
    return "data"


def _is_table_aligned_block(block: _AlignedBlock) -> bool:
    """表示用差分が表行かどうかを判定する。

    Args:
        block: 表示用差分。

    Returns:
        変更前または変更後のブロックが表行の場合はTrue。
    """
    display_block = _display_block(block)
    return display_block is not None and display_block.kind == "table_row"


def _aligned_table_indexes(block: _AlignedBlock) -> tuple[int | None, int | None]:
    """表示用表行の変更前後table_indexを返す。

    Args:
        block: 表行の表示用差分。

    Returns:
        変更前と変更後のtable_index。該当側に表行がなければNone。
    """
    old_index = (
        block.old_block.table_index
        if block.old_block is not None and block.old_block.kind == "table_row"
        else None
    )
    new_index = (
        block.new_block.table_index
        if block.new_block is not None and block.new_block.kind == "table_row"
        else None
    )
    return old_index, new_index


def _detail_table_title(blocks: Sequence[_AlignedBlock]) -> str | None:
    """表示表の変更後を優先したタイトルを返す。

    Args:
        blocks: 同じ表示表に属する表行差分列。

    Returns:
        正規化済み表タイトル。タイトルがなければNone。
    """
    for side in ("new", "old"):
        for aligned in blocks:
            block = aligned.new_block if side == "new" else aligned.old_block
            if block is None:
                continue
            for metadata in block.structure_metadata:
                if metadata.key == "table_title":
                    return metadata.value
    return None


def _display_block(block: _AlignedBlock) -> ContentBlock | None:
    """表示の基準にする本文ブロックを取得する。

    Args:
        block: 表示用差分。

    Returns:
        変更後ブロックを優先し、なければ変更前ブロック。
    """
    return block.new_block or block.old_block


def _display_blocks(
    blocks: Sequence[_AlignedBlock],
    page_path: str,
    state: ReviewState,
) -> tuple[DetailContentBlock, ...]:
    """表示の基準にする本文ブロック列を取得する。

    Args:
        blocks: 表示用差分列。
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。

    Returns:
        変更後ブロックを優先した本文ブロック列。
    """
    display_blocks: list[DetailContentBlock] = []
    for block in blocks:
        display_block = _display_block(block)
        if display_block is not None:
            side: Literal["old", "new"] = "new" if block.new_block else "old"
            display_blocks.append(
                _detail_content_block(display_block, side, page_path, state)
            )
    return tuple(display_blocks)


def _blocks_from_path(
    path: Path | None,
    *,
    site_root: Path | None = None,
    page_path: str = "",
    fingerprint_cache: FileFingerprintCache | None = None,
    comparison_side: ComparisonSide | None = None,
) -> tuple[ContentBlock, ...]:
    """HTMLファイルを読み、本文ブロック列へ変換する。

    Args:
        path: HTMLファイルパス。Noneの場合は空ブロック列。
        site_root: old-siteまたはnew-siteのルートフォルダー。
        page_path: old/newサイトからのページ相対パス。
        fingerprint_cache: 画像ファイルハッシュを再利用するキャッシュ。
        comparison_side: ジョブ失敗時に表示する変更前または変更後。

    Returns:
        本文ブロック列。
    """
    if path is None:
        return ()
    with _comparison_operation(
        "file_io",
        N_("HTMLファイルの読み取り"),
        target_page=page_path,
        comparison_side=comparison_side,
    ):
        html = path.read_text(encoding="utf-8", errors="replace")
    with _comparison_operation(
        "html_extraction",
        N_("HTML本文の抽出"),
        target_page=page_path,
        comparison_side=comparison_side,
    ):
        blocks = extract_blocks(html)
    if site_root is None:
        return blocks
    active_cache = fingerprint_cache or FileFingerprintCache()
    with _comparison_operation(
        "image_inspection",
        N_("参照画像の確認"),
        target_page=page_path,
        comparison_side=comparison_side,
    ):
        return tuple(
            _with_image_binary_metadata(
                block,
                site_root=site_root,
                page_path=page_path,
                fingerprint_cache=active_cache,
            )
            for block in blocks
        )


def _with_image_binary_metadata(
    block: ContentBlock,
    *,
    site_root: Path,
    page_path: str,
    fingerprint_cache: FileFingerprintCache,
) -> ContentBlock:
    """本文ブロックの画像依存にファイル内容の比較用メタデータを付与する。

    Args:
        block: 抽出済み本文ブロック。
        site_root: old-siteまたはnew-siteのルートフォルダー。
        page_path: old/newサイトからのページ相対パス。
        fingerprint_cache: 画像ファイルハッシュを再利用するキャッシュ。

    Returns:
        画像バイナリメタデータを付与した本文ブロック。
    """
    if not block.image_dependencies:
        return block

    resolved_dependencies = tuple(
        _resolve_image_dependency(
            dependency,
            site_root=site_root,
            page_path=page_path,
            fingerprint_cache=fingerprint_cache,
        )
        for dependency in block.image_dependencies
    )
    updated_block = replace(block, image_dependencies=resolved_dependencies)
    if block.kind != "asset" or block.asset_kind != "image":
        return updated_block

    source = (block.asset_src or "").strip()
    primary_dependency = next(
        (
            dependency
            for dependency in resolved_dependencies
            if dependency.source == source and dependency.state == "present"
        ),
        None,
    )
    if primary_dependency is None:
        return updated_block

    binary_sha256 = primary_dependency.binary_sha256
    binary_size = primary_dependency.binary_size
    if binary_sha256 is None or binary_size is None:
        return updated_block

    # 主画像assetの比較テキストは既存の差分IDと詳細表示との互換性を維持する。
    comparison_text = (
        f'{block.text} binary_sha256="{binary_sha256}" ' f'binary_size="{binary_size}"'
    )
    return replace(
        updated_block,
        text=comparison_text,
        asset_binary_sha256=binary_sha256,
        asset_binary_size=binary_size,
    )


def _resolve_image_dependency(
    dependency: ImageDependency,
    *,
    site_root: Path,
    page_path: str,
    fingerprint_cache: FileFingerprintCache,
) -> ImageDependency:
    """画像参照を分類し、ローカルファイルのハッシュ情報を付与する。

    Args:
        dependency: 抽出直後の未解決画像依存。
        site_root: old-siteまたはnew-siteのルートフォルダー。
        page_path: old/newサイトからのページ相対パス。
        fingerprint_cache: ファイルハッシュを再利用するキャッシュ。

    Returns:
        参照状態と取得できたバイナリメタデータを持つ画像依存。
    """
    reference_kind = image_reference_kind(dependency.source)
    if reference_kind == "external":
        return replace(
            dependency,
            state="external",
            reason=N_("外部画像は内容比較対象外である"),
        )
    if reference_kind == "embedded":
        return replace(
            dependency,
            state="embedded",
            reason=N_("data URLはHTMLハッシュで比較する"),
        )

    try:
        image_path = resolve_local_image_path(
            site_root=site_root,
            page_path=page_path,
            source=dependency.source,
        )
        fingerprint = fingerprint_cache.fingerprint(image_path)
    except (OSError, ValueError) as exc:
        return replace(dependency, state="unavailable", reason=str(exc))

    if fingerprint.state == "missing":
        return replace(
            dependency,
            state="missing",
            reason=N_("画像ファイルが見つからない"),
        )
    return replace(
        dependency,
        state="present",
        binary_sha256=fingerprint.binary_sha256,
        binary_size=fingerprint.binary_size,
    )


def _image_binary_metadata(path: Path) -> tuple[str, int]:
    """画像ファイルのSHA-256とバイトサイズをストリーミング計算する。

    Args:
        path: 読み取る画像ファイルパス。

    Returns:
        SHA-256 hex文字列とバイトサイズ。
    """
    return fingerprint_file(path)


def _state_query(
    state: ReviewState,
    status_filter: PageStatusFilter | None = None,
    display_mode: DiffDisplayMode = DEFAULT_DIFF_DISPLAY_MODE,
    review_info: ReviewInfoVisibility = DEFAULT_REVIEW_INFO_VISIBILITY,
) -> str:
    """比較条件をURLクエリ文字列へ変換する。

    Args:
        state: 比較条件。
        status_filter: ページ一覧へ戻る際に維持する状態フィルター。
        display_mode: 差分詳細のchanged表示モード。
        review_info: 元画面の変更理由・コメント表示状態。

    Returns:
        URLエンコード済みのクエリ文字列。
    """
    return urlencode(
        _state_query_items(state, status_filter, display_mode, review_info)
    )


def _page_url(
    page_path: str,
    state: ReviewState,
    status_filter: PageStatusFilter | None = None,
    display_mode: DiffDisplayMode = DEFAULT_DIFF_DISPLAY_MODE,
    settings_override: PageReviewSettingsOverride | None = None,
    review_info: ReviewInfoVisibility = DEFAULT_REVIEW_INFO_VISIBILITY,
) -> str:
    """差分詳細画面のURLを生成する。

    Args:
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。
        status_filter: 詳細画面から戻る際に維持する状態フィルター。
        display_mode: changedブロックの表示モード。
        settings_override: このページだけの差分検出設定。
        review_info: 元画面の変更理由・コメント表示状態。

    Returns:
        差分詳細画面URL。
    """
    query_items = [
        ("page_path", page_path),
        *_state_query_items(state, status_filter, display_mode, review_info),
    ]
    query_items.extend(_page_review_settings_query_items(settings_override))
    query = urlencode(query_items)
    return f"/page?{query}"


def _navigation_return_fragment(value: str | None) -> str:
    """コメント保存後に復帰できる表示専用fragmentを検証する。

    Args:
        value: コメントフォームから受け取ったfragment名。

    Returns:
        安全な変更箇所アンカー名。形式が不正な場合は空文字列。
    """
    if value is None or re.fullmatch(r"diff-target-[1-9][0-9]*", value) is None:
        return ""
    return value


def _original_compare_url(
    page_path: str,
    state: ReviewState,
    status_filter: PageStatusFilter | None = None,
    display_mode: DiffDisplayMode = DEFAULT_DIFF_DISPLAY_MODE,
    settings_override: PageReviewSettingsOverride | None = None,
    review_info: ReviewInfoVisibility = DEFAULT_REVIEW_INFO_VISIBILITY,
) -> str:
    """元画面比較画面のURLを生成する。

    Args:
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。
        status_filter: 詳細画面から戻る際に維持する状態フィルター。
        display_mode: 差分詳細へ戻る際に維持する表示モード。
        settings_override: このページだけの差分検出設定。
        review_info: 変更理由・コメントの表示状態。

    Returns:
        元画面比較画面URL。
    """
    query_items = [
        ("page_path", page_path),
        *_state_query_items(state, status_filter, display_mode, review_info),
    ]
    query_items.extend(_page_review_settings_query_items(settings_override))
    query = urlencode(query_items)
    return f"/page/original-compare?{query}"


def _required_comment_form_value(form: dict[str, str], name: str) -> str:
    """コメント操作に必要な空でないフォーム値を返す。

    Args:
        form: URLエンコード済みフォームの値。
        name: 必須項目名。

    Raises:
        HTTPException: 項目が未指定または空の場合。

    Returns:
        検証済みのフォーム値。
    """
    value = form.get(name)
    if value is None or not value:
        raise HTTPException(
            status_code=400, detail=translate("%(name)sが必要です。", name=name)
        )
    return value


def _comment_for_mutation(
    repository: CommentRepository,
    comment_id: int,
    form: dict[str, str],
) -> Comment:
    """コメントが送信元のページと差分ブロックに属することを検証する。

    Args:
        repository: 選択中DBへ接続するコメントRepository。
        comment_id: 操作対象のcomments.id。
        form: ページと差分ブロックを含むフォーム値。

    Raises:
        HTTPException: 対象が存在しないか紐付けが一致しない場合。

    Returns:
        紐付けを検証済みのコメント。
    """
    page_path = _required_comment_form_value(form, "page_path")
    diff_block_id = _required_comment_form_value(form, "diff_block_id")
    try:
        comment = repository.get_comment(comment_id)
    except KeyError as exc:
        raise HTTPException(
            status_code=404, detail=translate("コメントが見つかりません。")
        ) from exc
    if comment.page_path != page_path or comment.diff_block_id != diff_block_id:
        raise HTTPException(
            status_code=409,
            detail=translate("コメントのページまたは差分ブロックが一致しません。"),
        )
    return comment


def _comment_return_url(
    form: dict[str, str], state: ReviewState, jobs: ComparisonJobManager
) -> str:
    """コメント操作前の画面状態を維持した復帰URLを生成する。

    Args:
        form: 表示状態と復帰先を含むフォーム値。
        state: 検証済みの比較状態。
        jobs: 保存済み結果の一覧を更新するためのジョブストア。

    Returns:
        安全なfragmentを必要に応じて含む復帰URL。
    """
    page_path = _required_comment_form_value(form, "page_path")
    status_filter = _page_status_filter(
        _split_status_filter_value(form.get("selected_statuses")),
        filter_applied=bool(form.get("status_filter_applied")),
    )
    display_mode = _diff_display_mode(form.get("display_mode"))
    review_info = _review_info_visibility(form.get("review_info"))
    settings_override = _page_review_settings_override(
        form.get("heading_anchor_detection"),
        form.get("link_attribute_detection"),
        form.get("heading_number_detection"),
    )
    state = replace(
        state,
        comparison_job=form.get("comparison_job") or None,
        japanese_inline_beta=form.get("japanese_inline") == "beta",
    )
    if payload := _matching_comparison_payload(jobs, state):
        # 詳細のファイル切り替えは保持結果を使い、一覧を開くとコメント件数を更新する。
        payload.request_list_refresh()
    if form.get("return_view") == "original_compare":
        return_url = _original_compare_url(
            page_path,
            state,
            status_filter,
            display_mode,
            settings_override,
            review_info,
        )
    else:
        return_url = _page_url(
            page_path,
            state,
            status_filter,
            display_mode,
            settings_override,
            review_info,
        )
    return_fragment = _navigation_return_fragment(form.get("return_fragment"))
    if return_fragment:
        # 差分詳細のコメント操作後は、対象領域を一度だけ再展開する。
        if form.get("return_view") != "original_compare":
            return_url += "&open_comments=1"
        return f"{return_url}#{return_fragment}"
    return return_url


def _page_review_settings_query_items(
    settings_override: PageReviewSettingsOverride | None,
) -> list[tuple[str, str]]:
    """ページ単位の上書きだけをURLクエリ項目へ変換する。

    Args:
        settings_override: ページ単位の差分検出設定。

    Returns:
        `inherit`以外の設定だけを含むクエリ項目列。
    """
    if settings_override is None:
        return []
    items: list[tuple[str, str]] = []
    if settings_override.heading_anchor_id != "inherit":
        items.append(("heading_anchor_detection", settings_override.heading_anchor_id))
    if settings_override.link_attributes != "inherit":
        items.append(("link_attribute_detection", settings_override.link_attributes))
    if settings_override.heading_numbers != "inherit":
        items.append(("heading_number_detection", settings_override.heading_numbers))
    return items


def _state_query_items(
    state: ReviewState,
    status_filter: PageStatusFilter | None = None,
    display_mode: DiffDisplayMode = DEFAULT_DIFF_DISPLAY_MODE,
    review_info: ReviewInfoVisibility = DEFAULT_REVIEW_INFO_VISIBILITY,
) -> list[tuple[str, str]]:
    """比較条件と状態フィルターをURLクエリ項目へ変換する。

    Args:
        state: 比較条件。
        status_filter: URLへ含める状態フィルター。
        display_mode: URLへ含めるchanged表示モード。
        review_info: URLへ含める変更理由・コメント表示状態。

    Returns:
        `urlencode`に渡すクエリ項目列。
    """
    if state.comparison_mode == "git_asciidoc":
        # 一時ディレクトリはURLへ出さず、ランダムなセッションIDからサーバー内で復元する。
        items = [
            ("comparison_mode", state.comparison_mode),
            ("adoc_file", str(state.adoc_file or "")),
            ("comparison_session", state.comparison_session or ""),
            ("db_path", str(state.db_path)),
            ("user", state.user),
        ]
    elif state.comparison_mode == "git_revisions":
        items = [
            ("comparison_mode", state.comparison_mode),
            ("git_repository", str(state.git_repository or "")),
            ("before_ref", state.before_ref or ""),
            ("after_ref", state.after_ref or ""),
            ("comparison_session", state.comparison_session or ""),
            ("db_path", str(state.db_path)),
            ("user", state.user),
        ]
    else:
        items = [
            ("old_site", str(state.old_site or "")),
            ("new_site", str(state.new_site or "")),
            ("db_path", str(state.db_path)),
            ("user", state.user),
        ]
    if status_filter is not None and (
        status_filter.applied or status_filter.statuses != DEFAULT_PAGE_STATUS_FILTER
    ):
        items.append(("status_filter_applied", "1"))
        items.extend(("status", status) for status in status_filter.statuses)
    # 既定の左右比較は省略し、利用者が選んだ統合表示だけを画面遷移へ引き継ぐ。
    if display_mode != DEFAULT_DIFF_DISPLAY_MODE:
        items.append(("display_mode", display_mode))
    # 既定の非表示は省略し、利用者が開いた変更理由・コメントだけを引き継ぐ。
    if review_info != DEFAULT_REVIEW_INFO_VISIBILITY:
        items.append(("review_info", review_info))
    # OSS復帰用の結果IDを詳細・元画面比較にも引き継ぐ。
    if state.comparison_job:
        items.append(("comparison_job", state.comparison_job))
    if state.japanese_inline_beta:
        items.append(("japanese_inline", "beta"))
    return items


def _original_page_url(
    side: Literal["old", "new"], page_path: str, state: ReviewState
) -> str:
    """オリジナルHTML表示用のURLを生成する。

    Args:
        side: 表示対象。変更前はold、変更後はnew。
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。

    Returns:
        オリジナルHTML表示URL。
    """
    if state.comparison_session:
        site_token = f"session-{state.comparison_session}"
    else:
        site_root = state.old_site if side == "old" else state.new_site
        site_token = _original_site_token(site_root)
    encoded_path = quote(page_path, safe="/")
    return f"/original/{side}/{site_token}/{encoded_path}"


def _original_overlay_url(
    side: Literal["old", "new"],
    page_path: str,
    state: ReviewState,
    settings_override: PageReviewSettingsOverride,
) -> str:
    """元画面比較iframe用の差分注釈付きHTML URLを生成する。

    Args:
        side: 表示対象。変更前はold、変更後はnew。
        page_path: old/newサイトからのページ相対パス。
        state: 比較条件。
        settings_override: このページだけの差分検出設定。

    Returns:
        既存元ファイルURLへ表示専用クエリを加えたURL。
    """
    query_items = [("diff_overlay", "1"), *_state_query_items(state)]
    query_items.extend(_page_review_settings_query_items(settings_override))
    return f"{_original_page_url(side, page_path, state)}?{urlencode(query_items)}"


def _original_diff_annotations(
    detail: PageDetail,
    side: Literal["old", "new"],
) -> tuple[SourceNodeDiffAnnotation | SourceNodeGapAnnotation, ...]:
    """有効な差分から片側の元DOM要素へ付ける注釈列を作る。

    Args:
        detail: 正規差分と有効設定を持つページ詳細。
        side: 注釈対象。変更前はold、変更後はnew。

    Returns:
        source node IDが一意に対応できる表示専用注釈列。
    """
    reviewed_blocks = _review_aligned_blocks(
        detail.diff_blocks,
        detail.effective_review_settings,
    )
    targets_by_block_id = {
        target.block_id: target for target in _original_diff_targets(detail)
    }
    target_indexes = {
        block_id: target.target_index
        for block_id, target in targets_by_block_id.items()
    }
    side_blocks = tuple(
        block.old_block if side == "old" else block.new_block
        for block in reviewed_blocks
    )
    block_ids_with_side_content = {
        block.block_id
        for block, source_block in zip(reviewed_blocks, side_blocks, strict=True)
        if block.block_id is not None and source_block is not None
    }

    annotations_by_source: dict[str, SourceNodeDiffAnnotation] = {}
    ambiguous_sources: set[str] = set()
    for block in reviewed_blocks:
        if block.status == "unchanged" or block.block_id is None:
            continue
        source_block = block.old_block if side == "old" else block.new_block
        if source_block is None or source_block.source_node_id is None:
            continue
        source_node_id = source_block.source_node_id
        is_table_row = source_block.kind == "table_row"
        annotation = SourceNodeDiffAnnotation(
            source_node_id=source_node_id,
            diff_block_id=block.block_id,
            status=(
                _detail_table_row_status(block, detail.effective_review_settings)
                if is_table_row
                else block.status
            ),
            target_index=target_indexes[block.block_id],
            inline_segments=tuple(
                SourceNodeTextDiffSegment(
                    text=segment.text,
                    status=segment.status,
                )
                for segment in _inline_diff_segments(
                    block,
                    side,
                    detail.effective_review_settings,
                    detail.japanese_word_diffs,
                )
            ),
            code_lines=tuple(
                SourceNodeCodeLine(
                    text=line.text,
                    line_number=line.line_number,
                    status=line.status,
                )
                for line in _code_line_diff(block, side)
                if line.line_number is not None and line.status != "placeholder"
            ),
            table_row_index=source_block.row_index if is_table_row else None,
            table_cells=(
                _original_table_cell_annotations(
                    block,
                    side,
                    detail.effective_review_settings,
                )
                if is_table_row
                else ()
            ),
            table_caption_status=(
                _original_table_caption_status(block, side) if is_table_row else None
            ),
            reasons=_original_diff_reasons(
                block,
                detail.effective_review_settings,
            ),
        )
        previous = annotations_by_source.get(source_node_id)
        if previous is not None and previous.diff_block_id != annotation.diff_block_id:
            # 同じ所有要素へ複数差分が集まる可視本文フォールバックでは、
            # 誤った個別リンクを作らずブロック単位表示へ安全にフォールバックする。
            ambiguous_sources.add(source_node_id)
            continue
        annotations_by_source[source_node_id] = annotation

    annotations: list[SourceNodeDiffAnnotation | SourceNodeGapAnnotation] = []
    emitted_sources: set[str] = set()
    emitted_gap_block_ids: set[str] = set()
    for index, (block, source_block) in enumerate(
        zip(reviewed_blocks, side_blocks, strict=True)
    ):
        if block.status == "unchanged" or block.block_id is None:
            continue
        if source_block is not None and source_block.source_node_id is not None:
            source_node_id = source_block.source_node_id
            if source_node_id in ambiguous_sources or source_node_id in emitted_sources:
                continue
            annotation = annotations_by_source.get(source_node_id)
            if annotation is not None:
                annotations.append(annotation)
                emitted_sources.add(source_node_id)
            continue
        if (
            block.block_id in block_ids_with_side_content
            or block.block_id in emitted_gap_block_ids
        ):
            continue
        target = targets_by_block_id[block.block_id]
        anchor_source_node_id, placement = _original_gap_anchor(
            side_blocks,
            index,
        )
        annotations.append(
            SourceNodeGapAnnotation(
                source_node_id=anchor_source_node_id,
                placement=placement,
                diff_block_id=block.block_id,
                status=target.status,
                target_index=target.target_index,
                reasons=_original_diff_reasons(
                    block,
                    detail.effective_review_settings,
                ),
            )
        )
        emitted_gap_block_ids.add(block.block_id)
    return tuple(annotations)


def _original_gap_anchor(
    side_blocks: tuple[ContentBlock | None, ...],
    missing_index: int,
) -> tuple[str | None, Literal["before", "after"]]:
    """片側に存在しない差分を示す隣接ブロック境界を返す。

    Args:
        side_blocks: 整列済み差分の対象側本文ブロック列。
        missing_index: 対象側本文が存在しない整列位置。

    Returns:
        次の実在ブロック手前、文末では直前ブロック直後を示すsource node IDと方向。
        対応可能な本文がない場合は文書先頭を示すNoneとbefore。
    """
    for source_block in side_blocks[missing_index + 1 :]:
        if source_block is not None and source_block.source_node_id is not None:
            return source_block.source_node_id, "before"
    for source_block in reversed(side_blocks[:missing_index]):
        if source_block is not None and source_block.source_node_id is not None:
            return source_block.source_node_id, "after"
    return None, "before"


def _original_diff_targets(detail: PageDetail) -> tuple[OriginalDiffTarget, ...]:
    """有効な正規差分IDを元画面の表示順へ重複なく変換する。

    Args:
        detail: 正規差分、コメント、有効設定を持つページ詳細。

    Returns:
        iframe注釈と同じ1始まり番号を持つナビゲーション対象列。
    """
    canonical_statuses: dict[str, DiffStatus] = {
        block.block_id: block.status
        for block in detail.diff_blocks
        if block.status != "unchanged" and block.block_id is not None
    }
    aligned_blocks = _review_aligned_blocks(
        detail.diff_blocks,
        detail.effective_review_settings,
    )
    blocks_by_id: dict[str, list[_AlignedBlock]] = {}
    for aligned in aligned_blocks:
        if aligned.block_id is not None:
            blocks_by_id.setdefault(aligned.block_id, []).append(aligned)
    targets: list[OriginalDiffTarget] = []
    seen_block_ids: set[str] = set()
    for block in aligned_blocks:
        if (
            block.status == "unchanged"
            or block.block_id is None
            or block.block_id in seen_block_ids
        ):
            continue
        seen_block_ids.add(block.block_id)
        targets.append(
            OriginalDiffTarget(
                target_index=len(targets) + 1,
                block_id=block.block_id,
                status=canonical_statuses.get(block.block_id, block.status),
                comments=detail.comments_by_block.get(block.block_id, ()),
                location=_detail_document_location(
                    blocks_by_id[block.block_id],
                    detail.source_path,
                ),
            )
        )
    return tuple(targets)


def _original_diff_reasons(
    block: _AlignedBlock,
    review_settings: ReviewSettings,
) -> tuple[SourceNodeDiffReason, ...]:
    """対応付け済みブロックを元画面用の通常理由と技術詳細へ変換する。

    Args:
        block: 変更前後を対応付けた本文ブロック。
        review_settings: ページで有効な補助差分設定。

    Returns:
        元HTML由来の値を文字列としてだけ保持する変更理由列。
    """
    old_block = block.old_block
    new_block = block.new_block
    source_block = new_block or old_block
    if source_block is None:
        return ()
    block_label = _original_block_reason_label(source_block)
    if block.status in {"added", "deleted"}:
        # Literal 型へ明示的に絞り込み、追加・削除専用の技術詳細生成へ渡す。
        single_block_status: Literal["added", "deleted"] = (
            "added" if block.status == "added" else "deleted"
        )
        action = (
            translate("追加された")
            if single_block_status == "added"
            else translate("削除された")
        )
        reasons = [SourceNodeDiffReason(label=f"{action}{block_label}")]
        if review_settings.detect_link_attribute_changes:
            _append_original_reference_reasons(reasons, block)
        _append_original_single_block_technical_reasons(
            reasons,
            source_block,
            single_block_status,
        )
        return tuple(reasons)
    if old_block is None or new_block is None:
        return ()

    reasons: list[SourceNodeDiffReason] = []
    if old_block.heading_level != new_block.heading_level:
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("見出しレベル"),
                old_value=_heading_level_reason_value(old_block.heading_level),
                new_value=_heading_level_reason_value(new_block.heading_level),
            ),
        )
    if (
        review_settings.detect_heading_anchor_id_changes
        and old_block.heading_anchor_id != new_block.heading_anchor_id
    ):
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("見出しアンカーID"),
                old_value=old_block.heading_anchor_id,
                new_value=new_block.heading_anchor_id,
            ),
        )
    for change in _structure_metadata_changes(
        old_block.structure_metadata,
        new_block.structure_metadata,
    ):
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=change.label,
                old_value=change.old_value,
                new_value=change.new_value,
            ),
        )
    if (old_block.list_depth, old_block.list_path) != (
        new_block.list_depth,
        new_block.list_path,
    ):
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("リスト階層または項目位置"),
                old_value=_list_position_reason_value(old_block),
                new_value=_list_position_reason_value(new_block),
            ),
        )

    if source_block.kind == "table_row":
        _append_original_table_reasons(reasons, block, review_settings)
    else:
        old_display = _original_reason_display_text(old_block)
        new_display = _original_reason_display_text(new_block)
        old_comparison, new_comparison = old_display, new_display
        if not review_settings.detect_heading_number_changes:
            old_comparison = heading_number_neutral_text(old_block, old_display)
            new_comparison = heading_number_neutral_text(new_block, new_display)
        if old_comparison != new_comparison and source_block.kind != "asset":
            _append_original_diff_reason(
                reasons,
                SourceNodeDiffReason(
                    label=translate("%(block_label)sの本文", block_label=block_label),
                    old_value=old_display,
                    new_value=new_display,
                ),
            )
        for reason in _original_inline_structure_reasons(
            old_block,
            new_block,
            review_settings,
        ):
            _append_original_diff_reason(reasons, reason)

    if review_settings.detect_link_attribute_changes:
        _append_original_reference_reasons(reasons, block)
    _append_original_asset_reasons(reasons, old_block, new_block)
    _append_original_image_dependency_reasons(reasons, old_block, new_block)

    if source_block.kind == "admonition" and old_block.text != new_block.text:
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("注意ブロックの種別、タイトル、または内容"),
                old_value=old_block.text,
                new_value=new_block.text,
            ),
        )
    if not _has_normal_original_reason(reasons):
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("%(block_label)sが変更された", block_label=block_label)
            ),
        )
    return tuple(reasons)


def _append_original_diff_reason(
    reasons: list[SourceNodeDiffReason],
    reason: SourceNodeDiffReason,
) -> None:
    """同じ理由の重複を除いて表示順へ追加する。

    Args:
        reasons: 追加先の理由列。
        reason: 追加する安全な表示用理由。
    """
    if reason not in reasons:
        reasons.append(reason)


def _has_normal_original_reason(reasons: Sequence[SourceNodeDiffReason]) -> bool:
    """理由列に初期表示対象があるか判定する。

    Args:
        reasons: 判定する理由列。

    Returns:
        技術詳細ではない理由が1件以上あればTrue。
    """
    return any(not reason.technical for reason in reasons)


def _original_block_reason_label(block: ContentBlock) -> str:
    """本文ブロック種別を利用者向け日本語へ変換する。

    Args:
        block: ラベルを作る本文ブロック。

    Returns:
        元画面の理由に使う簡潔な種別名。
    """
    if block.kind == "asset":
        return {
            "image": translate("画像"),
            "video": translate("動画"),
            "audio": translate("音声"),
            "embed": translate("埋め込みコンテンツ"),
            "asset": translate("非テキスト要素"),
        }.get(block.asset_kind or "asset", translate("非テキスト要素"))
    return {
        "heading": translate("見出し"),
        "paragraph": translate("文章"),
        "list_item": translate("リスト項目"),
        "table_row": translate("表の行"),
        "code": translate("コードブロック"),
        "reference": translate("参照"),
        "admonition": translate("注意ブロック"),
        "separator": translate("区切り"),
    }.get(block.kind, translate("本文ブロック"))


def _heading_level_reason_value(level: HeadingLevel | None) -> str | None:
    """見出しレベルをHTML要素名と同じ表示値へ変換する。

    Args:
        level: 1から6の見出しレベルまたは欠落値。

    Returns:
        `h1`から`h6`、またはNone。
    """
    return f"h{level}" if level is not None else None


def _list_position_reason_value(block: ContentBlock) -> str | None:
    """リストの深さと項目パスを簡潔な表示値へ変換する。

    Args:
        block: リスト表示情報を持つ本文ブロック。

    Returns:
        深さと1始まり項目パス。リストでなければNone。
    """
    if block.list_depth is None:
        return None
    path = ".".join(str(position) for position in block.list_path)
    return translate(
        "深さ %(list_depth)s、位置 %(value)s",
        list_depth=block.list_depth,
        value=path or "-",
    )


def _original_reason_display_text(block: ContentBlock) -> str:
    """変更理由へ出す自然な本文を返す。

    Args:
        block: 表示値を得る本文ブロック。

    Returns:
        表示専用本文があればその値、なければ正規比較文字列。
    """
    return block.display_text if block.display_text is not None else block.text


def _append_original_table_reasons(
    reasons: list[SourceNodeDiffReason],
    block: _AlignedBlock,
    review_settings: ReviewSettings,
) -> None:
    """表行へセル本文とセル構造の変更理由を追加する。

    Args:
        reasons: 追加先の理由列。
        block: 対応付け済み表行。
        review_settings: 表セル比較に適用する設定。
    """
    source_block = block.new_block or block.old_block
    row_number = (
        source_block.row_index + 1
        if source_block is not None and source_block.row_index is not None
        else None
    )
    for display_index, (_old_index, _new_index, cell) in enumerate(
        _aligned_detail_table_cells(block, review_settings),
        start=1,
    ):
        if cell.status == "unchanged":
            continue
        location = (
            translate(
                "表セル（行 %(row_number)s、列 %(display_index)s）",
                row_number=row_number,
                display_index=display_index,
            )
            if row_number is not None
            else translate(
                "表セル（列 %(display_index)s）", display_index=display_index
            )
        )
        if cell.status == "added":
            label = translate("%(location)sが追加された", location=location)
        elif cell.status == "deleted":
            label = translate("%(location)sが削除された", location=location)
        else:
            label = translate(
                "%(location)sの本文またはインライン構造", location=location
            )
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=label,
                old_value=(cell.text if cell.status == "deleted" else cell.old_text),
                new_value=(cell.text if cell.status == "added" else cell.new_text),
            ),
        )
        for change in cell.structure_changes:
            _append_original_diff_reason(
                reasons,
                SourceNodeDiffReason(
                    label=translate(
                        "%(location)sの%(label)s", location=location, label=change.label
                    ),
                    old_value=change.old_value,
                    new_value=change.new_value,
                ),
            )


def _original_inline_structure_reasons(
    old_block: ContentBlock,
    new_block: ContentBlock,
    review_settings: ReviewSettings,
) -> tuple[SourceNodeDiffReason, ...]:
    """通常本文の意味境界と非テキスト位置の変更理由を作る。

    Args:
        old_block: 変更前本文ブロック。
        new_block: 変更後本文ブロック。
        review_settings: リンク境界の表示可否を含む有効設定。

    Returns:
        変更された意味種別だけの簡潔な理由列。
    """
    # 番号だけの移動を強調やリンクの意味変更として説明しない。
    if not review_settings.detect_heading_number_changes:
        old_block = without_heading_number(old_block)
        new_block = without_heading_number(new_block)
    old_segments = _review_inline_comparison_segments(
        old_block.inline_comparison_segments,
        review_settings,
    )
    new_segments = _review_inline_comparison_segments(
        new_block.inline_comparison_segments,
        review_settings,
    )
    if _inline_structure_signature(old_segments) == _inline_structure_signature(
        new_segments
    ):
        return ()
    families: tuple[tuple[str, frozenset[str]], ...] = (
        (
            translate("strongの範囲または位置"),
            frozenset(("strong_start", "strong_end")),
        ),
        (
            translate("emの範囲または位置"),
            frozenset(("emphasis_start", "emphasis_end")),
        ),
        # 取り消し線は文書形式共通の意味変更として表示する。
        (
            translate("取り消し線の範囲または位置"),
            frozenset(("strikethrough_start", "strikethrough_end")),
        ),
        (translate("強制改行の位置"), frozenset(("line_break",))),
        (
            translate("インラインリンクの境界または位置"),
            frozenset(("reference_start", "reference_end")),
        ),
        (translate("インラインメディアの内容または位置"), frozenset(("media",))),
        (translate("アイコンの内容または位置"), frozenset(("icon",))),
        (
            translate("セル内の段落またはリスト構造"),
            frozenset(
                (
                    "paragraph_start",
                    "paragraph_end",
                    "list_start",
                    "list_end",
                    "list_item_start",
                    "list_item_end",
                )
            ),
        ),
    )
    reasons: list[SourceNodeDiffReason] = []
    for label, kinds in families:
        old_signature = _inline_family_positions(old_segments, kinds)
        new_signature = _inline_family_positions(new_segments, kinds)
        if old_signature == new_signature or not (old_signature or new_signature):
            continue
        reasons.append(SourceNodeDiffReason(label=label))
    if reasons:
        reasons.append(
            SourceNodeDiffReason(
                label=translate("インライン意味セグメント"),
                old_value=_inline_structure_summary(old_segments),
                new_value=_inline_structure_summary(new_segments),
                technical=True,
            )
        )
    return tuple(reasons)


def _inline_structure_signature(
    segments: Sequence[InlineComparisonSegment],
) -> tuple[tuple[str, str], ...]:
    """本文値を除きインライン意味と位置を比較できる署名を作る。

    Args:
        segments: 正規化済み比較専用セグメント。

    Returns:
        text値を含めず、意味要素の比較値を保持した署名。
    """
    return tuple(
        (
            segment.kind,
            segment.text if segment.kind in {"media", "icon", "list_start"} else "",
        )
        for segment in segments
    )


def _inline_family_positions(
    segments: Sequence[InlineComparisonSegment],
    kinds: frozenset[str],
) -> tuple[tuple[int, str, str], ...]:
    """意味種別のDOM順位置と安全な比較値を返す。

    Args:
        segments: 正規化済み比較専用セグメント。
        kinds: 同じ理由として扱う意味種別。

    Returns:
        セグメント位置、種別、比較値の列。
    """
    return tuple(
        (index, segment.kind, segment.text)
        for index, segment in enumerate(segments)
        if segment.kind in kinds
    )


def _inline_structure_summary(
    segments: Sequence[InlineComparisonSegment],
) -> str:
    """技術詳細用にインライン意味列を固定文字列へ変換する。

    Args:
        segments: 正規化済み比較専用セグメント。

    Returns:
        任意HTMLを含まない種別と値の列。
    """
    return " / ".join(
        f"{segment.kind}={segment.text}" if segment.text else segment.kind
        for segment in segments
    )


def _append_original_reference_reasons(
    reasons: list[SourceNodeDiffReason],
    block: _AlignedBlock,
) -> None:
    """既存のリンク対応付けを使って属性と技術詳細の理由を追加する。

    Args:
        reasons: 追加先の理由列。
        block: 対応付け済み本文ブロック。
    """
    for change in _reference_changes_for_aligned_block(block):
        kind_label = (
            translate("添付リンク")
            if change.kind == "attachment"
            else translate("リンク")
        )
        location = _original_reference_location(change)
        subject = f"{location}{kind_label}「{change.label}」"
        if change.status == "added":
            _append_original_diff_reason(
                reasons,
                SourceNodeDiffReason(
                    label=translate("%(subject)sが追加された", subject=subject)
                ),
            )
        elif change.status == "deleted":
            _append_original_diff_reason(
                reasons,
                SourceNodeDiffReason(
                    label=translate("%(subject)sが削除された", subject=subject)
                ),
            )
        for attribute in change.attributes:
            _append_original_diff_reason(
                reasons,
                SourceNodeDiffReason(
                    label=translate(
                        "%(subject)sの%(name)s", subject=subject, name=attribute.name
                    ),
                    old_value=attribute.old_value,
                    new_value=attribute.new_value,
                    reference_metadata=attribute.name
                    in REVIEW_PACKAGE_URL_ATTRIBUTE_NAMES,
                ),
            )
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("%(subject)sの完全な属性", subject=subject),
                old_value=change.old_summary,
                new_value=change.new_summary,
                reference_metadata=True,
                technical=True,
            ),
        )


def _original_reference_location(change: DetailReferenceChange) -> str:
    """表内リンクの行・セル位置を理由ラベルへ付ける。

    Args:
        change: 位置情報を持つリンク変更。

    Returns:
        表内なら1始まりの行列、通常本文なら空文字列。
    """
    if change.row_index is None or change.cell_index is None:
        return ""
    return translate(
        "表の行 %(row_index)s、列 %(cell_index)sの",
        row_index=change.row_index + 1,
        cell_index=change.cell_index + 1,
    )


def _append_original_asset_reasons(
    reasons: list[SourceNodeDiffReason],
    old_block: ContentBlock,
    new_block: ContentBlock,
) -> None:
    """画像、動画、音声、埋め込み、SVGの変更理由を追加する。

    Args:
        reasons: 追加先の理由列。
        old_block: 変更前本文ブロック。
        new_block: 変更後本文ブロック。
    """
    if old_block.kind != "asset" and new_block.kind != "asset":
        return
    old_label = _original_block_reason_label(old_block)
    new_label = _original_block_reason_label(new_block)
    if old_block.asset_kind != new_block.asset_kind:
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("非テキスト要素の種別"),
                old_value=old_label,
                new_value=new_label,
            ),
        )
    for attribute, label in (
        ("asset_src", translate("参照先（src/data）")),
        ("asset_alt", translate("代替テキスト（alt）")),
        ("asset_title", translate("タイトル")),
        ("asset_caption", translate("キャプション")),
    ):
        old_value = getattr(old_block, attribute)
        new_value = getattr(new_block, attribute)
        if old_value == new_value:
            continue
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate(
                    "%(new_label)sの%(label)s", new_label=new_label, label=label
                ),
                old_value=old_value,
                new_value=new_value,
                reference_metadata=attribute == "asset_src",
            ),
        )
    binary_changed = (
        old_block.asset_src
        and old_block.asset_src == new_block.asset_src
        and (
            old_block.asset_binary_sha256,
            old_block.asset_binary_size,
        )
        != (
            new_block.asset_binary_sha256,
            new_block.asset_binary_size,
        )
        and old_block.asset_binary_sha256 is not None
        and new_block.asset_binary_sha256 is not None
    )
    if binary_changed:
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate(
                    "%(new_label)sファイルの内容が変更された", new_label=new_label
                )
            ),
        )
    if old_block.text != new_block.text:
        if not _has_normal_original_reason(reasons):
            _append_original_diff_reason(
                reasons,
                SourceNodeDiffReason(
                    label=translate(
                        "%(new_label)sの属性または内容が変更された", new_label=new_label
                    )
                ),
            )
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("%(new_label)sの完全な比較用属性", new_label=new_label),
                old_value=old_block.text,
                new_value=new_block.text,
                reference_metadata=True,
                technical=True,
            ),
        )
    if binary_changed:
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("%(new_label)sファイルのSHA-256", new_label=new_label),
                old_value=old_block.asset_binary_sha256,
                new_value=new_block.asset_binary_sha256,
                technical=True,
            ),
        )
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate(
                    "%(new_label)sファイルのバイトサイズ", new_label=new_label
                ),
                old_value=_optional_integer_string(old_block.asset_binary_size),
                new_value=_optional_integer_string(new_block.asset_binary_size),
                technical=True,
            ),
        )


def _append_original_single_block_technical_reasons(
    reasons: list[SourceNodeDiffReason],
    block: ContentBlock,
    status: Literal["added", "deleted"],
) -> None:
    """追加・削除された非テキスト要素の技術情報と確認不能理由を追加する。

    Args:
        reasons: 追加先の理由列。
        block: 存在する側の本文ブロック。
        status: 追加または削除の側別状態。
    """
    if block.kind != "asset":
        return
    label = _original_block_reason_label(block)
    old_value = block.text if status == "deleted" else None
    new_value = block.text if status == "added" else None
    _append_original_diff_reason(
        reasons,
        SourceNodeDiffReason(
            label=translate("%(label)sの完全な比較用属性", label=label),
            old_value=old_value,
            new_value=new_value,
            reference_metadata=True,
            technical=True,
        ),
    )
    if block.asset_binary_sha256 is not None:
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("%(label)sファイルのSHA-256", label=label),
                old_value=(block.asset_binary_sha256 if status == "deleted" else None),
                new_value=(block.asset_binary_sha256 if status == "added" else None),
                technical=True,
            ),
        )
    if block.asset_binary_size is not None:
        size = str(block.asset_binary_size)
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("%(label)sファイルのバイトサイズ", label=label),
                old_value=size if status == "deleted" else None,
                new_value=size if status == "added" else None,
                technical=True,
            ),
        )
    dependency_summary = _original_image_dependency_summary(block.image_dependencies)
    if dependency_summary:
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("画像参照、状態、SHA-256、バイトサイズ"),
                old_value=dependency_summary if status == "deleted" else None,
                new_value=dependency_summary if status == "added" else None,
                reference_metadata=True,
                technical=True,
            ),
        )
    unavailable_reason = _original_unavailable_image_reason(block.image_dependencies)
    if unavailable_reason:
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("画像を確認できない理由"),
                old_value=unavailable_reason if status == "deleted" else None,
                new_value=unavailable_reason if status == "added" else None,
                reference_metadata=True,
            ),
        )


def _append_original_image_dependency_reasons(
    reasons: list[SourceNodeDiffReason],
    old_block: ContentBlock,
    new_block: ContentBlock,
) -> None:
    """主画像と補足画像参照の状態、理由、ハッシュを段階表示へ追加する。

    Args:
        reasons: 追加先の理由列。
        old_block: 変更前本文ブロック。
        new_block: 変更後本文ブロック。
    """
    old_reason = _original_unavailable_image_reason(old_block.image_dependencies)
    new_reason = _original_unavailable_image_reason(new_block.image_dependencies)
    if old_reason or new_reason:
        _append_original_diff_reason(
            reasons,
            SourceNodeDiffReason(
                label=translate("画像を確認できない理由"),
                old_value=old_reason,
                new_value=new_reason,
                reference_metadata=True,
            ),
        )
    if old_block.image_dependencies == new_block.image_dependencies:
        return
    _append_original_diff_reason(
        reasons,
        SourceNodeDiffReason(
            label=translate("画像の参照情報またはファイル内容が変更された")
        ),
    )
    old_summary = _original_image_dependency_summary(old_block.image_dependencies)
    new_summary = _original_image_dependency_summary(new_block.image_dependencies)
    _append_original_diff_reason(
        reasons,
        SourceNodeDiffReason(
            label=translate("画像参照、状態、SHA-256、バイトサイズ"),
            old_value=old_summary,
            new_value=new_summary,
            reference_metadata=True,
            technical=True,
        ),
    )


def _original_image_dependency_summary(
    dependencies: Sequence[ImageDependency],
) -> str | None:
    """画像依存列を技術詳細用の安全な文字列へ変換する。

    Args:
        dependencies: 解決状態とバイナリ情報を持つ画像参照列。

    Returns:
        参照がなければNone、あれば固定フィールドの要約。
    """
    if not dependencies:
        return None
    return " / ".join(
        ", ".join(
            (
                f"{dependency.attribute}#{dependency.ordinal}",
                f"source={dependency.source}",
                f"state={dependency.state}",
                f"sha256={dependency.binary_sha256 or '-'}",
                f"size={dependency.binary_size if dependency.binary_size is not None else '-'}",
                f"reason={dependency.reason or '-'}",
            )
        )
        for dependency in dependencies
    )


def _original_unavailable_image_reason(
    dependencies: Sequence[ImageDependency],
) -> str | None:
    """プレビューできない画像参照の理由だけを通常表示用にまとめる。

    Args:
        dependencies: 解決済み画像参照列。

    Returns:
        欠落、外部、埋め込み、利用不可の理由。対象がなければNone。
    """
    values = tuple(
        f"{dependency.source}: {dependency.reason or dependency.state}"
        for dependency in dependencies
        if dependency.state in {"missing", "external", "embedded", "unavailable"}
    )
    return " / ".join(values) or None


def _optional_integer_string(value: int | None) -> str | None:
    """任意整数を理由モデル用の文字列へ変換する。

    Args:
        value: バイトサイズなどの任意整数。

    Returns:
        値があれば10進文字列、なければNone。
    """
    return str(value) if value is not None else None


def _original_table_cell_annotations(
    block: _AlignedBlock,
    side: Literal["old", "new"],
    review_settings: ReviewSettings,
) -> tuple[SourceNodeTableCell, ...]:
    """差分詳細と同じ整列結果から片側の実在する変更セルだけを返す。

    Args:
        block: 表行の表示用差分。
        side: 注釈対象。変更前はold、変更後はnew。
        review_settings: 表セル比較に適用する差分検出設定。

    Returns:
        元DOM上の0始まりセル番号と変更状態の列。
    """
    annotations: list[SourceNodeTableCell] = []
    for old_index, new_index, cell in _aligned_detail_table_cells(
        block,
        review_settings,
    ):
        cell_index = old_index if side == "old" else new_index
        if cell_index is None or cell.status == "unchanged":
            continue
        annotations.append(
            SourceNodeTableCell(
                cell_index=cell_index,
                status=cell.status,
            )
        )
    return tuple(annotations)


def _original_table_caption_status(
    block: _AlignedBlock,
    side: Literal["old", "new"],
) -> DiffStatus | None:
    """対応する表タイトルが変わった場合の片側実在caption状態を返す。

    Args:
        block: 表行の表示用差分。
        side: 注釈対象。変更前はold、変更後はnew。

    Returns:
        対象側に実在する表タイトルが変わった場合はchanged、それ以外はNone。
    """
    old_block = block.old_block
    new_block = block.new_block
    if (
        old_block is None
        or new_block is None
        or old_block.kind != "table_row"
        or new_block.kind != "table_row"
    ):
        return None
    old_title = next(
        (
            metadata.value
            for metadata in old_block.structure_metadata
            if metadata.key == "table_title"
        ),
        None,
    )
    new_title = next(
        (
            metadata.value
            for metadata in new_block.structure_metadata
            if metadata.key == "table_title"
        ),
        None,
    )
    source_title = old_title if side == "old" else new_title
    if old_title == new_title or source_title is None:
        return None
    return "changed"


def _original_site_token(site_root: Path | None) -> str:
    """オリジナル表示URLへ埋め込むサイトルートトークンを作る。

    Args:
        site_root: old-siteまたはnew-siteのルートフォルダー。

    Raises:
        ValueError: サイトルートが未指定の場合。

    Returns:
        URL-safe Base64でエンコードしたサイトルート。
    """
    if site_root is None:
        raise ValueError("site_root is required")
    encoded = base64.urlsafe_b64encode(str(site_root).encode("utf-8"))
    return encoded.decode("ascii").rstrip("=")


def _site_root_from_original_token(site_token: str) -> Path:
    """オリジナル表示URLのサイトルートトークンをPathへ戻す。

    Args:
        site_token: URL-safe Base64でエンコードしたサイトルート。

    Raises:
        ValueError: トークンをサイトルートへ復元できない場合。

    Returns:
        デコードしたサイトルート。
    """
    try:
        padding = "=" * (-len(site_token) % 4)
        decoded = base64.urlsafe_b64decode(f"{site_token}{padding}").decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise ValueError("invalid original site token") from exc
    if not decoded.strip():
        raise ValueError("invalid original site token")
    return Path(decoded)


def _original_site_root(
    side: Literal["old", "new"],
    site_token: str,
    *,
    session_store: ComparisonSessionStore,
) -> Path:
    """通常トークンまたはGit比較セッションから配信ルートを解決する。

    Args:
        side: 表示対象。変更前はold、変更後はnew。
        site_token: Base64サイトルートまたはsession-接頭辞付きID。
        session_store: Git比較生成物を所有するストア。

    Raises:
        FileNotFoundError: Git比較セッションが存在しない場合。

    Returns:
        配信対象のサイトルート。
    """
    if not site_token.startswith("session-"):
        return _site_root_from_original_token(site_token)
    session_id = site_token.removeprefix("session-")
    session = session_store.get(session_id)
    if session is None:
        raise FileNotFoundError("comparison session expired")
    if side == "old":
        return session.snapshot.head_root
    return session.snapshot.current_root


def _resolve_original_file_path(site_root: Path, file_path: str) -> Path:
    """オリジナルファイルとして配信するパスを検証して解決する。

    Args:
        site_root: old-siteまたはnew-siteのルートフォルダー。
        file_path: サイトルートからのファイル相対パス。

    Raises:
        FileNotFoundError: ルートまたは対象ファイルが存在しない場合。
        NotADirectoryError: ルートがフォルダーではない場合。
        ValueError: 絶対パス、上位参照、対象外拡張子、またはルート外参照の場合。

    Returns:
        配信可能なファイルパス。
    """
    relative_path = Path(file_path)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise ValueError("file_path must be a relative path under site root")
    if relative_path.suffix.lower() not in ORIGINAL_FILE_SUFFIXES:
        raise ValueError("file_path must use an allowed original file suffix")
    if not site_root.exists():
        raise FileNotFoundError(site_root)
    if not site_root.is_dir():
        raise NotADirectoryError(site_root)

    root = site_root.resolve()
    original_path = (root / relative_path).resolve()
    try:
        original_path.relative_to(root)
    except ValueError as exc:
        raise ValueError("file_path must stay under site root") from exc

    if not original_path.is_file():
        raise FileNotFoundError(original_path)
    return original_path


def _split_status_filter_value(value: str | None) -> tuple[str, ...] | None:
    """カンマ区切りの状態フィルター値を文字列列へ分割する。

    Args:
        value: フォームから受け取ったカンマ区切りの状態値。

    Returns:
        状態文字列列。値がない場合はNone。
    """
    if value is None:
        return None
    return tuple(status for status in value.split(",") if status)


async def _read_urlencoded_form(request: Request) -> dict[str, str]:
    """application/x-www-form-urlencodedの本文を辞書へ変換する。

    Args:
        request: FastAPIのリクエスト。

    Returns:
        フォーム項目の辞書。
    """
    body = (await request.body()).decode("utf-8")
    parsed = parse_qs(body, keep_blank_values=True)
    return {key: values[-1] for key, values in parsed.items()}


def _select_folder_path() -> str:
    """実行OSに適したフォルダー選択ダイアログで選ばれたパスを返す。

    Args:
        なし。

    Returns:
        選択されたフォルダーパス。利用できない場合は空文字。
    """
    return _select_folder().path


def _select_folder() -> _FolderSelectionResult:
    """実行OSに適したフォルダー選択結果を返す。

    Args:
        なし。

    Returns:
        選択結果。キャンセル時は空パスと空メッセージ、利用不可時は空パスと手入力案内。
    """
    system = platform.system()
    LOGGER.info("Opening folder selection dialog system=%s", system)
    if system == "Darwin":
        return _select_folder_with_osascript()
    if system == "Windows":
        return _select_folder_with_powershell()
    return _select_folder_with_tkinter()


def _select_file() -> _FolderSelectionResult:
    """実行OSに適した文書ファイル選択結果を返す。

    Args:
        なし。

    Returns:
        選択結果。キャンセル時は空パス、利用不可時は手入力案内を返す。
    """
    system = platform.system()
    if system == "Darwin":
        return _select_file_with_osascript()
    if system == "Windows":
        return _select_file_with_powershell()
    return _select_file_with_tkinter()


def _select_file_with_osascript() -> _FolderSelectionResult:
    """macOSのAppleScriptファイル選択結果を返す。

    Args:
        なし。

    Returns:
        選択されたファイルパス、キャンセル、または手入力案内。
    """
    try:
        result = subprocess.run(
            [
                "osascript",
                "-e",
                'POSIX path of (choose file with prompt "Select document file")',
            ],
            capture_output=True,
            check=False,
            text=True,
        )
    except Exception:
        LOGGER.exception("osascript file dialog failed")
        return _FolderSelectionResult("", translate(FILE_SELECTION_UNAVAILABLE_MESSAGE))
    if result.returncode != 0:
        if _osascript_dialog_was_cancelled(result.stderr):
            return _FolderSelectionResult("")
        return _FolderSelectionResult("", translate(FILE_SELECTION_UNAVAILABLE_MESSAGE))
    return _FolderSelectionResult(result.stdout.rstrip("\r\n"))


def _select_file_with_powershell() -> _FolderSelectionResult:
    """Windows Formsの文書ファイル選択結果を返す。

    Args:
        なし。

    Returns:
        選択されたファイルパス、キャンセル、または手入力案内。
    """
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-STA",
                "-WindowStyle",
                "Hidden",
                "-Command",
                WINDOWS_FILE_DIALOG_SCRIPT,
            ],
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception:
        LOGGER.exception("PowerShell file dialog failed")
        return _FolderSelectionResult("", translate(FILE_SELECTION_UNAVAILABLE_MESSAGE))
    if result.returncode != 0:
        return _FolderSelectionResult("", translate(FILE_SELECTION_UNAVAILABLE_MESSAGE))
    return _FolderSelectionResult(result.stdout.rstrip("\r\n"))


def _select_file_with_tkinter() -> _FolderSelectionResult:
    """tkinterの文書ファイル選択結果を返す。

    Args:
        なし。

    Returns:
        選択されたファイルパス、キャンセル、または手入力案内。
    """
    if threading.current_thread() is not threading.main_thread():
        return _FolderSelectionResult("", translate(FILE_SELECTION_UNAVAILABLE_MESSAGE))
    try:
        from tkinter import Tk, filedialog
    except Exception:
        LOGGER.exception("tkinter is unavailable")
        return _FolderSelectionResult("", translate(FILE_SELECTION_UNAVAILABLE_MESSAGE))
    root = None
    try:
        root = Tk()
        root.withdraw()
        selected = filedialog.askopenfilename(
            parent=root,
            filetypes=(
                (translate("文書"), "*.adoc *.md *.markdown"),
                ("All files", "*.*"),
            ),
        )
    except Exception:
        LOGGER.exception("File dialog failed")
        return _FolderSelectionResult("", translate(FILE_SELECTION_UNAVAILABLE_MESSAGE))
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                LOGGER.exception("Failed to destroy file dialog root")
    return _FolderSelectionResult(selected or "")


def _select_folder_path_with_osascript() -> str:
    """macOSのAppleScriptフォルダー選択ダイアログで選ばれたパスを返す。

    Args:
        なし。

    Returns:
        選択されたフォルダーパス。利用できない場合やキャンセル時は空文字。
    """
    return _select_folder_with_osascript().path


def _select_folder_with_osascript() -> _FolderSelectionResult:
    """macOSのAppleScriptフォルダー選択結果を返す。

    Args:
        なし。

    Returns:
        選択結果。キャンセル時は空パス、利用不可時は手入力案内を返す。
    """
    try:
        result = subprocess.run(
            ["osascript", "-e", "POSIX path of (choose folder)"],
            capture_output=True,
            check=False,
            text=True,
        )
    except Exception:
        LOGGER.exception("osascript folder dialog failed")
        return _FolderSelectionResult(
            "", translate(FOLDER_SELECTION_UNAVAILABLE_MESSAGE)
        )

    if result.returncode != 0:
        LOGGER.warning(
            "osascript folder dialog returned code=%s stderr=%s",
            result.returncode,
            result.stderr.strip(),
        )
        if _osascript_dialog_was_cancelled(result.stderr):
            return _FolderSelectionResult("")
        return _FolderSelectionResult(
            "", translate(FOLDER_SELECTION_UNAVAILABLE_MESSAGE)
        )

    selected = result.stdout.rstrip("\r\n")
    LOGGER.info("Folder dialog returned path=%s", selected)
    return _FolderSelectionResult(selected)


def _osascript_dialog_was_cancelled(stderr: str) -> bool:
    """osascriptの標準エラーが利用者キャンセルを示すか判定する。

    Args:
        stderr: osascriptの標準エラー出力。

    Returns:
        利用者キャンセルを示す場合はTrue。
    """
    return "User canceled" in stderr or "-128" in stderr


def _select_folder_with_powershell() -> _FolderSelectionResult:
    """PowerShell/.NET Windows Formsで選ばれたフォルダーパスを返す。

    Args:
        なし。

    Returns:
        選択結果。キャンセル時は空パス、PowerShell実行失敗時は手入力案内を返す。
    """
    # WindowsではFastAPIのworker thread内でtkinterを初期化しないよう別プロセスで開く。
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-STA",
                "-WindowStyle",
                "Hidden",
                "-Command",
                WINDOWS_FOLDER_DIALOG_SCRIPT,
            ],
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception:
        LOGGER.exception("PowerShell folder dialog failed")
        return _FolderSelectionResult(
            "", translate(FOLDER_SELECTION_UNAVAILABLE_MESSAGE)
        )

    if result.returncode != 0:
        LOGGER.warning(
            "PowerShell folder dialog returned code=%s stderr=%s",
            result.returncode,
            result.stderr.strip(),
        )
        return _FolderSelectionResult(
            "", translate(FOLDER_SELECTION_UNAVAILABLE_MESSAGE)
        )

    selected = result.stdout.rstrip("\r\n")
    LOGGER.info("Folder dialog returned path=%s", selected)
    return _FolderSelectionResult(selected)


def _select_folder_path_with_tkinter() -> str:
    """tkinterフォルダー選択ダイアログで選ばれたパスを返す。

    Args:
        なし。

    Returns:
        選択されたフォルダーパス。利用できない場合やキャンセル時は空文字。
    """
    return _select_folder_with_tkinter().path


def _select_folder_with_tkinter() -> _FolderSelectionResult:
    """tkinterフォルダー選択結果を返す。

    Args:
        なし。

    Returns:
        選択結果。キャンセル時は空パス、利用不可時は手入力案内を返す。
    """
    _current_thread = threading.current_thread()
    _main_thread = threading.main_thread()
    LOGGER.info(
        "Current thread=%s main thread=%s", _current_thread.name, _main_thread.name
    )
    if _current_thread is not _main_thread:
        LOGGER.warning("Skip tkinter folder dialog outside main thread")
        return _FolderSelectionResult(
            "", translate(FOLDER_SELECTION_UNAVAILABLE_MESSAGE)
        )

    try:
        from tkinter import Tk, filedialog
    except Exception:
        LOGGER.exception("tkinter is unavailable")
        return _FolderSelectionResult(
            "", translate(FOLDER_SELECTION_UNAVAILABLE_MESSAGE)
        )

    root = None
    try:
        LOGGER.info("Creating Tkinter root for folder dialog")
        root = Tk()
        root.withdraw()
        LOGGER.info("Opening folder dialog")
        selected = filedialog.askdirectory(parent=root)
        LOGGER.info("Folder dialog returned path=%s", selected)
    except Exception:
        LOGGER.exception("Folder dialog failed")
        return _FolderSelectionResult(
            "", translate(FOLDER_SELECTION_UNAVAILABLE_MESSAGE)
        )
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                LOGGER.exception("Failed to destroy folder dialog root")
    return _FolderSelectionResult(selected or "")
