"""コンソール起動のWebサービスと比較中の割り込みを管理する。"""

from __future__ import annotations

from collections import deque
import os
import signal
from time import monotonic, time
from types import FrameType

from fastapi import FastAPI
import uvicorn
from uvicorn.config import STARTUP_FAILURE

from markup_diff_review.comparison_job import ComparisonJobManager
from markup_diff_review.logging_config import get_logger

LOGGER = get_logger(__name__)
INTERRUPT_REPEAT_SECONDS = 1.0


class ConsoleWebServer(uvicorn.Server):
    """比較中のSIGINTをジョブ中止へ変換し、明示的なサーバー終了も維持する。"""

    def __init__(
        self,
        config: uvicorn.Config,
        job_manager: ComparisonJobManager,
        *,
        protect_interrupts: bool,
    ) -> None:
        """サーバーと割り込みの設定を保持する。

        Args:
            config: Uvicornの起動設定。
            job_manager: 比較ジョブの状態を管理するインスタンス。
            protect_interrupts: POSIXの比較中割り込みを中止へ変換する場合はTrue。
        """
        super().__init__(config)
        self._job_manager = job_manager
        self._protect_interrupts = protect_interrupts
        self._pending_signals: deque[tuple[int, float, float]] = deque()
        self._last_comparison_interrupt: float | None = None

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        """受信シグナルと時刻を記録し、ロック取得やI/Oを通常ループへ委ねる。

        Args:
            sig: OSから受信したシグナル番号。
            frame: シグナルハンドラーに渡されるPythonフレーム。
        """
        if self.should_exit:
            # 明示的なshutdownの強制終了操作はUvicornの既存契約を維持する。
            super().handle_exit(sig, frame)
            return
        self._pending_signals.append((sig, monotonic(), time()))

    async def on_tick(self, counter: int) -> bool:
        """受信順にシグナルを判断してからUvicornの通常処理を継続する。

        Args:
            counter: Uvicornのメインループカウンター。
        """
        while self._pending_signals:
            sig, received, wall_time = self._pending_signals.popleft()
            jobs: tuple[str, ...] = ()
            action = "shutdown"
            if (
                self._protect_interrupts
                and sig == signal.SIGINT
                and not self.should_exit
            ):
                # uv等が端末のSIGINTを子へ転送する場合があるため、一つの
                # 割り込みで二重に終了判断しない。再度の操作は1秒後に受け付ける。
                if (
                    self._last_comparison_interrupt is not None
                    and received - self._last_comparison_interrupt
                    < INTERRUPT_REPEAT_SECONDS
                ):
                    action = "duplicate_interrupt"
                else:
                    jobs = self._job_manager.cancel_for_interrupt(received)
                    if jobs:
                        self._last_comparison_interrupt = received
                        action = "cancel_comparison"
            LOGGER.info(
                "Web service signal received pid=%d parent_pid=%d process_group=%s "
                "foreground_group=%s signal=%s number=%d received_at=%.6f action=%s jobs=%s",
                os.getpid(),
                os.getppid(),
                os.getpgrp() if os.name == "posix" else "-",
                _foreground_process_group(),
                signal.Signals(sig).name,
                sig,
                wall_time,
                action,
                ",".join(jobs) or "-",
            )
            if action == "shutdown":
                super().handle_exit(sig, None)
        return await super().on_tick(counter)


def _foreground_process_group() -> int | str:
    """端末があるPOSIX環境でフォアグラウンドのプロセスグループを取得する。"""
    if os.name == "posix":
        try:
            return os.tcgetpgrp(0)
        except OSError:
            pass
    return "-"


def run_console_server(app: FastAPI, *, host: str, port: int) -> None:
    """単一プロセスのUvicornを指定されたホスト・ポートで起動する。

    Args:
        app: 比較ジョブmanagerを所有するFastAPIアプリ。
        host: Webサービスのbind先。
        port: Webサービスのポート番号。
    """
    config = uvicorn.Config(app, host=host, port=port, log_config=None)
    server = ConsoleWebServer(
        config,
        app.state.comparison_job_manager,
        protect_interrupts=os.name == "posix",
    )
    try:
        server.run()
    except KeyboardInterrupt:
        # uvicorn.runと同様、明示終了時に復元されたSIGINTを正常終了へ変換する。
        pass
    if not server.started:
        raise SystemExit(STARTUP_FAILURE)
