"""OSS一覧の生成と依存変更時の更新漏れ検出を検証する。"""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from copy import deepcopy
from pathlib import Path, PureWindowsPath

import pytest
from bs4 import BeautifulSoup

from markup_diff_review.asciidoctor_runtime import (
    EXPECTED_NODE_VERSION,
    convert_asciidoc,
    resolve_node_executable,
)

from update_oss_inventory import (
    DOCUMENT_PATH,
    PROJECT_ROOT,
    SOURCE_PATHS,
    LICENSES_PATH,
    METADATA_PATH,
    NPM_PROJECTS,
    PREVIEW_UV,
    PREVIEW_WORKFLOW,
    _constant,
    _runtime_packages,
    _workflow_paths,
    generate_inventory,
    main,
)


@pytest.fixture
def inventory_root(tmp_path: Path) -> Path:
    """tmp_pathへ定義だけを複製し、導入パッケージなしの検証環境を作る。"""
    sources = (
        *SOURCE_PATHS,
        *(
            path.relative_to(PROJECT_ROOT)
            for path in (PROJECT_ROOT / LICENSES_PATH).rglob("*")
            if path.is_file()
        ),
        *(path.relative_to(PROJECT_ROOT) for path in _workflow_paths(PROJECT_ROOT)),
    )
    for relative_path in sources:
        destination = tmp_path / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT_ROOT / relative_path, destination)
    (tmp_path / DOCUMENT_PATH).parent.mkdir(parents=True, exist_ok=True)
    assert main([], root=tmp_path) == 0
    return tmp_path


def _record_fixture_metadata(root: Path) -> None:
    """rootの合成した依存変更へ、テスト用の確認済みmetadataと通知記録を用意する。"""
    project = tomllib.loads((root / "pyproject.toml").read_text())
    packages = tomllib.loads((root / "uv.lock").read_text())["package"]
    metadata = json.loads((root / METADATA_PATH).read_text())
    for package in packages:
        name, version = package["name"], package["version"]
        if name == project["project"]["name"]:
            continue
        entry = metadata["python"].setdefault(name, {})
        if version not in entry:
            entry[version] = {
                "official_url": f"https://example.invalid/{name}",
                "source": f"https://pypi.org/pypi/{name}/{version}/json",
            }
        metadata["selection_reasons"].setdefault(name, "未記録（テスト用の合成依存）")
    for directory in (
        root / "src/markup_diff_review/runtime/asciidoctor",
        root / "sample/asciidoc-edge-cases",
    ):
        for path, package in json.loads((directory / "package-lock.json").read_text())[
            "packages"
        ].items():
            if path:
                name = package.get("name", path.rsplit("node_modules/", 1)[-1])
                metadata["npm"].setdefault(name, {}).setdefault(
                    package["version"], {"official_url": "https://example.invalid/npm"}
                )
                metadata["npm_selection_reasons"].setdefault(
                    name, "未記録（テスト用の合成依存）"
                )
    metadata["actions"]["actions/checkout"]["v99.0.0"] = {
        "official_url": "https://github.com/actions/checkout"
    }
    (root / METADATA_PATH).write_text(json.dumps(metadata))
    manifest_path = root / LICENSES_PATH / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    expected = _runtime_packages(project, packages)
    original = manifest["python"]
    manifest["python"] = {}
    for name, package in expected.items():
        entry = deepcopy(original.get(name, original["fastapi"]))
        entry["version"] = package["version"]
        entry["official_url"] = metadata["python"][name][package["version"]][
            "official_url"
        ]
        artifact = package["wheels"][0]
        entry["artifact_url"] = artifact["url"]
        entry["artifact_sha256"] = artifact["hash"].split(":", 1)[1]
        manifest["python"][name] = entry
    manifest["dependency_inputs"] = {
        "requirements": project["project"]["dependencies"],
        "resolved": {
            name: {
                "version": item["version"],
                "dependencies": item.get("dependencies", []),
            }
            for name, item in sorted(expected.items())
        },
    }
    manifest["runtime"]["Node.js"]["version"] = _constant(
        root, "src/markup_diff_review/asciidoctor_runtime.py", "EXPECTED_NODE_VERSION"
    )
    manifest_path.write_text(json.dumps(manifest))


def test_inventory_document_is_current() -> None:
    """追跡中の一覧全文が現在の正本定義と一致することを検証する。"""
    assert main(["--check"]) == 0


