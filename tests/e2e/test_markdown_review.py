"""Markdownの通常レビューとfile URLの閲覧専用ZIPを検証する。"""

from collections.abc import Callable
from pathlib import Path
import subprocess
from typing import Protocol
import zipfile

from playwright.sync_api import Page, expect
import pytest


class ServerAddress(Protocol):
    """ローカルe2eサーバーのURL契約を表す。"""

    url: str


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-047")
@pytest.mark.screen("ADR-UI-003")
def test_adr_sc_047_e2e_reviews_markdown_and_exported_zip(
    page: Page,
    live_server: ServerAddress,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-047: Markdownのコメント・元画面・ZIPのJS操作を実ブラウザで確認する。

    Args:
        page: Chromiumページ。
        live_server: 共通のローカルWebサービス。
        tmp_path: 文書リポジトリとZIPの一時配置先。
        e2e_artifact_dir: スクリーンショット配置先。
        browser_name: 証跡名へ含めるブラウザ名。
    """
    repository = tmp_path / "markdown"
    repository.mkdir()
    _git(repository, "init")
    _git(repository, "config", "user.name", "Markdown Reviewer")
    _git(repository, "config", "user.email", "markdown@example.com")
    source = repository / "guide.md"
    before = "# Guide\n\n- [ ] Task\n\nOld paragraph.\n\nNormal wording.\n\n|Column|\n|---|\n|Old value|\n"
    source.write_text(before, encoding="utf-8")
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "before")
    source.write_text(
        before.replace("[ ]", "[x]")
        .replace("Old", "New")
        .replace("Normal wording.", "~~Normal wording.~~"),
        encoding="utf-8",
    )
    page.goto(live_server.url)
    page.get_by_role("radio", name="Git管理の文書").check()
    page.get_by_label("文書ファイル").fill(str(source))
    page.get_by_label("コメントDB").fill(str(tmp_path / "comments.sqlite3"))
    page.get_by_label("担当者").fill("Markdown Reviewer")
    page.get_by_role("button", name="比較", exact=True).click()
    # Git比較はWindows VM上で30秒を超えて進行中の場合がある。
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(timeout=90_000)
    page.get_by_role("link", name="guide.md.html", exact=True).click()
    expect(
        page.get_by_role("heading", name="guide.md.html", exact=True)
    ).to_be_visible()
    expect(page.get_by_text("[x] Task", exact=True)).to_be_visible()
    expect(page.get_by_text("[ ] Task", exact=True)).to_be_visible()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    expect(old_frame.get_by_role("checkbox")).not_to_be_checked()
    expect(new_frame.get_by_role("checkbox")).to_be_checked()
    expect(new_frame.get_by_text("New paragraph.", exact=True)).to_be_visible()
    expect(page.locator("[data-original-compare]")).to_have_attribute(
        "data-original-enhanced", ""
    )
    page.get_by_role("button", name="変更理由・コメントを表示する").click()
    page.get_by_role("button", name="次へ", exact=True).click()
    page.get_by_label("コメントを追加").fill("Markdown review comment")
    page.get_by_role("button", name="コメントを保存").click()
    expect(
        page.locator(".comment-body", has_text="Markdown review comment")
    ).to_be_visible()
    page.get_by_role("link", name="この差分の詳細を開く").click()
    page.locator("#diff-target-1 [data-diff-comments-toggle]").click()
    expect(
        page.locator(".comment-body", has_text="Markdown review comment")
    ).to_be_visible()
    screenshots = e2e_artifact_dir / "screenshots"
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(
            screenshots
            / f"adr-sc-047-adr-ui-003-markdown-review-{browser_name}-1366x900.png"
        )
    )
    page.get_by_role("link", name="ページ一覧", exact=True).click()
    archive_path = tmp_path / "review.zip"
    export_readonly_review_package(page, archive_path)
    extracted = tmp_path / "exported"
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(extracted)
    requests: list[str] = []

    def record_request(url: str) -> None:
        """オフライン表示時の外部HTTP通信を記録する。

        Args:
            url: ブラウザが要求したURL。
        """
        if url.startswith(("http://", "https://")):
            requests.append(url)

    page.on("request", lambda request: record_request(request.url))
    page.goto((extracted / "index.html").as_uri())
    expect(page.get_by_role("heading", name="閲覧専用レビュー")).to_be_visible()
    page.get_by_role("link", name="guide.md.html", exact=True).click()
    expect(page.get_by_text("[x] Task", exact=True)).to_be_visible()
    page.locator("[data-diff-comments-toggle]").first.click()
    expect(
        page.get_by_text("Markdown Reviewer: Markdown review comment")
    ).to_be_visible()
    page.get_by_role("button", name="次の差分", exact=True).click()
    expect(page.locator("[data-diff-navigation-position]")).to_contain_text("1 /")
    page.get_by_role("link", name="統合表示", exact=True).click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(
        page.frame_locator('iframe[title="変更後の元画面"]').get_by_role(
            "img", name="完了", exact=True
        )
    ).to_be_visible()
    assert requests == []


def _git(repository: Path, *arguments: str) -> None:
    """外部接続なしでテスト用Gitリポジトリを操作する。

    Args:
        repository: テストリポジトリのルート。
        arguments: Gitコマンド引数。
    """
    subprocess.run(
        ["git", "-C", str(repository), *arguments], check=True, capture_output=True
    )
