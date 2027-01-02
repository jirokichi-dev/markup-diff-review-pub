"""Gitの2リビジョン間にあるAsciiDoc一括比較を検証する。"""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from markup_diff_review import git_asciidoc
from markup_diff_review import git_revision_comparison as revision_module
from markup_diff_review.asciidoctor_runtime import (
    AsciidoctorRuntimeError,
    AsciidoctorRuntimeUnavailableError,
    ConversionDiagnostic,
    ConversionResult,
)
from markup_diff_review.comparison_session import ComparisonSessionStore
from markup_diff_review.git_revision_comparison import (
    GitRevisionComparisonError,
    changed_asciidoc_files,
    create_git_revision_snapshot,
    prepare_git_revision_comparison,
    resolve_revision,
)


@pytest.mark.scenario("ADR-SC-012")
def test_adr_sc_012_resolves_refs_and_detects_direct_adoc_changes(
    tmp_path: Path,
) -> None:
    """ADR-SC-012: refを解決し、直接A/M/Dとなった.adocだけを抽出する。"""
    repository, before_commit, after_commit = _revision_repository(tmp_path)

    assert resolve_revision(repository, "before") == before_commit
    assert resolve_revision(repository, "after-tag") == after_commit
    assert resolve_revision(repository, before_commit[:12]) == before_commit
    _git(repository, "tag", "-a", "annotated", "-m", "annotated tag", after_commit)
    assert resolve_revision(repository, "annotated") == after_commit
    _git(
        repository,
        "tag",
        "tree-tag",
        _git_output(repository, "rev-parse", "HEAD^{tree}"),
    )
    with pytest.raises(GitRevisionComparisonError, match="commitへ解決できない"):
        resolve_revision(repository, "tree-tag")

    changes = changed_asciidoc_files(repository, before_commit, after_commit)
    assert [(change.source_path, change.status) for change in changes] == [
        ("README.md", "modified"),
        ("docs/added.adoc", "added"),
        ("docs/deleted.adoc", "deleted"),
        ("docs/modified.adoc", "modified"),
        ("docs/renamed-new.adoc", "added"),
        ("docs/renamed-old.adoc", "deleted"),
        ("docs/rendered-same.adoc", "modified"),
    ]
    assert all(change.source_path != "docs/parent.adoc" for change in changes)


@pytest.mark.scenario("ADR-SC-012")
def test_adr_sc_012_resolves_head_for_both_sides_and_rejects_unborn_head(
    tmp_path: Path,
) -> None:
    """ADR-SC-012: 両入力とdetached HEADを解決し、unborn HEADを拒否する。"""
    repository, before_commit, after_commit = _revision_repository(tmp_path)

    before_snapshot = create_git_revision_snapshot(repository, "HEAD", before_commit)
    try:
        assert before_snapshot.before_commit == after_commit
        assert before_snapshot.after_commit == before_commit
    finally:
        before_snapshot.close()

    after_snapshot = create_git_revision_snapshot(repository, before_commit, "HEAD")
    try:
        assert after_snapshot.before_commit == before_commit
        assert after_snapshot.after_commit == after_commit
    finally:
        after_snapshot.close()

    _git(repository, "checkout", "--detach", after_commit)
    assert resolve_revision(repository, "HEAD") == after_commit

    unborn_repository = tmp_path / "unborn-repository"
    unborn_repository.mkdir()
    _git(unborn_repository, "init", "-b", "main")
    with pytest.raises(
        GitRevisionComparisonError,
        match="HEADをcommitへ解決できない.*commitが存在する",
    ):
        resolve_revision(unborn_repository, "HEAD")


