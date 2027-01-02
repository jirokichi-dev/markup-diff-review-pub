"""標準lintの型検査と失敗時の停止を検証する。"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

PROJECT_ROOT = Path(__file__).parents[2]


@pytest.mark.skipif(sys.platform == "win32", reason="Bashスクリプトの検証である")
@pytest.mark.parametrize(
    ("failed_command", "expected_count", "expected_message"),
    [
        ("", 7, "=== すべての静的解析が完了した ==="),
        ("run pyright", 3, "[NG] Pyright で型エラーが検出された"),
        (
            "run pyright --pythonplatform Windows",
            4,
            "[NG] Pyright (Windows) で型エラーが検出された",
        ),
    ],
)
def test_lint_sh_pyright_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_command: str,
    expected_count: int,
    expected_message: str,
) -> None:
    """合成したuvでlintの実行順と型検査エラー時の終了を確認する。

    Args:
        tmp_path: uvの代替スクリプトと実行記録の出力先。
        monkeypatch: 代替スクリプト用の環境変数設定。
        failed_command: 非0で終了する合成uvコマンド。空文字の場合は全て成功する。
        expected_count: lintが実行するuvコマンドの件数。
        expected_message: lintの出力に含まれる結果メッセージ。
    """
    commands = [
        "run ruff check src tests bin",
        "run black --check src tests bin",
        "run pyright",
        "run pyright --pythonplatform Windows",
        "run python bin/update_localization.py --check",
        "run python bin/update_oss_inventory.py --check",
        "run python bin/distribution_materials.py --check",
    ]
    uv_stub = tmp_path / "uv"
    uv_stub.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "$LINT_TEST_LOG"\n'
        'if [ "$*" = "$LINT_TEST_FAILURE" ]; then exit 17; fi\n',
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)
    log = tmp_path / "lint.log"
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("LINT_TEST_LOG", str(log))
    monkeypatch.setenv("LINT_TEST_FAILURE", failed_command)

    result = subprocess.run(
        ["bash", str(PROJECT_ROOT / "bin/lint.sh")],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == (1 if failed_command else 0), result.stdout
    assert log.read_text(encoding="utf-8").splitlines() == commands[:expected_count]
    assert expected_message in result.stdout
