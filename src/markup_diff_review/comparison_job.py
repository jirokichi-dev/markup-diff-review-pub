"""比較ジョブの状態、進捗、中止、期限、および子プロセスを管理する。"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import PurePosixPath, PureWindowsPath
import re
from secrets import token_hex, token_urlsafe
import signal
import sqlite3
import subprocess
import threading
from time import monotonic
import traceback
from typing import Any, Callable, Literal, Sequence

from markup_diff_review.localization import N_
from markup_diff_review.logging_config import get_logger

DEFAULT_ORPHAN_TIMEOUT_SECONDS = 5 * 60
DEFAULT_TERMINAL_TTL_SECONDS = 60 * 60
DEFAULT_MAINTENANCE_INTERVAL_SECONDS = 1.0
DEFAULT_PROCESS_POLL_SECONDS = 0.05
DEFAULT_PROCESS_TERMINATE_GRACE_SECONDS = 1.0
DEFAULT_SHUTDOWN_TIMEOUT_SECONDS = 10.0
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,128}")
LOGGER = get_logger(__name__)

ComparisonMode = Literal["generated_sites", "git_asciidoc", "git_revisions"]
ComparisonSide = Literal["old", "new"]
ComparisonFailureKind = Literal[
    "target_scan",
    "file_io",
    "html_extraction",
    "image_inspection",
    "diff_calculation",
    "comment_database",
    "git",
    "asciidoc",
    "input",
    "unknown",
]
ComparisonJobStatus = Literal[
    "queued",
    "running",
    "completed",
    "failed",
    "cancelled",
]
TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})


class ComparisonJobError(RuntimeError):
    """比較ジョブの登録または状態更新が不正な場合のエラーである。"""


class ComparisonJobCancelled(ComparisonJobError):
    """比較ジョブが明示操作、期限、または終了処理で中止されたことを表す。"""


@dataclass(frozen=True, slots=True)
class ComparisonJobFailure:
    """画面とAPIへ公開できる安全な比較失敗情報である。

    Attributes:
        summary: 失敗内容を一文で表す利用者向け要約。
        step_name: 失敗時に実行していた固定工程名。
        target_page: old/newサイトからの安全な相対ページパス。
        comparison_side: 変更前または変更後。特定できない場合はNone。
        operation: 固定した詳細処理名。
        cause: 技術例外を含まない利用者向け原因。
        action: 再実行前に行う推奨操作。
        error_id: ログ照合に使用する推測困難な識別子。
    """

    summary: str
    step_name: str
    target_page: str | None
    comparison_side: ComparisonSide | None
    operation: str
    cause: str
    action: str
    error_id: str


class ComparisonOperationError(RuntimeError):
    """比較処理内の例外へ安全な分類と処理位置を付与する。

    元例外の文字列は自身のメッセージへ複製せず、ログ生成時だけ例外型と
    traceback位置を参照できるように保持する。
    """

    def __init__(
        self,
        kind: ComparisonFailureKind,
        operation: str,
        original_exception: BaseException,
        *,
        target_page: str | None = None,
        comparison_side: ComparisonSide | None = None,
    ) -> None:
        """分類済みの比較処理例外を作成する。

        Args:
            kind: 利用者向け文言を選ぶ失敗分類。
            operation: 例外が発生した固定処理名。
            original_exception: 画面やAPIへ公開しない元例外。
            target_page: old/newサイトからの相対対象ページ。
            comparison_side: 変更前または変更後。
        """
        self.kind: ComparisonFailureKind = kind
        self.operation: str = operation
        self.original_exception: BaseException = original_exception
        self.target_page: str | None = target_page
        self.comparison_side: ComparisonSide | None = comparison_side
        super().__init__(f"{operation}で比較処理に失敗した。")


@dataclass(frozen=True, slots=True)
class ComparisonJobResult:
    """比較成功後に保持する遷移先とプロセス内結果である。

    Attributes:
        result_url: 完了後にブラウザが遷移するローカルURL。
        payload: 結果画面を再計算せず表示するためのプロセス内データ。
        cleanup_on_cancel: 完了確定直前の中止でだけ破棄する資源の処理。
    """

    result_url: str
    payload: object | None = None
    cleanup_on_cancel: Callable[[], None] | None = None


ComparisonJobRunner = Callable[["ComparisonJobContext"], ComparisonJobResult]


@dataclass(frozen=True, slots=True)
class ComparisonJobSnapshot:
    """画面とAPIへ公開できる比較ジョブ状態のコピーである。"""

    job_id: str
    status: ComparisonJobStatus
    comparison_mode: ComparisonMode
    step_names: tuple[str, ...]
    step_number: int
    total_steps: int
    step_name: str
    completed_units: int | None
    total_units: int | None
    started_at: datetime
    last_accessed_at: datetime
    elapsed_seconds: float
    result_url: str | None
    retry_url: str
    error: str | None
    failure: ComparisonJobFailure | None
    cancel_requested: bool


@dataclass(slots=True)
class _ComparisonJobRecord:
    """managerのロック内だけで更新する比較ジョブの内部状態である。"""

    job_id: str
    request_id: str
    comparison_mode: ComparisonMode
    step_names: tuple[str, ...]
    status: ComparisonJobStatus
    step_number: int
    step_name: str
    completed_units: int | None
    total_units: int | None
    started_at: datetime
    started_monotonic: float
    last_accessed_at: datetime
    last_accessed_monotonic: float
    ended_monotonic: float | None
    result_url: str | None
    retry_url: str
    result_payload: object | None
    error: str | None
    failure: ComparisonJobFailure | None
    cancellation: "ComparisonCancellationToken"
    thread: threading.Thread | None = None


class ComparisonCancellationToken:
    """ジョブ中止状態と現在実行中の子プロセスを同期して管理する。"""

    def __init__(self) -> None:
        """未中止で子プロセスを所有しないトークンを作成する。"""
        self._event = threading.Event()
        self._lock = threading.RLock()
        self._reason = "比較を中止した。"
        self._process: subprocess.Popen[Any] | None = None

    @property
    def is_cancelled(self) -> bool:
        """中止要求済みの場合はTrueを返す。"""
        return self._event.is_set()

    @property
    def reason(self) -> str:
        """最初に記録した利用者向け中止理由を返す。"""
        with self._lock:
            return self._reason

    def cancel(self, reason: str) -> None:
        """中止を設定し、実行中の子プロセスへ終了を要求する。

        Args:
            reason: ジョブ終了状態へ保持する利用者向け理由。
        """
        normalized_reason = reason.strip() or N_("比較を中止した。")
        with self._lock:
            if not self._event.is_set():
                self._reason = normalized_reason
                self._event.set()
            process = self._process
        if process is not None:
            _request_process_termination(process)

    def raise_if_cancelled(self) -> None:
        """中止要求済みなら処理単位の開始を止める例外を送出する。

        Raises:
            ComparisonJobCancelled: 中止要求が設定済みの場合。
        """
        if self._event.is_set():
            raise ComparisonJobCancelled(self.reason)

    def register_process(self, process: subprocess.Popen[Any]) -> None:
        """現在実行中の子プロセスを一つ登録する。

        Args:
            process: ジョブが起動したGitまたはNode.js子プロセス。

        Raises:
            ComparisonJobError: 同じジョブへ複数プロセスを同時登録した場合。
        """
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                raise ComparisonJobError("一つの比較ジョブで子プロセスが重複した。")
            self._process = process
            cancelled = self._event.is_set()
        if cancelled:
            _request_process_termination(process)

    def unregister_process(self, process: subprocess.Popen[Any]) -> None:
        """終了確認済みの子プロセスを登録から外す。

        Args:
            process: 登録解除する子プロセス。
        """
        with self._lock:
            if self._process is process:
                self._process = None


class ComparisonJobContext:
    """実行threadから安全に工程と中止状態を操作する窓口である。"""

    def __init__(
        self,
        manager: "ComparisonJobManager",
        job_id: str,
        cancellation: ComparisonCancellationToken,
    ) -> None:
        """対象ジョブとキャンセルトークンを関連付ける。

        Args:
            manager: 状態を所有するジョブmanager。
            job_id: 実行対象ジョブID。
            cancellation: ジョブ専用キャンセルトークン。
        """
        self._manager = manager
        self._job_id = job_id
        self._cancellation = cancellation

    @property
    def job_id(self) -> str:
        """実行対象のジョブIDを返す。"""
        return self._job_id

    @property
    def cancellation(self) -> ComparisonCancellationToken:
        """子プロセス制御にも使用するキャンセルトークンを返す。"""
        return self._cancellation

    def begin_step(self, step_number: int, *, total_units: int | None = None) -> None:
        """固定工程へ進み、工程内件数を初期化する。

        Args:
            step_number: 1から始まる工程番号。
            total_units: 確定済み総数。未確定の場合はNone。
        """
        self.raise_if_cancelled()
        self._manager._begin_step(self._job_id, step_number, total_units=total_units)

    def set_total_units(self, total_units: int) -> None:
        """現在工程の総数を初回だけ確定する。

        Args:
            total_units: 0以上の工程内総数。
        """
        self.raise_if_cancelled()
        self._manager._set_total_units(self._job_id, total_units)

    def advance(self, units: int = 1) -> None:
        """現在工程の完了件数を単調増加させる。

        Args:
            units: 増加させる正の件数。
        """
        self.raise_if_cancelled()
        self._manager._advance(self._job_id, units)

    def raise_if_cancelled(self) -> None:
        """中止要求済みの場合は現在の処理を停止する。"""
        self._cancellation.raise_if_cancelled()

    def run_subprocess(
        self,
        command: Sequence[str | os.PathLike[str]],
        *,
        check: bool = False,
        capture_output: bool = False,
        text: bool = False,
        encoding: str | None = None,
        errors: str | None = None,
        timeout: float | None = None,
        cwd: str | os.PathLike[str] | None = None,
        env: dict[str, str] | None = None,
        creationflags: int = 0,
        diagnostic_operation: Literal["git", "node", "child"] = "child",
    ) -> subprocess.CompletedProcess[Any]:
        """中止とタイムアウトに応答する子プロセスを実行する。

        Args:
            command: `shell=False`で実行する引数列。
            check: 非0終了コードでCalledProcessErrorを送出する場合はTrue。
            capture_output: 標準出力と標準エラーを取得する場合はTrue。
            text: 標準入出力を文字列として扱う場合はTrue。
            encoding: 文字列として取得する場合の明示的な文字コード。
            errors: 文字列復号時のエラー処理方法。
            timeout: 実行上限秒数。Noneは上限なし。
            cwd: 子プロセスの作業ディレクトリ。
            env: 子プロセスへ渡す環境変数。
            creationflags: Windows向け子プロセス作成フラグ。
            diagnostic_operation: ログに使う固定の子プロセス種別。

        Returns:
            終了コードと取得済み出力を持つCompletedProcess。
        """
        self.raise_if_cancelled()
        stdout = subprocess.PIPE if capture_output else None
        stderr = subprocess.PIPE if capture_output else None
        started_at = monotonic()
        try:
            process = subprocess.Popen(
                tuple(os.fspath(value) for value in command),
                stdout=stdout,
                stderr=stderr,
                text=text,
                encoding=encoding,
                errors=errors,
                cwd=cwd,
                env=env,
                creationflags=creationflags,
                # 端末SIGINTをWebサービスで受け、子はキャンセルトークンで停止する。
                start_new_session=os.name == "posix",
                shell=False,
            )
        except OSError as exc:
            LOGGER.warning(
                "Comparison child process spawn failed job=%s operation=%s "
                "exception_type=%s errno=%s",
                self.job_id,
                diagnostic_operation,
                type(exc).__name__,
                exc.errno,
            )
            raise
        self._cancellation.register_process(process)
        outcome = "exited"
        try:
            while True:
                self.raise_if_cancelled()
                wait_seconds = DEFAULT_PROCESS_POLL_SECONDS
                if timeout is not None:
                    remaining = timeout - (monotonic() - started_at)
                    if remaining <= 0:
                        outcome = "timeout"
                        _terminate_and_wait(process)
                        raise subprocess.TimeoutExpired(command, timeout)
                    wait_seconds = min(wait_seconds, remaining)
                try:
                    process_stdout, process_stderr = process.communicate(
                        timeout=wait_seconds
                    )
                except subprocess.TimeoutExpired:
                    continue
                break
        except ComparisonJobCancelled:
            outcome = "cancelled"
            _terminate_and_wait(process)
            raise
        finally:
            self._cancellation.unregister_process(process)
            if outcome == "exited" and self._cancellation.is_cancelled:
                outcome = "cancelled"
            if outcome != "exited" or process.returncode not in (0, 1):
                LOGGER.info(
                    "Comparison child process finished job=%s operation=%s pid=%d "
                    "outcome=%s returncode=%s signal=%s elapsed_ms=%.1f",
                    self.job_id,
                    diagnostic_operation,
                    process.pid,
                    outcome,
                    process.returncode,
                    process_exit_signal(process.returncode),
                    (monotonic() - started_at) * 1000,
                )
        # communicate終了と中止要求が重なった場合も中止状態を優先する。
        self.raise_if_cancelled()
        completed = subprocess.CompletedProcess(
            args=tuple(os.fspath(value) for value in command),
            returncode=process.returncode,
            stdout=process_stdout,
            stderr=process_stderr,
        )
        if check:
            completed.check_returncode()
        return completed


_CURRENT_JOB_CONTEXT: ContextVar[ComparisonJobContext | None] = ContextVar(
    "markup_diff_review_comparison_job_context",
    default=None,
)


def current_job_context() -> ComparisonJobContext | None:
    """現在の比較threadに関連付くジョブcontextを返す。"""
    return _CURRENT_JOB_CONTEXT.get()


class ComparisonJobManager:
    """比較ジョブをプロセス内で期限付きかつスレッドセーフに管理する。"""

    def __init__(
        self,
        *,
        orphan_timeout_seconds: float = DEFAULT_ORPHAN_TIMEOUT_SECONDS,
        terminal_ttl_seconds: float = DEFAULT_TERMINAL_TTL_SECONDS,
        maintenance_interval_seconds: float = DEFAULT_MAINTENANCE_INTERVAL_SECONDS,
        shutdown_timeout_seconds: float = DEFAULT_SHUTDOWN_TIMEOUT_SECONDS,
        clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], datetime] | None = None,
    ) -> None:
        """期限値と時刻供給元を指定してmanagerを開始する。

        Args:
            orphan_timeout_seconds: 未参照の実行中ジョブを中止する秒数。
            terminal_ttl_seconds: 終了状態を最終参照から保持する秒数。
            maintenance_interval_seconds: 期限確認threadの待機秒数。
            shutdown_timeout_seconds: 終了時に各ジョブthreadを待つ上限秒数。
            clock: 期限判定に使用するmonotonic時刻供給元。
            wall_clock: API表示用UTC時刻供給元。
        """
        values = (
            orphan_timeout_seconds,
            terminal_ttl_seconds,
            maintenance_interval_seconds,
            shutdown_timeout_seconds,
        )
        if any(value <= 0 for value in values):
            raise ValueError("comparison job timeouts must be positive")
        self._orphan_timeout_seconds = orphan_timeout_seconds
        self._terminal_ttl_seconds = terminal_ttl_seconds
        self._maintenance_interval_seconds = maintenance_interval_seconds
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._clock = clock
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._jobs: dict[str, _ComparisonJobRecord] = {}
        self._request_jobs: dict[str, str] = {}
        self._closed = False
        self._stop_maintenance = threading.Event()
        self._maintenance_thread: threading.Thread | None = None

    def start(
        self,
        request_id: str,
        comparison_mode: ComparisonMode,
        step_names: Sequence[str],
        runner: ComparisonJobRunner,
        *,
        retry_url: str = "/",
        run_inline: bool = False,
    ) -> tuple[ComparisonJobSnapshot, bool]:
        """request IDに対して比較ジョブを一度だけ開始する。

        Args:
            request_id: ブラウザが同一submitへ発行した識別子。
            comparison_mode: 3つの比較方法のいずれか。
            step_names: 比較方法別の固定工程名。
            runner: 専用threadで実行する比較処理。
            retry_url: 失敗または中止後に比較条件へ戻るローカルURL。
            run_inline: 構築済み結果の軽量な登録を同じthreadで完了する場合はTrue。

        Returns:
            現在状態と、新しいジョブを作成した場合だけTrueとなる値。

        Raises:
            ComparisonJobError: 入力またはmanager状態が不正な場合。
        """
        normalized_request_id = request_id.strip()
        if REQUEST_ID_PATTERN.fullmatch(normalized_request_id) is None:
            raise ComparisonJobError("request IDの形式が不正である。")
        normalized_steps = tuple(name.strip() for name in step_names)
        if not normalized_steps or any(not name for name in normalized_steps):
            raise ComparisonJobError("比較工程を一つ以上指定する。")
        if not retry_url.startswith("/") or retry_url.startswith("//"):
            raise ComparisonJobError("再実行URLはローカル相対URLで指定する。")
        self._maintain()
        with self._lock:
            if self._closed:
                raise ComparisonJobError("比較ジョブmanagerは終了している。")
            existing_job_id = self._request_jobs.get(normalized_request_id)
            if existing_job_id is not None:
                existing = self._jobs.get(existing_job_id)
                if existing is not None:
                    self._touch_locked(existing)
                    return self._snapshot_locked(existing), False
                self._request_jobs.pop(normalized_request_id, None)

            now = self._clock()
            wall_now = self._normalized_wall_time()
            job_id = token_urlsafe(24)
            cancellation = ComparisonCancellationToken()
            record = _ComparisonJobRecord(
                job_id=job_id,
                request_id=normalized_request_id,
                comparison_mode=comparison_mode,
                step_names=normalized_steps,
                status="queued",
                step_number=0,
                step_name=N_("開始待ち"),
                completed_units=None,
                total_units=None,
                started_at=wall_now,
                started_monotonic=now,
                last_accessed_at=wall_now,
                last_accessed_monotonic=now,
                ended_monotonic=None,
                result_url=None,
                retry_url=retry_url,
                result_payload=None,
                error=None,
                failure=None,
                cancellation=cancellation,
            )
            self._jobs[job_id] = record
            self._request_jobs[normalized_request_id] = job_id
            self._ensure_maintenance_thread_locked()
            # OSSからの復帰用に構築済み結果を登録するときは、完了を保証して返す。
            if run_inline:
                self._execute(record, runner)
                snapshot = self._snapshot_locked(record)
            else:
                thread = threading.Thread(
                    target=self._execute,
                    args=(record, runner),
                    name=f"comparison-job-{job_id[:8]}",
                    daemon=True,
                )
                record.thread = thread
                snapshot = self._snapshot_locked(record)
                thread.start()
            LOGGER.info(
                "Comparison job created job=%s mode=%s steps=%d",
                job_id,
                comparison_mode,
                len(normalized_steps),
            )
            return snapshot, True

    def get(self, job_id: str) -> ComparisonJobSnapshot | None:
        """ジョブ状態を取得して最終参照時刻を更新する。

        Args:
            job_id: URLまたはAPIで指定されたジョブID。

        Returns:
            有効なジョブ状態。存在しないか期限切れの場合はNone。
        """
        self._maintain()
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            self._touch_locked(record)
            return self._snapshot_locked(record)

    def get_result(
        self, job_id: str
    ) -> tuple[ComparisonJobSnapshot, object | None] | None:
        """完了ジョブの状態とプロセス内結果を取得する。

        Args:
            job_id: 結果URLに含まれるジョブID。

        Returns:
            完了状態とpayload。未完了、失敗、期限切れの場合はNone。
        """
        self._maintain()
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None or record.status != "completed":
                return None
            self._touch_locked(record)
            return self._snapshot_locked(record), record.result_payload

    def cancel(
        self, job_id: str, *, reason: str = N_("比較を中止した。")
    ) -> ComparisonJobSnapshot | None:
        """ジョブへ冪等な中止要求を設定する。

        Args:
            job_id: 中止対象ジョブID。
            reason: 終了状態へ保持する利用者向け理由。

        Returns:
            中止要求後の状態。存在しないか期限切れの場合はNone。
        """
        self._maintain()
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            self._touch_locked(record)
            if record.status not in TERMINAL_JOB_STATUSES:
                record.cancellation.cancel(reason)
            return self._snapshot_locked(record)

    def cancel_for_interrupt(self, received_monotonic: float) -> tuple[str, ...]:
        """割り込み受信時に実行中だったジョブだけを中止する。

        Args:
            received_monotonic: SIGINTを受信したmonotonic時刻。

        Returns:
            受信時に実行中で、中止要求がまだなかったジョブID。
        """
        interrupted: list[str] = []
        with self._lock:
            for record in self._jobs.values():
                if (
                    record.started_monotonic > received_monotonic
                    or (
                        record.ended_monotonic is not None
                        and record.ended_monotonic < received_monotonic
                    )
                    or record.cancellation.is_cancelled
                ):
                    continue
                interrupted.append(record.job_id)
                if record.status not in TERMINAL_JOB_STATUSES:
                    record.cancellation.cancel(N_("比較を中止した。"))
        return tuple(interrupted)

    def close(self) -> None:
        """新規登録を止め、全実行中ジョブとmaintenance threadを終了する。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            records = tuple(self._jobs.values())
        self._stop_maintenance.set()
        for record in records:
            if record.status not in TERMINAL_JOB_STATUSES:
                record.cancellation.cancel(
                    N_("アプリケーション終了のため比較を中止した。")
                )
        maintenance_thread = self._maintenance_thread
        if maintenance_thread is not None:
            maintenance_thread.join(timeout=self._shutdown_timeout_seconds)
        for record in records:
            thread = record.thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=self._shutdown_timeout_seconds)
                if thread.is_alive():
                    LOGGER.warning(
                        "Comparison job did not stop before shutdown job=%s",
                        record.job_id,
                    )
        LOGGER.info("Comparison job manager closed jobs=%d", len(records))

    def maintain(self) -> None:
        """テストまたは明示呼び出しで期限処理を一度実行する。"""
        self._maintain()

    def _execute(
        self,
        record: _ComparisonJobRecord,
        runner: ComparisonJobRunner,
    ) -> None:
        """一つのrunnerを実行して終了状態へ一度だけ遷移させる。"""
        context = ComparisonJobContext(self, record.job_id, record.cancellation)
        context_token: Token[ComparisonJobContext | None] = _CURRENT_JOB_CONTEXT.set(
            context
        )
        result: ComparisonJobResult | None = None
        try:
            with self._lock:
                if record.status == "queued":
                    record.status = "running"
            context.raise_if_cancelled()
            result = runner(context)
            context.raise_if_cancelled()
            if not result.result_url.startswith("/"):
                raise ComparisonJobError("比較結果URLはローカル相対URLで指定する。")
            with self._lock:
                context.raise_if_cancelled()
                record.status = "completed"
                record.result_url = result.result_url
                record.result_payload = result.payload
                record.error = None
                record.failure = None
                record.ended_monotonic = self._clock()
            LOGGER.info("Comparison job completed job=%s", record.job_id)
        except ComparisonJobCancelled as exc:
            if result is not None and result.cleanup_on_cancel is not None:
                _safe_cleanup(result.cleanup_on_cancel, record.job_id)
            with self._lock:
                record.status = "cancelled"
                record.result_url = None
                record.result_payload = None
                record.error = str(exc)
                record.failure = None
                record.ended_monotonic = self._clock()
            LOGGER.info("Comparison job cancelled job=%s reason=%s", record.job_id, exc)
        except Exception as exc:  # noqa: BLE001 - 利用者向け終了状態へ集約する境界。
            if result is not None and result.cleanup_on_cancel is not None:
                _safe_cleanup(result.cleanup_on_cancel, record.job_id)
            failure = _comparison_job_failure(
                exc,
                step_name=record.step_name,
            )
            # エラーIDを状態APIへ公開する前にログへ記録し、画面表示直後から
            # 同じIDで確実に診断情報を検索できるようにする。
            _log_comparison_job_failure(record.job_id, failure, exc)
            with self._lock:
                record.status = "failed"
                record.result_url = None
                record.result_payload = None
                record.error = failure.summary
                record.failure = failure
                record.ended_monotonic = self._clock()
        finally:
            _CURRENT_JOB_CONTEXT.reset(context_token)

    def _begin_step(
        self,
        job_id: str,
        step_number: int,
        *,
        total_units: int | None,
    ) -> None:
        """実行threadから固定工程を開始する。"""
        with self._lock:
            record = self._required_running_job_locked(job_id)
            if not 1 <= step_number <= len(record.step_names):
                raise ComparisonJobError("比較工程番号が範囲外である。")
            if step_number < record.step_number:
                raise ComparisonJobError("比較工程を前の状態へ戻すことはできない。")
            if step_number == record.step_number:
                raise ComparisonJobError("同じ比較工程を再初期化することはできない。")
            _validate_total_units(total_units)
            record.step_number = step_number
            record.step_name = record.step_names[step_number - 1]
            record.total_units = total_units
            record.completed_units = 0 if total_units is not None else None
            LOGGER.info(
                "Comparison job step started job=%s step=%d/%d name=%s total=%s",
                job_id,
                step_number,
                len(record.step_names),
                record.step_name,
                total_units,
            )

    def _set_total_units(self, job_id: str, total_units: int) -> None:
        """実行threadから現在工程の総数を初回だけ確定する。"""
        _validate_total_units(total_units)
        with self._lock:
            record = self._required_running_job_locked(job_id)
            if record.step_number == 0:
                raise ComparisonJobError("工程開始前に総数を設定できない。")
            if record.total_units is not None and record.total_units != total_units:
                raise ComparisonJobError("確定済みの工程総数を変更できない。")
            record.total_units = total_units
            if record.completed_units is None:
                record.completed_units = 0

    def _advance(self, job_id: str, units: int) -> None:
        """実行threadから現在工程の完了件数を増加させる。"""
        if units < 1:
            raise ComparisonJobError("進捗の増加件数は正でなければならない。")
        with self._lock:
            record = self._required_running_job_locked(job_id)
            if record.total_units is None or record.completed_units is None:
                raise ComparisonJobError("総数未確定の工程は件数を更新できない。")
            next_completed = record.completed_units + units
            if next_completed > record.total_units:
                raise ComparisonJobError("工程完了件数が総数を超えた。")
            record.completed_units = next_completed

    def _required_running_job_locked(self, job_id: str) -> _ComparisonJobRecord:
        """ロック内で更新可能な実行中ジョブを返す。"""
        record = self._jobs.get(job_id)
        if record is None:
            raise ComparisonJobError("比較ジョブが存在しない。")
        if record.status != "running":
            raise ComparisonJobError("終了済み比較ジョブは更新できない。")
        return record

    def _snapshot_locked(self, record: _ComparisonJobRecord) -> ComparisonJobSnapshot:
        """ロック内の内部recordをimmutableな状態へ変換する。"""
        end = record.ended_monotonic
        elapsed = (end if end is not None else self._clock()) - record.started_monotonic
        return ComparisonJobSnapshot(
            job_id=record.job_id,
            status=record.status,
            comparison_mode=record.comparison_mode,
            step_names=record.step_names,
            step_number=record.step_number,
            total_steps=len(record.step_names),
            step_name=record.step_name,
            completed_units=record.completed_units,
            total_units=record.total_units,
            started_at=record.started_at,
            last_accessed_at=record.last_accessed_at,
            elapsed_seconds=max(0.0, elapsed),
            result_url=record.result_url,
            retry_url=record.retry_url,
            error=record.error,
            failure=record.failure,
            cancel_requested=record.cancellation.is_cancelled,
        )

    def _touch_locked(self, record: _ComparisonJobRecord) -> None:
        """ロック内で最終参照時刻を更新する。"""
        record.last_accessed_monotonic = self._clock()
        record.last_accessed_at = self._normalized_wall_time()

    def _maintenance_loop(self) -> None:
        """manager終了まで孤立・終了状態期限を定期確認する。"""
        while not self._stop_maintenance.wait(self._maintenance_interval_seconds):
            self._maintain()

    def _ensure_maintenance_thread_locked(self) -> None:
        """初回ジョブ登録時だけ期限確認threadを開始する。"""
        if self._maintenance_thread is not None:
            return
        self._maintenance_thread = threading.Thread(
            target=self._maintenance_loop,
            name="comparison-job-maintenance",
            daemon=True,
        )
        self._maintenance_thread.start()

    def _maintain(self) -> None:
        """期限切れ状態を削除し、孤立ジョブへ中止を要求する。"""
        cancellations: list[ComparisonCancellationToken] = []
        expired_count = 0
        now = self._clock()
        with self._lock:
            for job_id, record in tuple(self._jobs.items()):
                idle_seconds = now - record.last_accessed_monotonic
                if (
                    record.status in {"queued", "running"}
                    and idle_seconds >= self._orphan_timeout_seconds
                ):
                    if not record.cancellation.is_cancelled:
                        cancellations.append(record.cancellation)
                    continue
                if (
                    record.status in TERMINAL_JOB_STATUSES
                    and idle_seconds >= self._terminal_ttl_seconds
                ):
                    self._jobs.pop(job_id, None)
                    if self._request_jobs.get(record.request_id) == job_id:
                        self._request_jobs.pop(record.request_id, None)
                    expired_count += 1
        for cancellation in cancellations:
            cancellation.cancel(
                N_("状態取得が5分間なかったため、比較を中止して一時資源を削除した。")
            )
        if cancellations:
            LOGGER.info("Orphan comparison jobs cancelled count=%d", len(cancellations))
        if expired_count:
            LOGGER.info("Terminal comparison jobs expired count=%d", expired_count)

    def _normalized_wall_time(self) -> datetime:
        """UTC timezone付きの画面表示用時刻を返す。"""
        value = self._wall_clock()
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def _validate_total_units(total_units: int | None) -> None:
    """工程総数が未確定または0以上であることを検証する。"""
    if total_units is not None and total_units < 0:
        raise ComparisonJobError("工程総数は0以上でなければならない。")


