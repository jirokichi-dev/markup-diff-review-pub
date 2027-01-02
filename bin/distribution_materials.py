"""Windows配布の候補台帳を照合し、固定取得物と版別資料を保管する。

通常のcheckと資料生成はオフラインである。fetchだけが台帳内の固定URLへ接続する。
整合性の成功をライセンス判断や配布承認に変換しない。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import parse_wheel_filename

from update_oss_inventory import _runtime_packages

ROOT = Path(__file__).resolve().parents[1]
LEDGER = Path("docs/distribution/windows-x64.json")
LICENSES = Path("src/markup_diff_review/licenses")
BUILD_INPUTS = (
    "src/markup_diff_review/build_exe.py",
    "bin/build-exe.ps1",
    "bin/build-msix.ps1",
    "bin/prepare-asciidoctor-runtime.ps1",
    "src/markup_diff_review/asciidoctor_runtime.py",
    "src/markup_diff_review/runtime/asciidoctor/package.json",
    "src/markup_diff_review/runtime/asciidoctor/package-lock.json",
    ".github/workflows/windows-tests.yml",
    "bin/relink_windows.py",
    "docs/distribution/rebuild-windows.md",
)
STATES = {"pending", "verified"}
WINDOWS_CPYTHON = "CPython (Windows配布)"


def digest(data: bytes) -> str:
    """dataのSHA-256を返す。"""
    return hashlib.sha256(data).hexdigest()


def encoded(value: Any) -> bytes:
    """valueを順序の安定したUTF-8 JSONへ変換する。"""
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode()


def read_json(path: Path) -> dict[str, Any]:
    """pathのJSONオブジェクトを読み取る。"""
    return json.loads(path.read_text(encoding="utf-8"))


def safe_path(root: Path, relative: str) -> Path:
    """relativeをroot内に限定し、絶対パスと上位参照・symlink脱出を拒否する。"""
    if "\\" in relative or ":" in relative:
        raise ValueError(f"不正な資料パス: {relative}")
    path = root / relative
    if (
        not relative
        or Path(relative).is_absolute()
        or ".." in Path(relative).parts
        or not path.resolve().is_relative_to(root.resolve())
    ):
        raise ValueError(f"不正な資料パス: {relative}")
    return path


def windows_python_version(root: Path) -> str:
    """rootの通知manifestからWindows配布用CPythonの固定版を取得する。"""
    return read_json(root / LICENSES / "manifest.json")["runtime"][WINDOWS_CPYTHON][
        "version"
    ]


def current_inputs(root: Path, recipes: list[str]) -> dict[str, Any]:
    """rootの正本とrecipesから配布部品・ビルド・資料の入力を抽出する。"""
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    packages = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))["package"]
    requirements = project["project"]["dependencies"]
    build = project["dependency-groups"]["build"]
    if not all(isinstance(item, str) for item in build):
        raise ValueError("build groupのinclude/extrasを配布台帳で確認する必要がある")
    selected = _runtime_packages(
        {"project": {"dependencies": requirements + build}}, packages
    )
    runtime = read_json(root / LICENSES / "manifest.json")["runtime"]
    python_version = runtime[WINDOWS_CPYTHON]["version"]
    major, minor, _ = map(int, python_version.split("."))
    interpreter = f"cp{major}{minor}"
    platforms = ["win_amd64"]
    # 通常版のABIを明示し、実行環境のOSやfree-threaded ABIに依存させない。
    wheel_tags = set(cpython_tags((major, minor), [interpreter], platforms))
    wheel_tags.update(compatible_tags((major, minor), interpreter, platforms))
    # Windowsで成立する依存辺だけを辿り、macOS専用のmacholib等を切り離す。
    environment = {
        "implementation_name": "cpython",
        "implementation_version": python_version,
        "os_name": "nt",
        "platform_machine": "AMD64",
        "platform_release": "",
        "platform_system": "Windows",
        "platform_version": "",
        "python_full_version": python_version,
        "platform_python_implementation": "CPython",
        "python_version": f"{major}.{minor}",
        "sys_platform": "win32",
        "extra": "",
    }
    pending = []
    for declaration in requirements + build:
        requirement = Requirement(declaration)
        if requirement.extras:
            raise ValueError("配布台帳でextrasの解決を確認する必要がある")
        if requirement.marker is None or requirement.marker.evaluate(environment):
            pending.append(requirement.name.lower().replace("_", "-"))
    windows: dict[str, dict[str, Any]] = {}
    while pending:
        name = pending.pop()
        if name in windows:
            continue
        package = dict(selected[name])
        package["dependencies"] = [
            item
            for item in package.get("dependencies", [])
            if not item.get("marker") or Marker(item["marker"]).evaluate(environment)
        ]
        windows[name] = package
        pending.extend(item["name"] for item in package["dependencies"])
    selected = windows
    resolved = {}
    for name, package in sorted(selected.items()):
        wheels = sorted(
            (
                {"url": item["url"], "hash": item["hash"]}
                for item in package.get("wheels", [])
                if wheel_tags.intersection(
                    parse_wheel_filename(
                        unquote(urlsplit(item["url"]).path.rsplit("/", 1)[-1])
                    )[3]
                )
            ),
            key=lambda item: item["url"],
        )
        resolved[name] = {
            "version": package["version"],
            "dependencies": package.get("dependencies", []),
            "source": package.get("source"),
            "wheels": wheels,
            "sdist": package.get("sdist"),
        }
    # CRLF checkoutでも同じ入力と扱う。バイナリのhashは正規化しない。
    files = {
        path: digest((root / path).read_bytes().replace(b"\r\n", b"\n"))
        for path in BUILD_INPUTS
    }
    notice_files = {
        path.relative_to(root).as_posix(): digest(
            path.read_bytes().replace(b"\r\n", b"\n")
        )
        for path in sorted((root / LICENSES).rglob("*"))
        if path.is_file()
    }
    return {
        "target": f"{interpreter}-win_amd64",
        "requires_python": project["project"]["requires-python"],
        "requirements": requirements,
        "build_requirements": build,
        "python": resolved,
        "runtime": runtime,
        "files": files,
        "notices": notice_files,
        "materials": {
            path: digest(safe_path(root, path).read_bytes().replace(b"\r\n", b"\n"))
            for path in recipes
        },
    }


def validate_ledger(root: Path, ledger: dict[str, Any]) -> None:
    """rootの正本とledgerの固定参照・確認状態を照合し、古い入力を拒否する。"""
    if ledger.get("schema") != 1 or ledger.get("state") not in (
        "candidate",
        "approved",
    ):
        raise ValueError("配布台帳のschema/stateが不正である")
    actual = current_inputs(root, ledger["recipes"])
    if ledger.get("target") != actual["target"]:
        raise ValueError("配布台帳の対象ABIが固定Python版と一致しない")
    if ledger["inputs"] != actual:
        changed = [key for key in actual if ledger["inputs"].get(key) != actual[key]]
        raise ValueError("配布台帳の入力が古い: " + ", ".join(changed))
    ids = set()
    filenames = set()
    for item in ledger["assets"]:
        if item["id"] in ids or item["filename"].casefold() in filenames:
            raise ValueError("取得物IDまたはfilenameが重複している")
        ids.add(item["id"])
        filenames.add(item["filename"].casefold())
        safe_path(root, item["filename"])
        parsed = urlsplit(item["url"])
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or not re.fullmatch("[0-9a-f]{64}", item["sha256"])
        ):
            raise ValueError(f"取得元またはhashが不正: {item['id']}")
        if item.get("package"):
            package = actual["python"][item["package"]]
            candidates = [*package["wheels"], package["sdist"]]
            if not any(
                entry
                and entry["url"] == item["url"]
                and entry["hash"] == "sha256:" + item["sha256"]
                for entry in candidates
            ):
                raise ValueError(f"取得物がlockfileと異なる: {item['id']}")
    for source in ledger["native_sources"]:
        if source["asset"] not in ids or not re.fullmatch(
            "[0-9a-f]{40}", source["commit"]
        ):
            raise ValueError("ネイティブソースの固定参照が不足している")
        if source["commit"] not in next(
            item["url"] for item in ledger["assets"] if item["id"] == source["asset"]
        ):
            raise ValueError("取得URLとソースcommitが異なる")
    for review in ledger["reviews"]:
        if review["state"] not in STATES or (
            review["state"] == "verified" and not review.get("evidence")
        ):
            raise ValueError("確認状態または根拠が不足している")
        if review["state"] == "verified" and review.get("basis_sha256") != review_basis(
            ledger, review
        ):
            raise ValueError(f"確認済み記録の入力が変わっている: {review['id']}")
    for path in ledger["recipes"]:
        if not safe_path(root, path).is_file():
            raise ValueError(f"手順が欠落している: {path}")
    # 固定レポートが成功証跡の入力・環境と対応することを確認する。
    evidence = ledger.get("relink", {})
    if evidence.get("state") == "verified":
        report_path = evidence.get("report")
        if report_path not in ledger["recipes"]:
            raise ValueError("再リンクの固定成功証跡が資料にない")
        report = read_json(safe_path(root, report_path))
        if (
            report.get("input_key") != evidence.get("input_key")
            or report.get("environment") != evidence.get("environment")
            or any(
                report.get(key) is not True
                for key in (
                    "original_rejected_probe",
                    "modified_probe_passed",
                    "modified_exe_http_passed",
                )
            )
        ):
            raise ValueError("再リンクの固定成功証跡が台帳と一致しない")
    component_paths = [
        path.casefold()
        for item in ledger["native_components"]
        for path in item["files"]
    ]
    if len(component_paths) != len(set(component_paths)) or set(component_paths) != {
        path.casefold() for path in ledger["native_baseline"]
    }:
        raise ValueError("native構成と配布元の対応が欠落または重複している")
    if ledger["state"] == "approved" and pending_reviews(ledger):
        raise ValueError("未確認事項がある構成を承認済みにできない")
    for audit in ledger.get("native_audits", []):
        if audit["kind"] != "pydantic-core-rust":
            raise ValueError("未登録のnative監査種別がある")
        from update_rust_notices import check as check_rust_notices

        check_rust_notices(root)


def pending_reviews(ledger: dict[str, Any]) -> list[str]:
    """ledgerの未確認項目IDを返す。整合性の成功で消去しない。"""
    return [item["id"] for item in ledger["reviews"] if item["state"] != "verified"]


def review_basis(ledger: dict[str, Any], review: dict[str, Any]) -> str:
    """ledgerからreviewが明示した確認対象を取り出し、判断と入力を結び付ける。"""
    values = []
    for path in review.get("input_paths", [["inputs"]]):
        if not path:
            raise ValueError("確認対象の入力パスが空である")
        value: Any = ledger
        for key in path:
            value = value[key]
        values.append({"path": path, "value": value})
    if not values:
        raise ValueError("確認対象の入力がない")
    return digest(encoded(values))


def refresh_inputs(root: Path, ledger: dict[str, Any]) -> None:
    """rootの入力をledgerへ反映し、影響を受けた確認記録だけを未確認へ戻す。"""
    inputs = current_inputs(root, ledger["recipes"])
    if inputs != ledger.get("inputs"):
        ledger["inputs"] = inputs
        ledger["state"] = "candidate"
    for review in ledger["reviews"]:
        if review["state"] == "verified" and review.get("basis_sha256") != review_basis(
            ledger, review
        ):
            review["state"] = "pending"
            ledger["state"] = "candidate"


def relink_inputs(ledger: dict[str, Any]) -> dict[str, Any]:
    """ledgerから再リンク判定に使用するライブラリとビルド入力を返す。"""
    packages = ledger["inputs"]["python"]
    pending = [
        Requirement(value).name.lower().replace("_", "-")
        for value in ledger["inputs"]["build_requirements"]
    ]
    # PyInstallerのhook・補助依存と、lxmlのwheel生成で使うsetuptoolsも版/hashへ結び付ける。
    pending.append("setuptools")
    build_packages: dict[str, Any] = {}
    while pending:
        name = pending.pop()
        if name in build_packages or name not in packages:
            continue
        build_packages[name] = packages[name]
        pending.extend(item["name"] for item in packages[name]["dependencies"])
    return {
        "assets": ledger["assets"],
        "python": ledger["inputs"]["runtime"][WINDOWS_CPYTHON]["version"],
        "native_sources": ledger["native_sources"],
        "files": ledger["inputs"]["files"],
        "lxml": ledger["inputs"]["python"]["lxml"],
        "build_python": build_packages,
    }


def relink_key(ledger: dict[str, Any]) -> str:
    """ledgerのライブラリ・再リンク手順・ビルド入力をまとめた再利用キーを返す。"""
    return digest(encoded(relink_inputs(ledger)))


def relink_input_hashes(ledger: dict[str, Any]) -> dict[str, str]:
    """ledgerの再リンク入力から変更診断に使用する個別hashを求める。"""
    inputs = relink_inputs(ledger)
    files = inputs.pop("files")
    build_python = inputs.pop("build_python")
    return {
        **{key: digest(encoded(value)) for key, value in inputs.items()},
        **{f"file:{path}": value for path, value in files.items()},
        **{
            f"build_python:{name}": digest(encoded(value))
            for name, value in build_python.items()
        },
    }


def build_environment() -> dict[str, str]:
    """実際のOS・image・toolchainを返す。利用者の絶対パスや環境変数全体は記録しない。"""
    compiler = shutil.which("cl")
    version = re.search(
        r"(?i)/MSVC/(\d+\.\d+\.\d+)/", (compiler or "").replace("\\", "/")
    )
    return {
        "python": platform.python_version(),
        "machine": platform.machine(),
        "os": platform.platform(),
        # VS DevShellがVCToolsVersionを公開しない版でも、実際のcl.exeを識別する。
        "msvc_version": version.group(1) if version else "",
        "compiler_sha256": digest(Path(compiler).read_bytes()) if compiler else "",
        **{
            key: os.environ.get(key, "")
            for key in (
                "ImageOS",
                "ImageVersion",
                "VCToolsVersion",
                "WindowsSDKVersion",
            )
        },
    }


def needs_relink(
    ledger: dict[str, Any], environment: dict[str, str] | None = None
) -> bool:
    """ledgerの現入力とenvironmentに対応する成功証跡がなければ再リンクを要求する。"""
    return bool(relink_reasons(ledger, environment))


def relink_reasons(
    ledger: dict[str, Any], environment: dict[str, str] | None = None
) -> list[str]:
    """ledgerの成功証跡と現在のenvironmentを比較し、再リンクが必要な理由を返す。"""
    evidence = ledger.get("relink", {})
    if evidence.get("state") != "verified":
        return ["固定成功証跡が未登録"]
    reasons = []
    current_key = relink_key(ledger)
    if evidence.get("input_key") != current_key:
        reasons.append(f"入力キー変更: {evidence.get('input_key')} -> {current_key}")
        previous_hashes = evidence.get("input_hashes", {})
        if previous_hashes:
            current_hashes = relink_input_hashes(ledger)
            for key in sorted(previous_hashes.keys() | current_hashes.keys()):
                if previous_hashes.get(key) != current_hashes.get(key):
                    reasons.append(f"入力変更: {key}")
    if environment is not None:
        previous_environment = evidence.get("environment", {})
        for key in sorted(previous_environment.keys() | environment.keys()):
            if previous_environment.get(key) != environment.get(key):
                reasons.append(
                    f"環境変更: {key}: {previous_environment.get(key)!r} -> {environment.get(key)!r}"
                )
    return reasons


def cached_asset(cache: Path, item: dict[str, Any]) -> Path:
    """cache内のitemをhashとfilenameで特定する。"""
    return safe_path(cache, f"{item['sha256']}/{item['filename']}")


def verify_assets(cache: Path, ledger: dict[str, Any]) -> None:
    """cache内のledgerの全取得物のbyte列を照合する。ネットワークを使用しない。"""
    for item in ledger["assets"]:
        path = cached_asset(cache, item)
        if not path.is_file() or digest(path.read_bytes()) != item["sha256"]:
            raise ValueError(f"取得物が欠落またはhash不一致: {item['id']}")


def fetch_assets(cache: Path, ledger: dict[str, Any]) -> None:
    """ledger内の固定URLをcacheへ取得し、hash検証後にのみ保管する。"""
    for item in ledger["assets"]:
        target = cached_asset(cache, item)
        if target.exists():
            if digest(target.read_bytes()) != item["sha256"]:
                raise ValueError(f"既存取得物のhash不一致: {item['id']}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        request = Request(
            item["url"], headers={"User-Agent": "markup-diff-review-audit"}
        )
        # 不完全な取得物やhash不一致の内容を再利用可能なパスへ置かない。
        with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
            staged = Path(temporary) / "download"
            with urlopen(request, timeout=60) as response, staged.open("wb") as stream:
                if urlsplit(response.geturl()).scheme != "https":
                    raise ValueError("HTTPS以外の取得先へ転送された")
                shutil.copyfileobj(response, stream)
            if digest(staged.read_bytes()) != item["sha256"]:
                raise ValueError(f"取得物のhash不一致: {item['id']}")
            staged.replace(target)
        print(f"取得・hash一致: {item['id']}")


def compare_bundle(ledger: dict[str, Any], audit: dict[str, Any]) -> dict[str, Any]:
    """ledgerの候補構成とauditの実部品を比較し、未知・変更・削除を返す。"""
    expected = {
        key.casefold(): value for key, value in ledger["native_baseline"].items()
    }
    observed = {}
    for entry in audit["entries"]:
        if entry["native"]:
            name = entry["path"].replace("\\", "/").casefold()
            if name in observed:
                raise ValueError("実構成に重複したnative pathがある")
            observed[name] = entry["sha256"]
    return {
        "added": sorted(observed.keys() - expected.keys()),
        "removed": sorted(expected.keys() - observed.keys()),
        "changed": sorted(
            key
            for key in observed.keys() & expected.keys()
            if observed[key] != expected[key]
        ),
        "unchanged": len(
            [key for key in observed if observed[key] == expected.get(key)]
        ),
        "artifact_sha256": audit["artifact_sha256"],
        "pending_reviews": pending_reviews(ledger),
        "distribution_approved": ledger["state"] == "approved"
        and not pending_reviews(ledger),
    }


def store_materials(
    root: Path,
    ledger: dict[str, Any],
    cache: Path,
    store: Path,
    record_id: str,
    attachments: tuple[Path, ...] = (),
    source_commit: str | None = None,
    source_tree_clean: bool | None = None,
    application_source: bytes | None = None,
) -> Path:
    """root/ledger/cacheからstoreへrecord_idの不変資料を作る。

    Args:
        root: 依存と通知の正本があるrepository。
        ledger: 照合済みの候補または承認済み台帳。
        cache: 固定取得物の保管先。
        store: 過去版を含む資料保管先。
        record_id: 上書きを禁止する版別の資料ID。
        attachments: exe/MSIX、構成証跡や再リンク結果等の保存対象。
        source_commit: 対応するアプリのGit commit。テスト等ではNone。
        source_tree_clean: commitに対する配布入力の一致。未確認の場合はNone。
        application_source: 対象commitのgit archive。調査用の資料ではNoneも許容する。
    """
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,100}", record_id):
        raise ValueError("資料IDが不正である")
    validate_ledger(root, ledger)
    verify_assets(cache, ledger)
    content: dict[str, bytes] = {"ledger.json": encoded(ledger)}
    content["distribution.json"] = encoded(
        {
            "application_version": tomllib.loads(
                (root / "pyproject.toml").read_text(encoding="utf-8")
            )["project"]["version"],
            "source_commit": source_commit,
            "source_tree_clean": source_tree_clean,
            "application_source_included": application_source is not None,
            "state": ledger["state"],
            "attachments": {
                path.name: digest(path.read_bytes()) for path in attachments
            },
        }
    )
    if application_source is not None:
        content["application/markup-diff-review-source.tar"] = application_source
    if len({path.name for path in attachments}) != len(attachments):
        raise ValueError("添付資料のファイル名が重複している")
    for path in attachments:
        content["artifacts/" + path.name] = path.read_bytes()
    for item in ledger["assets"]:
        content[f"sources/{item['filename']}"] = cached_asset(cache, item).read_bytes()
    for path in ledger["inputs"]["notices"]:
        content["notices/" + Path(path).relative_to(LICENSES).as_posix()] = (
            (root / path).read_bytes().replace(b"\r\n", b"\n")
        )
    for path in ledger["recipes"]:
        content[path] = safe_path(root, path).read_bytes().replace(b"\r\n", b"\n")
    content["README.txt"] = (
        "Windows配布の対応資料\n状態: " + ledger["state"] + "\n"
        "ledger.jsonに確認状態と取得元を記録する。sources/はsubmoduleを含む個別取得物である。\n"
        "通知はnotices/、再構築手順はdocs/distribution/rebuild-windows.mdを参照する。\n"
        "対象commitのアプリソースがある場合はapplication/へ格納する。受領者向け案内はdocs/distribution/recipient-guide.mdを参照する。\n"
        "未確認項目: " + ", ".join(pending_reviews(ledger)) + "\n"
        # 個人配布を含め、具体的な担当と提供方針は配布元の案内へ記録する。
        "本資料の生成は配布承認を意味しない。保管先・受領者権限・窓口は配布元が定める。\n"
    ).encode()
    manifest = {
        "schema": 1,
        "id": record_id,
        "files": {key: digest(value) for key, value in sorted(content.items())},
    }
    destination = safe_path(store, "records/" + record_id)
    manifest_path = destination / "manifest.json"
    if destination.exists():
        if not manifest_path.is_file() or read_json(manifest_path) != manifest:
            raise ValueError("同じ資料IDを異なる内容で上書きできない")
        verify_record(destination)
        return destination
    store.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=store) as temporary:
        staged = Path(temporary)
        for relative, data in content.items():
            hashed = digest(data)
            obj = safe_path(store, "objects/" + hashed)
            if obj.exists() and digest(obj.read_bytes()) != hashed:
                raise ValueError("保管済みobjectが破損している")
            if not obj.exists():
                obj.parent.mkdir(parents=True, exist_ok=True)
                # 既存objectの変更が過去版へ伝播しないよう、読み取り専用で保管する。
                with obj.open("xb") as stream:
                    stream.write(data)
                obj.chmod(0o444)
            target = safe_path(staged, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(obj, target)
            except OSError:
                shutil.copyfile(obj, target)
        (staged / "manifest.json").write_bytes(encoded(manifest))
        destination.parent.mkdir(parents=True, exist_ok=True)
        staged.rename(destination)
    verify_record(destination)
    return destination


def export_record(record: Path, destination: Path) -> Path:
    """検証済みrecordをdestinationのZIPへ書き出し、過去の異なるZIPを上書きしない。"""
    verify_record(record)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        staged = Path(temporary) / "materials.zip"
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(record.rglob("*")):
                if not path.is_file():
                    continue
                # 環境のmtimeや個人パスをZIPへ入れず、同じ資料を再出力できるようにする。
                info = zipfile.ZipInfo(
                    record.name + "/" + path.relative_to(record).as_posix()
                )
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                archive.writestr(info, path.read_bytes())
        if destination.exists():
            if digest(destination.read_bytes()) != digest(staged.read_bytes()):
                raise ValueError("既存の配布資料ZIPを異なる内容で上書きできない")
        else:
            staged.rename(destination)
    return destination


def verify_record(record: Path) -> None:
    """record内の全ファイルをmanifestと照合し、欠落・改変・未登録を拒否する。"""
    manifest = read_json(record / "manifest.json")
    observed = {
        path.relative_to(record).as_posix()
        for path in record.rglob("*")
        if path.is_file() and path != record / "manifest.json"
    }
    if observed != set(manifest["files"]):
        raise ValueError("資料のファイル一覧が一致しない")
    for relative, expected in manifest["files"].items():
        if digest(safe_path(record, relative).read_bytes()) != expected:
            raise ValueError(f"保管資料のhash不一致: {relative}")


def main() -> None:
    """コマンド引数で照合・明示取得・資料保管・実構成比較を実行する。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, default=ROOT / LEDGER)
    parser.add_argument("--cache", type=Path, default=ROOT / "build/distribution-cache")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true")
    group.add_argument("--refresh-inputs", action="store_true")
    group.add_argument("--fetch", action="store_true")
    group.add_argument("--verify-assets", action="store_true")
    group.add_argument("--materials", metavar="RECORD_ID")
    group.add_argument("--verify-record", type=Path)
    group.add_argument("--export-record", type=Path)
    group.add_argument("--compare-bundle", type=Path)
    group.add_argument("--plan-relink", action="store_true")
    parser.add_argument("--store", type=Path, default=ROOT / "dist/distribution")
    parser.add_argument("--require-approved", action="store_true")
    parser.add_argument("--attach", type=Path, action="append", default=[])
    parser.add_argument("--output", type=Path, help="配布資料ZIPの出力先")
    args = parser.parse_args()
    try:
        if args.verify_record:
            verify_record(args.verify_record)
            print("保管資料のhash一致")
            return
        if args.export_record:
            if args.require_approved:
                verify_record(args.export_record)
                saved_ledger = read_json(args.export_record / "ledger.json")
                saved_distribution = read_json(args.export_record / "distribution.json")
                if (
                    saved_ledger["state"] != "approved"
                    or pending_reviews(saved_ledger)
                    or saved_distribution.get("source_tree_clean") is not True
                    or saved_distribution.get("application_source_included") is not True
                ):
                    raise ValueError("配布未承認または対応ソース・来歴が不足している")
            print(
                export_record(
                    args.export_record,
                    args.output
                    or args.export_record.parent / (args.export_record.name + ".zip"),
                )
            )
            return
        ledger = read_json(args.ledger)
        if args.refresh_inputs:
            refresh_inputs(ROOT, ledger)
            args.ledger.write_bytes(encoded(ledger))
            print("候補入力を更新した。確認状態は別途レビューすること")
            return
        validate_ledger(ROOT, ledger)
        if args.require_approved and (
            ledger["state"] != "approved" or pending_reviews(ledger)
        ):
            raise ValueError("配布未承認: " + ", ".join(pending_reviews(ledger)))
        if args.fetch:
            fetch_assets(args.cache, ledger)
        elif args.verify_assets:
            verify_assets(args.cache, ledger)
        elif args.materials:
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            status = subprocess.run(
                [
                    "git",
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                    "--",
                    "src",
                    "bin",
                    "pyproject.toml",
                    "uv.lock",
                    str(LEDGER),
                    ".github/workflows/windows-tests.yml",
                    *ledger["recipes"],
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            clean = not status
            if args.require_approved and not clean:
                raise ValueError("配布資料の入力がsource commitと一致しない")
            application_source = subprocess.run(
                [
                    "git",
                    "archive",
                    "--format=tar",
                    "--prefix=markup-diff-review/",
                    "HEAD",
                ],
                cwd=ROOT,
                capture_output=True,
                check=True,
            ).stdout
            record = store_materials(
                ROOT,
                ledger,
                args.cache,
                args.store,
                args.materials,
                tuple(args.attach),
                commit,
                clean,
                application_source,
            )
            print(record)
            print(
                "DISTRIBUTION_RECORD="
                + json.dumps(
                    {
                        "id": args.materials,
                        "manifest_sha256": digest(
                            (record / "manifest.json").read_bytes()
                        ),
                        "distribution": read_json(record / "distribution.json"),
                    },
                    ensure_ascii=False,
                )
            )
        elif args.compare_bundle:
            comparison = compare_bundle(ledger, read_json(args.compare_bundle))
            print(json.dumps(comparison, ensure_ascii=False, indent=2))
            if any(comparison[key] for key in ("added", "removed", "changed")):
                raise ValueError("配布物のnative構成差分を確認する必要がある")
        elif args.plan_relink:
            reasons = relink_reasons(ledger, build_environment())
            # CIはstdoutをjob出力へ取り込むため、診断はstderrへ表示する。
            for reason in reasons:
                print(f"再リンク要因: {reason}", file=sys.stderr)
            if not reasons:
                print("同一入力・環境の固定成功証跡を再利用する", file=sys.stderr)
            print("needs_relink=" + str(bool(reasons)).lower())
        print("配布台帳の整合性: OK / 未確認: " + ", ".join(pending_reviews(ledger)))
    except (ValueError, OSError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
