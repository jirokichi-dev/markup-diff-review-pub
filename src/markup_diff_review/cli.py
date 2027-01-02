"""Markup Diff ReviewのCLIエントリーポイントを提供する。"""

from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path
import sys
from typing import Annotated, TYPE_CHECKING
import webbrowser

import typer

from markup_diff_review import __version__, settings_repository
from markup_diff_review.git_capability import (
    MINIMUM_GIT_VERSION_TEXT,
    GitCapability,
    inspect_git_capability,
    require_git_capability,
)
from markup_diff_review.localization import (
    LANGUAGE_NAMES,
    N_,
    translate,
    language,
    resolve_language,
    use_language,
)
from markup_diff_review.logging_config import (
    DEFAULT_LOG_FILE,
    configure_file_logging,
    get_logger,
)
from markup_diff_review.models import DEFAULT_USER
from markup_diff_review.storage_paths import default_db_path
from markup_diff_review.single_instance import (
    WebServiceAlreadyRunningError,
    WebServiceInstanceLock,
)

if TYPE_CHECKING:
    from markup_diff_review.server import ComparisonMode, ReviewState

DEFAULT_DB_PATH = default_db_path()

HELP_TEXT = "Antora HTML output diff review tool."
ALREADY_RUNNING_MESSAGE = N_(
    "Markup Diff Reviewはすでに起動中です。" "新しいWebサービスの起動を中止します。"
)
ALREADY_RUNNING_EXIT_CODE = 2
LOGGER = get_logger(__name__)


def cli() -> None:
    """コンソールスクリプトからTyperアプリを起動する。

    Args:
        なし。
    """
    _configure_output_encoding()
    try:
        with use_language(
            resolve_language(settings_repository.read_display_language())
        ):
            typer.run(main)
    except Exception:
        try:
            _log_unhandled_startup_error()
        except Exception:
            pass
        raise


