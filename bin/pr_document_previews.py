"""公開PRの閲覧専用ZIPを検証し、Pagesへ渡す静的サイトを組み立てる。"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

_SHA = re.compile(r"[0-9a-f]{40}")
_HASH = r"[0-9a-f]{64}"
_PAGE = r"page-\d{4,}-[0-9a-f]{12}"
_IMAGE = r"avif|gif|ico|jpe?g|png|svg|webp|apng|bmp"
_RESOURCE = _IMAGE + r"|css|eot|mp3|mp4|ogg|otf|ttf|wav|webm|woff2?"
_PACKAGE_PATH = re.compile(
    rf"pages/{_PAGE}-(?:side-by-side|unified|original-compare)\.html"
    rf"|original/(?:old|new)/{_PAGE}(?:-overlay)?\.html"
    rf"|assets/images/{_HASH}\.(?:{_IMAGE})"
    rf"|assets/original/{_HASH}\.(?:{_RESOURCE})"
)
_REQUIRED = {
    "index.html",
    "assets/favicon.png",
    "assets/app.css",
    "assets/original-overlay.css",
    "assets/review-package.js",
    "assets/review-package-original.js",
}
_PACKAGE_SIZE_LIMIT = 128 * 1024 * 1024
_BYTES_PER_MB = 1_000_000
_SITE_SIZE_LIMIT = 1_000_000_000
_ARCHIVE_SIZE_TARGET = 950_000_000
_INDEX_SUMMARY = b'<section class="panel review-package-summary">'
_SVG_TAGS = set("""
    svg g defs title desc metadata symbol use switch a view style image
    path rect circle ellipse line polyline polygon text tspan textPath
    linearGradient radialGradient stop pattern clipPath mask marker filter
    feBlend feColorMatrix feComponentTransfer feComposite feConvolveMatrix
    feDiffuseLighting feDisplacementMap feDistantLight feDropShadow feFlood
    feFuncA feFuncB feFuncG feFuncR feGaussianBlur feImage feMerge feMergeNode
    feMorphology feOffset fePointLight feSpecularLighting feSpotLight feTile
    feTurbulence
    """.split())
_SVG_NAMESPACE = "{http://www.w3.org/2000/svg}"
_SVG_LOCAL_REFERENCE = re.compile(rf"#[A-Za-z0-9_.:-]+|{_HASH}\.(?:{_IMAGE})")
_CSS_URL = re.compile(r"url\(\s*(['\"]?)([^'\")]*?)\1\s*\)", re.IGNORECASE)


@dataclass(frozen=True)
class Pull:
    """公開リポジトリのPR番号、比較コミット、タイトル、マージ状態。"""

    number: int
    base: str
    head: str
    title: str
    merged: bool = False


@dataclass(frozen=True)
class Site:
    """GitHub APIで公開を確認したリポジトリのPages配置先。"""

    repository: str
    revision: str
    url: str


def github(endpoint: str, *, paginate: bool = False) -> Any:
    """固定ホストのAPIからendpointを取得し、必要に応じて全ページを返す。"""
    pagination = ["--paginate", "--slurp"] if paginate else []
    response = subprocess.run(
        ["gh", "api", "--hostname", "github.com", *pagination, endpoint],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    return json.loads(response.stdout)


def public_site(repository: str, revision: str) -> Site | None:
    """repository、既定ブランチのrevision、Pages設定の公開条件を照合する。"""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        return None
    if not _SHA.fullmatch(revision):
        return None
    endpoint = f"repos/{repository}"
    try:
        repo = github(endpoint)
        if repo["visibility"] != "public":
            return None
        branch = quote(repo["default_branch"], safe="")
        if github(f"{endpoint}/branches/{branch}")["commit"]["sha"] != revision:
            return None
        pages = github(f"{endpoint}/pages")
        url = pages["html_url"]
        if (
            pages.get("public") is not True
            or pages.get("build_type") != "workflow"
            or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?:/[A-Za-z0-9._~/-]*)?", url)
        ):
            return None
    except (subprocess.SubprocessError, KeyError, TypeError, ValueError):
        return None
    return Site(repository, revision, url.rstrip("/"))


def public_pull(record: dict[str, Any], site: Site) -> Pull | None:
    """recordから公開条件を満たす開いたPRまたはマージ済みPRを取り出す。"""
    state = record.get("state")
    merged = state == "closed" and bool(record.get("merged_at"))
    if state != "open" and not merged:
        return None
    base = record["base"]
    head = record["head"]
    base_repo = base.get("repo") or {}
    head_repo = head.get("repo") or {}
    if (
        base_repo.get("full_name", "").casefold() != site.repository.casefold()
        or base_repo.get("private") is not False
        or head_repo.get("private") is not False
        or head_repo.get("visibility", "public") != "public"
    ):
        return None
    number = record["number"]
    title = record["title"]
    if (
        type(number) is not int
        or number < 1
        or not isinstance(title, str)
        or not _SHA.fullmatch(base["sha"])
        or not _SHA.fullmatch(head["sha"])
    ):
        raise ValueError("Invalid PR number, title or commit returned by GitHub")
    return Pull(number, base["sha"], head["sha"], title, merged)


def published_pulls(site: Site) -> dict[int, Pull]:
    """siteのPR一覧を全ページ取得し、公開対象を番号で索引化する。"""
    pages = github(
        f"repos/{site.repository}/pulls?state=all&sort=created&direction=asc&per_page=100",
        paginate=True,
    )
    return {
        pull.number: pull
        for page in pages
        for row in page
        if (pull := public_pull(row, site)) is not None
    }


def snapshot(site: Site, pulls: dict[int, Pull]) -> str:
    """siteとpullsの組を比較可能なSHA-256へ変換する。"""
    rows = [
        (pr.number, pr.base, pr.head, pr.title, pr.merged)
        for _, pr in sorted(pulls.items())
    ]
    return hashlib.sha256(
        json.dumps([site.repository, site.revision, site.url, rows]).encode()
    ).hexdigest()


class _SvgTreeBuilder(ElementTree.TreeBuilder):
    """外部スタイル指示、DTD、エンティティ定義を持つSVGを拒否する。"""

    def pi(self, target: str, text: str | None) -> None:
        """処理指示targetとtextの利用を拒否する。"""
        raise ValueError("SVG processing instructions are not publishable")

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        """DOCTYPEのname、pubid、systemを指定したSVGを拒否する。"""
        raise ValueError("SVG document types are not publishable")


def validate_svg(content: bytes) -> None:
    """直接表示できるSVGのcontentから能動要素と外部参照を拒否する。"""
    parser = ElementTree.XMLParser(target=_SvgTreeBuilder())
    root = ElementTree.fromstring(content, parser=parser)
    if root.tag != _SVG_NAMESPACE + "svg":
        raise ValueError("Invalid SVG document")
    for element in root.iter():
        name = element.tag.removeprefix(_SVG_NAMESPACE)
        if name not in _SVG_TAGS:
            raise ValueError("Unsupported SVG element")
        values = list(element.attrib.values())
        for attribute, value in element.attrib.items():
            local = attribute.rsplit("}", 1)[-1].lower()
            if local.startswith("on") or local in {"base", "src", "srcset"}:
                raise ValueError("Active SVG attribute")
            if local == "href" and not _SVG_LOCAL_REFERENCE.fullmatch(value.strip()):
                raise ValueError("Nonlocal SVG reference")
        if name == "style":
            values.append("".join(element.itertext()))
        for value in values:
            # Local SVG paint servers and packaged image names are sufficient.
            remainder = _CSS_URL.sub(
                lambda match: "" if _SVG_LOCAL_REFERENCE.fullmatch(match[2]) else "@",
                value,
            )
            if re.search(r"@|\\|url\s*\(", remainder, re.IGNORECASE):
                raise ValueError("Unsupported SVG style or reference")


def extract_package(
    bundle: Path, destination: Path, site: Site | None, pull: Pull
) -> None:
    """bundleと比較SHAを照合し、siteのPRリンクまたはデモの戻るリンクを付けて展開する。"""
    manifest_path = "manifest.json"
    with ZipFile(bundle) as archive:
        entries = archive.infolist()
        names = {entry.filename for entry in entries}
        if (
            len(entries) != len(names)
            or not (_REQUIRED | {manifest_path}) <= names
            or sum(entry.file_size for entry in entries) > _PACKAGE_SIZE_LIMIT
        ):
            raise ValueError("Invalid review ZIP file set or size")
        for entry in entries:
            if (
                entry.orig_filename != entry.filename
                or stat.S_IFMT(entry.external_attr >> 16) != stat.S_IFREG
                or (
                    entry.filename not in (_REQUIRED | {manifest_path})
                    and not _PACKAGE_PATH.fullmatch(entry.filename)
                )
            ):
                raise ValueError("Unexpected review ZIP entry")
        manifest_content = archive.read(manifest_path)
        manifest = json.loads(manifest_content)
        comparison = manifest["comparison"]
        if (
            manifest["format_version"] != "1.0"
            or comparison["mode"] != "git_revisions"
            or comparison["before_ref"] != pull.base
            or comparison["before_commit"] != pull.base
            or comparison["after_ref"] != pull.head
            or comparison["after_commit"] != pull.head
            or any(page["comments"] != [] for page in manifest["pages"])
        ):
            raise ValueError("Review ZIP has unexpected comparison metadata")
        records = manifest["files"]
        files = {record["path"]: record for record in records}
        if len(files) != len(records) or files.keys() != names - {manifest_path}:
            raise ValueError("Review ZIP manifest has a different file set")
        destination.mkdir()
        for name, record in files.items():
            content = archive.read(name)
            digest = hashlib.sha256(content).hexdigest()
            if record["size"] != len(content) or record["sha256"] != digest:
                raise ValueError("Review ZIP entry does not match the manifest")
            if name.startswith(("assets/images/", "assets/original/")):
                if Path(name).stem != digest:
                    raise ValueError("Asset name does not match its content hash")
                if name.endswith(".svg"):
                    validate_svg(content)
            if name == "index.html":
                # 元のZIPを検証した後に、Pagesの一覧と配信用manifestへ反映する。
                content = (
                    add_pr_link(content, site, pull)
                    if site is not None
                    else add_summary_link(
                        content, '<p><a href="../">Back to Markup Diff Review</a></p>'
                    )
                )
                record["size"] = len(content)
                record["sha256"] = hashlib.sha256(content).hexdigest()
            path = destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (destination / manifest_path).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


def add_pr_link(content: bytes, site: Site, pull: Pull) -> bytes:
    """一覧HTMLのcontentに、siteとpullから組み立てたGitHubリンクを追加する。"""
    url = escape(f"https://github.com/{site.repository}/pull/{pull.number}", quote=True)
    return add_summary_link(
        content, f'<p><a href="{url}">GitHubでPR #{pull.number}を開く</a></p>'
    )


def add_summary_link(content: bytes, link: str) -> bytes:
    """検証済みの一覧HTML contentの決まった位置に生成済みlinkを挿入する。"""
    if content.count(_INDEX_SUMMARY) != 1:
        raise ValueError("Review ZIP index is missing the expected summary section")
    return content.replace(_INDEX_SUMMARY, _INDEX_SUMMARY + link.encode("utf-8"), 1)


def comparison_environment(scratch: Path) -> dict[str, str]:
    """scratch内に認証情報を引き継がない比較用環境を用意する。"""
    home = scratch / "home"
    home.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home),
        "LOCALAPPDATA": str(home),
        "TMPDIR": str(scratch),
        "TMP": str(scratch),
        "TEMP": str(scratch),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def make_package(cli: Path, remote: str, pull: Pull, scratch: Path) -> Path:
    """固定cliでremoteのpullを比較し、scratchへ閲覧専用ZIPを生成する。"""
    git_data = scratch / "git-data"
    git_data.mkdir()
    env = comparison_environment(scratch)
    subprocess.run(
        ["git", "init", "--quiet", str(git_data)],
        env=env,
        check=True,
        capture_output=True,
    )
    # GitHubがPRに保存したhead SHAは、マージ後の再生成でも直接取得する。
    head_ref = pull.head if pull.merged else f"refs/pull/{pull.number}/head"
    for kind, ref, expected in (
        ("base", pull.base, pull.base),
        ("head", head_ref, pull.head),
    ):
        target = f"refs/preview/{kind}"
        subprocess.run(
            [
                "git",
                "-C",
                str(git_data),
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-recurse-submodules",
                "--depth=1",
                remote,
                f"{ref}:{target}",
            ],
            env=env,
            check=True,
            capture_output=True,
            timeout=90,
        )
        resolved = subprocess.check_output(
            ["git", "-C", str(git_data), "rev-parse", f"{target}^{{commit}}"],
            env=env,
            text=True,
            stderr=subprocess.PIPE,
            timeout=20,
        ).strip()
        if resolved != expected:
            raise ValueError("Fetched PR commit no longer matches the snapshot")
    return run_package(cli, git_data, pull, scratch, env)


def run_package(
    cli: Path,
    git_data: Path,
    pull: Pull,
    scratch: Path,
    env: dict[str, str],
    *,
    language: str | None = None,
) -> Path:
    """cliでgit_dataのpullの比較を実行し、scratchへZIPを保存する。"""
    bundle = scratch / "review.zip"
    subprocess.run(
        [
            str(cli),
            "--git-repository",
            str(git_data),
            "--before-ref",
            pull.base,
            "--after-ref",
            pull.head,
            "--db",
            str(scratch / "empty.sqlite3"),
            "--export-zip",
            str(bundle),
            "--read-only-zip",
            *(["--lang", language] if language else []),
        ],
        cwd=scratch,
        env=env,
        check=True,
        capture_output=True,
        timeout=180,
    )
    return bundle


def make_demo(cli: Path, destination: Path) -> None:
    """固定cliで合成文書を比較し、destinationに実際の閲覧専用レビューを生成する。"""
    with TemporaryDirectory(dir=destination.parent) as tmp:
        scratch = Path(tmp)
        repository = scratch / "sample"
        repository.mkdir()
        env = comparison_environment(scratch)
        env.update(
            GIT_AUTHOR_NAME="Demo Author",
            GIT_AUTHOR_EMAIL="demo@example.com",
            GIT_COMMITTER_NAME="Demo Author",
            GIT_COMMITTER_EMAIL="demo@example.com",
            GIT_AUTHOR_DATE="2026-01-01T00:00:00Z",
            GIT_COMMITTER_DATE="2026-01-01T00:00:00Z",
        )

        def git(*args: str) -> str:
            """合成リポジトリだけにGit操作argsを実行する。"""
            return subprocess.check_output(
                ["git", "-C", str(repository), *args],
                env=env,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
            ).strip()

        git("init", "--quiet")
        doc = repository / "quick-start.md"
        template = (
            "# Quick start\n\n"
            "## Prepare your workspace\n\n{intro}\n\n"
            "## System requirements\n\n"
            "| Item | Requirement |\n| --- | --- |\n"
            "| Memory | {memory} |\n| Storage | 2 GB |\n\n"
            "## Run your first review\n\n{steps}\n"
        )
        revisions = []
        for intro, memory, steps in (
            (
                "Create a workspace in your Documents folder.",
                "4 GB",
                "Open the document and check the changes.",
            ),
            (
                "Create a workspace in a folder of your choice.",
                "8 GB",
                "Open both versions and review the highlighted changes.\n\nUse the difference navigation to inspect the next change.",
            ),
        ):
            doc.write_text(
                template.format(intro=intro, memory=memory, steps=steps),
                encoding="utf-8",
            )
            git("add", "quick-start.md")
            git("commit", "--quiet", "-m", "Sample document revision")
            revisions.append(git("rev-parse", "HEAD"))
        pull = Pull(0, revisions[0], revisions[1], "Sample document")
        bundle = run_package(cli, repository, pull, scratch, env, language="en")
        extract_package(bundle, destination, None, pull)


class _TopPageEnd(HTMLParser):
    """信頼済みトップページのbodyとhtmlの閉じタグ位置を記録する。"""

    def __init__(self) -> None:
        """閉じタグの位置を未検出の状態で初期化する。"""
        super().__init__()
        self.body_end: tuple[int, int] | None = None
        self.html_end: tuple[int, int] | None = None

    def handle_endtag(self, tag: str) -> None:
        """tagがbodyまたはhtmlなら、その開始位置を記録する。"""
        if tag == "body":
            self.body_end = self.getpos()
        elif tag == "html":
            self.html_end = self.getpos()


_DEFAULT_TOP = b"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Markup Diff Review</title>
<style>
:root { color-scheme: light; font-family: system-ui, sans-serif; color: #172b3e; background: #f4f7fa; }
body { max-width: 76rem; margin: auto; padding: clamp(1rem, 4vw, 3rem); }
a { color: #125c90; text-underline-offset: .2em; }
a:focus-visible { outline: 3px solid #1478c3; outline-offset: 3px; }
.pages-home { background: #fff; border: 1px solid #d9e3ec; border-radius: 1.25rem; padding: clamp(1.25rem, 4vw, 3rem); }
.pages-home h1 { font-size: clamp(2.2rem, 5vw, 3.5rem); line-height: 1.08; letter-spacing: -.035em; margin: .25rem 0 1rem; }
.pages-home > p { max-width: 48rem; font-size: 1.12rem; line-height: 1.65; color: #43596b; }
.pages-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 19rem), 1fr)); gap: 1rem; margin: 2rem 0 1.5rem; }
.pages-card { border-radius: .85rem; padding: 1.5rem; border: 1px solid #d9e3ec; line-height: 1.55; }
.pages-card:first-child { background: #172f46; color: #fff; border-color: #172f46; }
.pages-card h2 { margin-top: 0; font-size: 1.35rem; }
.pages-card p { margin-bottom: 1.5rem; }
.pages-action { display: inline-block; padding: .7rem 1rem; border-radius: .5rem; background: #12639b; color: #fff; font-weight: 650; text-decoration: none; }
.pages-card:first-child .pages-action { background: #fff; color: #172f46; }
.pages-links { display: flex; gap: 1.5rem; flex-wrap: wrap; }
.pages-pr { margin-top: 2rem; padding: clamp(1rem, 3vw, 2rem); background: #fff; border: 1px solid #d9e3ec; border-radius: 1rem; }
.pages-pr h2 { margin-top: 0; }
.pages-pr table { font-size: .86rem; }
.pages-pr caption { text-align: left; padding-bottom: .8rem; color: #43596b; }
.pages-pr th { background: #edf3f7; }
.pages-pr code { overflow-wrap: anywhere; }
.pages-pr td:nth-child(3), .pages-pr td:nth-child(4) { min-width: 12rem; }
.pages-capacity { margin-top: 1rem; padding: 1rem 1.5rem; border: 1px solid #d9e3ec; border-radius: .8rem; line-height: 1.6; }
.pages-capacity p { margin: .4rem 0; }
</style></head><body></body></html>
"""