def _set_fixture_platform_condition(root: Path, condition: str) -> None:
    """rootの合成依存にconditionを付け、製品のOS限定依存の有無から分離する。

    Args:
        root: 一覧検証用の複製リポジトリ。
        condition: テストするPEP 508の環境条件。
    """
    # トレイ依存の削除後も、OS条件の保全・変更検出を合成入力で検証する。
    path = root / "pyproject.toml"
    source = path.read_text()
    requirement = tomllib.loads(source)["project"]["dependencies"][0]
    updated = requirement.split(";", 1)[0].strip() + "; " + condition
    assert json.dumps(requirement) in source
    path.write_text(source.replace(json.dumps(requirement), json.dumps(updated), 1))


@pytest.mark.parametrize(
    "change",
    [
        "metadata_missing",
        "metadata_url",
        "notice_version",
        "notice_missing",
        "notice_content",
        "notice_url",
        "notice_path",
        "ambiguous_lock",
        "windows_python",
        "preview_uv",
    ],
)
def test_inventory_refuses_unreviewed_metadata_and_notices(
    inventory_root: Path, change: str
) -> None:
    """inventory_rootのchangeを加え、未確認・欠落・不正な通知を再生成でも拒否する。"""
    metadata_path = inventory_root / METADATA_PATH
    manifest_path = inventory_root / LICENSES_PATH / "manifest.json"
    metadata = json.loads(metadata_path.read_text())
    manifest = json.loads(manifest_path.read_text())
    entry = manifest["python"]["fastapi"]
    if change == "windows_python":
        path = inventory_root / ".github/workflows/windows-tests.yml"
        version = manifest["runtime"]["CPython (Windows配布)"]["version"]
        path.write_text(path.read_text().replace(f'"{version}"', '"3.14.999"'))
    elif change == "preview_uv":
        path = inventory_root / PREVIEW_WORKFLOW
        version = metadata["tools"][PREVIEW_UV]["verified_version"]
        command = f"python -m pip install uv=={version}"
        workflow = path.read_text(encoding="utf-8")
        assert command in workflow
        path.write_text(workflow.replace(command, "python -m pip install uv==99.0.0"))
    elif change == "metadata_missing":
        del metadata["python"]["fastapi"][entry["version"]]
    elif change == "metadata_url":
        metadata["python"]["fastapi"][entry["version"]][
            "official_url"
        ] = "javascript:alert(1)"
    elif change == "notice_version":
        entry["version"] = "99.0.0"
    elif change == "notice_missing":
        (inventory_root / LICENSES_PATH / entry["notices"][0]["path"]).unlink()
    elif change == "notice_content":
        (inventory_root / LICENSES_PATH / entry["notices"][0]["path"]).write_text(
            "changed"
        )
    elif change == "notice_url":
        entry["official_url"] = "https://example.invalid/stale"
    elif change == "notice_path":
        entry["notices"][0]["path"] = "../outside.txt"
    else:
        lock_path = inventory_root / "uv.lock"
        lock_path.write_text(
            lock_path.read_text()
            + '\n[[package]]\nname = "fastapi"\nversion = "99.0.0"\n'
        )
    metadata_path.write_text(json.dumps(metadata))
    manifest_path.write_text(json.dumps(manifest))
    before = (inventory_root / DOCUMENT_PATH).read_bytes()
    assert main(["--check"], root=inventory_root) == 1
    assert main([], root=inventory_root) == 1
    assert (inventory_root / DOCUMENT_PATH).read_bytes() == before