def _comparison_job_failure(
    exception: BaseException,
    *,
    step_name: str,
) -> ComparisonJobFailure:
    """元例外を画面とAPIへ公開できる固定文言へ変換する。

    Args:
        exception: 比較runnerから送出された元例外または処理位置付き例外。
        step_name: 失敗時に実行していた固定工程名。

    Returns:
        技術例外文字列や絶対パスを含まない失敗情報。
    """
    if isinstance(exception, ComparisonOperationError):
        kind = exception.kind
        operation = exception.operation
        target_page = _safe_failure_target_page(exception.target_page)
        comparison_side = exception.comparison_side
    else:
        kind = _inferred_failure_kind(exception)
        operation = step_name or N_("比較処理")
        target_page = None
        comparison_side = None

    summary, cause, action = _failure_presentation(kind)
    safe_comparison_side: ComparisonSide | None = None
    if comparison_side == "old":
        safe_comparison_side = "old"
    elif comparison_side == "new":
        safe_comparison_side = "new"
    return ComparisonJobFailure(
        summary=summary,
        step_name=step_name or N_("比較処理"),
        target_page=target_page,
        comparison_side=safe_comparison_side,
        operation=operation or N_("比較処理"),
        cause=cause,
        action=action,
        error_id=f"ERR-{token_hex(6)}",
    )


