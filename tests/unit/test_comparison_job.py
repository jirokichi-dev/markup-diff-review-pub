"""比較ジョブの状態遷移、中止、期限、および子プロセスを検証する。"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from markup_diff_review.comparison_job import (
    ComparisonCancellationToken,
    ComparisonJobContext,
    ComparisonJobError,
    ComparisonJobManager,
    ComparisonJobResult,
    ComparisonJobSnapshot,
    ComparisonOperationError,
)


class _FakeClock:
    """期限テストで任意に進められるmonotonic時刻を提供する。"""

    def __init__(self) -> None:
        """時刻0で初期化する。"""
        self.value = 0.0

    def __call__(self) -> float:
        """現在の偽時刻を返す。"""
        return self.value

    def advance(self, seconds: float) -> None:
        """偽時刻を指定秒数だけ進める。

        Args:
            seconds: 加算する秒数。
        """
        self.value += seconds


@pytest.mark.scenario("ADR-SC-038")
def test_adr_sc_038_structures_unknown_failure_without_private_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADR-SC-038: 未知例外を安全に構造化し、非機密ログで照合できる。"""
    manager = ComparisonJobManager(maintenance_interval_seconds=60)
    private_message = "/Users/reviewer/private/manual.html Secret document body"

    def runner(context: ComparisonJobContext) -> ComparisonJobResult:
        """利用者文書を模した機密文字列を持つ未知例外を発生させる。

        Args:
            context: テスト対象のジョブcontext。

        Returns:
            このrunnerは常に失敗するため戻らない。
        """
        context.begin_step(1)
        raise RuntimeError(private_message)

    try:
        with caplog.at_level(logging.ERROR, logger="markup_diff_review.comparison_job"):
            snapshot, _ = manager.start(
                "request-id-unknown-failure-0001",
                "generated_sites",
                ("ページ比較",),
                runner,
            )
            failed = _wait_for_status(manager, snapshot.job_id, {"failed"})

        assert failed.error == "比較中に予期しないエラーが発生した。"
        assert failed.failure is not None
        assert failed.failure.summary == failed.error
        assert failed.failure.step_name == "ページ比較"
        assert failed.failure.target_page is None
        assert failed.failure.comparison_side is None
        assert failed.failure.operation == "ページ比較"
        assert re.fullmatch(r"ERR-[0-9a-f]{12}", failed.failure.error_id)
        assert private_message not in repr(failed.failure)
        assert private_message not in caplog.text
        assert failed.failure.error_id in caplog.text
        assert snapshot.job_id in caplog.text
        assert "exception_type=RuntimeError" in caplog.text
        assert "traceback=" in caplog.text
    finally:
        manager.close()


