"""章・節番号の検出設定をWeb UIと展開済み閲覧専用ZIPで検証する。"""

from collections.abc import Callable
import json
from pathlib import Path
from typing import Protocol
import zipfile

import pytest
from playwright.sync_api import Page, expect


class _LiveServer(Protocol):
    """ローカルWeb UIのURLを提供するfixtureの契約を表す。"""

    url: str


def _capture_narrow_settings(page: Page, screenshot_path: Path) -> None:
    """説明の下に選択欄を配置し、狭い画面内へ収まることを確認する。

    Args:
        page: 設定領域を開いたブラウザページ。
        screenshot_path: 390px幅の設定領域の証跡保存先。
    """
    page.set_viewport_size({"width": 390, "height": 844})
    try:
        panel = page.locator(".detection-settings-panel")
        if panel.count() == 0:
            panel = page.locator(".settings-card").filter(
                has=page.get_by_role("heading", name="差分検出設定", exact=True)
            )
        metrics = panel.evaluate("""panel => ({
            right: panel.getBoundingClientRect().right,
            viewport: window.innerWidth,
            overflow: panel.scrollWidth - panel.clientWidth,
            rows: [...panel.querySelectorAll('.detection-setting-row')].map(row => ({
                descriptionBottom: row.querySelector('.detection-setting-description').getBoundingClientRect().bottom,
                selectTop: row.querySelector('select').getBoundingClientRect().top,
                selectWidth: row.querySelector('select').getBoundingClientRect().width,
                rowWidth: row.getBoundingClientRect().width
            }))
        })""")
        assert metrics["right"] <= metrics["viewport"]
        assert metrics["overflow"] <= 1
        assert len(metrics["rows"]) == 3
        for row in metrics["rows"]:
            assert row["selectTop"] > row["descriptionBottom"]
            assert abs(row["selectWidth"] - row["rowWidth"]) <= 1
        panel.screenshot(path=str(screenshot_path))
    finally:
        page.set_viewport_size({"width": 1366, "height": 900})


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-050")
@pytest.mark.screen("ADR-UI-002")
@pytest.mark.screen("ADR-UI-003")
@pytest.mark.screen("ADR-UI-008")
def test_adr_sc_050_e2e_number_settings_and_review_zip(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-050: 全階層の番号無視、設定の配置・維持とZIPの操作を確認する。

    Args:
        page: 検証用のブラウザページ。
        live_server: ローカルWeb UIの接続情報。
        tmp_path: 入力サイト、DBとZIP展開用の一時ディレクトリ。
        e2e_artifact_dir: 画面証跡の保存先。
        browser_name: 画面証跡に含めるブラウザ名。
    """
    old_site, new_site = tmp_path / "old-site", tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    for root, offset in ((old_site, 0), (new_site, 1)):
        headings = "".join(
            f'<h{level} id="level-{level}">{level + offset}.1 共通見出し{level}</h{level}><p>本文境界{level}</p>'
            for level in range(1, 7)
        )
        root.joinpath("numbers.html").write_text(
            f'<article class="doc">{headings}</article>', encoding="utf-8"
        )
    old_site.joinpath("mixed.html").write_text(
        '<article class="doc"><h2>3.2 設定方法</h2></article>', encoding="utf-8"
    )
    new_site.joinpath("mixed.html").write_text(
        '<article class="doc"><h2>4.2 初期設定</h2></article>', encoding="utf-8"
    )
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(tmp_path / "review.sqlite3"))
    page.get_by_role("button", name="比較", exact=True).click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(timeout=90_000)
    panel = page.locator(".detection-settings-panel")
    summary = page.locator(".detection-settings-summary")
    global_summary = page.locator(".global-settings-summary")
    expect(global_summary).to_contain_text("番号：無視")
    expect(page.get_by_role("link", name="numbers.html", exact=True)).to_have_count(0)
    page.get_by_role("link", name="設定を開く", exact=True).click()
    expect(page.get_by_label("章・節番号", exact=True)).to_have_value("off")
    screenshot_dir = e2e_artifact_dir / "screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    page.locator(".settings-card").filter(
        has=page.get_by_role("heading", name="差分検出設定", exact=True)
    ).screenshot(
        path=str(
            screenshot_dir
            / f"adr-sc-050-adr-ui-008-heading-number-settings-{browser_name}-1366x900.png"
        )
    )
    _capture_narrow_settings(
        page,
        screenshot_dir
        / f"adr-sc-050-adr-ui-008-number-settings-{browser_name}-390x844.png",
    )
    # 初期無視から明示的に検出を保存すると、再読み込み後も番号を検出する。
    page.get_by_label("章・節番号", exact=True).select_option("on")
    page.get_by_role("button", name="設定を保存", exact=True).click()
    page.get_by_role("link", name="← レビュー対象へ戻る").click()
    page.reload()
    expect(global_summary).to_contain_text("番号：検出")
    page.get_by_role("link", name="numbers.html", exact=True).click()
    numbers_url = page.url
    expect(page.locator(".detail-meta")).to_contain_text("6 diffs")
    summary.click()
    page.get_by_role("combobox", name="章・節番号", exact=True).select_option("off")
    page.get_by_role("button", name="このページに適用").click()
    expect(page.locator(".detail-meta")).to_contain_text("0 diffs")
    expect(
        page.get_by_text("現在の検出設定ではレビュー対象の差分はない。", exact=False)
    ).to_be_visible()
    expect(panel).not_to_have_attribute("open", "")
    expect(summary).to_contain_text("番号：無視")
    page.reload()
    summary.click()
    expect(page.get_by_role("combobox", name="章・節番号", exact=True)).to_have_value(
        "off"
    )
    expect(
        page.get_by_role("combobox", name="章・節番号", exact=True).get_by_role(
            "option", name="全体設定に従う（検出）", exact=True
        )
    ).to_have_count(1)
    page.locator(".page-diff-detection-settings").screenshot(
        path=str(
            screenshot_dir
            / f"adr-sc-050-adr-ui-003-heading-number-override-{browser_name}-1366x900.png"
        )
    )
    _capture_narrow_settings(
        page,
        screenshot_dir
        / f"adr-sc-050-adr-ui-003-number-override-{browser_name}-390x844.png",
    )
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    for side in ["old", "new"]:
        expect(
            page.frame_locator(f'iframe[data-original-diff-frame="{side}"]').locator(
                "[data-adr-diff-status]"
            )
        ).to_have_count(0)
    assert "heading_number_detection=off" in page.url
    page.get_by_role("link", name="差分詳細", exact=True).click()
    page.get_by_role("link", name="統合表示", exact=True).click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    summary.click()
    expect(page.get_by_role("combobox", name="章・節番号", exact=True)).to_have_value(
        "off"
    )
    page.get_by_role("link", name="全体設定に戻す", exact=True).click()
    expect(page.locator(".detail-meta")).to_contain_text("6 diffs")
    page.get_by_role("link", name="ページ一覧", exact=True).click()
    assert "heading_number_detection" not in page.url
    page.get_by_role("link", name="mixed.html", exact=True).click()
    summary.click()
    page.get_by_role("combobox", name="章・節番号", exact=True).select_option("off")
    page.get_by_role("button", name="このページに適用").click()
    expect(page.locator(".detail-meta")).to_contain_text("1 diffs")
    expect(page.locator(".inline-diff-added").first).to_be_visible()
    assert not any(
        "3.2" in text or "4.2" in text
        for text in page.locator(
            ".inline-diff-added, .inline-diff-deleted"
        ).all_text_contents()
    )
    page.locator("[data-diff-comments-toggle]").first.click()
    page.locator('textarea[name="body"]').first.fill("本文だけを確認する")
    page.get_by_role("button", name="保存", exact=True).first.click()
    assert "heading_number_detection=off" in page.url
    expect(page.locator(".comment-body", has_text="本文だけを確認する")).to_be_visible()
    page.get_by_role("link", name="ページ一覧", exact=True).click()
    page.get_by_role("link", name="設定を開く", exact=True).click()
    page.get_by_label("章・節番号", exact=True).select_option("off")
    page.get_by_role("button", name="設定を保存", exact=True).click()
    page.get_by_role("link", name="← レビュー対象へ戻る").click()
    page.reload()
    expect(global_summary).to_contain_text("番号：無視")
    expect(page.get_by_role("link", name="numbers.html", exact=True)).to_have_count(0)
    listing_url = page.url
    page.goto(numbers_url)
    expect(page.locator(".detail-meta")).to_contain_text("0 diffs")
    page.goto(listing_url)
    archive_path = tmp_path / "review.zip"
    export_readonly_review_package(page, archive_path)
    package_dir = tmp_path / "package"
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(package_dir)
        manifest = json.loads(archive.read("manifest.json"))
    assert (
        manifest["comparison"]["review_settings"]["detect_heading_number_changes"]
        is False
    )
    page.goto((package_dir / "index.html").as_uri())
    page.get_by_role("link", name="numbers.html", exact=True).click()
    expect(page.locator(".detail-meta")).to_contain_text("0 diffs")
    expect(page.get_by_role("button", name="先頭の差分", exact=True)).to_be_disabled()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(page.get_by_role("button", name="先頭", exact=True)).to_be_disabled()
    for side, number in [("old", "1.1"), ("new", "2.1")]:
        frame = page.frame_locator(f'iframe[data-original-diff-frame="{side}"]')
        expect(frame.locator("h1")).to_contain_text(number)
        expect(frame.locator("[data-adr-diff-status]")).to_have_count(0)
    page.goto((package_dir / "index.html").as_uri())
    page.get_by_role("link", name="mixed.html", exact=True).click()
    expect(page.locator(".detail-meta")).to_contain_text("1 diffs")
    page.locator("[data-diff-comments-toggle]").first.click()
    expect(page.locator(".comment-body", has_text="本文だけを確認する")).to_be_visible()
    expect(page.locator('[name="heading_number_detection"]')).to_have_count(0)
    assert not any(
        "3.2" in text or "4.2" in text
        for text in page.locator(
            ".inline-diff-added, .inline-diff-deleted"
        ).all_text_contents()
    )
    page.get_by_role("button", name="先頭の差分", exact=True).click()
    expect(page.locator("[data-diff-navigation-position]")).to_have_text("1 / 1")
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    assert page.url.startswith("file:")
    page.get_by_role("button", name="先頭", exact=True).click()
    for side, number in [("old", "3.2"), ("new", "4.2")]:
        frame = page.frame_locator(f'iframe[data-original-diff-frame="{side}"]')
        expect(frame.locator("h2")).to_contain_text(number)
        expect(frame.locator("h2")).to_have_attribute("data-adr-diff-status", "changed")
        expect(frame.locator("[data-adr-inline-diff-status]").first).to_be_visible()
        assert not any(
            number in text
            for text in frame.locator(
                "[data-adr-inline-diff-status]"
            ).all_text_contents()
        )