@pytest.mark.scenario("ADR-SC-012")
@pytest.mark.parametrize("after_ref", ("HEAD", "moving-branch"))
def test_adr_sc_012_freezes_resolved_commit_when_head_or_branch_moves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    after_ref: str,
) -> None:
    """ADR-SC-012: HEAD・branch移動後も解決済みcommitで展開する。"""
    repository, before_commit, after_commit = _revision_repository(tmp_path)
    if after_ref != "HEAD":
        _git(repository, "checkout", "-b", after_ref, after_commit)
    original_extract = revision_module._extract_revision
    moved_commits: list[str] = []

    def extract_and_move_head(
        repository_root: Path,
        destination: Path,
        revision: str,
        side: str,
    ) -> None:
        """比較元展開後にHEADを移動して比較先のcommit固定を検証する。

        Args:
            repository_root: Gitリポジトリルート。
            destination: commit treeの展開先。
            revision: 解決済みcommit ID。
            side: 比較元または比較先の表示名。
        """
        original_extract(repository_root, destination, revision, side)
        if side == "比較元":
            moved_source = repository_root / "docs" / "moved-after-start.adoc"
            moved_source.write_text("= Moved after start\n", encoding="utf-8")
            _git(repository_root, "add", "docs/moved-after-start.adoc")
            _git(repository_root, "commit", "-m", "move head after comparison start")
            moved_commits.append(_git_output(repository_root, "rev-parse", "HEAD"))

    monkeypatch.setattr(revision_module, "_extract_revision", extract_and_move_head)

    snapshot = create_git_revision_snapshot(repository, before_commit, after_ref)
    try:
        assert moved_commits and moved_commits[0] != after_commit
        assert snapshot.after_commit == after_commit
        assert not (snapshot.current_root / "docs" / "moved-after-start.adoc").exists()
    finally:
        snapshot.close()


@pytest.mark.scenario("ADR-SC-012")
def test_adr_sc_012_rejects_ambiguous_and_unsafe_revisions(tmp_path: Path) -> None:
    """ADR-SC-012: 同名branch/tag、未許可ref、非通常.adocを対象外にする。"""
    repository, before_commit, after_commit = _revision_repository(tmp_path)
    _git(repository, "branch", "ambiguous", before_commit)
    _git(repository, "tag", "ambiguous", after_commit)

    with pytest.raises(GitRevisionComparisonError, match="完全修飾名"):
        resolve_revision(repository, "ambiguous")
    assert resolve_revision(repository, "refs/heads/ambiguous") == before_commit
    assert resolve_revision(repository, "refs/tags/ambiguous") == after_commit
    with pytest.raises(GitRevisionComparisonError, match="refs/heads"):
        resolve_revision(repository, "refs/remotes/origin/main")
    with pytest.raises(GitRevisionComparisonError, match="解決できない"):
        resolve_revision(repository, "HEAD~1")
    with pytest.raises(GitRevisionComparisonError, match="解決できない"):
        resolve_revision(repository, "HEAD^")
    with pytest.raises(GitRevisionComparisonError, match="解決できない"):
        resolve_revision(repository, "@")
    with pytest.raises(GitRevisionComparisonError, match="解決できない"):
        resolve_revision(repository, "before..HEAD")

    link = repository / "docs" / "linked.adoc"
    link.symlink_to("modified.adoc")
    _git(repository, "add", "docs/linked.adoc")
    _git(repository, "commit", "-m", "add symlink")
    linked_commit = _git_output(repository, "rev-parse", "HEAD")
    changes = changed_asciidoc_files(repository, after_commit, linked_commit)
    assert all(change.source_path != "docs/linked.adoc" for change in changes)


