"""VS Codeから共有の比較・表示・コメント処理をローカルで呼び出す。"""

from __future__ import annotations

import argparse
from base64 import b64encode
from dataclasses import asdict, replace
import json
from io import TextIOWrapper
import mimetypes
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit
from zipfile import ZipFile

from bs4 import BeautifulSoup, Tag

from markup_diff_review.comparison_session import ComparisonSessionStore
from markup_diff_review.git_capability import (
    inspect_git_capability,
    require_git_capability,
)
from markup_diff_review.repository import CommentRepository
from markup_diff_review.review_package_original import _CSS_URL_PATTERN
from markup_diff_review.server import (
    ReviewState,
    _application_settings,
    _git_comparison_state,
    export_review_package_to_path,
)


class ReviewBridge:
    """単一の比較セッションと、その差分を対象とする書き込みを管理する。"""

    def __init__(self, options: argparse.Namespace) -> None:
        """起動引数optionsからローカルの文書、DB、表示資産を設定する。"""
        self.options = options
        self.sessions = ComparisonSessionStore(max_sessions=1)
        self.state = ReviewState(
            old_site=None,
            new_site=None,
            db_path=options.db,
            user=options.author,
            comparison_mode="git_asciidoc",
            adoc_file=options.document,
            settings_path=options.settings,
        )
        self.page_path: str | None = None
        self.diff_ids: frozenset[str] = frozenset()

    def render(self) -> dict[str, str]:
        """比較時点のスナップショットから各画面を描画し、表示先を返す。"""
        if self.state.comparison_session is None:
            require_git_capability(inspect_git_capability())
            settings = _application_settings(self.state)
            self.state = replace(
                self.state, document_suffixes=settings.document_suffixes
            )
            self.state = _git_comparison_state(self.state, self.sessions)
        with TemporaryDirectory(prefix="markup-diff-review-render-") as temporary:
            archive_path = Path(temporary) / "review.zip"
            export_review_package_to_path(archive_path, self.state)
            with ZipFile(archive_path) as archive:
                # 共有の出力処理が生成した固定パスの資産だけをWebviewへ渡す。
                (page,) = json.loads(archive.read("manifest.json"))["pages"]
                self.page_path = page["page_path"]
                self.diff_ids = frozenset(page["diff_block_ids"])
                views: dict[str, str] = {
                    "detail": page["detail_pages"]["side_by_side"],
                    "unified": page["detail_pages"]["unified"],
                    "original": page["original_pages"]["compare"],
                }
                for member in archive.namelist():
                    if (
                        member.startswith("assets/")
                        and not (self.options.output / member).is_file()
                    ):
                        archive.extract(member, self.options.output)
                embedded_assets: dict[str, str] = {}
                for relative in views.values():
                    destination = self.options.output / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_text(
                        adapt_view(
                            archive.read(relative),
                            views,
                            self.options,
                            archive,
                            embedded_assets,
                        ),
                        encoding="utf-8",
                    )
        return views

    def request(self, request: dict[str, Any]) -> Any:
        """requestで指定された描画、コメント一覧、追加、状態更新を実行する。"""
        action = request.get("action")
        if action == "render":
            return self.render()

        page = self.page_path
        diff_id = request.get("diffId")
        if page is None or not isinstance(diff_id, str) or diff_id not in self.diff_ids:
            raise ValueError("比較結果に含まれる差分を選択してください。")
        repository = CommentRepository(self.state.db_path)
        if action == "comments":
            return [
                asdict(comment) for comment in repository.list_comments(page, diff_id)
            ]
        if action == "add":
            body = request.get("body")
            if not isinstance(body, str):
                raise ValueError("コメント本文が必要です。")
            repository.add_comment(page, diff_id, body, author=self.state.user)
        elif action == "status":
            comment_id = request.get("commentId")
            resolved = request.get("resolved")
            if type(comment_id) is not int or not isinstance(resolved, bool):
                raise ValueError("コメントまたは変更後の状態が不正です。")
            comment = repository.get_comment(comment_id)
            if (comment.page_path, comment.diff_block_id) != (page, diff_id):
                raise ValueError("コメントのページまたは差分ブロックが一致しません。")
            repository.resolve_comment(comment_id, resolved=resolved)
        else:
            raise ValueError("不明なレビュー操作です。")
        return None


