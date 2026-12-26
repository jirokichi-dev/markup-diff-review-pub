"""依存定義から利用OSS一覧を生成し、追跡中の文書の更新漏れを検出する。"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DOCUMENT_PATH = Path("docs/oss-inventory.adoc")
METADATA_PATH = Path("docs/oss-metadata.json")
LICENSES_PATH = Path("src/markup_diff_review/licenses")
NPM_PROJECTS = (
    ("AsciiDoc変換ランタイム", Path("src/markup_diff_review/runtime/asciidoctor")),
    ("文書・サンプル生成", Path("sample/asciidoc-edge-cases")),
)
NODE_PREPARATION_SCRIPTS = (
    Path("bin/prepare-asciidoctor-runtime.sh"),
    Path("bin/prepare-asciidoctor-runtime.ps1"),
)
PREVIEW_WORKFLOW = Path(".github/workflows/pr-document-previews.yml")
PREVIEW_UV = "uv (公開PRプレビュー)"
SOURCE_PATHS = (
    Path("pyproject.toml"),
    Path("uv.lock"),
    *(
        directory / filename
        for _, directory in NPM_PROJECTS
        for filename in ("package.json", "package-lock.json")
    ),
    *NODE_PREPARATION_SCRIPTS,
    Path("src/markup_diff_review/asciidoctor_runtime.py"),
    Path("src/markup_diff_review/git_capability.py"),
    Path("antora/antora-playbook.yml"),
    PREVIEW_WORKFLOW,
    METADATA_PATH,
    LICENSES_PATH / "manifest.json",
)
# 用途説明は現在の直接依存を対象とし、間接依存は親の指定から掲載する。
PURPOSES = {
    "anyio": "Starletteの非同期処理",
    "beautifulsoup4": "HTML解析・本文抽出",
    "fastapi": "ローカルWeb API",
    "jinja2": "HTMLテンプレート",
    "lxml": "HTML・XML処理",
    "markdown-it-py": "Markdown変換",
    "mdit-py-plugins": "脚注・数式・タスクリストなど",
    "soupsieve": "CSSセレクター評価",
    "starlette": "ASGI・静的ファイル配信",
    "typer": "CLI",
    "uvicorn": "Webサーバー",
    "babel": "翻訳文言の抽出・カタログ生成",
    "black": "コード整形",
    "pyinstaller": "配布用実行ファイルの生成",
    "pyright": "型検査",
    "pytest": "テスト実行",
    "pytest-cov": "カバレッジ収集",
    "pytest-playwright": "ブラウザテスト",
    "ruff": "静的解析",
    "setuptools": "PyInstallerのビルド補助・lxmlのwheel再構築",
}


def _name(requirement: str) -> str:
    """依存指定requirementの先頭名をPythonの正規化規則で返す。"""
    match = re.match(r"[A-Za-z0-9_.-]+", requirement)
    if match is None:
        raise ValueError(f"パッケージ名を読み取れない: {requirement}")
    return re.sub(r"[-_.]+", "-", match.group()).lower()


def _json(path: Path) -> dict[str, Any]:
    """pathにあるnpm metadataを読み取る。"""
    return json.loads(path.read_text(encoding="utf-8"))


def _official_link(
    metadata: dict[str, Any], kind: str, name: str, version: str | None = None
) -> str:
    """metadata内のkind/nameとversionを検証し、公式情報のリンクを返す。"""
    try:
        entry = metadata[kind][name]
        if version is not None:
            entry = entry[version]
    except KeyError as exc:
        raise ValueError(
            f"公式情報の確認が必要: {kind}/{name} {version or ''}"
        ) from exc
    url = entry.get("official_url")
    if url is None and kind == "tools" and entry.get("note"):
        return entry["note"]
    parsed = urlsplit(url or "")
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or re.search(r"[\s\[\]<>]", url or "")
    ):
        raise ValueError(f"不正な公式リンク: {kind}/{name}")
    return f"{url}[公式情報]"


def _runtime_packages(
    project: dict[str, Any], packages: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """projectのアプリ依存からpackages内の間接依存をOS条件付きで網羅する。"""
    available: dict[str, list[dict[str, Any]]] = {}
    for package in packages:
        available.setdefault(_name(package["name"]), []).append(package)
    pending = [_name(item) for item in project["project"].get("dependencies", [])]
    selected: dict[str, dict[str, Any]] = {}
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        candidates = available.get(name, [])
        # OS別に複数版へ解決された場合、通知を一つの版へ黙って縮約しない。
        if len(candidates) != 1:
            raise ValueError(f"OSS通知の解決版を確認する必要がある: {name}")
        package = candidates[0]
        selected[name] = package
        pending.extend(_name(item["name"]) for item in package.get("dependencies", []))
    return selected


def _validate_notice_files(directory: Path, name: str, entry: dict[str, Any]) -> None:
    """directoryにあるnameのentry内の通知原文と宣言hashを照合する。"""
    if not entry.get("license") or not entry.get("notices"):
        raise ValueError(f"OSS通知が不足している: {name}")
    _official_link({"notices": {name: entry}}, "notices", name)
    for notice in entry["notices"]:
        relative = Path(notice["path"])
        path = directory / relative
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not path.resolve().is_relative_to(directory.resolve())
        ):
            raise ValueError(f"不正なOSS通知パス: {name}")
        content = path.read_bytes()
        if (
            not content.strip()
            or hashlib.sha256(content).hexdigest() != notice["sha256"]
        ):
            raise ValueError(f"OSS通知が欠落または変更されている: {name}")


def _validate_license_notices(
    root: Path,
    project: dict[str, Any],
    packages: list[dict[str, Any]],
    metadata: dict[str, Any],
) -> None:
    """rootの通知をproject/packagesとmetadataの対象・版・公式URL・原文hashと照合する。"""
    directory = root / LICENSES_PATH
    manifest = _json(directory / "manifest.json")["python"]
    expected = _runtime_packages(project, packages)
    dependencies = {
        "requirements": project["project"].get("dependencies", []),
        "resolved": {
            name: {
                "version": package["version"],
                "dependencies": package.get("dependencies", []),
            }
            for name, package in sorted(expected.items())
        },
    }
    if _json(directory / "manifest.json").get("dependency_inputs") != dependencies:
        raise ValueError(
            "OSS通知の依存条件が古い。licenses/manifest.jsonを確認すること"
        )
    if set(manifest) != set(expected):
        raise ValueError(
            "アプリ依存とOSS通知の対象が異なる。licenses/manifest.jsonを更新すること"
        )
    for name, package in expected.items():
        entry = manifest[name]
        if entry["version"] != package["version"]:
            raise ValueError(f"OSS通知の版が古い: {name}")
        if (
            entry["official_url"]
            != metadata["python"][name][package["version"]]["official_url"]
        ):
            raise ValueError(f"OSS通知の公式リンクが古い: {name}")
        artifacts = {wheel["url"]: wheel["hash"] for wheel in package.get("wheels", [])}
        if artifacts.get(entry["artifact_url"]) != "sha256:" + entry["artifact_sha256"]:
            raise ValueError(f"OSS通知の取得元がlockfileと異なる: {name}")
        if source := entry.get("additional_source"):
            sdist = package.get("sdist", {})
            if source["url"] != sdist.get("url") or (
                "sha256:" + source["sha256"] != sdist.get("hash")
            ):
                raise ValueError(f"OSS付属通知の取得元がlockfileと異なる: {name}")
        _validate_notice_files(directory, name, entry)


def _constant(root: Path, relative_path: str, name: str) -> Any:
    """root内のrelative_pathから定数nameを実行せずに読み取る。"""
    tree = ast.parse((root / relative_path).read_text(encoding="utf-8"))
    for statement in tree.body:
        if isinstance(statement, (ast.Assign, ast.AnnAssign)):
            targets = (
                statement.targets
                if isinstance(statement, ast.Assign)
                else [statement.target]
            )
            if any(
                isinstance(target, ast.Name) and target.id == name for target in targets
            ):
                if statement.value is not None:
                    return ast.literal_eval(statement.value)
    raise ValueError(f"{relative_path}に{name}がない")


def _table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    """headersとrowsから改行とセル区切りを保護したAsciiDoc表を生成する。"""

    def cells(values: tuple[str, ...]) -> str:
        """valuesを1行のAsciiDocセル列へ変換する。"""
        return "\n".join(
            "|" + value.replace("|", r"\|").replace("\n", " ") for value in values
        )

    return "\n".join(
        [
            # 1セル1行のソースでもHTMLの列数を明示して崩れを防ぐ。
            f'[cols="{",".join("1" for _ in headers)}",options="header"]',
            "|===",
            cells(headers),
            "",
            *(cells(row) + "\n" for row in rows),
            "|===",
            "",
        ]
    )


def _python_inventory(
    project: dict[str, Any], packages: list[dict[str, Any]], metadata: dict[str, Any]
) -> str:
    """project/packagesの依存とmetadata内の公式情報・選定記録を掲載する。"""
    direct: dict[str, list[tuple[str, str]]] = {}

    def add(requirements: list[str], category: str) -> None:
        """requirementsをcategoryに属する直接依存として登録する。"""
        for requirement in requirements:
            direct.setdefault(_name(requirement), []).append((category, requirement))

    add(project["project"].get("dependencies", []), "アプリ")
    for group, requirements in (
        project["project"].get("optional-dependencies", {}).items()
    ):
        add(requirements, f"アプリoptional: {group}")

    groups = project.get("dependency-groups", {})

    def group_requirements(group: str, ancestors: tuple[str, ...] = ()) -> list[str]:
        """groupの依存指定をancestorsとの循環を拒否して展開する。"""
        if group in ancestors:
            raise ValueError(f"依存groupが循環している: {group}")
        result: list[str] = []
        for requirement in groups[group]:
            if isinstance(requirement, str):
                result.append(requirement)
            else:
                result.extend(
                    group_requirements(
                        requirement["include-group"], (*ancestors, group)
                    )
                )
        return result

    for group in groups:
        add(group_requirements(group), f"開発group: {group}")

    locked = [
        package
        for package in packages
        if _name(package["name"]) != _name(project["project"]["name"])
    ]
    available = {_name(package["name"]) for package in locked}
    if missing := direct.keys() - available:
        raise ValueError(f'uv.lockに直接依存がない: {", ".join(sorted(missing))}')

    direct_rows, indirect_rows = [], []
    for package in sorted(locked, key=lambda item: (item["name"], item["version"])):
        name, version = package["name"], package["version"]
        # 追加・版変更時に公式情報の確認漏れも拒否する。
        official = _official_link(metadata, "python", _name(name), version)
        declarations = direct.get(_name(name), [])
        if declarations:
            direct_rows.append(
                (
                    name,
                    version,
                    " / ".join(category for category, _ in declarations),
                    " / ".join(f"``{req}``" for _, req in declarations),
                    PURPOSES.get(_name(name), "依存定義を参照"),
                    official,
                    metadata["selection_reasons"][_name(name)],
                )
            )
        else:
            indirect_rows.append((name, version, official))

    return "\n".join(
        [
            "== Pythonパッケージ",
            "",
            "OS条件付き依存と開発用依存を含む。各OSで全件が導入されるわけではない。"
            "同名の複数解決版はそれぞれ掲載する。",
            "",
            "=== 直接依存",
            "",
            _table(
                (
                    "OSS",
                    "解決版",
                    "用途区分",
                    "依存指定・条件",
                    "用途",
                    "公式情報",
                    "選定理由（既存設計の記録）",
                ),
                direct_rows,
            ),
            "=== 間接依存",
            "",
            "アプリと開発groupの間接依存をまとめて掲載する。",
            "",
            _table(("OSS", "解決版", "公式情報"), indirect_rows),
            "=== Pythonビルドバックエンド",
            "",
            _table(
                ("依存指定", "公式情報"),
                [
                    (
                        f"``{req}``",
                        _official_link(metadata, "build_backends", _name(req)),
                    )
                    for req in project["build-system"]["requires"]
                ],
            ),
        ]
    )


def _npm_inventory(
    root: Path, title: str, directory: Path, metadata: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """root内のdirectoryの定義・lockとmetadataを照合してtitleの表を返す。"""
    manifest = _json(root / directory / "package.json")
    lock = _json(root / directory / "package-lock.json")
    packages = lock["packages"]
    direct: dict[str, list[str]] = {}
    for key in (
        "dependencies",
        "devDependencies",
        "optionalDependencies",
        "peerDependencies",
    ):
        declared = manifest.get(key, {})
        if declared != packages[""].get(key, {}):
            raise ValueError(f"{directory}: {key}とlockfileのroot metadataが一致しない")
        for name, requirement in declared.items():
            if f"node_modules/{name}" not in packages:
                raise ValueError(f"{directory}: lockfileに{name}がない")
            if re.fullmatch(r"\d+\.\d+\.\d+", requirement) and (
                packages[f"node_modules/{name}"]["version"] != requirement
            ):
                raise ValueError(f"{directory}: {name}の固定版と解決版が一致しない")
            direct.setdefault(name, []).append(f"{key}: {requirement}")

    rows = []
    for path, package in sorted(packages.items()):
        if not path:
            continue
        name = package.get("name", path.rsplit("node_modules/", 1)[-1])
        declarations = direct.get(name, []) if path == f"node_modules/{name}" else []
        rows.append(
            (
                name,
                package["version"],
                "直接依存" if declarations else "間接依存",
                " / ".join(f"``{item}``" for item in declarations) or "親依存に従う",
                f"``{path}``",
                _official_link(metadata, "npm", name, package["version"]),
                (
                    metadata["npm_selection_reasons"][name]
                    if declarations
                    else "親依存に従う"
                ),
            )
        )

    section = "\n".join(
        [
            f"== npmパッケージ: {title}",
            "",
            # 文書内の相対パスはWindowsでも同じ区切りで出力する。
            f"生成元: ``{directory.as_posix()}/package.json``と``package-lock.json``。"
            "ネストされた同名依存はインストールパスを分けて掲載する。",
            "",
            _table(
                (
                    "OSS",
                    "解決版",
                    "区分",
                    "依存指定",
                    "インストールパス",
                    "公式情報",
                    "選定理由",
                ),
                rows,
            ),
        ]
    )
    if overrides := manifest.get("overrides"):
        section += (
            "\n明示的な依存上書き: ``"
            + json.dumps(overrides, ensure_ascii=False, sort_keys=True)
            + "``。\n"
        )
    return section, packages


def _workflow_paths(root: Path) -> list[Path]:
    """root内の有効なworkflowと公開テンプレートを重複なしで返す。"""
    workflows = (root / ".github/workflows").glob("*.y*ml")
    templates = (root / PREVIEW_WORKFLOW.parent).glob("*.y*ml")
    return sorted(set(workflows).union(templates))


def generate_inventory(root: Path) -> str:
    """rootの依存定義と固定設定から、導入環境によらない一覧全文を返す。"""
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    packages = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))["package"]
    # 確認済みの公式情報と同梱原文を正本にして、通常実行はofflineで照合する。
    metadata = _json(root / METADATA_PATH)
    _validate_license_notices(root, project, packages, metadata)
    npm_sections = [
        _npm_inventory(root, title, directory, metadata)
        for title, directory in NPM_PROJECTS
    ]

    node_versions = []
    for path in NODE_PREPARATION_SCRIPTS:
        source = (root / path).read_text(encoding="utf-8")
        match = re.search(
            r'^\$?NODE_VERSION\s*=\s*["\']([^"\']+)', source, re.MULTILINE
        )
        if match is None:
            raise ValueError(f"{path}にNODE_VERSIONがない")
        node_versions.append(match.group(1))
    runtime_source = "src/markup_diff_review/asciidoctor_runtime.py"
    node_versions.append(_constant(root, runtime_source, "EXPECTED_NODE_VERSION"))
    if len(set(node_versions)) != 1:
        raise ValueError("Node.jsの固定版が準備スクリプトとランタイム定数で一致しない")
    asciidoctor_version = npm_sections[0][1]["node_modules/asciidoctor"]["version"]
    if asciidoctor_version != _constant(
        root, runtime_source, "EXPECTED_ASCIIDOCTOR_VERSION"
    ):
        raise ValueError("Asciidoctor.jsの解決版とランタイム定数が一致しない")
    # Python以外の固定ランタイムの通知にも同じ版・原文照合を適用する。
    runtime_notices = _json(root / LICENSES_PATH / "manifest.json")["runtime"]
    # Windows配布基盤の更新でもCPython通知の更新漏れを拒否する。
    windows_workflow = (root / ".github/workflows/windows-tests.yml").read_text(
        encoding="utf-8"
    )
    python_versions = re.findall(
        r'^\s*python-version:\s*["\']([^"\']+)["\']\s*$',
        windows_workflow,
        re.MULTILINE,
    )
    if python_versions != [runtime_notices["CPython (Windows配布)"]["version"]]:
        raise ValueError("Windows配布用Pythonの固定版とOSS通知が一致しない")
    if runtime_notices["Node.js"]["version"] != node_versions[0]:
        raise ValueError("Node.jsのOSS通知の版が古い")
    if runtime_notices["Asciidoctor.js"]["version"] != asciidoctor_version:
        raise ValueError("Asciidoctor.jsのOSS通知の版が古い")
    expected_npm = {
        package: value["version"]
        for path, value in npm_sections[0][1].items()
        if path and (package := value.get("name", path.rsplit("node_modules/", 1)[-1]))
    }
    if runtime_notices["Asciidoctor.js"]["packages"] != expected_npm:
        raise ValueError("JavaScriptのOSS通知の対象・版が古い")
    for name, entry in runtime_notices.items():
        _validate_notice_files(root / LICENSES_PATH, name, entry)
    git_version = ".".join(
        str(part)
        for part in _constant(
            root, "src/markup_diff_review/git_capability.py", "MINIMUM_GIT_VERSION"
        )
    )

    playbook = (root / "antora/antora-playbook.yml").read_text(encoding="utf-8")
    ui_match = re.search(r"^\s+url:\s*(\S+)", playbook, re.MULTILINE)
    if ui_match is None:
        raise ValueError("Antora UIの取得URLがない")
    ui_url = ui_match.group(1)
    # 公開プレビューで固定したuvを、通常の開発環境で使うuvと分けて記録する。
    preview_uv_versions = re.findall(
        r"^[ \t]*python -m pip install uv==(\d+\.\d+\.\d+)[ \t]*$",
        (root / PREVIEW_WORKFLOW).read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    preview_uv_version = metadata["tools"][PREVIEW_UV]["verified_version"]
    if preview_uv_versions != [preview_uv_version]:
        raise ValueError(
            "公開プレビューのuv固定版と確認済みのOSSメタデータが一致しない"
        )
    external_rows = [
        (
            "Python",
            project["project"]["requires-python"]
            + "（Windows配布ビルド: "
            + runtime_notices["CPython (Windows配布)"]["version"]
            + "）",
            "アプリ実行",
        ),
        ("SQLite", "未固定（Python同梱版）", "コメントDB"),
        ("Git", f"{git_version}以上（同梱しない）", "Git管理文書・2リビジョンの比較"),
        ("Node.js", node_versions[0], "配布用AsciiDoc変換ランタイム"),
        ("uv", "未固定", "Python依存管理・コマンド実行"),
        (PREVIEW_UV, preview_uv_version, "公開PRの文書差分を生成する比較CLIの導入"),
        ("npm", "未固定（開発用Node.jsの付属版）", "JavaScript依存の導入"),
        ("Chromium", "Playwrightに対応する版", "e2eブラウザ"),
        ("Antora Default UI", f"取得元: ``{ui_url}``", "文書サイトUI"),
        ("PlantUML", "未固定（取得時の版）", "図の生成"),
        ("Structurizr CLI", "未固定（取得時の版）", "C4 DSLの検証・変換"),
        (
            "Java",
            "未固定（必要版はREADMEの図生成前提条件を参照）",
            "図生成ツールの実行",
        ),
        ("Graphviz", "未固定", "図のレイアウト"),
    ]
    external_rows = [
        row
        for row in external_rows
        if row[0] not in ("PlantUML", "Structurizr CLI", "Java", "Graphviz")
    ]
    workflows = _workflow_paths(root)
    action_rows = sorted(
        {
            (action, path.relative_to(root).as_posix())
            for path in workflows
            for action in re.findall(
                r'^\s*(?:-\s*)?uses:\s*["\']?([^\s"\'#]+)',
                path.read_text(encoding="utf-8"),
                re.MULTILINE,
            )
        }
    )
    external_rows = [
        (*row, _official_link(metadata, "tools", row[0])) for row in external_rows
    ]
    action_rows = [
        (*row, _official_link(metadata, "actions", *row[0].split("@", 1)))
        for row in action_rows
    ]

    header = """= 利用OSS一覧