@pytest.mark.scenario("ADR-SC-012")
def test_adr_sc_012_prepares_multiple_pages_without_mutating_repository(
    tmp_path: Path,
) -> None:
    """ADR-SC-012: 複数ページを変換し、元リポジトリ状態を変更しない。"""
    repository, before_commit, after_commit = _revision_repository(tmp_path)
    original_branch = _git_output(repository, "branch", "--show-current")
    original_status = _git_output(repository, "status", "--porcelain=v1")
    store = ComparisonSessionStore(max_sessions=1)

    def fake_converter(
        source_file: Path,
        *,
        base_dir: Path,
        output_file: Path,
    ) -> ConversionResult:
        """AsciiDoc本文を安全な最小HTMLへ変換する。

        Args:
            source_file: 変換元AsciiDoc。
            base_dir: 対象commit treeのルート。
            output_file: HTML出力先。

        Returns:
            テスト用変換結果。
        """
        assert source_file.is_relative_to(base_dir)
        visible_lines = [
            line
            for line in source_file.read_text(encoding="utf-8").splitlines()
            if not line.startswith("//")
        ]
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(
            f"<html><body><article class='doc'><p>{' '.join(visible_lines)}</p>"
            "</article></body></html>",
            encoding="utf-8",
        )
        return ConversionResult(output_file=output_file)

    try:
        session = prepare_git_revision_comparison(
            repository,
            before_commit,
            after_commit,
            store,
            converter=fake_converter,
        )
        assert session.mode == "git_revisions"
        assert len(session.relative_html_paths) == 7
        assert session.before_commit == before_commit
        assert session.after_commit == after_commit
        assert not (session.snapshot.head_root / "docs/added.html").exists()
        assert not (session.snapshot.current_root / "docs/deleted.html").exists()
        assert (session.snapshot.head_root / "docs/modified.html").is_file()
        assert (session.snapshot.current_root / "docs/modified.html").is_file()
        assert (session.snapshot.head_root / "docs/rendered-same.html").read_text(
            encoding="utf-8"
        ) == (session.snapshot.current_root / "docs/rendered-same.html").read_text(
            encoding="utf-8"
        )
        assert _git_output(repository, "branch", "--show-current") == original_branch
        assert _git_output(repository, "status", "--porcelain=v1") == original_status
    finally:
        store.close()


@pytest.mark.scenario("ADR-SC-034")
def test_adr_sc_034_keeps_degraded_reports_for_multiple_documents(
    tmp_path: Path,
) -> None:
    """ADR-SC-034: 複数文書でもdegradedの側・パス・診断を保持して継続する。"""
    repository, before_commit, after_commit = _revision_repository(tmp_path)
    store = ComparisonSessionStore()

    def fake_converter(
        source_file: Path,
        *,
        base_dir: Path,
        output_file: Path,
    ) -> ConversionResult:
        """特定の比較先文書だけdegradedとしてHTMLを生成する。

        Args:
            source_file: 変換元AsciiDoc。
            base_dir: 対象commit treeのルート。
            output_file: HTML出力先。

        Returns:
            テスト用変換結果。
        """
        degraded = base_dir.name == "after" and source_file.name == "modified.adoc"
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text("<html><body>converted</body></html>", encoding="utf-8")
        return ConversionResult(
            output_file=output_file,
            status="degraded" if degraded else "success",
            diagnostics=(
                (ConversionDiagnostic("ERROR", "recoverable include error"),)
                if degraded
                else ()
            ),
        )

    try:
        session = prepare_git_revision_comparison(
            repository,
            before_commit,
            after_commit,
            store,
            converter=fake_converter,
        )
        degraded_reports = [
            report
            for report in session.conversion_reports
            if report.status == "degraded"
        ]
        assert len(session.relative_html_paths) == 7
        assert len(degraded_reports) == 1
        assert degraded_reports[0].side == "after"
        assert degraded_reports[0].side_label == "比較先"
        assert degraded_reports[0].source_path == "docs/modified.adoc"
        assert degraded_reports[0].diagnostics[0].severity == "ERROR"
    finally:
        store.close()


