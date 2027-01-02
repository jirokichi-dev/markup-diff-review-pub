"""PlaywrightでWeb UIの主要画面シナリオを検証するe2eテストである。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Literal, Protocol
from urllib.parse import parse_qs, urlparse
import zipfile

import pytest
from playwright.sync_api import Browser, Error as PlaywrightError, Locator, Page, expect

from markup_diff_review import __version__
from markup_diff_review import server as server_module
from markup_diff_review.asciidoctor_runtime import (
    AsciidoctorRuntimeError,
    ConversionResult,
    convert_asciidoc,
)
from markup_diff_review.comparison_session import ComparisonSession
from markup_diff_review.models import ReviewSettings
from markup_diff_review.repository import CommentRepository
from markup_diff_review.single_instance import (
    WebServiceInstanceLock,
    default_web_service_lock_path,
)

SAMPLE_DIR = Path("sample") / "many-diffs"
EDGE_CASE_FIXTURE_DIR = Path("tests") / "fixtures" / "asciidoc-edge-cases"
VIEWPORT_NAME = "1366x900"
# Windows CIのAsciidoctor起動遅延を許容しつつ、完了状態を条件として待機する。
COMPARISON_JOB_START_TIMEOUT_SECONDS = 60
COMPARISON_JOB_COMPLETION_TIMEOUT_MS = 90_000
SCREEN_ID_REVIEW_TARGET_INPUT = "ADR-UI-001"
SCREEN_ID_PAGE_LIST = "ADR-UI-002"
SCREEN_ID_DIFF_DETAIL = "ADR-UI-003"
SCREEN_ID_ORIGINAL_COMPARE = "ADR-UI-004"
SCREEN_ID_COMPARISON_PROGRESS = "ADR-UI-005"
SCREEN_IDS = {
    SCREEN_ID_REVIEW_TARGET_INPUT,
    SCREEN_ID_PAGE_LIST,
    SCREEN_ID_DIFF_DETAIL,
    SCREEN_ID_ORIGINAL_COMPARE,
    SCREEN_ID_COMPARISON_PROGRESS,
}
TABLE_DIFF_PAGE_PATH = "example/table-diff.html"
MANY_DIFF_PAGE_PATH = "example/many-diffs.html"


def _expect_git_comparison_completed(
    page: Page,
    caplog: pytest.LogCaptureFixture,
    *,
    timeout: int = COMPARISON_JOB_COMPLETION_TIMEOUT_MS,
) -> None:
    """比較完了を待ち、失敗時は捕捉済みの工程と変換診断を報告する。

    Args:
        page: 比較中のブラウザページ。
        caplog: 比較開始前からアプリのINFO以上を捕捉するfixture。
        timeout: ページ一覧を待つ上限のミリ秒数。
    """
    started = time.monotonic()
    try:
        expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
            timeout=timeout
        )
    except AssertionError as exc:
        records = tuple(caplog.records)
        finished = time.time()
        steps = [
            record
            for record in records
            if record.name == "markup_diff_review.comparison_job"
            and record.getMessage().startswith("Comparison job step started ")
        ]
        stages = [
            f"{record.getMessage()} elapsed_seconds={max(0.0, end - record.created):.3f}"
            for record, end in zip(
                steps, [step.created for step in steps[1:]] + [finished]
            )
        ]
        diagnostics = [
            record.getMessage()
            for record in records
            if record.name.startswith("markup_diff_review.")
            and record.levelno >= logging.WARNING
        ]
        raise AssertionError(
            f"Git comparison wait failed timeout_ms={timeout} "
            f"elapsed_seconds={time.monotonic() - started:.3f}\n"
            "Observed comparison stages (last stage through failure):\n"
            + ("\n".join(stages) or "no stage observed")
            + "\nConversion and comparison diagnostics:\n"
            + ("\n".join(diagnostics) or "no warning or error observed")
        ) from exc


def _wait_for_diff_target_scroll(page: Page, target: Locator) -> None:
    """対象が表示され、平滑スクロールの座標が連続フレームで停止するまで待つ。

    Args:
        page: 差分詳細を表示するページ。
        target: 選択操作によりフォーカスされた差分対象。
    """
    expect(target).to_be_focused()
    expect(target).to_be_in_viewport()
    # 選択表示の更新は移動完了より早いため、固定時間や強制移動で代用しない。
    state = target.evaluate_handle(
        "element => ({element, previousY: null, stableFrames: 0})"
    )
    try:
        page.wait_for_function(
            """state => {
              const currentY = window.scrollY;
              state.stableFrames = currentY === state.previousY
                ? state.stableFrames + 1 : 0;
              state.previousY = currentY;
              const box = state.element.getBoundingClientRect();
              return state.stableFrames >= 3 && box.top >= 0 && box.bottom <= innerHeight;
            }""",
            arg=state,
            polling="raf",
        )
    finally:
        state.dispose()


def _show_detail_comment_region(page: Page, target: Locator) -> None:
    """差分詳細の対象コメント領域を必要な場合だけ展開する。

    Args:
        page: 差分詳細を表示するページ。
        target: 領域内のコメントまたはフォーム。
    """
    region = target.locator("xpath=ancestor::div[@data-diff-comment-region]")
    if not region.is_visible():
        region_id = region.get_attribute("id")
        page.locator(
            f'[data-diff-comments-toggle][aria-controls="{region_id}"]'
        ).click()
    expect(region).to_be_visible()


def _open_comment_form(page: Page, form: Locator | None = None) -> None:
    """対象の差分コメント入力フォームを開く。

    Args:
        page: 差分詳細を表示するページ。
        form: 対象フォーム。省略時は先頭の差分を使用する。
    """
    if form is None:
        form = page.locator(".comment-form").first
    _show_detail_comment_region(page, form)
    if not form.is_visible():
        form.locator("xpath=..").get_by_role("button", name="コメントを書く").click()
    expect(form).to_be_visible()


def _show_original_review_info(page: Page) -> None:
    """元画面比較で変更理由とコメントを表示する。

    Args:
        page: 元画面比較を開いたブラウザーのページ。
    """
    # ZIPと通常UIのどちらでも操作ハンドラが登録されてからクリックする。
    expect(page.locator("[data-original-compare]")).to_have_attribute(
        "data-original-enhanced", ""
    )
    toggle = page.get_by_role("button", name="変更理由・コメントを表示する")
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "true")


def _assert_original_target_starts_at_scroll_margin(target: Locator) -> None:
    """元画面の対象先頭がCSSの上端余白へ配置されたことを確認する。

    Args:
        target: iframe内の差分対象locator。
    """
    # Chromium may update iframe coordinates after selection and navigation.
    # Re-resolve the locator during a transient document replacement; the exact
    # scroll-margin contract remains mandatory.
    deadline = time.monotonic() + 5
    while True:
        try:
            metrics = target.evaluate("""element => ({
                  top: element.getBoundingClientRect().top,
                  marginTop: Number.parseFloat(
                    element.ownerDocument.defaultView.getComputedStyle(element).scrollMarginTop
                  ) || 0
                })""")
        except PlaywrightError as error:
            if (
                "Execution context was destroyed" not in str(error)
                or time.monotonic() >= deadline
            ):
                raise
        else:
            if abs(metrics["top"] - metrics["marginTop"]) < 1:
                return
            if time.monotonic() >= deadline:
                assert abs(metrics["top"] - metrics["marginTop"]) < 1
        time.sleep(0.05)


def _assert_long_original_target_starts_in_view(target: Locator) -> None:
    """縦長の元画面差分で先頭だけが表示領域へ入ったことを確認する。

    Args:
        target: iframe内の縦長差分対象locator。
    """
    _assert_original_target_starts_at_scroll_margin(target)
    metrics = target.evaluate("""element => {
          const start = element.querySelector("[data-e2e-long-block-start]");
          const end = element.querySelector("[data-e2e-long-block-end]");
          return {
            height: element.getBoundingClientRect().height,
            startTop: start.getBoundingClientRect().top,
            endTop: end.getBoundingClientRect().top,
            viewportHeight: element.ownerDocument.defaultView.innerHeight
          };
        }""")
    assert metrics["height"] > metrics["viewportHeight"]
    assert 0 <= metrics["startTop"] < metrics["viewportHeight"]
    assert metrics["endTop"] > metrics["viewportHeight"]


@dataclass(frozen=True, slots=True)
class _TableDiffCase:
    """表差分e2eの入力と期待する変更位置を表す。"""

    screen_name: str
    title: str
    old_rows: tuple[tuple[str, str], ...]
    new_rows: tuple[tuple[str, str], ...]
    expected_status: str
    expected_row_index: int
    changed_row_text: str
    old_cell_text: str | None = None
    new_cell_text: str | None = None


@dataclass(frozen=True, slots=True)
class _TableColumnDiffCase:
    """表の列追加・削除e2eの入力と期待する変更位置を表す。"""

    screen_name: str
    title: str
    old_headers: tuple[str, ...]
    new_headers: tuple[str, ...]
    old_rows: tuple[tuple[str, ...], ...]
    new_rows: tuple[tuple[str, ...], ...]
    expected_status: str
    expected_cell_index: int
    expected_cell_texts: tuple[str, ...]


TABLE_DIFF_CASES = (
    _TableDiffCase(
        screen_name="table-cell-changed",
        title="表の1セル変更",
        old_rows=(
            ("サービスA", "提供中"),
            ("サービスB", "試験中"),
            ("サービスC", "停止中"),
        ),
        new_rows=(
            ("サービスA", "提供中"),
            ("サービスB", "提供中"),
            ("サービスC", "停止中"),
        ),
        expected_status="changed",
        expected_row_index=2,
        changed_row_text="サービスB",
        old_cell_text="試験中",
        new_cell_text="提供中",
    ),
    _TableDiffCase(
        screen_name="table-row-added-first",
        title="表の先頭データ行追加",
        old_rows=(
            ("サービスB", "提供中"),
            ("サービスC", "停止中"),
            ("サービスD", "準備中"),
        ),
        new_rows=(
            ("先頭追加対象", "追加"),
            ("サービスB", "提供中"),
            ("サービスC", "停止中"),
            ("サービスD", "準備中"),
        ),
        expected_status="added",
        expected_row_index=1,
        changed_row_text="先頭追加対象",
    ),
    _TableDiffCase(
        screen_name="table-row-deleted-first",
        title="表の先頭データ行削除",
        old_rows=(
            ("先頭削除対象", "削除"),
            ("サービスB", "提供中"),
            ("サービスC", "停止中"),
            ("サービスD", "準備中"),
        ),
        new_rows=(
            ("サービスB", "提供中"),
            ("サービスC", "停止中"),
            ("サービスD", "準備中"),
        ),
        expected_status="deleted",
        expected_row_index=1,
        changed_row_text="先頭削除対象",
    ),
    _TableDiffCase(
        screen_name="table-row-added-middle",
        title="表の途中データ行追加",
        old_rows=(
            ("サービスA", "提供中"),
            ("サービスC", "停止中"),
            ("サービスD", "準備中"),
        ),
        new_rows=(
            ("サービスA", "提供中"),
            ("途中追加対象", "追加"),
            ("サービスC", "停止中"),
            ("サービスD", "準備中"),
        ),
        expected_status="added",
        expected_row_index=2,
        changed_row_text="途中追加対象",
    ),
    _TableDiffCase(
        screen_name="table-row-deleted-middle",
        title="表の途中データ行削除",
        old_rows=(
            ("サービスA", "提供中"),
            ("途中削除対象", "削除"),
            ("サービスC", "停止中"),
            ("サービスD", "準備中"),
        ),
        new_rows=(
            ("サービスA", "提供中"),
            ("サービスC", "停止中"),
            ("サービスD", "準備中"),
        ),
        expected_status="deleted",
        expected_row_index=2,
        changed_row_text="途中削除対象",
    ),
    _TableDiffCase(
        screen_name="table-row-added-last",
        title="表の末尾データ行追加",
        old_rows=(
            ("サービスA", "提供中"),
            ("サービスB", "試験中"),
            ("サービスC", "停止中"),
        ),
        new_rows=(
            ("サービスA", "提供中"),
            ("サービスB", "試験中"),
            ("サービスC", "停止中"),
            ("末尾追加対象", "追加"),
        ),
        expected_status="added",
        expected_row_index=4,
        changed_row_text="末尾追加対象",
    ),
    _TableDiffCase(
        screen_name="table-row-deleted-last",
        title="表の末尾データ行削除",
        old_rows=(
            ("サービスA", "提供中"),
            ("サービスB", "試験中"),
            ("サービスC", "停止中"),
            ("末尾削除対象", "削除"),
        ),
        new_rows=(
            ("サービスA", "提供中"),
            ("サービスB", "試験中"),
            ("サービスC", "停止中"),
        ),
        expected_status="deleted",
        expected_row_index=4,
        changed_row_text="末尾削除対象",
    ),
)

TABLE_COLUMN_DIFF_CASES = (
    _TableColumnDiffCase(
        screen_name="table-column-added-first",
        title="表の先頭列追加",
        old_headers=("サービス", "状態", "担当"),
        new_headers=("ID", "サービス", "状態", "担当"),
        old_rows=(
            ("API", "提供中", "Alice"),
            ("Web", "試験中", "Bob"),
            ("CLI", "準備中", "Carol"),
        ),
        new_rows=(
            ("S-01", "API", "提供中", "Alice"),
            ("S-02", "Web", "試験中", "Bob"),
            ("S-03", "CLI", "準備中", "Carol"),
        ),
        expected_status="added",
        expected_cell_index=0,
        expected_cell_texts=("ID", "S-01", "S-02", "S-03"),
    ),
    _TableColumnDiffCase(
        screen_name="table-column-deleted-first",
        title="表の先頭列削除",
        old_headers=("ID", "サービス", "状態", "担当"),
        new_headers=("サービス", "状態", "担当"),
        old_rows=(
            ("S-01", "API", "提供中", "Alice"),
            ("S-02", "Web", "試験中", "Bob"),
            ("S-03", "CLI", "準備中", "Carol"),
        ),
        new_rows=(
            ("API", "提供中", "Alice"),
            ("Web", "試験中", "Bob"),
            ("CLI", "準備中", "Carol"),
        ),
        expected_status="deleted",
        expected_cell_index=0,
        expected_cell_texts=("ID", "S-01", "S-02", "S-03"),
    ),
    _TableColumnDiffCase(
        screen_name="table-column-added-middle",
        title="表の途中列追加",
        old_headers=("サービス", "状態", "担当"),
        new_headers=("サービス", "種別", "状態", "担当"),
        old_rows=(
            ("API", "提供中", "Alice"),
            ("Web", "試験中", "Bob"),
            ("CLI", "準備中", "Carol"),
        ),
        new_rows=(
            ("API", "外部", "提供中", "Alice"),
            ("Web", "内部", "試験中", "Bob"),
            ("CLI", "ツール", "準備中", "Carol"),
        ),
        expected_status="added",
        expected_cell_index=1,
        expected_cell_texts=("種別", "外部", "内部", "ツール"),
    ),
    _TableColumnDiffCase(
        screen_name="table-column-deleted-middle",
        title="表の途中列削除",
        old_headers=("サービス", "種別", "状態", "担当"),
        new_headers=("サービス", "状態", "担当"),
        old_rows=(
            ("API", "外部", "提供中", "Alice"),
            ("Web", "内部", "試験中", "Bob"),
            ("CLI", "ツール", "準備中", "Carol"),
        ),
        new_rows=(
            ("API", "提供中", "Alice"),
            ("Web", "試験中", "Bob"),
            ("CLI", "準備中", "Carol"),
        ),
        expected_status="deleted",
        expected_cell_index=1,
        expected_cell_texts=("種別", "外部", "内部", "ツール"),
    ),
    _TableColumnDiffCase(
        screen_name="table-column-added-last",
        title="表の末尾列追加",
        old_headers=("サービス", "状態", "担当"),
        new_headers=("サービス", "状態", "担当", "備考"),
        old_rows=(
            ("API", "提供中", "Alice"),
            ("Web", "試験中", "Bob"),
            ("CLI", "準備中", "Carol"),
        ),
        new_rows=(
            ("API", "提供中", "Alice", "公開"),
            ("Web", "試験中", "Bob", "検証"),
            ("CLI", "準備中", "Carol", "準備"),
        ),
        expected_status="added",
        expected_cell_index=3,
        expected_cell_texts=("備考", "公開", "検証", "準備"),
    ),
    _TableColumnDiffCase(
        screen_name="table-column-deleted-last",
        title="表の末尾列削除",
        old_headers=("サービス", "状態", "担当", "備考"),
        new_headers=("サービス", "状態", "担当"),
        old_rows=(
            ("API", "提供中", "Alice", "公開"),
            ("Web", "試験中", "Bob", "検証"),
            ("CLI", "準備中", "Carol", "準備"),
        ),
        new_rows=(
            ("API", "提供中", "Alice"),
            ("Web", "試験中", "Bob"),
            ("CLI", "準備中", "Carol"),
        ),
        expected_status="deleted",
        expected_cell_index=3,
        expected_cell_texts=("備考", "公開", "検証", "準備"),
    ),
)


class _LiveServer(Protocol):
    """e2eテスト用ローカルWeb UIのURLを持つfixture契約を表す。"""

    url: str


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-015")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_015_e2e_renders_heading_anchor_id_change(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-015: 見出しアンカーID変更の専用表示と重複抑止を確認する。

    Args:
        page: 検証用のブラウザページ。
        live_server: ローカルWeb UIの接続情報。
        e2e_artifact_dir: 実行DBと画面証跡の保存先。
        browser_name: 画面証跡に含めるブラウザ名。
    """
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-015-heading-anchor")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "old-site"))
    page.get_by_label("変更後サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "new-site"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )

    page_path = "diff-limitations/1.0/heading-anchor-id.html"
    page.get_by_role("link", name="設定を開く", exact=True).click()
    page.get_by_label("見出しのアンカーID", exact=True).select_option("on")
    page.get_by_role("button", name="設定を保存", exact=True).click()
    page.get_by_role("link", name="← レビュー対象へ戻る").click()
    expect(_page_link(page, page_path)).to_be_visible()
    _page_link(page, page_path).click()
    expect(page.get_by_role("heading", name=page_path)).to_be_visible()

    anchor_changes = page.locator(".heading-anchor-changes")
    expect(anchor_changes).to_have_count(1)
    expect(
        anchor_changes.get_by_role("heading", name="見出しアンカーIDの変更")
    ).to_be_visible()
    expect(anchor_changes.locator(".heading-anchor-change")).to_have_count(1)
    expect(anchor_changes.locator("code").nth(0)).to_have_text("old-anchor")
    expect(anchor_changes.locator("code").nth(1)).to_have_text("new-anchor")
    expect(anchor_changes.locator("a")).to_have_count(0)
    expect(page.get_by_role("heading", name="リンク属性の変更")).to_have_count(0)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "heading-anchor-id-change",
        scenario_id="ADR-SC-015",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-025")
@pytest.mark.screen(SCREEN_ID_PAGE_LIST)
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_025_e2e_overrides_diff_detection_settings_for_one_page(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
) -> None:
    """ADR-SC-025: 全体保存、設定領域の開閉とページ限定上書きを確認する。

    Args:
        page: 検証用のブラウザページ。
        live_server: ローカルWeb UIの接続情報。
        e2e_artifact_dir: 入力サイト、実行DBと画面証跡の保存先。
        browser_name: 画面証跡に含めるブラウザ名。
        tmp_path: シナリオ専用の一時ディレクトリ。
    """
    # 公開する画面証跡の入力欄に利用者固有の絶対パスを残さない。
    old_site = e2e_artifact_dir / "settings-sites" / "old-site"
    new_site = e2e_artifact_dir / "settings-sites" / "new-site"
    for site in (old_site, new_site):
        site.mkdir(parents=True, exist_ok=True)
        for name in ("settings.html", "other.html"):
            site.joinpath(name).unlink(missing_ok=True)
    old_site.joinpath("settings.html").write_text(
        '<article class="doc"><h2 id="_変更_2">変更</h2>'
        '<p>設定境界</p><p><a href="old.html">Guide</a></p></article>',
        encoding="utf-8",
    )
    new_site.joinpath("settings.html").write_text(
        '<article class="doc"><h2 id="_変更_3">変更</h2>'
        '<p>設定境界</p><p><a href="new.html">Guide</a></p></article>',
        encoding="utf-8",
    )
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-025-settings")

    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )

    # 全体の要約と専用画面を分け、保存せず戻った値は適用しない。
    panel = page.locator(".detection-settings-panel")
    summary = page.locator(".detection-settings-summary")
    global_summary = page.locator(".global-settings-summary")
    expect(global_summary).to_contain_text("番号：無視 · 見出しID：無視 · リンク：検出")
    settings_link = page.get_by_role("link", name="設定を開く", exact=True)
    settings_link.focus()
    settings_link.press("Enter")
    expect(page.get_by_label("見出しのアンカーID", exact=True)).to_have_value("off")
    expect(page.get_by_label("リンク先・属性", exact=True)).to_have_value("on")
    page.get_by_label("見出しのアンカーID", exact=True).select_option("on")
    page.get_by_role("link", name="← レビュー対象へ戻る").click()
    expect(global_summary).to_contain_text("見出しID：無視")
    expect(_page_link(page, "settings.html")).to_be_visible()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_PAGE_LIST,
        "diff-detection-settings",
        scenario_id="ADR-SC-025",
    )

    _page_link(page, "settings.html").click()
    expect(page.locator(".heading-anchor-changes")).to_have_count(0)
    expect(page.locator(".reference-changes")).to_have_count(1)
    summary.click()
    page.get_by_label("見出しのアンカーID", exact=True).select_option("on")
    page.get_by_label("リンク先・属性", exact=True).select_option("off")
    page.get_by_role("button", name="このページに適用").click()

    expect(panel).not_to_have_attribute("open", "")
    expect(summary).to_contain_text("番号：無視 · 見出しID：検出 · リンク：無視")
    expect(page.get_by_text("このページのみ検出設定を変更中")).to_be_visible()
    expect(page.locator(".heading-anchor-changes")).to_have_count(1)
    expect(page.locator(".reference-changes")).to_have_count(0)
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(
        page.get_by_role("heading", name="元画面比較: settings.html")
    ).to_be_visible()
    assert "heading_anchor_detection=on" in page.url
    assert "link_attribute_detection=off" in page.url
    page.get_by_role("link", name="差分詳細").click()
    expect(page.get_by_text("このページのみ検出設定を変更中")).to_be_visible()
    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    expect(page.get_by_text("このページのみ検出設定を変更中")).to_be_visible()
    assert "heading_anchor_detection=on" in page.url
    assert "link_attribute_detection=off" in page.url

    _open_comment_form(page)
    page.locator('textarea[name="body"]').first.fill("設定上書き中のコメント")
    page.get_by_role("button", name="保存").first.click()
    expect(
        page.locator(".comment-body", has_text="設定上書き中のコメント")
    ).to_be_visible()
    assert "heading_anchor_detection=on" in page.url
    assert "link_attribute_detection=off" in page.url
    summary.click()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "page-diff-detection-override",
        scenario_id="ADR-SC-025",
    )

    old_site.joinpath("other.html").write_text(
        '<article class="doc"><p><a href="old-other.html">Other</a></p></article>',
        encoding="utf-8",
    )
    new_site.joinpath("other.html").write_text(
        '<article class="doc"><p><a href="new-other.html">Other</a></p></article>',
        encoding="utf-8",
    )
    page.get_by_role("link", name="ページ一覧").click()
    assert "heading_anchor_detection" not in page.url
    assert "link_attribute_detection" not in page.url
    _page_link(page, "other.html").click()
    expect(page.get_by_text("このページのみ検出設定を変更中")).to_have_count(0)
    expect(page.locator(".reference-changes")).to_have_count(1)

    page.get_by_role("link", name="ページ一覧").click()
    page.get_by_role("link", name="設定を開く", exact=True).click()
    page.get_by_label("リンク先・属性", exact=True).select_option("off")
    page.get_by_role("button", name="設定を保存", exact=True).click()
    page.get_by_role("link", name="← レビュー対象へ戻る").click()
    expect(global_summary).to_contain_text("リンク：無視")
    page.reload()
    expect(global_summary).to_contain_text("リンク：無視")


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-016")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_016_e2e_renders_auxiliary_and_custom_visible_text_changes(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-016: 固定サンプルの補助本文と独自HTML本文を実ブラウザで確認する。"""
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-016-visible-text")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "old-site"))
    page.get_by_label("変更後サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "new-site"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )

    custom_path = "diff-limitations/1.0/custom-html.html"
    silent_path = "diff-limitations/1.0/silent-diffs.html"
    expect(_page_row(page, custom_path).get_by_text("modified")).to_be_visible()
    expect(_page_row(page, silent_path).get_by_text("modified")).to_be_visible()

    _page_link(page, custom_path).click()
    expect(page.get_by_role("heading", name=custom_path)).to_be_visible()
    custom_change = page.locator(".change-block-changed")
    expect(custom_change.get_by_text("Old custom message")).to_be_visible()
    expect(custom_change.get_by_text("New custom message")).to_be_visible()
    expect(custom_change.get_by_text("Old button label")).to_be_visible()
    expect(custom_change.get_by_text("New button label")).to_be_visible()
    expect(custom_change.get_by_role("button", name="Old button label")).to_have_count(
        0
    )
    expect(custom_change.get_by_role("button", name="New button label")).to_have_count(
        0
    )
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "custom-visible-text-change",
        scenario_id="ADR-SC-016",
    )

    page.get_by_role("link", name="ページ一覧").click()
    _page_link(page, silent_path).click()
    expect(page.get_by_role("heading", name=silent_path)).to_be_visible()
    for text in (
        "Old footnote body",
        "New footnote body",
        "Old term",
        "New term",
        "sqrt(4) = 2",
        "sqrt(9) = 3",
        "Old collapsible title",
        "New collapsible title",
        "Old Author Old Source",
        "New Author New Source",
    ):
        expect(page.get_by_text(text, exact=False).first).to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-017")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_017_e2e_detects_inline_semantics_and_image_position(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
) -> None:
    """ADR-SC-017: インライン意味と画像位置を検出し安全な自然文を表示する。"""
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-017-inline-order")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "old-site"))
    page.get_by_label("変更後サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "new-site"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )

    silent_path = "diff-limitations/1.0/silent-diffs.html"
    inline_image_path = "diff-limitations/1.0/inline-image-position.html"
    expect(_page_row(page, silent_path).get_by_text("modified")).to_be_visible()
    expect(_page_row(page, inline_image_path).get_by_text("modified")).to_be_visible()

    _page_link(page, inline_image_path).click()
    expect(page.get_by_role("heading", name=inline_image_path)).to_be_visible()
    image_change = page.locator(".change-block-changed")
    expect(image_change).to_have_count(1)
    expect(image_change).to_contain_text("前 後")
    expect(image_change).to_contain_text('image src="_images/marker.svg"')
    expect(image_change.locator("img")).to_have_count(0)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "inline-image-position-change",
        scenario_id="ADR-SC-017",
    )

    page.get_by_role("link", name="ページ一覧").click()
    _page_link(page, silent_path).click()
    expect(page.get_by_role("heading", name=silent_path)).to_be_visible()
    expect(page.get_by_text("同じ表示文字列", exact=True)).to_have_count(2)
    expect(page.locator("strong", has_text="同じ表示文字列")).to_have_count(0)
    expect(page.locator("em", has_text="同じ表示文字列")).to_have_count(0)
    expect(page.get_by_text("first line second line", exact=True)).to_have_count(2)

    old_site, new_site = _write_table_diff_sites(
        tmp_path,
        title="表セル内インライン意味の変更",
        description="変更セルだけを強調する。",
        old_headers=("対象", "状態"),
        new_headers=("対象", "状態"),
        old_rows=(("<strong>Same</strong>", "Stable"),),
        new_rows=(("<em>Same</em>", "Stable"),),
    )
    _open_table_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        runtime_name="adr-sc-017-table-inline-order",
    )
    changed_row = page.locator(".content-table-row-changed")
    expect(changed_row.locator(".content-table-cell-changed")).to_have_count(1)
    expect(changed_row.locator(".content-table-cell-changed")).to_contain_text("Same")
    expect(changed_row.locator(".content-table-cell-unchanged")).to_contain_text(
        "Stable"
    )
    expect(changed_row.locator("strong, em")).to_have_count(0)


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-018")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_018_e2e_renders_block_structure_changes(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-018: 固定サンプルの構造変更を安全な日本語ラベルで表示する。"""
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-018-block-structure")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "old-site"))
    page.get_by_label("変更後サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "new-site"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )

    silent_path = "diff-limitations/1.0/silent-diffs.html"
    expect(_page_row(page, silent_path).get_by_text("modified")).to_be_visible()
    _page_link(page, silent_path).click()
    expect(page.get_by_role("heading", name=silent_path)).to_be_visible()

    for label in (
        "リスト種別",
        "コードタイトル",
        "コード言語",
        "表タイトル",
        "表の列数",
        "列結合",
        "区切り種別",
    ):
        expect(page.get_by_text(label, exact=True).first).to_be_visible()
    expect(page.get_by_text("リスト種別", exact=True)).to_have_count(1)
    for value in (
        "箇条書き",
        "番号付きリスト",
        "Old source title",
        "New source title",
        "python",
        "ruby",
        "Old table title",
        "New table title",
        "水平線",
        "改ページ",
    ):
        expect(page.get_by_text(value, exact=True).first).to_be_visible()
    changed_cell = page.locator(".content-table-cell-changed")
    expect(changed_cell).to_have_count(1)
    expect(changed_cell.locator(".structure-changes-compact")).to_contain_text("列結合")
    expect(page.locator("script", has_text="Old source title")).to_have_count(0)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "block-structure-changes",
        scenario_id="ADR-SC-018",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-019")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_019_e2e_renders_nested_list_and_adjacent_tables(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-019: 固定sampleのリスト階層と隣接表境界を表示する。"""
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-019-boundaries")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "old-site"))
    page.get_by_label("変更後サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "new-site"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )

    nested_path = "diff-limitations/1.0/nested-list.html"
    expect(_page_row(page, nested_path).get_by_text("modified")).to_be_visible()
    _page_link(page, nested_path).click()
    expect(page.get_by_role("heading", name=nested_path)).to_be_visible()
    expect(page.locator('.content-list-item[data-list-path="1"]')).to_have_count(1)
    expect(page.locator('.content-list-item[data-list-path="1.1"]')).to_have_count(2)
    expect(page.locator('.content-list-item[data-list-path="1.2"]')).to_have_count(1)
    child_change = page.locator(".change-block").filter(has_text="Old child item")
    expect(child_change).to_have_count(1)
    expect(child_change).to_contain_text("New child item")
    expect(page.locator(".change-block").filter(has_text="Parent item")).to_have_count(
        0
    )
    expect(
        page.locator(".change-block").filter(has_text="Same child item")
    ).to_have_count(0)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "nested-list-child-change",
        scenario_id="ADR-SC-019",
    )

    page.get_by_role("link", name="ページ一覧").click()
    tables_path = "diff-limitations/1.0/adjacent-tables.html"
    _page_link(page, tables_path).click()
    expect(page.get_by_role("heading", name=tables_path)).to_be_visible()
    expect(page.locator("table.content-table")).to_have_count(2)
    expect(page.locator("caption", has_text="First table")).to_have_count(1)
    expect(page.locator("caption", has_text="Second table")).to_have_count(1)
    changed_row = page.locator(".content-table-row-changed")
    expect(changed_row).to_have_count(1)
    expect(changed_row).to_contain_text("Beta")
    expect(changed_row).to_contain_text("Old value")
    expect(changed_row).to_contain_text("New value")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "adjacent-table-boundary",
        scenario_id="ADR-SC-019",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-020")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_020_e2e_highlights_japanese_inline_diff_in_both_modes(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-020: 日本語の短い追加範囲を左右比較と統合表示で強調する。"""
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-020-japanese")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "old-site"))
    page.get_by_label("変更後サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "new-site"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )

    page_path = "diff-limitations/1.0/japanese-inline-diff.html"
    expect(_page_row(page, page_path).get_by_text("modified")).to_be_visible()
    _page_link(page, page_path).click()
    expect(page.get_by_role("heading", name=page_path)).to_be_visible()
    expect(page.locator(".inline-diff-added")).to_have_count(1)
    expect(page.locator(".inline-diff-added")).to_have_text("自動")
    expect(page.locator(".inline-diff-deleted")).to_have_count(0)
    expect(page.locator(".change-block")).to_contain_text("設定値を保存する。")
    expect(page.locator(".change-block")).to_contain_text("設定値を自動保存する。")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "japanese-inline-diff-side-by-side",
        scenario_id="ADR-SC-020",
    )

    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view")).to_have_attribute(
        "data-diff-display-mode",
        "unified",
    )
    expect(page.locator(".inline-diff-added")).to_have_count(1)
    expect(page.locator(".inline-diff-added")).to_have_text("自動")
    expect(page.locator(".inline-diff-deleted")).to_have_count(0)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "japanese-inline-diff-unified",
        scenario_id="ADR-SC-020",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-055")
