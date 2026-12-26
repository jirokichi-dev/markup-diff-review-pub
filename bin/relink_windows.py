"""固定資料からWindowsのlibiconvを改変し、lxml再リンクとアプリ起動を検証する。"""

from __future__ import annotations

import argparse
import difflib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import sysconfig
import tarfile
import time
from urllib.request import urlopen
import zipfile

from distribution_materials import (
    LEDGER,
    ROOT,
    build_environment,
    cached_asset,
    digest,
    encoded,
    read_json,
    relink_key,
    safe_path,
    validate_ledger,
    verify_assets,
    windows_python_version,
)


def extract_archive(archive: Path, destination: Path) -> Path:
    """archiveをdestinationへ安全に展開し、単一のトップディレクトリを返す。"""
    destination.mkdir(parents=True)
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zipped:
            for entry in zipped.infolist():
                safe_path(destination, entry.filename.rstrip("/"))
                if entry.external_attr >> 16 & 0o170000 == 0o120000:
                    raise ValueError("ZIPのsymlinkは展開しない")
            zipped.extractall(destination)
    else:
        with tarfile.open(archive) as tar:
            tar.extractall(destination, filter="data")
    children = list(destination.iterdir())
    if len(children) != 1 or not children[0].is_dir():
        raise ValueError("ソースarchiveのトップが単一ディレクトリでない")
    return children[0]


def replace_once(path: Path, before: str, after: str, patch: Path) -> None:
    """pathのbefore一箇所をafterへ置換し、再実行用の差分をpatchへ保存する。"""
    original = path.read_text(encoding="utf-8")
    if original.count(before) != 1:
        raise ValueError(f"想定したソースと異なる: {path.name}")
    changed = original.replace(before, after)
    patch.write_text(
        "".join(
            difflib.unified_diff(
                original.splitlines(True),
                changed.splitlines(True),
                fromfile="a/" + path.name,
                tofile="b/" + path.name,
            )
        ),
        encoding="utf-8",
    )
    path.write_text(changed, encoding="utf-8", newline="\n")


def run(command: list[str], cwd: Path, env: dict[str, str]) -> None:
    """commandをcwd/envで実行し、非0終了を検証失敗とする。"""
    subprocess.run(command, cwd=cwd, env=env, check=True)


