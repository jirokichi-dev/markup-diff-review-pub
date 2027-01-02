"""展開した編集可能ZIPからコメントを保存・返却し、出力元へ取り込む。"""

from pathlib import Path
import json
from typing import Protocol
from zipfile import ZipFile

import pytest
from playwright.sync_api import Browser, Page, Request, expect
from markup_diff_review.repository import CommentRepository


class _LiveServer(Protocol):
    """実際のローカルWeb UIを表すfixture。"""

    url: str


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-059")
@pytest.mark.screen("ADR-UI-006")
def test_adr_sc_059_editable_zip_roundtrip(
    page: Page, browser: Browser, live_server: _LiveServer, tmp_path: Path
) -> None:
    """ADR-SC-059: 編集可能ZIPの実画面・JSON・取込後のDBをブラウザで確認する。"""
    for side, value in (("old", "30"), ("new", "60")):
        root = tmp_path / side
        root.mkdir()
        for name in ("alpha", "beta"):
            (root / f"{name}.html").write_text(
                f'<!doctype html><article class="doc"><h1>{name}</h1><p>待機時間{value}秒</p></article>',
                encoding="utf-8",
            )
    db_path = tmp_path / "review.sqlite3"
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(tmp_path / "old"))
    page.get_by_label("変更後サイト").fill(str(tmp_path / "new"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_role("button", name="比較", exact=True).click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(timeout=30000)
    index_url = page.url
    page.get_by_role("link", name="alpha.html", exact=True).click()
    page.get_by_role("button", name="コメント (0)", exact=True).click()
    page.get_by_role("textbox", name="コメント本文").fill("出力前のコメント")
    page.get_by_role("button", name="保存", exact=True).click()
    expect(
        page.get_by_text("出力前のコメント", exact=True).filter(visible=True)
    ).to_be_visible()
    page.get_by_role("link", name="ページ一覧", exact=True).click()
    index_url = page.url
    export_form = page.locator("form.review-package-export")
    expect(export_form.get_by_role("button")).to_have_count(1)
    with page.expect_download() as result:
        export_form.get_by_role("button", name="レビューZIPを出力", exact=True).click()
    archive_path = tmp_path / "editable.zip"
    result.value.save_as(archive_path)
    extracted = tmp_path / "extracted"
    with ZipFile(archive_path) as archive:
        assert json.loads(archive.read("manifest.json"))["format_version"] == "2.0"
        archive.extractall(extracted)
    network: list[str] = []

    def record_request(request: Request) -> None:
        """requestがHTTP(S)なら件数を記録する。"""
        if request.url.startswith(("http://", "https://")):
            network.append(request.url)

    page.on("request", record_request)
    offline_url = (extracted / "index.html").as_uri()
    page.goto(offline_url)
    expect(page.get_by_role("heading", name="編集可能レビュー")).to_be_visible()
    expect(page.get_by_role("button", name="コメントJSONを保存")).to_be_enabled()
    page.get_by_role("link", name="alpha.html", exact=True).click()
    expect(page.get_by_role("button", name="コメントJSONを保存")).to_be_enabled()
    page.get_by_label("投稿者名").fill("Offline Reviewer")
    page.get_by_role("button", name="コメント (1)", exact=True).click()
    page.get_by_role("button", name="編集", exact=True).click()
    page.get_by_role("textbox", name="コメント本文").filter(visible=True).fill(
        "出力後に編集"
    )
    page.get_by_role("button", name="保存", exact=True).click()
    expect(
        page.get_by_text("出力後に編集", exact=True).filter(visible=True)
    ).to_be_visible()
    if browser.browser_type.name == "chromium":
        screenshots = Path("test-results/e2e/screenshots")
        screenshots.mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=screenshots
            / "adr-sc-059-adr-ui-006-editable-comments-chromium-1366x900.png"
        )
    page.get_by_role("button", name="コメントを書く").click()
    payload = '<img src=x onerror="window.bad=true"> 日本語'
    page.get_by_role("textbox", name="コメント本文").filter(visible=True).fill(payload)
    page.get_by_role("button", name="コメントを保存", exact=True).click()
    expect(page.get_by_role("button", name="コメント (2)", exact=True)).to_have_count(1)
    expect(page.get_by_role("button", name="コメント (2)", exact=True)).to_be_visible()
    expect(page.locator(".diff-navigation-marker-text").first).to_contain_text("（2）")
    expect(page.get_by_text(payload, exact=True).filter(visible=True)).to_be_visible()
    assert page.locator(".comment-list img").count() == 0
    page.get_by_role("link", name="統合表示", exact=True).click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    expect(page.get_by_role("button", name="コメント (2)", exact=True)).to_be_visible()
    page.get_by_role("button", name="コメント (2)", exact=True).click()
    expect(
        page.get_by_text("出力後に編集", exact=True).filter(visible=True)
    ).to_be_visible()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(page.get_by_role("button", name="コメントJSONを保存")).to_be_enabled()
    page.get_by_role("button", name="変更理由・コメントを表示する").click()
    page.get_by_role("button", name="先頭", exact=True).click()
    expect(page.get_by_role("heading", name="コメント (2)")).to_be_visible()
    expect(
        page.get_by_text("出力後に編集", exact=True).filter(visible=True)
    ).to_be_visible()
    page.get_by_role("textbox", name="コメント本文").filter(visible=True).fill(
        "元画面から追加"
    )
    page.get_by_role("button", name="コメントを保存", exact=True).click()
    expect(page.get_by_role("heading", name="コメント (3)")).to_be_visible()
    original_comment = page.locator("[data-comment-item]").filter(
        has_text="元画面から追加"
    )
    original_comment.get_by_role("button", name="編集", exact=True).click()
    original_comment.get_by_role("textbox", name="コメント本文").fill("元画面から編集")
    original_comment.get_by_role("button", name="保存", exact=True).click()
    expect(
        page.get_by_text("元画面から編集", exact=True).filter(visible=True)
    ).to_be_visible()
    page.get_by_role("link", name="ページ一覧", exact=True).click()
    expect(page.get_by_text("2 pages / 2 diffs / 3 comments")).to_be_visible()
    page.get_by_role("link", name="beta.html", exact=True).click()
    expect(page.get_by_role("button", name="コメントJSONを保存")).to_be_enabled()
    page.get_by_role("button", name="コメント (0)").click()
    page.get_by_role("textbox", name="コメント本文").filter(visible=True).fill(
        "別ページへの追加"
    )
    page.get_by_role("button", name="コメントを保存", exact=True).click()
    expect(page.get_by_role("button", name="コメント (1)")).to_be_visible()
    page.reload()
    expect(page.get_by_role("button", name="コメント (1)")).to_be_visible()
    with page.expect_download() as response_info:
        page.get_by_role("button", name="コメントJSONを保存").click()
    response_path = tmp_path / "response.json"
    response_info.value.save_as(response_path)
    assert len(json.loads(response_path.read_text())["operations"]) == 5
    with browser.new_context(
        locale="ja-JP", viewport={"width": 1366, "height": 900}
    ) as context:
        fresh = context.new_page()
        fresh.on("request", record_request)
        fresh.goto(offline_url)
        expect(fresh.get_by_text("2 pages / 2 diffs / 1 comments")).to_be_visible()
        expect(fresh.get_by_role("button", name="コメントJSONを保存")).to_be_enabled()
        fresh.get_by_label("コメントJSONを読み込む").set_input_files(response_path)
        expect(fresh.get_by_text("2 pages / 2 diffs / 4 comments")).to_be_visible()
        fresh.get_by_label("コメントJSONを読み込む").set_input_files(response_path)
        expect(fresh.get_by_text("2 pages / 2 diffs / 4 comments")).to_be_visible()
        fresh.get_by_role("link", name="alpha.html", exact=True).click()
        expect(fresh.get_by_role("button", name="コメント (3)")).to_be_visible()
        fresh.get_by_role("button", name="コメント (3)").click()
        expect(
            fresh.get_by_text(payload, exact=True).filter(visible=True)
        ).to_be_visible()
        wrong = tmp_path / "wrong-response.json"
        changed = json.loads(response_path.read_text())
        changed["comparison_id"] = "other"
        wrong.write_text(json.dumps(changed), encoding="utf-8")
        fresh.get_by_label("コメントJSONを読み込む").set_input_files(wrong)
        expect(
            fresh.get_by_role("status").filter(has_text="一致しません")
        ).to_be_visible()
        expect(fresh.get_by_role("button", name="コメント (3)")).to_be_visible()
    with browser.new_context(locale="ja-JP") as context:
        context.add_init_script(
            "Object.defineProperty(window, 'indexedDB', { get() { throw new Error('storage blocked'); } });"
        )
        fallback = context.new_page()
        fallback.on("request", record_request)
        fallback.goto(offline_url)
        expect(
            fallback.get_by_role("button", name="コメントJSONを保存")
        ).to_be_enabled()
        expect(
            fallback.get_by_role("status").filter(has_text="ブラウザに保存できない")
        ).to_be_visible()
        fallback.get_by_label("コメントJSONを読み込む").set_input_files(response_path)
        expect(fallback.get_by_text("2 pages / 2 diffs / 4 comments")).to_be_visible()
        with fallback.expect_download() as fallback_info:
            fallback.get_by_role("button", name="コメントJSONを保存").click()
        fallback_path = tmp_path / "fallback.json"
        fallback_info.value.save_as(fallback_path)
        assert json.loads(fallback_path.read_text()) == json.loads(
            response_path.read_text()
        )
    assert network == []
    page.remove_listener("request", record_request)
    page.goto(index_url)
    page.get_by_text("コメントJSONを取り込む", exact=True).click()
    page.get_by_label("コメントJSON", exact=True).set_input_files(response_path)
    page.get_by_role("button", name="取り込む", exact=True).click()
    expect(
        page.get_by_role("status").filter(has_text="適用5件、再取込0件")
    ).to_be_visible(timeout=10000)
    repository = CommentRepository(db_path)
    assert [comment.body for comment in repository.list_comments("alpha.html")] == [
        "出力後に編集",
        payload,
        "元画面から編集",
    ]
    assert [comment.body for comment in repository.list_comments("beta.html")] == [
        "別ページへの追加"
    ]
