"""PyInstaller exe化シナリオを検証するテストである。"""

import os
from pathlib import Path
from typing import Any

import pytest

from markup_diff_review import __version__
from markup_diff_review import build_exe


@pytest.mark.scenario("ADR-SC-008")
def test_adr_sc_008_build_args_include_templates_and_static() -> None:
    """ADR-SC-008: PyInstaller引数にテンプレートとstatic同梱設定が含まれることを検証する。"""
    project_root = Path(__file__).resolve().parents[2]

    args = build_exe.build_pyinstaller_args(
        project_root,
        data_separator=";",
        suppress_console=False,
    )

    assert "--onefile" in args
    assert "--name" in args
    artifact_name = args[args.index("--name") + 1]
    assert artifact_name.startswith("markup-diff-review-")
    assert "--noconsole" not in args
    assert str(project_root / "src" / "markup_diff_review" / "cli.py") in args
    add_data_values = [
        args[index + 1] for index, value in enumerate(args) if value == "--add-data"
    ]
    assert (
        f"{project_root / 'src' / 'markup_diff_review' / 'templates'};"
        "markup_diff_review/templates"
    ) in add_data_values
    assert (
        f"{project_root / 'src' / 'markup_diff_review' / 'static'};"
        "markup_diff_review/static"
    ) in add_data_values


@pytest.mark.scenario("ADR-SC-008")
def test_adr_sc_008_build_args_can_suppress_windows_console() -> None:
    """ADR-SC-008: Windows配布向けにコンソールなし起動を指定できることを検証する。"""
    project_root = Path(__file__).resolve().parents[2]

    args = build_exe.build_pyinstaller_args(
        project_root,
        data_separator=";",
        suppress_console=True,
    )

    assert "--noconsole" in args


@pytest.mark.scenario("ADR-SC-008")
def test_adr_sc_008_suppresses_console_by_default_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-008: Windowsでは既定でPyInstallerのコンソールを抑止することを検証する。"""
    monkeypatch.setattr(build_exe.os, "name", "nt")

    assert build_exe._should_suppress_console() is True


@pytest.mark.scenario("ADR-SC-024")
def test_adr_sc_024_windows_build_collects_tray_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-024: 静的ICOを同梱し、旧トレイの動的importと混入を除く。"""
    project_root = Path(__file__).resolve().parents[2]
    monkeypatch.setattr(build_exe, "_is_windows", lambda: True)

    args = build_exe.build_pyinstaller_args(
        project_root,
        data_separator=";",
        suppress_console=True,
        artifact_name="markup-diff-review-windows-x64",
    )

    hidden_imports = [
        args[index + 1]
        for index, value in enumerate(args)
        if value == "--hidden-import"
    ]
    assert hidden_imports == []
    excluded = [
        args[index + 1]
        for index, value in enumerate(args)
        if value == "--exclude-module"
    ]
    assert {"pystray", "PIL", "six"} <= set(excluded)
    assert (project_root / "src/markup_diff_review/static/tray.ico").is_file()


@pytest.mark.scenario("ADR-SC-008")
def test_adr_sc_008_writes_windows_version_resource(tmp_path: Path) -> None:
    """ADR-SC-008: 指定値からWindows Version Resourceを生成する。"""
    version = "1.2.3rc1"
    version_file = build_exe.write_windows_version_resource(
        tmp_path / "version.txt",
        version=version,
    )

    version_text = version_file.read_text(encoding="utf-8")
    compile(version_text, str(version_file), "eval")
    assert "filevers=(1, 2, 3, 0)" in version_text
    assert "prodvers=(1, 2, 3, 0)" in version_text
    assert f"StringStruct('FileVersion', {version!r})" in version_text
    assert f"StringStruct('ProductVersion', {version!r})" in version_text
    assert (
        "StringStruct('OriginalFilename', "
        "'markup-diff-review-windows-x64.exe')" in version_text
    )