@pytest.mark.screen(SCREEN_ID_PAGE_LIST)
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_055_switches_japanese_inline_highlighting(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-055: 選択位置・コメントを保持して語句強調を切り替える。"""
    for side, body in (("old", "利用者"), ("new", "使用者")):
        site = tmp_path / side
        site.mkdir()
        for filename in ("index.html", "second.html"):
            (site / filename).write_text(
                f'<article class="doc"><p>{body}に作業を通知する。</p></article>',
                encoding="utf-8",
            )
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(tmp_path / "old"))
    page.get_by_label("変更後サイト").fill(str(tmp_path / "new"))
    page.get_by_label("コメントDB").fill(str(tmp_path / "review.sqlite3"))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    addition = page.locator(".inline-diff-added")
    off_switch = page.get_by_role("link", name="日本語の差分強調（β） OFF")
    on_switch = page.get_by_role("link", name="日本語の差分強調（β） ON")
    expect(off_switch).to_be_visible()
    page.get_by_role("checkbox", name="unchanged").check()
    page.get_by_role("button", name="適用", exact=True).click()
    expected_job = parse_qs(urlparse(off_switch.get_attribute("href") or "").query)[
        "comparison_job"
    ]
    off_switch.click()
    expect(on_switch).to_be_visible()
    assert parse_qs(urlparse(page.url).query)["comparison_job"] == expected_job
    expect(page.get_by_role("checkbox", name="unchanged")).to_be_checked()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_PAGE_LIST,
        "japanese-inline-beta",
        scenario_id="ADR-SC-055",
        section=page.locator("section").filter(
            has=page.get_by_role("heading", name="ページ一覧")
        ),
    )
    _page_link(page, "second.html").click()
    expect(addition).to_have_text("使用者")
    page.get_by_role("link", name="ページ一覧").click()
    expect(on_switch).to_be_visible()
    _page_link(page, "index.html").click()
    expect(addition).to_have_text("使用者")
    on_switch.click()
    expect(addition).to_have_text("使")
    page.get_by_role("button", name="先頭の差分").click()
    _open_comment_form(page)
    draft = page.locator('textarea[name="body"]')
    draft.fill("切り替え中の下書き")
    page.get_by_role("link", name="日本語の差分強調（β） OFF").click()
    expect(addition).to_have_text("使用者")
    expect(page).to_have_url(re.compile(r"japanese_inline=beta#diff-target-1$"))
    expect(draft).to_have_value("切り替え中の下書き")
    page.get_by_role("button", name="保存", exact=True).click()
    saved = page.locator(".comment-body").filter(has_text="切り替え中の下書き")
    expect(saved).to_be_visible()
    expect(addition).to_have_text("使用者")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "japanese-inline-beta",
        scenario_id="ADR-SC-055",
    )
    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    expect(addition).to_have_text("使用者")
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    expect(new_frame.locator('[data-adr-inline-diff-status="added"]')).to_have_text(
        "使用者"
    )
    page.get_by_role("link", name="差分詳細", exact=True).click()
    page.get_by_role("link", name="日本語の差分強調（β） ON").click()
    expect(addition).to_have_text("使")
    _show_detail_comment_region(page, saved)
    expect(saved).to_be_visible()
    off_switch.click()
    expect(addition).to_have_text("使用者")
    page.get_by_role("link", name="ページ一覧").click()
    expect(on_switch).to_be_visible()
    archive_path = tmp_path / "japanese-review.zip"
    export_readonly_review_package(page, archive_path)
    offline = tmp_path / "offline"
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(offline)
    page.goto((offline / "index.html").as_uri())
    _page_link(page, "index.html").click()
    expect(addition).to_have_text("使")
    expect(page.get_by_role("link", name=re.compile("日本語の差分強調"))).to_have_count(
        0
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-055")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
@pytest.mark.screen(SCREEN_ID_ORIGINAL_COMPARE)
def test_adr_sc_055_highlights_long_japanese_paragraph_in_both_views(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-055: 長い段落の中央の一字を差分詳細と元画面比較で照合する。"""
    prefix = ("確認の結果を作業記録に残す。" * 40)[:512]
    suffix = ("担当者は差分一覧で変更後の内容を確認する。" * 30)[:511]
    old_text, new_text = (prefix + word + suffix for word in ("利用者", "使用者"))
    assert len(old_text) == len(new_text) == 1026
    for side, body in (("old", old_text), ("new", new_text)):
        site = tmp_path / side
        site.mkdir()
        (site / "index.html").write_text(
            f'<article class="doc"><p>{body}</p></article>', encoding="utf-8"
        )

    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(tmp_path / "old"))
    page.get_by_label("変更後サイト").fill(str(tmp_path / "new"))
    page.get_by_label("コメントDB").fill(str(tmp_path / "review.sqlite3"))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    page.get_by_role("link", name="日本語の差分強調（β） OFF").click()
    _page_link(page, "index.html").click()
    expect(page.get_by_role("link", name="日本語の差分強調（β） ON")).to_be_visible()

    deletion = page.locator(".inline-diff-deleted")
    addition = page.locator(".inline-diff-added")
    expect(deletion).to_have_text(["利"])
    expect(addition).to_have_text(["使"])
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "japanese-inline-long-paragraph",
        scenario_id="ADR-SC-055",
        full_page=False,
    )

    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    expect(deletion).to_have_text(["利"])
    expect(addition).to_have_text(["使"])

    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    expect(old_frame.locator('[data-adr-inline-diff-status="deleted"]')).to_have_text(
        ["利"]
    )
    expect(new_frame.locator('[data-adr-inline-diff-status="added"]')).to_have_text(
        ["使"]
    )
    expect(old_frame.locator("article p")).to_have_text(old_text)
    expect(new_frame.locator("article p")).to_have_text(new_text)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_ORIGINAL_COMPARE,
        "japanese-inline-long-paragraph",
        scenario_id="ADR-SC-055",
        full_page=False,
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-021")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_021_e2e_renders_code_line_diff_in_both_modes(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-021: コードの変更行と行番号を左右比較と統合表示で確認する。"""
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-021-code-lines")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "old-site"))
    page.get_by_label("変更後サイト").fill(str(EDGE_CASE_FIXTURE_DIR / "new-site"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )

    page_path = "diff-limitations/1.0/code-block.html"
    expect(_page_row(page, page_path).get_by_text("modified")).to_be_visible()
    _page_link(page, page_path).click()
    expect(page.get_by_role("heading", name=page_path)).to_be_visible()
    code_line_tables = page.get_by_role(
        "table",
        name="コード行差分（横スクロール可能）",
    )
    expect(code_line_tables).to_have_count(2)
    expect(page.locator(".code-line")).to_have_count(14)
    expect(page.locator('.code-line[data-line-status="unchanged"]')).to_have_count(8)
    expect(page.locator('.code-line[data-line-status="changed"]')).to_have_count(2)
    expect(page.locator('.code-line[data-line-status="added"]')).to_have_count(1)
    expect(page.locator('.code-line[data-line-status="deleted"]')).to_have_count(1)
    placeholders = page.locator('.code-line[data-line-status="placeholder"]')
    expect(placeholders).to_have_count(2)
    expect(placeholders.first).to_have_css("visibility", "hidden")
    old_changed = page.locator(".change-bubble-old .code-line-changed")
    new_changed = page.locator(".change-bubble-new .code-line-changed")
    expect(old_changed.locator(".code-line-number")).to_have_text("2")
    expect(old_changed.locator(".code-line-status-label")).to_have_text("変更")
    expect(old_changed.locator(".code-line-text")).to_have_text('    return "old"')
    expect(new_changed.locator(".code-line-number")).to_have_text("2")
    expect(new_changed.locator(".code-line-status-label")).to_have_text("変更")
    expect(new_changed.locator(".code-line-text")).to_have_text('    return "new"')
    old_deleted = page.locator(".change-bubble-old .code-line-deleted")
    new_added = page.locator(".change-bubble-new .code-line-added")
    expect(old_deleted.locator(".code-line-number")).to_have_text("4")
    expect(old_deleted.locator(".code-line-status-label")).to_have_text("削除")
    expect(old_deleted.locator(".code-line-text")).to_have_text("legacy_hook()")
    expect(new_added.locator(".code-line-number")).to_have_text("5")
    expect(new_added.locator(".code-line-status-label")).to_have_text("追加")
    expect(new_added.locator(".code-line-text")).to_have_text("new_hook()")
    expect(page.locator(".code-line-diff").first).to_have_css("overflow-x", "auto")
    expect(page.locator(".code-line-text").first).to_have_css("white-space", "pre")
    assert page.locator(".code-line-diff").first.evaluate(
        "(element) => element.scrollWidth > element.clientWidth"
    )
    code_line_tables.first.focus()
    expect(code_line_tables.first).to_be_focused()
    expect(page.locator(".comments")).to_have_count(1)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "code-line-diff-side-by-side",
        scenario_id="ADR-SC-021",
    )

    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view")).to_have_attribute(
        "data-diff-display-mode",
        "unified",
    )
    expect(
        page.get_by_role("table", name="コード行差分（横スクロール可能）")
    ).to_have_count(2)
    expect(page.locator('.code-line[data-line-status="changed"]')).to_have_count(2)
    expect(placeholders).to_have_count(2)
    expect(placeholders.first).to_have_css("display", "none")
    expect(page.locator(".comments")).to_have_count(1)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "code-line-diff-unified",
        scenario_id="ADR-SC-021",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-022")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_022_e2e_renders_table_cell_lists_and_breaks_in_both_modes(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-022: 表セル構造を左右比較と統合表示で確認する。"""
    old_cell = (
        "<p>同じ<br>説明</p>"
        "<ul><li>項目A<ul><li>子項目</li></ul></li><li>項目B</li></ul>"
    )
    new_cell = (
        "<p>同じ 説明</p>"
        "<ol><li>項目A<ol><li>子項目</li></ol></li><li>項目B</li></ol>"
    )
    old_site, new_site = _write_table_diff_sites(
        tmp_path,
        title="表セル内の段落・リスト・改行",
        description="構造だけが変わったセルを確認する。",
        old_headers=("内容", "状態"),
        new_headers=("内容", "状態"),
        old_rows=((old_cell, "変更なし"),),
        new_rows=((new_cell, "変更なし"),),
    )
    _open_table_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        runtime_name="adr-sc-022-table-cell-structure",
    )

    changed_cells = page.locator(".content-table-cell-changed")
    expect(changed_cells).to_have_count(1)
    changed_cell = changed_cells.first
    old_content = changed_cell.locator(".cell-diff-old")
    new_content = changed_cell.locator(".cell-diff-new")
    expect(old_content.locator("p.table-cell-paragraph")).to_have_count(1)
    expect(old_content.locator("br")).to_have_count(1)
    expect(old_content.locator("ul.table-cell-list-unordered")).to_have_count(2)
    expect(old_content.locator("ul ul")).to_have_count(1)
    expect(new_content.locator("p.table-cell-paragraph")).to_have_count(1)
    expect(new_content.locator("br")).to_have_count(0)
    expect(new_content.locator("ol.table-cell-list-ordered")).to_have_count(2)
    expect(new_content.locator("ol ol")).to_have_count(1)
    expect(page.locator(".content-table-cell-unchanged").last).to_have_text("変更なし")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "table-cell-structure-side-by-side",
        scenario_id="ADR-SC-022",
    )

    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view")).to_have_attribute(
        "data-diff-display-mode",
        "unified",
    )
    expect(page.locator(".content-table-cell-changed")).to_have_count(1)
    expect(page.locator(".cell-diff-old ul.table-cell-list-unordered")).to_have_count(2)
    expect(page.locator(".cell-diff-new ol.table-cell-list-ordered")).to_have_count(2)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "table-cell-structure-unified",
        scenario_id="ADR-SC-022",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-013")
