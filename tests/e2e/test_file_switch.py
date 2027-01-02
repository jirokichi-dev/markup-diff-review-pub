"""差分詳細・元画面比較のファイル切り替えをWeb UIと展開済みZIPで検証する。"""

from collections.abc import Callable
from pathlib import Path
import re
from typing import Protocol
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import pytest
from playwright.sync_api import Locator, Page, expect


class _LiveServer(Protocol):
    """接続中のローカルサーバーを表すfixtureの型契約。"""

    url: str


def _start_comparison(page: Page, live_server: _LiveServer, tmp_path: Path) -> None:
    """pageでlive_serverを開き、tmp_pathに作った複数ページを比較する。"""
    for side, change in (("old", "変更前"), ("new", "更新後")):
        site = tmp_path / side
        documents = {
            "guide/task.html": f"<h1>ガイド</h1><p>説明の{change}。</p>"
            f"<h2>手順</h2><p>設定の{change}。</p>",
            "reference/task.html": f"<h1>リファレンス</h1><p>確認の{change}。</p>",
            "guide/stable.html": "<h1>変更なし</h1><p>同一の内容。</p>",
        }
        if side == "old":
            documents["guide/legacy.html"] = "<h1>旧手順</h1><p>削除される文書。</p>"
        else:
            documents["guide/new.html"] = "<h1>新手順</h1><p>追加された文書。</p>"
        for path, body in documents.items():
            destination = site / path
            destination.parent.mkdir(exist_ok=True, parents=True)
            destination.write_text(
                f"<!doctype html><meta charset=utf-8><article class=doc>{body}</article>",
                encoding="utf-8",
            )
    page.emulate_media(reduced_motion="reduce")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(tmp_path / "old"))
    page.get_by_label("変更後サイト").fill(str(tmp_path / "new"))
    page.get_by_label("コメントDB").fill(str(tmp_path / "review.sqlite3"))
    page.get_by_role("button", name="比較", exact=True).click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(timeout=30000)


def _open_picker(page: Page, *, in_menu: bool = False) -> Locator:
    """pageの直接ボタンまたはin_menuで指定した「その他」から候補を開く。"""
    scope: Page | Locator = page
    if in_menu:
        page.get_by_role("button", name="その他", exact=True).click()
        scope = page.get_by_role("dialog", name="その他", exact=True)
    scope.get_by_role("button", name="ファイルを切り替え", exact=True).click()
    picker = page.get_by_role("dialog", name="ファイルを切り替え", exact=True)
    expect(picker.get_by_role("searchbox")).to_be_focused()
    return picker


