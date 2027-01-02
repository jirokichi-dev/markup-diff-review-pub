"""Gitの2リビジョンで直接変更された文書を一括比較する。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import tempfile
from time import perf_counter
from typing import Callable

from markup_diff_review.asciidoctor_runtime import (
    AsciidoctorRuntimeError,
    AsciidoctorRuntimeUnavailableError,
    ConversionResult,
    convert_asciidoc,
    inspect_runtime,
)
from markup_diff_review.comparison_session import (
    ComparisonSession,
    ComparisonSessionStore,
    ConversionReport,
    GitChangeStatus,
    GitPageChange,
    create_conversion_report,
    create_failed_conversion_report,
)
from markup_diff_review.comparison_job import (
    ComparisonSide,
    current_job_context,
    process_exit_signal,
)
from markup_diff_review.git_asciidoc import (
    GitAsciidocError,
    _extract_head_archive,
    _run_git,
    _validated_relative_archive_path,
)
from markup_diff_review.logging_config import get_logger
from markup_diff_review.document_conversion import (
    DOCUMENT_SUFFIXES,
    convert_document,
    document_html_path,
)

LOGGER = get_logger(__name__)
COMMIT_ID_PATTERN = re.compile(r"[0-9a-fA-F]{7,64}")
AsciidocConverter = Callable[..., ConversionResult]


class GitRevisionComparisonError(GitAsciidocError):
    """Gitの2リビジョン比較を開始できない場合の利用者向けエラーである。"""


@dataclass(frozen=True, slots=True)
class GitRevisionSnapshot:
    """2つのcommit treeと解決済み比較情報を保持する。"""

    temporary_root: Path
    head_root: Path
    current_root: Path
    repository_root: Path
    before_ref: str
    after_ref: str
    before_commit: str
    after_commit: str
    changes: tuple[GitPageChange, ...]

    def close(self) -> None:
        """比較用一時ディレクトリを破棄する。

        Args:
            なし。
        """
        shutil.rmtree(self.temporary_root, ignore_errors=True)


def create_git_revision_snapshot(
    repository_path: Path,
    before_ref: str,
    after_ref: str,
    *,
    enabled_suffixes: frozenset[str] = DOCUMENT_SUFFIXES,
) -> GitRevisionSnapshot:
    """2リビジョンを解決し、変更対象と安全なcommit treeを作成する。

    Args:
        repository_path: 利用者が指定したGitリポジトリフォルダー。
        before_ref: 比較元のbranch、tag、またはcommit ID。
        after_ref: 比較先のbranch、tag、またはcommit ID。
        enabled_suffixes: 比較開始時に有効な対応文書の拡張子。

    Raises:
        GitRevisionComparisonError: 入力、Git状態、安全性を検証できない場合。

    Returns:
        呼び出し側が破棄する2リビジョンスナップショット。
    """
    job_context = current_job_context()
    if job_context is not None:
        job_context.begin_step(1)
    started_at = perf_counter()
    repository_root = _repository_root(repository_path)
    before_value = _required_revision(before_ref, "比較元")
    after_value = _required_revision(after_ref, "比較先")
    before_commit = resolve_revision(
        repository_root, before_value, comparison_side="old"
    )
    after_commit = resolve_revision(repository_root, after_value, comparison_side="new")
    if job_context is not None:
        job_context.begin_step(2)
    changes = changed_asciidoc_files(
        repository_root,
        before_commit,
        after_commit,
        enabled_suffixes=enabled_suffixes,
    )
    LOGGER.info(
        (
            "Git revision snapshot started repository=%s before_ref=%s "
            "after_ref=%s before_commit=%s after_commit=%s pages=%d"
        ),
        repository_root,
        before_value,
        after_value,
        before_commit[:12],
        after_commit[:12],
        len(changes),
    )

    if job_context is not None:
        job_context.begin_step(3)
    temporary_root = Path(tempfile.mkdtemp(prefix="markup-diff-review-revisions-"))
    before_root = temporary_root / "before"
    after_root = temporary_root / "after"
    before_root.mkdir()
    after_root.mkdir()
    try:
        _extract_revision(repository_root, before_root, before_commit, "比較元")
        _extract_revision(repository_root, after_root, after_commit, "比較先")
    except Exception:
        shutil.rmtree(temporary_root, ignore_errors=True)
        raise

    snapshot = GitRevisionSnapshot(
        temporary_root=temporary_root,
        head_root=before_root,
        current_root=after_root,
        repository_root=repository_root,
        before_ref=before_value,
        after_ref=after_value,
        before_commit=before_commit,
        after_commit=after_commit,
        changes=changes,
    )
    LOGGER.info(
        "Git revision snapshot completed pages=%d elapsed_ms=%.1f",
        len(changes),
        (perf_counter() - started_at) * 1000,
    )
    return snapshot


def resolve_revision(
    repository_root: Path,
    revision: str,
    *,
    comparison_side: ComparisonSide | None = None,
) -> str:
    """HEAD、branch、tag、またはcommit IDを曖昧でないcommit IDへ解決する。

    Args:
        repository_root: 検証済みGitリポジトリルート。
        revision: 利用者が入力したリビジョン。
        comparison_side: 比較元・比較先の区別。

    Raises:
        GitRevisionComparisonError: 解決不能またはbranch/tagが曖昧な場合。

    Returns:
        Gitが返す完全なcommit object ID。
    """
    value = revision.strip()
    if value == "HEAD":
        # revision式へ対象を広げず、正確なHEADだけを直接解決する。
        resolved = _try_resolve_commit(
            repository_root, value, comparison_side=comparison_side
        )
        if resolved is None:
            raise GitRevisionComparisonError(
                "HEADをcommitへ解決できない。"
                "リポジトリにcommitが存在することを確認する。"
            )
        return resolved
    if value.startswith("refs/"):
        if not value.startswith(("refs/heads/", "refs/tags/")):
            raise GitRevisionComparisonError(
                "完全修飾refはrefs/heads/またはrefs/tags/を指定する。"
            )
        resolved = _try_resolve_commit(
            repository_root, value, comparison_side=comparison_side
        )
        if resolved is None:
            raise GitRevisionComparisonError(
                f"リビジョンをcommitへ解決できない: {value}"
            )
        return resolved

    branch = _try_resolve_commit(
        repository_root, f"refs/heads/{value}", comparison_side=comparison_side
    )
    tag = _try_resolve_commit(
        repository_root, f"refs/tags/{value}", comparison_side=comparison_side
    )
    if branch is not None and tag is not None:
        raise GitRevisionComparisonError(
            f"branchとtagに同名のリビジョンがあるため完全修飾名を指定する: {value}"
        )
    if branch is not None:
        return branch
    if tag is not None:
        return tag
    if COMMIT_ID_PATTERN.fullmatch(value):
        commit = _try_resolve_commit(
            repository_root, value, comparison_side=comparison_side
        )
        if commit is not None:
            return commit
    raise GitRevisionComparisonError(f"リビジョンをcommitへ解決できない: {value}")


def changed_asciidoc_files(
    repository_root: Path,
    before_commit: str,
    after_commit: str,
    *,
    enabled_suffixes: frozenset[str] = DOCUMENT_SUFFIXES,
) -> tuple[GitPageChange, ...]:
    """2つのcommitで直接A/M/Dとなった対応形式の通常文書を返す。

    Args:
        repository_root: 検証済みGitリポジトリルート。
        before_commit: 解決済み比較元commit ID。
        after_commit: 解決済み比較先commit ID。
        enabled_suffixes: 設定で有効な対応文書の拡張子。

    Raises:
        GitRevisionComparisonError: Git差分またはパスを安全に解釈できない場合。

    Returns:
        相対パス順のGit変更列。
    """
    result = _run_git(
        repository_root,
        "diff",
        "--name-status",
        "-z",
        "--no-ext-diff",
        "--no-renames",
        "--diff-filter=AMD",
        before_commit,
        after_commit,
        "--",
    )
    if result.returncode != 0:
        raise GitRevisionComparisonError("2リビジョン間のGit差分を取得できない。")
    values = result.stdout.split(b"\0")
    if values and values[-1] == b"":
        values.pop()
    if len(values) % 2:
        raise GitRevisionComparisonError("Git差分の出力形式を解釈できない。")

    status_map: dict[str, GitChangeStatus] = {
        "A": "added",
        "M": "modified",
        "D": "deleted",
    }
    changes: list[GitPageChange] = []
    for index in range(0, len(values), 2):
        job_context = current_job_context()
        if job_context is not None:
            job_context.raise_if_cancelled()
        status_text = values[index].decode("ascii", errors="strict")
        try:
            relative_path = values[index + 1].decode("utf-8", errors="surrogateescape")
        except UnicodeError as exc:
            raise GitRevisionComparisonError("Git管理パスを読み取れない。") from exc
        status = status_map.get(status_text)
        if status is None:
            raise GitRevisionComparisonError(
                f"未対応のGit変更種別を検出した: {status_text}"
            )
        path = _validated_source_path(relative_path)
        # 既存のcase-sensitive契約で対応文書を抽出する。
        if path.suffix not in DOCUMENT_SUFFIXES or path.suffix not in enabled_suffixes:
            continue
        if not _is_regular_change(
            repository_root,
            path.as_posix(),
            status,
            before_commit,
            after_commit,
        ):
            continue
        changes.append(
            GitPageChange(
                source_path=path.as_posix(),
                html_path=document_html_path(path).as_posix(),
                status=status,
            )
        )
    return tuple(
        sorted(changes, key=lambda change: (change.source_path, change.status))
    )


def prepare_git_revision_comparison(
    repository_path: Path,
    before_ref: str,
    after_ref: str,
    session_store: ComparisonSessionStore,
    *,
    converter: AsciidocConverter = convert_document,
    enabled_suffixes: frozenset[str] = DOCUMENT_SUFFIXES,
) -> ComparisonSession:
    """変更された複数文書を変換して比較セッションを作成する。

    Args:
        repository_path: 利用者が指定したGitリポジトリフォルダー。
        before_ref: 比較元リビジョン。
        after_ref: 比較先リビジョン。
        session_store: 生成物の所有権を引き継ぐセッションストア。
        converter: テスト時に差し替え可能な文書変換関数。
        enabled_suffixes: 設定で有効な対応文書の拡張子。

    Returns:
        登録済みの比較セッション。
    """
    # 設定で無効な形式を、変換・ランタイム準備より先に除外する。
    snapshot = create_git_revision_snapshot(
        repository_path, before_ref, after_ref, enabled_suffixes=enabled_suffixes
    )
    conversion_reports: list[ConversionReport] = []
    successful_html_paths: list[str] = []
    job_context = current_job_context()
    if job_context is not None:
        conversion_total = sum(
            2 if change.status == "modified" else 1 for change in snapshot.changes
        )
        job_context.begin_step(4, total_units=conversion_total)
    try:
        # 全文書で共有する実ランタイム障害は個別失敗へ縮退させない。
        # Markdownだけの比較はNode.jsランタイムを必要としない。
        if converter in (convert_asciidoc, convert_document) and any(
            Path(change.source_path).suffix == ".adoc" for change in snapshot.changes
        ):
            inspect_runtime(require_fixed_versions=False)
        for change in snapshot.changes:
            if job_context is not None:
                job_context.raise_if_cancelled()
            source_path = Path(change.source_path)
            html_path = Path(change.html_path)
            document_succeeded = True
            if change.status in {"modified", "deleted"}:
                document_succeeded = (
                    _convert_revision_source(
                        converter,
                        snapshot.head_root,
                        source_path,
                        html_path,
                        side="比較元",
                        conversion_reports=conversion_reports,
                    )
                    and document_succeeded
                )
                if job_context is not None:
                    job_context.advance()
            else:
                _remove_snapshot_html(snapshot.head_root / html_path)
            if change.status in {"modified", "added"}:
                document_succeeded = (
                    _convert_revision_source(
                        converter,
                        snapshot.current_root,
                        source_path,
                        html_path,
                        side="比較先",
                        conversion_reports=conversion_reports,
                    )
                    and document_succeeded
                )
                if job_context is not None:
                    job_context.advance()
            else:
                _remove_snapshot_html(snapshot.current_root / html_path)
            if document_succeeded:
                successful_html_paths.append(change.html_path)
            else:
                # 片側だけの出力をadded/deletedと誤判定させない。
                _remove_snapshot_html(snapshot.head_root / html_path)
                _remove_snapshot_html(snapshot.current_root / html_path)
        if job_context is not None:
            job_context.raise_if_cancelled()
        return session_store.create(
            snapshot,
            mode="git_revisions",
            relative_html_paths=tuple(successful_html_paths),
            git_changes=snapshot.changes,
            conversion_reports=tuple(conversion_reports),
            before_ref=snapshot.before_ref,
            after_ref=snapshot.after_ref,
            before_commit=snapshot.before_commit,
            after_commit=snapshot.after_commit,
        )
    except Exception:
        snapshot.close()
        raise


def _repository_root(repository_path: Path) -> Path:
    """利用者入力を検証し、Gitリポジトリルートを返す。

    Args:
        repository_path: 利用者が指定したフォルダー。

    Returns:
        正規化済みGitリポジトリルート。
    """
    try:
        candidate = repository_path.expanduser().resolve(strict=True)
    except OSError as exc:
        raise GitRevisionComparisonError(
            f"Gitリポジトリを読み取れない: {repository_path}"
        ) from exc
    if not candidate.is_dir():
        raise GitRevisionComparisonError(
            f"Gitリポジトリフォルダーではない: {repository_path}"
        )
    result = _run_git(candidate, "rev-parse", "--show-toplevel")
    if result.returncode != 0:
        raise GitRevisionComparisonError(
            "指定したフォルダーはGitリポジトリまたはworktreeではない。"
        )
    try:
        return Path(result.stdout.decode("utf-8").strip()).resolve(strict=True)
    except (OSError, UnicodeError) as exc:
        raise GitRevisionComparisonError("Gitリポジトリルートを読み取れない。") from exc


def _required_revision(value: str, label: str) -> str:
    """空ではないリビジョン入力を返す。

    Args:
        value: 入力値。
        label: エラーへ表示する項目名。

    Returns:
        前後空白を除いた入力値。
    """
    normalized = value.strip()
    if not normalized:
        raise GitRevisionComparisonError(f"{label}リビジョンを指定する。")
    return normalized


def _try_resolve_commit(
    repository_root: Path,
    revision: str,
    *,
    comparison_side: ComparisonSide | None = None,
) -> str | None:
    """指定refがcommitへ解決できる場合だけobject IDを返す。

    Args:
        repository_root: Gitリポジトリルート。
        revision: 検証対象refまたはcommit ID。
        comparison_side: 比較元・比較先の区別。

    Returns:
        完全なobject ID。解決できない場合はNone。

    Raises:
        GitRevisionComparisonError: 存在確認や既存refのcommit解決に失敗した場合。
    """
    # ref不在とGit障害を分け、障害時に同名tag等を採用しない。
    is_ref = revision.startswith("refs/")
    if is_ref:
        _log_revision_resolution(revision, comparison_side, "show-ref")
        existence = _run_git(
            repository_root, "show-ref", "--verify", "--quiet", "--", revision
        )
        if existence.returncode == 1:
            return None
        if existence.returncode != 0:
            _log_revision_resolution(
                revision,
                comparison_side,
                "show-ref",
                existence.returncode,
            )
            raise GitRevisionComparisonError(
                f"リビジョンの存在を確認できない: {revision}"
            )
    _log_revision_resolution(revision, comparison_side, "rev-parse")
    result = _run_git(
        repository_root,
        "rev-parse",
        "--verify",
        "--quiet",
        "--end-of-options",
        f"{revision}^{{commit}}",
    )
    if result.returncode != 0:
        if not is_ref and result.returncode == 1:
            if revision == "HEAD":
                _log_revision_resolution(
                    revision,
                    comparison_side,
                    "rev-parse",
                    result.returncode,
                )
            return None
        _log_revision_resolution(
            revision,
            comparison_side,
            "rev-parse",
            result.returncode,
        )
        raise GitRevisionComparisonError(
            f"リビジョンをcommitへ解決できない: {revision}"
        )
    value = result.stdout.decode("ascii", errors="strict").strip()
    if not value:
        raise GitRevisionComparisonError(f"Gitのcommit IDを読み取れない: {revision}")
    return value


def _log_revision_resolution(
    revision: str,
    comparison_side: ComparisonSide | None,
    operation: str,
    returncode: int | None = None,
) -> None:
    """Gitの入力値を公開せず、リビジョンの解決状況を分類して記録する。

    Args:
        revision: 検証対象refまたはcommit ID。ログには種別だけを出す。
        comparison_side: 比較元・比較先の区別。
        operation: 固定したGit処理名。
        returncode: 失敗時の子プロセス終了コード。開始時はNone。
    """
    if revision == "HEAD":
        ref_kind = "head"
    elif revision.startswith("refs/heads/"):
        ref_kind = "branch"
    elif revision.startswith("refs/tags/"):
        ref_kind = "tag"
    else:
        ref_kind = "commit"
    context = current_job_context()
    job_id = context.job_id if context is not None else "-"
    if returncode is None:
        LOGGER.info(
            "Git revision resolution started job=%s side=%s ref_kind=%s operation=%s",
            job_id,
            comparison_side or "-",
            ref_kind,
            operation,
        )
    else:
        LOGGER.warning(
            "Git revision resolution failed job=%s side=%s ref_kind=%s "
            "operation=%s returncode=%d signal=%s",
            job_id,
            comparison_side or "-",
            ref_kind,
            operation,
            returncode,
            process_exit_signal(returncode),
        )


def _validated_source_path(value: str) -> Path:
    """Git差分のパスを安全な相対パスとして検証する。

    Args:
        value: Git差分から取得したPOSIXパス。

    Returns:
        検証済み相対パス。
    """
    try:
        safe = _validated_relative_archive_path(value)
    except GitAsciidocError as exc:
        raise GitRevisionComparisonError(
            str(exc).replace("HEADアーカイブ", "Git差分")
        ) from exc
    return Path(*safe.parts)


def _is_regular_change(
    repository_root: Path,
    relative_path: str,
    status: GitChangeStatus,
    before_commit: str,
    after_commit: str,
) -> bool:
    """変更種別で存在する側がGitの通常ファイルか返す。

    Args:
        repository_root: Gitリポジトリルート。
        relative_path: 検証済み相対パス。
        status: Git変更種別。
        before_commit: 比較元commit ID。
        after_commit: 比較先commit ID。

    Returns:
        変換対象の通常ファイルである場合はTrue。
    """
    revisions = {
        "added": (after_commit,),
        "deleted": (before_commit,),
        "modified": (before_commit, after_commit),
    }[status]
    return all(
        _git_file_mode(repository_root, revision, relative_path) in {"100644", "100755"}
        for revision in revisions
    )


def _git_file_mode(repository_root: Path, revision: str, relative_path: str) -> str:
    """commit tree内のパスに対するGit file modeを返す。

    Args:
        repository_root: Gitリポジトリルート。
        revision: 解決済みcommit ID。
        relative_path: 検証済み相対パス。

    Returns:
        Git treeのmode。存在しない場合は空文字。
    """
    result = _run_git(
        repository_root,
        "ls-tree",
        "-z",
        revision,
        "--",
        relative_path,
    )
    if result.returncode != 0:
        raise GitRevisionComparisonError(
            f"Git管理ファイルの種別を確認できない: {relative_path}"
        )
    if not result.stdout:
        return ""
    return result.stdout.split(b" ", 1)[0].decode("ascii", errors="strict")


def _extract_revision(
    repository_root: Path,
    destination: Path,
    revision: str,
    side: str,
) -> None:
    """既存の安全なGit archive処理で指定commitを展開する。

    Args:
        repository_root: Gitリポジトリルート。
        destination: 展開先。
        revision: 解決済みcommit ID。
        side: エラーへ表示する比較側。
    """
    try:
        _extract_head_archive(repository_root, destination, revision=revision)
    except GitAsciidocError as exc:
        raise GitRevisionComparisonError(f"{side}スナップショットの{exc}") from exc


def _convert_revision_source(
    converter: AsciidocConverter,
    root: Path,
    source_path: Path,
    html_path: Path,
    *,
    side: str,
    conversion_reports: list[ConversionReport],
) -> bool:
    """一つの文書を変換し、側・パス付き診断を蓄積する。

    Args:
        converter: 文書変換関数。
        root: 対象commitのスナップショットルート。
        source_path: 文書相対パス。
        html_path: HTML出力相対パス。
        side: 比較元または比較先の表示名。
        conversion_reports: 変換状態と診断の追加先。

    Returns:
        HTML差分へ渡せる変換結果を得た場合はTrue。

    Raises:
        AsciidoctorRuntimeUnavailableError: 共通ランタイムを利用できない場合。
    """
    try:
        result = converter(
            root / source_path,
            base_dir=root,
            output_file=root / html_path,
        )
    except AsciidoctorRuntimeUnavailableError:
        # 共通ランタイムの障害は後続文書も変換できないため比較全体を中止する。
        raise
    except AsciidoctorRuntimeError as exc:
        conversion_reports.append(
            create_failed_conversion_report(
                exc,
                side="before" if side == "比較元" else "after",
                side_label=side,
                source_path=source_path.as_posix(),
            )
        )
        return False
    conversion_reports.append(
        create_conversion_report(
            result,
            side="before" if side == "比較元" else "after",
            side_label=side,
            source_path=source_path.as_posix(),
        )
    )
    return True


def _remove_snapshot_html(path: Path) -> None:
    """存在しない側に元からある同名HTMLを一時領域だけから除去する。

    Args:
        path: 一時スナップショット内のHTMLパス。
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise GitRevisionComparisonError(
            f"比較対象外の一時HTMLを除去できない: {path.name}"
        ) from exc
