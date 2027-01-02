"""Git管理されたAsciiDocのHEAD版と作業ツリー版を安全に複製する。"""

from __future__ import annotations

from dataclasses import dataclass
import io
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import stat
import subprocess
import tarfile
import tempfile
from time import perf_counter

from markup_diff_review.comparison_job import current_job_context
from markup_diff_review.document_conversion import DOCUMENT_SUFFIXES
from markup_diff_review.logging_config import get_logger
from markup_diff_review.subprocess_config import subprocess_creation_flags

LOGGER = get_logger(__name__)


class GitAsciidocError(RuntimeError):
    """Git管理AsciiDoc比較を開始できない場合の利用者向けエラーである。"""


@dataclass(frozen=True, slots=True)
class GitComparisonSnapshot:
    """同一リポジトリから作成したHEAD版と作業ツリー版を保持する。"""

    temporary_root: Path
    head_root: Path
    current_root: Path
    repository_root: Path
    relative_source: Path
    head_commit: str
    source_exists_at_head: bool

    def close(self) -> None:
        """比較用一時ディレクトリを破棄する。

        Args:
            なし。
        """
        shutil.rmtree(self.temporary_root, ignore_errors=True)


def create_git_comparison_snapshot(
    source_file: Path,
    *,
    consistency_attempts: int = 3,
) -> GitComparisonSnapshot:
    """AsciiDocを含むGitリポジトリのHEAD版と作業ツリー版を作成する。

    Args:
        source_file: 比較対象のAsciiDocファイル。
        consistency_attempts: 作業ツリーの整合コピーを試行する上限。

    Raises:
        GitAsciidocError: 入力、Git状態、または安全性を検証できない場合。

    Returns:
        呼び出し側が破棄する比較用スナップショット。
    """
    job_context = current_job_context()
    if job_context is not None:
        job_context.begin_step(1)
    started_at = perf_counter()
    source = _validated_source_file(source_file)
    repository_root = _repository_root(source)
    try:
        relative_source = source.relative_to(repository_root)
    except ValueError as exc:
        raise GitAsciidocError(
            "選択したAsciiDocは検出したGitリポジトリの外部にある。"
        ) from exc
    relative_source_text = relative_source.as_posix()
    LOGGER.info(
        "Git AsciiDoc snapshot started repository=%s source=%s",
        repository_root,
        relative_source_text,
    )
    _reject_ignored_source(repository_root, relative_source_text)
    head_commit = _git_text(
        repository_root,
        "rev-parse",
        "--verify",
        "HEAD^{commit}",
        failure_message="HEADコミットを取得できない。コミット済みのリポジトリを指定する。",
    )

    if job_context is not None:
        job_context.begin_step(2)
    temporary_root = Path(tempfile.mkdtemp(prefix="markup-diff-review-git-"))
    head_root = temporary_root / "head"
    current_root = temporary_root / "current"
    head_root.mkdir()
    current_root.mkdir()
    try:
        _extract_head_archive(repository_root, head_root, revision=head_commit)
        _copy_consistent_worktree(
            repository_root,
            current_root,
            attempts=consistency_attempts,
        )
        source_exists_at_head = _git_path_exists_at_head(
            repository_root,
            relative_source_text,
            revision=head_commit,
        )
    except Exception:
        shutil.rmtree(temporary_root, ignore_errors=True)
        raise

    snapshot = GitComparisonSnapshot(
        temporary_root=temporary_root,
        head_root=head_root,
        current_root=current_root,
        repository_root=repository_root,
        relative_source=relative_source,
        head_commit=head_commit,
        source_exists_at_head=source_exists_at_head,
    )
    LOGGER.info(
        (
            "Git AsciiDoc snapshot completed source=%s head_commit=%s "
            "head_present=%s elapsed_ms=%.1f"
        ),
        relative_source_text,
        head_commit[:12],
        source_exists_at_head,
        (perf_counter() - started_at) * 1000,
    )
    return snapshot


def _validated_source_file(source_file: Path) -> Path:
    """比較対象ファイルを正規化して検証する。

    Args:
        source_file: 利用者が選択したファイル。

    Returns:
        実在する正規化済みパス。
    """
    try:
        source = source_file.expanduser().resolve(strict=True)
    except OSError as exc:
        raise GitAsciidocError(
            f"AsciiDocファイルを読み取れない: {source_file}"
        ) from exc
    if not source.is_file():
        raise GitAsciidocError(f"AsciiDocファイルではない: {source_file}")
    # GitスナップショットはAsciiDocとMarkdownで共用する。
    if source.suffix.lower() not in DOCUMENT_SUFFIXES:
        raise GitAsciidocError("拡張子が.adoc、.md、.markdownの文書を指定する。")
    return source