@pytest.mark.scenario("ADR-SC-035")
def test_adr_sc_035_keeps_partial_results_when_document_conversion_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-035: 片側の失敗を記録し、残りの文書を最後まで変換する。"""
    repository, before_commit, after_commit = _revision_repository(tmp_path)
    temporary_root = tmp_path / "revision-snapshot"
    temporary_root.mkdir()
    monkeypatch.setattr(
        revision_module.tempfile,
        "mkdtemp",
        lambda **kwargs: str(temporary_root),
    )
    store = ComparisonSessionStore()
    converted: list[tuple[str, str]] = []

    def failing_converter(
        source_file: Path,
        *,
        base_dir: Path,
        output_file: Path,
    ) -> ConversionResult:
        """途中HTMLを残して特定の比較先だけ失敗させる。

        Args:
            source_file: 変換元AsciiDoc。
            base_dir: 対象commit treeのルート。
            output_file: HTML出力先。

        Returns:
            失敗対象以外のテスト用変換結果。

        Raises:
            AsciidoctorRuntimeError: modified文書の比較先を変換する場合。
        """
        converted.append((base_dir.name, source_file.name))
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text("<html><body>partial</body></html>", encoding="utf-8")
        if base_dir.name == "after" and source_file.name == "modified.adoc":
            raise AsciidoctorRuntimeError("fatal conversion")
        output_file.write_text("<html><body>converted</body></html>", encoding="utf-8")
        return ConversionResult(output_file=output_file)

    try:
        session = prepare_git_revision_comparison(
            repository,
            before_commit,
            after_commit,
            store,
            converter=failing_converter,
        )

        assert "docs/modified.html" not in session.relative_html_paths
        assert len(session.relative_html_paths) == 6
        assert ("before", "modified.adoc") in converted
        assert ("after", "modified.adoc") in converted
        assert ("after", "rendered-same.adoc") in converted
        failed_reports = [
            report for report in session.conversion_reports if report.status == "failed"
        ]
        assert len(failed_reports) == 1
        assert failed_reports[0].side == "after"
        assert failed_reports[0].side_label == "比較先"
        assert failed_reports[0].source_path == "docs/modified.adoc"
        assert failed_reports[0].failure_reason == "fatal conversion"
        assert not (session.snapshot.head_root / "docs/modified.html").exists()
        assert not (session.snapshot.current_root / "docs/modified.html").exists()
    finally:
        store.close()
    assert not temporary_root.exists()


@pytest.mark.scenario("ADR-SC-035")
def test_adr_sc_035_keeps_session_when_all_documents_fail(tmp_path: Path) -> None:
    """ADR-SC-035: 全件failedでも理由を持つ比較セッションを確定する。"""
    repository, before_commit, after_commit = _revision_repository(tmp_path)
    store = ComparisonSessionStore()

    def failing_converter(
        source_file: Path,
        *,
        base_dir: Path,
        output_file: Path,
    ) -> ConversionResult:
        """すべての文書変換を文書固有理由で失敗させる。

        Args:
            source_file: 変換元AsciiDoc。
            base_dir: 対象commit treeのルート。
            output_file: HTML出力先。

        Raises:
            AsciidoctorRuntimeError: すべての呼び出し。
        """
        raise AsciidoctorRuntimeError(f"invalid document: {source_file.name}")

    session = prepare_git_revision_comparison(
        repository,
        before_commit,
        after_commit,
        store,
        converter=failing_converter,
    )
    temporary_root = session.snapshot.head_root.parent
    try:
        assert session.relative_html_paths == ()
        assert len(session.conversion_reports) == 10
        assert all(report.status == "failed" for report in session.conversion_reports)
        assert temporary_root.exists()
    finally:
        store.close()
    assert not temporary_root.exists()


@pytest.mark.scenario("ADR-SC-035")
def test_adr_sc_035_discards_snapshot_for_shared_runtime_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-035: 共通ランタイム障害では比較全体と一時結果を破棄する。"""
    repository, before_commit, after_commit = _revision_repository(tmp_path)
    temporary_root = tmp_path / "revision-snapshot"
    temporary_root.mkdir()
    monkeypatch.setattr(
        revision_module.tempfile,
        "mkdtemp",
        lambda **kwargs: str(temporary_root),
    )
    store = ComparisonSessionStore()

    def unavailable_runtime(*, require_fixed_versions: bool) -> None:
        """共通Node.jsランタイムの事前診断失敗を模擬する。

        Args:
            require_fixed_versions: 開発時の固定版一致を要求するか。

        Raises:
            AsciidoctorRuntimeUnavailableError: すべての呼び出し。
        """
        assert require_fixed_versions is False
        raise AsciidoctorRuntimeUnavailableError("Node.js unavailable")

    monkeypatch.setattr(revision_module, "inspect_runtime", unavailable_runtime)
    with pytest.raises(AsciidoctorRuntimeUnavailableError, match="unavailable"):
        prepare_git_revision_comparison(
            repository,
            before_commit,
            after_commit,
            store,
        )

    assert not store._sessions
    assert not temporary_root.exists()