@pytest.mark.screen(SCREEN_ID_REVIEW_TARGET_INPUT)
def test_adr_sc_013_e2e_shows_generated_sites_only_without_git(
    page: Page,
    git_unavailable_live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-013: Git未検出画面と生成済みサイト比較の継続を確認する。"""
    page.goto(git_unavailable_live_server.url)

    expect(page.get_by_role("heading", name="生成済みサイトを比較")).to_be_visible()
    expect(page.get_by_role("radio")).to_have_count(0)
    expect(page.get_by_label("文書ファイル")).to_have_count(0)
    expect(page.get_by_label("Gitリポジトリ")).to_have_count(0)
    expect(page.get_by_label("比較元リビジョン")).to_have_count(0)
    expect(page.get_by_label("比較先リビジョン")).to_have_count(0)
    expect(page.get_by_role("status", name="Git機能の利用条件")).to_contain_text(
        "Git CLIが見つからないため"
    )
    page.get_by_label("変更前サイト").fill("sample/example01/old-site")
    page.get_by_label("変更後サイト").fill("sample/example01/new-site")
    page.get_by_label("コメントDB").fill("review.sqlite3")
    page.get_by_label("担当者").fill("Reviewer")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_REVIEW_TARGET_INPUT,
        "git-unavailable",
        scenario_id="ADR-SC-013",
    )

    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-013-git-unavailable")
    page.get_by_label("変更前サイト").fill(
        str(Path("sample/example01/old-site").resolve())
    )
    page.get_by_label("変更後サイト").fill(
        str(Path("sample/example01/new-site").resolve())
    )
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_role("button", name="比較").click()

    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    expect(page.get_by_role("link", name="example/1.0/index.html")).to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_PAGE_LIST)
def test_adr_sc_007_e2e_filters_page_statuses_and_captures_page_list(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-007: Playwrightでページ状態フィルターと一覧スクリーンショットを検証する。"""
    _open_page_list(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-007-page-status-filter",
    )

    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    expect(page.get_by_text("13 pages")).to_be_visible()
    expect(page.get_by_role("checkbox", name="added")).to_be_checked()
    expect(page.get_by_role("checkbox", name="deleted")).to_be_checked()
    expect(page.get_by_role("checkbox", name="modified")).to_be_checked()
    expect(page.get_by_role("checkbox", name="unchanged")).not_to_be_checked()
    counts = {"added": 2, "deleted": 2, "modified": 9, "unchanged": 1}
    for status, count in counts.items():
        expect(page.locator(f"#status-count-{status}")).to_have_text(f"({count})")
        # 状態色と文字サイズをバッジ内の状態名・件数で共通にする。
        assert page.locator(f".status-option .status-{status}").evaluate(
            """(badge) => Array.from(badge.children).every((child) => {
                const parentStyle = getComputedStyle(badge);
                const childStyle = getComputedStyle(child);
                return childStyle.color === parentStyle.color &&
                    childStyle.fontSize === parentStyle.fontSize;
            })"""
        )
    job_id = parse_qs(urlparse(page.url).query)["comparison_job"]
    expect(_page_link(page, "example/2.0/glossary.html")).to_have_count(0)
    expect(
        _page_row(page, "example/2.0/dashboard.html").get_by_text("added")
    ).to_be_visible()
    expect(
        _page_row(page, "example/2.0/old-cli.html").get_by_text("deleted")
    ).to_be_visible()
    expect(
        _page_row(page, "example/2.0/overview.html").get_by_text("modified")
    ).to_be_visible()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_PAGE_LIST,
        "page-list-default",
    )

    def disallow_rebuild(*args: Any, **kwargs: Any) -> None:
        """保存済み比較結果で一覧を再計算した場合に失敗させる。"""
        pytest.fail("Status filtering must not rebuild page summaries")

    monkeypatch.setattr(server_module, "build_page_summaries", disallow_rebuild)
    filter_started = threading.Event()
    release_filter = threading.Event()
    original_pages_for = server_module._ComparisonJobPayload.pages_for

    def delay_filter(
        payload: Any, settings: ReviewSettings, *, refresh_list: bool = False
    ) -> Any:
        """適用結果の応答を保留し、処理中表示の確認後に一覧要約を返す。"""
        filter_started.set()
        if not release_filter.wait(timeout=COMPARISON_JOB_START_TIMEOUT_SECONDS):
            pytest.fail("Status filter response was not released")
        return original_pages_for(payload, settings, refresh_list=refresh_list)

    monkeypatch.setattr(server_module._ComparisonJobPayload, "pages_for", delay_filter)
    page.get_by_role("checkbox", name="unchanged").check()
    try:
        # GET遷移開始と同一のJavaScript実行内で、実際のbutton.click後の旧DOMを観測する。
        # 低速な環境でも別evaluateがページ遷移によって破棄される競合を避ける。
        processing = page.evaluate("""() => {
                const form = document.querySelector('[data-status-filter-form]');
                const button = form.querySelector('button');
                const message = document.querySelector('[data-status-filter-message]');
                button.click();
                return {
                    busy: form.getAttribute('aria-busy'),
                    label: button.textContent,
                    disabled: button.disabled,
                    message: message.textContent,
                    role: message.getAttribute('role'),
                    duplicateAllowed: form.dispatchEvent(new SubmitEvent('submit', {cancelable: true})),
                };
            }""")
        assert filter_started.wait(timeout=COMPARISON_JOB_START_TIMEOUT_SECONDS)
        assert processing == {
            "busy": "true",
            "label": "適用中",
            "disabled": True,
            "message": "状態フィルターを適用しています。",
            "role": "status",
            "duplicateAllowed": False,
        }
    finally:
        release_filter.set()
    expect(page.get_by_text("14 pages")).to_be_visible()
    expect(page.get_by_role("button", name="適用", exact=True)).to_be_enabled()
    assert parse_qs(urlparse(page.url).query)["comparison_job"] == job_id
    for status, count in counts.items():
        expect(page.locator(f"#status-count-{status}")).to_have_text(f"({count})")
    expect(_page_link(page, "example/2.0/glossary.html")).to_be_visible()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_PAGE_LIST,
        "page-list-with-unchanged",
    )

    # 単独選択・全解除でも比較対象全体の状態別件数と結果IDを保持する。
    for status in ("added", "deleted", "modified"):
        page.get_by_role("checkbox", name=status, exact=True).uncheck()
    page.get_by_role("button", name="適用", exact=True).click()
    expect(page.get_by_text("1 pages", exact=True)).to_be_visible()
    expect(page.locator(".page-table tbody tr")).to_have_count(1)
    expect(_page_link(page, "example/2.0/glossary.html")).to_be_visible()
    page.get_by_role("checkbox", name="unchanged", exact=True).uncheck()
    page.get_by_role("button", name="適用", exact=True).click()
    expect(page.get_by_text("0 pages", exact=True)).to_be_visible()
    expect(page.locator(".page-table tbody tr")).to_have_count(0)
    assert parse_qs(urlparse(page.url).query)["comparison_job"] == job_id
    for status, count in counts.items():
        expect(page.locator(f"#status-count-{status}")).to_have_text(f"({count})")
    page.go_back()
    expect(page.get_by_role("button", name="適用", exact=True)).to_be_enabled()
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.locator("[data-status-filter-form]").evaluate(
        "(form) => form.scrollWidth <= form.clientWidth"
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_007_e2e_renders_diff_detail_highlights_and_table(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-007: Playwrightで差分詳細の全文文脈、通常文章ハイライト、表差分、画像プレビューを検証する。"""
    _open_overview_detail(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-007-detail",
    )

    expect(
        page.get_by_role("heading", name="example/2.0/overview.html")
    ).to_be_visible()
    source_h1 = page.get_by_role("heading", name="Product Overview", level=1)
    source_h2 = page.get_by_role("heading", name="Highlights", level=2)
    expect(source_h1).to_be_visible()
    expect(source_h2).to_be_visible()
    expect(source_h1).to_have_class(
        "content-heading content-kind-heading content-heading-level-1"
    )
    expect(source_h2).to_have_class(
        "content-heading content-kind-heading content-heading-level-2"
    )
    h1_font_size = source_h1.evaluate(
        "(element) => Number.parseFloat(getComputedStyle(element).fontSize)"
    )
    h2_font_size = source_h2.evaluate(
        "(element) => Number.parseFloat(getComputedStyle(element).fontSize)"
    )
    assert h1_font_size <= 24
    assert h1_font_size > h2_font_size
    expect(page.get_by_text("更新前").first).to_be_visible()
    expect(page.get_by_text("更新後").first).to_be_visible()
    expect(page.locator(".inline-diff-deleted", has_text="old").first).to_be_visible()
    expect(page.locator(".inline-diff-added", has_text="new").first).to_be_visible()
    expect(page.get_by_role("heading", name="表差分")).to_be_visible()
    expect(page.get_by_text("Prototype")).to_be_visible()
    expect(page.get_by_text("Ready")).to_be_visible()
    expect(page.get_by_text("Manual check")).to_be_visible()
    expect(page.get_by_text("Team review")).to_be_visible()
    image_preview = page.locator(".asset-preview-image").filter(
        has=page.locator('img[alt="Overview architecture"]')
    )
    expect(image_preview).to_be_visible()
    image_context = page.locator(".content-segment", has=image_preview)
    expect(image_context.locator(".asset-context-summary")).to_be_visible()
    image_technical = image_context.locator(".asset-technical-details")
    expect(image_technical).not_to_have_attribute("open", "")
    expect(
        image_technical.locator(".asset-preview-meta dt", has_text="sha256")
    ).not_to_be_visible()
    expect(
        image_technical.locator(".asset-preview-meta dt", has_text="size")
    ).not_to_be_visible()
    expect(page.get_by_role("link", name="元画面比較")).to_be_visible()
    navigation = page.get_by_role("navigation", name="変更箇所ナビゲーション")
    content_flow = page.locator("[data-diff-display-mode]")
    expect(navigation).to_be_visible()
    total = int(navigation.get_attribute("data-diff-total") or "0")
    expect(page.locator('[data-diff-target][id^="diff-target-"]')).to_have_count(total)
    navigation_box = navigation.bounding_box()
    content_box = content_flow.bounding_box()
    assert navigation_box is not None
    assert content_box is not None
    assert navigation_box["x"] >= content_box["x"] + content_box["width"]
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "detail-diff",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_007_e2e_keeps_wide_content_clear_of_diff_navigation(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-007: 幅の広い本文が右側の変更箇所ナビゲーションと重ならないことを検証する。"""
    long_cells = tuple(
        f"column{index}" + ("UNBROKENVALUE" * 12) for index in range(1, 7)
    )
    changed_cells = (*long_cells[:-1], long_cells[-1] + "updated")
    old_site, new_site = _write_table_diff_sites(
        tmp_path,
        title="幅の広い差分内容",
        description="本文カラム内の横スクロールと右側ナビゲーションを確認する。",
        old_headers=tuple(f"header-{index}" for index in range(1, 7)),
        new_headers=tuple(f"header-{index}" for index in range(1, 7)),
        old_rows=(long_cells,),
        new_rows=(changed_cells,),
    )
    _open_table_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        runtime_name="adr-sc-007-wide-content-navigation",
    )

    navigation = page.get_by_role("navigation", name="変更箇所ナビゲーション")
    navigation_box = navigation.bounding_box()
    assert navigation_box is not None
    content_item_right_edges = page.locator(".content-flow > *").evaluate_all(
        "elements => elements.map(element => element.getBoundingClientRect().right)"
    )
    assert content_item_right_edges
    assert max(content_item_right_edges) <= navigation_box["x"]

    table_wrap = page.locator(".content-table-wrap").first
    table_wrap_box = table_wrap.bounding_box()
    assert table_wrap_box is not None
    assert table_wrap_box["x"] + table_wrap_box["width"] <= navigation_box["x"]
    table_overflow = table_wrap.evaluate(
        "element => ({ clientWidth: element.clientWidth, scrollWidth: element.scrollWidth })"
    )
    assert table_overflow["scrollWidth"] > table_overflow["clientWidth"]
    expect(table_wrap).to_have_css("overflow-x", "auto")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "wide-content-navigation",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
@pytest.mark.parametrize("export_mode", [False, True], ids=["online", "zip"])
@pytest.mark.parametrize("motion_preference", ["no-preference", "reduce"])
def test_adr_sc_007_e2e_scrolls_many_diff_navigation_to_last_marker(
    page: Page,
    live_server: _LiveServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
    export_mode: bool,
    motion_preference: Literal["no-preference", "reduce"],
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-007: 通常UIとZIPで移動完了後と文書末尾のレールを検証する。"""
    page.set_viewport_size({"width": 1366, "height": 900})
    page.emulate_media(reduced_motion=motion_preference)
    old_site, new_site = _write_many_diff_sites(tmp_path, diff_count=29)
    _open_generated_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        page_path=MANY_DIFF_PAGE_PATH,
        runtime_name="adr-sc-007-many-diff-navigation",
    )

    if export_mode:
        page.get_by_role("link", name="ページ一覧").click()
        archive_path = tmp_path / "many-diffs-review-package.zip"
        export_readonly_review_package(page, archive_path)
        extracted_directory = tmp_path / "many-diffs-review-package"
        with zipfile.ZipFile(archive_path) as archive:
            archive.extractall(extracted_directory)
        page.goto((extracted_directory / "index.html").resolve().as_uri())
        _page_link(page, MANY_DIFF_PAGE_PATH).click()
        assert page.url.startswith("file:")

    navigation = page.get_by_role("navigation", name="変更箇所ナビゲーション")
    controls = navigation.locator(".diff-navigation-controls")
    position = navigation.locator("[data-diff-navigation-position]")
    rail = navigation.locator("[data-diff-navigation-rail]")
    markers = rail.locator(".diff-navigation-marker")
    expect(markers).to_have_count(29)

    # 通常位置からsticky上端までスクロールし、画面内の高さ契約を計測する。
    navigation.evaluate(
        "element => window.scrollTo(0, element.offsetTop + element.offsetParent.offsetTop)"
    )
    page.wait_for_function(
        "element => Math.abs(element.getBoundingClientRect().top - 16) < 1",
        arg=navigation.element_handle(),
    )
    navigation_box = navigation.bounding_box()
    assert navigation_box is not None
    assert navigation_box["y"] >= 15
    assert navigation_box["y"] + navigation_box["height"] <= 884
    expect(controls).to_be_visible()
    expect(position).to_have_text("未選択 / 29")

    rail_metrics = rail.evaluate(
        "element => ({"
        "clientHeight: element.clientHeight, "
        "scrollHeight: element.scrollHeight, "
        "scrollTop: element.scrollTop"
        "})"
    )
    assert rail_metrics["clientHeight"] > 0
    assert rail_metrics["scrollHeight"] > rail_metrics["clientHeight"]
    assert rail_metrics["scrollTop"] == 0

    first_marker = markers.first
    last_marker = markers.last
    first_target = page.locator("#diff-target-1")
    last_target = page.locator("#diff-target-29")
    first_marker.click()
    expect(position).to_have_text("1 / 29")
    _wait_for_diff_target_scroll(page, first_target)
    last_marker.scroll_into_view_if_needed()
    last_marker.click()
    expect(position).to_have_text("29 / 29")
    _wait_for_diff_target_scroll(page, last_target)

    first_marker.scroll_into_view_if_needed()
    first_marker.focus()
    first_marker.press("Enter")
    expect(position).to_have_text("1 / 29")
    _wait_for_diff_target_scroll(page, first_target)
    last_marker.scroll_into_view_if_needed()
    last_marker.focus()
    last_marker.press("Space")
    expect(position).to_have_text("29 / 29")
    _wait_for_diff_target_scroll(page, last_target)

    expect(last_target).to_have_attribute(
        "aria-current",
        "location",
    )
    # 実移動後に文書末尾へ到達させ、stickyの親要素下端でも上部が欠けないことを確認する。
    page.evaluate(
        "window.scrollTo({top: document.documentElement.scrollHeight, behavior: 'instant'})"
    )
    _wait_for_diff_target_scroll(page, last_target)
    assert page.evaluate(
        "Math.abs(document.documentElement.scrollHeight - innerHeight - scrollY) < 1"
    )
    rail.evaluate("element => { element.scrollTop = element.scrollHeight; }")
    expect(last_target).to_be_in_viewport()

    scrolled_rail_metrics = rail.evaluate(
        "element => ({"
        "clientHeight: element.clientHeight, "
        "scrollHeight: element.scrollHeight, "
        "scrollTop: element.scrollTop"
        "})"
    )
    assert scrolled_rail_metrics["scrollTop"] > 0
    rail_box = rail.bounding_box()
    last_marker_box = last_marker.bounding_box()
    assert rail_box is not None
    assert last_marker_box is not None
    assert last_marker_box["y"] >= rail_box["y"]
    assert last_marker_box["y"] + last_marker_box["height"] <= (
        rail_box["y"] + rail_box["height"]
    )
    selected_navigation_box = navigation.bounding_box()
    assert selected_navigation_box is not None
    assert selected_navigation_box["y"] >= 15
    assert selected_navigation_box["y"] + selected_navigation_box["height"] <= 884
    expect(controls).to_be_in_viewport(ratio=1)
    expect(position).to_be_in_viewport(ratio=1)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        (
            "diff-navigation-many-diffs"
            if not export_mode and motion_preference == "no-preference"
            else f"diff-navigation-many-diffs-{'zip' if export_mode else 'online'}-{motion_preference}"
        ),
        full_page=False,
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_007_e2e_navigates_diff_targets_on_narrow_viewport(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-007: 狭い画面で差分移動、端点、fragmentとコメント復帰を検証する。"""
    page.set_viewport_size({"width": 760, "height": 900})
    _open_overview_detail(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-007-diff-navigation",
    )

    navigation = page.get_by_role("navigation", name="変更箇所ナビゲーション")
    content_flow = page.locator("[data-diff-display-mode]")
    position = navigation.locator("[data-diff-navigation-position]")
    first_button = navigation.get_by_role("button", name="先頭の差分")
    previous_button = navigation.get_by_role("button", name="前の差分")
    next_button = navigation.get_by_role("button", name="次の差分")
    total = int(navigation.get_attribute("data-diff-total") or "0")
    assert total > 1

    expect(page.locator('[data-diff-target][id^="diff-target-"]')).to_have_count(total)
    expect(position).to_have_text(f"未選択 / {total}")
    expect(first_button).to_be_enabled()
    expect(previous_button).to_be_disabled()
    expect(next_button).to_be_enabled()
    navigation_box = navigation.bounding_box()
    content_box = content_flow.bounding_box()
    assert navigation_box is not None
    assert content_box is not None
    assert navigation_box["y"] + navigation_box["height"] <= content_box["y"]

    next_button.click()

    first_target = page.locator("#diff-target-1")
    expect(position).to_have_text(f"1 / {total}")
    expect(first_button).to_be_disabled()
    expect(previous_button).to_be_disabled()
    expect(first_target).to_have_attribute("aria-current", "location")
    expect(first_target.get_by_text("選択中", exact=True)).to_have_count(0)
    assert first_target.evaluate("element => document.activeElement === element")
    assert urlparse(page.url).fragment == "diff-target-1"

    navigation.locator(".diff-navigation-marker").last.click()

    expect(position).to_have_text(f"{total} / {total}")
    expect(first_button).to_be_enabled()
    expect(previous_button).to_be_enabled()
    expect(next_button).to_be_disabled()

    first_button.click()
    next_button.click()
    selected_fragment = urlparse(page.url).fragment
    assert selected_fragment == "diff-target-2"

    page.reload()

    selected_target = page.locator(f"#{selected_fragment}")
    expect(position).to_have_text(f"2 / {total}")
    expect(selected_target).to_have_attribute("aria-current", "location")
    assert selected_target.evaluate("element => document.activeElement === element")

    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view-unified")).to_be_visible()

    assert urlparse(page.url).fragment == selected_fragment
    expect(page.locator(f"#{selected_fragment}")).to_have_attribute(
        "aria-current",
        "location",
    )

    first_button.click()
    _open_comment_form(page)
    page.get_by_placeholder("コメント").first.fill("Navigation E2E comment.")
    page.get_by_role("button", name="保存").first.click()

    assert urlparse(page.url).fragment == "diff-target-1"
    expect(page.locator("#diff-target-1")).to_have_attribute(
        "aria-current",
        "location",
    )
    expect(page.get_by_text("E2E Reviewer: Navigation E2E comment.")).to_be_visible()
    page.evaluate("window.scrollTo(0, 0)")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "diff-navigation-narrow",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-044")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_044_e2e_updates_diff_navigation_comment_counts(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-044: 通常UIと展開済みZIPのブロック別件数を検証する。"""
    _open_overview_detail(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-044-diff-comment-counts",
    )

    navigation = page.get_by_role("navigation", name="変更箇所ナビゲーション")
    markers = navigation.locator(".diff-navigation-marker")
    total = int(navigation.get_attribute("data-diff-total") or "0")
    assert total > 1
    first_marker = markers.first
    first_target = page.locator("#diff-target-1")
    status = first_target.get_attribute("data-diff-status")
    status_label = {"added": "追加", "deleted": "削除", "changed": "変更"}[str(status)]
    expect(first_marker).to_contain_text(f"1 {status_label}（0）")
    expect(first_marker).to_have_attribute(
        "aria-label",
        re.compile(rf"^1 / {total}、{status_label}差分、.+、コメント0件へ移動$"),
    )
    expect(markers.nth(1)).to_contain_text("（0）")

    first_marker.click()
    first_panel = page.locator(".comment-form").first
    for expected_count, body in enumerate(
        ("レール件数の1件目", "レール件数の2件目"),
        start=1,
    ):
        _open_comment_form(page, first_panel)
        first_panel.locator('textarea[name="body"]').fill(body)
        first_panel.get_by_role("button", name="保存").click()
        expect(page.locator("#diff-target-1")).to_have_attribute(
            "aria-current", "location"
        )
        expect(first_marker).to_contain_text(f"1 {status_label}（{expected_count}）")

    first_comment = page.locator(".comment-item", has_text="レール件数の1件目")
    first_comment.get_by_role("button", name="解決済みにする").click()
    expect(first_marker).to_contain_text(f"1 {status_label}（2）")
    expect(first_marker).to_have_attribute(
        "aria-label",
        re.compile(rf"^1 / {total}、{status_label}差分、.+、コメント2件へ移動$"),
    )
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "diff-navigation-comment-counts",
        scenario_id="ADR-SC-044",
    )

    second_comment = page.locator(".comment-item", has_text="レール件数の2件目")
    page.once("dialog", lambda dialog: dialog.accept())
    second_comment.get_by_role("button", name="削除").click()
    expect(first_marker).to_contain_text(f"1 {status_label}（1）")

    # ZIP内で複数件、1件、0件を同時に確認できるコメント分布へ整える。
    _open_comment_form(page, first_panel)
    first_panel.locator('textarea[name="body"]').fill("ZIPレール件数の2件目")
    first_panel.get_by_role("button", name="保存").click()
    expect(first_marker).to_contain_text(f"1 {status_label}（2）")

    second_marker = markers.nth(1)
    second_marker.click()
    second_panel = page.locator(".comment-form").nth(1)
    _open_comment_form(page, second_panel)
    second_panel.locator('textarea[name="body"]').fill("ZIPレール件数の1件目")
    second_panel.get_by_role("button", name="保存").click()
    expect(second_marker).to_contain_text("（1）")
    expect(markers.nth(2)).to_contain_text("（0）")

    page.set_viewport_size({"width": 760, "height": 900})
    expect(first_marker).to_be_visible()
    expect(first_marker).to_contain_text(f"1 {status_label}（2）")
    expect(navigation.locator("[data-diff-navigation-rail]")).to_have_css(
        "overflow-x", "auto"
    )

    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(
        page.get_by_role("heading", name="元画面比較: example/2.0/overview.html")
    ).to_be_visible()
    _show_original_review_info(page)
    expect(page.get_by_role("heading", name="コメント (1)")).to_be_visible()
    expect(page.locator("[data-diff-navigation]")).to_have_count(0)
    expect(page.locator(".diff-navigation-rail")).to_have_count(0)

    page.get_by_role("link", name="ページ一覧").click()
    archive_path = tmp_path / "adr-sc-044-review-package.zip"
    export_readonly_review_package(page, archive_path)
    extracted_directory = tmp_path / "adr-sc-044-review-package"
    extracted_directory.mkdir()
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(extracted_directory)

    page.goto((extracted_directory / "index.html").resolve().as_uri())
    _page_link(page, "example/2.0/overview.html").click()
    assert page.url.startswith("file:")

    package_navigation = page.get_by_role("navigation", name="変更箇所ナビゲーション")
    package_markers = package_navigation.locator(".diff-navigation-marker")
    package_total = int(package_navigation.get_attribute("data-diff-total") or "0")
    assert package_total >= 3
    expect(package_markers.nth(0)).to_contain_text("（2）")
    expect(package_markers.nth(1)).to_contain_text("（1）")
    expect(package_markers.nth(2)).to_contain_text("（0）")
    for marker_index, expected_count in enumerate((2, 1, 0)):
        expect(package_markers.nth(marker_index)).to_have_attribute(
            "aria-label",
            re.compile(
                rf"^{marker_index + 1} / {package_total}、.+差分、.+、"
                rf"コメント{expected_count}件へ移動$"
            ),
        )

    package_position = package_navigation.locator("[data-diff-navigation-position]")
    package_live = package_navigation.locator("[data-diff-navigation-live]")

    # レール項目、先頭、次、前の各操作で件数を含む選択通知を更新する。
    package_markers.nth(2).click()
    expect(package_position).to_have_text(f"3 / {package_total}")
    expect(package_live).to_contain_text("コメント0件を選択")
    page.get_by_role("button", name="先頭の差分").click()
    expect(package_position).to_have_text(f"1 / {package_total}")
    expect(package_live).to_contain_text("コメント2件を選択")
    page.get_by_role("button", name="次の差分").click()
    expect(package_position).to_have_text(f"2 / {package_total}")
    expect(package_live).to_contain_text("コメント1件を選択")
    page.get_by_role("button", name="次の差分").click()
    expect(package_position).to_have_text(f"3 / {package_total}")
    expect(package_live).to_contain_text("コメント0件を選択")
    page.get_by_role("button", name="前の差分").click()
    expect(package_position).to_have_text(f"2 / {package_total}")
    expect(package_live).to_contain_text("コメント1件を選択")


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-045")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_045_e2e_displays_long_diff_locations_without_overflow(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
) -> None:
    """ADR-SC-045: 長いファイル・見出し位置を両幅で安全に表示する。"""
    page.set_viewport_size({"width": 1366, "height": 900})
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    page_path = (
        "manual/" + "deep-" + "p" * 120 + "/review-context-with-a-long-file-name.html"
    )
    common_headings = ("階" * 200, "A" * 200, "節" * 200, "B" * 200, "項" * 200)
    shared_html = "".join(
        f"<h{level}>{heading}</h{level}>"
        for level, heading in enumerate(common_headings, start=1)
    )
    old_h6 = ("旧" * 200, "前" * 200)
    new_h6 = ("新" * 200, "後" * 200)
    for root, headings, side in (
        (old_site, old_h6, "変更前"),
        (new_site, new_h6, "変更後"),
    ):
        target = root / page_path
        target.parent.mkdir(parents=True)
        target.write_text(
            (
                '<html><body><article class="doc">'
                f"{shared_html}"
                f"<h6>{headings[0]}</h6><p>{side}の最初の本文</p>"
                f"<h6>{headings[1]}</h6><p>{side}の次の本文</p>"
                "<table><tr><th>項目</th><th>内容</th></tr>"
                f"<tr><td>境界確認</td><td>{side}の表セル</td></tr></table>"
                "</article></body></html>"
            ),
            encoding="utf-8",
        )

    _open_generated_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        page_path=page_path,
        runtime_name="adr-sc-045-long-diff-location",
    )

    location = page.locator(".change-block .diff-location").first
    page.locator(".change-block [data-diff-info] summary").first.click()
    expect(location).to_be_visible()
    expect(location).to_contain_text(page_path)
    for heading in (*common_headings, *old_h6, *new_h6):
        expect(location).to_contain_text(heading)
    marker = page.locator(".diff-navigation-marker").first
    marker_label = marker.get_attribute("aria-label") or ""
    assert page_path in marker_label
    assert common_headings[0] in marker_label
    assert old_h6[0] in marker_label
    assert new_h6[0] in marker_label

    ranges = location.locator("details.diff-location-range")
    assert ranges.count() >= 2
    summary = ranges.first.locator("summary")
    summary.focus()
    summary.press("Enter")
    expect(ranges.first).to_have_attribute("open", "")
    page.locator(".change-block [data-diff-info] > summary").first.click()
    table_block = page.locator(".table-diff-block")
    expect(table_block).to_be_visible()
    table_block.locator("[data-diff-info] > summary").click()
    expect(table_block.locator(".diff-location")).to_contain_text(page_path)
    _open_comment_form(page)
    page.locator(".change-block [data-diff-info] > summary").first.click()
    comment_form = page.locator(".comment-form").first
    expect(comment_form).to_be_visible()

    wide_metrics = page.evaluate("""() => {
          const root = document.documentElement;
          const content = document.querySelector('.content-flow').getBoundingClientRect();
          const navigation = document.querySelector('.diff-navigation').getBoundingClientRect();
          const bounded = Array.from(document.querySelectorAll(
            '.change-block, .table-diff-block, .comment-form'
          )).map(element => ({
            clientWidth: element.clientWidth,
            scrollWidth: element.scrollWidth,
            right: element.getBoundingClientRect().right
          }));
          return {
            clientWidth: root.clientWidth,
            scrollWidth: root.scrollWidth,
            contentRight: content.right,
            navigationLeft: navigation.left,
            bounded
          };
        }""")
    assert wide_metrics["scrollWidth"] <= wide_metrics["clientWidth"] + 1
    assert wide_metrics["contentRight"] <= wide_metrics["navigationLeft"] + 1
    assert all(
        element["scrollWidth"] <= element["clientWidth"] + 1
        and element["right"] <= wide_metrics["contentRight"] + 1
        for element in wide_metrics["bounded"]
    )
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "diff-location-long",
        scenario_id="ADR-SC-045",
    )

    page.set_viewport_size({"width": 760, "height": 900})
    expect(location).to_be_visible()
    narrow_metrics = page.evaluate("""() => {
          const root = document.documentElement;
          const content = document.querySelector('.content-flow').getBoundingClientRect();
          const navigation = document.querySelector('.diff-navigation').getBoundingClientRect();
          const bounded = Array.from(document.querySelectorAll(
            '.change-block, .table-diff-block, .comment-form'
          )).map(element => ({
            clientWidth: element.clientWidth,
            scrollWidth: element.scrollWidth,
            right: element.getBoundingClientRect().right
          }));
          return {
            clientWidth: root.clientWidth,
            scrollWidth: root.scrollWidth,
            navigationBottom: navigation.bottom,
            contentTop: content.top,
            contentRight: content.right,
            bounded
          };
        }""")
    assert narrow_metrics["scrollWidth"] <= narrow_metrics["clientWidth"] + 1
    assert narrow_metrics["navigationBottom"] <= narrow_metrics["contentTop"] + 1
    assert all(
        element["scrollWidth"] <= element["clientWidth"] + 1
        and element["right"] <= narrow_metrics["contentRight"] + 1
        for element in narrow_metrics["bounded"]
    )
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "diff-location-long-narrow",
        scenario_id="ADR-SC-045",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
@pytest.mark.parametrize(
    "case",
    TABLE_DIFF_CASES,
    ids=lambda case: case.screen_name,
)
def test_adr_sc_007_e2e_renders_table_boundary_diffs(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
    case: _TableDiffCase,
) -> None:
    """ADR-SC-007: 表のセル変更と境界位置の行追加・削除を画面証跡付きで検証する。"""
    old_site, new_site = _prepare_table_diff_sites(tmp_path, case)
    _open_table_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        runtime_name=f"adr-sc-007-{case.screen_name}",
    )

    expect(page.get_by_role("heading", name=case.title, exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="表差分")).to_be_visible()
    table = page.locator("table.content-table")
    expect(table).to_have_count(1)
    table_rows = table.locator("tr")
    expect(table_rows).to_have_count(max(len(case.old_rows), len(case.new_rows)) + 1)
    changed_rows = table.locator(
        ".content-table-row-added, "
        ".content-table-row-deleted, "
        ".content-table-row-changed"
    )
    expect(changed_rows).to_have_count(1)
    changed_row = table_rows.nth(case.expected_row_index)
    expect(changed_row).to_contain_text(case.changed_row_text)
    assert (
        f"content-table-row-{case.expected_status}"
        in (changed_row.get_attribute("class") or "").split()
    )

    for index in range(table_rows.count()):
        if index == case.expected_row_index:
            continue
        assert (
            "content-table-row-unchanged"
            in (table_rows.nth(index).get_attribute("class") or "").split()
        )

    if case.expected_status == "changed":
        changed_cells = changed_row.locator(".content-table-cell-changed")
        expect(changed_cells).to_have_count(1)
        expect(changed_cells).to_contain_text(case.old_cell_text or "")
        expect(changed_cells).to_contain_text(case.new_cell_text or "")
        expect(changed_row.locator(".content-table-cell-unchanged")).to_have_count(1)
    else:
        expect(
            changed_row.locator(f".content-table-cell-{case.expected_status}")
        ).to_have_count(2)

    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        case.screen_name,
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
@pytest.mark.parametrize(
    "case",
    TABLE_COLUMN_DIFF_CASES,
    ids=lambda case: case.screen_name,
)
def test_adr_sc_007_e2e_renders_table_column_boundary_diffs(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
    case: _TableColumnDiffCase,
) -> None:
    """ADR-SC-007: 表の境界位置の列追加・削除を画面証跡付きで検証する。"""
    old_site, new_site = _prepare_table_column_diff_sites(tmp_path, case)
    _open_table_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        runtime_name=f"adr-sc-007-{case.screen_name}",
    )

    expect(page.get_by_role("heading", name=case.title, exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="表差分")).to_be_visible()
    table = page.locator("table.content-table")
    expect(table).to_have_count(1)
    table_rows = table.locator("tr")
    expect(table_rows).to_have_count(len(case.expected_cell_texts))
    expect(table.locator(".content-table-row-changed")).to_have_count(
        len(case.expected_cell_texts)
    )
    expect(
        table.locator(".content-table-row-added, .content-table-row-deleted")
    ).to_have_count(0)

    expected_cell_count = max(len(case.old_headers), len(case.new_headers))
    for row_index, expected_text in enumerate(case.expected_cell_texts):
        row = table_rows.nth(row_index)
        cells = row.locator("th, td")
        expect(cells).to_have_count(expected_cell_count)
        target_cell = cells.nth(case.expected_cell_index)
        assert (
            f"content-table-cell-{case.expected_status}"
            in (target_cell.get_attribute("class") or "").split()
        )
        expect(target_cell).to_contain_text(expected_text)
        expect(
            target_cell.locator(f".table-cell-badge.status-{case.expected_status}")
        ).to_have_text(case.expected_status)
        expect(row.locator(".content-table-cell-unchanged")).to_have_count(
            expected_cell_count - 1
        )
        expect(row.locator(".content-table-cell-changed")).to_have_count(0)

    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        case.screen_name,
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_007_e2e_renders_inline_link_attribute_diffs(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 通常文章、複数リンク、表セル、技術詳細のリンク表示を検証する。"""
    old_site, new_site = _prepare_link_diff_sites(tmp_path)
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-007-inline-links")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "example/link-diffs.html").click()

    expect(page.get_by_role("heading", name="example/link-diffs.html")).to_be_visible()
    expect(
        page.locator(".content-text", has_text="Read 概要 before continuing.")
    ).to_be_visible()
    expect(page.locator(".inline-reference-link", has_text="概要")).to_be_visible()
    expect(page.get_by_role("link", name="概要")).to_have_count(0)
    expect(page.get_by_role("heading", name="リンク属性の変更").first).to_be_visible()
    duplicate_change = page.locator(".reference-change", has_text="同名").first
    expect(duplicate_change).to_contain_text("2件目")
    expect(duplicate_change.locator("dt", has_text="href")).to_be_visible()
    expect(duplicate_change.locator("dt", has_text="title")).to_have_count(0)
    table_change = page.locator(".reference-change", has_text="Target").first
    expect(table_change).to_contain_text("行 2 / 列 2")
    expect(
        page.locator(".content-table-cell-changed", has_text="Target")
    ).to_be_visible()
    technical_details = page.locator(
        "[data-diff-info] details.reference-technical-only"
    )
    expect(technical_details.first).not_to_have_attribute("open", "")
    assert technical_details.count() >= 1
    for content in page.locator(".content-text").all_inner_texts():
        assert "[link text=" not in content
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "inline-link-diffs",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_007_e2e_switches_changed_display_mode_and_preserves_comment(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-007: 統合表示の画面証跡とコメント保存後の表示モード維持を検証する。"""
    _open_overview_detail(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-007-diff-display-mode",
    )

    display_root = page.locator("[data-diff-display-mode]")
    changed_block = page.locator(".change-block-changed").first
    old_bubble = changed_block.locator(".change-bubble-old")
    new_bubble = changed_block.locator(".change-bubble-new")
    expect(display_root).to_have_attribute("data-diff-display-mode", "side-by-side")
    expect(page.get_by_role("link", name="左右比較")).to_have_attribute(
        "aria-current",
        "page",
    )
    old_box = old_bubble.bounding_box()
    new_box = new_bubble.bounding_box()
    assert old_box is not None
    assert new_box is not None
    assert abs(old_box["y"] - new_box["y"]) < 2

    page.get_by_role("link", name="統合表示").click()

    expect(display_root).to_have_attribute("data-diff-display-mode", "unified")
    expect(page.get_by_role("link", name="統合表示")).to_have_attribute(
        "aria-current",
        "page",
    )
    expect(page.get_by_role("heading", name="更新前（削除）").first).to_be_visible()
    expect(page.get_by_role("heading", name="更新後（追加）").first).to_be_visible()
    expect(page.locator(".inline-diff-deleted", has_text="old").first).to_be_visible()
    expect(page.locator(".inline-diff-added", has_text="new").first).to_be_visible()
    expect(page.get_by_role("heading", name="表差分")).to_be_visible()
    old_box = old_bubble.bounding_box()
    new_box = new_bubble.bounding_box()
    assert old_box is not None
    assert new_box is not None
    assert new_box["y"] >= old_box["y"] + old_box["height"] - 2
    assert "display_mode=unified" in page.url
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "detail-unified",
    )

    _open_comment_form(page)
    page.get_by_placeholder("コメント").first.fill("Unified E2E comment.")
    page.get_by_role("button", name="保存").first.click()

    expect(display_root).to_have_attribute("data-diff-display-mode", "unified")
    expect(page.get_by_text("E2E Reviewer: Unified E2E comment.")).to_be_visible()
    assert "display_mode=unified" in page.url


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_007_e2e_renders_deleted_and_updated_image_diffs(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-007: Playwrightで画像削除と画像ファイル更新の差分表示を検証する。"""
    _open_page_list(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-007-image-diffs",
    )

    _page_link(page, "example/2.0/image-updated.html").click()

    expect(
        page.get_by_role("heading", name="example/2.0/image-updated.html")
    ).to_be_visible()
    updated_block = page.locator(".change-block-changed", has_text="Status diagram")
    expect(updated_block).to_be_visible()
    expect(updated_block.locator(".asset-preview-image")).to_have_count(2)
    expect(updated_block.locator('img[alt="Status diagram"]')).to_have_count(2)
    expect(updated_block.get_by_text("画像ファイルの内容が変更された")).to_be_visible()
    expect(updated_block.locator(".asset-change-message code")).to_have_text(
        "_images/status-diagram.svg"
    )
    updated_technical = updated_block.locator(".asset-technical-details")
    expect(updated_technical).not_to_have_attribute("open", "")
    expect(
        updated_technical.locator(".asset-preview-meta dt", has_text="sha256").first
    ).not_to_be_visible()
    updated_technical.locator("summary").click()
    expect(
        updated_technical.locator(".asset-preview-meta dt", has_text="sha256")
    ).to_have_count(2)
    expect(
        updated_technical.locator(".asset-preview-meta dt", has_text="size")
    ).to_have_count(2)
    updated_technical.locator("summary").click()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "image-diffs",
    )

    page.get_by_role("link", name="ページ一覧").click()
    _page_link(page, "example/2.0/image-removed.html").click()

    expect(
        page.get_by_role("heading", name="example/2.0/image-removed.html")
    ).to_be_visible()
    deleted_block = page.locator(
        ".change-block-deleted",
        has_text="Deprecated architecture",
    )
    expect(deleted_block).to_be_visible()
    expect(deleted_block.locator(".asset-preview-image")).to_have_count(1)
    expect(deleted_block.locator('img[alt="Deprecated architecture"]')).to_be_visible()
    expect(deleted_block.get_by_text("削除された画像")).to_be_visible()
    expect(deleted_block.locator(".asset-change-message code")).to_have_text(
        "_images/deprecated-architecture.svg"
    )
    deleted_technical = deleted_block.locator(".asset-technical-details")
    expect(deleted_technical).not_to_have_attribute("open", "")
    expect(
        deleted_technical.locator(".asset-preview-meta dt", has_text="sha256")
    ).not_to_be_visible()
    expect(
        deleted_technical.locator(".asset-preview-meta dt", has_text="size")
    ).not_to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_007_e2e_saves_comment_and_preserves_filter(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-007: Playwrightでコメント保存と状態フィルター維持を検証する。"""
    _open_overview_detail(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-007-comment",
        include_unchanged=True,
    )

    _open_comment_form(page)
    page.get_by_placeholder("コメント").first.fill("E2E review comment.")
    page.get_by_role("button", name="保存").first.click()

    expect(
        page.get_by_role("heading", name="example/2.0/overview.html")
    ).to_be_visible()
    expect(page.get_by_text("E2E Reviewer: E2E review comment.")).to_be_visible()
    expect(page.get_by_text("1 comments")).to_be_visible()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "detail-comment-saved",
    )

    page.get_by_role("link", name="ページ一覧").click()

    expect(page.get_by_text("14 pages")).to_be_visible()
    expect(page.get_by_role("checkbox", name="unchanged")).to_be_checked()
    expect(_page_link(page, "example/2.0/glossary.html")).to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_ORIGINAL_COMPARE)
