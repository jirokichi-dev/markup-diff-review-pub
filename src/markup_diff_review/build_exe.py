"""PyInstallerによる実行ファイルビルドを提供する。"""

from __future__ import annotations

import argparse
from importlib.metadata import distribution
from pathlib import Path
import json
import os
import platform
import re
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory

from markup_diff_review import __version__
from markup_diff_review.oss_licenses import load_oss_notices

PACKAGE_NAME = "markup_diff_review"
EXE_NAME = "markup-diff-review"
ENTRYPOINT = Path("src") / PACKAGE_NAME / "cli.py"
VSCODE_ENTRYPOINT = Path("extensions/vscode/bridge.py")
# 通知原文をexe・MSIXから同じローカル画面で参照できるよう同梱する。
DATA_DIRS = ("templates", "static", "runtime/asciidoctor", "licenses", "locales")
NODE_RUNTIME_DIR = Path("src") / PACKAGE_NAME / "runtime" / "node"
WINDOWS_VERSION_FILE_NAME = "markup-diff-review-version.txt"
NODE_VERSION = "24.22.1"
# 開発環境のoptional importと配布対象OSで未使用のGUI部品を収集しない。
EXCLUDED_BUNDLE_MODULES = (
    "black",
    "coverage",
    "mypy",
    "_pytest",
    "pytest",
    "pytest_cov",
    "pytest_playwright",
    "playwright",
    "pyright",
    "ruff",
    "setuptools",
    "pkg_resources",
    "packaging",
    "tkinter",
    "_tkinter",
    # トレイ置換で不要になった実装をoptional import経由でも収集しない。
    "pystray",
    "PIL",
    "six",
    # アプリが使用しないSchematronと付属RNG/XSLを配布しない。
    "lxml.isoschematron",
)


def build_pyinstaller_args(
    project_root: Path,
    *,
    data_separator: str | None = None,
    suppress_console: bool | None = None,
    version_file: Path | None = None,
    node_binary: Path | None = None,
    artifact_name: str | None = None,
    vscode_bridge: bool = False,
) -> tuple[str, ...]:
    """PyInstallerへ渡す引数を組み立てる。

    Args:
        project_root: リポジトリルート。
        data_separator: `--add-data`の区切り文字。Noneの場合はOSに合わせる。
        suppress_console: コンソールなしで起動する場合はTrue。Noneの場合はOSに合わせる。
        version_file: Windows Version Resource定義。Noneの場合は指定しない。
        node_binary: 同梱する対象OS・アーキテクチャ用Node.js実行ファイル。
        artifact_name: OS・アーキテクチャを含む成果物名。Noneの場合は自動判定する。
        vscode_bridge: VS Code向けの標準入出力ブリッジをビルドする場合はTrue。

    Raises:
        FileNotFoundError: エントリーポイントまたは同梱ディレクトリが存在しない場合。

    Returns:
        `pyinstaller`コマンドへ渡す引数。
    """
    root = project_root.resolve()
    entrypoint = root / (VSCODE_ENTRYPOINT if vscode_bridge else ENTRYPOINT)
    if not entrypoint.exists():
        raise FileNotFoundError(entrypoint)

    separator = data_separator or _add_data_separator()
    if suppress_console is None:
        suppress_console = _should_suppress_console()

    args = [
        "--clean",
        "--noconfirm",
        "--onefile",
        "--name",
        artifact_name or distribution_name(vscode_bridge=vscode_bridge),
    ]
    for module in EXCLUDED_BUNDLE_MODULES:
        args.extend(["--exclude-module", module])
    # Markdown parserと拡張のモジュールをOS別exeへ含める。
    for package in ("markdown_it", "mdit_py_plugins"):
        args.extend(["--collect-submodules", package])
    # VS Codeの子プロセスは、Windowsでも標準入出力で通信する。
    if vscode_bridge:
        args.append("--console")
        # 行の編集や履歴を扱う対話CLIを使わないため、GNU Readlineを収集しない。
        args.extend(["--exclude-module", "readline"])
    elif suppress_console:
        args.append("--noconsole")
    if version_file is not None:
        resolved_version_file = version_file.resolve()
        if not resolved_version_file.is_file():
            raise FileNotFoundError(resolved_version_file)
        args.extend(["--version-file", str(resolved_version_file)])
    for data_dir in DATA_DIRS:
        source = root / "src" / PACKAGE_NAME / data_dir
        if not source.is_dir():
            raise FileNotFoundError(source)
        destination = Path(PACKAGE_NAME) / data_dir
        args.extend(["--add-data", f"{source}{separator}{destination.as_posix()}"])
    resolved_node = (node_binary or _default_node_binary(root)).resolve()
    node_destination = Path(PACKAGE_NAME) / "runtime" / "node"
    args.extend(
        ["--add-binary", f"{resolved_node}{separator}{node_destination.as_posix()}"]
    )
    node_license = resolved_node.parent / "LICENSE"
    args.extend(
        [
            "--add-data",
            f"{node_license}{separator}{node_destination.as_posix()}",
        ]
    )
    if vscode_bridge:
        # 実際のビルド環境のCPythonとPyInstallerから許諾本文をそのまま収録する。
        pyinstaller = distribution("pyinstaller")
        bootloader_notice = next(
            (
                Path(str(pyinstaller.locate_file(file)))
                for file in pyinstaller.files or ()
                if file.as_posix().endswith(".dist-info/licenses/COPYING.txt")
            ),
            None,
        )
        python_notice = (
            Path(sys.base_prefix)
            if _is_windows()
            else Path(sysconfig.get_path("stdlib"))
        ) / "LICENSE.txt"
        for source_notice in (python_notice, bootloader_notice):
            if source_notice is None or not source_notice.is_file():
                raise FileNotFoundError(
                    f"比較ランタイムの許諾本文を確認できない: {source_notice}"
                )
            args.extend(
                [
                    "--add-data",
                    f"{source_notice}{separator}{PACKAGE_NAME}/licenses/vscode",
                ]
            )
    args.append(str(entrypoint))
    return tuple(args)


