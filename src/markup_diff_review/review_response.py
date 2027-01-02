"""編集可能ZIPの出力時スナップショットと返却変更履歴を検証する。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
import hashlib
import json
import re
from typing import Literal
from uuid import UUID

from markup_diff_review.models import Comment

RESPONSE_FORMAT_VERSION = "1.0"
EDITABLE_PACKAGE_FORMAT_VERSION = "2.0"
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_COMMENT_LENGTH = 100_000
MAX_AUTHOR_LENGTH = 200


class ReviewResponseError(ValueError):
    """返却ファイルの形式不正・対象不一致・競合を表す。"""


@dataclass(frozen=True)
class ResponseComment:
    """出力時または返却操作適用後のコメントの全保存属性。"""

    comment_key: str
    page_path: str
    diff_block_id: str
    body: str
    author: str | None
    status: str
    created_at: str
    updated_at: str

    @classmethod
    def from_comment(cls, comment: Comment) -> ResponseComment:
        """既存DBの comment をパッケージ内の識別子付きレコードに変換する。"""
        return cls(
            f"base-{comment.id}",
            comment.page_path,
            comment.diff_block_id,
            comment.body,
            comment.author,
            comment.status,
            comment.created_at,
            comment.updated_at,
        )


@dataclass(frozen=True)
class ResponsePage:
    """出力時点のページ相対パス、正規差分ID、コメント。"""

    page_path: str
    diff_block_ids: tuple[str, ...]
    comments: tuple[ResponseComment, ...]


@dataclass(frozen=True)
class ResponseBaseline:
    """編集可能ZIPと出力元DBが共有するコメントの基準情報。"""

    comparison_id: str
    pages: tuple[ResponsePage, ...]

    def serialized(self) -> str:
        """保存・ハッシュ照合用の決定的なJSONを返す。"""
        return canonical_json(asdict(self))

    @property
    def sha256(self) -> str:
        """基準情報のSHA-256を返す。"""
        return hashlib.sha256(self.serialized().encode()).hexdigest()

    @classmethod
    def from_serialized(cls, value: str) -> ResponseBaseline:
        """出力元DBに登録済みのJSON値を基準情報に復元する。"""
        data = json.loads(value)
        return cls(
            data["comparison_id"],
            tuple(
                ResponsePage(
                    page["page_path"],
                    tuple(page["diff_block_ids"]),
                    tuple(ResponseComment(**comment) for comment in page["comments"]),
                )
                for page in data["pages"]
            ),
        )


@dataclass(frozen=True)
class ResponseOperation:
    """返却JSONに含む基準付きの追加または本文編集操作。"""

    operation_id: str
    comment_key: str
    previous_operation_id: str | None
    kind: Literal["add", "edit"]
    page_path: str
    diff_block_id: str
    body: str
    author: str | None
    timestamp: str

    @property
    def sha256(self) -> str:
        """同じ変更IDの再利用を検出する操作内容ハッシュを返す。"""
        return hashlib.sha256(canonical_json(asdict(self)).encode()).hexdigest()


@dataclass(frozen=True)
class ResponseChange:
    """検証済み操作とその適用前後のコメント状態。"""

    operation: ResponseOperation
    before: ResponseComment | None
    after: ResponseComment


@dataclass(frozen=True)
class ReviewResponse:
    """返却ファイルの版、対象と変更履歴。"""

    comparison_id: str
    baseline_sha256: str
    operations: tuple[ResponseOperation, ...]

    @classmethod
    def parse(cls, raw: bytes) -> ReviewResponse:
        """利用者から受け取ったraw JSONを型・大きさ・値の検証後に返す。"""
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ReviewResponseError("Response file is too large.")
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise ReviewResponseError("Invalid response JSON.") from exc
        if not isinstance(data, dict) or set(data) != {
            "format_version",
            "comparison_id",
            "baseline_sha256",
            "operations",
        }:
            raise ReviewResponseError("Invalid response format.")
        comparison_id = data["comparison_id"]
        baseline_sha256 = data["baseline_sha256"]
        if (
            data["format_version"] != RESPONSE_FORMAT_VERSION
            or not isinstance(comparison_id, str)
            or not re.fullmatch(r"cmp_[0-9a-f]{32}", comparison_id)
            or not isinstance(baseline_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", baseline_sha256)
            or not isinstance(data["operations"], list)
        ):
            raise ReviewResponseError(
                "Invalid response version or comparison identity."
            )
        return cls(
            comparison_id,
            baseline_sha256,
            tuple(_parse_operation(op) for op in data["operations"]),
        )

    def changes(self, baseline: ResponseBaseline) -> tuple[ResponseChange, ...]:
        """操作をbaselineへ順に適用し、対象・重複・履歴の分岐を検証する。"""
        if (
            self.comparison_id != baseline.comparison_id
            or self.baseline_sha256 != baseline.sha256
        ):
            raise ReviewResponseError(
                "Response does not match the exported comparison."
            )
        targets = {page.page_path: set(page.diff_block_ids) for page in baseline.pages}
        comments = {
            comment.comment_key: comment
            for page in baseline.pages
            for comment in page.comments
        }
        previous: dict[str, str] = {}
        seen: set[str] = set()
        changes: list[ResponseChange] = []
        for op in self.operations:
            if op.operation_id in seen or op.diff_block_id not in targets.get(
                op.page_path, set()
            ):
                raise ReviewResponseError("Duplicate operation or unknown difference.")
            current = comments.get(op.comment_key)
            if op.previous_operation_id != previous.get(op.comment_key):
                raise ReviewResponseError("Conflicting comment history.")
            if op.kind == "add":
                if current is not None or op.comment_key != f"new-{op.operation_id}":
                    raise ReviewResponseError("Invalid new comment identity.")
                updated = ResponseComment(
                    op.comment_key,
                    op.page_path,
                    op.diff_block_id,
                    op.body,
                    op.author,
                    "open",
                    op.timestamp,
                    op.timestamp,
                )
            else:
                if current is None or (current.page_path, current.diff_block_id) != (
                    op.page_path,
                    op.diff_block_id,
                ):
                    raise ReviewResponseError(
                        "Unknown comment or mismatched difference."
                    )
                updated = replace(current, body=op.body, updated_at=op.timestamp)
            changes.append(ResponseChange(op, current, updated))
            seen.add(op.operation_id)
            comments[op.comment_key] = updated
            previous[op.comment_key] = op.operation_id
        return tuple(changes)


def canonical_json(value: object) -> str:
    """valueを内容ハッシュ用の一定のUTF-8 JSON表現へ変換する。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _is_uuid(value: object) -> bool:
    """valueが正規表記のUUID v4であることを検証する。"""
    if not isinstance(value, str):
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return str(parsed) == value and parsed.version == 4