def _capture_picker(page: Page, screen: str, state: str) -> None:
    """pageから画面ID screenと状態stateの合成データによる証跡を保存する。"""
    screenshots = Path("test-results/e2e/screenshots")
    screenshots.mkdir(parents=True, exist_ok=True)
    viewport = page.viewport_size
    assert viewport is not None
    page.screenshot(
        path=screenshots
        / f"adr-sc-056-{screen}-{state}-chromium-{viewport['width']}x{viewport['height']}.png"
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-056")
@pytest.mark.screen("ADR-UI-003")
@pytest.mark.screen("ADR-UI-004")
def test_adr_sc_056_switches_files_inside_the_active_review_screen(
    page: Page, live_server: _LiveServer, tmp_path: Path
) -> None:
    """ADR-SC-056: pageで検索、表示・選択位置、未保存コメント、集中モードを確認する。"""
    _start_comparison(page, live_server, tmp_path)
    page.get_by_role("checkbox", name="added", exact=True).uncheck()
    page.get_by_role("checkbox", name="deleted", exact=True).uncheck()
    page.get_by_role("button", name="適用", exact=True).click()
    page.get_by_role("link", name="guide/task.html", exact=True).click()
    page.get_by_role("link", name="統合表示", exact=True).click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    page.goto(page.url + "&japanese_inline=beta&heading_anchor_detection=on")
    expect(
        page.get_by_role("heading", name="guide/task.html", exact=True)
    ).to_be_visible()
    page.get_by_role("button", name="先頭の差分", exact=True).click()
    page.get_by_role("button", name="次の差分", exact=True).click()
    expect(page).to_have_url(re.compile(r"#diff-target-2$"))

    picker = _open_picker(page)
    expect(picker.get_by_text("guide/task.html", exact=True)).to_be_visible()
    expect(
        picker.get_by_role("list", name="移動先ファイル").get_by_role("link")
    ).to_have_count(1)
    search = picker.get_by_role("searchbox")
    search.fill("NOT-FOUND")
    expect(picker.get_by_text("一致するファイルはない。")).to_be_visible()
    search.fill("REFERENCE/TASK")
    expect(picker.get_by_role("link", name="reference/task.html")).to_have_count(1)
    _capture_picker(page, "adr-ui-003", "file-switch")
    search.press("Escape")
    opener = page.get_by_role("button", name="ファイルを切り替え", exact=True)
    expect(opener).to_be_focused()

    page.locator("[data-diff-comments-toggle]").first.click()
    draft = page.get_by_placeholder("コメント", exact=True).filter(visible=True)
    draft.fill("入力途中のコメント")
    picker = _open_picker(page)
    picker.get_by_role("searchbox").press("Enter")
    confirmation = page.get_by_role("dialog", name="未保存のコメントがある")
    confirmation.get_by_role("button", name="キャンセル", exact=True).click()
    expect(draft).to_have_value("入力途中のコメント")
    expect(page).to_have_url(re.compile(r"#diff-target-2$"))

    _open_picker(page).get_by_role("searchbox").press("Enter")
    confirmation.get_by_role("button", name="破棄して切り替え", exact=True).click()
    expect(
        page.get_by_role("heading", name="reference/task.html", exact=True)
    ).to_be_visible()
    target = urlsplit(page.url)
    params = parse_qs(target.query)
    assert params["status"] == ["modified"]
    assert params["display_mode"] == ["unified"]
    assert params["japanese_inline"] == ["beta"]
    assert "heading_anchor_detection" not in params
    assert not target.fragment
    page.go_back()
    expect(
        page.get_by_role("heading", name="guide/task.html", exact=True)
    ).to_be_visible()
    expect(page).to_have_url(re.compile(r"#diff-target-2$"))
    if not draft.is_visible():
        page.locator("[data-diff-comments-toggle]").first.click()
    expect(draft).to_have_value("")
    draft.fill("保存したコメント")
    draft.locator("xpath=ancestor::form").get_by_role(
        "button", name="保存", exact=True
    ).click()
    saved_comment = page.get_by_text("保存したコメント", exact=True).filter(
        visible=True
    )
    expect(saved_comment).to_have_count(1)
    page.get_by_role("button", name="編集", exact=True).click()
    edit = page.get_by_role("textbox", name="コメント本文", exact=True)
    edit.fill("未保存の本文変更")
    _open_picker(page).get_by_role("searchbox").press("Enter")
    confirmation.get_by_role("button", name="キャンセル", exact=True).click()
    expect(edit).to_have_value("未保存の本文変更")
    page.get_by_role("button", name="キャンセル", exact=True).click()

    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(
        page.get_by_role("heading", name="元画面比較: guide/task.html", exact=True)
    ).to_be_visible()
    picker = _open_picker(page)
    expect(picker.get_by_role("link", name="reference/task.html")).to_have_count(1)
    picker.get_by_role("button", name="閉じる", exact=True).click()
    page.get_by_role("button", name="変更理由・コメントを表示する").click()
    page.get_by_role("button", name="集中モード", exact=True).click()
    page.set_viewport_size({"width": 760, "height": 900})
    picker = _open_picker(page, in_menu=True)
    _capture_picker(page, "adr-ui-004", "focus-file-switch")
    picker.get_by_role("searchbox").press("Escape")
    expect(page.get_by_role("dialog", name="その他", exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.get_by_role("group", name="集中モードの操作")).to_be_visible()
    _open_picker(page, in_menu=True).get_by_role("searchbox").press("Enter")
    expect(page.get_by_role("group", name="集中モードの操作")).to_be_visible()
    expect(page.get_by_text("選択中:", exact=True)).to_have_count(1)
    target = urlsplit(page.url)
    assert target.path == "/page/original-compare"
    assert parse_qs(target.query)["page_path"] == ["reference/task.html"]
    assert parse_qs(target.query)["review_info"] == ["visible"]
    assert target.fragment == ""
    expect(page.locator("[data-original-navigation-position]")).to_contain_text(
        "未選択 /"
    )
    page.get_by_role("button", name="集中モードを終了").click()
    expect(
        page.get_by_role("button", name="ファイルを切り替え", exact=True)
    ).to_have_count(0)
    expect(
        _open_picker(page, in_menu=True).get_by_role("link", name="guide/task.html")
    ).to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-056")
def test_adr_sc_056_switches_files_in_an_extracted_review_zip(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-056: ZIPを取得・展開し、file URL上の両比較画面を検証する。"""
    _start_comparison(page, live_server, tmp_path)
    zip_path = tmp_path / "review.zip"
    export_readonly_review_package(page, zip_path)
    extracted = tmp_path / "extracted"
    with ZipFile(zip_path) as archive:
        archive.extractall(extracted)

    network: list[str] = []
    page.on(
        "request",
        lambda request: (
            network.append(request.url)
            if request.url.startswith(("http:", "https:"))
            else None
        ),
    )
    page.goto((extracted / "index.html").as_uri())
    page.get_by_role("link", name="guide/task.html", exact=True).click()
    page.get_by_role("link", name="統合表示", exact=True).click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    picker = _open_picker(page)
    expect(picker.get_by_role("link", name="guide/stable.html")).to_be_visible()
    picker.get_by_role("link", name="guide/new.html").click()
    expect(
        page.get_by_role("heading", name="guide/new.html", exact=True)
    ).to_be_visible()
    expect(page).to_have_url(re.compile(r"-unified\.html$"))
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(page.get_by_text("変更前のページは存在しない。", exact=True)).to_be_visible()
    page.get_by_role("button", name="集中モード", exact=True).click()
    _open_picker(page, in_menu=True).get_by_role(
        "link", name="guide/legacy.html"
    ).click()
    expect(page.get_by_text("変更後のページは存在しない。", exact=True)).to_be_visible()
    expect(page.get_by_role("group", name="集中モードの操作")).to_be_visible()
    assert parse_qs(urlsplit(page.url).query)["original_mode"] == ["focus"]
    page.get_by_role("button", name="集中モードを終了").click()
    page.get_by_role("link", name="差分詳細", exact=True).click()
    expect(
        page.get_by_role("heading", name="guide/legacy.html", exact=True)
    ).to_be_visible()
    assert urlsplit(page.url).path.endswith("-unified.html")
    assert network == []
