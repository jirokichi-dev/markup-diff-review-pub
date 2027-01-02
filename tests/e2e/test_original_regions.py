"""元画面の範囲表示・差分移動とダウンロードしたZIPの契約を検証する。"""

from pathlib import Path
from collections.abc import Callable
from typing import Protocol
import zipfile

import pytest
from playwright.sync_api import Browser, FrameLocator, Locator, Page, expect


class _LiveServer(Protocol):
    """ローカルWeb UIの接続先を持つfixtureの契約である。"""

    url: str


def _document(side: str) -> str:
    """追加・削除・連続編集を分離した元文書を返す。

    Args:
        side: 変更前はold、変更後はnew。
    """
    added = (
        "<div><p>利用OSS一覧を自動生成する。</p></div>"
        "<div><p>公式リンクと確認した版を記録する。</p></div>"
        "<div><pre>uv run python bin/update_oss_inventory.py\n"
        "uv run python bin/update_oss_inventory.py --check</pre></div>"
        if side == "new"
        else ""
    )
    deleted = (
        "<div><p>旧形式の一覧を手作業で更新する。</p></div>"
        "<div><p>旧手順のリンクを確認する。</p></div>"
        "<div><pre>python old_inventory.py</pre></div>"
        if side == "old"
        else ""
    )
    phrases = (
        ("手作業で更新する", "一覧に直接記載する", "目視で確認する")
        if side == "old"
        else ("スクリプトで生成する", "metadataで管理する", "テストを実行する")
    )
    return f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
    <style>
      body {{ margin: 32px; font: 18px/1.8 sans-serif; }}
      h1, h2 {{ color: #9b3228; line-height: 1.4; }}
      h2 {{ margin: 32px 0; }} p, pre {{ margin: 24px 0; }}
      pre {{ padding: 12px; background: #f4f5f6; font-size: 13px; }}
      .tail {{ height: 600px; }}
    </style></head><body><article class="doc">
      <h1>文書を更新する</h1><p>レビュー手順を確認する。</p>
      <h2>利用OSS一覧の追加</h2>{added}
      <h2>旧手順の削除</h2>{deleted}
      <h2>更新方法の変更</h2>
      <div><p>利用OSS一覧は、{phrases[0]}。</p></div>
      <div><p>公式リンクは、{phrases[1]}。</p></div>
      <div><p>更新後は、{phrases[2]}。</p></div>
      <h2>変更のない次の節</h2><p>画面画像も確認する。</p>
      <div class="tail"></div>
    </article></body></html>"""


def _open_compare(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    document: Callable[[str], str] = _document,
    *,
    include_unchanged: bool = False,
    page_path: str = "review.html",
) -> None:
    """固定文書を比較し元画面を開く。

    Args:
        page: 操作するブラウザページ。
        live_server: ローカルWeb UI接続先。
        tmp_path: 文書とコメントDBの保存先。
        document: 比較する元HTMLを生成する関数。
        include_unchanged: 差分0件のページを状態フィルターに含めるか。
        page_path: サイトからの対象ページの相対パス。
    """
    for side in ("old", "new"):
        site = tmp_path / side
        page_file = site / page_path
        page_file.parent.mkdir(parents=True)
        html = document(side)
        # 実サイトと同じローカルCSS参照を使い、ZIPのsrcdocでも配布資産を検証する。
        if "<style>" in html:
            before, rest = html.split("<style>", 1)
            css, after = rest.split("</style>", 1)
            (page_file.parent / "site.css").write_text(css, encoding="utf-8")
            html = before + '<link rel="stylesheet" href="site.css">' + after
        page_file.write_text(html, encoding="utf-8")
    page.emulate_media(reduced_motion="reduce")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(tmp_path / "old"))
    page.get_by_label("変更後サイト").fill(str(tmp_path / "new"))
    page.get_by_label("コメントDB").fill(str(tmp_path / "review.sqlite3"))
    page.get_by_label("担当者").fill("範囲表示レビュー")
    page.get_by_role("button", name="比較", exact=True).click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(timeout=90_000)
    if include_unchanged:
        page.get_by_role("checkbox", name="unchanged", exact=True).check()
        page.get_by_role("button", name="適用", exact=True).click()
    page.get_by_role("link", name=page_path, exact=True).click()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    expect(page.locator("[data-original-compare]")).to_have_attribute(
        "data-original-enhanced", ""
    )


def _frame(page: Page, side: str) -> FrameLocator:
    """前後の元画面iframeを返す。

    Args:
        page: 元画面比較のページ。
        side: oldまたはnew。
    """
    title = "変更前の元画面" if side == "old" else "変更後の元画面"
    return page.frame_locator(f'iframe[title="{title}"]')


def _assert_regions(page: Page) -> None:
    """段落枠の不在と3ブロックを含む範囲を両側で確認する。

    Args:
        page: 通常UIまたは展開したZIPの元画面比較。
    """
    for side, status in (("old", "deleted"), ("new", "added")):
        frame = _frame(page, side)
        expect(frame.locator(".adr-original-region")).to_have_count(2)
        for state in (status, "changed"):
            region = frame.locator(f'[data-adr-region-status="{state}"]')
            expect(region).to_have_count(1)
            expect(region).to_have_attribute("data-adr-region-count", "3")
            expect(region.locator(".adr-original-region-label")).to_have_count(1)
        body = frame.locator('[data-adr-diff-status="changed"]').first
        # キーボードフォーカス用の枠だけは残すため、非フォーカス要素を確認する。
        assert body.evaluate("e => getComputedStyle(e).boxShadow") == "none"
        expect(frame.locator(".adr-original-inline-diff").first).to_be_attached()
        expect(
            frame.get_by_role("heading", name="変更のない次の節")
        ).not_to_have_attribute("data-adr-diff-status", "changed")


def _capture(page: Page, directory: Path, mode: str, state: str) -> None:
    """利用者固有パスを含まないADR-UI-004の画面証跡を保存する。

    Args:
        page: 撮影する比較画面。
        directory: e2e成果物フォルダー。
        mode: onlineまたはzip。
        state: added、deletedまたはchanged。
    """
    screenshots = directory / "screenshots"
    screenshots.mkdir(parents=True, exist_ok=True)
    viewport = page.viewport_size
    assert viewport is not None
    name = (
        f"adr-sc-049-adr-ui-004-grouped-{mode}-{state}-chromium-"
        f"{viewport['width']}x{viewport['height']}.png"
    )
    # 既存の表示切替で比較領域を広げ、帯の全範囲とコードまで画面証跡へ残す。
    toggle = page.get_by_role("button", name="変更理由・コメントを表示する")
    visible = toggle.get_attribute("aria-pressed") == "true"
    if visible:
        toggle.click()
    # コメント保存後の再読込でも、iframeの範囲描画を待ってから証跡を撮影する。
    frame = _frame(page, "old" if state == "deleted" else "new")
    expect(frame.locator(f'[data-adr-region-status="{state}"]')).to_be_visible()
    page.screenshot(path=str(screenshots / name))
    if visible:
        toggle.click()


def _single_difference_document(side: str, status: str) -> str:
    """画面外にある1件の差分、または差分0件の文書を返す。

    Args:
        side: oldまたはnew。
        status: changed、added、deleted、unchangedの比較ケース。
    """
    contents = {
        "changed": "変更前のレビュー本文" if side == "old" else "変更後のレビュー本文",
        "added": "追加したレビュー本文" if side == "new" else "",
        "deleted": "削除したレビュー本文" if side == "old" else "",
        "unchanged": "変更のないレビュー本文",
    }
    difference = f"<p>{contents[status]}</p>" if contents[status] else ""
    return f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
    <style>
      body {{ margin: 32px; font: 18px/1.8 sans-serif; }}
      .lead {{ padding-bottom: 1200px; }}
      .tail {{ padding-bottom: 1600px; }}
    </style></head><body><article class="doc">
      <h1>元画面の差分移動</h1>
      <p class="lead">変更のない前半の本文</p>
      {difference}
      <p class="tail">変更のない後半の本文</p>
    </article></body></html>"""


def _toolbar_document(side: str) -> str:
    """短い位置、長い6階層、位置変更、追加削除を12差分へ分ける。

    Args:
        side: 変更前はold、変更後はnew。
    """
    sections: list[str] = []
    for index in range(12):
        if index == 1:
            headings = "".join(
                f"<h{level}>{('階' if level % 2 == 0 else 'A') * 200}</h{level}>"
                for level in range(2, 7)
            )
        else:
            headings = f"<h2>確認項目{index + 1}</h2>"
        if index == 2:
            # 連続した複数の見出し変更を同じ差分へまとめ、両側の全位置を確認する。
            headings = f"<h2>{side}の見出し</h2><p>{side}の節本文</p>"
            headings += f"<h3>{side}の子見出し</h3>"
        content = f"<p>{side}のレビュー本文{index + 1}</p>"
        if (index == 3 and side == "old") or (index == 4 and side == "new"):
            content = ""
        sections.append(headings + content + f"<p>変更のない区切り{index + 1}</p>")
    return (
        '<!doctype html><html lang="ja"><head><meta charset="utf-8">'
        "<style>body { margin: 24px; font: 16px/1.6 sans-serif; } "
        "h1,h2,h3,h4,h5,h6 { overflow-wrap: anywhere; }</style></head>"
        '<body><article class="doc"><h1>操作位置を維持する比較</h1>'
        + "".join(sections)
        + "</article></body></html>"
    )


def _toolbar_metrics(page: Page) -> dict[str, float]:
    """操作位置と描画領域を計測し、選択内容による移動を検出する。

    Args:
        page: 通常UIまたは展開したZIPの元画面比較。
    """
    return page.evaluate("""() => {
      const toolbar = document.querySelector('.original-highlight-toolbar').getBoundingClientRect();
      const frames = document.querySelector('.original-compare-layout').getBoundingClientRect();
      const result = {height:toolbar.height, top:toolbar.top,
        frameTop:frames.top, frameHeight:frames.height};
      document.querySelectorAll('.original-toolbar-primary button').forEach((button, index) => {
        const box = button.getBoundingClientRect();
        result['buttonX' + index] = box.x;
        result['buttonY' + index] = box.y;
      });
      return result;
    }""")


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-054")
@pytest.mark.screen("ADR-UI-004")
def test_adr_sc_054_original_compare_modes_preserve_state(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-054: 標準2行と集中を往復し、比較・操作・保存状態を保つ。"""
    page.set_viewport_size({"width": 1440, "height": 900})
    _open_compare(page, live_server, tmp_path, _toolbar_document)
    comparison = page.locator("[data-original-compare]")
    topbar = comparison.locator("[data-original-topbar]")
    toolbar = comparison.locator("[data-original-toolbar]")
    frames = comparison.locator("iframe")
    position = toolbar.locator("[data-original-navigation-position]")
    enter = page.get_by_role("button", name="集中モード", exact=True)
    exit_mode = page.get_by_role("button", name="集中モードを終了")
    more = page.get_by_role("button", name="その他", exact=True)
    menu = page.get_by_role("dialog", name="その他")
    review_toggle = toolbar.get_by_role("button", name="変更理由・コメントを表示する")
    highlight = toolbar.get_by_role("button", name="差分ハイライトを表示する")
    bodies = [_frame(page, side).locator("body") for side in ("old", "new")]
    screenshots = e2e_artifact_dir / "screenshots"
    screenshots.mkdir(parents=True, exist_ok=True)

    expect(comparison).to_have_attribute("data-original-mode", "standard")
    expect(topbar.get_by_role("heading")).to_have_text("元画面比較: review.html")
    expect(topbar.get_by_text("Markup Diff Review")).to_have_count(0)
    expect(topbar.get_by_text("modified")).to_be_visible()
    expect(review_toggle).to_have_attribute("aria-pressed", "false")
    for side in ("old", "new"):
        expect(_frame(page, side).locator("html")).to_have_attribute(
            "data-adr-parent-bound", "true"
        )
    standard_top = topbar.bounding_box()
    standard_bar = toolbar.bounding_box()
    standard_body = frames.first.bounding_box()
    assert standard_top and standard_bar and standard_body
    assert abs(standard_top["height"] + standard_bar["height"] - 80) <= 4
    assert abs(standard_top["y"] + standard_top["height"] - standard_bar["y"]) < 1
    page.screenshot(
        path=str(
            screenshots / f"adr-sc-054-adr-ui-004-standard-{browser_name}-1440x900.png"
        )
    )

    initial_url = page.url
    expect(position).to_have_text("未選択 / 12")
    expect(toolbar.get_by_role("button", name="前へ", exact=True)).to_be_disabled()
    with page.expect_response("**/settings/original-compare-mode?mode=focus"):
        enter.click()
    expect(position).to_have_text("未選択 / 12")
    toolbar.get_by_role("button", name="次へ", exact=True).click()
    expect(position).to_have_text("1 / 12")
    # 保存済みの集中モードで無効なfragmentを開いても未選択となり、左右キーで移動できる。
    page.goto(f"{initial_url}#diff-target-999")
    page.reload()
    expect(comparison).to_have_attribute("data-original-mode", "focus")
    expect(position).to_have_text("未選択 / 12")
    page.keyboard.press("ArrowLeft")
    expect(position).to_have_text("未選択 / 12")
    page.keyboard.press("ArrowRight")
    expect(position).to_have_text("1 / 12")
    with page.expect_response("**/settings/original-compare-mode?mode=standard"):
        exit_mode.click()
    toolbar.get_by_role("button", name="次へ", exact=True).click()
    expect(position).to_have_text("2 / 12")
    review_toggle.click()
    comment = page.get_by_label("コメントを追加")
    comment.fill("切替時の入力を保持する")
    comment.press("f")
    comment.press("ArrowLeft")
    expect(comparison).to_have_attribute("data-original-mode", "standard")
    expect(position).to_have_text("2 / 12")
    comment.fill("切替時の入力を保持する")
    highlight.click()
    scroll_positions = []
    for offset, body in zip((130, 280), bodies, strict=True):
        scroll_positions.append(
            body.evaluate(
                """(node, y) => {
          const view = node.ownerDocument.defaultView;
          node.dataset.testFrame = 'same';
          view.scrollTo({top: y, behavior: 'instant'});
          return view.scrollY;
        }""",
                offset,
            )
        )
    assert scroll_positions == [130, 280]
    with page.expect_response("**/settings/original-compare-mode?mode=focus") as saved:
        enter.click()
    assert saved.value.status == 204
    expect(comparison).to_have_attribute("data-original-mode", "focus")
    expect(topbar).to_be_hidden()
    expect(exit_mode).to_be_focused()
    expect(comment).to_have_value("切替時の入力を保持する")
    expect(position).to_have_text("2 / 12")
    expect(highlight).to_have_attribute("aria-pressed", "false")
    for body, offset in zip(bodies, scroll_positions, strict=True):
        expect(body).to_have_attribute("data-test-frame", "same")
        assert body.evaluate("node => node.ownerDocument.defaultView.scrollY") == offset

    review_toggle.click()
    focused_body = frames.first.bounding_box()
    assert focused_body and focused_body["height"] > standard_body["height"]
    assert (
        comparison.locator(".original-comparison-viewport").evaluate(
            "node => node.getBoundingClientRect().top"
        )
        == 0
    )
    expect(page.get_by_role("heading", name="変更前")).to_be_visible()
    expect(page.get_by_role("heading", name="変更後")).to_be_visible()
    page.screenshot(
        path=str(
            screenshots / f"adr-sc-054-adr-ui-004-focus-{browser_name}-1440x900.png"
        )
    )

    more.click()
    expect(menu).to_be_visible()
    for name in ("差分詳細", "ページ一覧", "OSSライセンス"):
        expect(menu.get_by_role("link", name=name, exact=True)).to_be_visible()
    expect(menu.get_by_text("review.html", exact=True)).to_be_visible()
    menu.get_by_role("button", name="選択位置の詳細").click()
    expect(page.get_by_role("dialog", name="選択位置の詳細")).to_be_visible()
    page.keyboard.press("Escape")
    expect(menu).to_be_visible()
    page.keyboard.press("Escape")
    expect(more).to_be_focused()
    # WebKitのmacOS既定ではOption+Tabでボタンを含む全操作を巡回する。
    page.keyboard.press("Alt+Tab" if browser_name == "webkit" else "Tab")
    expect(exit_mode).to_be_focused()
    expect(comparison).to_have_attribute("data-original-mode", "focus")

    with page.expect_popup() as popup:
        page.get_by_role("link", name="別タブで開く").first.click()
    expect(
        popup.value.get_by_role("heading", name="操作位置を維持する比較")
    ).to_be_visible()
    popup.value.close()

    page.locator("body").dispatch_event("keydown", {"key": "f", "isComposing": True})
    page.locator("body").dispatch_event("keydown", {"key": "f", "ctrlKey": True})
    expect(comparison).to_have_attribute("data-original-mode", "focus")
    highlight.click()
    highlight.focus()
    page.keyboard.press("ArrowRight")
    expect(position).to_have_text("3 / 12")
    expect(highlight).to_be_focused()
    page.keyboard.press("ArrowLeft")
    expect(position).to_have_text("2 / 12")
    if browser_name == "chromium":
        target = _frame(page, "new").locator('[data-adr-diff-target="2"]').first
        target.press("ArrowRight")
        expect(position).to_have_text("3 / 12")
        page.keyboard.press("ArrowLeft")
        expect(position).to_have_text("2 / 12")
    review_toggle.click()
    expect(comment).to_have_value("切替時の入力を保持する")
    page.get_by_role("button", name="コメントを保存").click()
    expect(comparison).to_have_attribute("data-original-mode", "focus")
    saved_comment = page.locator(".original-comment", has_text="切替時の入力を保持する")
    expect(saved_comment).to_be_visible()
    saved_comment.get_by_role("button", name="編集").click()
    edit_body = saved_comment.get_by_role("textbox")
    edit_body.fill("編集途中の本文")
    edit_body.press("ArrowLeft")
    expect(position).to_have_text("2 / 12")
    exit_mode.click()
    expect(edit_body).to_have_value("編集途中の本文")
    expect(enter).to_be_focused()
    saved_comment.get_by_role("button", name="キャンセル").click()

    with page.expect_response(
        "**/settings/original-compare-mode?mode=focus"
    ) as saved_again:
        page.keyboard.press("f")
    assert saved_again.value.ok
    page.reload()
    expect(comparison).to_have_attribute("data-original-mode", "focus")
    expect(position).to_have_text("2 / 12")
    with page.expect_response("**/settings/original-compare-mode?mode=standard"):
        page.keyboard.press("Escape")
    expect(comparison).to_have_attribute("data-original-mode", "standard")
    expect(position).to_have_text("2 / 12")

    # 保存に失敗しても、現在の画面は操作・終了できる。
    page.route(
        "**/settings/original-compare-mode?*", lambda route: route.fulfill(status=503)
    )
    enter.click()
    expect(comparison.locator("[data-original-mode-status]")).to_have_text(
        "元画面比較の表示モードを保存できなかった。"
    )
    exit_mode.click()
    expect(comparison).to_have_attribute("data-original-mode", "standard")
    enter.click()
    more.click()
    menu.get_by_role("link", name="ページ一覧", exact=True).click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-054")
@pytest.mark.screen("ADR-UI-004")
def test_adr_sc_054_original_compare_modes_work_offline(
    page: Page,
    browser: Browser,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-054: 展開済みZIPの集中状態・タッチ配置と末尾の表示を確認する。"""
    page_path = "/".join(["長いサンプル階層" * 6] * 3 + ["review.html"])
    _open_compare(page, live_server, tmp_path, _toolbar_document, page_path=page_path)
    page.get_by_role("link", name="ページ一覧", exact=True).click()
    archive_path = tmp_path / "focus-review.zip"
    export_readonly_review_package(page, archive_path)
    exported = tmp_path / "exported"
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(exported)

    context = browser.new_context(
        has_touch=True, viewport={"width": 1180, "height": 820}
    )
    try:
        offline_page = context.new_page()
        offline_page.emulate_media(reduced_motion="reduce")
        requests: list[str] = []
        offline_page.on(
            "request",
            lambda request: (
                requests.append(request.url) if request.url.startswith("http") else None
            ),
        )
        offline_page.goto((exported / "index.html").as_uri())
        offline_page.get_by_role("link", name=page_path, exact=True).click()
        offline_page.get_by_role("link", name="元画面比較", exact=True).click()
        offline_page.locator(
            "[data-original-compare][data-original-enhanced]"
        ).wait_for(state="attached")
        comparison = offline_page.locator("[data-original-compare]")
        topbar = comparison.locator("[data-original-topbar]")
        toolbar = comparison.locator("[data-original-toolbar]")
        enter = offline_page.get_by_role("button", name="集中モード", exact=True)
        exit_mode = offline_page.get_by_role("button", name="集中モードを終了")
        more = offline_page.get_by_role("button", name="その他", exact=True)
        position = toolbar.locator("[data-original-navigation-position]")
        frames = comparison.locator("iframe")
        expect(comparison).to_have_attribute("data-original-mode", "standard")
        expect(topbar.get_by_role("heading")).to_have_attribute("title", page_path)
        expect(offline_page.locator("form")).to_have_count(0)
        for width, height in ((1180, 820), (820, 1180)):
            offline_page.set_viewport_size({"width": width, "height": height})
            assert offline_page.evaluate(
                "document.documentElement.scrollWidth === window.innerWidth"
            )
            assert comparison.locator(".original-comparison-viewport").evaluate(
                "viewport => viewport.scrollWidth === viewport.clientWidth"
            )
            standard = frames.first.bounding_box()
            standard_top = topbar.bounding_box()
            standard_bar = toolbar.bounding_box()
            assert standard and standard_top and standard_bar
            assert standard_top["height"] + standard_bar["height"] == 96
            assert standard_bar["y"] == standard_top["y"] + standard_top["height"]
            enter.click()
            expect(topbar).to_be_hidden()
            assert "original_mode=focus" in offline_page.url
            focus = frames.first.bounding_box()
            assert focus and focus["height"] > standard["height"]
            for button in toolbar.get_by_role("button").all():
                box = button.bounding_box()
                assert box and box["width"] >= 44 and box["height"] >= 44
            more.click()
            menu = offline_page.get_by_role("dialog", name="その他")
            expect(menu.get_by_text(page_path, exact=True)).to_be_visible()
            menu.get_by_role("link", name="差分詳細", exact=True).click()
            offline_page.get_by_role("link", name="元画面比較", exact=True).click()
            offline_page.locator(
                "[data-original-compare][data-original-enhanced]"
            ).wait_for(state="attached")
            expect(comparison).to_have_attribute("data-original-mode", "focus")
            exit_mode.click()
            expect(comparison).to_have_attribute("data-original-mode", "standard")

        enter.click()
        expect(position).to_have_text("未選択 / 12")
        for index in range(1, 13):
            toolbar.get_by_role("button", name="次へ", exact=True).click()
            expect(position).to_have_text(f"{index} / 12")
        expect(toolbar.get_by_role("button", name="次へ", exact=True)).to_be_disabled()
        bar = toolbar.bounding_box()
        assert bar
        for side in ("old", "new"):
            body = _frame(offline_page, side).locator("body")
            last = _frame(offline_page, side).get_by_text("変更のない区切り12")
            body.evaluate(
                "node => node.ownerDocument.defaultView.scrollTo(0, node.scrollHeight)"
            )
            last_box = last.bounding_box()
            assert last_box and last_box["y"] + last_box["height"] < bar["y"]
            expect(body.locator(".adr-original-scroll-end")).to_have_count(1)
        offline_page.reload()
        expect(comparison).to_have_attribute("data-original-mode", "focus")
        expect(position).to_have_text("12 / 12")
        screenshots = e2e_artifact_dir / "screenshots"
        screenshots.mkdir(parents=True, exist_ok=True)
        expect(_frame(offline_page, "old").locator("html")).to_have_attribute(
            "data-adr-parent-bound", "true"
        )
        offline_page.screenshot(
            path=str(
                screenshots
                / f"adr-sc-054-adr-ui-004-focus-zip-{browser_name}-820x1180.png"
            )
        )
        assert requests == []
    finally:
        context.close()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-045")
@pytest.mark.screen("ADR-UI-004")
@pytest.mark.parametrize("width", [1366, 760])
def test_adr_sc_045_keeps_original_toolbar_stable_online_and_in_zip(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
    width: int,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-045: 長い選択位置と桁数変更でも操作群と描画領域を固定する。

    Args:
        page: 操作するChromiumページ。
        live_server: 通常Web UIの接続先。
        tmp_path: 固定文書とZIPの一時保存先。
        e2e_artifact_dir: 画面証跡の保存先。
        browser_name: 証跡へ記録するブラウザー名。
        width: 1366または760の表示幅。
    """
    page.set_viewport_size({"width": width, "height": 900})
    _open_compare(page, live_server, tmp_path, _toolbar_document)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    external_requests: list[str] = []
    screenshots = e2e_artifact_dir / "screenshots"
    screenshots.mkdir(parents=True, exist_ok=True)
    for mode in ("online", "zip"):
        if mode == "zip":
            page.get_by_role("link", name="ページ一覧", exact=True).click()
            archive_path = tmp_path / "toolbar.zip"
            export_readonly_review_package(page, archive_path)
            exported = tmp_path / "toolbar-exported"
            with zipfile.ZipFile(archive_path) as archive:
                archive.extractall(exported)
            page.on(
                "request",
                lambda request: (
                    external_requests.append(request.url)
                    if request.url.startswith("http")
                    else None
                ),
            )
            page.goto((exported / "index.html").as_uri())
            page.get_by_role("link", name="review.html", exact=True).click()
            page.get_by_role("link", name="元画面比較", exact=True).click()
            page.locator("[data-original-compare][data-original-enhanced]").wait_for(
                state="attached"
            )
            expect(page.locator("form")).to_have_count(0)

        position = page.locator("[data-original-navigation-position]")
        first = page.get_by_role("button", name="先頭", exact=True)
        next_button = page.get_by_role("button", name="次へ", exact=True)
        location_open = page.get_by_role("button", name="選択位置の詳細")
        dialog = page.get_by_role("dialog", name="選択位置の詳細")
        toggle = page.get_by_role("button", name="変更理由・コメントを表示する")
        review_panel = page.locator("[data-original-review-info]")
        reason_panel = page.get_by_role("complementary", name="変更理由")
        comments_panel = page.get_by_role("region", name="コメント (0)")
        comparison_viewport = page.locator(".original-comparison-viewport")
        # file URLでも操作ハンドラの初期化完了を待ち、クリックの取りこぼしを防ぐ。
        expect(page.locator("[data-original-compare]")).to_have_attribute(
            "data-original-enhanced", ""
        )
        expect(position).to_contain_text("未選択 /")
        total = int(position.inner_text().split("/")[1])
        assert total >= 10
        expect(toggle).to_have_attribute("aria-pressed", "false")
        expect(review_panel).to_be_hidden()
        toggle.click()
        expect(toggle).to_have_attribute("aria-pressed", "true")
        expect(review_panel).to_be_visible()
        initial_metrics = _toolbar_metrics(page)
        first.click()
        expect(position).to_have_text(f"1 / {total}")
        first_metrics = _toolbar_metrics(page)
        assert all(
            abs(first_metrics[key] - value) < 1
            for key, value in initial_metrics.items()
        )
        if mode == "online":
            page.get_by_label("コメントを追加").fill("入力途中のコメントを保持する")

        visible_height = 0.0
        for hidden in (False, True):
            if hidden:
                toggle.click()
                expect(toggle).to_have_attribute("aria-pressed", "false")
                expect(review_panel).to_be_hidden()
            first.click()
            expect(position).to_have_text(f"1 / {total}")
            baseline = _toolbar_metrics(page)
            if not hidden:
                visible_height = baseline["frameHeight"]
                review_box = review_panel.bounding_box()
                assert review_box is not None
                assert review_box["height"] <= 168
                assert visible_height > 900 / 2
                page.screenshot(
                    path=str(
                        screenshots
                        / f"adr-sc-045-adr-ui-004-compact-review-{mode}-{browser_name}-{width}x900.png"
                    )
                )
            else:
                assert baseline["frameHeight"] > visible_height + 120
            labels: list[str] = []
            for index in range(1, total + 1):
                if index > 1:
                    next_button.click()
                expect(position).to_have_text(f"{index} / {total}")
                metrics = _toolbar_metrics(page)
                assert all(
                    abs(metrics[key] - value) < 1 for key, value in baseline.items()
                )
                label = page.locator("[data-original-navigation-location]").inner_text()
                labels.append(label)
                assert label in (location_open.get_attribute("aria-label") or "")
                if index not in (2, 3):
                    continue
                # EnterとEscapeの標準操作でも開閉後の親画面と操作位置を維持する。
                location_open.focus()
                location_open.press("Enter")
                expect(dialog).to_be_visible()
                expect(dialog).to_contain_text("review.html")
                if index == 2:
                    expect(dialog).to_contain_text("階" * 200)
                    expect(dialog).to_contain_text("A" * 200)
                ranges = dialog.locator("details.diff-location-range")
                if ranges.count():
                    ranges.first.locator("summary").focus()
                    ranges.first.locator("summary").press("Enter")
                    expect(ranges.first.locator("ol")).to_be_visible()
                if (
                    dialog.locator(".diff-location-technical").get_attribute("open")
                    is None
                ):
                    dialog.get_by_text("差分ID", exact=True).press("Enter")
                expect(dialog.locator("[data-original-navigation-id]")).to_be_visible()
                if hidden and index == 2:
                    page.screenshot(
                        path=str(
                            screenshots
                            / f"adr-sc-045-adr-ui-004-location-dialog-{mode}-{browser_name}-{width}x900.png"
                        )
                    )
                page.keyboard.press("Escape")
                expect(dialog).not_to_be_visible()
                expect(location_open).to_be_focused()
                assert _toolbar_metrics(page) == metrics
                location_open.click()
                # ポインターは操作バーに留め、下のiframeのホバー選択を避ける。
                dialog.get_by_role("button", name="閉じる", exact=True).press("Enter")
                expect(location_open).to_be_focused()
                if hidden and index == 2:
                    page.screenshot(
                        path=str(
                            screenshots
                            / f"adr-sc-045-adr-ui-004-long-location-{mode}-{browser_name}-{width}x900.png"
                        )
                    )
            assert len(set(labels)) >= 10
            assert page.evaluate(
                "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
            )

        # ハイライトの切替と画面の高さ変更でも操作位置を保持し、残り高さを配分する。
        baseline = _toolbar_metrics(page)
        highlight = page.get_by_role("button", name="差分ハイライトを表示する")
        highlight.click()
        assert _toolbar_metrics(page) == baseline
        highlight.click()
        page.set_viewport_size({"width": width, "height": 1000})
        assert _toolbar_metrics(page)["frameHeight"] > baseline["frameHeight"] + 90
        page.set_viewport_size({"width": width, "height": 900})
        assert _toolbar_metrics(page) == baseline
        if mode == "online":
            toggle.click()
            expect(page.get_by_label("コメントを追加")).to_have_value(
                "入力途中のコメントを保持する"
            )
            toggle.click()
        page.reload()
        expect(position).to_have_text(f"{total} / {total}")
        expect(toggle).to_have_attribute("aria-pressed", "false")
        page.get_by_role("link", name="差分詳細", exact=True).click()
        page.get_by_role("link", name="元画面比較", exact=True).click()
        page.locator("[data-original-compare][data-original-enhanced]").wait_for(
            state="attached"
        )
        expect(position).to_have_text(f"{total} / {total}")
        expect(toggle).to_have_attribute("aria-pressed", "false")
        # lazy iframeの本文が描画されてから、白紙ではない比較証跡を保存する。
        expect(
            _frame(page, "old").get_by_role("heading", name="操作位置を維持する比較")
        ).to_be_visible()
        page.screenshot(
            path=str(
                screenshots
                / f"adr-sc-045-adr-ui-004-stable-toolbar-{mode}-{browser_name}-{width}x900.png"
            )
        )
        toggle.click()
        page.reload()
        expect(toggle).to_have_attribute("aria-pressed", "true")
        page.get_by_role("link", name="差分詳細", exact=True).click()
        page.get_by_role("link", name="元画面比較", exact=True).click()
        page.locator("[data-original-compare][data-original-enhanced]").wait_for(
            state="attached"
        )
        expect(toggle).to_have_attribute("aria-pressed", "true")
        expect(review_panel).to_be_visible()
        expect(position).to_have_text(f"{total} / {total}")
        first.click()
        next_button.click()
        page.set_viewport_size({"width": width, "height": 650})
        compact_review_box = review_panel.bounding_box()
        assert compact_review_box is not None
        assert 120 <= compact_review_box["height"] < 168
        assert _toolbar_metrics(page)["frameHeight"] >= 360
        reason_panel.press("End")
        page.wait_for_function(
            '() => document.querySelector("[data-original-reason-panel]").scrollTop > 0'
        )
        if width == 760:
            comments_box = comments_panel.bounding_box()
            assert comments_box is not None
            assert comments_box["x"] + comments_box["width"] <= width
            comparison_viewport.evaluate("viewport => { viewport.scrollLeft = 400; }")
            assert comparison_viewport.evaluate("viewport => viewport.scrollLeft") > 0
            assert comments_panel.bounding_box() == comments_box
            page.set_viewport_size({"width": 390, "height": 350})
            comparison_viewport.scroll_into_view_if_needed()
            expect(comparison_viewport).to_be_in_viewport()
        # ZIPも同じ1366x900または760x900から検証を始める。
        page.set_viewport_size({"width": width, "height": 900})
    assert external_requests == []
    assert errors == []


def _assert_target_at_scroll_margin(target: Locator) -> None:
    """差分要素または位置ガイドの先頭と上端余白が一致することを確認する。

    Args:
        target: iframe内の実在差分要素または欠落側のガイド。
    """
    metrics = target.evaluate("""e => ({
      top: e.getBoundingClientRect().top,
      margin: parseFloat(e.ownerDocument.defaultView.getComputedStyle(e).scrollMarginTop)
    })""")
    assert abs(metrics["top"] - metrics["margin"]) < 1


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-032")
@pytest.mark.screen("ADR-UI-004")
@pytest.mark.parametrize("status", ["changed", "added", "deleted", "unchanged"])
def test_adr_sc_032_revisits_single_original_difference_online_and_in_zip(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    status: str,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-032: 差分1件の先頭移動・再移動と0件の無効状態を両経路で確認する。

    Args:
        page: 操作するChromiumページ。
        live_server: 通常Web UIの接続先。
        tmp_path: 比較文書と展開するZIPの保存先。
        e2e_artifact_dir: 画面証跡の保存先。
        status: 変更、追加、削除、または差分0件のケース。
    """
    page.set_viewport_size({"width": 760, "height": 900})
    _open_compare(
        page,
        live_server,
        tmp_path,
        lambda side: _single_difference_document(side, status),
        include_unchanged=status == "unchanged",
    )
    requests: list[str] = []
    for mode in ("online", "zip"):
        if mode == "zip":
            page.get_by_role("link", name="ページ一覧", exact=True).click()
            archive_path = tmp_path / "review.zip"
            export_readonly_review_package(page, archive_path)
            exported = tmp_path / "exported"
            with zipfile.ZipFile(archive_path) as archive:
                archive.extractall(exported)
            page.on(
                "request",
                lambda r: requests.append(r.url) if r.url.startswith("http") else None,
            )
            page.goto((exported / "index.html").as_uri())
            page.get_by_role("link", name="review.html", exact=True).click()
            page.get_by_role("link", name="元画面比較", exact=True).click()
            page.locator("[data-original-compare][data-original-enhanced]").wait_for(
                state="attached"
            )
            expect(page.locator("form")).to_have_count(0)

        first = page.get_by_role("button", name="先頭", exact=True)
        next_button = page.get_by_role("button", name="次へ", exact=True)
        expect(page.get_by_role("button", name="前へ", exact=True)).to_be_disabled()
        if status == "unchanged":
            expect(next_button).to_be_disabled()
            # live通知はJS実行後にだけ設定されるため、静的HTMLだけの確認にしない。
            expect(page.locator("[data-original-navigation-live]")).to_have_text(
                "表示対象の差分はない。"
            )
            expect(first).to_be_disabled()
            expect(page.get_by_role("button", name="選択位置の詳細")).to_be_disabled()
            expect(page.locator("[data-original-navigation-position]")).to_have_text(
                "0 / 0"
            )
            page.get_by_role("button", name="集中モード", exact=True).click()
            for name in ("先頭", "前へ", "次へ"):
                expect(
                    page.get_by_role("button", name=name, exact=True)
                ).to_be_disabled()
            page.get_by_role("button", name="集中モードを終了").click()
            if mode == "zip":
                review_toggle = page.get_by_role(
                    "button", name="変更理由・コメントを表示する"
                )
                review_toggle.click()
                page.get_by_role("link", name="差分詳細", exact=True).click()
                page.get_by_role("link", name="元画面比較", exact=True).click()
                page.locator(
                    "[data-original-compare][data-original-enhanced]"
                ).wait_for(state="attached")
                expect(review_toggle).to_have_attribute("aria-pressed", "true")
            continue

        expect(first).to_be_enabled()
        expect(next_button).to_be_enabled()
        expect(page.get_by_role("button", name="選択位置の詳細")).to_be_disabled()
        expect(page.locator("[data-original-navigation-position]")).to_have_text(
            "未選択 / 1"
        )
        targets = [
            _frame(page, side).locator('[data-adr-diff-target="1"]').first
            for side in ("old", "new")
        ]
        for side, target in zip(("old", "new"), targets, strict=True):
            expect(target).to_be_attached()
            # CSS適用前の座標やブラウザーの復帰位置を初期状態と混同しない。
            expect(_frame(page, side).locator("html")).to_have_attribute(
                "data-adr-parent-bound", "true"
            )
            expect(_frame(page, side).locator(".lead")).to_have_css(
                "padding-bottom", "1200px"
            )
            target.evaluate("""e => e.ownerDocument.defaultView.scrollTo({
              top: 0, behavior: 'instant'
            })""")
            metrics = target.evaluate("""e => ({
              top: e.getBoundingClientRect().top,
              height: e.ownerDocument.defaultView.innerHeight
            })""")
            assert metrics["top"] > metrics["height"]
            expect(target).not_to_have_attribute("data-adr-diff-selected", "true")
        parent_scroll = page.evaluate("window.scrollY")
        for attempt in range(2):
            if attempt:
                # 初期選択と同じ番号のまま、両iframeを手動で先頭へ戻す。
                for target in targets:
                    target.evaluate("""e => e.ownerDocument.defaultView.scrollTo({
                      top: 0, behavior: 'instant'
                    })""")
            (first if attempt else next_button).click()
            expect(next_button).to_be_disabled()
            expect(page.get_by_role("button", name="選択位置の詳細")).to_be_enabled()
            for target in targets:
                _assert_target_at_scroll_margin(target)
                expect(target).to_have_attribute("data-adr-diff-selected", "true")
            expect(targets[0] if status == "deleted" else targets[1]).to_be_focused()
            assert page.evaluate("window.scrollY") == parent_scroll
            assert page.url.endswith("#diff-target-1")
            expect(first).to_be_enabled()

        if status == "changed":
            screenshots = e2e_artifact_dir / "screenshots"
            screenshots.mkdir(parents=True, exist_ok=True)
            page.screenshot(
                path=str(
                    screenshots
                    / f"adr-sc-032-adr-ui-004-single-diff-{mode}-chromium-760x900.png"
                )
            )
        page.get_by_role("button", name="集中モード", exact=True).click()
        first.click()
        for target in targets:
            _assert_target_at_scroll_margin(target)
        expect(page.locator("[data-original-navigation-position]")).to_have_text(
            "1 / 1"
        )
        expect(page.get_by_role("button", name="次へ", exact=True)).to_be_disabled()
        page.get_by_role("button", name="集中モードを終了").click()
    assert requests == []


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-049")
@pytest.mark.screen("ADR-UI-004")
def test_adr_sc_049_groups_original_regions_online_and_in_downloaded_zip(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-049: 連続差分の範囲、操作、ZIPのJS実行後表示を確認する。"""
    _open_compare(page, live_server, tmp_path)
    _assert_regions(page)
    expect(page.locator("[data-original-navigation-position]")).to_have_text(
        "未選択 / 3"
    )
    page.get_by_role("button", name="次へ", exact=True).click()
    page.get_by_role("button", name="変更理由・コメントを表示する").click()
    page.get_by_label("コメントを追加", exact=True).fill("範囲単位の確認コメント")
    page.get_by_role("button", name="コメントを保存").click()
    expect(page.get_by_text("範囲単位の確認コメント", exact=True).first).to_be_visible()
    # 再読込後のiframeへ接続してから、先頭選択中の再移動も確認する。
    _assert_regions(page)
    page.get_by_role("button", name="先頭", exact=True).click()
    for state in ("added", "deleted", "changed"):
        if state != "added":
            page.get_by_role("button", name="次へ", exact=True).click()
        _capture(page, e2e_artifact_dir, "online", state)
    changed = _frame(page, "new").locator('[data-adr-diff-status="changed"]').nth(1)
    changed.press("Enter")
    expect(page.locator("[data-original-navigation-position]")).to_have_text("3 / 3")
    page.set_viewport_size({"width": 760, "height": 900})
    _capture(page, e2e_artifact_dir, "online", "changed")
    page.set_viewport_size({"width": 1366, "height": 900})
    page.get_by_role("link", name="ページ一覧", exact=True).click()
    archive_path = tmp_path / "review.zip"
    export_readonly_review_package(page, archive_path)
    exported = tmp_path / "exported"
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(exported)
    requests: list[str] = []
    page.on(
        "request",
        lambda r: requests.append(r.url) if r.url.startswith("http") else None,
    )
    page.goto((exported / "index.html").as_uri())
    page.get_by_role("link", name="review.html", exact=True).click()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    _assert_regions(page)
    page.get_by_role("button", name="変更理由・コメントを表示する").click()
    page.get_by_role("button", name="次へ", exact=True).click()
    expect(page.get_by_text("範囲単位の確認コメント", exact=True)).to_be_visible()
    expect(page.locator("form")).to_have_count(0)
    page.get_by_role("button", name="先頭", exact=True).click()
    for state in ("added", "deleted", "changed"):
        if state != "added":
            page.get_by_role("button", name="次へ", exact=True).click()
        frame = _frame(page, "old" if state == "deleted" else "new")
        selected = frame.locator('[data-adr-region-selected="true"]')
        expect(selected).to_have_count(1)
        expect(selected.locator(".adr-original-region-selected-label")).to_be_visible()
        _capture(page, e2e_artifact_dir, "zip", state)
    toggle = page.get_by_role("button", name="差分ハイライトを表示する")
    toggle.click()
    expect(_frame(page, "new").locator(".adr-original-region-layer")).to_be_hidden()
    toggle.click()
    expect(_frame(page, "new").locator(".adr-original-region-layer")).to_be_visible()
    page.get_by_role("link", name="この差分の詳細を開く").click()
    assert page.url.endswith("#diff-target-3")
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(page.locator("[data-original-navigation-position]")).to_have_text("3 / 3")
    assert requests == []


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-049")
def test_adr_sc_049_splits_unrelated_content_and_structural_boundaries(
    page: Page, live_server: _LiveServer, tmp_path: Path
) -> None:
    """ADR-SC-049: 中間本文・構造境界を巻き込まず、位置変化へ追従する。"""
    _open_compare(page, live_server, tmp_path)
    frame = _frame(page, "new")
    region = frame.locator('[data-adr-region-status="added"]')
    expect(region).to_have_attribute("data-adr-region-count", "3")
    # 実際の表示位置の変化を発生させ、ResizeObserver経由の再配置を検証する。
    first = frame.locator('[data-adr-diff-status="added"]').first
    first.evaluate("e => e.parentElement.style.paddingTop = '80px'")
    page.evaluate("""async () => {
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    }""")
    metrics = region.evaluate("""e => {
      const source = e.ownerDocument.querySelector('[data-adr-diff-status="added"]');
      return [e.getBoundingClientRect().top, source.getBoundingClientRect().top];
    }""")
    assert abs(metrics[0] - metrics[1]) < 1
    first.evaluate("""e => {
      const p = e.ownerDocument.createElement('p');
      p.textContent = '変更のない中間本文';
      e.parentElement.after(p);
    }""")
    expect(region).to_have_count(2)
    expect(region.nth(0)).to_have_attribute("data-adr-region-count", "1")
    expect(region.nth(1)).to_have_attribute("data-adr-region-count", "2")
    # 同じIDでもリスト内外の構造境界を跨いで結合しない。
    frame.locator('[data-adr-diff-status="added"]').nth(1).evaluate("""e => {
      const list = e.ownerDocument.createElement('ul');
      const li = e.ownerDocument.createElement('li');
      e.parentElement.replaceWith(list); list.append(li); li.append(e);
    }""")
    page.set_viewport_size({"width": 1200, "height": 900})
    expect(region).to_have_count(3)
    # ラベルを置けない余白でも、強制配色では状態を帯の形から判別できる。
    page.emulate_media(forced_colors="active")
    assert region.first.evaluate("e => getComputedStyle(e).borderLeftStyle") == "solid"
    changed_region = frame.locator('[data-adr-region-status="changed"]')
    assert (
        changed_region.evaluate("e => getComputedStyle(e).borderLeftStyle") == "double"
    )
    removed = _frame(page, "old").locator('[data-adr-region-status="deleted"]')
    assert removed.evaluate("e => getComputedStyle(e).borderLeftStyle") == "dashed"


def _structural_document(side: str) -> str:
    """子リストと連続する2表を含む変更文書を返す。

    Args:
        side: oldまたはnew。
    """
    text = "従来の方法" if side == "old" else "更新した方法"
    return f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
    <style>body {{ margin:32px; font:18px/1.8 sans-serif; }}
    table {{ margin:32px 0; border-collapse:collapse; }}
    td {{ padding:12px; border:1px solid #ccc; }}</style>
    </head><body><article class="doc"><h1>構造境界の確認</h1>
    <ul><li>{text}<div class="ulist"><ul><li>変更のない子項目</li></ul></div></li></ul>
    <p>表を確認する。</p>
    <table><tbody><tr><td>{text}の表A</td><td>固定値</td></tr></tbody></table>
    <table><tbody><tr><td>{text}の表B</td><td>固定値</td></tr></tbody></table>
    </article></body></html>"""


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-049")
def test_adr_sc_049_preserves_nested_lists_and_separate_tables(
    page: Page, live_server: _LiveServer, tmp_path: Path
) -> None:
    """ADR-SC-049: 親項目の範囲から子項目を外し、別表の範囲を分ける。"""
    _open_compare(page, live_server, tmp_path, _structural_document)
    for side in ("old", "new"):
        frame = _frame(page, side)
        expect(frame.locator(".adr-original-region")).to_have_count(3)
        parent = frame.locator('li[data-adr-diff-status="changed"]')
        bounds = parent.evaluate("""e => {
          const index = e.dataset.adrDiffTarget;
          const region = e.ownerDocument.querySelector(`[data-adr-region-target="${index}"]`);
          return [region.getBoundingClientRect().bottom, e.querySelector('ul').getBoundingClientRect().top];
        }""")
        assert abs(bounds[0] - bounds[1]) < 1
        expect(frame.get_by_text("変更のない子項目", exact=True)).not_to_have_attribute(
            "data-adr-diff-status", "changed"
        )
        expect(frame.locator("table")).to_have_count(2)
        expect(frame.locator("td")).to_have_count(4)
        expect(frame.locator('[data-adr-table-cell-status="changed"]')).to_have_count(2)
