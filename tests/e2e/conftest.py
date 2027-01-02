"""Playwright e2eテスト用のローカルWeb UI起動fixtureを提供する。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import platform
import signal
import socket
import subprocess
import threading
import time
from urllib.error import URLError
from urllib.request import urlopen

import pytest
import uvicorn
from fastapi import FastAPI
from playwright.sync_api import Page

from markup_diff_review.git_capability import GitCapability
from markup_diff_review.server import create_app


@dataclass(frozen=True, slots=True)
class LiveServer:
    """e2eテストからアクセスするローカルWeb UIの接続情報を表す。"""

    url: str


@pytest.fixture()
def export_readonly_review_package() -> Callable[[Page, Path], None]:
    """従来の閲覧専用形式を内部HTTP出力から取得するfixture。"""

    def export(page: Page, destination: Path) -> None:
        """pageの比較条件を使い閲覧専用ZIPをdestinationへ保存する。"""
        form = page.locator("form.review-package-export")
        fields = form.evaluate("form => Object.fromEntries(new FormData(form))")
        fields["editable"] = "0"
        response = page.request.post(form.evaluate("form => form.action"), form=fields)
        assert response.ok, response.text()
        destination.write_bytes(response.body())

    return export


@pytest.fixture(scope="session")
def browser_context_args(
    browser_context_args: dict[str, object],
) -> dict[str, object]:
    """Playwrightのブラウザコンテキストを再現しやすい条件へ固定する。

    Args:
        browser_context_args: pytest-playwrightが提供する既定のコンテキスト設定。

    Returns:
        e2eテスト全体へ適用するブラウザコンテキスト設定。
    """
    return {
        **browser_context_args,
        "locale": "ja-JP",
        "viewport": {"width": 1366, "height": 900},
    }


@pytest.fixture()
def live_server(tmp_path: Path) -> Iterator[LiveServer]:
    """FastAPIアプリを同一Pythonプロセス内の一時ポートで起動する。

    Args:
        tmp_path: テストごとに全体設定を分離する一時ディレクトリ。

    Yields:
        PlaywrightからアクセスするローカルWeb UIのURL。
    """
    yield from _serve_app(
        create_app(initial_settings_path=tmp_path / "settings.sqlite3")
    )


@pytest.fixture()
def packaged_japanese_server(tmp_path: Path) -> Iterator[LiveServer]:
    """CIが指定した配布実行ファイルをループバックで起動する。

    Args:
        tmp_path: 合成データ用のDBと起動ログを置く一時ディレクトリ。
    """
    executable_path = os.environ.get("ADR_PACKAGED_JAPANESE_INLINE_EXE")
    if executable_path is None:
        pytest.skip("配布実行ファイル指定時に実行する")
    executable = Path(executable_path).resolve(strict=True)
    assert executable.is_file()
    with executable.open("rb") as file:
        sha256 = hashlib.file_digest(file, "sha256").hexdigest()
    print(
        f"Packaged Japanese inline E2E: file={executable.name} "
        f"os={platform.system()} arch={platform.machine()} sha256={sha256} "
        f"commit={os.environ.get('GITHUB_SHA', 'local')} "
        f"run={os.environ.get('GITHUB_RUN_ID', 'local')} "
        f"attempt={os.environ.get('GITHUB_RUN_ATTEMPT', 'local')}",
        flush=True,
    )
    host = "127.0.0.1"
    port = _find_unused_port(host)
    url = f"http://{host}:{port}"
    app_log = tmp_path / "app.log"
    env = os.environ.copy()
    for key in ("MARKUP_DIFF_REVIEW_NODE", "NODE_ICU_DATA", "NODE_OPTIONS"):
        env.pop(key, None)
    if os.name == "nt":
        # Windowsのos.environは名前の大文字小文字を吸収するが、コピー後のdictは区別する。
        windows = Path(os.environ["SystemRoot"])
        env["PATH"] = os.pathsep.join((str(windows / "System32"), str(windows)))
        env["LOCALAPPDATA"] = str(tmp_path / "local-app-data")
    else:
        env["PATH"] = "/usr/bin:/bin"

    console_log = tmp_path / "process.log"
    with console_log.open("wb") as console:
        process = subprocess.Popen(
            [
                str(executable),
                "--host",
                host,
                "--port",
                str(port),
                "--no-open-browser",
                "--db",
                str(tmp_path / "review.sqlite3"),
                "--log-file",
                str(app_log),
            ],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=console,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
        )
        try:
            _wait_until_ready(url, timeout_seconds=60)
            yield LiveServer(url=url)
        except RuntimeError:
            for log in (console_log, app_log):
                if log.is_file():
                    print(log.read_text(encoding="utf-8", errors="replace"))
            raise
        finally:
            _stop_packaged_server(process)


def _stop_packaged_server(process: subprocess.Popen[bytes]) -> None:
    """テストが起動したPyInstallerの親子プロセスを終了する。

    Args:
        process: 配布実行ファイルを起動したプロセス。
    """
    if process.poll() is not None:
        return
    if os.name == "nt":
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        subprocess.run(
            (str(taskkill), "/PID", str(process.pid), "/T", "/F"),
            check=True,
            timeout=15,
            capture_output=True,
        )
    else:
        os.killpg(process.pid, signal.SIGTERM)
    process.wait(timeout=15)


@pytest.fixture()
def git_unavailable_live_server(tmp_path: Path) -> Iterator[LiveServer]:
    """Git未検出として固定したローカルWeb UIを起動する。

    Args:
        tmp_path: テストごとに全体設定を分離する一時ディレクトリ。

    Yields:
        Git比較を提供しないローカルWeb UIのURL。
    """
    yield from _serve_app(
        create_app(
            git_capability=GitCapability(status="missing"),
            initial_settings_path=tmp_path / "settings.sqlite3",
        )
    )


def _serve_app(app: FastAPI) -> Iterator[LiveServer]:
    """指定したFastAPIアプリを一時ポートで起動する。

    Args:
        app: e2eテスト対象のFastAPIアプリ。

    Yields:
        PlaywrightからアクセスするローカルWeb UIのURL。
    """
    host = "127.0.0.1"
    port = _find_unused_port(host)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        access_log=False,
        lifespan="off",
        log_level="warning",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)

    thread.start()
    base_url = f"http://{host}:{port}"
    _wait_until_ready(base_url)
    try:
        yield LiveServer(url=base_url)
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.fixture()
def e2e_artifact_dir() -> Path:
    """e2eテストが生成するスクリーンショットや一時DBの保存先を返す。

    Args:
        なし。

    Returns:
        e2e成果物を保存するディレクトリ。
    """
    artifact_dir = Path("test-results") / "e2e"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    return artifact_dir


def _find_unused_port(host: str) -> int:
    """OSから一時的に利用可能なTCPポート番号を取得する。

    Args:
        host: bind対象のホスト名。

    Returns:
        利用可能なTCPポート番号。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _wait_until_ready(base_url: str, *, timeout_seconds: int = 10) -> None:
    """ローカルWeb UIがHTTPリクエストを受け付けるまで待機する。

    Args:
        base_url: 待機対象のローカルWeb UI URL。
        timeout_seconds: 起動を待つ全体の秒数。

    Raises:
        RuntimeError: タイムアウトまでにWeb UIが起動しない場合。
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            with urlopen(base_url, timeout=0.2) as response:
                if response.status == 200:
                    return
        # Windows runnerでは接続後の初回応答が0.2秒を超えることがある。
        # 単発の応答タイムアウトも起動失敗と断定せず、全体期限まで再試行する。
        except (TimeoutError, URLError):
            time.sleep(0.1)
    raise RuntimeError(f"Timed out waiting for e2e server: {base_url}")