@pytest.mark.parametrize(
    "change",
    [
        "python_add",
        "python_remove",
        "python_version",
        "python_condition",
        "npm_add",
        "npm_remove",
        "npm_version",
        "npm_override",
        "node_version",
        "ci_version",
        "preview_checkout",
    ],
)
def test_dependency_changes_require_document_regeneration(
    inventory_root: Path,
    change: str,
) -> None:
    """inventory_rootのchangeを模し、更新漏れの検出と再生成後の回復を検証する。"""
    root = inventory_root
    if change.startswith("python_"):
        lock = root / "uv.lock"
        project = root / "pyproject.toml"
        if change == "python_add":
            project.write_text(
                project.read_text().replace(
                    "dependencies = [", 'dependencies = [\n  "new-oss>=1.0",', 1
                )
            )
            lock.write_text(
                lock.read_text()
                + '\n[[package]]\nname = "new-oss"\nversion = "1.0.0"\n'
                + 'wheels = [{url = "https://example.invalid/new.whl", hash = "sha256:fixture"}]\n'
            )
        elif change == "python_remove":
            # 間接依存へ移したPydanticではなく、現在の直接依存を削除する。
            project.write_text(project.read_text().replace('  "jinja2>=3.1.0",\n', ""))
        elif change == "python_version":
            lock.write_text(
                lock.read_text().replace('version = "4.15.0"', 'version = "4.15.1"')
            )
        else:
            _set_fixture_platform_condition(root, "sys_platform != 'linux'")
    elif change.startswith("npm_"):
        directory = root / "sample/asciidoc-edge-cases"
        manifest_path, lock_path = (
            directory / "package.json",
            directory / "package-lock.json",
        )
        manifest, lock = json.loads(manifest_path.read_text()), json.loads(
            lock_path.read_text()
        )
        if change == "npm_add":
            manifest["devDependencies"]["new-oss"] = "1.0.0"
            lock["packages"][""]["devDependencies"]["new-oss"] = "1.0.0"
            lock["packages"]["node_modules/new-oss"] = {"version": "1.0.0"}
        elif change == "npm_remove":
            del lock["packages"]["node_modules/argparse"]
        elif change == "npm_version":
            lock["packages"]["node_modules/argparse"]["version"] = "99.0.0"
        else:
            # overrideを持たない現行の依存定義でも追加による変更を検証する。
            manifest.setdefault("overrides", {})["another-oss"] = "2.0.0"
        manifest_path.write_text(json.dumps(manifest))
        lock_path.write_text(json.dumps(lock))
    elif change == "node_version":
        for relative in (
            "bin/prepare-asciidoctor-runtime.sh",
            "bin/prepare-asciidoctor-runtime.ps1",
            "src/markup_diff_review/asciidoctor_runtime.py",
        ):
            path = root / relative
            path.write_text(path.read_text().replace(EXPECTED_NODE_VERSION, "24.99.0"))
    else:
        # 配布workflowと公開プレビューテンプレートの参照変更を検証する。
        workflow = root / (
            PREVIEW_WORKFLOW
            if change == "preview_checkout"
            else ".github/workflows/macos-builds.yml"
        )
        updated, count = re.subn(
            r"(?<=uses: actions/checkout@)[^ \n]+",
            "v99.0.0",
            workflow.read_text(encoding="utf-8"),
        )
        assert count == (2 if change == "preview_checkout" else 1)
        workflow.write_text(updated, encoding="utf-8")

    before = (root / DOCUMENT_PATH).read_bytes()
    assert main(["--check"], root=root) == 1
    assert (root / DOCUMENT_PATH).read_bytes() == before
    # 新しい版の公式情報・通知を確認してから再生成する手順を模擬する。
    _record_fixture_metadata(root)
    assert main([], root=root) == 0
    assert main(["--check"], root=root) == 0


def test_inventory_preserves_nested_versions_and_platform_conditions(
    inventory_root: Path,
) -> None:
    """inventory_rootに同名別版を追加し、npmのパスとPythonのOS条件の保持を検証する。"""
    path = inventory_root / "sample/asciidoc-edge-cases/package-lock.json"
    lock = json.loads(path.read_text())
    lock["packages"]["node_modules/example/node_modules/argparse"] = {
        "version": "99.1.2"
    }
    path.write_text(json.dumps(lock))

    _set_fixture_platform_condition(inventory_root, "sys_platform == 'win32'")
    _record_fixture_metadata(inventory_root)

    document = generate_inventory(inventory_root)
    assert "|argparse\n|2.0.1\n" in document
    assert "|argparse\n|99.1.2\n" in document
    assert "node_modules/example/node_modules/argparse" in document
    assert "sys_platform == 'win32'" in document