def relink(cache: Path, work: Path, sdk: str) -> dict:
    """cacheの固定資料をworkへ展開し、sdkを指定して改変・リンク・実起動を検証する。"""
    python_version = windows_python_version(ROOT)
    if (
        sys.platform != "win32"
        or platform.machine().lower() != "amd64"
        or sys.implementation.name != "cpython"
        or platform.python_version() != python_version
        or sysconfig.get_config_var("Py_GIL_DISABLED")
    ):
        raise ValueError(f"Windows x64の通常版CPython {python_version}で実行すること")
    if not shutil.which("msbuild") or not shutil.which("cl"):
        raise ValueError("Visual Studio 2022 x64 Native Tools環境が必要である")
    sdk = sdk.rstrip("\\/")
    if os.environ.get("WindowsSDKVersion", "").rstrip("\\/") != sdk:
        raise ValueError("--sdkはNative Toolsで有効なWindowsSDKVersionと揃えること")
    if work.exists():
        raise ValueError("再リンク作業先は存在しないパスを指定すること")
    ledger = read_json(ROOT / LEDGER)
    validate_ledger(ROOT, ledger)
    verify_assets(cache, ledger)
    work.mkdir(parents=True)
    assets = {item["id"]: item for item in ledger["assets"]}

    def unpack(name: str) -> Path:
        """nameの固定取得物を専用ディレクトリへ展開する。"""
        return extract_archive(cached_asset(cache, assets[name]), work / name)

    iconv = unpack("libiconv-source")
    prebuilt = unpack("prebuilt-source")
    lxml = unpack("lxml-sdist")
    libraries = [
        unpack(name + "-static") for name in ("iconv", "libxml2", "libxslt", "zlib")
    ]
    env = dict(os.environ)
    # MSBuild projectとsetuptoolsが別々のMSVCを選ぶと/LTCGの互換性が失われる。
    # Native Tools環境の同じcompiler版を両方へ明示し、registryからの再選択を止める。
    tools_version = build_environment()["msvc_version"] or env.get("VCToolsVersion")
    if not tools_version:
        raise ValueError("VCToolsVersionを持つNative Tools環境が必要である")
    env["DISTUTILS_USE_SDK"] = "1"
    env["MSSdk"] = "1"
    env["VCToolsVersion"] = tools_version
    # VS 2026の14.5xはv145を要求し、上流projectのv143をそのまま使えない。
    major, minor, _ = map(int, tools_version.split("."))
    if major != 14 or not 30 <= minor < 60:
        raise ValueError("対応するMSVC PlatformToolsetを確認する必要がある")
    toolset = "v145" if minor >= 50 else "v143"
    # 上流パッチをWindows checkout相当のCRLF contextで元projectへ適用する。
    patch = prebuilt / "libiconv.patch"
    patch.write_bytes(
        patch.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    )
    run(["git", "apply", "--check", str(patch)], iconv, env)
    run(["git", "apply", str(patch)], iconv, env)
    replace_once(
        iconv / "source/lib/iconv.c",
        "iconv_t iconv_open (const char* tocode, const char* fromcode)\n{\n",
        "iconv_t iconv_open (const char* tocode, const char* fromcode)\n{\n"
        "  /* Markup Diff Review relink probe: added UTF-8 alias, 2026-10-31. */\n"
        '  if (strcmp(tocode, "ADR-RELINK") == 0) tocode = "UTF-8";\n'
        '  if (strcmp(fromcode, "ADR-RELINK") == 0) fromcode = "UTF-8";\n',
        work / "iconv-probe.patch",
    )
    run(
        [
            "msbuild",
            "MSVC17/libiconv_static/libiconv_static.vcxproj",
            "/p:Configuration=Release",
            "/p:Platform=x64",
            f"/p:WindowsTargetPlatformVersion={sdk}",
            f"/p:VCToolsVersion={tools_version}",
            f"/p:PlatformToolset={toolset}",
        ],
        iconv,
        env,
    )
    iconv_libs = list((iconv / "MSVC17").rglob("libiconv_a.lib"))
    if len(iconv_libs) != 1:
        raise ValueError("改変iconvの静的ライブラリを一意に特定できない")
    shutil.copyfile(iconv_libs[0], libraries[0] / "lib/iconv_a.lib")
    replace_once(
        lxml / "setupinfo.py",
        "            get_prebuilt_libxml2xslt(\n                OPTION_DOWNLOAD_DIR, static_include_dirs, static_library_dirs)",
        "            # Markup Diff Review: pinned local inputs; no latest-release download.\n"
        "            static_include_dirs.extend(os.environ['ADR_PINNED_INCLUDE'].split(os.pathsep))\n"
        "            static_library_dirs.extend(os.environ['ADR_PINNED_LIBRARY'].split(os.pathsep))",
        work / "lxml-pinned-inputs.patch",
    )
    env.update(
        {
            "STATICBUILD": "",
            "STATIC_DEPS": "true",
            "WITHOUT_CYTHON": "true",
            "ADR_PINNED_INCLUDE": os.pathsep.join(
                str(path / "include") for path in libraries
            ),
            "ADR_PINNED_LIBRARY": os.pathsep.join(
                str(path / "lib") for path in libraries
            ),
        }
    )
    run([sys.executable, "setup.py", "bdist_wheel"], lxml, env)
    wheels = list((lxml / "dist").glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError("再構築wheelを特定できない")
    installed = work / "installed"
    with zipfile.ZipFile(wheels[0]) as archive:
        archive.extractall(installed)
    env["PYTHONPATH"] = os.pathsep.join((str(installed), str(ROOT / "src")))
    probe = "from lxml import etree; assert etree.fromstring(b'<?xml version=\"1.0\" encoding=\"ADR-RELINK\"?><a>changed</a>').text == 'changed'"
    # 原版が失敗する同じprobeを再構築版で成功させ、変更の実行を確認する。
    original_env = dict(os.environ)
    original_env["PYTHONPATH"] = str(work / "original-wheel")
    with zipfile.ZipFile(cached_asset(cache, assets["lxml-wheel"])) as archive:
        archive.extractall(work / "original-wheel")
    original_versions = json.loads(
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import json; from lxml import etree; print(json.dumps({"
                "'libxml2': etree.LIBXML_COMPILED_VERSION, "
                "'libxslt': etree.LIBXSLT_COMPILED_VERSION, "
                "'libiconv': etree.ICONV_COMPILED_VERSION}))",
            ],
            cwd=work,
            env=original_env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    # wheelのヘッダー由来の版を、元ビルドログと固定ソースの照合結果へ結び付ける。
    for name, observed in original_versions.items():
        source = next(item for item in ledger["native_sources"] if item["name"] == name)
        version = re.match(r"\d+(?:\.\d+)+", source["version"])
        if version is None or list(map(int, version.group().split("."))) != observed:
            raise ValueError(f"原版wheelと固定ソースの版が異なる: {name}")
    original = subprocess.run(
        [sys.executable, "-c", probe], cwd=work, env=original_env, capture_output=True
    )
    if original.returncode == 0:
        raise ValueError("原版でも改変probeが成功した")
    run([sys.executable, "-c", probe], work, env)

    # 既存の同梱引数を再利用し、検証専用dist/workへ再構築する。
    from markup_diff_review.build_exe import (
        build_pyinstaller_args,
        pyinstaller_environment,
    )

    exe_dir = work / "exe"
    args = list(
        build_pyinstaller_args(ROOT, artifact_name="markup-diff-review-relinked")
    )
    args = [
        "--distpath",
        str(exe_dir),
        "--workpath",
        str(work / "pyinstaller"),
        "--specpath",
        str(work),
        *args,
    ]
    run(
        [sys.executable, "-m", "PyInstaller", *args], ROOT, pyinstaller_environment(env)
    )
    exe = exe_dir / "markup-diff-review-relinked.exe"
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(exe))
    pyd = next((installed / "lxml").glob("etree*.pyd"))
    entry = next(
        name for name in archive.toc if name.replace("\\", "/").endswith("/" + pyd.name)
    )
    if archive.extract(entry) != pyd.read_bytes():
        raise ValueError("再構築exe内のlxmlが改変wheelと一致しない")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [
            str(exe),
            "--no-open-browser",
            "--port",
            str(port),
            "--log-file",
            str(work / "app.log"),
        ],
        cwd=work,
        env=env,
    )
    try:
        deadline = time.monotonic() + 90
        while True:
            try:
                with urlopen(
                    f"http://127.0.0.1:{port}/licenses", timeout=2
                ) as response:
                    if response.status == 200:
                        break
            except OSError:
                if time.monotonic() >= deadline or process.poll() is not None:
                    raise RuntimeError("再構築exeの起動確認に失敗した") from None
                time.sleep(0.5)
    finally:
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )
        process.wait(timeout=15)
    return {
        "schema": 1,
        "inputs_sha256": digest(encoded(ledger["inputs"])),
        "input_key": relink_key(ledger),
        "environment": build_environment(),
        "assets": {key: item["sha256"] for key, item in assets.items()},
        "sdk": sdk,
        "compiler": subprocess.run(["cl"], capture_output=True)
        .stderr.decode(errors="replace")
        .splitlines()[0],
        "iconv_patch_sha256": digest((work / "iconv-probe.patch").read_bytes()),
        "lxml_patch_sha256": digest((work / "lxml-pinned-inputs.patch").read_bytes()),
        "wheel_sha256": digest(wheels[0].read_bytes()),
        "etree_sha256": digest(pyd.read_bytes()),
        "exe_sha256": digest(exe.read_bytes()),
        "original_rejected_probe": True,
        "original_compiled_versions": original_versions,
        "modified_probe_passed": True,
        "modified_exe_http_passed": True,
    }


def main() -> None:
    """引数の固定cache・作業先・SDKで検証し、成功時だけreportを保存する。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=ROOT / "build/distribution-cache")
    parser.add_argument("--work", type=Path, default=ROOT / "build/relink-windows")
    parser.add_argument("--sdk", required=True)
    args = parser.parse_args()
    report = relink(args.cache.resolve(), args.work.resolve(), args.sdk)
    (args.work / "report.json").write_bytes(encoded(report))
    print("OSS_RELINK=" + json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