def main(
    context: typer.Context,
    old_site: Annotated[
        Path | None, typer.Argument(help=translate("比較元のAntora出力フォルダー"))
    ] = None,
    new_site: Annotated[
        Path | None, typer.Argument(help=translate("比較先のAntora出力フォルダー"))
    ] = None,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            help=translate("Web UIをbindするホスト。Wi-Fi内へ公開する場合は0.0.0.0"),
        ),
    ] = "127.0.0.1",
    port: Annotated[
        int, typer.Option(help=translate("ローカルWeb UIのポート番号"))
    ] = 8765,
    db_path: Annotated[
        Path, typer.Option("--db", help=translate("コメントDBのSQLiteファイルパス"))
    ] = DEFAULT_DB_PATH,
    user: Annotated[
        str, typer.Option("--user", help=translate("レビュー担当者名"))
    ] = DEFAULT_USER,
    log_file: Annotated[
        Path,
        typer.Option("--log-file", help=translate("ログファイルの出力先")),
    ] = DEFAULT_LOG_FILE,
    open_browser: Annotated[
        bool,
        typer.Option(
            "--open-browser/--no-open-browser",
            help=translate("起動時にブラウザを自動で開くかどうか"),
        ),
    ] = True,
    adoc_file: Annotated[
        Path | None,
        typer.Option(
            "--document-file",
            "--adoc-file",
            help=translate("Git管理された比較対象文書（.adoc/.md/.markdown）"),
        ),
    ] = None,
    git_repository: Annotated[
        Path | None,
        typer.Option(
            "--git-repository",
            help=translate("2リビジョン比較のGitリポジトリフォルダー"),
        ),
    ] = None,
    before_ref: Annotated[
        str | None,
        typer.Option(
            "--before-ref", help=translate("比較元のbranch、tag、またはcommit ID")
        ),
    ] = None,
    after_ref: Annotated[
        str | None,
        typer.Option(
            "--after-ref", help=translate("比較先のbranch、tag、またはcommit ID")
        ),
    ] = None,
    check_runtime: Annotated[
        bool,
        typer.Option(
            "--check-runtime",
            help=translate(
                "同梱Node.jsとAsciidoctor.jsの固定バージョンを自己診断して終了する"
            ),
        ),
    ] = False,
    check_git: Annotated[
        bool,
        typer.Option(
            "--check-git",
            help=translate("システムGitの利用可否を自己診断して終了する"),
            hidden=True,
        ),
    ] = False,
    smoke_adoc: Annotated[
        Path | None,
        typer.Option(
            "--smoke-adoc",
            help=translate("配布成果物のGit管理AsciiDoc比較を検査して終了する"),
            hidden=True,
        ),
    ] = None,
    smoke_revisions: Annotated[
        bool,
        typer.Option(
            "--smoke-revisions",
            help=translate("配布成果物のGit 2リビジョン比較を検査して終了する"),
            hidden=True,
        ),
    ] = False,
    export_zip: Annotated[
        Path | None,
        typer.Option(
            "--export-zip",
            help=translate("ブラウザを起動せずレビューZIPを保存して終了"),
        ),
    ] = None,
    editable_zip: Annotated[
        bool,
        typer.Option("--editable-zip", hidden=True),
    ] = False,
    read_only_zip: Annotated[
        bool,
        typer.Option(
            "--read-only-zip",
            help=translate("閲覧専用形式でZIPを出力する（公開プレビューなど）"),
        ),
    ] = False,
    import_review_response: Annotated[
        Path | None,
        typer.Option(
            "--import-review-response",
            help=translate("返却コメントJSONを出力元DBへ取り込む"),
        ),
    ] = None,
    lang: Annotated[
        str | None,
        typer.Option("--lang", help=translate("ZIP出力の表示言語（jaまたはen）")),
    ] = None,
) -> None:
    """CLI引数を検証し、ローカルWeb UI起動、自己診断、またはZIP出力を実行する。

    Args:
        context: 明示指定されたCLIオプションを判定するTyperコンテキスト。
        old_site: 比較元のAntora出力フォルダー。
        new_site: 比較先のAntora出力フォルダー。
        host: Web UIをbindするホスト。
        port: ローカルWeb UIのポート番号。
        db_path: コメントDBのSQLiteファイルパス。
        user: レビュー担当者名。
        log_file: ログファイルの出力先。
        open_browser: 起動時にブラウザを自動で開く場合はTrue。
        adoc_file: HEADと現在版を比較するGit管理AsciiDocファイル。
        git_repository: 2リビジョン比較のGitリポジトリフォルダー。
        before_ref: 比較元リビジョン。
        after_ref: 比較先リビジョン。
        check_runtime: 同梱変換ランタイムを自己診断して終了する場合はTrue。
        check_git: システムGitを自己診断して終了する場合はTrue。
        smoke_adoc: 配布成果物のGit比較smokeに使うAsciiDocファイル。
        smoke_revisions: 配布成果物の2リビジョン比較smokeを実行する場合はTrue。
        export_zip: Webサービスを起動せず保存するレビューZIPの出力先。
        editable_zip: 従来の編集可能ZIPオプションとの互換指定。
        read_only_zip: 閲覧専用形式でZIPを出力する場合はTrue。
        import_review_response: 出力元DBへ取り込む返却JSONのパス。
        lang: ZIP出力だけの明示的な表示言語。
    """
    if editable_zip and export_zip is None:
        raise typer.BadParameter("--editable-zip requires --export-zip.")
    if read_only_zip and export_zip is None:
        raise typer.BadParameter("--read-only-zip requires --export-zip.")
    if editable_zip and read_only_zip:
        raise typer.BadParameter(
            "--editable-zip and --read-only-zip cannot be combined."
        )
    if import_review_response is not None:
        if (
            any(
                value is not None
                for value in (
                    old_site,
                    new_site,
                    adoc_file,
                    git_repository,
                    before_ref,
                    after_ref,
                    export_zip,
                    smoke_adoc,
                    lang,
                )
            )
            or check_runtime
            or check_git
            or smoke_revisions
            or editable_zip
            or read_only_zip
            or any(
                source is not None and source.name == "COMMANDLINE"
                for source in (
                    context.get_parameter_source(name)
                    for name in ("host", "port", "open_browser")
                )
            )
        ):
            raise typer.BadParameter(
                "--import-review-response must be used with the source comment database only."
            )
        from markup_diff_review.repository import CommentRepository
        from markup_diff_review.review_response import (
            MAX_RESPONSE_BYTES,
            ReviewResponse,
            ReviewResponseError,
        )

        try:
            if not db_path.expanduser().is_file():
                raise ReviewResponseError("Source comment database does not exist.")
            with import_review_response.expanduser().open("rb") as source:
                response = ReviewResponse.parse(source.read(MAX_RESPONSE_BYTES + 1))
            applied, skipped = CommentRepository(
                db_path.expanduser(), initialize=False
            ).import_review_response(response)
        except (OSError, sqlite3.Error, ReviewResponseError) as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        _echo_if_console(
            f"Review response imported: {applied} applied, {skipped} skipped"
        )
        return
    if lang is not None and (export_zip is None or lang not in LANGUAGE_NAMES):
        raise typer.BadParameter(
            translate("--langには対応言語を指定し、--export-zipと一緒に使う。"),
            param_hint="--lang",
        )
    if export_zip is not None:
        if check_runtime or check_git or smoke_adoc is not None or smoke_revisions:
            raise typer.BadParameter(
                "--export-zip cannot be combined with diagnostics."
            )
        if any(
            source is not None and source.name == "COMMANDLINE"
            for source in (
                context.get_parameter_source(name)
                for name in ("host", "port", "open_browser")
            )
        ):
            raise typer.BadParameter(
                "--export-zip cannot be combined with --host, --port "
                "or --open-browser/--no-open-browser."
            )
    if check_runtime:
        from markup_diff_review.asciidoctor_runtime import inspect_runtime
        from markup_diff_review.windows_tray import (
            should_use_windows_tray,
            verify_windows_tray_dependencies,
        )

        runtime = inspect_runtime()
        if should_use_windows_tray():
            # Windows GUI成果物の自己診断で動的なトレイ依存も検査する。
            verify_windows_tray_dependencies()
        typer.echo(
            f"Node.js {runtime.node_version}; "
            f"Asciidoctor.js {runtime.asciidoctor_version}"
        )
        return
    if check_git:
        capability = _require_git_for_cli()
        typer.echo(f"Git {capability.version_text}; minimum {MINIMUM_GIT_VERSION_TEXT}")
        return
    if smoke_adoc is not None:
        _require_git_for_cli()
        _run_git_comparison_smoke(smoke_adoc, db_path=db_path)
        return
    revision_values = (git_repository, before_ref, after_ref)
    if any(value is not None for value in revision_values) and not all(
        value is not None for value in revision_values
    ):
        raise typer.BadParameter(
            "--git-repository, --before-ref and --after-ref must be specified together."
        )
    if smoke_revisions and not all(value is not None for value in revision_values):
        raise typer.BadParameter(
            "--smoke-revisions requires --git-repository, --before-ref and --after-ref."
        )
    if smoke_revisions:
        _require_git_for_cli()
        assert git_repository is not None
        assert before_ref is not None
        assert after_ref is not None
        _run_git_revision_comparison_smoke(
            git_repository,
            before_ref,
            after_ref,
            db_path=db_path,
        )
        return
    if (old_site is None) != (new_site is None):
        raise typer.BadParameter("old_site and new_site must be specified together.")
    selected_sources = sum(
        (
            old_site is not None and new_site is not None,
            adoc_file is not None,
            all(value is not None for value in revision_values),
        )
    )
    if selected_sources > 1:
        raise typer.BadParameter(
            "old_site/new_site, --adoc-file and Git revision options cannot be combined."
        )
    if export_zip is not None and selected_sources == 0:
        raise typer.BadParameter("--export-zip requires one comparison input.")
    comparison_mode: ComparisonMode = "generated_sites"
    if adoc_file is not None:
        comparison_mode = "git_asciidoc"
    elif git_repository is not None:
        comparison_mode = "git_revisions"
    if comparison_mode != "generated_sites":
        _require_git_for_cli()
    # ZIP出力はWebサービスの単一起動ロックを取得する前に完了する。
    if export_zip is not None:
        from markup_diff_review.server import ReviewState

        with use_language(lang or language()):
            _run_review_package_export(
                export_zip,
                state=ReviewState(
                    old_site=old_site,
                    new_site=new_site,
                    db_path=db_path,
                    user=user,
                    comparison_mode=comparison_mode,
                    adoc_file=adoc_file,
                    git_repository=git_repository,
                    before_ref=before_ref,
                    after_ref=after_ref,
                ),
                log_file=log_file,
                # 配布用ZIPは編集可能形式を既定とする。
                editable=not read_only_zip,
            )
        return
    try:
        run_server(
            old_site=old_site,
            new_site=new_site,
            host=host,
            port=port,
            db_path=db_path,
            user=user,
            log_file=log_file,
            open_browser=open_browser,
            adoc_file=adoc_file,
            git_repository=git_repository,
            before_ref=before_ref,
            after_ref=after_ref,
        )
    except WebServiceAlreadyRunningError:
        _notify_already_running()
        raise typer.Exit(code=ALREADY_RUNNING_EXIT_CODE) from None