def tree_size(directory: Path) -> int:
    """directory配下の配信ファイルの論理バイト数を再帰集計する。"""
    return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())


def render_preview_index(
    original: bytes,
    site: Site,
    published: list[Pull],
    sizes: dict[int, int],
    excluded: list[Pull],
    site_size: int,
) -> bytes:
    """originalに製品案内とpublishedの表、excludedと全体の容量情報を挿入する。"""
    repo_url = escape(f"https://github.com/{site.repository}", quote=True)
    section = [
        '<section class="pages-home" aria-label="Markup Diff Review overview">',
        "<h1>Markup Diff Review</h1>",
        "<p>Compare two versions of documentation and inspect changes in text, tables "
        "and rendered pages.</p>",
        '<div class="pages-cards">',
        '<article class="pages-card"><h2>Try the interactive demo</h2>',
        "<p>Explore a sample document with text and table changes. Move between "
        "differences and switch comparison views directly in your browser. "
        "No installation, sign-in or upload is needed.</p>",
        '<a class="pages-action" href="demo/">Open demo</a></article>',
        '<article class="pages-card"><h2>PR document previews</h2>',
        "<p>Review actual documentation changes from public pull requests. "
        "Open a PR preview to compare the recorded base and head commits, "
        "and follow the links to GitHub for the source review.</p>",
        '<a class="pages-action" href="#pr-document-previews">Browse PR previews</a></article>',
        "</div>",
        '<nav class="pages-links" aria-label="Project links">',
        f'<a href="{repo_url}">Source repository</a>',
        f'<a href="{repo_url}/blob/main/README.en.adoc">Installation and usage guide</a>',
        "</nav></section>",
        '<section class="pages-pr" id="pr-document-previews" aria-label="Published pull request previews">',
        "<h2>PR document previews</h2>",
    ]
    total_size = 0
    if published:
        cell_style = (
            'style="border: 1px solid #ccd8e1; padding: 0.65rem; vertical-align: top"'
        )
        section.extend(
            [
                '<div style="overflow-x: auto">',
                '<table style="border-collapse: collapse; width: 100%; text-align: left">',
                "<caption>Published pull request previews</caption>",
                "<thead><tr>",
                *(
                    f'<th scope="col" {cell_style}>{label}</th>'
                    for label in (
                        "PR preview",
                        "PR title",
                        "Base commit",
                        "Head commit",
                        "Size (MB)",
                    )
                ),
                "</tr></thead><tbody>",
            ]
        )
        for pull in published:
            size = sizes[pull.number]
            total_size += size
            preview_url = escape(f"{site.url}/pr/{pull.number}/", quote=True)
            commit_url = f"{repo_url}/commit/"
            section.extend(
                [
                    "<tr>",
                    f'<td {cell_style}><a href="{preview_url}">#{pull.number}</a></td>',
                    f"<td {cell_style}>{escape(pull.title)}</td>",
                    f'<td {cell_style}><a href="{commit_url}{pull.base}"><code>{pull.base}</code></a></td>',
                    f'<td {cell_style}><a href="{commit_url}{pull.head}"><code>{pull.head}</code></a></td>',
                    f"<td {cell_style}>{size / _BYTES_PER_MB:.2f}</td>",
                    "</tr>",
                ]
            )
        section.extend(["</tbody></table>", "</div>"])
    else:
        section.append("<p>No PR document previews are available.</p>")
    section.append(f"<p>Total: {total_size / _BYTES_PER_MB:.2f} MB</p>")
    section.append("</section>")
    section.extend(
        [
            '<section class="pages-capacity" aria-label="Pages capacity">',
            "<h2>Pages capacity</h2>",
            # 固定幅の数値欄により、このHTML自身のサイズを含めた計測値を再挿入できる。
            f"<p>Entire site: <strong>{site_size:>13,} bytes</strong> / {_SITE_SIZE_LIMIT:,} bytes.</p>",
            f"<p>The demo and open PR previews take priority. Merged PR previews are retained "
            f"from the highest PR number down, within the {_ARCHIVE_SIZE_TARGET:,}-byte archive target.</p>",
        ]
    )
    if excluded:
        section.append(
            "<details open><summary>Merged PR previews omitted for capacity</summary><ul>"
        )
        for pull in excluded:
            section.append(
                f'<li><a href="{repo_url}/pull/{pull.number}">PR #{pull.number}</a> '
                f"({sizes[pull.number]:,} bytes) &ndash; {escape(pull.title)}</li>"
            )
        section.append("</ul></details>")
    section.append("</section>")

    # 既存HTMLの文字コードや空白・改行を変えずに、実際の閉じタグ直前へ挿入する。
    parser = _TopPageEnd()
    parser.feed(original.decode("latin-1"))
    parser.close()
    position = parser.body_end or parser.html_end
    offset = len(original)
    if position is not None:
        line, column = position
        offset = (
            sum(len(part) + 1 for part in original.split(b"\n", line - 1)[:-1]) + column
        )
    insertion = ("\n" + "\n".join(section) + "\n").encode("ascii", "xmlcharrefreplace")
    return original[:offset] + insertion + original[offset:]