@pytest.mark.parametrize(
    "relative_path, old, new",
    [
        ("bin/prepare-asciidoctor-runtime.ps1", EXPECTED_NODE_VERSION, "24.99.0"),
        ("src/markup_diff_review/runtime/asciidoctor/package.json", "4.0.6", "4.0.7"),
        (
            "src/markup_diff_review/runtime/asciidoctor/package-lock.json",
            '"version": "4.0.6"',
            '"version": "4.0.7"',
        ),
        (
            "src/markup_diff_review/asciidoctor_runtime.py",
            'EXPECTED_ASCIIDOCTOR_VERSION = "4.0.6"',
            'EXPECTED_ASCIIDOCTOR_VERSION = "4.0.7"',
        ),
    ],
)
def test_inventory_rejects_inconsistent_sources(
    inventory_root: Path,
    relative_path: str,
    old: str,
    new: str,
) -> None:
    """inventory_rootのrelative_path内のoldをnewへ変え、定義の不一致を拒否する。"""
    path = inventory_root / relative_path
    path.write_text(path.read_text().replace(old, new))
    assert main([], root=inventory_root) == 1
    assert main(["--check"], root=inventory_root) == 1


@pytest.mark.parametrize("missing", [False, True])
def test_inventory_check_is_read_only(inventory_root: Path, missing: bool) -> None:
    """inventory_rootの文書をmissingに応じ欠落・手編集し、checkが無変更で失敗することを確認する。"""
    document = inventory_root / DOCUMENT_PATH
    if missing:
        document.unlink()
    else:
        document.write_text("手編集された一覧\n")
    assert main(["--check"], root=inventory_root) == 1
    assert (
        not document.exists()
        if missing
        else document.read_text() == "手編集された一覧\n"
    )


def test_inventory_generation_is_deterministic(
    inventory_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """導入環境・OS・改行によらない生成と照合を検証する。

    Args:
        inventory_root: 定義と通知を複製した検証用ディレクトリ。
        monkeypatch: npmの生成元をWindowsのパス表現へ置き換えるfixture。
    """
    assert generate_inventory(inventory_root) == generate_inventory(PROJECT_ROOT)
    assert str(inventory_root) not in generate_inventory(inventory_root)
    first = (inventory_root / DOCUMENT_PATH).read_bytes()
    assert main([], root=inventory_root) == 0
    assert (inventory_root / DOCUMENT_PATH).read_bytes() == first
    # Windowsのパス表現とCRLFチェックアウトでも同じ一覧を照合できる。
    paths = (
        *SOURCE_PATHS,
        DOCUMENT_PATH,
        *(path.relative_to(inventory_root) for path in _workflow_paths(inventory_root)),
    )
    for relative in paths:
        path = inventory_root / relative
        path.write_bytes(
            path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        )
    monkeypatch.setattr(
        "update_oss_inventory.NPM_PROJECTS",
        tuple(
            (title, PureWindowsPath(directory.as_posix()))
            for title, directory in NPM_PROJECTS
        ),
    )
    assert generate_inventory(inventory_root) == first.decode("utf-8")
    assert main(["--check"], root=inventory_root) == 0


def test_inventory_checks_run_in_lint() -> None:
    """両OSのlintが文書を変更せず同期検証することを確認する。"""
    # 専用CIに依存せず、通常のlintによる検出を維持する。
    for relative in ("bin/lint.sh", "bin/lint.ps1"):
        assert (
            "uv run python bin/update_oss_inventory.py --check"
            in (PROJECT_ROOT / relative).read_text()
        )


def test_inventory_tables_render_with_expected_columns(tmp_path: Path) -> None:
    """tmp_pathで一覧をHTMLへ変換し、表のセルが別行へ崩れないことを検証する。"""
    source = tmp_path / "oss-inventory.adoc"
    output = tmp_path / "oss-inventory.html"
    source.write_text(generate_inventory(PROJECT_ROOT), encoding="utf-8")
    result = convert_asciidoc(
        source,
        base_dir=tmp_path,
        output_file=output,
        node_executable=resolve_node_executable(),
    )
    assert result.status == "success"
    soup = BeautifulSoup(output.read_text(encoding="utf-8"), "html.parser")
    tables = soup.select("table")
    assert [len(table.select("thead > tr > th")) for table in tables] == [
        4,
        7,
        3,
        2,
        7,
        7,
        3,
    ]
    for table in tables:
        width = len(table.select("thead > tr > th"))
        assert all(
            len(row.select(":scope > td")) == width
            for row in table.select("tbody > tr")
        )
    direct_table = tables[1]
    assert any(
        row.select("td")[0].get_text(strip=True) == "fastapi"
        for row in direct_table.select("tbody > tr")
    )
