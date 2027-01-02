"""ビルド済み配布物の日本語差分表示と英語UIをブラウザーで確認する。"""

from pathlib import Path
from typing import Protocol

import pytest
from playwright.sync_api import Browser, Page, expect


class _LiveServer(Protocol):
    """配布実行ファイルが起動したローカルWeb UIの接続先である。"""

    url: str


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-055")
def test_adr_sc_055_packaged_japanese_inline_highlighting(
    page: Page, packaged_japanese_server: _LiveServer, tmp_path: Path
) -> None:
    """ADR-SC-055: 配布物で語句強調を有効にして標準表示へ戻す。

    Args:
        page: 操作に使うChromiumのページ。
        packaged_japanese_server: 配布実行ファイルの待受URL。
        tmp_path: 合成HTMLとコメントDBの保存先。
    """
    for side, term, qualifier in (
        ("old", "利用者", ""),
        ("new", "使用者", "非"),
    ):
        site = tmp_path / side
        site.mkdir()
        (site / "guide.html").write_text(
            '<html lang="ja"><head><meta charset="utf-8"></head>'
            '<body><article class="doc">'
            f"<h2>通知</h2><p>{term}に作業を通知する。</p>"
            f"<h2>公開範囲</h2><p>{qualifier}公開情報を確認する。</p>"
            "</article></body></html>",
            encoding="utf-8",
        )

    page.goto(packaged_japanese_server.url)
    page.get_by_label("変更前サイト").fill(str(tmp_path / "old"))
    page.get_by_label("変更後サイト").fill(str(tmp_path / "new"))
    page.get_by_label("コメントDB").fill(str(tmp_path / "review.sqlite3"))
    page.get_by_label("担当者").fill("Packaged E2E")
    page.get_by_role("button", name="比較").click()
    guide = page.get_by_role("link", name="guide.html", exact=True)
    standard = page.get_by_role("link", name="日本語の差分強調（β） OFF")
    beta = page.get_by_role("link", name="日本語の差分強調（β） ON")
    additions = page.locator(".inline-diff-added")
    expect(guide).to_be_visible(timeout=30_000)
    guide.click()
    expect(additions).to_have_text(["使", "非"])

    page.get_by_role("link", name="ページ一覧", exact=True).click()
    standard.click()
    expect(beta).to_be_visible()
    guide.click()
    expect(additions).to_have_text(["使用者", "非"])
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    expect(new_frame.locator('[data-adr-inline-diff-status="added"]')).to_have_text(
        ["使用者", "非"]
    )
    detail_link = page.get_by_role("link", name="差分詳細", exact=True)
    if not detail_link.is_visible():
        # macOSの配布物は起動前に保存されていた集中モードを引き継ぐ。
        page.get_by_role("button", name="その他", exact=True).click()
    detail_link.click()
    beta.click()
    expect(additions).to_have_text(["使", "非"])
    expect(standard).to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-057")
def test_adr_sc_057_packaged_loads_english_catalog(
    browser: Browser,
    packaged_japanese_server: _LiveServer,
) -> None:
    """ADR-SC-057: 配布物のWeb UIでbrowserから英語カタログを読み込む。

    Args:
        browser: 英国英語のコンテキストを作るChromium。
        packaged_japanese_server: 配布実行ファイルの待受URL。
    """
    context = browser.new_context(
        locale="en-GB", viewport={"width": 390, "height": 900}
    )
    try:
        page = context.new_page()
        page.goto(packaged_japanese_server.url)
        expect(page.locator("html")).to_have_attribute("lang", "en")
        page.get_by_role("link", name="Settings", exact=True).click()
        expect(
            page.get_by_role("button", name="Save settings", exact=True)
        ).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    finally:
        context.close()