class SiteCapacityError(ValueError):
    """必須の掲載対象がPages全体の容量上限を超えたことを示す。"""


def assemble(
    site: Site, pulls: dict[int, Pull], source: Path, destination: Path, cli: Path
) -> list[str]:
    """siteの信頼済みsource、デモ、pullsを容量制限内でdestinationへ組み立てる。"""
    if source.is_symlink() or (
        source.exists()
        and (not source.is_dir() or any(p.is_symlink() for p in source.rglob("*")))
    ):
        raise ValueError("Existing Pages source must be a directory of regular files")
    if source.exists():
        shutil.copytree(source, destination)
    else:
        destination.mkdir()
    preview_root = destination / "pr"
    preview_root.mkdir()
    make_demo(cli, destination / "demo")

    lines = {}
    published = []
    sizes = {}
    for pull in sorted(pulls.values(), key=lambda pr: pr.number):
        shas = f"base: {pull.base}, head: {pull.head}"
        try:
            with TemporaryDirectory(dir=destination.parent) as tmp:
                scratch = Path(tmp)
                bundle = make_package(
                    cli, f"https://github.com/{site.repository}.git", pull, scratch
                )
                preview = scratch / "validated"
                extract_package(bundle, preview, site, pull)
                size = tree_size(preview)
                preview.rename(preview_root / str(pull.number))
                sizes[pull.number] = size
        except (
            BadZipFile,
            ElementTree.ParseError,
            KeyError,
            OSError,
            subprocess.SubprocessError,
            TypeError,
            ValueError,
        ) as exc:
            print(
                f"PR #{pull.number}: preview rejected ({type(exc).__name__})",
                file=sys.stderr,
            )
            lines[pull.number] = f"- PR #{pull.number} validation failed ({shas})"
        else:
            url = f"{site.url}/pr/{pull.number}/"
            lines[pull.number] = f"- PR #{pull.number} <{url}> ({shas})"
            published.append(pull)

    index = destination / "index.html"
    existing_index = index.read_bytes() if index.exists() else b""
    original = existing_index if index.exists() else _DEFAULT_TOP
    other_size = tree_size(destination) - sum(sizes.values()) - len(existing_index)
    excluded = []
    merged = [pull for pull in published if pull.merged]
    while True:
        content = render_preview_index(original, site, published, sizes, excluded, 0)
        site_size = (
            other_size + sum(sizes[pull.number] for pull in published) + len(content)
        )
        if site_size <= _ARCHIVE_SIZE_TARGET or not merged:
            break
        # 小さいPR番号から除外し、最新の過去分を優先して保持する。
        pull = merged.pop(0)
        published.remove(pull)
        excluded.append(pull)
        lines[pull.number] = (
            f"- PR #{pull.number} omitted for capacity ({sizes[pull.number]:,} bytes; "
            f"base: {pull.base}, head: {pull.head}); "
            f"<https://github.com/{site.repository}/pull/{pull.number}>"
        )
    if site_size > _SITE_SIZE_LIMIT:
        raise SiteCapacityError(
            f"Required Pages files total {site_size:,} bytes, exceeding {_SITE_SIZE_LIMIT:,} bytes. "
            "Stopping deployment before uploading an artifact."
        )
    for pull in excluded:
        shutil.rmtree(preview_root / str(pull.number))
    index.write_bytes(
        render_preview_index(original, site, published, sizes, excluded, site_size)
    )
    actual_size = tree_size(destination)
    if actual_size != site_size or actual_size > _SITE_SIZE_LIMIT:
        raise SiteCapacityError(
            f"Unexpected assembled site size: {actual_size:,} bytes"
        )
    return [
        *(lines[number] for number in sorted(lines)),
        f"- Entire site: {actual_size:,} bytes / {_SITE_SIZE_LIMIT:,} bytes",
        f"- Archived PR target: {_ARCHIVE_SIZE_TARGET:,} bytes; newest PR numbers first.",
    ]