def _require_git_for_cli() -> GitCapability:
    """CLIでGit比較を開始する前にシステムGitを検証する。

    Returns:
        利用可能なシステムGitの判定結果。

    Raises:
        typer.BadParameter: Git比較の前提を満たさない場合。
    """
    capability = inspect_git_capability()
    try:
        require_git_capability(capability)
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from exc
    return capability


def _run_review_package_export(
    destination: Path, *, state: ReviewState, log_file: Path, editable: bool = False
) -> None:
    """ZIP出力の実行結果をCLIの終了コードとメッセージへ変換する。

    Args:
        destination: --export-zipで指定された完成ZIPのパス。
        state: 比較入力とコメントDBを含む条件。
        log_file: 実行ログの保存先。
        editable: 編集可能形式で出力する場合はTrue。
    """
    from markup_diff_review.review_package import (
        ReviewPackageError,
        check_review_package_destination,
    )
    from markup_diff_review.server import export_comparison_to_path

    try:
        destination = destination.expanduser()
        check_review_package_destination(destination)
        # ZIPと同じ名前をログやDBの初期化で先に作成しない。
        if destination.resolve() in {
            state.db_path.resolve(),
            settings_repository.default_settings_path().resolve(),
            log_file.expanduser().resolve(),
        }:
            raise ReviewPackageError(
                translate("出力先にはログとDBとは別のパスを指定する。")
            )
        configure_file_logging(log_file)
        export_comparison_to_path(destination, state, editable=editable)
    except Exception as exc:
        typer.echo(
            translate("レビューZIPを作成できない: %(error)s", error=exc), err=True
        )
        raise typer.Exit(code=1) from exc
    _echo_if_console(f"Review package saved: {destination}")


