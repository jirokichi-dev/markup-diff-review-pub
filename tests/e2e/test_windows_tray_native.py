"""Windows配布物の実トレイを対話デスクトップで検証する任意のe2eである。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TARGET_EXE = os.environ.get("ADR_WINDOWS_TRAY_EXE", "")
TARGET_MSIX = os.environ.get("ADR_WINDOWS_TRAY_APP_ID", "")


@pytest.mark.integration
@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-024")
@pytest.mark.skipif(
    sys.platform != "win32" or not (TARGET_EXE or TARGET_MSIX),
    reason="ビルド済みWindows配布物を指定したCIの対話デスクトップで実行する。",
)
def test_adr_sc_024_packaged_native_tray() -> None:
    """ADR-SC-024: 実配布物のShell UI、関連付け起動、描画、復元と正常終了を確認する。"""
    target = "msix" if TARGET_MSIX else "exe"
    artifacts = PROJECT_ROOT / "test-results" / "windows-tray" / target
    artifacts.mkdir(parents=True, exist_ok=True)
    # 古い成功結果を再利用しない。失敗時もPowerShellの診断をpytestに残す。
    report_path = artifacts / "result.json"
    report_path.unlink(missing_ok=True)
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(Path(__file__).with_name("check-windows-tray.ps1")),
        "-ArtifactDirectory",
        str(artifacts),
    ]
    if TARGET_MSIX:
        command.extend(["-ApplicationId", TARGET_MSIX])
    else:
        command.extend(["-ExecutablePath", str(Path(TARGET_EXE).resolve())])
    command.append("-RestartExplorer")
    completed = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=480,
        check=False,
    )
    output = completed.stdout + "\n" + completed.stderr
    (artifacts / "driver.log").write_text(output, encoding="utf-8")
    print(output)
    assert completed.returncode == 0, output
    report = json.loads(report_path.read_text(encoding="utf-8-sig"))
    assert report["success"] is True
    assert report["target"] == target
    expected = {
        "startup",
        "icon_pixels_and_unicode_menu",
        "menu_cancel_reopen",
        "mouse_web_menu",
        "mouse_default_action",
        "keyboard_default_action",
        "keyboard_log_menu",
        "keyboard_graceful_exit",
        "restart_releases_instance_lock",
        "mouse_graceful_exit",
        "explorer_restart_and_action",
        "bounded_reset_shutdown_cycles",
    }
    assert set(report["checks"]) == expected
    assert report["dpi"] >= 96
    restart = report["explorer_restart"]
    assert restart["stage"] == "restored"
    assert {
        "old_explorer_ids",
        "current_explorer_ids",
        "new_explorer_ids",
        "expected_app_ids",
        "current_app_ids",
        "notification_area_ready",
        "tray_present",
        "tray_visible",
        "http_ready",
        "probe_errors",
    } <= restart.keys()
    assert len(report["icon_matches"]) >= 6
    assert min(report["icon_matches"]) >= 0.90
    assert [cycle["cycle"] for cycle in report["reset_shutdown_cycles"]] == [1, 2]
    assert all(
        cycle["connection_resets"] == 8 and cycle["elapsed_ms"] > 0
        for cycle in report["reset_shutdown_cycles"]
    )
    assert (artifacts / "initial-menu.png").is_file()
    assert (artifacts / "initial-ui.txt").is_file()