def run_pyinstaller(project_root: Path, *, vscode_bridge: bool = False) -> None:
    """PyInstallerを実行して実行ファイルを作成する。

    Args:
        project_root: リポジトリルート。
        vscode_bridge: VS Code比較実行ファイルをビルドする場合はTrue。
    """
    # 通知の欠落・破損を配布ビルド前にも検出する。
    load_oss_notices(project_root / "src" / PACKAGE_NAME)
    validate_bundled_runtime(project_root)
    if _is_windows():
        # Version ResourceはWindowsビルド中だけ生成し、成果物以外へ残さない。
        with TemporaryDirectory(prefix="markup-diff-review-version-") as temp_dir:
            version_file = write_windows_version_resource(
                Path(temp_dir) / WINDOWS_VERSION_FILE_NAME,
                version=__version__,
                artifact_name=distribution_name(vscode_bridge=vscode_bridge),
            )
            _invoke_pyinstaller(
                project_root, version_file=version_file, vscode_bridge=vscode_bridge
            )
        return
    _invoke_pyinstaller(project_root, vscode_bridge=vscode_bridge)


def distribution_name(
    *,
    system: str | None = None,
    machine: str | None = None,
    vscode_bridge: bool = False,
) -> str:
    """OS・アーキテクチャを明示した配布成果物名を返す。

    Args:
        system: `platform.system()`相当のOS名。
        machine: `platform.machine()`相当のアーキテクチャ名。
        vscode_bridge: VS Code比較実行ファイルの成果物名を生成する場合はTrue。

    Raises:
        ValueError: 対象外OSまたはアーキテクチャの場合。

    Returns:
        拡張子を除くPyInstaller成果物名。
    """
    current_system = system or platform.system()
    current_machine = (machine or platform.machine()).lower()
    prefix = f"{EXE_NAME}-vscode" if vscode_bridge else EXE_NAME
    if current_system == "Windows" and current_machine in {"amd64", "x86_64"}:
        return f"{prefix}-windows-x64"
    if current_system == "Darwin" and current_machine in {"arm64", "aarch64"}:
        return f"{prefix}-macos-arm64"
    if current_system == "Darwin" and current_machine in {"x86_64", "amd64"}:
        return f"{prefix}-macos-x64"
    raise ValueError(
        f"配布対象外のOS・アーキテクチャである: {current_system}/{current_machine}"
    )