def _repository_root(source: Path) -> Path:
    """比較対象を含むGitリポジトリルートを返す。

    Args:
        source: 正規化済みAsciiDocファイル。

    Returns:
        正規化済みリポジトリルート。
    """
    root = _git_text(
        source.parent,
        "rev-parse",
        "--show-toplevel",
        failure_message="選択したAsciiDocはGitリポジトリで管理されていない。",
    )
    return Path(root).resolve(strict=True)


def _reject_ignored_source(repository_root: Path, relative_source: str) -> None:
    """ignore対象の入力ファイルを比較対象から除外する。

    Args:
        repository_root: Gitリポジトリルート。
        relative_source: 入力ファイルのPOSIX相対パス。
    """
    result = _run_git(repository_root, "check-ignore", "--quiet", "--", relative_source)
    if result.returncode == 0:
        raise GitAsciidocError("選択したAsciiDocはGitのignore対象である。")
    if result.returncode not in {0, 1}:
        raise GitAsciidocError("Gitのignore状態を確認できない。")


def _extract_head_archive(
    repository_root: Path,
    destination: Path,
    *,
    revision: str = "HEAD",
) -> None:
    """HEADの追跡ファイルを検証済みtarから展開する。

    Args:
        repository_root: Gitリポジトリルート。
        destination: HEAD版の展開先。
        revision: 競合するHEAD更新の影響を受けないcommit ID。
    """
    result = _run_git(repository_root, "archive", "--format=tar", revision)
    if result.returncode != 0:
        raise GitAsciidocError("HEADスナップショットを作成できない。")
    try:
        with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as archive:
            for member in archive.getmembers():
                _raise_if_job_cancelled()
                _validate_archive_member(member)
            # Python 3.12のdata filterでもデバイスや展開先外パスを拒否する。
            archive.extractall(destination, filter="data")
    except (OSError, tarfile.TarError, ValueError) as exc:
        raise GitAsciidocError("HEADアーカイブを安全に展開できない。") from exc


def _validate_archive_member(member: tarfile.TarInfo) -> None:
    """tarメンバーとリンク先が展開先の内側に収まることを検証する。

    Args:
        member: Git archiveに含まれるtarメンバー。
    """
    member_path = _validated_relative_archive_path(member.name)
    if member.isdev() or member.isfifo():
        raise GitAsciidocError("HEADアーカイブに特殊ファイルが含まれている。")
    if member.issym():
        link_path = PurePosixPath(member.linkname)
        if link_path.is_absolute() or PureWindowsPath(member.linkname).is_absolute():
            raise GitAsciidocError("HEADアーカイブに外部向けシンボリックリンクがある。")
        _validated_relative_archive_path((member_path.parent / link_path).as_posix())
    elif member.islnk():
        _validated_relative_archive_path(member.linkname)


def _validated_relative_archive_path(value: str) -> PurePosixPath:
    """アーカイブ内パスを安全なPOSIX相対パスとして検証する。

    Args:
        value: 検証するアーカイブ内パス。

    Returns:
        正規化可能なPOSIX相対パス。
    """
    if not value or "\\" in value or "\x00" in value:
        raise GitAsciidocError("HEADアーカイブに不正なパスが含まれている。")
    path = PurePosixPath(value)
    windows_path = PureWindowsPath(value)
    if path.is_absolute() or windows_path.is_absolute() or windows_path.drive:
        raise GitAsciidocError("HEADアーカイブに絶対パスが含まれている。")
    depth = 0
    for part in path.parts:
        if part in {"", "."}:
            continue
        if part == "..":
            depth -= 1
            if depth < 0:
                raise GitAsciidocError("HEADアーカイブが展開先の外部を参照している。")
        else:
            depth += 1
    return path


def _copy_consistent_worktree(
    repository_root: Path,
    destination: Path,
    *,
    attempts: int,
) -> None:
    """追跡・未追跡かつ非ignoreの作業ツリーを整合するまでコピーする。

    Args:
        repository_root: Gitリポジトリルート。
        destination: 作業ツリー版のコピー先。
        attempts: ファイル変化時の最大試行回数。
    """
    if attempts < 1:
        raise ValueError("attempts must be positive")
    for _ in range(attempts):
        paths = _worktree_paths(repository_root)
        before = _worktree_fingerprint(repository_root, paths)
        shutil.rmtree(destination, ignore_errors=True)
        destination.mkdir(parents=True)
        _copy_worktree_files(repository_root, destination, paths)
        after_paths = _worktree_paths(repository_root)
        after = _worktree_fingerprint(repository_root, after_paths)
        if paths == after_paths and before == after:
            return
    raise GitAsciidocError(
        "比較準備中に作業ツリーが更新され続けたため、整合するコピーを作成できない。"
    )


