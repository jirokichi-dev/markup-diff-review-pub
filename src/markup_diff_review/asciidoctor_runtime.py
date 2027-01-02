"""固定Asciidoctor.jsランタイムをサブプロセスとして安全に実行する。"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from time import perf_counter
from typing import cast, Literal

from markup_diff_review.comparison_job import current_job_context
from markup_diff_review.logging_config import get_logger
from markup_diff_review.subprocess_config import subprocess_creation_flags

PACKAGE_DIR = Path(__file__).parent
RUNTIME_DIR = PACKAGE_DIR / "runtime"
ASCIIDOCTOR_DIR = RUNTIME_DIR / "asciidoctor"
RENDERER_PATH = ASCIIDOCTOR_DIR / "renderer.mjs"
CONVERSION_TIMEOUT_SECONDS = 120
EXPECTED_NODE_VERSION = "24.24.0"
EXPECTED_ASCIIDOCTOR_VERSION = "4.0.6"
LOGGER = get_logger(__name__)


class AsciidoctorRuntimeError(RuntimeError):
    """固定ランタイムを準備または実行できない場合のエラーである。"""


class AsciidoctorRuntimeUnavailableError(AsciidoctorRuntimeError):
    """Node.jsまたはAsciidoctor.jsランタイム自体を利用できないエラーである。"""


ConversionStatus = Literal["success", "degraded"]


@dataclass(frozen=True, slots=True)
class ConversionDiagnostic:
    """Asciidoctor.jsが返した一つの構造化診断を表す。"""

    severity: str
    text: str


@dataclass(frozen=True, slots=True)
class ConversionResult:
    """AsciiDocからHTMLへの変換結果を表す。"""

    output_file: Path
    status: ConversionStatus = "success"
    diagnostics: tuple[ConversionDiagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class RuntimeInfo:
    """同梱Node.jsとAsciidoctor.jsのバージョン情報を表す。"""

    node_version: str
    asciidoctor_version: str


def convert_asciidoc(
    source_file: Path,
    *,
    base_dir: Path,
    output_file: Path,
    timeout_seconds: int = CONVERSION_TIMEOUT_SECONDS,
    node_executable: Path | None = None,
) -> ConversionResult:
    """固定オプションでAsciiDocをstandalone HTML5へ変換する。

    Args:
        source_file: スナップショット内のAsciiDocファイル。
        base_dir: includeと画像参照の基準にするスナップショットルート。
        output_file: スナップショット内のHTML出力先。
        timeout_seconds: 変換プロセスの上限秒数。
        node_executable: テストまたは開発時に明示するNode.js実行ファイル。

    Raises:
        AsciidoctorRuntimeError: パス検証、起動、タイムアウト、変換に失敗した場合。

    Returns:
        HTML出力先、変換状態、および構造化診断。
    """
    base = base_dir.resolve(strict=True)
    source = source_file.resolve(strict=True)
    output = output_file.resolve(strict=False)
    _require_within(base, source, "AsciiDoc入力")
    _require_within(base, output, "HTML出力")
    if source.suffix.lower() != ".adoc":
        raise AsciidoctorRuntimeError("変換対象は.adocファイルでなければならない。")
    renderer = _runtime_path(RENDERER_PATH)
    if not renderer.is_file():
        raise AsciidoctorRuntimeUnavailableError(
            f"Asciidoctor.js変換スクリプトがない: {renderer}"
        )
    node = node_executable or resolve_node_executable()
    output.parent.mkdir(parents=True, exist_ok=True)
    command = (
        str(node),
        str(renderer),
        "--source",
        str(source),
        "--base-dir",
        str(base),
        "--output",
        str(output),
    )
    started_at = perf_counter()
    LOGGER.info("AsciiDoc conversion started side=%s source=%s", base.name, source.name)
    try:
        job_context = current_job_context()
        if job_context is None:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="strict",
                timeout=timeout_seconds,
                creationflags=subprocess_creation_flags(),
            )
        else:
            result = job_context.run_subprocess(
                command,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="strict",
                timeout=timeout_seconds,
                creationflags=subprocess_creation_flags(),
                diagnostic_operation="node",
            )
    except subprocess.TimeoutExpired as exc:
        raise AsciidoctorRuntimeError(
            f"AsciiDoc変換が{timeout_seconds}秒でタイムアウトした。"
        ) from exc
    except UnicodeError as exc:
        raise AsciidoctorRuntimeError(
            "AsciiDoc変換のUTF-8応答を読み取れない。"
        ) from exc
    except OSError as exc:
        raise AsciidoctorRuntimeUnavailableError(
            "固定Node.jsランタイムを起動できない。"
        ) from exc

    try:
        payload = _conversion_payload(result.stdout)
    except AsciidoctorRuntimeError:
        if result.returncode == 0:
            raise
        # renderer起動前の依存不足も標準エラーから診断できるようにする。
        message = _without_snapshot_path(
            _captured_text(result.stderr).strip() or "不明な変換エラー",
            base,
        )
        raise AsciidoctorRuntimeError(f"AsciiDoc変換に失敗した: {message}") from None
    if result.returncode != 0 or payload.get("success") is not True:
        message = _without_snapshot_path(
            str(
                payload.get("error")
                or _captured_text(result.stderr).strip()
                or "不明な変換エラー"
            ),
            base,
        )
        raise AsciidoctorRuntimeError(f"AsciiDoc変換に失敗した: {message}")
    # rendererを信頼し切らず、状態と診断の整合をPython側でも検証する。
    diagnostics = _conversion_diagnostics(payload, base)
    raw_status = payload.get("status")
    if raw_status not in {"success", "degraded"}:
        raise AsciidoctorRuntimeError("AsciiDoc変換結果の状態が不正である。")
    status = cast(ConversionStatus, raw_status)
    expected_status: ConversionStatus = (
        "degraded"
        if any(diagnostic.severity == "ERROR" for diagnostic in diagnostics)
        else "success"
    )
    if any(diagnostic.severity in {"FATAL", "FAILED"} for diagnostic in diagnostics):
        raise AsciidoctorRuntimeError(
            "AsciiDoc変換結果に回復不能な診断が含まれている。"
        )
    if status != expected_status:
        raise AsciidoctorRuntimeError("AsciiDoc変換結果の状態と診断が一致しない。")
    if not output.is_file():
        raise AsciidoctorRuntimeError(
            "AsciiDoc変換後のHTMLファイルが生成されなかった。"
        )
    try:
        html = output.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise AsciidoctorRuntimeError(
            "AsciiDoc変換後のHTMLファイルを読み取れない。"
        ) from exc
    if not html.strip():
        raise AsciidoctorRuntimeError("AsciiDoc変換後のHTMLファイルが空である。")
    stderr = _captured_text(result.stderr).strip()
    if stderr:
        diagnostics = (
            *diagnostics,
            ConversionDiagnostic(
                severity="WARNING",
                text=_without_snapshot_path(stderr, base),
            ),
        )
    LOGGER.info(
        (
            "AsciiDoc conversion completed source=%s status=%s "
            "diagnostics=%d elapsed_ms=%.1f"
        ),
        source.name,
        status,
        len(diagnostics),
        (perf_counter() - started_at) * 1000,
    )
    return ConversionResult(
        output_file=output,
        status=status,
        diagnostics=diagnostics,
    )


def resolve_node_executable() -> Path:
    """実行形態に応じてNode.js実行ファイルを解決する。

    Returns:
        開発時の指定Node.js、または配布物内の固定Node.js。

    Raises:
        AsciidoctorRuntimeError: 必要なNode.jsが見つからない場合。
    """
    bundled = _runtime_path(RUNTIME_DIR / "node" / _node_file_name())
    if bundled.is_file():
        return bundled
    if getattr(sys, "frozen", False):
        # 配布物ではPATHへフォールバックせず、検証済み同梱版だけを使う。
        raise AsciidoctorRuntimeUnavailableError(
            "配布物内の固定Node.jsランタイムが見つからない。"
        )
    configured = os.environ.get("MARKUP_DIFF_REVIEW_NODE")
    if configured:
        configured_path = Path(configured).expanduser().resolve(strict=False)
        if configured_path.is_file():
            return configured_path
        raise AsciidoctorRuntimeUnavailableError(
            "MARKUP_DIFF_REVIEW_NODEで指定したNode.jsが見つからない。"
        )
    system_node = shutil.which("node")
    if system_node:
        return Path(system_node)
    raise AsciidoctorRuntimeUnavailableError("Node.jsランタイムが見つからない。")


def inspect_runtime(
    *,
    node_executable: Path | None = None,
    require_fixed_versions: bool = True,
) -> RuntimeInfo:
    """変換ランタイムを起動し、固定バージョンを自己診断する。

    Args:
        node_executable: テストまたは開発時に明示するNode.js実行ファイル。
        require_fixed_versions: 配布用の固定版一致を要求する場合はTrue。

    Raises:
        AsciidoctorRuntimeError: 起動、応答解析、または固定版検証に失敗した場合。

    Returns:
        Node.jsとAsciidoctor.jsのバージョン情報。
    """
    node = node_executable or resolve_node_executable()
    renderer = _runtime_path(RENDERER_PATH)
    if not renderer.is_file():
        raise AsciidoctorRuntimeUnavailableError(
            f"Asciidoctor.js変換スクリプトがない: {renderer}"
        )
    try:
        command = (str(node), str(renderer), "--version")
        job_context = current_job_context()
        if job_context is None:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="strict",
                timeout=10,
                creationflags=subprocess_creation_flags(),
            )
        else:
            result = job_context.run_subprocess(
                command,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="strict",
                timeout=10,
                creationflags=subprocess_creation_flags(),
                diagnostic_operation="node",
            )
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        raise AsciidoctorRuntimeUnavailableError(
            "固定ランタイムを自己診断できない。"
        ) from exc
    try:
        payload = _conversion_payload(result.stdout)
    except AsciidoctorRuntimeError as exc:
        raise AsciidoctorRuntimeUnavailableError(
            "固定ランタイムの自己診断応答を読み取れない。"
        ) from exc
    if result.returncode != 0 or not payload.get("success"):
        raise AsciidoctorRuntimeUnavailableError("固定ランタイムの自己診断に失敗した。")
    info = RuntimeInfo(
        node_version=str(payload.get("node_version") or ""),
        asciidoctor_version=str(payload.get("asciidoctor_version") or ""),
    )
    if require_fixed_versions and (
        info.node_version != EXPECTED_NODE_VERSION
        or info.asciidoctor_version != EXPECTED_ASCIIDOCTOR_VERSION
    ):
        raise AsciidoctorRuntimeUnavailableError(
            "固定ランタイムのバージョンが一致しない: "
            f"Node.js {info.node_version}, Asciidoctor.js {info.asciidoctor_version}"
        )
    return info


def _runtime_path(source_path: Path) -> Path:
    """開発環境またはPyInstaller展開先のランタイムパスを返す。

    Args:
        source_path: ソースツリー上のランタイムパス。

    Returns:
        現在の実行形態で参照するパス。
    """
    if not getattr(sys, "frozen", False):
        return source_path
    bundle_root = Path(getattr(sys, "_MEIPASS"))
    return bundle_root / "markup_diff_review" / source_path.relative_to(PACKAGE_DIR)


def _conversion_payload(stdout: object) -> dict[str, object]:
    """変換プロセスのJSON応答を辞書へ変換する。

    Args:
        stdout: 変換プロセスからUTF-8文字列として取得した標準出力。

    Returns:
        JSONオブジェクト。
    """
    if not isinstance(stdout, str):
        raise AsciidoctorRuntimeError("AsciiDoc変換結果を読み取れない。")
    if not stdout.strip():
        raise AsciidoctorRuntimeError("AsciiDoc変換結果が空である。")
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise AsciidoctorRuntimeError("AsciiDoc変換結果を解析できない。") from exc
    if not isinstance(payload, dict):
        raise AsciidoctorRuntimeError("AsciiDoc変換結果が不正である。")
    return payload


def _captured_text(value: object) -> str:
    """取得済み子プロセス出力を安全な文字列へ正規化する。

    Args:
        value: subprocessが返したstdoutまたはstderr。

    Returns:
        文字列値。未取得または想定外の型の場合は空文字。
    """
    return value if isinstance(value, str) else ""


def _conversion_diagnostics(
    payload: dict[str, object],
    snapshot_root: Path,
) -> tuple[ConversionDiagnostic, ...]:
    """変換応答から検証済み診断を取得する。

    Args:
        payload: 変換プロセスのJSON応答。
        snapshot_root: 診断から秘匿する一時スナップショットルート。

    Returns:
        severityと本文を保持する診断列。

    Raises:
        AsciidoctorRuntimeError: 診断の応答形式が不正な場合。
    """
    raw_diagnostics = payload.get("diagnostics")
    if not isinstance(raw_diagnostics, list):
        raise AsciidoctorRuntimeError("AsciiDoc変換結果の診断形式が不正である。")
    diagnostics: list[ConversionDiagnostic] = []
    for value in raw_diagnostics:
        if not isinstance(value, dict):
            raise AsciidoctorRuntimeError("AsciiDoc変換結果の診断形式が不正である。")
        severity = value.get("severity")
        text = value.get("text")
        if not isinstance(severity, str) or not isinstance(text, str):
            raise AsciidoctorRuntimeError("AsciiDoc変換結果の診断形式が不正である。")
        normalized_severity = severity.upper().strip()
        if normalized_severity not in {
            "DEBUG",
            "INFO",
            "WARN",
            "WARNING",
            "ERROR",
            "FATAL",
            "FAILED",
        }:
            raise AsciidoctorRuntimeError(
                "AsciiDoc変換結果の診断severityが不正である。"
            )
        diagnostics.append(
            ConversionDiagnostic(
                severity=normalized_severity,
                text=_without_snapshot_path(text, snapshot_root),
            )
        )
    return tuple(diagnostics)


def _require_within(root: Path, path: Path, label: str) -> None:
    """対象パスが指定ルートの内側であることを検証する。

    Args:
        root: 許可するルート。
        path: 検証対象パス。
        label: エラーメッセージへ使う対象名。
    """
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise AsciidoctorRuntimeError(f"{label}が比較用領域の外部にある。") from exc


def _node_file_name() -> str:
    """現在のOS向けNode.js実行ファイル名を返す。

    Returns:
        Windowsではnode.exe、それ以外ではnode。
    """
    return "node.exe" if os.name == "nt" else "node"


def _without_snapshot_path(message: str, snapshot_root: Path) -> str:
    """利用者向け診断から比較用一時ルートの絶対パスを除く。

    Args:
        message: Node.jsまたはAsciidoctor.jsが返した診断。
        snapshot_root: 診断へ含めない一時スナップショットルート。

    Returns:
        一時ルートを`<snapshot>`へ置換した診断。
    """
    return message.replace(str(snapshot_root), "<snapshot>")
