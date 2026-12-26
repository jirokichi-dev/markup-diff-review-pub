"""固定pydantic-core wheelのRust依存を照合し、Windows向け通知を更新する。

--checkはオフラインである。--updateは固定取得物とCargo registryを取得し、
一時workspaceだけでdev依存を外してWindows targetの依存グラフを解決する。
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import tomllib
from typing import Any, Iterator
import zipfile

from bs4 import BeautifulSoup

from distribution_materials import (
    ROOT,
    LICENSES,
    cached_asset,
    digest,
    encoded,
    fetch_assets,
    read_json,
    safe_path,
    verify_assets,
    windows_python_version,
)
from relink_windows import extract_archive

POLICY = Path("docs/distribution/pydantic-core-rust-policy.json")
REPORT = Path("docs/audits/pydantic-core-windows-20261031.json")
CARGO_LOCK = Path("docs/distribution/pydantic-core-Cargo.lock")
GROUP = "pydantic-core-rust-windows"
PREFIX = "runtime/rust-pydantic-core/"


def parent_assets(root: Path) -> list[dict[str, Any]]:
    """rootから配布用CPythonのABIに合うpydantic-core取得物を返す。"""
    major, minor, _ = windows_python_version(root).split(".")
    abi = f"cp{major}{minor}"
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    candidates = [item for item in lock["package"] if item["name"] == "pydantic-core"]
    if len(candidates) != 1:
        raise ValueError("pydantic-coreの解決版が一意でない")
    package = candidates[0]
    wheels = [
        item
        for item in package["wheels"]
        if item["url"].endswith(f"-{abi}-{abi}-win_amd64.whl")
    ]
    if len(wheels) != 1:
        raise ValueError("対象のpydantic-core wheelを確認する必要がある")
    return [
        {
            "id": kind,
            "filename": item["url"].rsplit("/", 1)[-1],
            "url": item["url"],
            "sha256": item["hash"].removeprefix("sha256:"),
            "version": package["version"],
        }
        for kind, item in (
            ("pydantic-core-sdist", package["sdist"]),
            ("pydantic-core-wheel", wheels[0]),
        )
    ]


def dependency_roles(metadata: dict[str, Any]) -> dict[str, set[str]]:
    """metadataの通常依存・build依存・proc macroを分け、dev依存を対象外とする。"""
    packages = {item["id"]: item for item in metadata["packages"]}
    nodes = {item["id"]: item for item in metadata["resolve"]["nodes"]}
    roles: dict[str, set[str]] = {}
    pending = [(metadata["resolve"]["root"], "runtime")]
    while pending:
        key, role = pending.pop()
        selected = roles.setdefault(key, set())
        if role in selected:
            continue
        selected.add(role)
        for dep in nodes[key]["deps"]:
            macro = any(
                "proc-macro" in target["kind"]
                for target in packages[dep["pkg"]]["targets"]
            )
            for kind in dep["dep_kinds"]:
                if kind["kind"] != "dev":
                    pending.append(
                        (
                            dep["pkg"],
                            (
                                "build"
                                if role == "build" or macro or kind["kind"] == "build"
                                else "runtime"
                            ),
                        )
                    )
    return roles


@contextmanager
def archive_files(
    path: Path, wanted: set[str] | None = None
) -> Iterator[dict[str, bytes]]:
    """pathのtarからwantedの通常ファイルをトップディレクトリを除いた名前で読む。"""
    with tarfile.open(path) as archive:
        files = {}
        for member in archive.getmembers():
            if not member.isfile() or "/" not in member.name:
                continue
            relative = member.name.split("/", 1)[1]
            if not relative or ".." in Path(relative).parts or relative.startswith("/"):
                raise ValueError("取得物の内部パスが不正である")
            if wanted is not None and relative not in wanted:
                continue
            stream = archive.extractfile(member)
            if stream is not None:
                files[relative] = stream.read()
        yield files


def crate_record(
    package: dict[str, Any], roles: set[str], cache: Path, lock: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """packageの実crateをcacheで照合し、lockのchecksumと一致する通知だけを返す。"""
    name, version = package["name"], package["version"]
    paths = list((cache / "registry/cache").glob(f"*/{name}-{version}.crate"))
    if len(paths) != 1:
        raise ValueError(f"crateの実物が一意でない: {name}")
    expected = next(
        item["checksum"]
        for item in lock["package"]
        if item["name"] == name and item["version"] == version
    )
    if digest(paths[0].read_bytes()) != expected:
        raise ValueError(f"crateのchecksumが異なる: {name}")
    with archive_files(paths[0]) as files:
        declared = tomllib.loads(files["Cargo.toml"].decode())["package"]
        if declared["license"] != package["license"] or declared.get(
            "repository"
        ) != package.get("repository"):
            raise ValueError(f"Cargo metadataと配布原文が異なる: {name}")
        notices = {
            path: data
            for path, data in files.items()
            if "/" not in path
            and re.match(r"(?i)^(licen[cs]e|copying|notice|authors|copyright)", path)
        }
        if license_file := declared.get("license-file"):
            notices[license_file] = files[license_file]
        if not notices:
            raise ValueError(f"crate通知を確認する必要がある: {name}")
        return (
            {
                "name": name,
                "version": version,
                "roles": sorted(roles),
                "license": declared["license"],
                "repository": declared.get("repository"),
                "crate_sha256": expected,
                "registry": package["source"],
                "notices": [
                    {"path": path, "sha256": digest(data)}
                    for path, data in sorted(notices.items())
                ],
            },
            notices,
        )


def check(root: Path) -> None:
    """rootの正本・Rust policy・取得証跡・配布通知の対応をオフラインで照合する。"""
    policy = read_json(root / POLICY)
    report = read_json(root / REPORT)
    if report["parent_assets"] != parent_assets(root) or report[
        "policy_sha256"
    ] != digest(encoded(policy)):
        raise ValueError("Rust通知の親wheelまたはpolicyが変わっている")
    # Git checkoutの改行変換だけを許容する。取得archiveとcrate自体は完全なbyte列で照合する。
    if (
        digest((root / CARGO_LOCK).read_bytes().replace(b"\r\n", b"\n"))
        != report["cargo_lock_sha256"]
    ):
        raise ValueError("監査用Cargo.lockの原文が変わっている")
    manifest = read_json(root / LICENSES / "manifest.json")["runtime"]
    observed = {
        name: item
        for name, item in manifest.items()
        if item.get("notice_group") == GROUP
    }
    if observed != report["runtime_notices"]:
        raise ValueError("Rustの通知対象・版が監査記録と異なる")
    for entry in observed.values():
        for notice in entry["notices"]:
            if (
                digest(
                    safe_path(root / LICENSES, notice["path"])
                    .read_bytes()
                    .replace(b"\r\n", b"\n")
                )
                != notice["sha256"]
            ):
                raise ValueError("Rust通知の原文が欠落または変更されている")


def update(
    root: Path,
    cache: Path,
    cargo: str,
    rustc: str | None,
    supplied_metadata: Path | None = None,
    supplied_cargo_cache: Path | None = None,
) -> None:
    """root/cacheで固定取得物を検証し、cargo/rustcまたは明示metadataから通知を生成する。

    Args:
        root: 正本、policyと生成先があるrepository。
        cache: SHA-256で管理する公式取得物とCargo cache。
        cargo: 使用するCargoコマンド。
        rustc: 明示するRust compiler。NoneならCargoの既定を使用する。
        supplied_metadata: 初回監査等で既に生成したmetadata。通常更新ではNone。
        supplied_cargo_cache: 明示metadataに対応する取得済みregistry cache。
    """
    policy = read_json(root / POLICY)
    assets = parent_assets(root)
    if assets[0]["version"] != policy["parent_version"]:
        raise ValueError(
            "更新したpydantic-coreのtarget/featuresとRust版を先に確認すること"
        )
    all_assets = [*assets, policy["rust_release_asset"]]
    fetch_assets(cache, {"assets": all_assets})
    verify_assets(cache, {"assets": all_assets})
    manifest_path = root / LICENSES / "manifest.json"
    manifest = read_json(manifest_path)
    entries: dict[str, Any] = {}
    payloads: dict[str, bytes] = {}

    def add_notice(
        display: str,
        version: str,
        license_name: str,
        repository: str,
        folder: str,
        source: dict[str, Any],
        notices: dict[str, bytes],
        extraction: str = "全文",
    ) -> None:
        """display/versionのnoticesをfolderへ保存するためのentryとbyte列を作る。"""
        record = {
            "notice_group": GROUP,
            "version": version,
            "license": license_name,
            "official_url": repository,
            "platforms": ["win32"],
            "source": source,
            "notices": [],
        }
        for i, (relative, raw) in enumerate(sorted(notices.items())):
            raw.decode("utf-8")
            content = raw.replace(b"\r\n", b"\n")
            target = PREFIX + folder + f"/{i:02}-" + Path(relative).name
            payloads[target] = content
            record["notices"].append(
                {
                    "path": target,
                    "sha256": digest(content),
                    "upstream_path": relative,
                    "upstream_sha256": digest(raw),
                    "extraction": extraction,
                }
            )
        entries[display] = record

    with tempfile.TemporaryDirectory(prefix="adr-rust-audit-", dir=cache) as temporary:
        workspace = extract_archive(
            cached_asset(cache, assets[0]), Path(temporary) / "source"
        )
        original = (workspace / "Cargo.toml").read_bytes()
        lock_bytes = (workspace / "Cargo.lock").read_bytes()
        lock = tomllib.loads(lock_bytes.decode())
        cargo_cache = supplied_cargo_cache or cache / "cargo-home"
        if supplied_metadata is not None:
            metadata = read_json(supplied_metadata)
            tools = {
                "method": "supplied audited Cargo metadata",
                "metadata_sha256": digest(supplied_metadata.read_bytes()),
            }
        else:
            cleaned = re.sub(
                rb"\n\[dev-dependencies\]\n.*?(?=\n\[)", b"\n", original, flags=re.S
            )
            (workspace / "Cargo.toml").write_bytes(cleaned)
            env = dict(os.environ, CARGO_HOME=str(cargo_cache))
            if rustc:
                env["RUSTC"] = rustc
            command = [
                cargo,
                "metadata",
                "--locked",
                "--format-version",
                "1",
                "--filter-platform",
                policy["target"],
                "--features",
                ",".join(policy["features"]),
            ]
            result = subprocess.run(
                command,
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            metadata = json.loads(result.stdout)
            tools = {
                "method": "Cargo with dev-dependencies removed in temporary workspace only",
                "cargo": subprocess.run(
                    [cargo, "--version"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip(),
            }
            if (workspace / "Cargo.lock").read_bytes() != lock_bytes:
                raise ValueError("Cargo.lockが解決中に変わった")
        packages = {item["id"]: item for item in metadata["packages"]}
        roles = dependency_roles(metadata)
        records = []
        for key in sorted(roles, key=lambda key: packages[key]["name"]):
            item = packages[key]
            if item["source"] is None:
                if (
                    item["name"] != "pydantic-core"
                    or item["version"] != policy["parent_version"]
                ):
                    raise ValueError("対象外のworkspace packageがある")
                continue
            record, notices = crate_record(item, roles[key], cargo_cache, lock)
            records.append(record)
            if "runtime" in roles[key]:
                add_notice(
                    "Rust crate " + item["name"] + " (pydantic-core Windows)",
                    item["version"],
                    item["license"],
                    item["repository"],
                    item["name"],
                    {
                        "registry": item["source"],
                        "archive": item["name"] + "-" + item["version"] + ".crate",
                        "sha256": record["crate_sha256"],
                    },
                    notices,
                )
        with zipfile.ZipFile(cached_asset(cache, assets[1])) as archive:
            native = archive.read(
                next(name for name in archive.namelist() if name.endswith(".pyd"))
            )
        commits = sorted(
            {
                value.decode()
                for value in re.findall(rb"rustc[/\\]([0-9a-f]{40})[/\\]", native)
            }
        )
        if commits != [policy["rust_commit"]]:
            raise ValueError("wheelに含まれるRust compiler commitがpolicyと異なる")
        std = policy["rust_release_asset"]
        with archive_files(
            cached_asset(cache, std),
            set(policy["rust_notices"]) | {policy["rust_library_notice"]},
        ) as files:
            notices = {name: files[name] for name in policy["rust_notices"]}
            library_path = policy["rust_library_notice"]
            html = files[library_path]
            soup = BeautifulSoup(html.decode("utf-8"), "html.parser")
            for element in soup.select("style, script"):
                element.decompose()
            notices[library_path + ".txt"] = soup.get_text("\n").encode()
            # 原HTMLのhashも残し、生成本文と公式配布物の原文を区別する。
            library_html_sha256 = digest(html)
        add_notice(
            "Rust standard library (pydantic-core Windows)",
            policy["rust_version"],
            "MIT OR Apache-2.0 および標準ライブラリ付属通知",
            "https://github.com/rust-lang/rust",
            "rust-std",
            std,
            notices,
            "LICENSE/COPYRIGHTは全文。COPYRIGHT-libraryはHTMLからstyle/scriptを除いたtextを改行区切りで抽出",
        )
        for notice in entries["Rust standard library (pydantic-core Windows)"][
            "notices"
        ]:
            if notice["upstream_path"].endswith(".html.txt"):
                notice["upstream_path"] = library_path
                notice["upstream_sha256"] = library_html_sha256
        # 管理下の旧通知だけを検証して除去する。未登録ファイルや利用者の変更は削除しない。
        for name, entry in list(manifest["runtime"].items()):
            if entry.get("notice_group") != GROUP:
                continue
            for notice in entry["notices"]:
                if not notice["path"].startswith(PREFIX):
                    raise ValueError("旧Rust通知の管理パスが不正である")
                path = safe_path(root / LICENSES, notice["path"])
                if (
                    digest(path.read_bytes().replace(b"\r\n", b"\n"))
                    != notice["sha256"]
                ):
                    raise ValueError("旧Rust通知に手動の変更がある")
                if notice["path"] not in payloads:
                    path.unlink()
            del manifest["runtime"][name]
        for relative, data in payloads.items():
            path = safe_path(root / LICENSES, relative)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        manifest["runtime"].update(entries)
        manifest_path.write_bytes(encoded(manifest))
        (root / CARGO_LOCK).write_bytes(lock_bytes)
        report = {
            "schema": 1,
            "policy_sha256": digest(encoded(policy)),
            "parent_assets": assets,
            "cargo_lock_sha256": digest(lock_bytes),
            "target": policy["target"],
            "features": policy["features"],
            "tools": tools,
            "rustc_commits_embedded_in_wheel": commits,
            "rust_library_html_sha256": library_html_sha256,
            "packages": records,
            "runtime_notices": entries,
            "scope": "Target dependency graph and preserved notices. Build/proc-macro dependencies are recorded separately. Does not claim all dependency code survives linking or approve distribution.",
        }
        (root / REPORT).write_bytes(encoded(report))
    check(root)
    print(
        f"Rust通知を更新した: crates={len(entries) - 1}, notice files={len(payloads)}"
    )


def main() -> None:
    """オフラインcheckまたは明示した取得・Cargo解決と通知生成を実行する。"""
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true")
    group.add_argument("--update", action="store_true")
    parser.add_argument("--cache", type=Path, default=ROOT / "build/distribution-cache")
    parser.add_argument("--cargo", default="cargo")
    parser.add_argument("--rustc")
    parser.add_argument("--metadata", type=Path)
    parser.add_argument("--cargo-cache", type=Path)
    args = parser.parse_args()
    if args.check:
        check(ROOT)
        print("Rust内包依存と通知の対応: OK")
    else:
        update(
            ROOT, args.cache, args.cargo, args.rustc, args.metadata, args.cargo_cache
        )


if __name__ == "__main__":
    main()