def _parse_operation(data: object) -> ResponseOperation:
    """外部JSONから取得したdataを操作の厳密なフィールドへ変換する。"""
    fields = {
        "operation_id",
        "comment_key",
        "previous_operation_id",
        "kind",
        "page_path",
        "diff_block_id",
        "body",
        "author",
        "timestamp",
    }
    if not isinstance(data, dict) or set(data) != fields:
        raise ReviewResponseError("Invalid comment operation fields.")
    operation_id = data["operation_id"]
    key = data["comment_key"]
    previous = data["previous_operation_id"]
    kind = data["kind"]
    body = data["body"]
    author = data["author"]
    timestamp = data["timestamp"]
    if (
        not _is_uuid(operation_id)
        or not isinstance(key, str)
        or not (
            re.fullmatch(r"base-[1-9][0-9]*", key)
            or (key.startswith("new-") and _is_uuid(key[4:]))
        )
        or (previous is not None and not _is_uuid(previous))
        or kind not in ("add", "edit")
        or not isinstance(body, str)
        or not body.strip()
        or body != body.strip()
        or len(body) > MAX_COMMENT_LENGTH
        or (
            kind == "add"
            and (
                not isinstance(author, str)
                or not author.strip()
                or len(author) > MAX_AUTHOR_LENGTH
            )
        )
        or (kind == "edit" and author is not None)
        or not all(
            isinstance(data[name], str) and bool(data[name])
            for name in ("page_path", "diff_block_id")
        )
        or not isinstance(timestamp, str)
    ):
        raise ReviewResponseError("Invalid comment operation values.")
    try:
        parsed = datetime.fromisoformat(timestamp)
        if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
            raise ValueError(timestamp)
        # 孤立サロゲートをDB・JSON・ハッシュへ持ち込まない。
        canonical_json(data).encode("utf-8")
    except (ValueError, UnicodeError) as exc:
        raise ReviewResponseError("Invalid comment timestamp or text.") from exc
    return ResponseOperation(**data)