def output(key: str, value: str) -> None:
    """値valueをActions出力keyへ追加する。"""
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        stream.write(f"{key}={value}\n")


def summary(*lines: str) -> None:
    """Actionsサマリーへlinesを追記する。"""
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as stream:
        stream.write("\n".join([*lines, ""]))


def main(command: str) -> None:
    """Actions用のcommandに従い、公開確認、サイト生成または再照合を実行する。"""
    if command not in {"inspect", "build", "verify"}:
        raise ValueError("Expected inspect, build or verify")
    site = public_site(os.environ["GITHUB_REPOSITORY"], os.environ["WORKFLOW_COMMIT"])
    if site is None:
        summary(
            "Skipped. Verify repository visibility, public Actions-based Pages and the default-branch revision."
        )
        return
    if command == "inspect":
        output("allowed", "true")
        return

    pulls = published_pulls(site)
    state = snapshot(site, pulls)
    if command == "verify":
        if state == os.environ["EXPECTED_SNAPSHOT"]:
            output("allowed", "true")
        else:
            summary(
                "Skipped. Pages configuration or PR metadata changed during the build."
            )
        return

    workspace = Path(os.environ["GITHUB_WORKSPACE"])
    site_dir = Path(os.environ["RUNNER_TEMP"]) / "document-preview-site"
    try:
        lines = assemble(
            site,
            pulls,
            workspace / "pages-site",
            site_dir,
            workspace / ".venv/bin/markup-diff-review",
        )
    except SiteCapacityError as exc:
        summary("### Pages deployment stopped", "", str(exc))
        raise
    summary("### PR previews for this Pages deployment", "", *lines)
    output("snapshot", state)
    output("artifact", f"github-pages-{int(os.environ['GITHUB_RUN_ATTEMPT'])}")


if __name__ == "__main__":
    main(sys.argv[1])