def adapt_view(
    content: bytes,
    views: dict[str, str],
    options: argparse.Namespace,
    archive: ZipFile,
    embedded_assets: dict[str, str],
) -> str:
    """archiveの共有HTMLとビュー間リンクをoptionsのWebview向けに変換する。"""
    soup = BeautifulSoup(content, "lxml")
    html, head, body = soup.html, soup.head, soup.body
    if html is None or head is None or body is None:
        raise ValueError("比較画面のHTMLが不正です。")
    html["data-vscode-diff-selection"] = ""
    asset_base = options.asset_base
    # 仮想資産のホスト名に含まれる "+" はCSPのhost-sourceで使えないことがある。
    sources = options.csp_source
    _set_csp(
        head,
        f"default-src 'none'; script-src {sources}; "
        f"style-src {sources} data: 'unsafe-inline'; img-src {sources} data:; "
        f"font-src {sources} data:; media-src {sources} data:; "
        "frame-src 'self'; base-uri 'none'; form-action 'none'",
    )
    for element in soup.select("[src], link[href]"):
        attribute = "href" if element.name == "link" else "src"
        value = str(element.get(attribute, ""))
        if value.startswith("../assets/"):
            element[attribute] = asset_base + value.removeprefix("../assets/")

    # 入れ子のsrcdocからはVS Codeの仮想資産を取得できないため、既に安全化した資産を埋め込む。
    for frame in soup.select("iframe[srcdoc]"):
        original = BeautifulSoup(str(frame["srcdoc"]), "lxml")
        _embed_original_assets(original, archive, embedded_assets)
        if original.head is not None:
            _set_csp(
                original.head,
                "default-src 'none'; style-src data: 'unsafe-inline'; img-src data:; "
                "font-src data:; media-src data:; base-uri 'none'; form-action 'none'",
            )
        frame["srcdoc"] = str(original)

    names = {Path(path).name: view for view, path in views.items()}
    for standalone_links in soup.select(".original-link-sublinks"):
        standalone_links.decompose()
    for link in soup.select("a[href]"):
        url = urlsplit(str(link["href"]))
        view = names.get(url.path)
        if view and not url.scheme and not url.netloc:
            link["data-vscode-review-view"] = view
        elif not str(link["href"]).startswith("#"):
            link.decompose()

    # コメントを表示可能な状態にし、既存の選択用スクリプトより先に初期位置を設定する。
    original_view = soup.select_one("[data-original-compare]")
    if original_view is not None:
        original_view["data-review-info"] = "visible"
    toolbar = soup.new_tag(
        "nav",
        attrs={"class": "vscode-review-actions", "aria-label": "VS Code レビュー操作"},
    )
    for view, label in (("detail", "差分詳細"), ("original", "元画面比較")):
        button = soup.new_tag(
            "button", attrs={"type": "button", "data-vscode-review-view": view}
        )
        button.string = label
        if (view == "original") == (original_view is not None):
            button["aria-current"] = "page"
        toolbar.append(button)
    for action, label in (
        ("add", "コメントを書く"),
        ("status", "コメントの状態を変更"),
    ):
        button = soup.new_tag(
            "button", attrs={"type": "button", "data-vscode-comment": action}
        )
        button.string = label
        button["disabled"] = ""
        toolbar.append(button)
    body.insert(0, toolbar)
    head.append(soup.new_tag("link", rel="stylesheet", href=options.css))
    script = soup.new_tag("script", src=options.script)
    first_script = body.find("script")
    if first_script is None:
        body.append(script)
    else:
        first_script.insert_before(script)
    return str(soup)


def _embed_original_assets(
    document: BeautifulSoup, archive: ZipFile, embedded: dict[str, str]
) -> None:
    """document内の資産参照を、安全化済みarchiveの資産だけを使って埋め込む。"""
    members = set(archive.namelist())

    def asset_url(value: str, directory: str) -> str:
        """valueが資産の既知パスならdirectoryから解決し、データURIを返す。"""
        path, fragment, suffix = value.partition("#")
        if directory:
            if not re.fullmatch(r"[a-f0-9]{64}\.[a-z0-9]+", path):
                return value
            member = f"{directory}/{path}"
        elif path.startswith("../assets/"):
            member = path.removeprefix("../")
        else:
            return value
        if member not in members:
            return value
        if member not in embedded:
            content = archive.read(member)
            if member.endswith(".css"):
                content = css_urls(
                    content.decode("utf-8"), str(Path(member).parent.as_posix())
                ).encode("utf-8")
            media_type, _ = mimetypes.guess_type(member)
            encoded = b64encode(content).decode("ascii")
            embedded[member] = (
                f"data:{media_type or 'application/octet-stream'};base64,{encoded}"
            )
        return embedded[member] + fragment + suffix

    def css_urls(value: str, directory: str) -> str:
        """valueのCSS取得参照だけをdirectory基準の埋め込み参照へ変換する。"""
        return _CSS_URL_PATTERN.sub(
            lambda match: f'url("{asset_url(match.group("url").strip(), directory)}")',
            value,
        )

    for element in document.find_all(True):
        for attribute in ("href", "src", "poster", "background", "xlink:href"):
            if attribute in element.attrs:
                element[attribute] = asset_url(str(element[attribute]), "")
        if "srcset" in element.attrs:
            # パッケージがハッシュ名へ正規化した候補だけを置き換え、記述子を保持する。
            element["srcset"] = re.sub(
                r"\.\./assets/original/[a-f0-9]{64}\.[a-z0-9]+",
                lambda match: asset_url(match.group(), ""),
                str(element["srcset"]),
            )
        if "style" in element.attrs:
            element["style"] = css_urls(str(element["style"]), "")
        if element.name == "style" and element.string is not None:
            css = css_urls(str(element.string), "")
            element.clear()
            element.append(css)


def _set_csp(head: Tag, policy: str) -> None:
    """既存のCSPタグを探し、headのポリシーをpolicyに置き換える。"""
    meta = head.find("meta", attrs={"http-equiv": "Content-Security-Policy"})
    if isinstance(meta, Tag):
        meta["content"] = policy


def main() -> None:
    """標準入力のJSON行を処理し、標準出力へ同じIDの応答を返す。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--protocol-version", action="version", version="1")
    for name in ("document", "db", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--settings", type=Path)
    for name in ("author", "asset-base", "csp-source", "script", "css"):
        parser.add_argument(f"--{name}", required=True)
    bridge = ReviewBridge(parser.parse_args())
    # Windowsの比較実行ファイルでも、パイプ上のJSONはUTF-8で読む。
    if isinstance(sys.stdin, TextIOWrapper):
        sys.stdin.reconfigure(encoding="utf-8")
    try:
        for line in sys.stdin:
            request_id = None
            try:
                request = json.loads(line)
                request_id = request["id"]
                response = {"id": request_id, "result": bridge.request(request)}
            except Exception as exc:
                response = {"id": request_id, "error": str(exc)}
            print(json.dumps(response), flush=True)
    finally:
        bridge.sessions.close()


if __name__ == "__main__":
    main()