// bin/update_oss_inventory.pyで生成する。手編集せず生成元を更新すること。
ifndef::site-gen-antora[]
:toc: left
:toc-title: 目次
endif::[]
:sectnums:
ifdef::site-gen-antora[]
:xref-root:
endif::[]
ifndef::site-gen-antora[]
:xref-root: ../
endif::[]
ifdef::site-gen-antora[]
:repo-file-root: ../
endif::[]
ifndef::site-gen-antora[]
:repo-file-root: ../
endif::[]

== 対象と読み方

現在の依存定義とlockfileから、アプリ、開発・テスト、文書生成で利用するOSSを掲載する。
バージョンはlockfileの解決版、外部ツールは固定設定または必要条件を表す。導入済みの版は参照しない。
用途の説明と採用理由は xref:{xref-root}docs/dependencies.adoc[依存の利用根拠] も参照する。
公式情報は対象版の公開metadataで確認したサイト、文書、リポジトリ、または公式配布ページである。
過去の選定経緯が未記録の場合はその旨を明示し、現在の利用根拠は確認日を付けて区別する。間接依存の個別選定は親依存に従う。

本一覧はバイナリ内部のネイティブ依存を網羅するSBOMや全OSSのライセンス監査ではない。
配布用Node.jsとAsciidoctor.jsのlicenseとthird-party noticesの同梱は xref:{xref-root}README.adoc#bundled-content[README] を参照する。

