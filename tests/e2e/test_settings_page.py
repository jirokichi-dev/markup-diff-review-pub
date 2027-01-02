"""設定画面往復と展開済みZIPへの検出設定反映を検証する。"""

from collections.abc import Callable
from pathlib import Path
from typing import Protocol
import json
import zipfile

from playwright.sync_api import Page, expect
import pytest

# 他の比較E2Eと同じ上限で、非同期処理の完了を待つ。
COMPARISON_JOB_COMPLETION_TIMEOUT_MS = 30_000


class LocalServer(Protocol):
    """e2e fixtureから渡されるローカルサーバーのURL契約である。"""

    url: str


def capture(page: Page, directory: Path, screen: str, state: str, browser: str) -> None:
    """pageをdirectoryへ、screen・state・browserとviewport付きで保存する。"""
    viewport = page.viewport_size
    assert viewport is not None
    destination = directory / "screenshots"
    destination.mkdir(exist_ok=True, parents=True)
    page.screenshot(
        path=str(
            destination
            / f"adr-sc-051-{screen}-{state}-{browser}-{viewport['width']}x{viewport['height']}.png"
        ),
        full_page=True,
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-051")
@pytest.mark.screen("ADR-UI-001")
@pytest.mark.screen("ADR-UI-008")
def test_adr_sc_051_e2e_settings_navigation_and_persistence(
    page: Page, live_server: LocalServer, e2e_artifact_dir: Path, browser_name: str
) -> None:
    """ADR-SC-051: 比較前の入力・形式4通り・保存と狭い画面を確認する。"""
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill("sample/example01/old-site")
    page.get_by_label("変更後サイト").fill("sample/example01/new-site")
    # 比較後の表示もOS標準の区切り文字となる相対パスで検証する。
    db_path = e2e_artifact_dir / "adr-sc-051-navigation.sqlite3"
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("Settings Reviewer")
    capture(page, e2e_artifact_dir, "adr-ui-001", "settings-entry", browser_name)
    # 方式を送信前に切り替えてから両形式をOFFにしても、HTML比較へ戻れる。
    page.get_by_role("radio", name="Git管理の文書を比較", exact=True).check()
    page.get_by_label("文書ファイル").fill("docs/guide.md")
    page.get_by_role("link", name="設定", exact=True).click()
    expect(page.get_by_role("heading", name="設定", exact=True)).to_be_visible()
    expect(page.get_by_role("switch", name="HTML", exact=True)).to_be_checked()
    expect(page.get_by_role("switch", name="HTML", exact=True)).to_be_disabled()
    # 保存前の各選択状態を撮影し、既定値へ戻してから既存の設定テストを続ける。
    language = page.get_by_label("表示言語", exact=True)
    expect(language.locator("option")).to_have_text(
        ["ブラウザの言語に従う", "日本語", "English"]
    )
    expect(language).to_have_value("auto")
    capture(page, e2e_artifact_dir, "adr-ui-008", "settings-defaults", browser_name)
    for value, state in (("ja", "language-japanese"), ("en", "language-english")):
        language.select_option(value)
        expect(language).to_have_value(value)
        capture(page, e2e_artifact_dir, "adr-ui-008", state, browser_name)
    language.select_option("auto")
    for adoc, md in ((True, False), (False, True), (False, False), (True, True)):
        page.get_by_role("switch", name="AsciiDoc", exact=True).set_checked(adoc)
        page.get_by_role("switch", name="Markdown", exact=True).set_checked(md)
        page.get_by_role("button", name="設定を保存", exact=True).click()
        expect(page.get_by_role("status")).to_contain_text("設定を保存した")
        page.reload()
        expect(page.get_by_role("switch", name="AsciiDoc", exact=True)).to_be_checked(
            checked=adoc
        )
        expect(page.get_by_role("switch", name="Markdown", exact=True)).to_be_checked(
            checked=md
        )
        if not adoc and not md:
            capture(page, e2e_artifact_dir, "adr-ui-008", "formats-off", browser_name)
            page.get_by_role("link", name="← レビュー対象へ戻る").click()
            expect(page.get_by_label("変更前サイト")).to_have_value(
                "sample/example01/old-site"
            )
            expect(page.get_by_label("担当者")).to_have_value("Settings Reviewer")
            expect(page.get_by_role("radio", name="Git管理の文書を比較")).to_have_count(
                0
            )
            expect(page.get_by_role("button", name="比較", exact=True)).to_be_enabled()
            capture(page, e2e_artifact_dir, "adr-ui-001", "html-only", browser_name)
            expect(page.locator('input[name="comparison_mode"]')).to_have_value(
                "generated_sites"
            )
            page.get_by_role("button", name="比較", exact=True).click()
            expect(
                page.get_by_role("heading", name="ページ一覧", exact=True)
            ).to_be_visible(timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS)
            page.get_by_role("link", name="設定", exact=True).click()
    # 保存せずに戻った選択値が、全体設定として残らないことも確認する。
    page.get_by_role("switch", name="Markdown", exact=True).uncheck()
    page.get_by_role("link", name="← レビュー対象へ戻る").click()
    expect(page.get_by_label("コメントDB")).to_have_value(str(db_path))
    page.get_by_role("link", name="設定", exact=True).click()
    expect(page.get_by_role("switch", name="Markdown", exact=True)).to_be_checked()
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    capture(page, e2e_artifact_dir, "adr-ui-008", "settings-narrow", browser_name)


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-051")
@pytest.mark.screen("ADR-UI-002")
@pytest.mark.screen("ADR-UI-008")
def test_adr_sc_051_e2e_reclassifies_existing_result_and_export(
    page: Page,
    live_server: LocalServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-051: 既存結果・フィルター・コメント・ZIPを同じ全体設定へ揃える。"""
    root = e2e_artifact_dir / "adr-sc-051-sites"
    for side, number, body, href in (
        ("old", "1.", "変更前の説明", "old.html"),
        ("new", "2.", "変更後の説明", "new.html"),
    ):
        directory = root / side
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in {
            "numbers.html": f'<h2 id="guide">{number} 設定方法</h2>',
            "content.html": f"<h2>本文</h2><p>{body}</p>",
            "links.html": f'<p><a href="{href}">参考資料</a></p>',
        }.items():
            (directory / name).write_text(
                f'<article class="doc">{content}</article>', encoding="utf-8"
            )
    db_path = e2e_artifact_dir / "adr-sc-051-result.sqlite3"
    db_path.unlink(missing_ok=True)
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(root / "old"))
    page.get_by_label("変更後サイト").fill(str(root / "new"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("Settings Reviewer")
    page.get_by_role("button", name="比較", exact=True).click()
    expect(page.get_by_role("heading", name="ページ一覧", exact=True)).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    page.get_by_role("link", name="content.html", exact=True).click()
    original_id = page.locator("[data-diff-target]").first.get_attribute("data-diff-id")
    page.locator("[data-diff-comments-toggle]").first.click()
    page.get_by_placeholder("コメント", exact=True).first.fill(
        "全体設定を変えても保持するコメント"
    )
    page.get_by_role("button", name="保存", exact=True).first.click()
    expect(page.locator(".comment-body")).to_contain_text(
        "全体設定を変えても保持するコメント"
    )
    page.get_by_role("link", name="ページ一覧", exact=True).click()
    page.get_by_label("added", exact=True).uncheck()
    page.get_by_role("button", name="適用", exact=True).click()
    page.get_by_role("link", name="設定", exact=True).click()
    page.get_by_label("章・節番号", exact=True).select_option("on")
    page.get_by_label("リンク先・属性", exact=True).select_option("off")
    page.get_by_role("switch", name="AsciiDoc", exact=True).uncheck()
    page.get_by_role("button", name="設定を保存", exact=True).click()
    capture(page, e2e_artifact_dir, "adr-ui-008", "settings-saved", browser_name)
    page.get_by_role("link", name="← レビュー対象へ戻る").click()
    expect(page.get_by_label("added", exact=True)).not_to_be_checked()
    expect(page.get_by_role("link", name="numbers.html", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="links.html", exact=True)).to_have_count(0)
    expect(page.locator(".global-settings-summary")).to_contain_text("番号：検出")
    capture(
        page, e2e_artifact_dir, "adr-ui-002", "global-settings-summary", browser_name
    )
    # 同じ戻り先を再表示しても再分類結果とフィルターを維持する。
    page.reload()
    expect(page.get_by_role("link", name="numbers.html", exact=True)).to_be_visible()
    archive = root / "review.zip"
    export_readonly_review_package(page, archive)
    extracted = root / "package"
    with zipfile.ZipFile(archive) as package:
        metadata = json.loads(package.read("manifest.json"))
        assert (
            metadata["comparison"]["review_settings"]["detect_heading_number_changes"]
            is True
        )
        package.extractall(extracted)
    page.goto((extracted / "index.html").resolve().as_uri())
    page.get_by_role("link", name="numbers.html", exact=True).click()
    expect(page.locator("[data-diff-target]")).to_have_count(1)
    page.get_by_role("link", name="ページ一覧", exact=True).click()
    page.get_by_role("link", name="content.html", exact=True).click()
    expect(page.locator(".comment-body")).to_contain_text(
        "全体設定を変えても保持するコメント"
    )
    assert (
        page.locator("[data-diff-target]").first.get_attribute("data-diff-id")
        == original_id
    )
    expect(page.get_by_role("button", name="設定を保存", exact=True)).to_have_count(0)
    page.get_by_role("link", name="統合表示", exact=True).click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    expect(page.locator(".comment-body")).to_contain_text(
        "全体設定を変えても保持するコメント"
    )