def run_server(
    *,
    old_site: Path | None,
    new_site: Path | None,
    host: str,
    port: int,
    db_path: Path,
    user: str,
    log_file: Path,
    open_browser: bool,
    adoc_file: Path | None = None,
    git_repository: Path | None = None,
    before_ref: str | None = None,
    after_ref: str | None = None,
) -> None:
    """FastAPIアプリを作成し、ローカルWebサーバーを起動する。

    Args:
        old_site: 比較元のAntora出力フォルダー。
        new_site: 比較先のAntora出力フォルダー。
        host: Web UIをbindするホスト。
        port: ローカルWeb UIのポート番号。
        db_path: コメントDBのSQLiteファイルパス。
        user: レビュー担当者名。
        log_file: ログファイルの出力先。
        open_browser: 起動時にブラウザを自動で開く場合はTrue。
        adoc_file: HEADと現在版を比較するGit管理AsciiDocファイル。
        git_repository: 2リビジョン比較のGitリポジトリフォルダー。
        before_ref: 比較元リビジョン。
        after_ref: 比較先リビジョン。
    """
    # helpと引数検証ではWebサーバーの依存を初期化しない。
    from markup_diff_review.server import create_app
    from markup_diff_review.web_service import run_console_server
    from markup_diff_review.windows_tray import (
        run_windows_tray_server,
        should_use_windows_tray,
    )

    configured_log_file = configure_file_logging(log_file)
    local_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    local_url = f"http://{local_host}:{port}"
    instance_lock = WebServiceInstanceLock()
    try:
        # ブラウザやUvicornより前に全OS共通の単一起動ロックを取得する。
        instance_lock.acquire()
    except WebServiceAlreadyRunningError:
        LOGGER.warning(
            (
                "Web service startup blocked because another instance is running "
                "lock=%s bind=%s:%s db=%s"
            ),
            instance_lock.path,
            host,
            port,
            db_path,
        )
        raise
    LOGGER.info("Web service instance lock acquired path=%s", instance_lock.path)
    try:
        _echo_if_console(f"Markup Diff Review is running at {local_url}")
        _echo_if_console(f"Log file: {configured_log_file}")
        LOGGER.info(
            (
                "Starting Markup Diff Review server version=%s "
                "url=%s bind=%s:%s db=%s user=%s pid=%d parent_pid=%d process_group=%s"
            ),
            __version__,
            local_url,
            host,
            port,
            db_path,
            user,
            os.getpid(),
            os.getppid(),
            os.getpgrp() if os.name == "posix" else "-",
        )
        if local_host != host:
            _echo_if_console(f"Listening on {host}:{port}")
        app = create_app(
            initial_old_site=old_site,
            initial_new_site=new_site,
            initial_db_path=db_path,
            initial_user=user,
            initial_adoc_file=adoc_file,
            initial_git_repository=git_repository,
            initial_before_ref=before_ref,
            initial_after_ref=after_ref,
        )
        if should_use_windows_tray():
            # Windows GUI exeではトレイのライフサイクルへサーバーを統合する。
            run_windows_tray_server(
                app,
                host=host,
                port=port,
                local_url=local_url,
                log_file=configured_log_file,
                open_browser=open_browser,
            )
        else:
            if open_browser:
                LOGGER.info("Opening browser url=%s", local_url)
                webbrowser.open(local_url)
            run_console_server(app, host=host, port=port)
    finally:
        instance_lock.release()
        LOGGER.info("Web service instance lock released path=%s", instance_lock.path)