def test_vscode_bridge_build_uses_a_console_on_windows() -> None:
    """Windowsでも比較実行ファイルが標準入出力を利用できることを確認する。"""
    root = Path(__file__).resolve().parents[2]
    artifact = build_exe.distribution_name(
        system="Windows", machine="AMD64", vscode_bridge=True
    )
    args = build_exe.build_pyinstaller_args(
        root, suppress_console=True, artifact_name=artifact, vscode_bridge=True
    )

    assert args[-1] == str(root / "extensions/vscode/bridge.py")
    assert "--console" in args
    assert "--noconsole" not in args
    assert args[args.index("--name") + 1] == "markup-diff-review-vscode-windows-x64"
    assert ("--exclude-module", "readline") in tuple(zip(args, args[1:]))


@pytest.mark.scenario("ADR-SC-008")
def test_adr_sc_008_run_pyinstaller_adds_windows_version_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-008: WindowsビルドでVersion ResourceをPyInstallerへ渡す。"""
    project_root = Path(__file__).resolve().parents[2]
    calls: list[dict[str, Any]] = []

    def fake_run(
        command: tuple[str, ...], *, cwd: Path, env: dict[str, str], check: bool
    ) -> None:
        """テスト用にWindowsビルド引数と一時Version Resourceを記録する。

        Args:
            command: 実行コマンド。
            cwd: 作業ディレクトリ。
            check: エラー時に例外を送出する場合はTrue。
        """
        version_file_index = command.index("--version-file") + 1
        version_file = Path(command[version_file_index])
        calls.append(
            {
                "command": command,
                "cwd": cwd,
                "check": check,
                "version_text": version_file.read_text(encoding="utf-8"),
            }
        )

    monkeypatch.setattr(build_exe, "_is_windows", lambda: True)
    monkeypatch.setenv("SystemRoot", str(project_root / "test-windows"))
    monkeypatch.setattr(build_exe, "validate_bundled_runtime", lambda root: None)
    monkeypatch.setattr(build_exe.subprocess, "run", fake_run)

    build_exe.run_pyinstaller(project_root)

    assert calls
    assert "--noconsole" in calls[0]["command"]
    assert "--version-file" in calls[0]["command"]
    assert f"StringStruct('FileVersion', {__version__!r})" in calls[0]["version_text"]
    assert (
        f"StringStruct('ProductVersion', {__version__!r})" in calls[0]["version_text"]
    )


@pytest.mark.scenario("ADR-SC-008")
def test_adr_sc_008_run_pyinstaller_invokes_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-008: ビルド処理がPyInstallerコマンドを実行することを検証する。"""
    project_root = Path(__file__).resolve().parents[2]
    calls: list[dict[str, Any]] = []

    def fake_run(
        command: tuple[str, ...], *, cwd: Path, env: dict[str, str], check: bool
    ) -> None:
        """テスト用にsubprocess.runの引数を記録する。

        Args:
            command: 実行コマンド。
            cwd: 作業ディレクトリ。
            check: エラー時に例外を送出する場合はTrue。
        """
        calls.append({"command": command, "cwd": cwd, "check": check})

    monkeypatch.setattr(build_exe.subprocess, "run", fake_run)
    monkeypatch.setattr(build_exe, "validate_bundled_runtime", lambda root: None)

    build_exe.run_pyinstaller(project_root)

    assert calls
    assert calls[0]["command"][0] == "pyinstaller"
    assert "--add-data" in calls[0]["command"]
    assert calls[0]["cwd"] == project_root
    assert calls[0]["check"] is True


