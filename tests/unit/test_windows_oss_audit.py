"""Windows配布用Pythonと実アーカイブ内の通知の不一致を検証する。"""

import hashlib
import json
from pathlib import Path
import shutil
import tomllib

import pytest
from PyInstaller.archive.writers import CArchiveWriter, ZlibArchiveWriter

from markup_diff_review.build_exe import (
    EXCLUDED_BUNDLE_MODULES,
    build_pyinstaller_args,
    validate_windows_python_notice,
)
from audit_windows_bundle import audit_bundle, classify_origin, collect_native_origins

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = PROJECT_ROOT / "src/markup_diff_review"


@pytest.mark.scenario("ADR-SC-048")
def test_adr_sc_048_native_origin_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-048: tmp_pathのTOCと実native hashを照合し、monkeypatchの個人profileを除く。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    source = tmp_path / "ucrtbase.dll"
    source.write_bytes(b"runtime bytes")
    toc = tmp_path / "Analysis-00.toc"
    toc.write_text(repr(([], [("ucrtbase.dll", str(source), "BINARY")])))
    entry = {
        "path": "ucrtbase.dll",
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "native": True,
    }
    result = collect_native_origins(toc, [entry])
    assert result[0]["relative"] == "%LOCALAPPDATA%/ucrtbase.dll"
    assert str(tmp_path) not in json.dumps(result)
    source.write_bytes(b"changed input")
    with pytest.raises(ValueError, match="native hashが異なる"):
        collect_native_origins(toc, [entry])
    origin = classify_origin(
        r"C:\Program Files (x86)\Windows Kits\10\Redist\10.0.26100.0\ucrt\DLLs\x64\ucrtbase.dll"
    )
    assert origin == {
        "category": "Windows SDK redist",
        "relative": "10.0.26100.0/ucrt/DLLs/x64/ucrtbase.dll",
    }


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize("change", ["none", "version", "content", "missing"])
def test_adr_sc_048_windows_python_notice(tmp_path: Path, change: str) -> None:
    """ADR-SC-048: tmp_pathのPython通知へchangeを加え、版・原文不一致を拒否する。"""
    manifest = json.loads((PACKAGE_DIR / "licenses/manifest.json").read_text())
    entry = manifest["runtime"]["CPython (Windows配布)"]
    notice = (PACKAGE_DIR / "licenses" / entry["notices"][0]["path"]).read_bytes()
    installed = tmp_path / "LICENSE.txt"
    installed.write_bytes(notice.replace(b"\n", b"\r\n"))
    version = entry["version"]
    if change == "version":
        version = "3.12.999"
    elif change == "content":
        installed.write_bytes(b"different distribution")
    elif change == "missing":
        installed.unlink()
    if change == "none":
        validate_windows_python_notice(PROJECT_ROOT, version=version, prefix=tmp_path)
    else:
        with pytest.raises((ValueError, FileNotFoundError)):
            validate_windows_python_notice(
                PROJECT_ROOT, version=version, prefix=tmp_path
            )


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize(
    "change",
    [
        "none",
        "missing",
        "timsort_notice",
        "content",
        "manifest",
        "node_notice_missing",
        "node_notice_content",
        "dev_module",
        "dev_binary",
        "tray_module",
        "pillow_binary",
        "schematron_resource",
        "ucrt",
        "api_set",
    ],
)
def test_adr_sc_048_bundle_notices(tmp_path: Path, change: str) -> None:
    """ADR-SC-048: tmp_pathの実CArchiveを検査し、changeによる通知不整合を拒否する。"""
    staged = tmp_path / "staged"
    shutil.copytree(PACKAGE_DIR / "licenses", staged / "licenses")
    target = staged / "licenses/runtime/cpython/LICENSE.txt"
    if change == "timsort_notice":
        # libxml2共通通知に含まれない内包Timsortの通知も実物で必須とする。
        (staged / "licenses/runtime/lxml-native/libxml2/04-timsort.h").unlink()
    elif change == "missing":
        target.unlink()
    elif change == "content":
        target.write_bytes(b"stale notice")
    elif change == "manifest":
        (staged / "licenses/manifest.json").write_text("{}")
    entries = [
        (
            "markup_diff_review\\"
            + path.relative_to(staged).as_posix().replace("/", "\\"),
            str(path),
            True,
            "x",
        )
        for path in staged.rglob("*")
        if path.is_file()
    ]
    if change != "node_notice_missing":
        upstream_notice = tmp_path / "LICENSE"
        canonical_notice = (PACKAGE_DIR / "licenses/runtime/node/LICENSE").read_bytes()
        upstream_notice.write_bytes(
            b"stale Node.js notice"
            if change == "node_notice_content"
            else canonical_notice.replace(b"\n", b"\r\n")
        )
        entries.append(
            ("markup_diff_review/runtime/node/LICENSE", str(upstream_notice), True, "x")
        )
    native = tmp_path / "python312.dll"
    native.write_bytes(b"synthetic native file")
    entries.append(("python312.dll", str(native), True, "b"))
    if change in {"ucrt", "api_set"}:
        name = (
            "ucrtbase.dll" if change == "ucrt" else "api-ms-win-crt-runtime-l1-1-0.dll"
        )
        entries.append((name, str(native), True, "b"))
    if change == "dev_binary":
        entries.append(("mypy/checker.cp312-win_amd64.pyd", str(native), True, "b"))
    if change == "pillow_binary":
        entries.append(("PIL/_imaging.cp312-win_amd64.pyd", str(native), True, "b"))
    if change == "schematron_resource":
        entries.append(
            (
                "lxml/isoschematron/resources/rng/iso-schematron.rng",
                str(native),
                True,
                "b",
            )
        )
    module_name = "mypy.checker" if change == "dev_module" else "fixture_module"
    if change == "tray_module":
        module_name = "pystray._win32"
    pyz = tmp_path / "PYZ.pyz"
    ZlibArchiveWriter(
        str(pyz),
        [(module_name, None, "PYMODULE")],
        {module_name: compile("value = 1", "fixture_module.py", "exec")},
    )
    entries.append(("PYZ.pyz", str(pyz), False, "z"))
    artifact = tmp_path / "fixture.exe"
    CArchiveWriter(str(artifact), entries, "python312.dll")
    if change != "none":
        with pytest.raises(
            ValueError, match="exe.*OSS通知|モジュールがexeへ混入|OS提供DLL"
        ):
            audit_bundle(artifact, PACKAGE_DIR)
        return
    report = audit_bundle(artifact, PACKAGE_DIR)
    manifest = json.loads((PACKAGE_DIR / "licenses/manifest.json").read_text())
    count = sum(
        len(item["notices"])
        for category in ("python", "runtime")
        for item in manifest[category].values()
    )
    assert report["notice_files_verified"] == count
    assert report["python_modules"] == ["fixture_module"]
    record = next(item for item in report["entries"] if item["path"] == "python312.dll")
    assert record["native"] is True
    assert record["sha256"] == hashlib.sha256(native.read_bytes()).hexdigest()
    assert (
        report["artifact_sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
    )
    assert str(tmp_path) not in json.dumps(report)


@pytest.mark.scenario("ADR-SC-048")
def test_adr_sc_048_build_environment() -> None:
    """ADR-SC-048: 修正版setuptoolsを使用し、実行ファイルへの混入を防ぐ。"""
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())
    groups = project["dependency-groups"]
    assert groups["build"] == ["pyinstaller>=6.0.0", "setuptools>=84.1.0"]
    assert {"include-group": "build"} in groups["dev"]
    for name in ("build-exe.sh", "build-exe.ps1"):
        script = (PROJECT_ROOT / "bin" / name).read_text()
        assert "uv run --isolated --locked --no-default-groups --group build" in script
    args = build_pyinstaller_args(PROJECT_ROOT)
    excluded = [
        args[i + 1] for i, value in enumerate(args) if value == "--exclude-module"
    ]
    assert excluded == list(EXCLUDED_BUNDLE_MODULES)
    assert {"mypy", "_pytest", "setuptools", "tkinter"} <= set(excluded)