@pytest.mark.scenario("ADR-SC-038")
def test_adr_sc_038_rejects_unsafe_failure_target_page(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADR-SC-038: 絶対対象パスを画面、API、およびログへ公開しない。"""
    manager = ComparisonJobManager(maintenance_interval_seconds=60)
    private_path = "/Users/reviewer/private/manual.html"

    def runner(context: ComparisonJobContext) -> ComparisonJobResult:
        """絶対対象パスを持つ分類済み例外を発生させる。

        Args:
            context: テスト対象のジョブcontext。

        Returns:
            このrunnerは常に失敗するため戻らない。
        """
        context.begin_step(1)
        raise ComparisonOperationError(
            "file_io",
            "HTMLファイルの読み取り",
            OSError(private_path),
            target_page=private_path,
            comparison_side="old",
        )

    try:
        with caplog.at_level(logging.ERROR, logger="markup_diff_review.comparison_job"):
            snapshot, _ = manager.start(
                "request-id-unsafe-target-0001",
                "generated_sites",
                ("ページ比較",),
                runner,
            )
            failed = _wait_for_status(manager, snapshot.job_id, {"failed"})

        assert failed.failure is not None
        assert failed.failure.target_page is None
        assert failed.failure.comparison_side == "old"
        assert failed.failure.operation == "HTMLファイルの読み取り"
        assert private_path not in repr(failed.failure)
        assert private_path not in caplog.text
    finally:
        manager.close()


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_runs_idempotent_job_with_monotonic_progress() -> None:
    """ADR-SC-026: 同じrequest IDを一つのジョブへまとめ、工程と件数を単調更新する。"""
    manager = ComparisonJobManager(maintenance_interval_seconds=60)
    first_unit_done = threading.Event()
    release = threading.Event()

    def runner(context: ComparisonJobContext) -> ComparisonJobResult:
        """同期点を持つ2工程の比較を模擬する。

        Args:
            context: テスト対象のジョブcontext。

        Returns:
            固定のローカル結果URL。
        """
        context.begin_step(1, total_units=2)
        context.advance()
        first_unit_done.set()
        release.wait(timeout=2)
        context.advance()
        context.begin_step(2, total_units=0)
        return ComparisonJobResult(result_url="/?comparison_job=result", payload="ok")

    try:
        first, created = manager.start(
            "request-id-0000000000000001",
            "generated_sites",
            ("ページ比較", "結果準備"),
            runner,
            retry_url="/?restore_only=1",
        )
        assert created is True
        assert first.status == "queued"
        assert first_unit_done.wait(timeout=2)

        duplicate, duplicate_created = manager.start(
            "request-id-0000000000000001",
            "generated_sites",
            ("ページ比較", "結果準備"),
            runner,
            retry_url="/?restore_only=1",
        )
        assert duplicate_created is False
        assert duplicate.job_id == first.job_id
        assert duplicate.step_number == 1
        assert duplicate.completed_units == 1
        assert duplicate.total_units == 2

        release.set()
        completed = _wait_for_status(manager, first.job_id, {"completed"})
        assert completed.step_number == 2
        assert completed.completed_units == 0
        assert completed.total_units == 0
        assert completed.result_url == "/?comparison_job=result"
        result = manager.get_result(first.job_id)
        assert result is not None
        assert result[1] == "ok"
    finally:
        release.set()
        manager.close()


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_rejects_invalid_progress_and_request_values() -> None:
    """ADR-SC-026: request ID、工程番号、総数、完了件数の不変条件を検証する。"""
    manager = ComparisonJobManager(maintenance_interval_seconds=60)
    checks_done = threading.Event()

    def runner(context: ComparisonJobContext) -> ComparisonJobResult:
        """不正更新を実行thread内で検証する。

        Args:
            context: テスト対象のジョブcontext。

        Returns:
            固定のローカル結果URL。
        """
        context.begin_step(1, total_units=1)
        with pytest.raises(ComparisonJobError):
            context.begin_step(1, total_units=1)
        with pytest.raises(ComparisonJobError):
            context.set_total_units(2)
        with pytest.raises(ComparisonJobError):
            context.advance(2)
        context.advance()
        with pytest.raises(ComparisonJobError):
            context.begin_step(0)
        checks_done.set()
        return ComparisonJobResult(result_url="/result")

    try:
        with pytest.raises(ComparisonJobError):
            manager.start("short", "generated_sites", ("比較",), runner)
        with pytest.raises(ComparisonJobError):
            manager.start(
                "request-id-0000000000000002",
                "generated_sites",
                (),
                runner,
            )
        with pytest.raises(ComparisonJobError):
            manager.start(
                "request-id-0000000000000003",
                "generated_sites",
                ("比較",),
                runner,
                retry_url="https://example.com/",
            )

        snapshot, _ = manager.start(
            "request-id-0000000000000004",
            "generated_sites",
            ("比較",),
            runner,
        )
        assert checks_done.wait(timeout=2)
        assert _wait_for_status(manager, snapshot.job_id, {"completed"}).status == (
            "completed"
        )
    finally:
        manager.close()


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_cancels_explicit_and_orphaned_jobs_and_expires_terminal_state() -> (
    None
):
    """ADR-SC-026: 明示中止、5分孤立中止、60分終了状態期限を検証する。"""
    clock = _FakeClock()
    manager = ComparisonJobManager(
        orphan_timeout_seconds=300,
        terminal_ttl_seconds=3600,
        maintenance_interval_seconds=60,
        clock=clock,
    )
    started = threading.Event()

    def runner(context: ComparisonJobContext) -> ComparisonJobResult:
        """中止要求まで処理単位境界を繰り返す。

        Args:
            context: テスト対象のジョブcontext。

        Returns:
            中止されない場合の固定結果。
        """
        context.begin_step(1)
        started.set()
        while True:
            context.raise_if_cancelled()
            time.sleep(0.005)

    try:
        explicit, _ = manager.start(
            "request-id-0000000000000005",
            "generated_sites",
            ("比較",),
            runner,
        )
        assert started.wait(timeout=2)
        cancel_snapshot = manager.cancel(explicit.job_id)
        assert cancel_snapshot is not None
        assert cancel_snapshot.cancel_requested is True
        cancelled = _wait_for_status(manager, explicit.job_id, {"cancelled"})
        assert cancelled.error == "比較を中止した。"

        started.clear()
        orphaned, _ = manager.start(
            "request-id-0000000000000006",
            "generated_sites",
            ("比較",),
            runner,
        )
        assert started.wait(timeout=2)
        clock.advance(300)
        manager.maintain()
        orphaned_cancelled = _wait_for_status(
            manager,
            orphaned.job_id,
            {"cancelled"},
        )
        assert "状態取得が5分間なかった" in (orphaned_cancelled.error or "")

        clock.advance(3600)
        manager.maintain()
        assert manager.get(orphaned.job_id) is None
    finally:
        manager.close()


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_terminates_running_child_process_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-026: 中止要求が実行中の子プロセスを終了してからジョブを閉じる。"""
    manager = ComparisonJobManager(maintenance_interval_seconds=60)
    process_registered = threading.Event()
    original_register = ComparisonCancellationToken.register_process

    def observe_process(
        cancellation: ComparisonCancellationToken,
        process: subprocess.Popen[Any],
    ) -> None:
        """実プロセス登録後にテスト同期点を通知する。

        Args:
            cancellation: 登録先トークン。
            process: 登録された子プロセス。
        """
        original_register(cancellation, process)
        process_registered.set()

    monkeypatch.setattr(
        ComparisonCancellationToken,
        "register_process",
        observe_process,
    )

    def runner(context: ComparisonJobContext) -> ComparisonJobResult:
        """長時間待機するPython子プロセスを起動する。

        Args:
            context: テスト対象のジョブcontext。

        Returns:
            中止されない場合の固定結果。
        """
        context.begin_step(1)
        context.run_subprocess(
            (sys.executable, "-c", "import time; time.sleep(30)"),
            capture_output=True,
            timeout=35,
        )
        return ComparisonJobResult(result_url="/result")

    try:
        snapshot, _ = manager.start(
            "request-id-0000000000000007",
            "git_asciidoc",
            ("変換",),
            runner,
        )
        assert process_registered.wait(timeout=2)
        started_at = time.monotonic()
        manager.cancel(snapshot.job_id)
        cancelled = _wait_for_status(manager, snapshot.job_id, {"cancelled"})
        assert time.monotonic() - started_at < 3
        assert cancelled.cancel_requested is True
    finally:
        manager.close()


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_manager_close_cancels_running_job() -> None:
    """ADR-SC-026: manager終了が実行中ジョブを中止してthreadを停止する。"""
    manager = ComparisonJobManager(maintenance_interval_seconds=60)
    runner_started = threading.Event()

    def runner(context: ComparisonJobContext) -> ComparisonJobResult:
        """manager終了まで処理単位境界を待つ。

        Args:
            context: テスト対象のジョブcontext。

        Returns:
            中止されない場合のcleanup付き結果。
        """
        context.begin_step(1)
        runner_started.set()
        while True:
            context.raise_if_cancelled()
            time.sleep(0.005)

    snapshot, _ = manager.start(
        "request-id-0000000000000008",
        "generated_sites",
        ("比較",),
        runner,
    )
    assert runner_started.wait(timeout=2)
    manager.close()
    cancelled = manager.get(snapshot.job_id)
    assert cancelled is not None
    assert cancelled.status == "cancelled"


@pytest.mark.scenario("ADR-SC-034")
def test_adr_sc_034_passes_utf8_encoding_through_job_subprocess() -> None:
    """ADR-SC-034: ジョブ内子プロセスでも明示UTF-8復号を適用する。"""
    manager = ComparisonJobManager(maintenance_interval_seconds=60)
    output: list[str] = []

    def runner(context: ComparisonJobContext) -> ComparisonJobResult:
        """非ASCII標準出力を明示UTF-8で取得する。

        Args:
            context: テスト対象のジョブcontext。

        Returns:
            固定のローカル結果URL。
        """
        context.begin_step(1)
        result = context.run_subprocess(
            (sys.executable, "-c", "print('日本語の応答')"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="strict",
            timeout=5,
        )
        output.append(result.stdout.strip())
        return ComparisonJobResult(result_url="/result")

    try:
        snapshot, _ = manager.start(
            "request-id-0000000000000034",
            "git_asciidoc",
            ("変換",),
            runner,
        )
        assert _wait_for_status(manager, snapshot.job_id, {"completed"}).status == (
            "completed"
        )
        assert output == ["日本語の応答"]
    finally:
        manager.close()


@pytest.mark.scenario("ADR-SC-048")
def test_adr_sc_048_retains_inline_result_with_existing_lifetime() -> None:
    """ADR-SC-048: 結果を同期登録し、同一要求の再利用と最終参照からの期限を確認する。"""
    clock = _FakeClock()
    manager = ComparisonJobManager(clock=clock, maintenance_interval_seconds=60)
    payload = object()
    executions = []

    def retain(context: ComparisonJobContext) -> ComparisonJobResult:
        """contextに対して構築済み結果だけを登録する。"""
        executions.append(threading.get_ident())
        context.begin_step(1, total_units=0)
        return ComparisonJobResult(
            result_url=f"/?comparison_job={context.job_id}", payload=payload
        )

    try:
        snapshot, created = manager.start(
            "request-id-retained-result-0001",
            "generated_sites",
            ("結果準備",),
            retain,
            run_inline=True,
        )
        assert created and snapshot.status == "completed"
        assert executions == [threading.get_ident()]
        duplicate, created = manager.start(
            "request-id-retained-result-0001",
            "generated_sites",
            ("結果準備",),
            retain,
            run_inline=True,
        )
        assert not created and duplicate.job_id == snapshot.job_id
        assert len(executions) == 1
        clock.advance(3599)
        result = manager.get_result(snapshot.job_id)
        assert result is not None and result[1] is payload
        clock.advance(3599)
        assert manager.get_result(snapshot.job_id) is not None
        clock.advance(3600)
        assert manager.get_result(snapshot.job_id) is None
    finally:
        manager.close()


def _wait_for_status(
    manager: ComparisonJobManager,
    job_id: str,
    statuses: set[str],
    *,
    timeout_seconds: float = 3,
) -> ComparisonJobSnapshot:
    """指定した終了状態のいずれかになるまで短く待機する。

    Args:
        manager: 状態を取得するジョブmanager。
        job_id: 待機対象ジョブID。
        statuses: 待機を終了する状態集合。
        timeout_seconds: 実時間の待機上限。

    Returns:
        条件に一致したジョブ状態。

    Raises:
        AssertionError: 上限内に期待状態へ到達しない場合。
    """
    deadline = time.monotonic() + timeout_seconds
    last_snapshot = None
    while time.monotonic() < deadline:
        last_snapshot = manager.get(job_id)
        if last_snapshot is not None and last_snapshot.status in statuses:
            return last_snapshot
        time.sleep(0.005)
    raise AssertionError(f"job did not reach {statuses}: {last_snapshot}")


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_cancels_jobs_active_at_interrupt() -> None:
    """ADR-SC-026: 割り込み時点のジョブだけを中止し、後続ジョブを維持する。"""
    clock = _FakeClock()
    manager = ComparisonJobManager(clock=clock)
    release = threading.Event()

    def runner(context: ComparisonJobContext) -> ComparisonJobResult:
        """中止判断と終了処理の順序を制御する。"""
        context.begin_step(1)
        assert release.wait(timeout=3)
        return ComparisonJobResult(result_url="/result")

    try:
        first, _ = manager.start(
            "interrupt-test-first-0001", "git_revisions", ("確認",), runner
        )
        clock.advance(1)
        signal_time = clock()
        clock.advance(1)
        second, _ = manager.start(
            "interrupt-test-second-0002", "git_revisions", ("確認",), runner
        )
        assert manager.cancel_for_interrupt(signal_time) == (first.job_id,)
        assert manager.cancel_for_interrupt(signal_time) == ()
        release.set()
        assert _wait_for_status(manager, first.job_id, {"cancelled"}).cancel_requested
        assert (
            _wait_for_status(manager, second.job_id, {"completed"}).cancel_requested
            is False
        )
    finally:
        release.set()
        manager.close()


@pytest.mark.scenario("ADR-SC-038")
def test_adr_sc_038_logs_child_process_exit_without_command(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADR-SC-038: 子プロセスの終了状態を生の引数・出力なしで記録する。"""
    manager = ComparisonJobManager()
    secret = "synthetic-private-command-and-output"

    def runner(context: ComparisonJobContext) -> ComparisonJobResult:
        """診断対象の異常終了を発生させる。"""
        context.begin_step(1)
        result = context.run_subprocess(
            (sys.executable, "-c", f"import sys; print({secret!r}); sys.exit(128)"),
            capture_output=True,
            diagnostic_operation="git",
        )
        assert result.returncode == 128
        return ComparisonJobResult(result_url="/result")

    try:
        with caplog.at_level(logging.INFO):
            job, _ = manager.start(
                "process-exit-test-0001", "git_revisions", ("確認",), runner
            )
            _wait_for_status(manager, job.job_id, {"completed"})
        assert f"job={job.job_id} operation=git" in caplog.text
        assert "outcome=exited returncode=128 signal=-" in caplog.text
        assert secret not in caplog.text
    finally:
        manager.close()