@pytest.mark.scenario("ADR-SC-008")
def test_adr_sc_008_build_dll_search_is_independent_of_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-008: tmp_pathのPython/Windowsだけを探索し、Java等と親環境を分離する。"""
    monkeypatch.setattr(build_exe, "_is_windows", lambda: True)
    monkeypatch.setattr(build_exe.sys, "base_prefix", str(tmp_path / "python"))
    monkeypatch.setattr(
        build_exe.sys, "executable", str(tmp_path / "venv/Scripts/python.exe")
    )
    original = {
        "Path": str(tmp_path / "Java/bin"),
        "SystemRoot": str(tmp_path / "Windows"),
        "PYTHONPATH": "rebuilt-wheel",
    }
    observed = build_exe.pyinstaller_environment(original)
    changed = build_exe.pyinstaller_environment(
        {**original, "Path": str(tmp_path / "other/bin")}
    )
    assert observed == changed
    assert observed["PYTHONPATH"] == "rebuilt-wheel"
    assert "Java" in original["Path"]
    assert "Java" not in observed["PATH"] and "other" not in observed["PATH"]
    assert set(observed["PATH"].split(os.pathsep)) == {
        str(tmp_path / "venv/Scripts"),
        str(tmp_path / "python"),
        str(tmp_path / "python/DLLs"),
        str(tmp_path / "Windows/System32"),
        str(tmp_path / "Windows"),
    }


@pytest.mark.scenario("ADR-SC-011")
def test_adr_sc_011_build_args_include_bundled_runtime() -> None:
    """ADR-SC-011: PyInstaller引数へ固定Node.jsとAsciidoctor.js一式を含める。"""
    project_root = Path(__file__).resolve().parents[2]

    args = build_exe.build_pyinstaller_args(
        project_root,
        data_separator=";",
        suppress_console=False,
        artifact_name="markup-diff-review-test",
    )

    assert "--add-binary" in args
    binary_value = args[args.index("--add-binary") + 1]
    binary_source, binary_destination = binary_value.split(";", maxsplit=1)
    expected_node_name = "node.exe" if os.name == "nt" else "node"
    assert Path(binary_source).name == expected_node_name
    assert binary_destination == "markup_diff_review/runtime/node"
    data_values = [
        args[index + 1] for index, value in enumerate(args) if value == "--add-data"
    ]
    assert any("runtime/asciidoctor" in value for value in data_values)
    assert any(
        Path(value.split(";", maxsplit=1)[0]).name == "LICENSE"
        and value.split(";", maxsplit=1)[1] == "markup_diff_review/runtime/node"
        for value in data_values
    )


@pytest.mark.scenario("ADR-SC-011")
def test_adr_sc_011_uses_os_arch_specific_artifact_name() -> None:
    """ADR-SC-011: Windows x64とmacOS arm64/x64の成果物名を分離する。"""
    assert build_exe.distribution_name(system="Windows", machine="AMD64") == (
        "markup-diff-review-windows-x64"
    )
    assert build_exe.distribution_name(system="Darwin", machine="arm64") == (
        "markup-diff-review-macos-arm64"
    )
    assert build_exe.distribution_name(system="Darwin", machine="x86_64") == (
        "markup-diff-review-macos-x64"
    )
    with pytest.raises(ValueError, match="配布対象外"):
        build_exe.distribution_name(system="Linux", machine="x86_64")


@pytest.mark.scenario("ADR-SC-011")
def test_adr_sc_011_rejects_missing_or_wrong_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-011: 必須ファイル不足と固定版でないNode.jsを拒否する。"""
    with pytest.raises(FileNotFoundError):
        build_exe.validate_bundled_runtime(tmp_path)

    runtime = tmp_path / "src" / "markup_diff_review" / "runtime"
    node_dir = runtime / "node"
    asciidoctor_dir = runtime / "asciidoctor"
    (asciidoctor_dir / "node_modules" / "@asciidoctor" / "core").mkdir(parents=True)
    node_dir.mkdir(parents=True)
    node_name = "node.exe" if os.name == "nt" else "node"
    for path in (
        node_dir / node_name,
        node_dir / "LICENSE",
        asciidoctor_dir / "renderer.mjs",
        asciidoctor_dir / "package-lock.json",
    ):
        path.write_text("test", encoding="utf-8")

    class VersionResult:
        """固定版ではないNode.jsの完了結果を表す。"""

        returncode = 0
        stdout = "v0.0.0\n"

    monkeypatch.setattr(
        build_exe.subprocess,
        "run",
        lambda *args, **kwargs: VersionResult(),
    )
    with pytest.raises(ValueError, match="固定Node.js"):
        build_exe.validate_bundled_runtime(tmp_path)
