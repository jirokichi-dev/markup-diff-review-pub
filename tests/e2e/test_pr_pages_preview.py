"""公開用の閲覧専用ZIPをプロジェクトPages相当のサブパスで操作する。"""

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
from threading import Thread

from playwright.sync_api import Page, expect
import pytest

import pr_document_previews as preview


def _git(repository: Path, *args: str) -> str:
    """repositoryでテスト用のGit操作argsを実行する。"""
    return subprocess.check_output(
        ["git", "-C", str(repository), *args],
        text=True,
        stderr=subprocess.PIPE,
        timeout=20,
    ).strip()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-053")
@pytest.mark.screen("ADR-UI-004")
def test_adr_sc_053_e2e_preview_uses_actual_base_and_head(
    page: Page,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-053: マージ後に固定SHAで再生成し、トップページと差分を操作する。"""
    repository = tmp_path / "data"
    repository.mkdir()
    _git(repository, "init")
    _git(repository, "config", "user.name", "Fixture Author")
    _git(repository, "config", "user.email", "fixture@example.com")
    doc = repository / "guide.md"

    def commit(body: str, message: str) -> str:
        """文書のbodyを画像付きで保存し、messageによるコミットのSHAを返す。"""
        doc.write_text(
            f"# Installation\n\n{body}\n\n![Diagram](figure.svg)\n",
            encoding="utf-8",
        )
        _git(repository, "add", ".")
        _git(repository, "commit", "-m", message)
        return _git(repository, "rev-parse", "HEAD")

    (repository / "figure.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="16">'
        '<rect width="32" height="16" fill="#097"/></svg>',
        encoding="utf-8",
    )
    ancestor = commit("Common introduction.", "common")
    base = commit("Base branch prerequisites.", "base")
    _git(repository, "switch", "--detach", ancestor)
    head = commit("Fork branch procedure.", "fork")
    _git(repository, "update-ref", "refs/pull/7/head", head)
    title = 'Update documentation <img src=x onerror="alert(1)"> & 検証'
    pull = preview.Pull(7, base, head, title)
    command = shutil.which("markup-diff-review")
    assert command
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    bundle = preview.make_package(Path(command), repository.as_uri(), pull, scratch)
    site = preview.Site("owner/repository", base, "https://owner.github.io/repository")
    destination = tmp_path / "initial" / "pr" / "7"
    destination.parent.mkdir(parents=True)
    preview.extract_package(bundle, destination, site, pull)

    # 通常のマージと同じように、元のheadはGitの履歴に残す。
    _git(repository, "update-ref", "refs/heads/retained-head", head)
    _git(repository, "switch", "--detach", base)
    later = commit("Further change to the base branch.", "later")
    _git(repository, "update-ref", "refs/pull/7/head", later)
    merged_pull = preview.Pull(7, base, head, title, merged=True)
    make_package = preview.make_package

    def make_local_package(
        cli: Path, remote: str, pull: preview.Pull, scratch: Path
    ) -> Path:
        """公開Git remoteを合成のローカル履歴に置き換え、pullのZIPを生成する。"""
        assert remote == "https://github.com/owner/repository.git"
        return make_package(cli, repository.as_uri(), pull, scratch)

    monkeypatch.setattr(preview, "make_package", make_local_package)
    source = tmp_path / "pages-site"
    source.mkdir()
    (source / "about.html").write_text("Existing website asset", encoding="utf-8")
    root = tmp_path / "project"

    handler = partial(SimpleHTTPRequestHandler, directory=tmp_path)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            site = preview.Site(site.repository, later, f"{origin}/project")
            preview.assemble(site, {7: merged_pull}, source, root, Path(command))
            page.goto((root / "pr/7/index.html").as_uri())
            expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible()
            expect(page.get_by_text(base, exact=True)).to_have_count(1)
            expect(page.get_by_text(head, exact=True)).to_have_count(1)
            expect(page.get_by_text("比較元", exact=True)).to_be_visible()
            expect(page.get_by_text("比較先", exact=True)).to_be_visible()

            response = page.goto(f"{site.url}/")
            assert response and response.ok
            expect(
                page.get_by_role("heading", name="Markup Diff Review", exact=True)
            ).to_be_visible()
            expect(page.get_by_role("link", name="Source repository")).to_be_visible()
            expect(
                page.get_by_role("link", name="Installation and usage guide")
            ).to_be_visible()
            assert (root / "about.html").read_text() == "Existing website asset"
            evidence = e2e_artifact_dir / "screenshots"
            evidence.mkdir(exist_ok=True)
            page.screenshot(
                path=evidence / f"adr-sc-053-pages-top-{browser_name}-1366x900.png"
            )
            page.get_by_role("link", name="Open demo").click()
            expect(page).to_have_url(f"{site.url}/demo/")
            expect(page.get_by_role("heading", name="Page list")).to_be_visible()
            page.get_by_role("link", name="quick-start.md.html", exact=True).click()
            expect(
                page.get_by_role("cell", name="Before 4 GB After 8 GB", exact=True)
            ).to_be_visible()
            page.get_by_role("button", name="First difference", exact=True).click()
            expect(page.locator("[data-diff-navigation-position]")).to_contain_text(
                "1 /"
            )
            page.get_by_role("button", name="Next difference", exact=True).click()
            expect(page.locator("[data-diff-navigation-position]")).to_contain_text(
                "2 /"
            )
            page.screenshot(
                path=evidence / f"adr-sc-053-pages-demo-{browser_name}-1366x900.png"
            )
            page.get_by_role("link", name="Unified", exact=True).click()
            expect(page.locator(".diff-view-unified")).to_be_visible()
            page.get_by_role("link", name="Side-by-side", exact=True).click()
            expect(page.locator(".diff-view-side-by-side")).to_be_visible()
            page.get_by_role("link", name="Compare original views", exact=True).click()
            page.locator("[data-original-compare][data-original-enhanced]").wait_for(
                state="attached"
            )
            expect(
                page.frame_locator('iframe[title="Original before page"]').get_by_text(
                    "4 GB", exact=True
                )
            ).to_be_visible()
            page.goto(f"{site.url}/demo/")
            page.get_by_role("link", name="Back to Markup Diff Review").click()
            page.get_by_role("link", name="Browse PR previews").click()
            expect(page).to_have_url(f"{site.url}/#pr-document-previews")
            table = page.get_by_role("table", name="Published pull request previews")
            expect(table).to_have_count(1)
            expect(table.get_by_role("row")).to_have_count(2)
            expect(table.get_by_role("cell", name=title, exact=True)).to_have_count(1)
            expect(table.get_by_role("img")).to_have_count(0)
            size = sum(
                len(path.read_bytes())
                for path in (root / "pr" / "7").rglob("*")
                if path.is_file()
            )
            size_mb = f"{size / 1_000_000:.2f}"
            expect(table.get_by_role("columnheader", name="Size (MB)")).to_be_visible()
            row = table.get_by_role("row").filter(has_text=title)
            expect(row.get_by_role("cell", name=size_mb, exact=True)).to_have_count(1)
            expect(page.get_by_text(f"Total: {size_mb} MB", exact=True)).to_be_visible()
            for sha in (base, head):
                commit_url = f"https://github.com/owner/repository/commit/{sha}"
                page.route(
                    commit_url, lambda route: route.fulfill(body="Commit details")
                )
                link = table.get_by_role("link", name=sha, exact=True)
                expect(link).to_have_count(1)
                link.click()
                expect(page).to_have_url(commit_url)
                page.go_back()

            url = f"{site.url}/pr/7/"
            preview_link = table.get_by_role("link", name="#7", exact=True)
            expect(preview_link).to_have_count(1)
            preview_link.click()
            expect(page).to_have_url(url)
            expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible()
            expect(page.get_by_text(base, exact=True)).to_be_visible()
            expect(page.get_by_text(head, exact=True)).to_be_visible()
            expect(page.get_by_text(later, exact=True)).to_have_count(0)
            pr_url = "https://github.com/owner/repository/pull/7"
            page.route(pr_url, lambda route: route.fulfill(body="Source pull request"))
            page.get_by_role("link", name="GitHubでPR #7を開く").click()
            expect(page).to_have_url(pr_url)
            page.go_back()
            assert page.evaluate(
                "Array.from(document.styleSheets).some(sheet => sheet.href?.endsWith('/assets/app.css'))"
            )
            page.get_by_role("link", name="guide.md.html", exact=True).click()
            page.get_by_role("link", name="統合表示", exact=True).click()
            expect(page.locator(".diff-view-unified")).to_be_visible()
            page.get_by_role("link", name="元画面比較", exact=True).click()
            page.locator("[data-original-compare][data-original-enhanced]").wait_for(
                state="attached"
            )
            old = page.frame_locator('iframe[title="変更前の元画面"]')
            new = page.frame_locator('iframe[title="変更後の元画面"]')
            expect(old.get_by_text("Base branch prerequisites.")).to_be_visible()
            expect(new.get_by_text("Fork branch procedure.")).to_be_visible()
            expect(new.get_by_role("img", name="Diagram")).to_have_js_property(
                "naturalWidth", 32
            )
            page.get_by_role("button", name="先頭", exact=True).click()
            expect(page.locator("[data-original-navigation-position]")).to_have_text(
                "1 / 1"
            )
            assert page.url.startswith(url)
            page.screenshot(
                path=evidence
                / f"adr-sc-053-adr-ui-004-pages-{browser_name}-1366x900.png"
            )
        finally:
            server.shutdown()
            worker.join(timeout=5)
