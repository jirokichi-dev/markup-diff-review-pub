"""Markup Diff Reviewで共有するデータ構造を定義する。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

DEFAULT_USER = "Reviewer"

PagePresence = Literal["added", "deleted", "common"]
PageStatus = Literal[
    "added",
    "deleted",
    "modified",
    "unchanged",
    "conversion_failed",
]
BlockKind = Literal[
    "heading",
    "paragraph",
    "list_item",
    "table_row",
    "code",
    "asset",
    "reference",
    "admonition",
    "separator",
]
AssetKind = Literal["image", "video", "audio", "embed", "asset"]
TableCellRole = Literal["header", "data"]
ListKind = Literal["ordered", "unordered"]
InlineReferenceKind = Literal["link", "attachment"]
InlineDisplaySegmentKind = Literal[
    "text",
    "link",
    "attachment",
    "paragraph_start",
    "paragraph_end",
    "list_start",
    "list_end",
    "list_item_start",
    "list_item_end",
    "line_break",
]
InlineComparisonSegmentKind = Literal[
    "text",
    "strong_start",
    "strong_end",
    "emphasis_start",
    "emphasis_end",
    "strikethrough_start",
    "strikethrough_end",
    "line_break",
    "reference_start",
    "reference_end",
    "media",
    "icon",
    "paragraph_start",
    "paragraph_end",
    "list_start",
    "list_end",
    "list_item_start",
    "list_item_end",
    "table_cell_start",
    "table_cell_end",
]
BlockStructureMetadataKey = Literal[
    "list_kind",
    "code_title",
    "code_language",
    "table_title",
    "table_column_count",
    "cell_role",
    "cell_rowspan",
    "cell_colspan",
    "separator_kind",
]
ImageDependencyState = Literal[
    "unresolved",
    "present",
    "missing",
    "external",
    "embedded",
    "unavailable",
]
DiffStatus = Literal["added", "deleted", "changed", "unchanged"]
InlineDiffStatus = Literal["unchanged", "added", "deleted"]
CodeLineStatus = Literal["unchanged", "changed", "added", "deleted", "placeholder"]
CommentStatus = Literal["open", "resolved"]
HeadingLevel = Literal[1, 2, 3, 4, 5, 6]
ReviewSettingOverride = Literal["inherit", "on", "off"]


@dataclass(frozen=True, slots=True)
class ReviewSettings:
    """保存済み全体設定またはページで有効な補助差分設定を表す。

    製品初期値は章・節番号とアンカーIDを無視し、リンク先・属性を検出する。
    """

    detect_heading_anchor_id_changes: bool = False
    detect_link_attribute_changes: bool = True
    # 未保存の設定では章の追加・削除に伴う番号変更を無視する。
    detect_heading_number_changes: bool = False


@dataclass(frozen=True, slots=True)
class SitePage:
    """old/newサイト間で突き合わせたHTMLページを表す。"""

    relative_path: str
    old_path: Path | None
    new_path: Path | None
    presence: PagePresence


@dataclass(frozen=True, slots=True)
class InlineReference:
    """表示用本文に含まれるリンクまたは添付ファイルリンクを表す。"""

    kind: InlineReferenceKind
    text: str
    ordinal: int
    href: str | None = None
    title: str | None = None
    target: str | None = None
    rel: str | None = None
    download: str | None = None
    type: str | None = None
    table_index: int | None = None
    row_index: int | None = None
    cell_index: int | None = None


@dataclass(frozen=True, slots=True)
class InlineDisplaySegment:
    """自然な本文をHTML順に復元する表示専用セグメントを表す。"""

    kind: InlineDisplaySegmentKind
    text: str
    reference_index: int | None = None


@dataclass(frozen=True, slots=True)
class InlineComparisonSegment:
    """インライン要素の意味とDOM順を保持する比較専用セグメントを表す。"""

    kind: InlineComparisonSegmentKind
    text: str = ""


@dataclass(frozen=True, slots=True)
class BlockStructureMetadata:
    """AsciiDocの意味に対応する正規化済み構造メタデータを表す。"""

    key: BlockStructureMetadataKey
    value: str


@dataclass(frozen=True, slots=True)
class ImageDependency:
    """本文ブロックが参照する画像ファイルと比較用メタデータを表す。"""

    source: str
    attribute: str
    ordinal: int
    state: ImageDependencyState = "unresolved"
    binary_sha256: str | None = None
    binary_size: int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ContentBlock:
    """本文抽出後に差分計算と表示へ渡す1つのブロックを表す。"""

    kind: BlockKind
    text: str
    link_neutral_text: str | None = None
    heading_anchor_id: str | None = None
    legacy_diff_id_text: str | None = None
    heading_level: HeadingLevel | None = None
    # 現在位置のh1-h6だけを表示用文脈として保持し、比較キーには含めない。
    heading_path: tuple[str, ...] = ()
    list_kind: ListKind | None = None
    list_depth: int | None = None
    list_path: tuple[int, ...] = ()
    display_text: str | None = None
    display_segments: tuple[InlineDisplaySegment, ...] = ()
    inline_comparison_segments: tuple[InlineComparisonSegment, ...] = ()
    # 表示と正規差分IDを変えず、番号無視専用の比較情報を保持する。
    heading_number: str | None = None
    number_neutral_text: str | None = None
    number_link_neutral_text: str | None = None
    number_neutral_inline_segments: tuple[InlineComparisonSegment, ...] | None = None
    structure_metadata: tuple[BlockStructureMetadata, ...] = ()
    inline_references: tuple[InlineReference, ...] = ()
    image_dependencies: tuple[ImageDependency, ...] = ()
    cells: tuple[str, ...] = ()
    link_neutral_cells: tuple[str, ...] = ()
    display_cells: tuple[str, ...] = ()
    cell_display_segments: tuple[tuple[InlineDisplaySegment, ...], ...] = ()
    cell_inline_comparison_segments: tuple[
        tuple[InlineComparisonSegment, ...], ...
    ] = ()
    cell_structure_metadata: tuple[tuple[BlockStructureMetadata, ...], ...] = ()
    cell_roles: tuple[TableCellRole, ...] = ()
    table_index: int | None = None
    row_index: int | None = None
    asset_kind: AssetKind | None = None
    asset_src: str | None = None
    asset_alt: str | None = None
    asset_title: str | None = None
    asset_caption: str | None = None
    asset_binary_sha256: str | None = None
    asset_binary_size: int | None = None
    source_node_id: str | None = None


@dataclass(frozen=True, slots=True)
class SourceNodeTextDiffSegment:
    """元画面の通常文章へ対応付ける表示専用細粒度差分を表す。"""

    text: str
    status: InlineDiffStatus


@dataclass(frozen=True, slots=True)
class SourceNodeCodeLine:
    """元画面のコード本文へ対応付ける表示専用の実在行を表す。"""

    text: str
    line_number: int
    status: CodeLineStatus


@dataclass(frozen=True, slots=True)
class SourceNodeTableCell:
    """元画面の表行へ対応付ける表示専用の実在セル状態を表す。"""

    cell_index: int
    status: DiffStatus


@dataclass(frozen=True, slots=True)
class SourceNodeDiffReason:
    """元画面の理由パネルへ安全な文字列として渡す変更理由を表す。"""

    label: str
    old_value: str | None = None
    new_value: str | None = None
    technical: bool = False
    reference_metadata: bool = False


@dataclass(frozen=True, slots=True)
class SourceNodeDiffAnnotation:
    """元画面の抽出元DOM要素へ付与する表示専用差分情報を表す。"""

    source_node_id: str
    diff_block_id: str
    status: DiffStatus
    target_index: int
    inline_segments: tuple[SourceNodeTextDiffSegment, ...] = ()
    code_lines: tuple[SourceNodeCodeLine, ...] = ()
    table_row_index: int | None = None
    table_cells: tuple[SourceNodeTableCell, ...] = ()
    table_caption_status: DiffStatus | None = None
    reasons: tuple[SourceNodeDiffReason, ...] = ()


@dataclass(frozen=True, slots=True)
class SourceNodeGapAnnotation:
    """元画面で本文が存在しない側へ付ける表示専用の位置ガイドを表す。"""

    source_node_id: str | None
    placement: Literal["before", "after"]
    diff_block_id: str
    status: DiffStatus
    target_index: int
    reasons: tuple[SourceNodeDiffReason, ...] = ()


@dataclass(frozen=True, slots=True)
class DiffBlock:
    """ブロック差分の1単位と、コメント紐付け用の差分IDを表す。"""

    block_id: str
    status: DiffStatus
    old_blocks: tuple[ContentBlock, ...]
    new_blocks: tuple[ContentBlock, ...]


@dataclass(frozen=True, slots=True)
class Comment:
    """差分ブロックに保存されたレビューコメントを表す。"""

    id: int
    page_path: str
    diff_block_id: str
    author: str | None
    body: str
    status: CommentStatus
    created_at: str
    updated_at: str
