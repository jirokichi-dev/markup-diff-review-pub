"""Windows exeの実アーカイブと通知を検査し、配布物調査の証跡を保存する。"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from PyInstaller.archive.readers import CArchiveReader

from markup_diff_review.oss_licenses import load_oss_notices
from markup_diff_review.build_exe import EXCLUDED_BUNDLE_MODULES


def classify_origin(source: str) -> dict[str, str]:
    """sourceを既知の配布元区分へ分類し、個人パスを除いた参照だけを返す。"""
    normalized = source.replace("\\", "/")
    lowered = normalized.lower()
    for marker, category in (
        ("/windows kits/10/redist/", "Windows SDK redist"),
        ("/vc/redist/", "Visual C++ redist"),
        ("/windows/system32/", "Windows System32"),
        ("/windows/syswow64/", "Windows SysWOW64"),
        ("/site-packages/", "Python package"),
        ("/python/", "Python installation"),
        ("/git/mingw64/", "Git installation"),
        ("/windows/winsxs/", "Windows WinSxS"),
    ):
        if marker in lowered:
            offset = lowered.index(marker) + len(marker)
            return {"category": category, "relative": normalized[offset:]}
    # 診断の参照を残す場合も、個人profile・一時directoryの絶対部分は公開しない。
    for variable in ("LOCALAPPDATA", "USERPROFILE", "TEMP"):
        prefix = os.environ.get(variable, "").replace("\\", "/").rstrip("/")
        if prefix and lowered.startswith(prefix.lower() + "/"):
            return {
                "category": "unclassified",
                "relative": "%" + variable + "%/" + normalized[len(prefix) + 1 :],
            }
    for marker in ("/program files/", "/program files (x86)/"):
        if marker in lowered:
            return {
                "category": "unclassified",
                "relative": normalized[lowered.index(marker) + 1 :],
            }
    relative = re.sub(
        r"(?i)(?:^[A-Z]:)?/(?:Users|home)/[^/]+", "%USERPROFILE%", normalized
    )
    relative = re.sub(r"^[A-Za-z]:", "", relative).lstrip("/")
    return {"category": "unclassified", "relative": relative}


def collect_native_origins(
    analysis: Path, entries: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """analysisのPyInstaller TOCとentriesの実byte列を照合し、配布元区分を返す。"""
    data = ast.literal_eval(analysis.read_text(encoding="utf-8"))
    sources: dict[str, Path] = {}

    def visit(value: Any) -> None:
        """TOCのvalueからBINARYの相対名とビルド入力を取り出す。"""
        if isinstance(value, (list, tuple)):
            if (
                len(value) == 3
                and isinstance(value[0], str)
                and isinstance(value[1], str)
                and value[2] in ("BINARY", "EXTENSION")
            ):
                sources[value[0].replace("\\", "/").casefold()] = Path(value[1])
            else:
                for child in value:
                    visit(child)

    visit(data)
    results = []
    for entry in entries:
        if not entry["native"]:
            continue
        source = sources.get(entry["path"].casefold())
        if source is None:
            results.append({"path": entry["path"], "category": "not in Analysis TOC"})
            continue
        if not source.is_file():
            results.append(
                {
                    "path": entry["path"],
                    **classify_origin(str(source)),
                    "input_available": False,
                }
            )
            continue
        if hashlib.sha256(source.read_bytes()).hexdigest() != entry["sha256"]:
            raise ValueError(f"実exeとビルド入力のnative hashが異なる: {entry['path']}")
        results.append(
            {
                "path": entry["path"],
                "sha256": entry["sha256"],
                **classify_origin(str(source)),
            }
        )
    return results


def audit_bundle(artifact: Path, package_dir: Path) -> dict[str, Any]:
    """artifact内の通知をpackage_dirと照合し、相対パスだけの構成情報を返す。

    Args:
        artifact: PyInstaller one-file成果物。
        package_dir: 正本のlicensesディレクトリを含むアプリパッケージ。
    """
    load_oss_notices(package_dir)
    archive = CArchiveReader(str(artifact))
    names = {name.replace("\\", "/"): name for name in archive.toc}
    if len(names) != len(archive.toc):
        raise ValueError("正規化後に重複するアーカイブパスがある")
    manifest_path = package_dir / "licenses/manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    notice_paths = ["manifest.json"] + [
        notice["path"]
        for category in ("python", "runtime")
        for item in manifest[category].values()
        for notice in item["notices"]
    ]
    for relative in notice_paths:
        bundled = names.get(f"markup_diff_review/licenses/{relative}")
        if bundled is None:
            raise ValueError(f"exeにOSS通知がない: {relative}")
        expected = (package_dir / "licenses" / relative).read_bytes()
        if archive.extract(bundled) != expected:
            raise ValueError(f"exeのOSS通知が一致しない: {relative}")
    # 配布ZIPからそのまま同梱するNode.js通知は、WindowsのCRLFだけを正規化して照合する。
    node_notice = "runtime/node/LICENSE"
    bundled_node_notice = names.get(f"markup_diff_review/{node_notice}")
    if bundled_node_notice is None:
        raise ValueError("exeにNode.js配布物のOSS通知がない")
    expected_node_notice = (package_dir / "licenses" / node_notice).read_bytes()
    if (
        archive.extract(bundled_node_notice).replace(b"\r\n", b"\n")
        != expected_node_notice
    ):
        raise ValueError("exeのNode.js配布物のOSS通知が一致しない")
    entries = []
    modules = []
    for normalized, original in sorted(names.items()):
        filename = normalized.rsplit("/", 1)[-1].lower()
        # Windows 10以降にOSが供給するDLLを外部ツールから再配布しない。
        if filename == "ucrtbase.dll" or filename.startswith("api-ms-win-"):
            raise ValueError(f"OS提供DLLが配布物へ混入している: {normalized}")
        _, _, size, _, kind = archive.toc[original]
        record = {"path": normalized, "type": kind, "size": size}
        if kind == "b":
            record["sha256"] = hashlib.sha256(archive.extract(original)).hexdigest()
        record["native"] = normalized.lower().endswith((".dll", ".pyd", ".exe"))
        if kind == "z":
            modules.extend(archive.open_embedded_archive(original).toc)
        entries.append(record)
    # optional import走査で開発用パッケージが混入しても配布検証で拒否する。
    collected = [*modules, *(path.replace("/", ".") for path in names)]
    for module in EXCLUDED_BUNDLE_MODULES:
        if any(name == module or name.startswith(module + ".") for name in collected):
            raise ValueError(f"配布対象外のモジュールがexeへ混入した: {module}")
    with artifact.open("rb") as stream:
        artifact_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "artifact": artifact.name,
        "artifact_sha256": artifact_hash,
        "notice_files_verified": len(notice_paths) - 1,
        "entries": entries,
        "python_modules": sorted(modules),
        "scope": "アーカイブ内の実ファイルと通知の一致。静的リンク部品の網羅性・配布条件は別途確認する。",
    }


def main() -> None:
    """CLIのartifactとoutputに従い、構成証跡をJSONと標準出力へ保存する。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", type=Path)
    parser.add_argument(
        "--output", type=Path, default=Path("dist/oss-bundle-audit.json")
    )
    parser.add_argument("--analysis", type=Path)
    args = parser.parse_args()
    package_dir = Path(__file__).resolve().parents[1] / "src/markup_diff_review"
    report = audit_bundle(args.artifact, package_dir)
    if sys.platform == "win32":
        import _decimal
        import pyexpat
        import sqlite3
        import ssl
        import zlib

        # 配布元のpyd/DLLと同じhashを確認した場合に参照する、ビルド元CPythonの実測値。
        report["build_python_runtime_versions"] = {
            "python": ".".join(map(str, sys.version_info[:3])),
            "openssl": ssl.OPENSSL_VERSION,
            "sqlite": sqlite3.sqlite_version,
            "zlib": zlib.ZLIB_RUNTIME_VERSION,
            "expat": pyexpat.EXPAT_VERSION,
            "mpdecimal": _decimal.__libmpdec_version__,
        }
        if zlib_ng := getattr(zlib, "ZLIBNG_VERSION", None):
            report["build_python_runtime_versions"]["zlib-ng"] = zlib_ng
        if sys.version_info >= (3, 14):
            from compression import zstd

            report["build_python_runtime_versions"]["zstd"] = zstd.zstd_version
    # DLL名から由来を推測せず、同じhashのビルド入力の所在を記録する。
    analysis = args.analysis or Path("build") / args.artifact.stem / "Analysis-00.toc"
    if analysis.is_file():
        report["native_origins"] = collect_native_origins(analysis, report["entries"])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    # artifactアップロードなしでも、既存のWindows実行ログから証跡を回収できる。
    # 単一行が長いとGitHub CLIの行走査が後続stepまで欠落させるため、同じJSONを分割表示する。
    print("OSS_BUNDLE_AUDIT_BEGIN")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("OSS_BUNDLE_AUDIT_END")


if __name__ == "__main__":
    main()