def validate_bundled_runtime(project_root: Path) -> None:
    """PyInstallerへ渡すNode.jsとAsciidoctor.js一式を検証する。

    Args:
        project_root: リポジトリルート。

    Raises:
        FileNotFoundError: 必須ファイルまたはディレクトリがない場合。
        ValueError: Node.jsが対象OS向け実行ファイルでない場合。
    """
    root = project_root.resolve()
    node_binary = _default_node_binary(root)
    required_files = (
        node_binary,
        node_binary.parent / "LICENSE",
        root / "src" / PACKAGE_NAME / "runtime" / "asciidoctor" / "renderer.mjs",
        root / "src" / PACKAGE_NAME / "runtime" / "asciidoctor" / "package-lock.json",
    )
    for required_file in required_files:
        if not required_file.is_file():
            raise FileNotFoundError(required_file)
    node_modules = (
        root
        / "src"
        / PACKAGE_NAME
        / "runtime"
        / "asciidoctor"
        / "node_modules"
        / "@asciidoctor"
        / "core"
    )
    if not node_modules.is_dir():
        raise FileNotFoundError(node_modules)
    expected_suffix = ".exe" if _is_windows() else ""
    if node_binary.suffix.lower() != expected_suffix:
        raise ValueError(f"対象OS用のNode.js実行ファイルではない: {node_binary}")
    try:
        version_result = subprocess.run(
            (str(node_binary), "--version"),
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except OSError as exc:
        raise ValueError(f"Node.js実行ファイルを起動できない: {node_binary}") from exc
    if version_result.returncode != 0 or version_result.stdout.strip() != (
        f"v{NODE_VERSION}"
    ):
        raise ValueError(
            f"固定Node.js {NODE_VERSION}ではない: {version_result.stdout.strip()}"
        )
    # 別版のPython通知を含むWindows成果物をビルドしない。
    if _is_windows():
        validate_windows_python_notice(root)


def validate_windows_python_notice(
    project_root: Path, *, version: str | None = None, prefix: Path | None = None
) -> None:
    """Windows配布用Pythonの実物と管理中の通知を照合する。

    Args:
        project_root: 通知manifestを保持するリポジトリルート。
        version: 検査するPython版。省略時は実行中の版。
        prefix: Python本体の場所。省略時はvenvの基底環境。
    """
    directory = project_root / "src" / PACKAGE_NAME / "licenses"
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    entry = manifest["runtime"]["CPython (Windows配布)"]
    if (version or platform.python_version()) != entry["version"]:
        raise ValueError("Windows配布用Pythonの版とOSS通知が一致しない")
    installed = (prefix or Path(sys.base_prefix)) / "LICENSE.txt"
    expected = directory / entry["notices"][0]["path"]
    if installed.read_bytes().replace(b"\r\n", b"\n") != expected.read_bytes():
        raise ValueError("Windows配布用Pythonのライセンス本文が一致しない")


def _default_node_binary(project_root: Path) -> Path:
    """準備スクリプトが配置するNode.js実行ファイルパスを返す。

    Args:
        project_root: 正規化済みリポジトリルート。

    Returns:
        対象OS向けNode.jsパス。
    """
    file_name = "node.exe" if _is_windows() else "node"
    return project_root / NODE_RUNTIME_DIR / file_name


def write_windows_version_resource(
    destination: Path,
    *,
    version: str,
    artifact_name: str = f"{EXE_NAME}-windows-x64",
) -> Path:
    """PyInstaller向けWindows Version Resource定義を書き出す。

    Args:
        destination: Version Resource定義の出力先。
        version: FileVersionとProductVersionへ設定するバージョン。
        artifact_name: 拡張子を除く実行ファイル名。

    Returns:
        書き出したVersion Resource定義のパス。
    """
    version_tuple = _windows_version_tuple(version)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        _windows_version_resource_text(version, version_tuple, artifact_name),
        encoding="utf-8",
    )
    return destination