== 更新と検証

依存定義とlockfile、固定設定を変更したら、次のコマンドで再生成し、文書を同じコミットへ含める。

[source,bash]
----
uv run python bin/update_oss_inventory.py
uv run python bin/update_oss_inventory.py --check
----

生成・照合はPython標準ライブラリだけで実行できる。``--check``は文書を書き換えず、不一致・欠落をエラーにする。
両OSのlintとpytestでも照合する。
生成対象の定義に追加されない外部ツールの利用と用途説明はコードレビューで確認する。
依存の追加・版変更時は``docs/oss-metadata.json``と``src/markup_diff_review/licenses/``の対象版の通知も更新する。

== 実行基盤と外部ツール

"""
    sources = "\n".join(
        f"* link:{{repo-file-root}}{path.as_posix()}[{path.as_posix()}]"
        for path in dict.fromkeys(
            (*SOURCE_PATHS, *(path.relative_to(root) for path in workflows))
        )
    )
    return "\n".join(
        [
            header,
            _table(("OSS", "固定版・必要条件", "用途", "公式情報"), external_rows),
            _python_inventory(project, packages, metadata),
            *(section for section, _ in npm_sections),
            "== CIで利用するActions",
            "",
            _table(("Actionsの指定", "workflow", "公式情報"), action_rows),
            "== 生成元",
            "",
            sources,
            "",
        ]
    )


def main(argv: Sequence[str] | None = None, *, root: Path = PROJECT_ROOT) -> int:
    """argvの更新・check指定に従いrootの一覧を生成または照合する。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="文書を変更せず更新漏れを検証する"
    )
    args = parser.parse_args(argv)
    try:
        expected = generate_inventory(root)
    except (OSError, ValueError, KeyError, TypeError, SyntaxError) as exc:
        print(f"OSS一覧の生成元を確認すること: {exc}", file=sys.stderr)
        return 1
    document = root / DOCUMENT_PATH
    # checkはCI・lint・pytestで共用し、差分を自動修正しない。
    if args.check:
        if not document.is_file() or document.read_text(encoding="utf-8") != expected:
            print(
                "利用OSS一覧が古い、または存在しない。"
                "uv run python bin/update_oss_inventory.pyで更新すること。",
                file=sys.stderr,
            )
            return 1
        print("利用OSS一覧は依存定義と一致している。")
        return 0
    document.write_text(expected, encoding="utf-8", newline="\n")
    print(f"{DOCUMENT_PATH}を更新した。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