def _inferred_failure_kind(exception: BaseException) -> ComparisonFailureKind:
    """処理位置を付与されていない既知例外を安全な分類へ変換する。

    Args:
        exception: runner境界まで直接到達した例外。

    Returns:
        例外型だけから判定できる失敗分類。
    """
    if isinstance(exception, sqlite3.Error):
        return "comment_database"
    if isinstance(exception, OSError):
        return "file_io"
    if isinstance(exception, ValueError):
        return "input"
    return "unknown"


def _failure_presentation(
    kind: ComparisonFailureKind,
) -> tuple[str, str, str]:
    """失敗分類に対応する固定の要約、原因、推奨操作を返す。

    Args:
        kind: 比較失敗の内部分類。

    Returns:
        利用者向け要約、原因、推奨操作。
    """
    presentations: dict[ComparisonFailureKind, tuple[str, str, str]] = {
        "target_scan": (
            N_("比較対象ページを確認できなかった。"),
            N_("比較フォルダーが見つからないか、内容を読み取れなかった。"),
            N_("変更前・変更後のサイトを再生成し、フォルダーを変更せずに再実行する。"),
        ),
        "file_io": (
            N_("比較対象のファイルを読み取れなかった。"),
            N_("ファイルが見つからないか、読み取り権限がない。"),
            N_("比較対象を再生成し、ファイルとアクセス権を確認してから再実行する。"),
        ),
        "html_extraction": (
            N_("ページの本文を抽出できなかった。"),
            N_("HTMLの内容または構造を解析できなかった。"),
            N_(
                "対象ページをブラウザで開けることを確認し、サイトを再生成してから再実行する。"
            ),
        ),
        "image_inspection": (
            N_("ページから参照される画像を確認できなかった。"),
            N_("画像参照または画像ファイルの内容を確認できなかった。"),
            N_(
                "サイト内の画像参照とファイルを確認し、サイトを再生成してから再実行する。"
            ),
        ),
        "diff_calculation": (
            N_("ページの差分を計算できなかった。"),
            N_("変更前後の本文を比較できなかった。"),
            N_("対象ページを再生成し、比較フォルダーを変更せずに再実行する。"),
        ),
        "comment_database": (
            N_("コメントDBを読み取れなかった。"),
            N_("コメントDBを開けないか、保存内容を読み取れなかった。"),
            N_("コメントDBの保存先とアクセス権を確認してから再実行する。"),
        ),
        "git": (
            N_("Gitの比較情報を準備できなかった。"),
            N_("Gitリポジトリまたは指定したリビジョンを確認できなかった。"),
            N_(
                "Git 2.30.0以上、リポジトリ、および比較元・比較先を確認してから再実行する。"
            ),
        ),
        "asciidoc": (
            N_("文書から比較用HTMLを生成できなかった。"),
            N_("文書変換または変換結果の読み取りを完了できなかった。"),
            N_("対象文書と参照ファイルを確認し、問題を修正してから再実行する。"),
        ),
        "input": (
            N_("比較条件または比較結果を確認できなかった。"),
            N_("比較に必要な入力または生成結果が有効でなかった。"),
            N_("比較条件と生成済みファイルを確認してから再実行する。"),
        ),
        "unknown": (
            N_("比較中に予期しないエラーが発生した。"),
            N_("比較処理を完了できなかった。"),
            N_("エラーIDでログを確認し、同じ条件で再実行する。"),
        ),
    }
    return presentations[kind]