def _invoke_pyinstaller(
    project_root: Path,
    *,
    version_file: Path | None = None,
    vscode_bridge: bool = False,
) -> None:
    """組み立てた引数でPyInstallerを実行する。

    Args:
        project_root: リポジトリルート。
        version_file: Windows Version Resource定義。Noneの場合は指定しない。
        vscode_bridge: VS Code比較実行ファイルをビルドする場合はTrue。
    """
    subprocess.run(
        (
            "pyinstaller",
            *build_pyinstaller_args(
                project_root,
                version_file=version_file,
                vscode_bridge=vscode_bridge,
            ),
        ),
        cwd=project_root,
        env=pyinstaller_environment(),
        check=True,
    )


def pyinstaller_environment(
    environment: dict[str, str] | None = None,
) -> dict[str, str]:
    """WindowsのDLL探索をPythonとOSへ限定し、元の環境を変更せず返す。

    Args:
        environment: 再リンク等で追加した環境。Noneなら現在のプロセス環境。
    """
    result = dict(os.environ if environment is None else environment)
    if _is_windows():
        # Windowsの環境名は大小文字を区別しない。dict化後も同じ扱いにする。
        result = {key.upper(): value for key, value in result.items()}
        windows = Path(result["SYSTEMROOT"])
        prefix = Path(sys.base_prefix)
        result["PATH"] = os.pathsep.join(
            dict.fromkeys(
                str(path)
                for path in (
                    Path(sys.executable).parent,
                    prefix,
                    prefix / "DLLs",
                    windows / "System32",
                    windows,
                )
            )
        )
    return result


def _windows_version_tuple(version: str) -> tuple[int, int, int, int]:
    """パッケージバージョンをWindows固定ファイル情報の4要素へ変換する。

    Args:
        version: 先頭が1から4個の数値要素で構成されたバージョン。

    Raises:
        ValueError: 数値リリース要素を取得できない、または範囲外の場合。

    Returns:
        不足要素を0で補った4要素のバージョンタプル。
    """
    match = re.match(r"^(\d+(?:\.\d+){0,3})(?=$|[^.\d])", version)
    if match is None:
        raise ValueError(f"Windows Version Resourceへ変換できない: {version}")
    values = tuple(int(value) for value in match.group(1).split("."))
    if any(value > 65535 for value in values):
        raise ValueError(f"Windowsバージョン要素が範囲外である: {version}")
    padded_values = (*values, *((0,) * (4 - len(values))))
    return (
        padded_values[0],
        padded_values[1],
        padded_values[2],
        padded_values[3],
    )


def _windows_version_resource_text(
    version: str,
    version_tuple: tuple[int, int, int, int],
    artifact_name: str,
) -> str:
    """PyInstallerが読み込むWindows Version Resource定義を生成する。

    Args:
        version: 表示用のアプリケーションバージョン。
        version_tuple: 固定ファイル情報へ設定する4要素の数値バージョン。
        artifact_name: 拡張子を除く実行ファイル名。

    Returns:
        UTF-8で保存するVersion Resource定義。
    """
    return f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={version_tuple!r},
    prodvers={version_tuple!r},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [
          StringStruct('FileDescription', 'Markup Diff Review'),
          StringStruct('FileVersion', {version!r}),
          StringStruct('InternalName', {EXE_NAME!r}),
          StringStruct('OriginalFilename', {f"{artifact_name}.exe"!r}),
          StringStruct('ProductName', 'Markup Diff Review'),
          StringStruct('ProductVersion', {version!r})
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""


def main() -> None:
    """現在の作業ディレクトリをリポジトリルートとしてexeビルドを実行する。

    Args:
        なし。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vscode-bridge", action="store_true")
    run_pyinstaller(Path.cwd(), vscode_bridge=parser.parse_args().vscode_bridge)


def _add_data_separator() -> str:
    """PyInstallerの`--add-data`区切り文字を返す。

    Args:
        なし。

    Returns:
        Windowsでは`;`、それ以外では`:`。
    """
    if os.name == "nt":
        return ";"
    return ":"


def _should_suppress_console() -> bool:
    """OSに応じてPyInstallerのコンソール抑止設定が必要か返す。

    Args:
        なし。

    Returns:
        WindowsではTrue、それ以外ではFalse。
    """
    return _is_windows()


def _is_windows() -> bool:
    """現在のOSがWindowsか返す。

    Args:
        なし。

    Returns:
        Windowsの場合はTrue。
    """
    return os.name == "nt"


if __name__ == "__main__":
    main()