@pytest.mark.scenario("ADR-SC-012")
@pytest.mark.parametrize("broken_kind", ["branch", "tag"])
def test_adr_sc_012_rejects_broken_ref_without_falling_back(
    tmp_path: Path,
    broken_kind: str,
) -> None:
    """ADR-SC-012: 同名refの一方が欠損commitを指しても他方を採用しない。

    Args:
        tmp_path: 一時Gitリポジトリの作成先。
        broken_kind: 欠損commitを指すbranchまたはtag。
    """
    repository, before_commit, after_commit = _revision_repository(tmp_path)
    branch_commit = before_commit if broken_kind == "branch" else after_commit
    tag_commit = before_commit if broken_kind == "tag" else after_commit
    _git(repository, "branch", "broken", branch_commit)
    _git(repository, "tag", "broken", tag_commit)
    object_path = (
        repository / ".git" / "objects" / before_commit[:2] / before_commit[2:]
    )
    object_path.rename(object_path.with_suffix(".missing"))

    with pytest.raises(GitRevisionComparisonError, match="存在を確認できない"):
        resolve_revision(repository, "broken")
    assert resolve_revision(repository, "HEAD") == after_commit


@pytest.mark.scenario("ADR-SC-012")
@pytest.mark.parametrize("failure", ["probe", "resolve", "empty", "head"])
def test_adr_sc_012_rejects_ref_probe_and_commit_resolution_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """ADR-SC-012: 存在確認・既存ref解決・空応答・HEAD障害を送出する。

    Args:
        tmp_path: 一時Gitリポジトリの作成先。
        monkeypatch: 障害を模擬するGit runner差替え。
        failure: 注入するGit処理障害。
    """
    repository, _, after_commit = _revision_repository(tmp_path)
    _git(repository, "tag", "before", after_commit)
    original_run = revision_module._run_git

    def failed_run(root: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
        """存在するbranchのGit処理だけを障害へ差し替える。

        Args:
            root: Gitリポジトリルート。
            arguments: 実行するGitサブコマンドと引数。

        Returns:
            指定障害の終了結果、または実Gitの終了結果。
        """
        target = "HEAD^{commit}" if failure == "head" else "refs/heads/before^{commit}"
        if failure == "probe" and arguments[0] == "show-ref":
            return subprocess.CompletedProcess(arguments, 128, b"", b"fatal: probe")
        if arguments[0] == "rev-parse" and arguments[-1] == target:
            return subprocess.CompletedProcess(
                arguments,
                0 if failure == "empty" else (128 if failure == "head" else 1),
                b"",
                b"fatal: resolution",
            )
        return original_run(root, *arguments)

    monkeypatch.setattr(revision_module, "_run_git", failed_run)
    with pytest.raises(GitRevisionComparisonError):
        resolve_revision(repository, "HEAD" if failure == "head" else "before")


@pytest.mark.scenario("ADR-SC-012")
def test_adr_sc_012_hides_windows_git_revision_processes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-012: ref解決もWindows非表示Git共通実行を使用する。"""
    expected_flags = 0x08000000
    commit = b"0123456789abcdef0123456789abcdef01234567\n"
    recorded_flags: list[int] = []

    def fake_run(
        command: tuple[str, ...],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        """ref解決Gitコマンドの起動フラグを記録する。

        Args:
            command: 実行するGitコマンド。
            kwargs: subprocess.runへ渡すオプション。

        Returns:
            固定commit IDを持つ完了結果。
        """
        creationflags = kwargs["creationflags"]
        assert isinstance(creationflags, int)
        recorded_flags.append(creationflags)
        return subprocess.CompletedProcess(command, 0, commit, b"")

    monkeypatch.setattr(git_asciidoc.subprocess, "run", fake_run)
    monkeypatch.setattr(
        git_asciidoc,
        "subprocess_creation_flags",
        lambda: expected_flags,
    )

    resolved = resolve_revision(tmp_path, "refs/heads/main")

    assert resolved == commit.decode("ascii").strip()
    assert recorded_flags == [expected_flags, expected_flags]


def _revision_repository(tmp_path: Path) -> tuple[Path, str, str]:
    """A/M/D、rename、間接変更を持つ2commitのリポジトリを作る。

    Args:
        tmp_path: pytestの一時ディレクトリ。

    Returns:
        リポジトリ、比較元commit、比較先commit。
    """
    repository = tmp_path / "repository"
    repository.mkdir()
    _git(repository, "init")
    _git(repository, "config", "user.email", "test@example.com")
    _git(repository, "config", "user.name", "Test User")
    docs = repository / "docs"
    docs.mkdir()
    files = {
        "modified.adoc": "= Modified\n\nBefore\n",
        "deleted.adoc": "= Deleted\n",
        "renamed-old.adoc": "= Renamed\n",
        "rendered-same.adoc": "= Same\n// before comment\n",
        "parent.adoc": "= Parent\n\ninclude::shared.txt[]\n",
        "shared.txt": "before include\n",
    }
    for name, content in files.items():
        (docs / name).write_text(content, encoding="utf-8")
    (repository / "README.md").write_text("before\n", encoding="utf-8")
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "before")
    before_commit = _git_output(repository, "rev-parse", "HEAD")
    _git(repository, "branch", "before", before_commit)

    (docs / "modified.adoc").write_text("= Modified\n\nAfter\n", encoding="utf-8")
    (docs / "deleted.adoc").unlink()
    (docs / "added.adoc").write_text("= Added\n", encoding="utf-8")
    (docs / "rendered-same.adoc").write_text(
        "= Same\n// after comment\n", encoding="utf-8"
    )
    (docs / "shared.txt").write_text("after include\n", encoding="utf-8")
    (repository / "README.md").write_text("after\n", encoding="utf-8")
    _git(repository, "mv", "docs/renamed-old.adoc", "docs/renamed-new.adoc")
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "after")
    after_commit = _git_output(repository, "rev-parse", "HEAD")
    _git(repository, "tag", "after-tag", after_commit)
    return repository, before_commit, after_commit


def _git(repository: Path, *arguments: str) -> None:
    """テストリポジトリでGitコマンドを実行する。

    Args:
        repository: Gitリポジトリルート。
        arguments: gitへ渡す引数。
    """
    subprocess.run(
        ("git", "-C", str(repository), *arguments),
        check=True,
        capture_output=True,
    )


def _git_output(repository: Path, *arguments: str) -> str:
    """テストGitコマンドの標準出力を返す。

    Args:
        repository: Gitリポジトリルート。
        arguments: gitへ渡す引数。

    Returns:
        前後空白を除いた標準出力。
    """
    return subprocess.run(
        ("git", "-C", str(repository), *arguments),
        check=True,
        capture_output=True,
        encoding="utf-8",
        text=True,
    ).stdout.strip()


@pytest.mark.scenario("ADR-SC-038")
@pytest.mark.parametrize(
    ("revision", "ref_kind", "operation"),
    [
        ("HEAD", "head", "rev-parse"),
        ("refs/heads/synthetic-private-ref", "branch", "show-ref"),
    ],
)
def test_adr_sc_038_logs_revision_failure_side_and_returncode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    revision: str,
    ref_kind: str,
    operation: str,
) -> None:
    """ADR-SC-038: 比較側、ref種別、Git終了コードだけを安全にログへ残す。"""

    def fail_git(root: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
        """実データを含む可能性があるstderrを模擬する。"""
        return subprocess.CompletedProcess(
            arguments, 128, b"", b"synthetic-private-stderr"
        )

    monkeypatch.setattr(revision_module, "_run_git", fail_git)
    with pytest.raises(GitRevisionComparisonError):
        resolve_revision(tmp_path, revision, comparison_side="new")
    assert (
        f"side=new ref_kind={ref_kind} operation={operation} returncode=128"
        in caplog.text
    )
    assert "synthetic-private-ref" not in caplog.text
    assert "synthetic-private-stderr" not in caplog.text