def _safe_failure_target_page(value: str | None) -> str | None:
    """公開可能な相対ページパスだけを返す。

    Args:
        value: 処理境界が報告した対象ページ。

    Returns:
        正規化した相対パス。絶対パスや上位参照の場合はNone。
    """
    if value is None or not value.strip() or "\x00" in value:
        return None
    windows_path = PureWindowsPath(value)
    normalized = value.replace("\\", "/")
    posix_path = PurePosixPath(normalized)
    if windows_path.is_absolute() or windows_path.drive or posix_path.is_absolute():
        return None
    if not posix_path.parts or any(
        part in {"", ".", ".."} for part in posix_path.parts
    ):
        return None
    return posix_path.as_posix()


def _log_comparison_job_failure(
    job_id: str,
    failure: ComparisonJobFailure,
    exception: BaseException,
) -> None:
    """元例外メッセージを除外し、エラーID付きの診断位置を記録する。

    Args:
        job_id: 失敗した比較ジョブID。
        failure: 画面と共通の安全な失敗情報。
        exception: runnerから送出された元例外または処理位置付き例外。
    """
    root_exception = (
        exception.original_exception
        if isinstance(exception, ComparisonOperationError)
        else exception
    )
    stack_positions = " <- ".join(
        f"{os.path.basename(frame.filename)}:{frame.lineno}:{frame.name}"
        for frame in traceback.extract_tb(root_exception.__traceback__)
    )
    LOGGER.error(
        "Comparison job failed error_id=%s job=%s step=%s target=%s "
        "side=%s operation=%s exception_type=%s traceback=%s",
        failure.error_id,
        job_id,
        failure.step_name,
        failure.target_page or "-",
        failure.comparison_side or "-",
        failure.operation,
        type(root_exception).__name__,
        stack_positions or "-",
    )