def _configure_output_encoding() -> None:
    """CLIのhelp出力で使う標準出力と標準エラーをUTF-8へ再設定する。

    Args:
        なし。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")


def _run_git_comparison_smoke(source_file: Path, *, db_path: Path) -> None:
    """配布成果物だけでGit管理AsciiDoc比較を完了できるか検査する。

    Args:
        source_file: smoke用Gitリポジトリ内のAsciiDocファイル。
        db_path: 一時コメントDBパス。
    """
    from markup_diff_review.comparison_session import ComparisonSessionStore
    from markup_diff_review.git_comparison import prepare_git_comparison
    from markup_diff_review.server import ReviewState, build_page_summaries

    store = ComparisonSessionStore(max_sessions=1)
    try:
        session = prepare_git_comparison(source_file, store)
        state = ReviewState(
            old_site=session.snapshot.head_root,
            new_site=session.snapshot.current_root,
            db_path=db_path,
            user=DEFAULT_USER,
            comparison_mode="git_asciidoc",
            adoc_file=source_file,
            comparison_session=session.session_id,
            page_paths=(session.relative_html_path,),
        )
        summaries = build_page_summaries(state)
        if not summaries or summaries[0].status == "unchanged":
            raise RuntimeError("Git管理AsciiDoc比較smokeで変更を検出できない。")
        typer.echo(
            f"Git comparison smoke passed: {summaries[0].relative_path} "
            f"({summaries[0].status})"
        )
    finally:
        store.close()


def _run_git_revision_comparison_smoke(
    repository_path: Path,
    before_ref: str,
    after_ref: str,
    *,
    db_path: Path,
) -> None:
    """配布成果物だけでGitの2リビジョン比較を完了できるか検査する。

    Args:
        repository_path: smoke用Gitリポジトリ。
        before_ref: 比較元リビジョン。
        after_ref: 比較先リビジョン。
        db_path: 一時コメントDBパス。
    """
    from markup_diff_review.comparison_session import ComparisonSessionStore
    from markup_diff_review.git_revision_comparison import (
        prepare_git_revision_comparison,
    )
    from markup_diff_review.server import ReviewState, build_page_summaries

    store = ComparisonSessionStore(max_sessions=1)
    try:
        session = prepare_git_revision_comparison(
            repository_path,
            before_ref,
            after_ref,
            store,
        )
        state = ReviewState(
            old_site=session.snapshot.head_root,
            new_site=session.snapshot.current_root,
            db_path=db_path,
            user=DEFAULT_USER,
            comparison_mode="git_revisions",
            git_repository=session.repository_root,
            before_ref=session.before_ref,
            after_ref=session.after_ref,
            before_commit=session.before_commit,
            after_commit=session.after_commit,
            comparison_session=session.session_id,
            page_paths=session.relative_html_paths,
            git_changes=session.git_changes,
        )
        summaries = build_page_summaries(state)
        if not summaries or all(summary.status == "unchanged" for summary in summaries):
            raise RuntimeError("Gitの2リビジョン比較smokeで変更を検出できない。")
        typer.echo(f"Git revision comparison smoke passed: {len(summaries)} pages")
    finally:
        store.close()


def _echo_if_console(message: str) -> None:
    """標準出力がある場合だけ起動メッセージを表示する。

    Args:
        message: 表示するメッセージ。
    """
    if sys.stdout is None:
        return
    typer.echo(message)


def _notify_already_running() -> None:
    """実行形態に応じてWebサービスが起動中であることを通知する。

    Args:
        なし。
    """
    if sys.stderr is not None:
        typer.echo(translate(ALREADY_RUNNING_MESSAGE), err=True)
        return
    if sys.platform != "win32":
        LOGGER.warning("Cannot show already-running notification without stderr")
        return
    try:
        _show_windows_message(translate(ALREADY_RUNNING_MESSAGE))
    except Exception:
        # GUI通知自体が失敗しても、後続Webサービスは起動しない。
        LOGGER.exception("Failed to show Windows already-running dialog")


def _show_windows_message(message: str) -> None:
    """Win32メッセージボックスで起動中メッセージを表示する。

    Args:
        message: ダイアログ本文。

    Raises:
        OSError: Win32 APIがダイアログを表示できなかった場合。
    """
    import ctypes

    win_dll = getattr(ctypes, "WinDLL", None)
    get_last_error = getattr(ctypes, "get_last_error", None)
    if not callable(win_dll) or not callable(get_last_error):
        raise OSError("Win32 APIを利用できない。")
    user32 = win_dll("user32", use_last_error=True)
    message_box = getattr(user32, "MessageBoxW", None)
    if not callable(message_box):
        raise OSError("Win32 MessageBox APIを利用できない。")
    result = message_box(None, message, "Markup Diff Review", 0x00000030)
    if result == 0:
        error_code = get_last_error()
        raise OSError(error_code, "Windowsメッセージボックスを表示できない。")


def _log_unhandled_startup_error() -> None:
    """未処理の起動失敗をログファイルへ記録する。

    Args:
        なし。
    """
    if not _has_file_logging():
        configure_file_logging(DEFAULT_LOG_FILE)
    LOGGER.exception("Markup Diff Review startup failed")


def _has_file_logging() -> bool:
    """ファイル出力のlogging handlerが設定済みか返す。

    Args:
        なし。

    Returns:
        ファイル出力handlerが設定済みの場合はTrue。
    """
    return any(
        hasattr(handler, "baseFilename") for handler in logging.getLogger().handlers
    )


if __name__ == "__main__":
    cli()