def _worktree_paths(repository_root: Path) -> tuple[str, ...]:
    """現在版に含める追跡・未追跡かつ非ignoreのパスを返す。

    Args:
        repository_root: Gitリポジトリルート。

    Returns:
        POSIX相対パスの安定ソート済みタプル。
    """
    result = _run_git(
        repository_root,
        "ls-files",
        "-z",
        "--cached",
        "--others",
        "--exclude-standard",
    )
    if result.returncode != 0:
        raise GitAsciidocError("作業ツリーのファイル一覧を取得できない。")
    try:
        decoded = result.stdout.decode("utf-8", errors="surrogateescape")
    except UnicodeError as exc:
        raise GitAsciidocError("Git管理パスを読み取れない。") from exc
    paths = tuple(sorted(path for path in decoded.split("\0") if path))
    for path in paths:
        _validated_relative_archive_path(path)
    return paths


def _worktree_fingerprint(
    repository_root: Path,
    paths: tuple[str, ...],
) -> tuple[tuple[str, int, int, int, str], ...]:
    """コピー前後の変化検出に使う軽量なファイル情報を返す。

    Args:
        repository_root: Gitリポジトリルート。
        paths: 検査対象の相対パス。

    Returns:
        パス、種別、サイズ、更新時刻、リンク先のタプル。
    """
    fingerprints: list[tuple[str, int, int, int, str]] = []
    for relative_path in paths:
        _raise_if_job_cancelled()
        path = repository_root / Path(relative_path)
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            # 削除済み追跡ファイルは現在版に含めず、一覧の再取得で変化を判定する。
            continue
        link_target = path.readlink().as_posix() if path.is_symlink() else ""
        fingerprints.append(
            (
                relative_path,
                stat.S_IFMT(metadata.st_mode),
                metadata.st_size,
                metadata.st_mtime_ns,
                link_target,
            )
        )
    return tuple(fingerprints)


def _copy_worktree_files(
    repository_root: Path,
    destination: Path,
    paths: tuple[str, ...],
) -> None:
    """検証済みの作業ツリーファイルを一時領域へコピーする。

    Args:
        repository_root: Gitリポジトリルート。
        destination: コピー先ルート。
        paths: コピー対象の相対パス。
    """
    for relative_path in paths:
        _raise_if_job_cancelled()
        source = repository_root / Path(relative_path)
        if not source.exists():
            continue
        try:
            resolved_source = source.resolve(strict=True)
            resolved_source.relative_to(repository_root)
        except (OSError, ValueError) as exc:
            raise GitAsciidocError(
                f"リポジトリ外部を参照するファイルは比較できない: {relative_path}"
            ) from exc
        target = destination / Path(relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if resolved_source.is_file():
            # シンボリックリンクは検証後に内容をコピーし、一時領域外への参照を残さない。
            shutil.copy2(resolved_source, target)


def _git_path_exists_at_head(
    repository_root: Path,
    relative_path: str,
    *,
    revision: str = "HEAD",
) -> bool:
    """対象パスがHEADコミットに通常ファイルとして存在するか返す。

    Args:
        repository_root: Gitリポジトリルート。
        relative_path: 対象のPOSIX相対パス。
        revision: 検査対象のcommit ID。

    Returns:
        HEADに存在する場合はTrue。
    """
    result = _run_git(repository_root, "cat-file", "-e", f"{revision}:{relative_path}")
    if result.returncode == 0:
        return True
    if result.returncode == 128:
        return False
    raise GitAsciidocError("HEADに比較対象が存在するか確認できない。")


def _git_text(
    repository_root: Path,
    *arguments: str,
    failure_message: str,
) -> str:
    """GitコマンドのUTF-8標準出力を返す。

    Args:
        repository_root: Gitコマンドの作業ディレクトリ。
        arguments: gitへ渡す引数。
        failure_message: 失敗時の利用者向けメッセージ。

    Returns:
        前後空白を除いた標準出力。
    """
    result = _run_git(repository_root, *arguments)
    if result.returncode != 0:
        raise GitAsciidocError(failure_message)
    return result.stdout.decode("utf-8", errors="replace").strip()


def _run_git(
    repository_root: Path, *arguments: str
) -> subprocess.CompletedProcess[bytes]:
    """シェルを介さずGitコマンドを実行する。

    Args:
        repository_root: Gitコマンドの作業ディレクトリ。
        arguments: gitへ渡す引数。

    Returns:
        バイト列を保持する完了結果。
    """
    command = ("git", "-C", str(repository_root), *arguments)
    job_context = current_job_context()
    try:
        if job_context is not None:
            return job_context.run_subprocess(
                command,
                check=False,
                capture_output=True,
                creationflags=subprocess_creation_flags(),
                diagnostic_operation="git",
            )
        return subprocess.run(
            command,
            check=False,
            capture_output=True,
            # 両方のGit比較方式で全Git子プロセスの窓を抑止する。
            creationflags=subprocess_creation_flags(),
        )
    except OSError as exc:
        raise GitAsciidocError("Gitコマンドを起動できない。") from exc


def _raise_if_job_cancelled() -> None:
    """比較ジョブ内で実行中の場合だけ中止状態を確認する。"""
    job_context = current_job_context()
    if job_context is not None:
        job_context.raise_if_cancelled()