def process_exit_signal(returncode: int | None) -> str:
    """POSIXの負の子プロセス終了コードをシグナル名称に変換する。"""
    if os.name != "posix" or returncode is None or returncode >= 0:
        return "-"
    try:
        return signal.Signals(-returncode).name
    except ValueError:
        return str(-returncode)


def _request_process_termination(process: subprocess.Popen[Any]) -> None:
    """実行中の場合だけ子プロセスへ通常終了を要求する。"""
    if process.poll() is None:
        try:
            process.terminate()
        except OSError:
            LOGGER.exception("Failed to terminate comparison child process")


def _terminate_and_wait(process: subprocess.Popen[Any]) -> None:
    """子プロセスを終了し、猶予後も残る場合は強制終了する。"""
    _request_process_termination(process)
    try:
        process.communicate(timeout=DEFAULT_PROCESS_TERMINATE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            LOGGER.exception("Failed to kill comparison child process")
        process.communicate()


def _safe_cleanup(cleanup: Callable[[], None], job_id: str) -> None:
    """中止時cleanup失敗を記録し、元の終了状態を維持する。"""
    try:
        cleanup()
    except Exception:  # noqa: BLE001 - shutdown境界ではログ後に終了を継続する。
        LOGGER.exception("Comparison job cleanup failed job=%s", job_id)