def test_adr_sc_007_e2e_shows_original_compare_iframes(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-007: Playwrightで元画面比較の変更前後iframeを検証する。"""
    _open_overview_detail(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-007-original-compare",
    )

    page.get_by_role("link", name="元画面比較").click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    expect(
        page.get_by_role("heading", name="元画面比較: example/2.0/overview.html")
    ).to_be_visible()
    expect(page.get_by_role("heading", name="変更前")).to_be_visible()
    expect(page.get_by_role("heading", name="変更後")).to_be_visible()
    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    expect(old_frame.get_by_text("The old overview describes")).to_be_visible()
    expect(new_frame.get_by_text("The new overview describes")).to_be_visible()
    expect(old_frame.locator('[data-adr-diff-status="changed"]').first).to_be_visible()
    expect(new_frame.locator('[data-adr-diff-status="changed"]').first).to_be_visible()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_ORIGINAL_COMPARE,
        "original-compare",
    )
    page.get_by_role("button", name="集中モード", exact=True).click()
    expect(page.get_by_role("group", name="集中モードの操作")).to_be_visible()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_ORIGINAL_COMPARE,
        "original-compare-focus",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-027")
def test_adr_sc_027_e2e_toggles_original_block_highlights_and_opens_detail(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
) -> None:
    """ADR-SC-027: 元画面強調の切替、差分選択、詳細遷移を検証する。"""
    _open_overview_detail(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-027-original-highlights",
    )
    page.get_by_role("link", name="元画面比較").click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    toggle = page.locator("[data-original-highlight-toggle]")
    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    old_change = old_frame.locator(
        'p[data-adr-diff-status="changed"]',
        has_text="The old overview describes",
    )
    new_change = new_frame.locator(
        'p[data-adr-diff-status="changed"]',
        has_text="The new overview describes",
    )

    expect(toggle).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="その他", exact=True).click()
    expect(page.get_by_text("追加", exact=True)).to_be_visible()
    expect(page.get_by_text("削除", exact=True)).to_be_visible()
    expect(
        page.get_by_label("差分状態の凡例").get_by_text("変更", exact=True)
    ).to_be_visible()
    page.keyboard.press("Escape")
    expect(old_change).to_be_visible()
    expect(new_change).to_be_visible()
    expect(
        old_frame.locator('[data-adr-diff-status="added"]:not([data-adr-diff-gap])')
    ).to_have_count(0)
    expect(
        new_frame.locator('[data-adr-diff-status="deleted"]:not([data-adr-diff-gap])')
    ).to_have_count(0)
    expect(
        old_frame.locator(
            '.adr-original-gap-marker[data-adr-diff-status="added"]'
        ).first
    ).to_be_attached()
    old_diff_id = old_change.get_attribute("data-adr-diff-id")
    assert old_diff_id
    expect(new_change).to_have_attribute(
        "data-adr-diff-id",
        old_diff_id,
    )

    compare_url = page.url
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "false")
    expect(old_frame.locator("html")).to_have_attribute(
        "data-adr-diff-highlights",
        "off",
    )
    assert old_change.get_attribute("tabindex") is None
    old_change.click()
    assert page.url == compare_url

    toggle.click()
    target_index = old_change.get_attribute("data-adr-diff-target")
    assert target_index is not None
    old_change.press("Enter")
    expect(
        page.get_by_role("heading", name="元画面比較: example/2.0/overview.html")
    ).to_be_visible()
    assert page.url.endswith(f"#diff-target-{target_index}")
    expect(old_change).to_have_attribute("aria-current", "location")
    expect(new_change).to_have_attribute("aria-current", "location")

    new_change.click()
    expect(new_change).to_have_attribute("aria-current", "location")
    new_change.press("Space")
    assert page.url.endswith(f"#diff-target-{target_index}")

    _show_original_review_info(page)
    page.get_by_role("link", name="この差分の詳細を開く").click()
    expect(
        page.get_by_role("heading", name="example/2.0/overview.html")
    ).to_be_visible()
    assert page.url.endswith(f"#diff-target-{target_index}")


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-028")
def test_adr_sc_028_e2e_shows_japanese_and_inline_markup_diffs(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
) -> None:
    """ADR-SC-028: 元画面の日本語・語句差分とインライン構造を確認する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    old_site.joinpath("inline.html").write_text(
        """
        <html><body><article class="doc">
          <h1>元画面の細粒度差分</h1>
          <h2>設定手順</h2>
          <p>設定値を<strong>手動</strong>保存する。<br>
            <em>Use legacy mode.</em>
            <a href="guide.html">ガイド旧版</a>
            <a class="attachment" href="old.pdf" download>資料A</a>
          </p>
          <ul><li>手動処理</li></ul>
        </article></body></html>
        """,
        encoding="utf-8",
    )
    new_site.joinpath("inline.html").write_text(
        """
        <html><body><article class="doc">
          <h1>元画面の細粒度差分</h1>
          <h2>自動設定手順</h2>
          <p>設定値を<strong>自動</strong>保存する。<br>
            <em>Use modern mode.</em>
            <a href="guide.html">ガイド新版</a>
            <a class="attachment" href="new.pdf" download>資料B</a>
          </p>
          <ul><li>自動処理</li></ul>
        </article></body></html>
        """,
        encoding="utf-8",
    )
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-028-inline-overlay")

    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "inline.html").click()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    old_deleted = old_frame.locator('[data-adr-inline-diff-status="deleted"]')
    new_added = new_frame.locator('[data-adr-inline-diff-status="added"]')
    expect(old_deleted).to_have_count(5)
    expect(new_added).to_have_count(6)
    assert old_deleted.all_text_contents() == ["手", "legacy", "旧", "A", "手"]
    assert new_added.all_text_contents() == [
        "自動",
        "自",
        "modern",
        "新",
        "B",
        "自",
    ]
    expect(old_frame.locator("p > strong")).to_have_text("手動")
    expect(new_frame.locator("p > em")).to_have_text("Use modern mode.")
    expect(new_frame.locator('a[href="guide.html"]')).to_have_text("ガイド新版")
    expect(new_frame.locator('a.attachment[href="new.pdf"][download]')).to_have_text(
        "資料B"
    )
    expect(new_frame.locator("p > br")).to_have_count(1)

    added_character = new_added.nth(1)
    expect(added_character).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")
    expect(page.locator("[data-original-compare]")).to_have_attribute(
        "data-original-enhanced", ""
    )
    page.locator("[data-original-highlight-toggle]").click()
    expect(new_frame.locator("html")).to_have_attribute(
        "data-adr-diff-highlights",
        "off",
    )
    expect(added_character).to_have_css("background-color", "rgba(0, 0, 0, 0)")


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-029")
@pytest.mark.screen(SCREEN_ID_ORIGINAL_COMPARE)
def test_adr_sc_029_e2e_shows_original_code_line_states_and_numbers(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
) -> None:
    """ADR-SC-029: 元画面コードの側別行状態、行番号、横スクロールを確認する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    long_old = 'payload = "&lt;script&gt;' + "x" * 320 + '"'
    long_new = 'payload = "&lt;safe&gt;' + "x" * 320 + '"'
    old_site.joinpath("code.html").write_text(
        "<html><head><style>pre{overflow-x:auto;white-space:pre}</style></head>"
        '<body><article class="doc"><h1>コード行差分</h1><pre><code>'
        f"start()\ndeleted()\n\nsame()\n{long_old}\nend()\n"
        "</code></pre></article></body></html>",
        encoding="utf-8",
    )
    new_site.joinpath("code.html").write_text(
        "<html><head><style>pre{overflow-x:auto;white-space:pre}</style></head>"
        '<body><article class="doc"><h1>コード行差分</h1><pre><code>'
        f"start()\n\nsame()\nadded()\n{long_new}\nend()\n"
        "</code></pre></article></body></html>",
        encoding="utf-8",
    )
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-029-code-overlay")

    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "code.html").click()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    old_lines = old_frame.locator(".adr-original-code-line")
    new_lines = new_frame.locator(".adr-original-code-line")
    expect(old_lines).to_have_count(6)
    expect(new_lines).to_have_count(6)
    expect(old_frame.locator('[data-adr-code-line-status="deleted"]')).to_have_text(
        "deleted()"
    )
    expect(new_frame.locator('[data-adr-code-line-status="added"]')).to_have_text(
        "added()"
    )
    expect(old_frame.locator('[data-adr-code-line-status="changed"]')).to_have_count(1)
    expect(new_frame.locator('[data-adr-code-line-status="changed"]')).to_have_count(1)
    expect(
        old_frame.locator('[data-adr-code-line-status="placeholder"]')
    ).to_have_count(0)
    expect(
        new_frame.locator('[data-adr-code-line-status="placeholder"]')
    ).to_have_count(0)
    assert old_lines.evaluate_all(
        "elements => elements.map(element => element.dataset.adrCodeLineNumber)"
    ) == [str(index) for index in range(1, 7)]
    assert new_lines.evaluate_all(
        "elements => elements.map(element => element.dataset.adrCodeLineNumber)"
    ) == [str(index) for index in range(1, 7)]
    expect(old_lines.nth(4)).to_have_attribute("aria-label", re.compile(r"行 5、変更"))
    assert old_frame.locator("pre").evaluate(
        "element => element.scrollWidth > element.clientWidth"
    )
    expect(old_frame.locator("script")).to_have_count(0)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_ORIGINAL_COMPARE,
        "original-code-lines",
        scenario_id="ADR-SC-029",
    )

    changed_line = new_frame.locator('[data-adr-code-line-status="changed"]')
    expect(changed_line).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")
    expect(page.locator("[data-original-compare]")).to_have_attribute(
        "data-original-enhanced", ""
    )
    page.locator("[data-original-highlight-toggle]").click()
    expect(new_frame.locator("html")).to_have_attribute(
        "data-adr-diff-highlights",
        "off",
    )
    expect(changed_line).to_have_css("background-color", "rgba(0, 0, 0, 0)")
    assert (
        changed_line.evaluate(
            "element => getComputedStyle(element, '::before').display"
        )
        == "none"
    )
    expect(changed_line).not_to_have_attribute("aria-label", re.compile(r".+"))


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-030")
@pytest.mark.parametrize(
    "case",
    TABLE_DIFF_CASES,
    ids=lambda case: case.screen_name,
)
def test_adr_sc_030_e2e_maps_existing_table_row_cases_to_original_dom(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
    case: _TableDiffCase,
) -> None:
    """ADR-SC-030: 1セル変更と境界位置の行追加・削除を実在DOMだけへ表示する。"""
    old_site, new_site = _prepare_table_diff_sites(tmp_path, case)
    _open_table_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        runtime_name=f"adr-sc-030-{case.screen_name}",
    )
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    expect(old_frame.locator("table tr:not(.adr-original-gap-row)")).to_have_count(
        len(case.old_rows) + 1
    )
    expect(new_frame.locator("table tr:not(.adr-original-gap-row)")).to_have_count(
        len(case.new_rows) + 1
    )

    if case.expected_status == "changed":
        old_row = old_frame.locator("table tr").filter(has_text=case.changed_row_text)
        new_row = new_frame.locator("table tr").filter(has_text=case.changed_row_text)
        expect(old_row).to_have_attribute("data-adr-diff-status", "changed")
        expect(new_row).to_have_attribute("data-adr-diff-status", "changed")
        expect(old_row.locator('[data-adr-table-cell-status="changed"]')).to_have_count(
            1
        )
        expect(new_row.locator('[data-adr-table-cell-status="changed"]')).to_have_count(
            1
        )
        expect(old_row.locator('[data-adr-table-cell-status="changed"]')).to_have_text(
            case.old_cell_text or ""
        )
        expect(new_row.locator('[data-adr-table-cell-status="changed"]')).to_have_text(
            case.new_cell_text or ""
        )
        expect(old_frame.locator("[data-adr-table-cell-status]")).to_have_count(1)
        expect(new_frame.locator("[data-adr-table-cell-status]")).to_have_count(1)
        return

    target_frame = new_frame if case.expected_status == "added" else old_frame
    opposite_frame = old_frame if case.expected_status == "added" else new_frame
    target_row = target_frame.locator("table tr").filter(has_text=case.changed_row_text)
    expect(target_row).to_have_count(1)
    expect(target_row).to_have_attribute(
        "data-adr-diff-status",
        case.expected_status,
    )
    expect(
        target_row.locator(f'[data-adr-table-cell-status="{case.expected_status}"]')
    ).to_have_count(2)
    expect(opposite_frame.get_by_text(case.changed_row_text, exact=True)).to_have_count(
        0
    )
    expect(opposite_frame.locator("[data-adr-table-cell-status]")).to_have_count(0)
    gap_marker = opposite_frame.locator(
        f'.adr-original-gap-marker[data-adr-diff-status="{case.expected_status}"]'
    )
    expect(gap_marker).to_have_count(1)
    expect(gap_marker).to_contain_text(
        "追加位置" if case.expected_status == "added" else "削除位置"
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-030")
@pytest.mark.parametrize(
    "case",
    TABLE_COLUMN_DIFF_CASES,
    ids=lambda case: case.screen_name,
)
def test_adr_sc_030_e2e_maps_existing_table_column_cases_to_original_dom(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
    case: _TableColumnDiffCase,
) -> None:
    """ADR-SC-030: 境界位置の列追加・削除を後続セルへ連鎖させず表示する。"""
    old_site, new_site = _prepare_table_column_diff_sites(tmp_path, case)
    _open_table_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        runtime_name=f"adr-sc-030-{case.screen_name}",
    )
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    old_rows = old_frame.locator("table tr")
    new_rows = new_frame.locator("table tr")
    row_count = len(case.expected_cell_texts)
    expect(old_rows).to_have_count(row_count)
    expect(new_rows).to_have_count(row_count)
    expect(old_frame.locator('tr[data-adr-diff-status="changed"]')).to_have_count(
        row_count
    )
    expect(new_frame.locator('tr[data-adr-diff-status="changed"]')).to_have_count(
        row_count
    )

    target_rows = new_rows if case.expected_status == "added" else old_rows
    opposite_rows = old_rows if case.expected_status == "added" else new_rows
    target_cell_count = (
        len(case.new_headers)
        if case.expected_status == "added"
        else len(case.old_headers)
    )
    opposite_cell_count = (
        len(case.old_headers)
        if case.expected_status == "added"
        else len(case.new_headers)
    )
    for row_index, expected_text in enumerate(case.expected_cell_texts):
        target_cells = target_rows.nth(row_index).locator("th, td")
        opposite_cells = opposite_rows.nth(row_index).locator("th, td")
        expect(target_cells).to_have_count(target_cell_count)
        expect(opposite_cells).to_have_count(opposite_cell_count)
        target_cell = target_cells.nth(case.expected_cell_index)
        expect(target_cell).to_have_attribute(
            "data-adr-table-cell-status",
            case.expected_status,
        )
        expect(target_cell).to_have_text(expected_text)
        expect(
            target_rows.nth(row_index).locator("[data-adr-table-cell-status]")
        ).to_have_count(1)
        expect(
            opposite_rows.nth(row_index).locator("[data-adr-table-cell-status]")
        ).to_have_count(0)


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-030")
@pytest.mark.screen(SCREEN_ID_ORIGINAL_COMPARE)
def test_adr_sc_030_e2e_preserves_adjacent_rich_tables_and_toggle(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
) -> None:
    """ADR-SC-030: 連続表、複合セル、リンク、画像とON/OFFを元レイアウトで確認する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    old_site.joinpath("example/rich-tables.html").write_text(
        _original_rich_table_html("old"),
        encoding="utf-8",
    )
    new_site.joinpath("example/rich-tables.html").write_text(
        _original_rich_table_html("new"),
        encoding="utf-8",
    )
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-030-rich-tables")

    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "example/rich-tables.html").click()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    expect(old_frame.locator("table")).to_have_count(2)
    expect(new_frame.locator("table")).to_have_count(2)
    expect(old_frame.locator("table").nth(0).locator("tr")).to_have_count(3)
    expect(new_frame.locator("table").nth(0).locator("tr")).to_have_count(3)
    expect(old_frame.locator('caption[data-adr-diff-status="changed"]')).to_have_text(
        "Table 1. Old services"
    )
    expect(new_frame.locator('caption[data-adr-diff-status="changed"]')).to_have_text(
        "Table 1. New services"
    )
    old_rich_cell = (
        old_frame.locator("table").nth(0).locator("tbody tr").first.locator("td").nth(1)
    )
    new_rich_cell = (
        new_frame.locator("table").nth(0).locator("tbody tr").first.locator("td").nth(1)
    )
    expect(old_rich_cell).to_have_attribute("data-adr-table-cell-status", "changed")
    expect(new_rich_cell).to_have_attribute("data-adr-table-cell-status", "changed")
    expect(old_rich_cell.locator("p > a")).to_have_attribute("href", "guide.html")
    expect(old_rich_cell.locator("br")).to_have_count(1)
    expect(old_rich_cell.locator("ul > li")).to_have_count(1)
    expect(old_rich_cell.locator("img")).to_have_attribute("alt", "Diagram")
    expect(
        old_frame.locator("table").nth(1).locator("tbody td").nth(1)
    ).to_have_attribute(
        "data-adr-table-cell-status",
        "changed",
    )
    expect(
        new_frame.locator("table").nth(1).locator("tbody td").nth(1)
    ).to_have_attribute(
        "data-adr-table-cell-status",
        "changed",
    )
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_ORIGINAL_COMPARE,
        "original-table-cells",
        scenario_id="ADR-SC-030",
    )

    expect(old_rich_cell).to_have_attribute("aria-label", re.compile(r"変更セル"))
    page.locator("[data-original-highlight-toggle]").click()
    expect(old_frame.locator("html")).to_have_attribute(
        "data-adr-diff-highlights",
        "off",
    )
    expect(old_rich_cell).to_have_attribute("aria-label", "Original detail cell")
    assert (
        old_rich_cell.evaluate("element => getComputedStyle(element).outlineStyle")
        == "none"
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-031")
@pytest.mark.screen(SCREEN_ID_ORIGINAL_COMPARE)
def test_adr_sc_031_e2e_shows_safe_original_change_reason_panel(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
) -> None:
    """ADR-SC-031: 元画面のリンク理由、技術詳細、安全な導線を確認する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    shared_style = """
      <style>
        body{font-family:system-ui;margin:28px;color:#24292f;background:#fff}
        article{max-width:620px} h1{font-size:26px} p{padding:18px;border:1px solid #d0d7de}
        a{color:#0969da} code{background:#f6f8fa;padding:2px 5px}
      </style>
    """
    old_site.joinpath("reasons.html").write_text(
        f"""<html><head>{shared_style}</head><body><article class="doc">
        <h1>変更理由の確認</h1>
        <p>参照先: <a href="javascript:dangerous()" title="旧ガイド" target="_blank">ガイド</a></p>
        <p><strong>手動</strong>で設定し、<code>review</code>を実行する。</p>
        </article></body></html>""",
        encoding="utf-8",
    )
    new_site.joinpath("reasons.html").write_text(
        f"""<html><head>{shared_style}</head><body><article class="doc">
        <h1>変更理由の確認</h1>
        <p>参照先: <a href="guide.html" title="新ガイド" rel="help">ガイド</a></p>
        <p><em>自動</em>で設定し、<code>review</code>を実行する。</p>
        </article></body></html>""",
        encoding="utf-8",
    )
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-031-change-reasons")

    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "reasons.html").click()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    _show_original_review_info(page)
    expect(page.get_by_role("heading", name="変更理由")).to_be_visible()
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    changed_link_paragraph = new_frame.locator(
        'p[data-adr-diff-status="changed"]'
    ).first
    expect(changed_link_paragraph).to_be_visible()
    changed_link_paragraph.hover()

    normal_reasons = page.locator("[data-original-reason-list]").first
    expect(page.locator("[data-original-reason-current]")).to_have_text(
        "変更後の変更差分"
    )
    expect(normal_reasons).to_contain_text("リンク「ガイド」のhref")
    expect(normal_reasons).to_contain_text("javascript:dangerous()")
    expect(normal_reasons).to_contain_text("guide.html")
    expect(page.locator('a[href^="javascript:"]')).to_have_count(0)
    technical = page.locator("[data-original-reason-technical]")
    expect(technical).to_be_visible()
    expect(technical).not_to_have_attribute("open", "")
    expect(page.locator("[data-original-reason-detail-link]")).to_have_attribute(
        "href",
        re.compile(r"#diff-target-\d+$"),
    )
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_ORIGINAL_COMPARE,
        "original-change-reasons",
        scenario_id="ADR-SC-031",
    )

    technical.locator("summary").click()
    expect(page.locator("[data-original-reason-technical-list]")).to_contain_text(
        "完全な属性"
    )
    technical.locator("summary").click()

    page.locator("[data-original-highlight-toggle]").click()
    expect(page.locator("[data-original-reason-empty]")).to_have_text(
        "差分ハイライトがOFFのため、変更理由も非表示である。"
    )
    expect(page.locator("[data-original-reason-content]")).to_be_hidden()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-032")
@pytest.mark.screen(SCREEN_ID_ORIGINAL_COMPARE)
def test_adr_sc_032_e2e_navigates_and_comments_in_original_view(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
) -> None:
    """ADR-SC-032: 元画面の移動、コメント共有、選択復帰を検証する。"""
    old_site, new_site = _write_original_review_sites(tmp_path)
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-032-original-review")

    # 移動完了を即時計測できるよう、reduced motion経路を利用する。
    page.emulate_media(reduced_motion="reduce")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "review.html").click()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    position = page.locator("[data-original-navigation-position]")
    selected_id = page.locator("[data-original-navigation-id]")
    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    old_first = old_frame.locator('[data-adr-diff-target="1"]')
    new_first = new_frame.locator('[data-adr-diff-target="1"]')
    old_second = old_frame.locator('[data-adr-diff-target="2"]')
    new_second = new_frame.locator('[data-adr-diff-target="2"]')

    expect(position).to_have_text("未選択 / 2")
    expect(selected_id).to_have_text("なし")
    # 先頭選択中も同じ差分位置へ再移動できる。
    expect(page.get_by_role("button", name="先頭")).to_be_enabled()
    expect(page.get_by_role("button", name="前へ")).to_be_disabled()
    expect(page.get_by_role("button", name="次へ")).to_be_enabled()
    expect(old_first).not_to_have_attribute("data-adr-diff-selected", "true")
    expect(new_first).not_to_have_attribute("data-adr-diff-selected", "true")
    assert (
        old_frame.locator("body").evaluate(
            "body => body.ownerDocument.defaultView.scrollY"
        )
        == 0
    )
    assert (
        new_frame.locator("body").evaluate(
            "body => body.ownerDocument.defaultView.scrollY"
        )
        == 0
    )

    assert not page.url.endswith("#diff-target-1")
    page.get_by_role("button", name="次へ").click()
    expect(position).to_have_text("1 / 2")
    expect(old_first).to_have_attribute("data-adr-diff-selected", "true")
    expect(new_first).to_have_attribute("data-adr-diff-selected", "true")
    expect(selected_id).not_to_have_text("なし")
    page.get_by_role("button", name="次へ").click()
    expect(position).to_have_text("2 / 2")
    expect(page.get_by_role("button", name="次へ")).to_be_disabled()
    expect(page.get_by_role("button", name="先頭")).to_be_enabled()
    expect(old_second).to_have_attribute("data-adr-diff-selected", "true")
    expect(new_second).to_have_attribute("data-adr-diff-selected", "true")
    expect(old_second).to_be_in_viewport()
    expect(new_second).to_be_in_viewport()
    _assert_original_target_starts_at_scroll_margin(old_second)
    _assert_original_target_starts_at_scroll_margin(new_second)
    assert (
        old_frame.locator("body").evaluate(
            "body => body.ownerDocument.defaultView.scrollY"
        )
        > 0
    )
    assert (
        new_frame.locator("body").evaluate(
            "body => body.ownerDocument.defaultView.scrollY"
        )
        > 0
    )
    assert page.evaluate("window.scrollY") == 0
    expect(new_second).to_be_focused()
    assert page.url.endswith("#diff-target-2")

    page.get_by_role("button", name="先頭").click()
    expect(position).to_have_text("1 / 2")
    expect(old_first).to_be_in_viewport()
    expect(new_first).to_be_in_viewport()
    _assert_original_target_starts_at_scroll_margin(old_first)
    _assert_original_target_starts_at_scroll_margin(new_first)
    page.get_by_role("button", name="次へ").click()
    expect(position).to_have_text("2 / 2")
    expect(old_second).to_be_in_viewport()
    expect(new_second).to_be_in_viewport()
    _assert_original_target_starts_at_scroll_margin(old_second)
    _assert_original_target_starts_at_scroll_margin(new_second)

    _show_original_review_info(page)
    page.get_by_label("コメントを追加").fill("元画面で確認したコメント")
    with page.expect_navigation(wait_until="load"):
        page.get_by_role("button", name="コメントを保存").click()
    expect(page.get_by_role("heading", name="元画面比較: review.html")).to_be_visible()
    expect(position).to_have_text("2 / 2")
    expect(page.locator("span[data-original-comment-count]")).to_have_text("1")
    expect(
        page.locator(".comment-body", has_text="元画面で確認したコメント")
    ).to_be_visible()
    expect(page.get_by_text("E2E Reviewer")).to_be_visible()
    assert page.url.endswith("#diff-target-2")

    page.get_by_role("button", name="前へ").click()
    expect(position).to_have_text("1 / 2")
    expect(old_first).to_have_attribute("data-adr-diff-selected", "true")
    expect(new_first).to_have_attribute("data-adr-diff-selected", "true")
    expect(old_first).to_be_in_viewport()
    expect(new_first).to_be_in_viewport()
    _assert_original_target_starts_at_scroll_margin(old_first)
    _assert_original_target_starts_at_scroll_margin(new_first)
    page.get_by_role("button", name="次へ").click()
    expect(old_second).to_be_in_viewport()
    expect(new_second).to_be_in_viewport()
    _assert_original_target_starts_at_scroll_margin(old_second)
    _assert_original_target_starts_at_scroll_margin(new_second)

    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_ORIGINAL_COMPARE,
        "original-review-integration",
        scenario_id="ADR-SC-032",
    )

    page.locator("[data-original-highlight-toggle]").click()
    expect(
        page.locator(".comment-body", has_text="元画面で確認したコメント")
    ).to_be_visible()
    expect(new_second).not_to_have_attribute("data-adr-diff-selected", "true")
    page.locator("[data-original-highlight-toggle]").click()
    expect(new_second).to_have_attribute("data-adr-diff-selected", "true")

    page.get_by_role("link", name="この差分の詳細を開く").click()
    expect(page.get_by_role("heading", name="review.html")).to_be_visible()
    _show_detail_comment_region(
        page, page.locator(".comment-body", has_text="元画面で確認したコメント")
    )
    expect(
        page.locator(".comment-body", has_text="元画面で確認したコメント")
    ).to_be_visible()
    assert page.url.endswith("#diff-target-2")

    page.go_back()
    expect(page.get_by_role("heading", name="元画面比較: review.html")).to_be_visible()
    expect(position).to_have_text("2 / 2")
    page.get_by_role("button", name="前へ").click()
    expect(position).to_have_text("1 / 2")
    old_first.press("Enter")
    new_first.press("Space")
    expect(old_first).to_have_attribute("aria-current", "location")
    expect(new_first).to_have_attribute("aria-current", "location")
    assert page.url.endswith("#diff-target-1")


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-032")
def test_adr_sc_032_e2e_scrolls_both_sides_to_added_and_deleted_gap_markers(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
) -> None:
    """ADR-SC-032: 追加・削除時も欠落側の位置ガイドへ同期移動する。"""
    old_site, new_site = _write_original_gap_review_sites(tmp_path)
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-032-gap-markers")
    page.emulate_media(reduced_motion="reduce")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "gaps.html").click()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    position = page.locator("[data-original-navigation-position]")
    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    old_deleted = old_frame.get_by_text("削除される段落", exact=True)
    new_deleted_gap = new_frame.locator(
        '.adr-original-gap-marker[data-adr-diff-status="deleted"]'
    )
    old_added_gap = old_frame.locator(
        '.adr-original-gap-marker[data-adr-diff-status="added"]'
    )
    new_added = new_frame.get_by_text("追加される段落", exact=True)

    expect(position).to_have_text("未選択 / 2")
    page.get_by_role("button", name="次へ").click()
    expect(position).to_have_text("1 / 2")
    expect(old_deleted).to_have_attribute("data-adr-diff-selected", "true")
    expect(new_deleted_gap).to_have_attribute("data-adr-diff-selected", "true")
    expect(new_deleted_gap).to_contain_text("削除位置")

    page.get_by_role("button", name="次へ").click()
    expect(position).to_have_text("2 / 2")
    expect(old_added_gap).to_have_attribute("data-adr-diff-selected", "true")
    expect(new_added).to_have_attribute("data-adr-diff-selected", "true")
    expect(old_added_gap).to_contain_text("追加位置")
    _assert_original_target_starts_at_scroll_margin(old_added_gap)
    _assert_original_target_starts_at_scroll_margin(new_added)
    expect(new_added).to_be_focused()
    assert (
        old_added_gap.evaluate("element => getComputedStyle(element).borderTopStyle")
        == "solid"
    )

    page.get_by_role("button", name="前へ").click()
    expect(position).to_have_text("1 / 2")
    _assert_original_target_starts_at_scroll_margin(old_deleted)
    _assert_original_target_starts_at_scroll_margin(new_deleted_gap)
    expect(old_deleted).to_be_focused()
    assert (
        new_deleted_gap.evaluate("element => getComputedStyle(element).borderTopStyle")
        == "dashed"
    )
    assert page.evaluate("window.scrollY") == 0

    page.locator("[data-original-highlight-toggle]").click()
    assert (
        new_deleted_gap.evaluate("element => getComputedStyle(element).display")
        == "none"
    )
    page.locator("[data-original-highlight-toggle]").click()
    assert (
        new_deleted_gap.evaluate("element => getComputedStyle(element).display")
        == "block"
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-039")
def test_adr_sc_039_e2e_edits_and_deletes_comments_in_both_views(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
) -> None:
    """ADR-SC-039: 両画面の編集、キャンセル、確認付き削除を検証する。"""
    old_site, new_site = _write_original_review_sites(tmp_path)
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-039-comments")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "review.html").click()
    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    _open_comment_form(page)
    page.get_by_placeholder("コメント").first.fill("Original E2E comment")
    page.get_by_role("button", name="保存").first.click()

    expect(page.get_by_role("heading", name="review.html")).to_be_visible()
    expect(page.locator("[data-diff-display-mode]")).to_have_attribute(
        "data-diff-display-mode", "unified"
    )
    detail_comment = page.locator(".comment-item", has_text="Original E2E comment")
    expect(detail_comment).to_be_visible()
    original_updated_at = (
        detail_comment.locator("time").nth(1).get_attribute("datetime")
    )
    assert original_updated_at is not None

    untouched_panel = page.locator(".comment-form").nth(1)
    _open_comment_form(page, untouched_panel)
    untouched_panel.locator('textarea[name="body"]').fill("Untouched E2E comment")
    untouched_panel.get_by_role("button", name="保存").click()
    expect(
        page.locator(".comment-body", has_text="Untouched E2E comment")
    ).to_be_visible()
    detail_comment = page.locator(".comment-item", has_text="Original E2E comment")

    _show_detail_comment_region(page, detail_comment)
    detail_comment.get_by_role("button", name="編集").click()
    detail_edit_form = detail_comment.locator("[data-comment-edit-form]")
    expect(detail_edit_form).to_be_visible()
    expect(detail_edit_form.locator('textarea[name="body"]')).to_be_focused()
    detail_edit_form.locator('textarea[name="body"]').fill("Cancelled draft")
    detail_edit_form.get_by_role("button", name="キャンセル").click()
    expect(detail_edit_form).to_be_hidden()
    expect(detail_comment.locator(".comment-body")).to_have_text("Original E2E comment")
    expect(detail_comment.get_by_text("Cancelled draft")).to_have_count(0)
    expect(detail_comment.locator("time").nth(1)).to_have_attribute(
        "datetime", original_updated_at
    )

    detail_comment.get_by_role("button", name="編集").click()
    safe_script_text = '<script>alert("safe")</script> detail edit'
    detail_edit_form.locator('textarea[name="body"]').fill(f"  {safe_script_text}  ")
    detail_edit_form.get_by_role("button", name="保存").click()

    expect(page.get_by_role("heading", name="review.html")).to_be_visible()
    detail_comment = page.locator(".comment-item", has_text="detail edit")
    expect(detail_comment.locator(".comment-body")).to_have_text(safe_script_text)
    expect(detail_comment.locator("script")).to_have_count(0)
    edited_at = detail_comment.locator("time").nth(1).get_attribute("datetime")
    assert edited_at is not None
    assert edited_at != original_updated_at
    assert page.url.endswith("#diff-target-1")

    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(page.get_by_role("heading", name="元画面比較: review.html")).to_be_visible()
    expect(page.locator("[data-original-navigation-position]")).to_have_text("1 / 2")
    _show_original_review_info(page)
    original_comment = page.locator(".original-comment", has_text="detail edit")
    expect(original_comment).to_be_visible()
    original_comment.get_by_role("button", name="編集").click()
    original_edit_form = original_comment.locator("[data-comment-edit-form]")
    original_edit_form.locator('textarea[name="body"]').fill("Edited in original view")
    original_edit_form.get_by_role("button", name="保存").click()

    expect(page.get_by_role("heading", name="元画面比較: review.html")).to_be_visible()
    original_comment = page.locator(
        ".original-comment", has_text="Edited in original view"
    )
    expect(original_comment).to_be_visible()
    expect(page.locator("span[data-original-comment-count]")).to_have_text("1")
    assert "display_mode=unified" in page.url
    assert page.url.endswith("#diff-target-1")

    page.once("dialog", lambda dialog: dialog.dismiss())
    original_comment.get_by_role("button", name="削除").click()
    expect(original_comment).to_be_visible()
    expect(page.locator("span[data-original-comment-count]")).to_have_text("1")

    page.once("dialog", lambda dialog: dialog.accept())
    original_comment.get_by_role("button", name="削除").click()
    expect(page.get_by_role("heading", name="元画面比較: review.html")).to_be_visible()
    expect(page.locator("span[data-original-comment-count]")).to_have_text("0")
    expect(page.get_by_text("この差分のコメントはない。")).to_be_visible()
    expect(page.get_by_text("Edited in original view")).to_have_count(0)
    assert "display_mode=unified" in page.url
    assert page.url.endswith("#diff-target-1")

    page.get_by_role("button", name="次へ").click()
    expect(page.locator("span[data-original-comment-count]")).to_have_text("1")
    expect(
        page.locator(".comment-body", has_text="Untouched E2E comment")
    ).to_be_visible()
    assert page.url.endswith("#diff-target-2")


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-042")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
@pytest.mark.screen(SCREEN_ID_ORIGINAL_COMPARE)
def test_adr_sc_042_e2e_resolves_and_reopens_comments_in_both_views(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
) -> None:
    """ADR-SC-042: 差分詳細で解決し元画面比較で未解決へ戻す。"""
    old_site, new_site = _write_original_review_sites(tmp_path)
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-042-comment-status")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "review.html").click()
    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view-unified")).to_be_visible()

    first_panel = page.locator(".comment-form").first
    _open_comment_form(page, first_panel)
    first_panel.locator('textarea[name="body"]').fill("Resolve this E2E comment")
    first_panel.get_by_role("button", name="保存").click()
    second_panel = page.locator(".comment-form").nth(1)
    _open_comment_form(page, second_panel)
    second_panel.locator('textarea[name="body"]').fill("Untouched E2E comment")
    second_panel.get_by_role("button", name="保存").click()

    expect(page.locator("[data-diff-display-mode]")).to_have_attribute(
        "data-diff-display-mode", "unified"
    )
    expect(page.get_by_text("2 comments", exact=True)).to_be_visible()
    target_comment = page.locator(".comment-item", has_text="Resolve this E2E comment")
    untouched_comment = page.locator(".comment-item", has_text="Untouched E2E comment")
    _show_detail_comment_region(page, target_comment)
    expect(target_comment).to_have_attribute("data-comment-status", "open")
    expect(target_comment.get_by_text("未解決（open）", exact=True)).to_be_visible()
    expect(target_comment.get_by_role("button", name="解決済みにする")).to_be_visible()
    expect(untouched_comment).to_have_attribute("data-comment-status", "open")
    original_created_at = (
        target_comment.locator("time").nth(0).get_attribute("datetime")
    )
    original_updated_at = (
        target_comment.locator("time").nth(1).get_attribute("datetime")
    )
    assert original_created_at is not None
    assert original_updated_at is not None

    target_comment.get_by_role("button", name="解決済みにする").click()

    expect(page.get_by_role("heading", name="review.html")).to_be_visible()
    expect(page.locator("[data-diff-display-mode]")).to_have_attribute(
        "data-diff-display-mode", "unified"
    )
    expect(page.locator("[data-diff-navigation-position]")).to_have_text("1 / 2")
    expect(page.get_by_text("2 comments", exact=True)).to_be_visible()
    target_comment = page.locator(".comment-item", has_text="Resolve this E2E comment")
    expect(target_comment).to_have_attribute("data-comment-status", "resolved")
    expect(
        target_comment.get_by_text("解決済み（resolved）", exact=True)
    ).to_be_visible()
    expect(target_comment.get_by_role("button", name="未解決へ戻す")).to_be_visible()
    expect(target_comment.locator("strong")).to_have_text("E2E Reviewer")
    expect(target_comment.locator(".comment-body")).to_have_text(
        "Resolve this E2E comment"
    )
    expect(target_comment.locator("time").nth(0)).to_have_attribute(
        "datetime", original_created_at
    )
    resolved_updated_at = (
        target_comment.locator("time").nth(1).get_attribute("datetime")
    )
    assert resolved_updated_at is not None
    assert resolved_updated_at != original_updated_at
    expect(
        page.locator(".comment-item", has_text="Untouched E2E comment")
    ).to_have_attribute("data-comment-status", "open")
    assert "display_mode=unified" in page.url
    assert page.url.endswith("#diff-target-1")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_DIFF_DETAIL,
        "comment-status-resolved",
        scenario_id="ADR-SC-042",
    )

    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    expect(page.get_by_role("heading", name="元画面比較: review.html")).to_be_visible()
    expect(page.locator("[data-original-navigation-position]")).to_have_text("1 / 2")
    expect(page.locator("span[data-original-comment-count]")).to_have_text("1")
    _show_original_review_info(page)
    original_comment = page.locator(
        ".original-comment", has_text="Resolve this E2E comment"
    )
    expect(original_comment).to_have_attribute("data-comment-status", "resolved")
    expect(
        original_comment.get_by_text("解決済み（resolved）", exact=True)
    ).to_be_visible()
    expect(original_comment.get_by_role("button", name="未解決へ戻す")).to_be_visible()
    assert "display_mode=unified" in page.url
    assert page.url.endswith("#diff-target-1")

    original_comment.get_by_role("button", name="未解決へ戻す").click()

    expect(page.get_by_role("heading", name="元画面比較: review.html")).to_be_visible()
    expect(page.locator("[data-original-navigation-position]")).to_have_text("1 / 2")
    expect(page.locator("span[data-original-comment-count]")).to_have_text("1")
    original_comment = page.locator(
        ".original-comment", has_text="Resolve this E2E comment"
    )
    expect(original_comment).to_have_attribute("data-comment-status", "open")
    expect(original_comment.get_by_text("未解決（open）", exact=True)).to_be_visible()
    expect(
        original_comment.get_by_role("button", name="解決済みにする")
    ).to_be_visible()
    expect(original_comment.locator("strong")).to_have_text("E2E Reviewer")
    expect(original_comment.locator(".comment-body")).to_have_text(
        "Resolve this E2E comment"
    )
    expect(original_comment.locator("time").nth(0)).to_have_attribute(
        "datetime", original_created_at
    )
    reopened_updated_at = (
        original_comment.locator("time").nth(1).get_attribute("datetime")
    )
    assert reopened_updated_at is not None
    assert reopened_updated_at != resolved_updated_at
    assert "display_mode=unified" in page.url
    assert page.url.endswith("#diff-target-1")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_ORIGINAL_COMPARE,
        "comment-status-open",
        scenario_id="ADR-SC-042",
    )

    page.get_by_role("button", name="次へ").click()
    expect(page.locator("[data-original-navigation-position]")).to_have_text("2 / 2")
    expect(page.locator("span[data-original-comment-count]")).to_have_text("1")
    untouched_original = page.locator(
        ".original-comment", has_text="Untouched E2E comment"
    )
    expect(untouched_original).to_have_attribute("data-comment-status", "open")
    expect(untouched_original.get_by_text("未解決（open）", exact=True)).to_be_visible()
    page.get_by_role("link", name="この差分の詳細を開く").click()
    expect(page.get_by_text("2 comments", exact=True)).to_be_visible()
    expect(page.locator("[data-diff-display-mode]")).to_have_attribute(
        "data-diff-display-mode", "unified"
    )
    assert page.url.endswith("#diff-target-2")


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-043")
def test_adr_sc_043_e2e_shows_comment_datetimes_in_jst(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
) -> None:
    """ADR-SC-043: 両コメント画面で機械可読値とJST表示を確認する。"""
    _open_overview_detail(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-043-comment-datetime",
        include_unchanged=False,
    )
    _open_comment_form(page)
    page.get_by_placeholder("コメント").first.fill("JST datetime E2E comment")
    page.get_by_role("button", name="保存").first.click()

    detail_comment = page.locator(".comment-item", has_text="JST datetime E2E comment")
    expect(detail_comment).to_be_visible()
    detail_values: list[str] = []
    for index in range(2):
        time_element = detail_comment.locator("time").nth(index)
        machine_value = time_element.get_attribute("datetime")
        assert machine_value is not None
        detail_values.append(machine_value)
        expect(time_element).to_have_text(
            server_module.format_comment_datetime(machine_value)
        )
        expect(time_element).to_have_text(
            re.compile(r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2} JST$")
        )

    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    expect(
        page.get_by_role("heading", name="元画面比較: example/2.0/overview.html")
    ).to_be_visible()
    _show_original_review_info(page)
    original_comment = page.locator(
        ".original-comment", has_text="JST datetime E2E comment"
    )
    expect(original_comment).to_be_visible()
    for index, machine_value in enumerate(detail_values):
        time_element = original_comment.locator("time").nth(index)
        expect(time_element).to_have_attribute("datetime", machine_value)
        expect(time_element).to_have_text(
            server_module.format_comment_datetime(machine_value)
        )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-032")
def test_adr_sc_032_e2e_scrolls_to_start_of_long_block_mid_document(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
) -> None:
    """ADR-SC-032: 文中にある縦長差分ブロックの先頭へ移動する。"""
    old_site, new_site = _write_long_original_review_sites(tmp_path)
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-032-long-block")

    # iframe内の移動完了後の座標を同期的に検証する。
    page.emulate_media(reduced_motion="reduce")
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "long-review.html").click()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    position = page.locator("[data-original-navigation-position]")
    old_frame = page.frame_locator('iframe[title="変更前の元画面"]')
    new_frame = page.frame_locator('iframe[title="変更後の元画面"]')
    old_long_block = old_frame.locator('[data-adr-diff-target="3"]')
    new_long_block = new_frame.locator('[data-adr-diff-target="3"]')

    expect(position).to_have_text("未選択 / 4")
    for target in (old_long_block, new_long_block):
        initial_metrics = target.evaluate("""element => ({
              height: element.getBoundingClientRect().height,
              top: element.getBoundingClientRect().top,
              viewportHeight: element.ownerDocument.defaultView.innerHeight
            })""")
        assert initial_metrics["height"] > initial_metrics["viewportHeight"]
        assert initial_metrics["top"] > initial_metrics["viewportHeight"]

    for index in range(1, 4):
        page.get_by_role("button", name="次へ").click()
        expect(position).to_have_text(f"{index} / 4")
    _assert_long_original_target_starts_in_view(old_long_block)
    _assert_long_original_target_starts_in_view(new_long_block)
    assert page.evaluate("window.scrollY") == 0
    expect(new_long_block).to_be_focused()

    page.get_by_role("button", name="次へ").click()
    expect(position).to_have_text("4 / 4")
    page.get_by_role("button", name="前へ").click()
    expect(position).to_have_text("3 / 4")
    _assert_long_original_target_starts_in_view(old_long_block)
    _assert_long_original_target_starts_in_view(new_long_block)


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-033")
@pytest.mark.screen(SCREEN_ID_ORIGINAL_COMPARE)
def test_adr_sc_033_e2e_toggles_original_review_info_and_preserves_state(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
) -> None:
    """ADR-SC-033: 初期OFFと、ONにした後の入力・選択・遷移状態を検証する。"""
    old_site, new_site = _write_original_review_sites(tmp_path)
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-033-review-info")

    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "review.html").click()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    review_toggle = page.get_by_role("button", name="変更理由・コメントを表示する")
    review_panel = page.locator("[data-original-review-info]")
    frame_layout = page.locator(".original-compare-layout")
    highlight_toggle = page.locator("[data-original-highlight-toggle]")
    position = page.locator("[data-original-navigation-position]")
    comment_body = page.get_by_label("コメントを追加")
    expect(review_toggle).to_have_attribute("aria-pressed", "false")
    expect(review_panel).to_be_hidden()
    expect(highlight_toggle).to_have_attribute("aria-pressed", "true")
    initial_frame_box = frame_layout.bounding_box()
    assert initial_frame_box is not None
    assert "review_info=" not in page.url

    _show_original_review_info(page)
    expect(review_panel).to_be_visible()
    visible_frame_box = frame_layout.bounding_box()
    assert visible_frame_box is not None
    assert visible_frame_box["y"] > initial_frame_box["y"]
    assert visible_frame_box["height"] < initial_frame_box["height"]
    assert "review_info=visible" in page.url

    expect(comment_body).to_be_disabled()
    expect(review_panel.locator("[data-original-reason-empty]")).to_have_text(
        "差分を選択してください。"
    )
    expect(review_panel.locator("[data-original-comment-list]")).to_have_text(
        "差分を選択してください。"
    )
    page.get_by_role("button", name="次へ").click()
    expect(comment_body).to_be_enabled()
    comment_body.fill("切替中の入力を保持する")
    page.get_by_role("button", name="次へ").click()
    expect(position).to_have_text("2 / 2")
    selected_id = page.locator("[data-original-navigation-id]").inner_text()

    review_toggle.click()
    expect(review_toggle).to_have_attribute("aria-pressed", "false")
    expect(review_panel).to_be_hidden()
    expect(highlight_toggle).to_have_attribute("aria-pressed", "true")
    expect(position).to_have_text("2 / 2")
    assert page.locator("[data-original-navigation-id]").inner_text() == selected_id
    assert "review_info=" not in page.url
    assert frame_layout.bounding_box() == initial_frame_box

    review_toggle.click()
    expect(review_panel).to_be_visible()
    expect(comment_body).to_have_value("切替中の入力を保持する")
    expect(position).to_have_text("2 / 2")
    page.get_by_role("button", name="コメントを保存").click()
    expect(review_panel).to_be_visible()
    expect(review_panel.locator(".comment-body")).to_have_text("切替中の入力を保持する")
    expect(position).to_have_text("2 / 2")
    assert "review_info=visible" in page.url
    page.reload()
    expect(review_toggle).to_have_attribute("aria-pressed", "true")
    page.get_by_role("link", name="差分詳細", exact=True).click()
    expect(page.get_by_role("heading", name="review.html")).to_be_visible()
    assert "review_info=visible" in page.url
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(review_toggle).to_have_attribute("aria-pressed", "true")
    expect(position).to_have_text("2 / 2")
    review_toggle.click()
    expect(review_panel).to_be_hidden()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_ORIGINAL_COMPARE,
        "original-review-info-hidden",
        scenario_id="ADR-SC-033",
    )

    page.reload()
    expect(review_toggle).to_have_attribute("aria-pressed", "false")
    expect(review_panel).to_be_hidden()
    expect(position).to_have_text("2 / 2")
    page.get_by_role("link", name="差分詳細", exact=True).click()
    expect(page.get_by_role("heading", name="review.html")).to_be_visible()
    assert "review_info=" not in page.url
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(review_toggle).to_have_attribute("aria-pressed", "false")
    expect(review_panel).to_be_hidden()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.screen(SCREEN_ID_REVIEW_TARGET_INPUT)
def test_adr_sc_007_e2e_compare_form_shows_processing_and_blocks_duplicate_submit(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-007: Playwrightで比較フォームの処理中表示と連続submit抑止を検証する。"""
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-007-compare-processing")

    page.add_init_script("window.fetch = () => new Promise(() => {});")
    page.goto(live_server.url)
    expect(page.get_by_role("heading", name="レビュー対象")).to_be_visible()
    expect(page.get_by_text(f"v{__version__}", exact=True)).to_be_visible()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_REVIEW_TARGET_INPUT,
        "review-target-input",
    )
    page.get_by_label("変更前サイト").fill(str(SAMPLE_DIR / "old-site"))
    page.get_by_label("変更後サイト").fill(str(SAMPLE_DIR / "new-site"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()

    expect(page.get_by_role("status")).to_have_text("比較ジョブを開始しています。")
    expect(page.get_by_role("button", name="比較中")).to_be_disabled()
    assert page.locator("[data-compare-form]").get_attribute("aria-busy") == "true"
    duplicate_submit_prevented = page.evaluate("""
        () => {
          const form = document.querySelector("[data-compare-form]");
          const event = new Event("submit", { bubbles: true, cancelable: true });
          form.dispatchEvent(event);
          return event.defaultPrevented;
        }
        """)
    assert duplicate_submit_prevented is True
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_REVIEW_TARGET_INPUT,
        "compare-processing",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-026")
@pytest.mark.screen(SCREEN_ID_COMPARISON_PROGRESS)
def test_adr_sc_026_e2e_reloads_idempotent_progress_and_opens_result(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """ADR-SC-026: 実ジョブの進捗、冪等再送、再読込、完了遷移を確認する。"""
    old_site, new_site = _write_progress_sites(tmp_path)
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-026-progress")
    first_page_started = threading.Event()
    release_first_page = threading.Event()
    original_timed_page_summary = server_module._timed_page_summary

    def pause_first_page(*args: Any, **kwargs: Any) -> Any:
        """最初のページ要約だけを進捗画面確認用の同期点で待機する。

        Args:
            args: 元のページ要約関数へ渡す位置引数。
            kwargs: 元のページ要約関数へ渡すキーワード引数。

        Returns:
            元のページ要約関数が返した要約と計測値。
        """
        if not first_page_started.is_set():
            first_page_started.set()
            release_first_page.wait(timeout=10)
            context = server_module.current_job_context()
            if context is not None:
                context.raise_if_cancelled()
        return original_timed_page_summary(*args, **kwargs)

    monkeypatch.setattr(server_module, "_timed_page_summary", pause_first_page)
    posted_bodies: list[str] = []

    def remember_comparison_request(request: Any) -> None:
        """ブラウザが送った比較開始本文を冪等再送の検証用に保持する。

        Args:
            request: Playwrightから通知されたHTTPリクエスト。
        """
        if request.method == "POST" and request.url.endswith("/comparison-jobs"):
            posted_bodies.append(request.post_data or "")

    page.on("request", remember_comparison_request)
    try:
        page.goto(live_server.url)
        page.get_by_label("変更前サイト").fill(str(old_site))
        page.get_by_label("変更後サイト").fill(str(new_site))
        page.get_by_label("コメントDB").fill(str(db_path))
        page.get_by_label("担当者").fill("E2E Reviewer")
        page.get_by_role("button", name="比較").click()

        assert first_page_started.wait(timeout=COMPARISON_JOB_START_TIMEOUT_SECONDS)
        expect(page.get_by_role("heading", name="比較進捗")).to_be_visible()
        progress = page.locator('[data-screen-id="ADR-UI-005"]')
        expect(progress).to_be_visible()
        expect(progress.get_by_role("heading", name="ページ比較")).to_be_visible()
        expect(progress.get_by_text("4工程中3工程目", exact=True)).to_be_visible()
        expect(progress.get_by_text("0 / 3", exact=True)).to_be_visible()
        assert progress.get_attribute("aria-busy") == "true"
        assert str(tmp_path) not in progress.inner_text()
        progress_url = page.url
        job_id = urlparse(progress_url).path.rsplit("/", 1)[-1]
        _capture_screenshot(
            page,
            e2e_artifact_dir,
            browser_name,
            SCREEN_ID_COMPARISON_PROGRESS,
            "generated-sites-progress",
            scenario_id="ADR-SC-026",
        )

        page.reload()
        expect(page.get_by_role("heading", name="比較進捗")).to_be_visible()
        assert page.url == progress_url
        expect(page.get_by_text("0 / 3", exact=True)).to_be_visible()
        assert posted_bodies
        duplicate = page.request.post(
            f"{live_server.url}/comparison-jobs",
            data=posted_bodies[0],
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert duplicate.status == 200
        duplicate_payload = duplicate.json()
        assert duplicate_payload["created"] is False
        assert duplicate_payload["job_id"] == job_id

        release_first_page.set()
        expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
            timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
        )
        expect(page.get_by_text("3 pages")).to_be_visible()
    finally:
        release_first_page.set()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_e2e_shows_git_asciidoc_conversion_total(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADR-SC-026: 単一AsciiDocの存在する2版をHTML生成総数へ表示する。"""
    repository = tmp_path / "git-asciidoc-progress"
    repository.mkdir()
    _run_git(repository, "init")
    _run_git(repository, "config", "user.email", "e2e@example.com")
    _run_git(repository, "config", "user.name", "E2E Test")
    source = repository / "guide.adoc"
    source.write_text("= Guide\n\nBefore paragraph.\n", encoding="utf-8")
    _run_git(repository, "add", "guide.adoc")
    _run_git(repository, "commit", "-m", "before")
    source.write_text("= Guide\n\nAfter paragraph.\n", encoding="utf-8")
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-026-git-asciidoc")
    conversion_started = threading.Event()
    release_conversion = threading.Event()
    original_prepare = server_module.prepare_git_comparison

    def pause_converter(*args: Any, **kwargs: Any) -> Any:
        """最初のHTML変換を進捗表示の同期点で待機する。

        Args:
            args: Asciidoctor変換へ渡す位置引数。
            kwargs: Asciidoctor変換へ渡すキーワード引数。

        Returns:
            実際のAsciidoctor変換結果。
        """
        if not conversion_started.is_set():
            logging.getLogger("markup_diff_review.asciidoctor_runtime").warning(
                "synthetic conversion diagnostic"
            )
            conversion_started.set()
            release_conversion.wait(timeout=COMPARISON_JOB_START_TIMEOUT_SECONDS)
            context = server_module.current_job_context()
            if context is not None:
                context.raise_if_cancelled()
        return convert_asciidoc(*args, **kwargs)

    def prepare_with_pause(*args: Any, **kwargs: Any) -> Any:
        """実際のGit比較へ同期点付きconverterを注入する。

        Args:
            args: 単一AsciiDoc比較へ渡す位置引数。
            kwargs: 単一AsciiDoc比較へ渡すキーワード引数。

        Returns:
            作成済み比較セッション。
        """
        return original_prepare(*args, **kwargs, converter=pause_converter)

    monkeypatch.setattr(server_module, "prepare_git_comparison", prepare_with_pause)
    caplog.set_level(logging.INFO, logger="markup_diff_review")
    try:
        page.goto(live_server.url)
        page.get_by_role("radio", name="Git管理の文書").check()
        page.get_by_label("文書ファイル").fill(str(source))
        page.get_by_label("コメントDB").fill(str(db_path))
        page.get_by_role("button", name="比較").click()

        assert conversion_started.wait(timeout=COMPARISON_JOB_START_TIMEOUT_SECONDS)
        expect(page.get_by_role("heading", name="比較進捗")).to_be_visible()
        expect(page.get_by_role("heading", name="比較用HTML生成")).to_be_visible()
        expect(page.get_by_text("5工程中3工程目", exact=True)).to_be_visible()
        expect(page.get_by_text("0 / 2", exact=True)).to_be_visible()
        with pytest.raises(AssertionError, match="timeout_ms=200") as timeout_error:
            _expect_git_comparison_completed(page, caplog, timeout=200)
        diagnostic = str(timeout_error.value)
        assert "step=1/5" in diagnostic
        assert "step=2/5" in diagnostic
        assert "step=3/5 name=比較用HTML生成" in diagnostic
        assert "elapsed_seconds=" in diagnostic
        assert "synthetic conversion diagnostic" in diagnostic
        release_conversion.set()
        expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
            timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
        )
        expect(_page_link(page, "guide.html")).to_be_visible()
    finally:
        release_conversion.set()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_e2e_shows_git_revision_conversion_and_page_totals(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """ADR-SC-026: 2リビジョンのA/M/Dに対応する変換総数を表示する。"""
    repository = tmp_path / "git-revision-progress"
    repository.mkdir()
    _run_git(repository, "init", "-b", "main")
    _run_git(repository, "config", "user.email", "e2e@example.com")
    _run_git(repository, "config", "user.name", "E2E Test")
    (repository / "modified.adoc").write_text(
        "= Modified\n\nBefore paragraph.\n",
        encoding="utf-8",
    )
    (repository / "deleted.adoc").write_text(
        "= Deleted\n\nDeleted paragraph.\n",
        encoding="utf-8",
    )
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "before")
    before_commit = _git_output(repository, "rev-parse", "HEAD")
    (repository / "modified.adoc").write_text(
        "= Modified\n\nAfter paragraph.\n",
        encoding="utf-8",
    )
    (repository / "deleted.adoc").unlink()
    (repository / "added.adoc").write_text(
        "= Added\n\nAdded paragraph.\n",
        encoding="utf-8",
    )
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "after")
    after_commit = _git_output(repository, "rev-parse", "HEAD")
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-026-git-revisions")
    conversion_started = threading.Event()
    release_conversion = threading.Event()
    original_prepare = server_module.prepare_git_revision_comparison

    def pause_converter(*args: Any, **kwargs: Any) -> Any:
        """最初のリビジョンHTML変換を進捗表示の同期点で待機する。

        Args:
            args: Asciidoctor変換へ渡す位置引数。
            kwargs: Asciidoctor変換へ渡すキーワード引数。

        Returns:
            実際のAsciidoctor変換結果。
        """
        if not conversion_started.is_set():
            conversion_started.set()
            release_conversion.wait(timeout=COMPARISON_JOB_START_TIMEOUT_SECONDS)
            context = server_module.current_job_context()
            if context is not None:
                context.raise_if_cancelled()
        return convert_asciidoc(*args, **kwargs)

    def prepare_with_pause(*args: Any, **kwargs: Any) -> Any:
        """実際の2リビジョン比較へ同期点付きconverterを注入する。

        Args:
            args: 2リビジョン比較へ渡す位置引数。
            kwargs: 2リビジョン比較へ渡すキーワード引数。

        Returns:
            作成済み比較セッション。
        """
        return original_prepare(*args, **kwargs, converter=pause_converter)

    monkeypatch.setattr(
        server_module,
        "prepare_git_revision_comparison",
        prepare_with_pause,
    )
    try:
        page.goto(live_server.url)
        page.get_by_role("radio", name="Gitの2リビジョンを比較").check()
        page.get_by_label("Gitリポジトリ").fill(str(repository))
        page.get_by_label("比較元リビジョン").fill(before_commit)
        page.get_by_label("比較先リビジョン").fill(after_commit)
        page.get_by_label("コメントDB").fill(str(db_path))
        page.get_by_role("button", name="比較").click()

        assert conversion_started.wait(timeout=COMPARISON_JOB_START_TIMEOUT_SECONDS)
        expect(page.get_by_role("heading", name="比較進捗")).to_be_visible()
        expect(page.get_by_role("heading", name="比較用HTML生成")).to_be_visible()
        expect(page.get_by_text("6工程中4工程目", exact=True)).to_be_visible()
        expect(page.get_by_text("0 / 4", exact=True)).to_be_visible()
        release_conversion.set()
        expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
            timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
        )
        expect(page.get_by_text("3 pages")).to_be_visible()
    finally:
        release_conversion.set()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_e2e_starts_git_revisions_without_javascript(
    browser: Browser,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
) -> None:
    """ADR-SC-026: JavaScriptなしでも2ブランチ比較を進捗画面へ送る。"""
    repository = tmp_path / "git-revision-html-fallback"
    repository.mkdir()
    _run_git(repository, "init", "-b", "main")
    _run_git(repository, "config", "user.email", "e2e@example.com")
    _run_git(repository, "config", "user.name", "E2E Test")
    source = repository / "guide.adoc"
    source.write_text("= Guide\n\nBefore paragraph.\n", encoding="utf-8")
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "before")
    _run_git(repository, "branch", "before")
    source.write_text("= Guide\n\nAfter paragraph.\n", encoding="utf-8")
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "after")
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-026-html-fallback")
    context = browser.new_context(
        java_script_enabled=False,
        locale="ja-JP",
        viewport={"width": 1366, "height": 900},
    )
    fallback_page = context.new_page()
    try:
        fallback_page.goto(
            f"{live_server.url}/?comparison_mode=git_revisions&restore_only=1"
        )
        fallback_page.get_by_label("Gitリポジトリ").fill(str(repository))
        fallback_page.get_by_label("比較元リビジョン").fill("before")
        fallback_page.get_by_label("比較先リビジョン").fill("main")
        fallback_page.get_by_label("コメントDB").fill(str(db_path))
        fallback_page.get_by_role("button", name="比較").click()

        expect(fallback_page.get_by_role("heading", name="比較進捗")).to_be_visible()
        assert "/comparison-jobs/" in fallback_page.url
        assert not fallback_page.locator("body").inner_text().lstrip().startswith("{")
        job_id = urlparse(fallback_page.url).path.rsplit("/", 1)[-1]
        completed_job: dict[str, Any] | None = None
        for _ in range(100):
            state_response = fallback_page.request.get(
                f"{live_server.url}/api/comparison-jobs/{job_id}"
            )
            state = state_response.json()
            if state["status"] == "completed":
                completed_job = state
                break
            fallback_page.wait_for_timeout(50)
        assert completed_job is not None
        fallback_page.goto(f"{live_server.url}{completed_job['result_url']}")
        expect(fallback_page.get_by_role("heading", name="ページ一覧")).to_be_visible(
            timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
        )
        expect(_page_link(fallback_page, "guide.html")).to_be_visible()
    finally:
        context.close()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_e2e_cancels_running_comparison_explicitly(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """ADR-SC-026: 進捗画面の明示操作だけが実行中ジョブを中止する。"""
    old_site, new_site = _write_progress_sites(tmp_path)
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-026-cancel")
    first_page_started = threading.Event()
    release_first_page = threading.Event()
    original_timed_page_summary = server_module._timed_page_summary

    def pause_first_page(*args: Any, **kwargs: Any) -> Any:
        """中止要求後にジョブcontextを確認してページ比較を開始させない。

        Args:
            args: 元のページ要約関数へ渡す位置引数。
            kwargs: 元のページ要約関数へ渡すキーワード引数。

        Returns:
            中止されなかった場合の要約と計測値。
        """
        if not first_page_started.is_set():
            first_page_started.set()
            release_first_page.wait(timeout=10)
            context = server_module.current_job_context()
            if context is not None:
                context.raise_if_cancelled()
        return original_timed_page_summary(*args, **kwargs)

    monkeypatch.setattr(server_module, "_timed_page_summary", pause_first_page)
    try:
        page.goto(live_server.url)
        page.get_by_label("変更前サイト").fill(str(old_site))
        page.get_by_label("変更後サイト").fill(str(new_site))
        page.get_by_label("コメントDB").fill(str(db_path))
        page.get_by_role("button", name="比較").click()

        assert first_page_started.wait(timeout=COMPARISON_JOB_START_TIMEOUT_SECONDS)
        expect(page.get_by_role("heading", name="比較進捗")).to_be_visible()
        with page.expect_response(
            lambda response: response.url.endswith("/cancel")
        ) as cancel_response:
            page.get_by_role("button", name="比較を中止").click()
        assert cancel_response.value.ok
        release_first_page.set()
        expect(page.get_by_role("alert")).to_contain_text("比較を中止した。")
        expect(page.get_by_role("link", name="比較条件へ戻る")).to_be_visible()
        assert (
            page.locator("[data-comparison-progress]").get_attribute("aria-busy")
            == "false"
        )
    finally:
        release_first_page.set()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-038")
def test_adr_sc_038_e2e_shows_structured_failure_without_private_paths(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
) -> None:
    """ADR-SC-038: 構造化失敗を表示し、入力復帰後も機密パスを表示しない。"""
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-038-failed")
    old_site = tmp_path / "missing-old"
    new_site = tmp_path / "missing-new"
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_role("button", name="比較").click()

    expect(page.get_by_role("heading", name="比較進捗")).to_be_visible()
    failure_alert = page.get_by_role("alert")
    expect(failure_alert).to_contain_text("比較対象ページを確認できなかった。")
    expect(failure_alert).to_contain_text("失敗工程")
    expect(failure_alert).to_contain_text("比較対象ページの確認")
    expect(failure_alert).to_contain_text("対象ページ")
    expect(failure_alert).to_contain_text("特定前")
    expect(failure_alert).to_contain_text("比較側")
    expect(failure_alert).to_contain_text("変更前")
    expect(failure_alert).to_contain_text("比較フォルダーの確認")
    expect(failure_alert).to_contain_text("原因")
    expect(failure_alert).to_contain_text("推奨操作")
    assert re.search(r"ERR-[0-9a-f]{12}", failure_alert.inner_text())
    expect(failure_alert).not_to_contain_text(str(tmp_path))
    expect(failure_alert).not_to_contain_text("FileNotFoundError")
    expect(failure_alert).not_to_contain_text("Traceback")
    page.get_by_role("link", name="比較条件へ戻る").click()
    expect(page.get_by_role("heading", name="レビュー対象")).to_be_visible()
    expect(page.get_by_label("変更前サイト")).to_have_value(str(old_site))
    expect(page.get_by_label("変更後サイト")).to_have_value(str(new_site))
    restored_error = page.locator(".error")
    expect(restored_error).to_contain_text("比較対象ページを確認できなかった。")
    assert re.search(r"ERR-[0-9a-f]{12}", restored_error.inner_text())
    expect(restored_error).not_to_contain_text(str(tmp_path))
    expect(restored_error).not_to_contain_text("FileNotFoundError")
    expect(page.get_by_role("heading", name="比較進捗")).to_have_count(0)


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-010")
@pytest.mark.screen(SCREEN_ID_REVIEW_TARGET_INPUT)
def test_adr_sc_010_e2e_switches_to_git_asciidoc_input(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-010: Git管理AsciiDocモードへ切り替え、方式別入力だけを表示する。"""
    page.goto(live_server.url)

    expect(page.get_by_label("変更前サイト")).to_be_visible()
    expect(page.get_by_label("変更後サイト")).to_be_visible()
    page.get_by_role("radio", name="Git管理の文書").check()

    expect(page.get_by_label("文書ファイル")).to_be_visible()
    expect(page.get_by_label("変更前サイト")).not_to_be_visible()
    expect(page.get_by_label("変更後サイト")).not_to_be_visible()
    expect(page.get_by_text("staged・unstaged・非ignore")).to_be_visible()
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_REVIEW_TARGET_INPUT,
        "git-asciidoc-input",
        scenario_id="ADR-SC-010",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-010")
def test_adr_sc_010_e2e_compares_git_asciidoc_through_existing_review(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADR-SC-010: GitのHEADと現在版を変換し、既存の差分詳細とコメントでレビューする。"""
    repository = tmp_path / "git-asciidoc"
    repository.mkdir()
    _run_git(repository, "init")
    _run_git(repository, "config", "user.email", "e2e@example.com")
    _run_git(repository, "config", "user.name", "E2E Test")
    source = repository / "guide.adoc"
    include_file = repository / "part.adoc"
    image_file = repository / "diagram.svg"
    source.write_text(
        "= Guide\n\ninclude::part.adoc[]\n\nimage::diagram.svg[Diagram]\n",
        encoding="utf-8",
    )
    include_file.write_text("Old paragraph.\n", encoding="utf-8")
    image_file.write_text(_git_review_svg("old"), encoding="utf-8")
    _run_git(repository, "add", "guide.adoc", "part.adoc", "diagram.svg")
    _run_git(repository, "commit", "-m", "initial")
    include_file.write_text("New paragraph.\n", encoding="utf-8")
    image_file.write_text(_git_review_svg("new"), encoding="utf-8")
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-010-git-review")

    page.goto(live_server.url)
    page.get_by_role("radio", name="Git管理の文書").check()
    page.get_by_label("文書ファイル").fill(str(source))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    caplog.set_level(logging.INFO, logger="markup_diff_review")
    caplog.clear()
    page.get_by_role("button", name="比較").click()

    _expect_git_comparison_completed(page, caplog)
    expect(_page_link(page, "guide.html")).to_be_visible()
    assert "markup-diff-review-git-" not in page.url
    job_id = parse_qs(urlparse(page.url).query)["comparison_job"]
    expect(page.locator("#status-count-modified")).to_have_text("(1)")
    expect(page.locator("#status-count-unchanged")).to_have_text("(0)")
    page.get_by_role("checkbox", name="modified", exact=True).uncheck()
    page.get_by_role("checkbox", name="unchanged", exact=True).check()
    page.get_by_role("button", name="適用", exact=True).click()
    expect(page.get_by_text("0 pages", exact=True)).to_be_visible()
    page.get_by_role("checkbox", name="modified", exact=True).check()
    page.get_by_role("button", name="適用", exact=True).click()
    expect(_page_link(page, "guide.html")).to_be_visible()
    assert parse_qs(urlparse(page.url).query)["comparison_job"] == job_id
    _page_link(page, "guide.html").click()
    expect(page.get_by_role("heading", name="guide.html")).to_be_visible()
    expect(page.get_by_text("Old", exact=True)).to_be_visible()
    expect(page.get_by_text("New", exact=True)).to_be_visible()
    expect(page.get_by_text("画像ファイルの内容が変更された")).to_be_visible()

    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(page.get_by_role("heading", name="元画面比較: guide.html")).to_be_visible()
    expect(
        page.frame_locator('iframe[title="変更前の元画面"]').get_by_text(
            "Old paragraph."
        )
    ).to_be_visible()
    expect(
        page.frame_locator('iframe[title="変更後の元画面"]').get_by_text(
            "New paragraph."
        )
    ).to_be_visible()
    _show_original_review_info(page)
    page.get_by_role("button", name="次へ").click()
    page.get_by_label("コメントを追加").fill("Git review comment")
    page.get_by_role("button", name="コメントを保存").click()
    expect(page.get_by_role("heading", name="元画面比較: guide.html")).to_be_visible()
    expect(page.locator(".comment-body", has_text="Git review comment")).to_be_visible()
    assert "comparison_session=" in page.url
    assert "markup-diff-review-git-" not in page.url
    page.get_by_role("link", name="この差分の詳細を開く").click()
    expect(page.get_by_role("heading", name="guide.html")).to_be_visible()
    _show_detail_comment_region(
        page, page.locator(".comment-body", has_text="Git review comment")
    )
    expect(page.locator(".comment-body", has_text="Git review comment")).to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-034")
@pytest.mark.screen(SCREEN_ID_PAGE_LIST)
def test_adr_sc_034_e2e_continues_with_degraded_asciidoc_html(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
    browser_name: str,
) -> None:
    """ADR-SC-034: 回復可能なERRORの注意と診断を表示して差分を継続する。"""
    repository = tmp_path / "degraded-asciidoc"
    repository.mkdir()
    _run_git(repository, "init", "-b", "main")
    _run_git(repository, "config", "user.email", "e2e@example.com")
    _run_git(repository, "config", "user.name", "E2E Test")
    source = repository / "docs" / "guide.adoc"
    source.parent.mkdir()
    source.write_text("= Guide\n\nBefore paragraph.\n", encoding="utf-8")
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "before")
    source.write_text(
        ("= Guide\n\nAfter paragraph.\n\n" "include::missing-antora-resource.adoc[]\n"),
        encoding="utf-8",
    )
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-034-degraded")

    page.goto(live_server.url)
    page.get_by_role("radio", name="Git管理の文書").check()
    page.get_by_label("文書ファイル").fill(str(source))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_role("button", name="比較").click()

    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    notice = page.get_by_role("alert")
    expect(notice).to_contain_text("不完全な文書変換")
    expect(notice).to_contain_text("差分に表示されていない可能性")
    expect(notice).to_contain_text("現在版")
    expect(notice).to_contain_text("docs/guide.adoc")
    expect(notice).to_contain_text("ERROR")
    expect(notice).to_contain_text("missing-antora-resource.adoc")
    expect(_page_link(page, "docs/guide.html")).to_be_visible()
    page.get_by_label("文書ファイル").fill("example/docs/guide.adoc")
    page.get_by_label("コメントDB").fill("review.sqlite3")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_PAGE_LIST,
        "degraded-asciidoc-conversion",
        scenario_id="ADR-SC-034",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-035")
@pytest.mark.screen(SCREEN_ID_PAGE_LIST)
def test_adr_sc_035_e2e_shows_partial_conversion_failures_and_reviewable_pages(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    browser_name: str,
) -> None:
    """ADR-SC-035: 判定不能な文書を分離し、正常文書のレビューを継続する。"""
    repository = tmp_path / "partial-conversion"
    repository.mkdir()
    _run_git(repository, "init", "-b", "main")
    _run_git(repository, "config", "user.email", "e2e@example.com")
    _run_git(repository, "config", "user.name", "E2E Test")
    docs = repository / "docs"
    docs.mkdir()
    normal_source = docs / "normal.adoc"
    failed_source = docs / "failed.adoc"
    normal_source.write_text("= Normal\n\nBefore normal.\n", encoding="utf-8")
    failed_source.write_text("= Failed\n\nBefore failed.\n", encoding="utf-8")
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "before")
    before_commit = _git_output(repository, "rev-parse", "HEAD")
    normal_source.write_text("= Normal\n\nAfter normal.\n", encoding="utf-8")
    failed_source.write_text("= Failed\n\nAfter failed.\n", encoding="utf-8")
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "after")
    after_commit = _git_output(repository, "rev-parse", "HEAD")
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-035-partial")
    original_prepare = server_module.prepare_git_revision_comparison

    def document_converter(
        source_file: Path,
        *,
        base_dir: Path,
        output_file: Path,
    ) -> ConversionResult:
        """比較先のfailed文書だけ文書固有エラーにする。

        Args:
            source_file: 変換元AsciiDoc。
            base_dir: 対象commit treeのルート。
            output_file: HTML出力先。

        Returns:
            正常文書と比較元failed文書の実変換結果。

        Raises:
            AsciidoctorRuntimeError: failed文書の比較先を変換する場合。
        """
        if base_dir.name == "after" and source_file.name == "failed.adoc":
            raise AsciidoctorRuntimeError("テスト用の文書固有変換エラー")
        return convert_asciidoc(
            source_file,
            base_dir=base_dir,
            output_file=output_file,
        )

    def prepare_with_document_failure(*args: Any, **kwargs: Any) -> Any:
        """2リビジョン比較へ文書固有失敗を起こすconverterを注入する。

        Args:
            args: 2リビジョン比較へ渡す位置引数。
            kwargs: 2リビジョン比較へ渡すキーワード引数。

        Returns:
            部分結果を持つ比較セッション。
        """
        return original_prepare(*args, **kwargs, converter=document_converter)

    monkeypatch.setattr(
        server_module,
        "prepare_git_revision_comparison",
        prepare_with_document_failure,
    )
    page.goto(live_server.url)
    page.get_by_role("radio", name="Gitの2リビジョンを比較").check()
    page.get_by_label("Gitリポジトリ").fill(str(repository))
    page.get_by_label("比較元リビジョン").fill(before_commit)
    page.get_by_label("比較先リビジョン").fill(after_commit)
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_role("button", name="比較").click()

    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    alert = page.get_by_role("alert")
    expect(alert).to_contain_text("変換できない文書がある")
    expect(alert).to_contain_text("比較先")
    expect(alert).to_contain_text("docs/failed.adoc")
    expect(alert).to_contain_text("テスト用の文書固有変換エラー")
    # 判定不能なページは詳細リンクを持たないため、行内のプレーンテキストで特定する。
    failed_row = page.locator(".page-table tbody tr").filter(
        has_text="docs/failed.html"
    )
    expect(failed_row.get_by_text("判定不能", exact=True)).to_be_visible()
    expect(failed_row.get_by_role("link")).to_have_count(0)
    expect(failed_row.locator("td").nth(3)).to_have_text("-")
    expect(failed_row.locator("td").nth(4)).to_have_text("-")
    normal_link = _page_link(page, "docs/normal.html")
    expect(normal_link).to_be_visible()
    page.get_by_label("Gitリポジトリ").fill("partial-conversion")
    page.get_by_label("コメントDB").fill("review.sqlite3")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_PAGE_LIST,
        "partial-conversion-failure",
        scenario_id="ADR-SC-035",
    )
    expect(page.locator("#status-count-conversion_failed")).to_have_text("(1)")
    expect(page.locator("#status-count-modified")).to_have_text("(1)")
    job_id = parse_qs(urlparse(page.url).query)["comparison_job"]
    for status in ("added", "deleted", "modified", "unchanged"):
        page.get_by_role("checkbox", name=status, exact=True).uncheck()
    page.get_by_role("button", name="適用", exact=True).click()
    expect(page.get_by_text("1 pages", exact=True)).to_be_visible()
    expect(failed_row).to_be_visible()
    expect(normal_link).to_have_count(0)
    assert parse_qs(urlparse(page.url).query)["comparison_job"] == job_id
    page.get_by_role("checkbox", name="modified", exact=True).check()
    page.get_by_role("button", name="適用", exact=True).click()
    normal_link.click()
    expect(page.get_by_role("heading", name="docs/normal.html")).to_be_visible()
    expect(page.get_by_text("Before", exact=True)).to_be_visible()
    expect(page.get_by_text("After", exact=True)).to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-012")
@pytest.mark.screen(SCREEN_ID_REVIEW_TARGET_INPUT)
@pytest.mark.screen(SCREEN_ID_COMPARISON_PROGRESS)
def test_adr_sc_012_e2e_reports_revision_and_html_failures(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser_name: str,
) -> None:
    """ADR-SC-012: commit欠損と再表示時のHTML欠落を変更なしにしない。

    Args:
        page: Chromiumのレビュー画面。
        live_server: 同一Pythonプロセスで動くWeb UI。
        e2e_artifact_dir: 画面証跡と一時DBの保存先。
        tmp_path: 再現用Gitリポジトリの作成先。
        monkeypatch: 成功した比較セッションを捕捉する差替え。
        browser_name: 証跡ファイル名に含めるブラウザ名。
    """
    repository = tmp_path / "example-docs"
    repository.mkdir()
    _run_git(repository, "init", "-b", "main")
    _run_git(repository, "config", "user.email", "e2e@example.com")
    _run_git(repository, "config", "user.name", "E2E Test")
    source = repository / "guide.adoc"
    source.write_text("= Guide\n\nBefore paragraph.\n", encoding="utf-8")
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "before")
    before_commit = _git_output(repository, "rev-parse", "HEAD")
    _run_git(repository, "branch", "release", before_commit)
    source.write_text("= Guide\n\nAfter paragraph.\n", encoding="utf-8")
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "after")
    _run_git(repository, "tag", "release", "HEAD")
    object_path = (
        repository / ".git" / "objects" / before_commit[:2] / before_commit[2:]
    )
    missing_object = object_path.with_suffix(".missing")
    object_path.rename(missing_object)
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-012-git-errors")

    page.goto(live_server.url)
    page.get_by_role("radio", name="Gitの2リビジョンを比較").check()
    page.get_by_label("Gitリポジトリ").fill(str(repository))
    page.get_by_label("比較元リビジョン").fill("release")
    page.get_by_label("比較先リビジョン").fill("HEAD")
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("alert")).to_contain_text(
        "Gitの比較情報を準備できなかった。",
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS,
    )
    expect(
        page.get_by_text("指定したリビジョン間に対象の文書変更はない。")
    ).to_have_count(0)
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_COMPARISON_PROGRESS,
        "git-revision-resolution-failed",
        scenario_id="ADR-SC-012",
    )

    missing_object.rename(object_path)
    # 同名tagがあっても、完全修飾branchを指定すれば正常に比較できる。
    page.get_by_role("link", name="比較条件へ戻る").click()
    page.get_by_label("比較元リビジョン").fill("refs/heads/release")
    sessions: list[ComparisonSession] = []
    original_prepare = server_module.prepare_git_revision_comparison

    def capture_session(*args: Any, **kwargs: Any) -> ComparisonSession:
        """実変換したセッションをHTML欠落の再現用に保持する。

        Args:
            args: 実比較へ渡す位置引数。
            kwargs: 実比較へ渡すキーワード引数。

        Returns:
            正常なGit比較セッション。
        """
        session = original_prepare(*args, **kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(
        server_module, "prepare_git_revision_comparison", capture_session
    )
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    expect(_page_link(page, "guide.html")).to_be_visible()
    session = sessions[-1]
    for root in (session.snapshot.head_root, session.snapshot.current_root):
        (root / "guide.html").unlink()
    page.get_by_role("button", name="適用", exact=True).click()
    expect(page.locator(".error")).to_contain_text("比較用HTMLを読み取れない")
    expect(page.locator(".error")).to_contain_text("再度比較する")
    expect(page.get_by_role("heading", name="ページ一覧")).to_have_count(0)
    expect(
        page.get_by_text("指定したリビジョン間に対象の文書変更はない。")
    ).to_have_count(0)
    expect(page.locator(".error")).not_to_contain_text(str(session.snapshot.head_root))
    page.get_by_label("Gitリポジトリ").fill("example-docs")
    page.get_by_label("コメントDB").fill("review.sqlite3")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_REVIEW_TARGET_INPUT,
        "missing-git-comparison-html",
        scenario_id="ADR-SC-012",
    )


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-012")
@pytest.mark.screen(SCREEN_ID_REVIEW_TARGET_INPUT)
@pytest.mark.screen(SCREEN_ID_PAGE_LIST)
def test_adr_sc_012_e2e_compares_git_revisions_through_existing_review(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
    browser_name: str,
) -> None:
    """ADR-SC-012: 2リビジョンの複数文書を既存レビュー導線で確認する。"""
    repository = tmp_path / "example-docs"
    repository.mkdir()
    # OSごとのinit.defaultBranchに依存せず、画面入力のmainを確実に作成する。
    _run_git(repository, "init", "-b", "main")
    _run_git(repository, "config", "user.email", "e2e@example.com")
    _run_git(repository, "config", "user.name", "E2E Test")
    docs = repository / "docs"
    docs.mkdir()
    (docs / "modified.adoc").write_text(
        "= Modified guide\n\nBefore paragraph.\n", encoding="utf-8"
    )
    (docs / "deleted.adoc").write_text(
        "= Deleted guide\n\nDeleted paragraph.\n", encoding="utf-8"
    )
    (docs / "rendered-same.adoc").write_text(
        "= Rendered same\n\nVisible paragraph.\n// before comment\n",
        encoding="utf-8",
    )
    (docs / "unchanged-in-git.adoc").write_text(
        "= Unchanged in Git\n\nUnedited paragraph.\n", encoding="utf-8"
    )
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "release")
    before_commit = _git_output(repository, "rev-parse", "HEAD")
    _run_git(repository, "branch", "release/v1", before_commit)

    (docs / "modified.adoc").write_text(
        "= Modified guide\n\nAfter paragraph.\n", encoding="utf-8"
    )
    (docs / "deleted.adoc").unlink()
    (docs / "added.adoc").write_text(
        "= Added guide\n\nAdded paragraph.\n", encoding="utf-8"
    )
    (docs / "rendered-same.adoc").write_text(
        "= Rendered same\n\nVisible paragraph.\n// after comment\n",
        encoding="utf-8",
    )
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "main")
    after_commit = _git_output(repository, "rev-parse", "HEAD")
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-012-git-revisions")

    page.goto(live_server.url)
    page.get_by_role("radio", name="Gitの2リビジョンを比較").check()
    expect(page.get_by_label("Gitリポジトリ")).to_be_visible()
    expect(page.get_by_label("比較元リビジョン")).to_be_visible()
    expect(page.get_by_label("比較先リビジョン")).to_be_visible()
    expect(page.get_by_label("文書ファイル")).not_to_be_visible()
    page.get_by_label("Gitリポジトリ").fill("example-docs")
    page.get_by_label("比較元リビジョン").fill("release/v1")
    page.get_by_label("比較先リビジョン").fill("HEAD")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_REVIEW_TARGET_INPUT,
        "git-revisions-input",
        scenario_id="ADR-SC-012",
    )

    page.get_by_label("Gitリポジトリ").fill(str(repository))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    expect(page.get_by_text("4 pages")).to_be_visible()
    job_id = parse_qs(urlparse(page.url).query)["comparison_job"]
    for status in ("added", "deleted", "modified", "unchanged"):
        expect(page.locator(f"#status-count-{status}")).to_have_text("(1)")
        expect(page.get_by_role("checkbox", name=status, exact=True)).to_be_checked()
    expect(page.locator("#status-count-conversion_failed")).to_have_text("(0)")
    expect(page.get_by_role("checkbox", name="判定不能", exact=True)).to_be_checked()
    expect(_page_link(page, "docs/unchanged-in-git.html")).to_have_count(0)
    modified_row = _page_row(page, "docs/modified.html")
    expect(modified_row.get_by_text("modified", exact=True)).to_have_count(2)
    rendered_same_row = _page_row(page, "docs/rendered-same.html")
    expect(rendered_same_row.get_by_text("modified", exact=True)).to_be_visible()
    expect(rendered_same_row.get_by_text("unchanged", exact=True)).to_be_visible()
    expect(
        _page_row(page, "docs/added.html").get_by_text("added", exact=True)
    ).to_have_count(2)
    expect(
        _page_row(page, "docs/deleted.html").get_by_text("deleted", exact=True)
    ).to_have_count(2)
    expect(page.get_by_text(before_commit[:12], exact=True)).to_be_visible()
    expect(page.get_by_text(after_commit[:12], exact=True)).to_be_visible()
    expect(
        page.locator(".comparison-summary div").filter(has_text="比較先")
    ).to_contain_text("HEAD")
    page.get_by_label("Gitリポジトリ").fill("example-docs")
    page.get_by_label("コメントDB").fill("review.sqlite3")
    page.get_by_label("担当者").fill("Reviewer")
    page.evaluate("window.scrollTo(0, 0)")
    _capture_screenshot(
        page,
        e2e_artifact_dir,
        browser_name,
        SCREEN_ID_PAGE_LIST,
        "git-revisions-page-list",
        scenario_id="ADR-SC-012",
    )
    for status in ("added", "deleted", "modified", "判定不能"):
        page.get_by_role("checkbox", name=status, exact=True).uncheck()
    page.get_by_role("button", name="適用", exact=True).click()
    expect(page.get_by_text("1 pages", exact=True)).to_be_visible()
    expect(page.locator(".page-table tbody tr")).to_have_count(1)
    expect(rendered_same_row).to_be_visible()
    assert parse_qs(urlparse(page.url).query)["comparison_job"] == job_id
    for status in ("added", "deleted", "modified", "判定不能"):
        page.get_by_role("checkbox", name=status, exact=True).check()
    page.get_by_role("button", name="適用", exact=True).click()
    expect(page.get_by_text("4 pages", exact=True)).to_be_visible()

    _page_link(page, "docs/modified.html").click()
    expect(page.get_by_role("heading", name="docs/modified.html")).to_be_visible()
    expect(page.get_by_text("Before", exact=True)).to_be_visible()
    expect(page.get_by_text("After", exact=True)).to_be_visible()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(
        page.get_by_role("heading", name="元画面比較: docs/modified.html")
    ).to_be_visible()
    expect(
        page.frame_locator('iframe[title="変更前の元画面"]').get_by_text(
            "Before paragraph."
        )
    ).to_be_visible()
    expect(
        page.frame_locator('iframe[title="変更後の元画面"]').get_by_text(
            "After paragraph."
        )
    ).to_be_visible()
    _show_original_review_info(page)
    page.get_by_role("button", name="次へ").click()
    page.get_by_label("コメントを追加").fill("Revision review comment")
    page.get_by_role("button", name="コメントを保存").click()
    expect(
        page.get_by_role("heading", name="元画面比較: docs/modified.html")
    ).to_be_visible()
    expect(
        page.locator(".comment-body", has_text="Revision review comment")
    ).to_be_visible()
    assert "comparison_session=" in page.url
    assert "markup-diff-review-revisions-" not in page.url
    page.get_by_role("link", name="この差分の詳細を開く").click()
    expect(page.get_by_role("heading", name="docs/modified.html")).to_be_visible()
    _show_detail_comment_region(
        page, page.locator(".comment-body", has_text="Revision review comment")
    )
    expect(
        page.locator(".comment-body", has_text="Revision review comment")
    ).to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-009")
def test_adr_sc_009_e2e_detects_image_only_page_change(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
) -> None:
    """ADR-SC-009: 同じHTMLから参照する画像内容だけの変更を画面で確認する。"""
    _open_page_list(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name="adr-sc-009-image-only-change",
    )

    image_row = _page_row(page, "example/2.0/image-updated.html")
    expect(image_row.get_by_text("modified")).to_be_visible()
    _page_link(page, "example/2.0/image-updated.html").click()

    changed_block = page.locator(
        ".change-block-changed",
        has_text="Status diagram",
    )
    expect(changed_block).to_be_visible()
    expect(changed_block.get_by_text("画像ファイルの内容が変更された")).to_be_visible()
    technical_details = changed_block.locator(".asset-technical-details")
    expect(technical_details).not_to_have_attribute("open", "")
    expect(
        technical_details.locator(".asset-preview-meta dt", has_text="sha256").first
    ).not_to_be_visible()


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-058")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_058_e2e_compact_diff_controls_online_and_zip(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-058: 両表示モードと展開済みZIPで省スペース操作を検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    for root in (old_site, new_site):
        root.mkdir()
    page_path = "compact.html"
    old_site.joinpath(page_path).write_text(
        '<article class="doc"><h1>Compact comparison</h1><p>Before review text.</p>'
        "<p>Stable separator.</p><p>End of review.</p></article>",
        encoding="utf-8",
    )
    new_site.joinpath(page_path).write_text(
        '<article class="doc"><h1>Compact comparison</h1><p>After review text.</p>'
        '<p>Stable separator.</p><p>Added <a href="guide.html">Guide</a>.</p>'
        "<p>End of review.</p></article>",
        encoding="utf-8",
    )
    _open_generated_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        page_path=page_path,
        runtime_name="adr-sc-058-compact-controls",
    )

    def cards() -> tuple[Locator, Locator]:
        """通常変更とインラインリンクを含む追加差分を取得する。"""
        return (
            page.locator(".change-block-changed", has_text="Before review text."),
            page.locator(".change-block-added", has_text="Guide"),
        )

    def assert_action_placement(changed: Locator, side: str) -> None:
        """変更差分のアイコンが指定した側の見出しに一組だけあることを確認する。"""
        expect(changed.locator(".diff-heading-actions")).to_have_count(1)
        expect(
            changed.locator(
                f".change-bubble-{side} .change-bubble-heading [data-diff-info]"
            )
        ).to_have_count(1)
        expect(
            changed.locator(
                f".change-bubble-{side} .change-bubble-heading [data-diff-comments-toggle]"
            )
        ).to_have_count(1)

    def assert_compact(read_only: bool, mode: str) -> None:
        """閉じた状態、情報、コメントの共通契約を確認する。"""
        changed, added = cards()
        expect(changed).to_have_count(1)
        expect(added).to_have_count(1)
        expect(
            page.locator(".diff-header, .diff-navigation-selected-label")
        ).to_have_count(0)
        assert_action_placement(changed, "new" if mode == "side-by-side" else "old")
        if mode == "side-by-side":
            old_text = changed.locator(
                ".change-bubble-old .content-text"
            ).bounding_box()
            new_text = changed.locator(
                ".change-bubble-new .content-text"
            ).bounding_box()
            assert old_text is not None and new_text is not None
            assert abs(old_text["y"] - new_text["y"]) < 1
        expect(changed.locator(".diff-info-popover")).to_be_hidden()
        expect(changed.locator("[data-diff-comment-region]")).to_be_hidden()
        expect(changed.locator(".diff-comment-badge")).to_have_text("1")
        expect(added.locator(".diff-comment-badge")).to_have_count(0)
        expect(changed.locator(".reference-technical-only")).to_have_count(0)
        expect(added.locator(".reference-technical-only")).to_be_hidden()
        _capture_screenshot(
            page,
            e2e_artifact_dir,
            browser_name,
            SCREEN_ID_DIFF_DETAIL,
            f"compact-{mode}-{'zip' if read_only else 'web'}",
            scenario_id="ADR-SC-058",
        )

        initial_box = added.bounding_box()
        assert initial_box is not None
        initial_height = initial_box["height"]
        added.locator("[data-diff-info] > summary").click()
        info = added.locator(".diff-info-popover")
        expect(info).to_be_visible()
        expect(info).to_contain_text(page_path)
        expect(info).to_contain_text("added")
        location_details = info.locator(".diff-location-technical")
        if location_details.get_attribute("open") is None:
            location_details.locator("summary").click()
        expect(location_details.locator("code")).to_be_visible()
        technical_details = info.locator(".reference-technical-only")
        if technical_details.get_attribute("open") is None:
            technical_details.locator("summary").click()
        expect(technical_details.locator("pre")).to_contain_text("guide.html")
        expanded_box = added.bounding_box()
        assert expanded_box is not None
        assert abs(expanded_box["height"] - initial_height) < 1
        _capture_screenshot(
            page,
            e2e_artifact_dir,
            browser_name,
            SCREEN_ID_DIFF_DETAIL,
            f"compact-info-{mode}-{'zip' if read_only else 'web'}",
            scenario_id="ADR-SC-058",
        )
        info.get_by_role("button", name="閉じる").click()
        expect(info).to_be_hidden()

        changed.locator("[data-diff-comments-toggle]").click()
        region = changed.locator("[data-diff-comment-region]")
        expect(region).to_be_visible()
        expect(region.locator(".comment-body")).to_have_text("既存コメントの例")
        expect(region.locator(".comment-meta time")).to_have_count(2)
        if read_only:
            expect(page.locator("form")).to_have_count(0)
            expect(region.get_by_role("button", name="コメントを書く")).to_have_count(0)
        else:
            expect(region.locator(".comment-form")).to_be_hidden()
            expect(region.get_by_role("button", name="編集")).to_be_visible()
            expect(region.get_by_role("button", name="解決済みにする")).to_be_visible()
        _capture_screenshot(
            page,
            e2e_artifact_dir,
            browser_name,
            SCREEN_ID_DIFF_DETAIL,
            f"compact-comments-{mode}-{'zip' if read_only else 'web'}",
            scenario_id="ADR-SC-058",
        )
        region.get_by_role("button", name="閉じる").click()
        expect(region).to_be_hidden()

    changed, _ = cards()
    expect(changed.locator(".diff-comment-badge")).to_have_count(0)
    changed.locator("[data-diff-comments-toggle]").click()
    form = changed.locator(".comment-form")
    expect(form).to_be_visible()
    expect(form.locator("textarea")).to_be_focused()
    form.locator("textarea").fill("既存コメントの例")
    form.get_by_role("button", name="保存").click()
    expect(changed.locator(".comment-body")).to_be_visible()
    expect(changed.locator(".diff-comment-badge")).to_have_text("1")
    changed.get_by_role("button", name="閉じる").click()
    assert_compact(False, "side-by-side")
    # 狭幅へ変更しても同じコメント・情報操作を移動し、開閉状態を保つ。
    changed.locator("[data-diff-comments-toggle]").click()
    page.set_viewport_size({"width": 390, "height": 844})
    assert_action_placement(changed, "old")
    expect(changed.locator("[data-diff-comment-region]")).to_be_visible()
    changed.locator("[data-diff-comment-region]").get_by_role(
        "button", name="閉じる"
    ).click()
    assert_compact(False, "side-by-side-mobile")
    page.set_viewport_size({"width": 1366, "height": 900})
    assert_action_placement(changed, "new")
    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    assert_compact(False, "unified")

    page.get_by_role("link", name="ページ一覧").click()
    archive_path = tmp_path / "compact.zip"
    export_readonly_review_package(page, archive_path)
    extracted = tmp_path / "compact-zip"
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(extracted)
    page.goto((extracted / "index.html").resolve().as_uri())
    _page_link(page, page_path).click()
    assert page.url.startswith("file:")
    assert_compact(True, "side-by-side")
    changed.locator("[data-diff-comments-toggle]").click()
    page.set_viewport_size({"width": 390, "height": 844})
    assert_action_placement(changed, "old")
    expect(changed.locator("[data-diff-comment-region]")).to_be_visible()
    changed.locator("[data-diff-comment-region]").get_by_role(
        "button", name="閉じる"
    ).click()
    assert_compact(True, "side-by-side-mobile")
    page.set_viewport_size({"width": 1366, "height": 900})
    assert_action_placement(changed, "new")
    page.get_by_role("link", name="統合表示").click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    assert_compact(True, "unified")
    page.set_viewport_size({"width": 390, "height": 844})
    assert_compact(True, "unified-mobile")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-058")
@pytest.mark.screen(SCREEN_ID_DIFF_DETAIL)
def test_adr_sc_058_e2e_long_info_popup_is_scrollable_online_and_zip(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    browser_name: str,
    tmp_path: Path,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-058: 長い差分情報の折返し・内部スクロールを両形式で検証する。"""
    page.set_viewport_size({"width": 1366, "height": 900})
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    page_path = "/".join(("manual", "a" * 120, "b" * 120, "c" * 120, "long.html"))
    headings = ("階" * 200, "A" * 200, "節" * 200, "B" * 200, "項" * 200, "C" * 200)
    shared_html = "".join(
        f"<h{level}>{heading}</h{level}>"
        for level, heading in enumerate(headings, start=1)
    )
    long_href = "relative/" + "u" * 2100 + ".html"
    long_title = "属性" * 600
    for root, href, title in (
        (old_site, "before.html", "Before"),
        (new_site, long_href, long_title),
    ):
        target = root / page_path
        target.parent.mkdir(parents=True)
        target.write_text(
            '<html><body><article class="doc">'
            f'{shared_html}<p>Review <a href="{href}" title="{title}">Guide</a>.</p>'
            "</article></body></html>",
            encoding="utf-8",
        )

    _open_generated_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        page_path=page_path,
        runtime_name="adr-sc-058-long-info-popup",
    )

    def assert_scrollable_info(mode: str, output: str) -> None:
        """長い情報の全文、表示寸法、スクロールによる末尾到達を確認する。"""
        card = page.locator(".change-block-changed")
        expect(card).to_have_count(1)
        expect(card.locator(".diff-info-popover")).to_be_hidden()
        expect(page.locator("[data-diff-display-mode]")).to_have_attribute(
            "data-diff-display-mode", mode
        )
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        closed_box = card.bounding_box()
        assert closed_box is not None
        card.locator("[data-diff-info] > summary").click()
        info = card.locator(".diff-info-popover")
        expect(info).to_be_visible()
        location = info.locator(".diff-location")
        expect(location).to_contain_text(page_path)
        for heading in headings:
            expect(location).to_contain_text(heading)
        diff_id = card.get_attribute("data-diff-id")
        assert diff_id
        technical_id = location.locator(".diff-location-technical")
        if technical_id.get_attribute("open") is None:
            technical_id.locator("summary").click()
        expect(technical_id.locator("code")).to_have_text(diff_id)
        technical_links = info.locator(".reference-technical-only")
        if technical_links.get_attribute("open") is None:
            technical_links.locator("summary").click()
        last_summary = technical_links.locator("pre").last
        expect(last_summary).to_contain_text(long_href)
        expect(last_summary).to_contain_text(long_title)

        open_box = card.bounding_box()
        assert open_box is not None
        assert abs(open_box["width"] - closed_box["width"]) < 1
        assert abs(open_box["height"] - closed_box["height"]) < 1
        metrics = info.evaluate("""element => {
            const box = element.getBoundingClientRect();
            const heading = element.closest(".change-bubble-heading").getBoundingClientRect();
            const root = document.documentElement;
            return {
                left: box.left,
                right: box.right,
                width: box.width,
                height: box.height,
                headingLeft: heading.left,
                headingRight: heading.right,
                clientWidth: element.clientWidth,
                scrollWidth: element.scrollWidth,
                clientHeight: element.clientHeight,
                scrollHeight: element.scrollHeight,
                pageWidth: root.clientWidth,
                pageScrollWidth: root.scrollWidth,
                viewportHeight: innerHeight
            };
        }""")
        assert metrics["left"] >= max(0, metrics["headingLeft"]) - 1, metrics
        assert (
            metrics["right"] <= min(metrics["pageWidth"], metrics["headingRight"]) + 1
        ), metrics
        assert metrics["width"] <= 481, metrics
        assert (
            metrics["height"] <= min(metrics["viewportHeight"] * 0.6, 460) + 1
        ), metrics
        assert metrics["scrollWidth"] <= metrics["clientWidth"] + 1, metrics
        assert metrics["pageScrollWidth"] <= metrics["pageWidth"] + 1, metrics
        assert metrics["scrollHeight"] > metrics["clientHeight"], metrics
        assert page.locator(".diff-navigation-rail").evaluate("""rail =>
            Array.from(rail.querySelectorAll(".diff-navigation-marker")).every(marker =>
                marker.getBoundingClientRect().width <= rail.clientWidth + 1)
        """)

        # ポップアップ内部へのホイール操作で長い属性値の末尾へ到達できる。
        info.scroll_into_view_if_needed()
        info.evaluate("element => { element.scrollTop = 0; }")
        info.hover(position={"x": 20, "y": metrics["height"] / 2})
        page.mouse.wheel(0, metrics["scrollHeight"])
        page.wait_for_function(
            "element => element.scrollTop >= element.scrollHeight - element.clientHeight - 1",
            arg=info.element_handle(),
        )
        scroll = info.evaluate("""element => {
            return {
                top: element.scrollTop,
                maximum: element.scrollHeight - element.clientHeight,
                contentBottom: element.querySelector(".reference-technical-only").getBoundingClientRect().bottom,
                popupBottom: element.getBoundingClientRect().bottom
            };
        }""")
        assert scroll["top"] > 0, scroll
        assert abs(scroll["top"] - scroll["maximum"]) <= 1, scroll
        assert scroll["contentBottom"] <= scroll["popupBottom"] + 1, scroll
        info.scroll_into_view_if_needed()
        _capture_screenshot(
            page,
            e2e_artifact_dir,
            browser_name,
            SCREEN_ID_DIFF_DETAIL,
            f"long-info-{mode}-{output}-scrolled",
            scenario_id="ADR-SC-058",
            full_page=False,
        )
        info.evaluate("element => { element.scrollTop = 0; }")
        _capture_screenshot(
            page,
            e2e_artifact_dir,
            browser_name,
            SCREEN_ID_DIFF_DETAIL,
            f"long-info-{mode}-{output}",
            scenario_id="ADR-SC-058",
            full_page=False,
        )
        info.get_by_role("button", name="閉じる").click()
        expect(info).to_be_hidden()

    def assert_modes(output: str) -> None:
        """左右比較と統合表示を広幅・狭幅で実行する。"""
        page.get_by_role("link", name="左右比較").click()
        expect(page.locator(".diff-view-side-by-side")).to_be_visible()
        for mode in ("side-by-side", "unified"):
            if mode == "unified":
                page.get_by_role("link", name="統合表示").click()
                expect(page.locator(".diff-view-unified")).to_be_visible()
            for width, height in ((1366, 900), (390, 844), (390, 640)):
                page.set_viewport_size({"width": width, "height": height})
                assert_scrollable_info(mode, output)
            page.set_viewport_size({"width": 1366, "height": 900})

    assert_modes("web")
    page.get_by_role("link", name="ページ一覧").click()
    archive_path = tmp_path / "long-info.zip"
    export_readonly_review_package(page, archive_path)
    extracted = tmp_path / "long-info-zip"
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(extracted)
    page.goto((extracted / "index.html").resolve().as_uri())
    _page_link(page, page_path).click()
    assert page.url.startswith("file:")
    assert_modes("zip")


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-036")
def test_adr_sc_036_e2e_opens_exported_package_offline(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-036: ダウンロードしたZIPをfile URLで閲覧できる。"""

    def assert_favicon_loaded() -> None:
        """現在の画面のfaviconがローカル画像として読めることを検証する。"""
        expect(page.locator('link[rel="icon"]')).to_have_attribute("type", "image/png")
        assert page.evaluate("""async () => {
                const image = new Image();
                image.src = document.querySelector('link[rel="icon"]').href;
                await image.decode();
                return [image.naturalWidth, image.naturalHeight];
            }""") == [150, 150]

    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    for site in (old_site, new_site):
        (site / "images").mkdir(parents=True)
        site.joinpath("images", "diagram.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="40">'
            '<rect width="80" height="40" fill="#4f7cac"/></svg>',
            encoding="utf-8",
        )
    old_site.joinpath("review.html").write_text(
        '<article class="doc"><h1>Review package</h1>'
        '<p>Before review text.</p><div class="imageblock"><div class="content">'
        '<img src="images/diagram.svg" alt="Review diagram">'
        "</div></div></article>",
        encoding="utf-8",
    )
    new_site.joinpath("review.html").write_text(
        '<article class="doc"><h1>Review package</h1>'
        '<p>After review text.</p><div class="imageblock"><div class="content">'
        '<img src="images/diagram.svg" alt="Review diagram">'
        "</div></div></article>",
        encoding="utf-8",
    )
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-036-review-package")

    page.goto(live_server.url)
    assert_favicon_loaded()
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("Package Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "review.html").click()
    _open_comment_form(page)
    page.get_by_placeholder("コメント").first.fill("Offline review comment")
    page.get_by_role("button", name="保存").first.click()
    expect(page.get_by_text("Package Reviewer: Offline review comment")).to_be_visible()
    page.get_by_role("link", name="ページ一覧").click()

    archive_path = tmp_path / "review-package.zip"
    export_readonly_review_package(page, archive_path)
    extracted_directory = tmp_path / "review-package"
    extracted_directory.mkdir()
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(extracted_directory)
    assert (extracted_directory / "assets/favicon.png").read_bytes() == (
        Path(__file__).resolve().parents[2] / "msix/Assets/Square150x150Logo.png"
    ).read_bytes()

    network_requests: list[str] = []

    def record_network_request(url: str) -> None:
        """file URL閲覧中のHTTP通信だけを記録する。"""
        if url.startswith(("http://", "https://")):
            network_requests.append(url)

    page.on("request", lambda request: record_network_request(request.url))
    page.goto((extracted_directory / "index.html").resolve().as_uri())

    assert_favicon_loaded()
    expect(page.get_by_role("heading", name="閲覧専用レビュー")).to_be_visible()
    expect(page.get_by_text("1 pages / 1 diffs / 1 comments")).to_be_visible()
    expect(_page_link(page, "review.html")).to_be_visible()
    expect(page.locator("form")).to_have_count(0)
    _page_link(page, "review.html").click()

    expect(page.get_by_role("heading", name="review.html")).to_be_visible()
    assert_favicon_loaded()
    expect(page.locator(".diff-view-side-by-side")).to_be_visible()
    expect(page.locator('.asset-preview img[alt="Review diagram"]')).to_be_visible()
    _show_detail_comment_region(page, page.locator(".comment-item").first)
    expect(page.get_by_text("Package Reviewer: Offline review comment")).to_be_visible()
    expect(
        page.locator(".comment-meta").get_by_text("未解決（open）", exact=True)
    ).to_be_visible()
    created_time = page.locator(".comment-meta time").first
    created_datetime = created_time.get_attribute("datetime")
    assert created_datetime is not None
    expect(created_time).to_have_attribute(
        "datetime", re.compile(r"^20\d\d-\d\d-\d\dT")
    )
    expect(created_time).to_have_text(
        server_module.format_comment_datetime(created_datetime)
    )
    expect(page.locator("form")).to_have_count(0)
    navigation_position = page.locator("[data-diff-navigation-position]")
    expect(navigation_position).to_have_text("未選択 / 1")
    page.get_by_role("button", name="次の差分").click()
    expect(navigation_position).to_have_text("1 / 1")

    page.get_by_role("link", name="統合表示").click()
    assert_favicon_loaded()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    _show_detail_comment_region(page, page.locator(".comment-item").first)
    expect(page.get_by_text("Package Reviewer: Offline review comment")).to_be_visible()
    assert page.locator('a[href^="http:"]').count() == 0
    assert page.locator('a[href^="https:"]').count() == 0
    assert network_requests == []


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-037")
def test_adr_sc_037_e2e_navigates_exported_original_views_offline(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    tmp_path: Path,
    export_readonly_review_package: Callable[[Page, Path], None],
) -> None:
    """ADR-SC-037: 展開したZIPで元画面3種と差分詳細を往復できる。"""
    old_site = tmp_path / "old-original-site"
    new_site = tmp_path / "new-original-site"
    for site in (old_site, new_site):
        (site / "styles").mkdir(parents=True)
        (site / "images").mkdir()
        site.joinpath("images", "background.png").write_bytes(b"background")
        site.joinpath("styles", "site.css").write_text(
            'body { background-image: url("../images/background.png"); }',
            encoding="utf-8",
        )

    def original_html(first: str, second: str) -> str:
        """2差分と安全化対象を持つ元画面HTMLを作る。"""
        return f"""
        <!doctype html><html><head>
          <link rel="stylesheet" href="styles/site.css">
          <script>document.body.dataset.executed = "true";</script>
        </head><body>
          <article class="doc">
            <h1>Offline original</h1>
            <p>{first}</p>
            <p>変更なしの区切り</p>
            <p>{second}</p>
            <img src="https://example.invalid/tracker.png" alt="External tracker">
          </article>
        </body></html>
        """

    old_site.joinpath("review.html").write_text(
        original_html("変更前の先頭", "変更前の末尾"),
        encoding="utf-8",
    )
    new_site.joinpath("review.html").write_text(
        original_html("変更後の先頭", "変更後の末尾"),
        encoding="utf-8",
    )
    db_path = _prepare_runtime_db(e2e_artifact_dir, "adr-sc-037-original-package")

    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("Original Package Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "review.html").click()
    _open_comment_form(page)
    page.get_by_placeholder("コメント").first.fill("Original offline comment")
    page.get_by_role("button", name="保存").first.click()
    page.get_by_role("link", name="ページ一覧").click()

    archive_path = tmp_path / "original-review-package.zip"
    export_readonly_review_package(page, archive_path)
    extracted_directory = tmp_path / "original-review-package"
    extracted_directory.mkdir()
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(extracted_directory)

    network_requests: list[str] = []
    page.on(
        "request",
        lambda request: (
            network_requests.append(request.url)
            if request.url.startswith(("http://", "https://"))
            else None
        ),
    )
    page.goto((extracted_directory / "index.html").resolve().as_uri())
    _page_link(page, "review.html").click()

    expect(page.get_by_role("link", name="元画面比較")).to_be_visible()
    expect(page.get_by_role("link", name="変更前の元画面")).to_be_visible()
    expect(page.get_by_role("link", name="変更後の元画面")).to_be_visible()
    page.get_by_role("link", name="元画面比較").click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )

    expect(page.get_by_role("heading", name="元画面比較: review.html")).to_be_visible()
    expect(page.locator("iframe[data-original-diff-frame]")).to_have_count(2)
    expect(
        page.get_by_role("button", name="変更理由・コメントを表示する")
    ).to_have_attribute("aria-pressed", "false")
    expect(page.get_by_text("Original offline comment")).to_be_hidden()
    _show_original_review_info(page)
    page.get_by_role("button", name="次へ").click()
    expect(page.get_by_text("Original offline comment")).to_be_visible()
    expect(page.locator("form")).to_have_count(0)
    navigation_position = page.locator("[data-original-navigation-position]")
    expect(navigation_position).to_have_text("1 / 2")
    new_original = page.frame_locator('iframe[title="変更後の元画面"]')
    expect(new_original.locator('[data-adr-diff-status="changed"]')).to_have_count(2)
    expect(new_original.locator("script")).to_have_count(0)
    expect(new_original.locator('img[alt="External tracker"]')).not_to_have_attribute(
        "src", re.compile(".+")
    )
    page.get_by_role("button", name="次へ").click()
    expect(navigation_position).to_have_text("2 / 2")
    expect(page.locator("[data-original-reason-active]")).to_be_visible()
    expect(new_original.locator('[data-adr-diff-selected="true"]')).to_have_count(1)

    with page.expect_popup() as popup_info:
        page.get_by_role("link", name="別タブで開く").nth(1).click()
    standalone = popup_info.value
    standalone.wait_for_load_state()
    expect(standalone.get_by_role("heading", name="Offline original")).to_be_visible()
    expect(standalone.locator("script")).to_have_count(0)
    background_image = standalone.locator("body").evaluate(
        "element => getComputedStyle(element).backgroundImage"
    )
    assert "assets/original/" in background_image
    standalone.close()

    page.get_by_role("link", name="この差分の詳細を開く").click()
    expect(page.get_by_role("heading", name="review.html")).to_be_visible()
    assert page.url.endswith("#diff-target-2")
    page.get_by_role("link", name="統合表示", exact=True).click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    page.get_by_role("link", name="元画面比較").click()
    page.locator("[data-original-compare][data-original-enhanced]").wait_for(
        state="attached"
    )
    expect(page.get_by_role("heading", name="元画面比較: review.html")).to_be_visible()
    expect(page.locator("[data-original-navigation-position]")).to_have_text("2 / 2")
    expect(page.locator("[data-original-review-info]")).to_be_visible()
    assert network_requests == []


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-052")
def test_adr_sc_052_e2e_opens_cli_export_offline(
    page: Page, live_server: _LiveServer, tmp_path: Path
) -> None:
    """ADR-SC-052: 起動中のWeb UIと同じ差分・保存済みコメントをCLI版で操作する。"""
    old_site, new_site = tmp_path / "old", tmp_path / "new"
    for root, text in ((old_site, "従来"), (new_site, "更新")):
        root.mkdir()
        (root / "guide.html").write_text(
            '<script>document.body.dataset.executed = "true";</script>'
            '<article class="doc"><h1>手順</h1>'
            f"<p>{text}の開始手順</p><p>変更なしの区切り</p>"
            f"<p>{text}の終了手順</p></article>",
            encoding="utf-8",
        )
    db_path = tmp_path / "review.sqlite3"
    CommentRepository(db_path).save_review_settings(
        ReviewSettings(detect_heading_number_changes=True)
    )

    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, "guide.html").click()
    _open_comment_form(page)
    page.get_by_placeholder("コメント").first.fill("CLIで閲覧する保存済みコメント")
    page.get_by_role("button", name="保存").first.click()
    comment = "CLIで閲覧する保存済みコメント"
    expect(page.locator(".comment-body", has_text=comment)).to_be_visible()
    page.get_by_role("link", name="ページ一覧").click()
    with page.expect_download() as download_info:
        page.get_by_role("button", name="レビューZIPを出力").click()
    web_archive = tmp_path / "web.zip"
    download_info.value.save_as(web_archive)

    # 子プロセスの全体設定と単一起動ロックをテスト用の領域へ向ける。
    runtime = tmp_path / "cli-runtime"
    runtime.mkdir()
    env = {
        **os.environ,
        "HOME": str(runtime),
        "LOCALAPPDATA": str(runtime),
        "XDG_CONFIG_HOME": str(runtime),
        "TMPDIR": str(runtime),
        "TMP": str(runtime),
        "TEMP": str(runtime),
    }
    lock_directory = (
        runtime / "Markup Diff Review" if sys.platform == "win32" else runtime
    )
    lock_path = lock_directory / default_web_service_lock_path().name
    command = shutil.which("markup-diff-review")
    assert command is not None
    cli_archive = tmp_path / "cli.zip"
    with WebServiceInstanceLock(lock_path):
        result = subprocess.run(
            [
                command,
                str(old_site),
                str(new_site),
                "--db",
                str(db_path),
                "--log-file",
                str(tmp_path / "cli.log"),
                "--export-zip",
                str(cli_archive),
            ],
            env=env,
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=30,
        )
    assert result.returncode == 0, result.stderr
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible()

    extracted = tmp_path / "extracted"
    with (
        zipfile.ZipFile(web_archive) as web_zip,
        zipfile.ZipFile(cli_archive) as cli_zip,
    ):
        web_manifest = json.loads(web_zip.read("manifest.json"))
        cli_manifest = json.loads(cli_zip.read("manifest.json"))
        assert cli_manifest["format_version"] == "2.0"
        for key in ("format_version", "comparison", "pages"):
            assert cli_manifest[key] == web_manifest[key]
        assert cli_manifest["comparison"]["review_settings"][
            "detect_heading_number_changes"
        ]
        cli_zip.extractall(extracted)

    remote_requests: list[str] = []

    def record_remote_request(url: str) -> None:
        """file URLでの閲覧中に発生したHTTP・HTTPS要求を記録する。"""
        if url.startswith(("http://", "https://")):
            remote_requests.append(url)

    page.on("request", lambda request: record_remote_request(request.url))
    page.goto((extracted / "index.html").resolve().as_uri())
    expect(page.get_by_role("heading", name="編集可能レビュー")).to_be_visible()
    _page_link(page, "guide.html").click()
    _show_detail_comment_region(page, page.locator(".comment-item", has_text=comment))
    expect(page.locator(".comment-body", has_text=comment)).to_be_visible()
    page.get_by_role("link", name="統合表示", exact=True).click()
    expect(page.locator(".diff-view-unified")).to_be_visible()
    page.get_by_role("link", name="元画面比較", exact=True).click()
    expect(page.locator("[data-original-compare]")).to_have_attribute(
        "data-original-enhanced", ""
    )
    review_toggle = page.get_by_role("button", name="変更理由・コメントを表示する")
    expect(review_toggle).to_have_attribute("aria-pressed", "false")
    original_comment = page.locator(".comment-body", has_text=comment)
    expect(original_comment).to_be_hidden()
    review_toggle.click()
    expect(review_toggle).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="次へ", exact=True).click()
    expect(original_comment).to_be_visible()
    page.get_by_role("button", name="次へ", exact=True).click()
    expect(page.locator("[data-original-navigation-position]")).to_have_text("2 / 2")
    current_original = page.frame_locator('iframe[title="変更後の元画面"]')
    expect(current_original.locator('[data-adr-diff-selected="true"]')).to_contain_text(
        "更新の終了手順"
    )
    expect(current_original.locator("script")).to_have_count(0)
    page.get_by_role("link", name="この差分の詳細を開く").click()
    assert page.url.endswith("#diff-target-2")
    assert remote_requests == []


def _open_page_list(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    *,
    runtime_name: str,
) -> Path:
    """レビュー対象を入力してページ一覧を表示する。

    Args:
        page: Playwrightのページ。
        live_server: e2e用ローカルWeb UI。
        e2e_artifact_dir: e2e成果物ディレクトリ。
        runtime_name: 一時コメントDBを分離するための実行名。

    Returns:
        コメントDBのパス。
    """
    db_path = _prepare_runtime_db(e2e_artifact_dir, runtime_name)
    page.goto(live_server.url)
    expect(page.get_by_role("heading", name="レビュー対象")).to_be_visible()
    page.get_by_label("変更前サイト").fill(str(SAMPLE_DIR / "old-site"))
    page.get_by_label("変更後サイト").fill(str(SAMPLE_DIR / "new-site"))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    return db_path


def _open_overview_detail(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    *,
    runtime_name: str,
    include_unchanged: bool = False,
) -> Path:
    """ページ一覧を表示し、overviewページの差分詳細へ遷移する。

    Args:
        page: Playwrightのページ。
        live_server: e2e用ローカルWeb UI。
        e2e_artifact_dir: e2e成果物ディレクトリ。
        runtime_name: 一時コメントDBを分離するための実行名。
        include_unchanged: 状態フィルターでunchangedも含める場合はTrue。

    Returns:
        コメントDBのパス。
    """
    db_path = _open_page_list(
        page,
        live_server,
        e2e_artifact_dir,
        runtime_name=runtime_name,
    )
    if include_unchanged:
        page.get_by_role("checkbox", name="unchanged").check()
        page.get_by_role("button", name="適用").click()
        expect(page.get_by_text("14 pages")).to_be_visible()
    _page_link(page, "example/2.0/overview.html").click()
    expect(
        page.get_by_role("heading", name="example/2.0/overview.html")
    ).to_be_visible()
    return db_path


def _page_link(page: Page, page_path: str) -> Locator:
    """ページ一覧内のページ詳細リンクを返す。

    Args:
        page: Playwrightのページ。
        page_path: old/newサイトからのページ相対パス。

    Returns:
        対象ページへのリンクlocator。
    """
    return page.get_by_role("link", name=page_path)


def _page_row(page: Page, page_path: str) -> Locator:
    """ページ一覧内で対象ページリンクを含む行を返す。

    Args:
        page: Playwrightのページ。
        page_path: old/newサイトからのページ相対パス。

    Returns:
        対象ページの表行locator。
    """
    return page.locator("tr", has=_page_link(page, page_path))


def _write_progress_sites(tmp_path: Path) -> tuple[Path, Path]:
    """進捗件数を3ページへ固定した変更前後サイトを作成する。

    Args:
        tmp_path: pytestが提供する一時ディレクトリ。

    Returns:
        3ページずつ持つold-siteとnew-siteのパス。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    for page_number in range(1, 4):
        old_site.joinpath(f"page-{page_number}.html").write_text(
            (
                '<article class="doc"><h1>Progress page</h1>'
                f"<p>Before {page_number}</p></article>"
            ),
            encoding="utf-8",
        )
        new_site.joinpath(f"page-{page_number}.html").write_text(
            (
                '<article class="doc"><h1>Progress page</h1>'
                f"<p>After {page_number}</p></article>"
            ),
            encoding="utf-8",
        )
    return old_site, new_site


def _prepare_runtime_db(e2e_artifact_dir: Path, runtime_name: str) -> Path:
    """テストごとに独立した一時コメントDBパスを用意する。

    Args:
        e2e_artifact_dir: e2e成果物ディレクトリ。
        runtime_name: 一時コメントDBを分離するための実行名。

    Returns:
        コメントDBのパス。
    """
    runtime_dir = e2e_artifact_dir / "runtime" / runtime_name
    runtime_dir.mkdir(parents=True, exist_ok=True)
    db_path = runtime_dir / "review.sqlite3"
    db_path.unlink(missing_ok=True)
    return db_path


def _prepare_link_diff_sites(tmp_path: Path) -> tuple[Path, Path]:
    """リンク差分e2e用のold/newサイトを作成する。

    Args:
        tmp_path: pytestが提供する一時ディレクトリ。

    Returns:
        old-siteとnew-siteのパス。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / "example" / "link-diffs.html").write_text(
        _link_diff_html("old"),
        encoding="utf-8",
    )
    (new_site / "example" / "link-diffs.html").write_text(
        _link_diff_html("new"),
        encoding="utf-8",
    )
    return old_site, new_site


def _write_original_review_sites(tmp_path: Path) -> tuple[Path, Path]:
    """元画面の統合レビューE2E用に独立した2差分を持つサイトを作成する。

    Args:
        tmp_path: pytestが提供する一時ディレクトリ。

    Returns:
        old-siteとnew-siteのパス。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    old_site.joinpath("review.html").write_text(
        _original_review_html(
            "手動設定で比較を開始する。",
            "レビューは担当者へ依頼する。",
        ),
        encoding="utf-8",
    )
    new_site.joinpath("review.html").write_text(
        _original_review_html(
            "自動設定で比較を開始する。",
            "レビューは担当者と共同で進める。",
        ),
        encoding="utf-8",
    )
    return old_site, new_site


def _write_original_gap_review_sites(tmp_path: Path) -> tuple[Path, Path]:
    """追加・削除の欠落側位置ガイドを検証するE2E用サイトを作成する。

    Args:
        tmp_path: pytestが提供する一時ディレクトリ。

    Returns:
        old-siteとnew-siteのパス。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    old_site.joinpath("gaps.html").write_text(
        _original_gap_review_html(include_deleted=True, include_added=False),
        encoding="utf-8",
    )
    new_site.joinpath("gaps.html").write_text(
        _original_gap_review_html(include_deleted=False, include_added=True),
        encoding="utf-8",
    )
    return old_site, new_site


def _original_gap_review_html(*, include_deleted: bool, include_added: bool) -> str:
    """共通段落の間に追加または削除段落を置いた元画面HTMLを返す。

    Args:
        include_deleted: 変更前だけに存在する段落を含めるか。
        include_added: 変更後だけに存在する段落を含めるか。

    Returns:
        同期スクロールできる間隔を持つE2E用HTML文字列。
    """
    deleted = "<p>削除される段落</p>" if include_deleted else ""
    added = "<p>追加される段落</p>" if include_added else ""
    return f"""
    <html><head><style>
      body {{ color:#24292f; font-family:system-ui; margin:28px; background:#fff; }}
      article {{ max-width:620px; padding-bottom:700px; }}
      p {{ margin-bottom:520px; border:1px solid #d0d7de; padding:18px; }}
    </style></head><body><article class="doc">
      <h1>追加・削除位置</h1>
      <p>先頭の共通段落</p>
      {deleted}
      <p>中間の共通段落</p>
      {added}
      <p>末尾の共通段落</p>
    </article></body></html>
    """


def _write_long_original_review_sites(tmp_path: Path) -> tuple[Path, Path]:
    """文中の縦長差分へ移動するE2E用サイトを作成する。

    Args:
        tmp_path: pytestが提供する一時ディレクトリ。

    Returns:
        old-siteとnew-siteのパス。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    old_site.joinpath("long-review.html").write_text(
        _long_original_review_html("変更前"), encoding="utf-8"
    )
    new_site.joinpath("long-review.html").write_text(
        _long_original_review_html("変更後"), encoding="utf-8"
    )
    return old_site, new_site


def _original_review_html(first: str, second: str) -> str:
    """元画面レビュー用の2つの変更段落を持つHTMLを返す。

    Args:
        first: 先頭の変更段落。
        second: 末尾の変更段落。

    Returns:
        e2e用Antora風HTML文字列。
    """
    return f"""
    <html>
      <head><style>
        body {{ color:#24292f; font-family:system-ui; margin:28px; background:#fff; }}
        article {{ max-width:620px; padding-bottom:800px; }} h1 {{ font-size:26px; }}
        p {{ border:1px solid #d0d7de; border-radius:8px; padding:18px; }}
        p.original-review-spacer {{ margin-bottom:1100px; }}
      </style></head>
      <body><article class="doc">
        <h1>元画面統合レビュー</h1>
        <p>{first}</p>
        <p class="original-review-spacer">この段落は変更せず、前後の差分を分離する。</p>
        <p>{second}</p>
      </article></body>
    </html>
    """


def _long_original_review_html(version_label: str) -> str:
    """複数差分と文中の縦長差分を持つHTMLを返す。

    Args:
        version_label: 変更前後で差を作る表示文字列。

    Returns:
        e2e用Antora風HTML文字列。
    """
    middle_lines = "\n".join(
        f"<span>縦長差分の共通行 {line_number:02d}</span><br>"
        for line_number in range(1, 31)
    )
    return f"""
    <html>
      <head><style>
        body {{ color:#24292f; font-family:system-ui; margin:28px; background:#fff; }}
        article {{ max-width:620px; padding-bottom:900px; }} h1 {{ font-size:26px; }}
        p {{ border:1px solid #d0d7de; border-radius:8px; padding:18px; }}
        p.document-middle-spacer {{ margin-bottom:700px; }}
        p.long-change {{ line-height:32px; }}
      </style></head>
      <body><article class="doc">
        <h1>縦長差分の移動確認</h1>
        <p>ファイル文頭の変更されない説明である。</p>
        <p>{version_label}の先行差分1</p>
        <p class="document-middle-spacer">文中までの変更されない間隔である。</p>
        <p>{version_label}の先行差分2</p>
        <p>縦長差分の直前にある変更されない説明である。</p>
        <p class="long-change">
          <span data-e2e-long-block-start>{version_label}の縦長差分の先頭</span><br>
          {middle_lines}
          <span data-e2e-long-block-end>縦長差分の末尾</span>
        </p>
        <p>縦長差分の直後にある変更されない説明である。</p>
        <p>{version_label}の後続差分</p>
      </article></body>
    </html>
    """


def _prepare_table_diff_sites(
    tmp_path: Path,
    case: _TableDiffCase,
) -> tuple[Path, Path]:
    """表差分e2e用のold/newサイトを作成する。

    Args:
        tmp_path: pytestが提供する一時ディレクトリ。
        case: 作成する表差分ケース。

    Returns:
        old-siteとnew-siteのパス。
    """
    return _write_table_diff_sites(
        tmp_path,
        title=case.title,
        description="変更行の位置とセルの強調を確認する。",
        old_headers=("項目", "状態"),
        new_headers=("項目", "状態"),
        old_rows=case.old_rows,
        new_rows=case.new_rows,
    )


def _prepare_table_column_diff_sites(
    tmp_path: Path,
    case: _TableColumnDiffCase,
) -> tuple[Path, Path]:
    """表の列差分e2e用のold/newサイトを作成する。

    Args:
        tmp_path: pytestが提供する一時ディレクトリ。
        case: 作成する表列差分ケース。

    Returns:
        old-siteとnew-siteのパス。
    """
    return _write_table_diff_sites(
        tmp_path,
        title=case.title,
        description="変更列の位置とセルの強調を確認する。",
        old_headers=case.old_headers,
        new_headers=case.new_headers,
        old_rows=case.old_rows,
        new_rows=case.new_rows,
    )


def _write_table_diff_sites(
    tmp_path: Path,
    *,
    title: str,
    description: str,
    old_headers: tuple[str, ...],
    new_headers: tuple[str, ...],
    old_rows: tuple[tuple[str, ...], ...],
    new_rows: tuple[tuple[str, ...], ...],
) -> tuple[Path, Path]:
    """指定した表を持つold/newサイトを書き出す。

    Args:
        tmp_path: pytestが提供する一時ディレクトリ。
        title: 画面内に表示するケース名。
        description: ケース名の下に表示する確認内容。
        old_headers: 変更前表の見出しセル。
        new_headers: 変更後表の見出しセル。
        old_rows: 変更前表のデータ行。
        new_rows: 変更後表のデータ行。

    Returns:
        old-siteとnew-siteのパス。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / TABLE_DIFF_PAGE_PATH).write_text(
        _table_diff_html(title, description, old_headers, old_rows),
        encoding="utf-8",
    )
    (new_site / TABLE_DIFF_PAGE_PATH).write_text(
        _table_diff_html(title, description, new_headers, new_rows),
        encoding="utf-8",
    )
    return old_site, new_site


def _write_many_diff_sites(tmp_path: Path, *, diff_count: int) -> tuple[Path, Path]:
    """1ページに指定件数のchanged段落を持つold/newサイトを書き出す。

    Args:
        tmp_path: pytestが提供する一時ディレクトリ。
        diff_count: 生成するchanged段落の件数。

    Returns:
        old-siteとnew-siteのパス。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    for site, side in ((old_site, "更新前"), (new_site, "更新後")):
        sections = "\n".join(
            (f"<h2>レビュー項目 {index}</h2>" f"<p>{side}の設定値 {index}。</p>")
            for index in range(1, diff_count + 1)
        )
        (site / MANY_DIFF_PAGE_PATH).write_text(
            (
                '<html><body><article class="doc">'
                "<h1>多件数の変更箇所ナビゲーション</h1>"
                f"{sections}</article></body></html>"
            ),
            encoding="utf-8",
        )
    return old_site, new_site


def _open_table_diff_detail(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    *,
    old_site: Path,
    new_site: Path,
    runtime_name: str,
) -> Path:
    """表差分用サイトを比較し、差分詳細へ遷移する。

    Args:
        page: Playwrightのページ。
        live_server: e2e用ローカルWeb UI。
        e2e_artifact_dir: e2e成果物ディレクトリ。
        old_site: 変更前サイトのルート。
        new_site: 変更後サイトのルート。
        runtime_name: 一時コメントDBを分離するための実行名。

    Returns:
        コメントDBのパス。
    """
    return _open_generated_diff_detail(
        page,
        live_server,
        e2e_artifact_dir,
        old_site=old_site,
        new_site=new_site,
        page_path=TABLE_DIFF_PAGE_PATH,
        runtime_name=runtime_name,
    )


def _open_generated_diff_detail(
    page: Page,
    live_server: _LiveServer,
    e2e_artifact_dir: Path,
    *,
    old_site: Path,
    new_site: Path,
    page_path: str,
    runtime_name: str,
) -> Path:
    """動的生成したold/newサイトを比較し、指定ページの差分詳細へ遷移する。

    Args:
        page: Playwrightのページ。
        live_server: e2e用ローカルWeb UI。
        e2e_artifact_dir: e2e成果物ディレクトリ。
        old_site: 変更前サイトのルート。
        new_site: 変更後サイトのルート。
        page_path: 差分詳細を開くページ相対パス。
        runtime_name: 一時コメントDBを分離するための実行名。

    Returns:
        コメントDBのパス。
    """
    db_path = _prepare_runtime_db(e2e_artifact_dir, runtime_name)
    page.goto(live_server.url)
    page.get_by_label("変更前サイト").fill(str(old_site))
    page.get_by_label("変更後サイト").fill(str(new_site))
    page.get_by_label("コメントDB").fill(str(db_path))
    page.get_by_label("担当者").fill("E2E Reviewer")
    page.get_by_role("button", name="比較").click()
    expect(page.get_by_role("heading", name="ページ一覧")).to_be_visible(
        timeout=COMPARISON_JOB_COMPLETION_TIMEOUT_MS
    )
    _page_link(page, page_path).click()
    expect(page.get_by_role("heading", name=page_path)).to_be_visible()
    return db_path


def _table_diff_html(
    title: str,
    description: str,
    headers: tuple[str, ...],
    rows: tuple[tuple[str, ...], ...],
) -> str:
    """指定したデータ行を持つ表差分e2e用HTMLを返す。

    Args:
        title: 画面内に表示するケース名。
        description: ケース名の下に表示する確認内容。
        headers: 表の見出しセル。
        rows: 表のデータ行。

    Returns:
        e2e用Antora風HTML文字列。
    """
    header_row = "".join(f"<th>{header}</th>" for header in headers)
    data_rows = "\n".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return f"""
    <html>
      <body>
        <article class="doc">
          <h1>{title}</h1>
          <p>{description}</p>
          <table>
            <tr>{header_row}</tr>
            {data_rows}
          </table>
        </article>
      </body>
    </html>
    """


def _link_diff_html(side: str) -> str:
    """複数リンクと表セルリンクの属性差分を含むHTMLを返す。

    Args:
        side: `old`または`new`の表示側。

    Returns:
        e2e用Antora風HTML文字列。
    """
    text_suffix = "old" if side == "old" else "new"
    second_href = "two-old.html" if side == "old" else "two-new.html"
    table_href = "target-old.html" if side == "old" else "target-new.html"
    return f"""
    <html>
      <body>
        <article class="doc">
          <h1>Inline link diffs</h1>
          <p>Read <a href="overview.html">概要</a> before continuing.</p>
          <p><a href="guide.html">Guide</a> text is {text_suffix}.</p>
          <p>
            Compare <a href="one.html">同名</a> and
            <a href="{second_href}" title="stable">同名</a>.
          </p>
          <table>
            <tr><th>項目</th><th>参照</th></tr>
            <tr><td>仕様</td><td><a href="{table_href}">Target</a></td></tr>
          </table>
        </article>
      </body>
    </html>
    """


def _original_rich_table_html(side: str) -> str:
    """元画面の連続表・複合セル・リンク差分e2e用HTMLを返す。

    Args:
        side: `old`または`new`の表示側。

    Returns:
        元レイアウト確認用の2つの表を含むHTML文字列。
    """
    title = "Old services" if side == "old" else "New services"
    detail = "Old detail" if side == "old" else "New detail"
    rowspan = "2" if side == "old" else "1"
    target = "old.html" if side == "old" else "new.html"
    return f"""
    <html>
      <head><style>
        body {{ color: #24292f; font-family: sans-serif; padding: 12px; }}
        table {{ border-collapse: collapse; margin: 0 0 18px; width: 100%; }}
        caption {{ font-weight: 700; padding: 6px; text-align: left; }}
        th, td {{ border: 1px solid #8c959f; padding: 8px; vertical-align: top; }}
        p {{ margin: 0 0 4px; }} ul {{ margin: 4px 0; padding-left: 20px; }}
        img {{ height: 20px; width: 20px; }}
      </style></head>
      <body><article class="doc">
        <h1>Original table diff</h1>
        <table class="tableblock">
          <caption class="title">Table 1. {title}</caption>
          <thead><tr><th>Name</th><th>Detail</th></tr></thead>
          <tbody>
            <tr><td rowspan="{rowspan}">Alpha</td>
              <td aria-label="Original detail cell"><p>{detail} <a href="guide.html">guide</a><br>line</p>
                <ul><li>Nested item</li></ul>
                <img src="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg'/%3E" alt="Diagram"></td></tr>
            <tr><td colspan="1">Same</td></tr>
          </tbody>
        </table>
        <table class="tableblock">
          <caption class="title">Table 2. References</caption>
          <thead><tr><th>Kind</th><th>Link</th></tr></thead>
          <tbody><tr><td>Spec</td><td><a href="{target}">Target</a></td></tr></tbody>
        </table>
      </article></body>
    </html>
    """


def _capture_screenshot(
    page: Page,
    e2e_artifact_dir: Path,
    browser_name: str,
    screen_id: str,
    screen_name: str,
    scenario_id: str = "ADR-SC-007",
    *,
    full_page: bool = True,
    section: Locator | None = None,
) -> Path:
    """仕様書掲載候補にも使える画面スクリーンショットを保存する。

    Args:
        page: Playwrightのページ。
        e2e_artifact_dir: e2e成果物ディレクトリ。
        browser_name: Playwrightが実行中のブラウザ名。
        screen_id: 画面仕様書で定義した`ADR-UI-*`形式の画面ID。
        screen_name: 画面状態を識別する短い名前。
        scenario_id: 画面証跡に対応する`ADR-SC-*`形式のシナリオID。
        full_page: 文書全体を撮影する場合はTrue、現在のviewportだけの場合はFalse。
        section: 画面全体に代えて撮影する領域。

    Returns:
        保存したスクリーンショットのパス。
    """
    assert screen_id in SCREEN_IDS
    screenshot_dir = e2e_artifact_dir / "screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    normalized_screen_id = screen_id.lower()
    viewport = page.viewport_size
    viewport_name = (
        f"{viewport['width']}x{viewport['height']}"
        if viewport is not None
        else VIEWPORT_NAME
    )
    screenshot_path = screenshot_dir / (
        f"{scenario_id.lower()}-{normalized_screen_id}-{screen_name}-"
        f"{browser_name}-{viewport_name}.png"
    )
    if section is None:
        page.screenshot(path=str(screenshot_path), full_page=full_page)
    else:
        section.screenshot(path=str(screenshot_path))
    assert screenshot_path.stat().st_size > 0
    return screenshot_path


def _run_git(repository: Path, *arguments: str) -> None:
    """e2e入力リポジトリへGitコマンドを実行する。

    Args:
        repository: Gitリポジトリルート。
        arguments: gitへ渡す引数。
    """
    subprocess.run(
        ("git", "-C", str(repository), *arguments),
        check=True,
        capture_output=True,
    )


def _git_output(repository: Path, *arguments: str) -> str:
    """e2e入力リポジトリのGit標準出力を返す。

    Args:
        repository: Gitリポジトリルート。
        arguments: gitへ渡す引数。

    Returns:
        前後空白を除いた標準出力。
    """
    return subprocess.run(
        ("git", "-C", str(repository), *arguments),
        check=True,
        capture_output=True,
        encoding="utf-8",
        text=True,
    ).stdout.strip()


def _git_review_svg(label: str) -> str:
    """Git比較e2eで内容変更を検出するローカルSVGを返す。

    Args:
        label: SVG内に埋め込むoldまたはnewの識別文字列。

    Returns:
        外部参照を持たないSVG文字列。
    """
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="80">'
        '<rect width="240" height="80" fill="#eef3f8"/>'
        f'<text x="24" y="48">{label}</text>'
        "</svg>"
    )
