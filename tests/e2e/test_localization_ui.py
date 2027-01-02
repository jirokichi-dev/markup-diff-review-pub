"""地域付きブラウザ言語、閲覧専用ZIP、長い訳文の表示を検証する。"""

from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Protocol
import zipfile

from babel.messages.catalog import Catalog
from babel.messages.mofile import write_mo
from playwright.sync_api import Browser, Page, expect
import pytest

from markup_diff_review import localization


class LocalServer(Protocol):
    """通常Web UIへ接続するfixtureのURL契約である。"""

    url: str


@pytest.fixture
def page_in_language(browser: Browser) -> Iterator[Callable[[str], Page]]:
    """browserで指定localeのページを作り、テスト終了時に閉じる。"""
    with ExitStack() as stack:

        def open_page(locale: str) -> Page:
            """localeをHTTPのブラウザ言語として送るページを開く。"""
            context = browser.new_context(
                locale=locale, viewport={"width": 390, "height": 900}
            )
            stack.callback(context.close)
            return context.new_page()

        yield open_page


def assert_labels_fit(page: Page) -> None:
    """pageの操作領域に横スクロールや切れた操作ラベルがないことを確認する。"""
    widths = page.evaluate("""() => ({
      viewport: innerWidth,
      document: document.documentElement.scrollWidth,
      overflowing: Array.from(document.querySelectorAll("main *"))
        .filter(element => element.getBoundingClientRect().right > innerWidth + 1)
        .slice(0, 12)
        .map(element => [element.tagName, element.className, element.getBoundingClientRect().right]),
    })""")
    assert widths["document"] <= widths["viewport"] + 1, widths
    measured = page.locator(
        "button:visible, .settings-link:visible, .settings-option:visible"
    ).evaluate_all(
        """elements => elements
        .filter(element => element.clientWidth > 0 && element.clientHeight > 0)
        .map(element => ({
          text: element.textContent.trim(),
          width: element.scrollWidth - element.clientWidth,
          height: element.scrollHeight - element.clientHeight,
        }))"""
    )
    assert all(
        item["width"] <= 2 and item["height"] <= 2 for item in measured
    ), measured


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-057")
@pytest.mark.screen("ADR-UI-008")
def test_adr_sc_057_browser_language_and_zip(
    page_in_language: Callable[[str], Page],
    live_server: LocalServer,
    tmp_path: Path,
    e2e_artifact_dir: Path,
    browser_name: str,
) -> None:
    """ADR-SC-057: pageから設定を往復し、展開したZIPの言語固定を確認する。

    Args:
        page_in_language: 指定言語でブラウザページを作るfixture。
        live_server: 比較に利用するローカルサーバー。
        tmp_path: 合成サイトとZIPの作業領域。
        e2e_artifact_dir: スクリーンショットの保存先。
        browser_name: スクリーンショットに記録するブラウザ。
    """
    page = page_in_language("en-GB")
    page.goto(live_server.url)
    expect(page.locator("html")).to_have_attribute("lang", "en")
    page.get_by_role("link", name="Settings", exact=True).click()
    for width in (320, 390, 1366):
        page.set_viewport_size({"width": width, "height": 900})
        assert_labels_fit(page)
    screenshots = e2e_artifact_dir / "screenshots"
    screenshots.mkdir(exist_ok=True, parents=True)
    page.set_viewport_size({"width": 390, "height": 900})
    page.screenshot(
        path=str(
            screenshots / f"adr-sc-057-adr-ui-008-english-{browser_name}-390x900.png"
        ),
        full_page=True,
    )
    page.get_by_label("Display language", exact=True).select_option("ja")
    page.get_by_role("button", name="Save settings").click()
    expect(page.locator("html")).to_have_attribute("lang", "ja")
    page.get_by_label("表示言語", exact=True).select_option("auto")
    page.get_by_role("button", name="設定を保存").click()
    expect(page.locator("html")).to_have_attribute("lang", "en")
    page.get_by_role("link", name="Back to comparison", exact=False).click()
    for side in ("before", "after"):
        root = tmp_path / side
        root.mkdir()
        for name in ("guide.html", "usage.html"):
            (root / name).write_text(
                f'<article class="doc"><h2>Guide</h2><p>Example {side} {name}</p></article>',
                encoding="utf-8",
            )
    page.get_by_label("Before site").fill(str(tmp_path / "before"))
    page.get_by_label("After site").fill(str(tmp_path / "after"))
    page.get_by_label("Comment database").fill(str(tmp_path / "comments.sqlite3"))
    page.get_by_role("button", name="Compare", exact=True).click()
    expect(page.get_by_role("heading", name="Page list")).to_be_visible(timeout=30000)
    with page.expect_download() as download:
        page.get_by_role("button", name="Export review ZIP", exact=True).click()
    archive_path = download.value.path()
    assert archive_path is not None
    unpacked = tmp_path / "zip"
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(unpacked)
    page = page_in_language("ja-JP")
    page.goto((unpacked / "index.html").as_uri())
    expect(page.locator("html")).to_have_attribute("lang", "en")
    expect(page.get_by_role("heading", name="Editable review")).to_be_visible()
    assert_labels_fit(page)
    page.get_by_role("link", name="guide.html").click()
    expect(page.get_by_role("button", name="Switch file")).to_be_visible()
    page.get_by_role("button", name="Switch file").click()
    expect(page.get_by_role("dialog", name="Switch file")).to_be_visible()
    expect(
        page.get_by_role("dialog", name="Switch file").get_by_role("status")
    ).to_have_text("Count: 1")
    page.get_by_role("link", name="usage.html", exact=False).click()
    expect(page.get_by_role("heading", name="usage.html", exact=False)).to_be_visible()
    assert_labels_fit(page)


@pytest.mark.e2e
@pytest.mark.scenario("ADR-SC-057")
def test_adr_sc_057_pseudo_translation_reflows_controls(
    page_in_language: Callable[[str], Page],
    live_server: LocalServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-057: pageで長い訳文と欠落訳を持つテスト用言語を確認する。

    Args:
        page_in_language: 疑似言語でブラウザページを作るfixture。
        live_server: テスト用カタログを参照するローカルWeb UI。
        tmp_path: 疑似翻訳ファイルを配置する領域。
        monkeypatch: 翻訳ファイルの探索先とテスト用言語を一時変更する。
    """
    locale = "en-XA"
    locales = tmp_path / "locales"
    catalog_path = locales / locale / "LC_MESSAGES" / "messages.mo"
    catalog_path.parent.mkdir(parents=True)
    catalog = Catalog(locale="en")
    expanded = {
        "設定を保存": "Save application settings now",
        "表示言語": "Language used to display the application",
        "ブラウザの言語に従う": "Automatically follow browser language preferences",
        "画面と出力する閲覧専用ZIPの言語を選ぶ。": (
            "Choose the display language for the application and read-only review packages."
        ),
    }
    for source, translation in expanded.items():
        catalog.add(source, translation)
    with catalog_path.open("wb") as stream:
        write_mo(stream, catalog)
    (locales / "javascript.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(localization, "LOCALE_DIR", locales)
    monkeypatch.setitem(localization.LANGUAGE_NAMES, locale, "Expanded test language")
    page = page_in_language(locale)
    page.set_viewport_size({"width": 320, "height": 900})
    page.goto(f"{live_server.url}/settings")
    expect(page.locator("html")).to_have_attribute("lang", locale)
    expect(page.get_by_role("heading", name="設定", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name=expanded["設定を保存"])).to_be_visible()
    expect(page.get_by_label(expanded["表示言語"], exact=True)).to_be_visible()
    assert_labels_fit(page)
