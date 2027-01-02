"""Web UIシナリオを検証するテストである。"""

import asyncio
from contextlib import closing
import io
import json
import logging
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
import zipfile

import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI

from markup_diff_review import __version__
from markup_diff_review import japanese_inline_diff
from markup_diff_review import server as server_module
from markup_diff_review.asciidoctor_runtime import ConversionDiagnostic
from markup_diff_review.comparison_session import (
    ComparisonSession,
    ComparisonSessionStore,
    ConversionReport,
    GitChangeStatus,
    GitPageChange,
)
from markup_diff_review.git_asciidoc import GitComparisonSnapshot
from markup_diff_review.git_capability import GitCapability
from markup_diff_review.models import (
    ContentBlock,
    DiffBlock,
    InlineComparisonSegment,
    InlineReference,
    ReviewSettings,
)
from markup_diff_review.repository import CommentRepository
from markup_diff_review.settings_repository import (
    ApplicationSettings,
    ApplicationSettingsRepository,
)
from markup_diff_review.server import create_app

ASGI_REQUEST_TIMEOUT_SECONDS = 15


@pytest.mark.scenario("ADR-SC-056")
def test_adr_sc_056_file_switch_uses_completed_job_summaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-056: 両画面が比較済み候補を再利用し、状態と比較条件を照合する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app(initial_settings_path=tmp_path / "settings.sqlite3")
    build_summaries = server_module.build_page_summaries

    def prepare_with_failed_page(
        *args: Any, **kwargs: Any
    ) -> tuple[server_module.PageSummary, ...]:
        """argsとkwargsの比較結果へ判定不能なページを追加する。"""
        return (
            *build_summaries(*args, **kwargs),
            server_module.PageSummary("example/failed.html", "conversion_failed", 0, 0),
        )

    monkeypatch.setattr(server_module, "build_page_summaries", prepare_with_failed_page)
    result = _asgi_request(
        app,
        "GET",
        "/",
        query_string=urlencode(
            {
                "old_site": str(old_site),
                "new_site": str(new_site),
                "db_path": str(tmp_path / "review.sqlite3"),
                "status_filter_applied": "1",
                "status": ["added", "modified", "unchanged", "conversion_failed"],
            },
            doseq=True,
        ),
    )
    assert result.status_code == 200
    document = BeautifulSoup(result.text, "html.parser")
    detail_link = next(
        link for link in document.select("a") if link.get_text() == "example/index.html"
    )
    query = urlparse(str(detail_link["href"])).query
    assert "comparison_job=" in query

    def disallow_full_comparison(*_args: Any, **_kwargs: Any) -> None:
        """保持済みの結果で全ページの再計算が発生したら失敗させる。"""
        pytest.fail("保持済みページ要約を再計算した")

    monkeypatch.setattr(server_module, "build_page_summaries", disallow_full_comparison)
    for route in ("/page", "/page/original-compare"):
        response = _asgi_request(app, "GET", route, query_string=query)
        assert response.status_code == 200
        options = BeautifulSoup(response.text, "html.parser").select_one(
            "[data-file-switch-entries]"
        )
        assert options is not None
        assert json.loads(options.get_text()) == [
            ["example/added.html", "added", 1],
            ["example/unchanged.html", "unchanged", 0],
        ]

    unrelated = parse_qs(query)
    unrelated["db_path"] = [str(tmp_path / "different.sqlite3")]
    response = _asgi_request(
        app, "GET", "/page", query_string=urlencode(unrelated, doseq=True)
    )
    assert response.status_code == 200
    assert "data-file-switch-entries" not in response.text


@pytest.mark.scenario("ADR-SC-055")
def test_adr_sc_055_japanese_inline_batch_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-055: 語区間の一括処理と文字単位・区間単位の復帰を確認する。"""
    replace = ("利用者に", "使用者に")
    insert = ("公開情報", "非公開情報")
    long_region = ("保" * 513, "更" * 513)
    split_calls: list[tuple[str, ...]] = []
    tokens = {
        "利用者に": ("利用者", "に"),
        "使用者に": ("使用者", "に"),
        "公開情報": ("公開", "情報"),
        "非公開情報": ("非公開", "情報"),
    }

    def split(_node: Path, texts: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
        """試験用の語境界を、受け取った順に返す。"""
        split_calls.append(texts)
        return tuple(tokens[text] for text in texts)

    monkeypatch.setattr(
        japanese_inline_diff, "resolve_node_executable", lambda: Path("node")
    )
    monkeypatch.setattr(japanese_inline_diff, "_split_words", split)
    assert server_module._text_diff_segments(*replace, "new")[0].text == "使"
    assert split_calls == []
    diffs = japanese_inline_diff.build_word_diffs(
        (replace, insert, replace, long_region)
    )
    assert split_calls == [replace + insert]
    assert server_module._text_diff_segments(*replace, "new", diffs)[0].text == "使用者"
    assert server_module._text_diff_segments(*insert, "new", diffs)[0].text == "非"
    assert (
        server_module._text_diff_segments(*long_region, "new", diffs)[0].text
        == long_region[1]
    )
    for before, after in (
        ("Use old mode.", "Use new mode."),
        ("https://example.test/旧", "https://example.test/新"),
    ):
        assert server_module._text_diff_segments(before, after, "new", diffs) == (
            server_module._text_diff_segments(before, after, "new")
        )

    def unavailable(
        _node: Path, _texts: tuple[str, ...]
    ) -> tuple[tuple[str, ...], ...]:
        """語境界の取得失敗を模擬する。"""
        raise subprocess.TimeoutExpired("node", 2)

    monkeypatch.setattr(japanese_inline_diff, "_split_words", unavailable)
    fallback = japanese_inline_diff.build_word_diffs((replace, long_region))
    assert fallback == {replace: None, long_region: (("replace", *long_region),)}
    assert server_module._text_diff_segments(*replace, "new", fallback) == (
        server_module._text_diff_segments(*replace, "new")
    )


@pytest.mark.scenario("ADR-SC-055")
@pytest.mark.parametrize(("frozen", "limit"), [(False, 2), (True, 5)])
def test_adr_sc_055_bundled_word_segmenter_allows_cold_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frozen: bool, limit: int
) -> None:
    """ADR-SC-055: 配布用Node.jsの初回起動に必要な待機時間を確保する。"""
    monkeypatch.setattr(japanese_inline_diff.sys, "frozen", frozen, raising=False)

    def node_run(
        args: tuple[str, ...], **options: Any
    ) -> subprocess.CompletedProcess[str]:
        """argsの実行を模擬し、optionsから語分割の待機制限を検証する。"""
        assert options["timeout"] == limit
        return subprocess.CompletedProcess(args, 0, stdout='[["利用","者"],["使用者"]]')

    monkeypatch.setattr(japanese_inline_diff.subprocess, "run", node_run)
    result = japanese_inline_diff._split_words(tmp_path / "node", ("利用者", "使用者"))
    assert result == (("利用", "者"), ("使用者",))


@pytest.mark.scenario("ADR-SC-055")
@pytest.mark.parametrize(
    ("length", "prefix_length", "old_word", "new_word", "deleted", "added"),
    (
        (513, 0, "利用者", "使用者", "利", "使"),
        (1026, 512, "利用者", "使用者", "利", "使"),
        (1026, 512, "公開情報", "非公開情報", "", "非"),
        (1026, 512, "非公開情報", "公開情報", "非", ""),
    ),
)
def test_adr_sc_055_highlights_only_changed_characters_in_long_regions(
    length: int,
    prefix_length: int,
    old_word: str,
    new_word: str,
    deleted: str,
    added: str,
) -> None:
    """ADR-SC-055: 指定した長さ・位置での置換、挿入、削除と本文復元を確かめる。"""
    prefix = "前" * prefix_length
    suffix = "後" * (length - prefix_length - len(old_word))
    old_text = prefix + old_word + suffix
    new_text = prefix + new_word + suffix
    diffs = japanese_inline_diff.build_word_diffs(((old_text, new_text),))

    old_segments = server_module._text_diff_segments(old_text, new_text, "old", diffs)
    new_segments = server_module._text_diff_segments(old_text, new_text, "new", diffs)
    assert [part.text for part in old_segments if part.status == "deleted"] == (
        [deleted] if deleted else []
    )
    assert [part.text for part in new_segments if part.status == "added"] == (
        [added] if added else []
    )
    # 強調がない側は空の表示セグメントを返し、テンプレートが元の本文を表示する。
    assert "".join(part.text for part in old_segments) == (old_text if deleted else "")
    assert "".join(part.text for part in new_segments) == (new_text if added else "")
    operations = diffs[old_text, new_text]
    assert operations is not None
    assert "".join(before for _, before, _ in operations) == old_text
    assert "".join(after for _, _, after in operations) == new_text


@pytest.mark.scenario("ADR-SC-055")
def test_adr_sc_055_applies_separate_page_budgets_to_words_and_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-055: 注入した小さい上限でページ予算と共通部分の扱いを確かめる。"""
    monkeypatch.setattr(japanese_inline_diff, "_REGION_LIMIT", 4)
    monkeypatch.setattr(japanese_inline_diff, "_PAGE_LIMIT", 12)
    monkeypatch.setattr(
        japanese_inline_diff, "resolve_node_executable", lambda: Path("node")
    )
    selected = (("利用者", "使用者"), ("登録日", "更新日"))

    def split(_node: Path, texts: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
        """語分割に渡した本文を確認し、入力をそれぞれ一語として返す。"""
        assert texts == selected[0] + selected[1]
        return tuple((text,) for text in texts)

    monkeypatch.setattr(japanese_inline_diff, "_split_words", split)
    word_page_overflow = ("旧中値", "新中段")
    character_region_overflow = ("先甲共通部乙末", "先丙共通部丁末")
    character_page_overflow = ("先甲共通乙末", "先丙共通丁末")
    fits_remaining_budget = ("先甲中乙末", "先丙中丁末")
    after_exhaustion = ("先甲中乙後", "先戊中己後")
    insert_after_exhaustion = ("先先先要点末", "先先先新要点末")
    diffs = japanese_inline_diff.build_word_diffs(
        (
            *selected,
            word_page_overflow,
            word_page_overflow,
            character_region_overflow,
            character_page_overflow,
            fits_remaining_budget,
            after_exhaustion,
            insert_after_exhaustion,
        )
    )

    assert diffs[selected[0]] == (("replace", *selected[0]),)
    assert diffs[word_page_overflow] == (
        ("replace", "旧", "新"),
        ("equal", "中", "中"),
        ("replace", "値", "段"),
    )
    assert diffs[character_region_overflow] == (
        ("equal", "先", "先"),
        ("replace", "甲共通部乙", "丙共通部丁"),
        ("equal", "末", "末"),
    )
    assert diffs[character_page_overflow] == (
        ("equal", "先", "先"),
        ("replace", "甲共通乙", "丙共通丁"),
        ("equal", "末", "末"),
    )
    assert diffs[fits_remaining_budget] == (
        ("equal", "先", "先"),
        ("replace", "甲", "丙"),
        ("equal", "中", "中"),
        ("replace", "乙", "丁"),
        ("equal", "末", "末"),
    )
    assert diffs[after_exhaustion] == (
        ("equal", "先", "先"),
        ("replace", "甲中乙", "戊中己"),
        ("equal", "後", "後"),
    )
    assert diffs[insert_after_exhaustion] == (
        ("equal", "先先先", "先先先"),
        ("insert", "", "新"),
        ("equal", "要点末", "要点末"),
    )


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_shows_page_list_and_full_context_diff_detail(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 初期画面から変更ページ一覧と全文差分詳細を表示できることを検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app()

    list_response = _asgi_request(
        app,
        "GET",
        "/",
        params={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert list_response.status_code == 200
    assert "example/index.html" in list_response.text
    assert "modified" in list_response.text
    assert "example/added.html" in list_response.text
    assert "added" in list_response.text
    assert "example/deleted.html" in list_response.text
    assert "deleted" in list_response.text
    assert "example/unchanged.html" not in list_response.text
    assert "3 pages" in list_response.text

    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert detail_response.status_code == 200
    assert "content-segment-unchanged" in detail_response.text
    assert "change-block-changed" in detail_response.text
    assert "Example" in detail_response.text
    assert "更新前" in detail_response.text
    assert "更新後" in detail_response.text
    assert (
        '<span class="inline-diff inline-diff-deleted">Old</span>'
        in detail_response.text
    )
    assert (
        '<span class="inline-diff inline-diff-added">New</span>' in detail_response.text
    )
    assert "paragraph" in detail_response.text
    assert "コメント" in detail_response.text
    assert "元画面比較" in detail_response.text
    assert "変更前の元画面" in detail_response.text
    assert "変更後の元画面" in detail_response.text
    assert "/page/original-compare" in detail_response.text
    assert "/original/old/" in detail_response.text
    assert "/original/new/" in detail_response.text


@pytest.mark.scenario("ADR-SC-045")
def test_adr_sc_045_renders_file_and_full_heading_context_on_review_views(
    tmp_path: Path,
) -> None:
    """ADR-SC-045: 差分詳細・元画面比較へファイルと6階層の全文を表示する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    relative_path = Path("manual") / ("nested-" + "a" * 120) / "context.html"
    headings = tuple(character * 200 for character in "階ＡＢＣＤＥ")
    heading_html = "".join(
        f"<h{level}>{heading}</h{level}>"
        for level, heading in enumerate(headings, start=1)
    )
    for root, paragraph in ((old_site, "変更前本文"), (new_site, "変更後本文")):
        target = root / relative_path
        target.parent.mkdir(parents=True)
        target.write_text(
            f'<article class="doc">{heading_html}<p>{paragraph}</p></article>',
            encoding="utf-8",
        )
    params = {
        "page_path": relative_path.as_posix(),
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(tmp_path / "review.sqlite3"),
        "user": "Reviewer",
    }
    app = create_app()

    detail_response = _asgi_request(app, "GET", "/page", params=params)
    original_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params=params,
    )
    package_response = _asgi_request(
        app,
        "POST",
        "/review-package",
        data={"comparison_mode": "generated_sites", **params},
    )

    assert detail_response.status_code == 200
    detail = BeautifulSoup(detail_response.text, "html.parser")
    location = detail.select_one(".change-block .diff-location")
    assert location is not None
    assert relative_path.as_posix() in location.get_text(" ", strip=True)
    assert all(heading in location.get_text(" ", strip=True) for heading in headings)
    target = detail.select_one("[data-diff-target][data-diff-context]")
    assert target is not None
    context = str(target["data-diff-context"])
    assert relative_path.as_posix() in context
    assert all(heading in context for heading in headings)
    assert str(tmp_path) not in location.get_text(" ", strip=True)
    assert str(tmp_path) not in context
    assert detail.select_one(".diff-location-technical code") is not None

    assert original_response.status_code == 200
    original = BeautifulSoup(original_response.text, "html.parser")
    assert not original.select("[data-original-location] .diff-location")
    location_template = original.select_one("[data-original-location-template]")
    assert location_template is not None
    original_location = BeautifulSoup(
        location_template.decode_contents(), "html.parser"
    ).select_one(".diff-location")
    assert original_location is not None
    assert relative_path.as_posix() in original_location.get_text(" ", strip=True)
    assert all(
        heading in original_location.get_text(" ", strip=True) for heading in headings
    )
    assert original.select_one("[data-original-location-template]") is not None
    # 理由パネルと独立した詳細表示にも、同じ全文を安全に保持する。
    location_dialog = original.select_one("dialog[data-original-location-dialog]")
    assert location_dialog is not None
    assert location_dialog.get("aria-labelledby") == "original-location-heading"
    dialog_location = location_dialog.select_one("[data-original-location-detail]")
    assert dialog_location is not None
    assert not dialog_location.get_text(" ", strip=True)
    assert original.select_one('[data-original-location-open][aria-haspopup="dialog"]')

    assert package_response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(package_response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        page_entry = next(
            page
            for page in manifest["pages"]
            if page["page_path"] == relative_path.as_posix()
        )
        exported_detail = archive.read(
            page_entry["detail_pages"]["side_by_side"]
        ).decode("utf-8")
        exported_original = archive.read(
            page_entry["original_pages"]["compare"]
        ).decode("utf-8")
    assert relative_path.as_posix() in exported_detail
    assert relative_path.as_posix() in exported_original
    assert all(heading in exported_detail for heading in headings)
    assert all(heading in exported_original for heading in headings)
    exported_document = BeautifulSoup(exported_original, "html.parser")
    assert exported_document.select_one("dialog[data-original-location-dialog]")
    assert exported_document.select_one("dialog form") is None


@pytest.mark.scenario("ADR-SC-045")
def test_adr_sc_045_preserves_1024_path_escaping_and_git_source_mapping(
    tmp_path: Path,
) -> None:
    """ADR-SC-045: 1024文字パスを保持し、Git比較ではAsciiDoc相対パスを使う。"""
    relative_path = "/".join((*("a" * 200 for _ in range(4)), "f" * 215 + ".html"))
    assert len(relative_path) == 1024
    japanese = "長" * 200
    ascii_heading = "A" * 200
    location = server_module.DetailDocumentLocation(
        file_path=relative_path,
        old_heading_paths=(japanese, ascii_heading, "<script>alert(1)</script>"),
        new_heading_paths=(japanese, ascii_heading, "変更後"),
    )

    template = server_module.TEMPLATES.env.from_string(
        "{% import 'diff_location.html' as diff_location %}"
        "{{ diff_location.render(location, status, diff_blocks) }}"
    )
    rendered = template.render(
        location=location,
        status="changed",
        diff_blocks=(),
    )
    document = BeautifulSoup(rendered, "html.parser")
    file_path = document.select_one(".diff-location code")
    assert file_path is not None
    assert file_path.get_text() == relative_path
    assert japanese in document.get_text(" ", strip=True)
    assert ascii_heading in document.get_text(" ", strip=True)
    assert "<script>alert(1)</script>" in document.get_text(" ", strip=True)
    assert document.select("script") == []

    git_state = server_module.ReviewState(
        old_site=tmp_path / "old",
        new_site=tmp_path / "new",
        db_path=tmp_path / "review.sqlite3",
        user="Reviewer",
        comparison_mode="git_revisions",
        git_changes=(
            GitPageChange(
                source_path="modules/ROOT/pages/guide.adoc",
                html_path="guide.html",
                status="modified",
            ),
        ),
    )
    assert server_module._display_source_path(git_state, "guide.html") == (
        "modules/ROOT/pages/guide.adoc"
    )
    unsafe_state = server_module.ReviewState(
        old_site=tmp_path / "old",
        new_site=tmp_path / "new",
        db_path=tmp_path / "review.sqlite3",
        user="Reviewer",
        comparison_mode="git_revisions",
        git_changes=(
            GitPageChange(
                source_path=str(tmp_path / "private.adoc"),
                html_path="guide.html",
                status="modified",
            ),
        ),
    )
    assert server_module._display_source_path(unsafe_state, "guide.html") == (
        "guide.html"
    )
    no_heading_location = server_module._detail_document_location(
        (
            server_module._AlignedBlock(
                status="changed",
                block_id="guide.html:0:old:new",
                old_block=ContentBlock(kind="paragraph", text="変更前"),
                new_block=ContentBlock(kind="paragraph", text="変更後"),
            ),
        ),
        "guide.html",
    )
    assert no_heading_location.old_heading_paths == ("文書冒頭（見出しなし）",)
    assert no_heading_location.new_heading_paths == ("文書冒頭（見出しなし）",)


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_renders_diff_navigation_contract_and_unique_targets(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 差分件数と一意な移動対象のHTML契約が一致することを検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)

    response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    document = BeautifulSoup(response.text, "html.parser")
    navigation = document.select_one(
        '[data-diff-navigation][aria-label="変更箇所ナビゲーション"]'
    )
    assert navigation is not None
    assert navigation.select_one('[data-diff-navigation-action="first"][disabled]')
    assert navigation.select_one('[data-diff-navigation-action="previous"][disabled]')
    assert navigation.select_one('[data-diff-navigation-action="next"][disabled]')
    position = navigation.select_one("[data-diff-navigation-position]")
    assert position is not None
    assert position.get_text(" ", strip=True).startswith("未選択 / ")
    candidates = document.select("[data-diff-target][data-diff-id][data-diff-status]")
    unique_diff_ids: set[str] = set()
    for candidate in candidates:
        candidate_id = candidate.get("data-diff-id")
        assert isinstance(candidate_id, str)
        unique_diff_ids.add(candidate_id)
    total = navigation.get("data-diff-total")
    assert isinstance(total, str)
    assert len(unique_diff_ids) == int(total)
    assert all(candidate.get("id") is None for candidate in candidates)
    assert document.select_one(
        'input[name="return_fragment"][data-diff-return-fragment]'
    )
    fragment_links = document.select("[data-preserve-diff-fragment]")
    assert len(fragment_links) == 4
    assert {link.get_text(" ", strip=True) for link in fragment_links} == {
        "元画面比較",
        "左右比較",
        "統合表示",
        "日本語の差分強調（β） OFF",
    }

    unchanged_response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            "page_path": "example/unchanged.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    unchanged_document = BeautifulSoup(unchanged_response.text, "html.parser")
    unchanged_navigation = unchanged_document.select_one("[data-diff-navigation]")
    assert unchanged_navigation is not None
    assert unchanged_navigation.get("data-diff-total") == "0"
    unchanged_position = unchanged_navigation.select_one(
        "[data-diff-navigation-position]"
    )
    assert unchanged_position is not None
    assert unchanged_position.get_text(" ", strip=True) == "0 / 0"
    assert unchanged_document.select("[data-diff-target]") == []


@pytest.mark.scenario("ADR-SC-044")
def test_adr_sc_044_renders_diff_block_comment_counts(tmp_path: Path) -> None:
    """ADR-SC-044: 差分詳細だけにブロック別の全コメント件数を出力する。"""
    old_site, new_site = _write_original_navigation_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    base_params = {
        "page_path": "example/index.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
    }
    initial_response = _asgi_request(app, "GET", "/page", params=base_params)
    initial_document = BeautifulSoup(initial_response.text, "html.parser")
    initial_candidates = initial_document.select(
        "[data-diff-target][data-diff-id][data-diff-comment-count]"
    )
    diff_ids = list(
        dict.fromkeys(
            str(candidate["data-diff-id"]) for candidate in initial_candidates
        )
    )
    assert len(diff_ids) > 1
    assert all(
        candidate["data-diff-comment-count"] == "0" for candidate in initial_candidates
    )

    repository = CommentRepository(db_path)
    repository.add_comment(
        "example/index.html",
        diff_ids[0],
        "未解決コメント",
        author="Reviewer",
    )
    resolved = repository.add_comment(
        "example/index.html",
        diff_ids[0],
        "解決済みコメント",
        author="Reviewer",
    )
    repository.resolve_comment(resolved.id)

    response = _asgi_request(app, "GET", "/page", params=base_params)
    document = BeautifulSoup(response.text, "html.parser")
    candidates = document.select(
        "[data-diff-target][data-diff-id][data-diff-comment-count]"
    )
    counts_by_diff_id: dict[str, set[str]] = {}
    for candidate in candidates:
        counts_by_diff_id.setdefault(str(candidate["data-diff-id"]), set()).add(
            str(candidate["data-diff-comment-count"])
        )
    assert counts_by_diff_id[diff_ids[0]] == {"2"}
    assert counts_by_diff_id[diff_ids[1]] == {"0"}

    original_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params=base_params,
    )
    original_document = BeautifulSoup(original_response.text, "html.parser")
    assert original_document.select_one("[data-diff-navigation]") is None
    original_targets = original_document.select("[data-original-comment-template]")
    original_counts = {
        str(target["data-original-diff-id"]): str(target["data-original-comment-count"])
        for target in original_targets
    }
    assert original_counts[diff_ids[0]] == "2"
    assert original_document.select_one("h2#original-comments-heading") is not None


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_preserves_valid_navigation_fragment_after_comment(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: コメント保存後は安全な表示用fragmentだけを復元する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )
    block_id = _first_diff_block_id(detail_response.text)
    base_comment = {
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
        "page_path": "example/index.html",
        "diff_block_id": block_id,
    }

    valid_response = _asgi_request(
        app,
        "POST",
        "/comments",
        data={
            **base_comment,
            "body": "Return to selected diff.",
            "return_fragment": "diff-target-1",
        },
    )
    invalid_response = _asgi_request(
        app,
        "POST",
        "/comments",
        data={
            **base_comment,
            "body": "Ignore unsafe fragment.",
            "return_fragment": "diff-target-1<script>",
        },
    )

    assert valid_response.status_code == 303
    assert urlparse(valid_response.headers["location"]).fragment == "diff-target-1"
    assert invalid_response.status_code == 303
    assert urlparse(invalid_response.headers["location"]).fragment == ""


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_renders_heading_levels_with_safe_review_markup(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 見出しレベルを安全なレビュー画面用マークアップで表示する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    old_html = _html_with_heading_levels("Old paragraph")
    new_html = _html_with_heading_levels("New paragraph")
    (old_site / "example" / "index.html").write_text(old_html, encoding="utf-8")
    (new_site / "example" / "index.html").write_text(new_html, encoding="utf-8")

    response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    for level in range(1, 7):
        heading_contract = (
            f'class="content-heading content-kind-heading '
            f'content-heading-level-{level}"'
        )
        assert heading_contract in response.text
        assert f'aria-level="{level}"' in response.text
    assert response.text.count("content-heading-level-1") == 2
    assert '<span class="inline-diff inline-diff-deleted">Old</span>' in response.text
    assert '<span class="inline-diff inline-diff-added">New</span>' in response.text
    assert "source-heading" not in response.text
    assert 'style="font-size: 99px"' not in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "<script>alert(1)</script>" not in response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_detects_heading_level_only_change_as_modified(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 見出しレベルだけの変更を文書階層の差分として検出する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / "example" / "index.html").write_text(
        '<article class="doc"><h1>Stable heading</h1></article>',
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        '<article class="doc"><h2>Stable heading</h2></article>',
        encoding="utf-8",
    )

    summaries = server_module.build_page_summaries(
        server_module.ReviewState(
            old_site=old_site,
            new_site=new_site,
            db_path=tmp_path / "review.sqlite3",
            user="Reviewer",
        )
    )

    assert len(summaries) == 1
    assert summaries[0].status == "modified"
    assert summaries[0].diff_count == 1


@pytest.mark.scenario("ADR-SC-015")
def test_adr_sc_015_renders_safe_heading_anchor_change_without_link_duplicate(
    tmp_path: Path,
) -> None:
    """ADR-SC-015: 見出しID変更を非クリック表示し、自己リンク差分を重複表示しない。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / "example" / "index.html").write_text(
        '<article class="doc"><h2 id="old-anchor">'
        '<a class="anchor" href="#old-anchor"></a>Stable heading</h2></article>',
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        '<article class="doc"><h2 id="new&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;">'
        '<a class="anchor" '
        'href="#new&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;"></a>'
        "Stable heading</h2></article>",
        encoding="utf-8",
    )

    response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
            "heading_anchor_detection": "on",
        },
    )
    document = BeautifulSoup(response.text, "lxml")
    sections = document.select(".heading-anchor-changes")

    assert response.status_code == 200
    assert len(sections) == 1
    assert [code.get_text() for code in sections[0].select("code")] == [
        "old-anchor",
        'new"><script>alert(1)</script>',
    ]
    assert sections[0].find("a") is None
    assert sections[0].find("script") is None
    assert document.select(".reference-changes") == []
    assert "リンク属性の変更" not in sections[0].get_text()


@pytest.mark.scenario("ADR-SC-025")
def test_adr_sc_025_applies_global_and_page_diff_detection_settings(
    tmp_path: Path,
) -> None:
    """ADR-SC-025: 全体設定とページ上書きを件数・専用表示・URLへ適用する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    old_site.joinpath("index.html").write_text(
        '<article class="doc"><h2 id="_変更_2">変更</h2>'
        '<p>区切り</p><p><a href="old.html">Guide</a></p></article>',
        encoding="utf-8",
    )
    new_site.joinpath("index.html").write_text(
        '<article class="doc"><h2 id="_変更_3">変更</h2>'
        '<p>区切り</p><p><a href="new.html">Guide</a></p></article>',
        encoding="utf-8",
    )
    old_site.joinpath("table.html").write_text(
        '<article class="doc"><table><tr><td>Old text</td>'
        '<td><a href="old.html">Guide</a></td></tr></table></article>',
        encoding="utf-8",
    )
    new_site.joinpath("table.html").write_text(
        '<article class="doc"><table><tr><td>New text</td>'
        '<td><a href="new.html">Guide</a></td></tr></table></article>',
        encoding="utf-8",
    )
    db_path = tmp_path / "review.sqlite3"
    base_params = {
        "page_path": "index.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
    }

    default_response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params=base_params,
    )
    default_document = BeautifulSoup(default_response.text, "lxml")
    assert "1 diffs" in default_response.text
    assert default_document.select(".heading-anchor-changes") == []
    assert len(default_document.select(".reference-changes")) == 1

    overridden_response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            **base_params,
            "heading_anchor_detection": "on",
            "link_attribute_detection": "off",
        },
    )
    overridden_document = BeautifulSoup(overridden_response.text, "lxml")
    assert "このページのみ検出設定を変更中" in overridden_response.text
    assert len(overridden_document.select(".heading-anchor-changes")) == 1
    assert overridden_document.select(".reference-changes") == []
    assert "heading_anchor_detection=on" in overridden_response.text
    assert "link_attribute_detection=off" in overridden_response.text

    table_params = {**base_params, "page_path": "table.html"}
    table_default_response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params=table_params,
    )
    table_default_document = BeautifulSoup(table_default_response.text, "lxml")
    assert len(table_default_document.select(".content-table-cell-changed")) == 2

    table_override_response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={**table_params, "link_attribute_detection": "off"},
    )
    table_override_document = BeautifulSoup(table_override_response.text, "lxml")
    changed_cells = table_override_document.select(".content-table-cell-changed")
    assert len(changed_cells) == 1
    assert "Old text" in changed_cells[0].get_text()
    assert "New text" in changed_cells[0].get_text()
    assert table_override_document.select(".reference-changes") == []

    all_hidden_response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            **base_params,
            "heading_anchor_detection": "off",
            "link_attribute_detection": "off",
        },
    )
    assert "0 diffs" in all_hidden_response.text
    assert "現在の検出設定ではレビュー対象の差分はない。" in (all_hidden_response.text)
    assert "設定適用前: 2 diffs" in all_hidden_response.text
    assert "全体設定に戻す" in all_hidden_response.text

    save_response = _asgi_request(
        create_app(),
        "POST",
        "/review-settings",
        data={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
            "detect_heading_anchor_id_changes": "on",
        },
    )
    assert save_response.status_code == 303

    persisted_response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params=base_params,
    )
    persisted_document = BeautifulSoup(persisted_response.text, "lxml")
    assert len(persisted_document.select(".heading-anchor-changes")) == 1
    assert persisted_document.select(".reference-changes") == []


@pytest.mark.scenario("ADR-SC-050")
def test_adr_sc_050_preserves_number_settings_and_hidden_comments(
    tmp_path: Path,
) -> None:
    """ADR-SC-050: 番号検出の初期値、全体保存とページ上書きを確認する。

    Args:
        tmp_path: 比較サイトとコメントDBを作成する一時ディレクトリ。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    for name, before, after in (
        ("numbers.html", "3.2 設定方法", "4.2 設定方法"),
        ("mixed.html", "3.3 設定方法", "4.3 初期設定"),
        ("structure.html", "1. <strong>設定</strong>", "2. <em>設定</em>"),
    ):
        for root, title in ((old_site, before), (new_site, after)):
            root.joinpath(name).write_text(
                f'<article class="doc"><h2 id="guide">{title}</h2></article>',
                encoding="utf-8",
            )
    db_path = tmp_path / "review.sqlite3"
    base = {
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
    }
    params = {**base, "page_path": "numbers.html"}
    app = create_app()
    # 未保存の初期値では番号だけの変更を除外し、明示ONで再表示する。
    initial = _asgi_request(app, "GET", "/page", params=params)
    assert "0 diffs" in initial.text
    assert "番号：無視" in initial.text
    assert (
        ApplicationSettingsRepository()
        .get()
        .review_settings.detect_heading_number_changes
        is False
    )
    enabled = _asgi_request(
        app,
        "POST",
        "/review-settings",
        data={
            **base,
            "detect_heading_number_changes": "on",
            "detect_link_attribute_changes": "on",
        },
    )
    assert enabled.status_code == 303
    detected = _asgi_request(app, "GET", "/page", params=params)
    block_id = _first_diff_block_id(detected.text)
    repository = CommentRepository(db_path)
    repository.add_comment("numbers.html", block_id, "番号のコメント")
    hidden = _asgi_request(
        app, "GET", "/page", params={**params, "heading_number_detection": "off"}
    )
    assert "0 diffs" in hidden.text
    assert "番号のコメント" not in hidden.text
    assert "4.2 設定方法" in hidden.text
    assert repository.list_comments("numbers.html")[0].diff_block_id == block_id
    reset = BeautifulSoup(hidden.text, "lxml").find("a", string="全体設定に戻す")
    assert reset is not None and "heading_number_detection" not in str(
        reset.get("href")
    )

    invalid = _asgi_request(
        app, "GET", "/page", params={**params, "heading_number_detection": "invalid"}
    )
    assert "番号のコメント" in invalid.text
    assert _first_diff_block_id(invalid.text) == block_id
    assert 'option value="inherit" selected' in invalid.text
    saved = _asgi_request(
        app,
        "POST",
        "/review-settings",
        data={
            **base,
            "detect_heading_number_changes": "off",
            "detect_link_attribute_changes": "on",
        },
    )
    assert saved.status_code == 303
    assert (
        not ApplicationSettingsRepository()
        .get()
        .review_settings.detect_heading_number_changes
    )
    inherited = _asgi_request(app, "GET", "/page", params=params)
    assert "0 diffs" in inherited.text
    overridden = _asgi_request(
        app, "GET", "/page", params={**params, "heading_number_detection": "on"}
    )
    assert "このページのみ検出設定を変更中" in overridden.text
    assert "番号のコメント" in overridden.text
    assert _first_diff_block_id(overridden.text) == block_id

    mixed_params = {
        **base,
        "page_path": "mixed.html",
        "heading_number_detection": "off",
    }
    mixed = _asgi_request(app, "GET", "/page", params=mixed_params)
    mixed_doc = BeautifulSoup(mixed.text, "lxml")
    assert "1 diffs" in mixed.text
    assert "3.3" in mixed_doc.get_text() and "4.3" in mixed_doc.get_text()
    highlights = mixed_doc.select(".inline-diff-deleted, .inline-diff-added")
    assert highlights
    assert not any(
        "3.3" in node.get_text() or "4.3" in node.get_text() for node in highlights
    )
    comment = _asgi_request(
        app,
        "POST",
        "/comments",
        data={
            **mixed_params,
            "diff_block_id": _first_diff_block_id(mixed.text),
            "body": "本文のコメント",
            "display_mode": "unified",
            "return_view": "original_compare",
        },
    )
    assert "heading_number_detection=off" in comment.headers["location"]
    assert "/page/original-compare" in comment.headers["location"]
    assert "display_mode=unified" in comment.headers["location"]

    structure = server_module.build_page_detail(
        server_module.ReviewState(
            old_site=old_site, new_site=new_site, db_path=db_path, user="Reviewer"
        ),
        "structure.html",
    )
    aligned = server_module._review_aligned_blocks(
        structure.diff_blocks, structure.effective_review_settings
    )
    reasons = server_module._original_diff_reasons(
        aligned[0], structure.effective_review_settings
    )
    assert reasons and not any(reason.label == "見出しの本文" for reason in reasons)
    assert any("strong" in reason.label or "em" in reason.label for reason in reasons)
    exported = _asgi_request(app, "POST", "/review-package", data=base)
    assert exported.status_code == 200
    with zipfile.ZipFile(io.BytesIO(exported.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert (
        manifest["comparison"]["review_settings"]["detect_heading_number_changes"]
        is False
    )


@pytest.mark.scenario("ADR-SC-025")
def test_adr_sc_025_preserves_hidden_comments_and_normalizes_page_settings(
    tmp_path: Path,
) -> None:
    """ADR-SC-025: 非表示コメントを保持し、不正設定を全体設定へ正規化する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    old_site.joinpath("duplicate.html").write_text(
        '<article class="doc"><p><a href="old.html">Guide</a></p>'
        "<p>Guide</p></article>",
        encoding="utf-8",
    )
    new_site.joinpath("duplicate.html").write_text(
        '<article class="doc"><p>Guide</p><p>Guide</p></article>',
        encoding="utf-8",
    )
    db_path = tmp_path / "review.sqlite3"
    base_params = {
        "page_path": "duplicate.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
    }
    app = create_app()

    detected_response = _asgi_request(app, "GET", "/page", params=base_params)
    diff_block_id = _first_diff_block_id(detected_response.text)
    comment_response = _asgi_request(
        app,
        "POST",
        "/comments",
        data={
            **base_params,
            "diff_block_id": diff_block_id,
            "body": "リンク差分を確認する。",
        },
    )

    hidden_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={**base_params, "link_attribute_detection": "off"},
    )
    inherited_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            **base_params,
            "heading_anchor_detection": "invalid",
            "link_attribute_detection": "javascript:invalid",
        },
    )
    inherited_document = BeautifulSoup(inherited_response.text, "lxml")

    assert detected_response.status_code == 200
    assert "1 diffs" in detected_response.text
    assert comment_response.status_code == 303
    assert "0 diffs" in hidden_response.text
    assert "設定適用前: 1 diffs" in hidden_response.text
    assert "リンク差分を確認する。" not in hidden_response.text
    assert "1 diffs" in inherited_response.text
    assert "リンク差分を確認する。" in inherited_response.text
    assert (
        inherited_document.select_one(
            'select[name="heading_anchor_detection"] option[value="inherit"][selected]'
        )
        is not None
    )
    assert (
        inherited_document.select_one(
            'select[name="link_attribute_detection"] option[value="inherit"][selected]'
        )
        is not None
    )
    assert diff_block_id in inherited_response.text

    save_response = _asgi_request(
        app,
        "POST",
        "/review-settings",
        data={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )
    global_hidden_response = _asgi_request(app, "GET", "/page", params=base_params)

    assert save_response.status_code == 303
    assert "0 diffs" in global_hidden_response.text
    assert "設定適用前: 1 diffs" in global_hidden_response.text
    assert "全体設定に戻す" not in global_hidden_response.text


@pytest.mark.scenario("ADR-SC-040")
def test_adr_sc_040_counts_only_comments_for_current_canonical_diffs(
    tmp_path: Path,
) -> None:
    """ADR-SC-040: 現在の正規差分IDに紐づくコメントだけを件数表示する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    old_site.joinpath("guide.html").write_text(
        '<article class="doc"><p><a href="old.html">Guide</a></p></article>',
        encoding="utf-8",
    )
    new_site.joinpath("guide.html").write_text(
        '<article class="doc"><p><a href="new.html">Guide</a></p></article>',
        encoding="utf-8",
    )
    unchanged_html = '<article class="doc"><p>Same</p></article>'
    old_site.joinpath("unchanged.html").write_text(unchanged_html, encoding="utf-8")
    new_site.joinpath("unchanged.html").write_text(unchanged_html, encoding="utf-8")
    db_path = tmp_path / "review.sqlite3"
    state = server_module.ReviewState(
        old_site=old_site,
        new_site=new_site,
        db_path=db_path,
        user="Reviewer",
    )
    canonical_detail = server_module.build_page_detail(state, "guide.html")
    canonical_diff_id = next(
        block.block_id
        for block in canonical_detail.diff_blocks
        if block.status != "unchanged"
    )
    repository = CommentRepository(db_path)
    repository.add_comment(
        "guide.html",
        canonical_diff_id,
        "現在の正規差分コメント",
    )
    repository.add_comment("guide.html", "orphan-diff-id", "孤立コメント")
    repository.add_comment("unchanged.html", "past-diff-id", "過去のコメント")
    ApplicationSettingsRepository().save(
        ApplicationSettings(
            review_settings=ReviewSettings(
                detect_heading_anchor_id_changes=False,
                detect_link_attribute_changes=False,
            )
        )
    )

    summaries = {
        summary.relative_path: summary
        for summary in server_module.build_page_summaries(state)
    }
    app = create_app()
    index_response = _asgi_request(
        app,
        "GET",
        "/",
        query_string=urlencode(
            [
                ("old_site", str(old_site)),
                ("new_site", str(new_site)),
                ("db_path", str(db_path)),
                ("user", "Reviewer"),
                ("status_filter_applied", "1"),
                ("status", "unchanged"),
            ]
        ),
    )
    index_document = BeautifulSoup(index_response.text, "lxml")
    page_rows = {}
    for row in index_document.select("tbody tr"):
        page_link = row.select_one("a")
        if page_link is not None:
            page_rows[page_link.get_text(strip=True)] = row
    hidden_detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "guide.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )
    visible_params = {
        "page_path": "guide.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
        "link_attribute_detection": "on",
    }
    visible_detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params=visible_params,
    )
    original_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params=visible_params,
    )

    assert summaries["guide.html"].status == "unchanged"
    assert summaries["guide.html"].diff_count == 0
    assert summaries["guide.html"].comment_count == 1
    assert summaries["unchanged.html"].comment_count == 0
    assert index_response.status_code == 200
    assert page_rows["guide.html"].select("td")[-1].get_text(strip=True) == "1"
    assert page_rows["unchanged.html"].select("td")[-1].get_text(strip=True) == "0"
    assert "1 comments" in hidden_detail_response.text
    assert "現在の正規差分コメント" not in hidden_detail_response.text
    assert "1 comments" in visible_detail_response.text
    assert "現在の正規差分コメント" in visible_detail_response.text
    assert "孤立コメント" not in visible_detail_response.text
    assert "1 comments" in original_response.text
    assert "現在の正規差分コメント" in original_response.text
    assert "孤立コメント" not in original_response.text
    assert len(repository.list_comments("guide.html")) == 2
    assert len(repository.list_comments("unchanged.html")) == 1


@pytest.mark.scenario("ADR-SC-016")
def test_adr_sc_016_escapes_custom_visible_text_and_excludes_hidden_content(
    tmp_path: Path,
) -> None:
    """ADR-SC-016: 独自HTML可視本文をエスケープし、実行用・非表示内容を除外する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / "example" / "index.html").write_text(
        '<article class="doc"><section>'
        "<div>Old custom &lt;img src=x onerror=alert(1)&gt;</div>"
        '<button onclick="alert(2)">Old button</button>'
        "<script>oldScript()</script><div hidden>Old hidden</div>"
        "</section></article>",
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        '<article class="doc"><section>'
        "<div>New custom &lt;img src=y onerror=alert(3)&gt;</div>"
        '<button onclick="alert(4)">New button</button>'
        '<script>newScript()</script><div aria-hidden="true">New hidden</div>'
        "</section></article>",
        encoding="utf-8",
    )

    response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    document = BeautifulSoup(response.text, "lxml")
    changed_block = document.select_one(".change-block-changed")

    assert response.status_code == 200
    assert changed_block is not None
    assert "Old custom <img src=x onerror=alert(1)>" in changed_block.get_text()
    assert "New custom <img src=y onerror=alert(3)>" in changed_block.get_text()
    assert changed_block.select("img") == []
    assert changed_block.select("[onclick], [onerror]") == []
    assert "oldScript" not in response.text
    assert "newScript" not in response.text
    assert "Old hidden" not in response.text
    assert "New hidden" not in response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_shows_application_version_in_common_header(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 全Web UI画面の共通ヘッダーへバージョンを表示する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app()
    base_params = {
        "page_path": "example/index.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(tmp_path / "review.sqlite3"),
        "user": "Reviewer",
    }

    responses = (
        _asgi_request(app, "GET", "/"),
        _asgi_request(app, "GET", "/page", params=base_params),
        _asgi_request(
            app,
            "GET",
            "/page/original-compare",
            params=base_params,
        ),
    )

    version_html = f'<span class="app-version">v{__version__}</span>'
    for response in responses:
        assert response.status_code == 200
        assert version_html in response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_logs_page_summary_timings(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADR-SC-007: ページ一覧作成のフェーズ別処理時間をログへ出力できることを検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    state = server_module.ReviewState(
        old_site=old_site,
        new_site=new_site,
        db_path=tmp_path / "review.sqlite3",
        user="Reviewer",
    )

    with caplog.at_level(logging.INFO, logger="markup_diff_review"):
        summaries = server_module.build_page_summaries(state)

    messages = [record.getMessage() for record in caplog.records]
    assert len(summaries) == 4
    assert any(
        "Page summary build started" in message
        and f"old_site={old_site}" in message
        and f"new_site={new_site}" in message
        for message in messages
    )
    assert sum("HTML file scan completed" in message for message in messages) == 2
    assert any(
        (
            "HTML site scan completed pages=4 old_html=3 new_html=3 "
            "common=2 added=1 deleted=1"
        )
        in message
        for message in messages
    )
    assert any(
        (
            "Page summaries completed pages=4 added=1 deleted=1 "
            "modified=1 unchanged=1 diff_blocks=3 comments=0"
        )
        in message
        and "old_blocks_ms=" in message
        and "new_blocks_ms=" in message
        and "diff_ms=" in message
        and "comments_ms=" in message
        for message in messages
    )
    assert any(
        "Slowest page summary calculations" in message
        and "total_ms=" in message
        and "old_blocks_ms=" in message
        and "new_blocks_ms=" in message
        for message in messages
    )


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_can_include_unchanged_pages_with_status_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-007: 状態別件数と保持済み結果を利用するフィルター操作を検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app(initial_settings_path=tmp_path / "settings.sqlite3")

    initial = _asgi_request(
        app,
        "GET",
        "/",
        params={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
            "display_mode": "unified",
            "review_info": "visible",
            "japanese_inline": "beta",
        },
    )
    assert initial.status_code == 200
    document = BeautifulSoup(initial.text, "html.parser")
    form = document.select_one(".status-filter")
    assert form is not None
    hidden = {
        str(field["name"]): str(field["value"])
        for field in form.select("input[type=hidden]")
    }
    assert hidden["comparison_job"]
    assert hidden["display_mode"] == "unified"
    assert hidden["review_info"] == "visible"
    assert hidden["japanese_inline"] == "beta"
    assert "old_site" not in hidden
    assert [
        field["value"] for field in form.select("input[type=checkbox][checked]")
    ] == [
        "added",
        "deleted",
        "modified",
    ]

    def disallow_rebuild(*args: Any, **kwargs: Any) -> None:
        """保存済みの比較結果に対する全ページ再計算を拒否する。"""
        pytest.fail("Filtering must reuse the completed page summaries")

    monkeypatch.setattr(server_module, "build_page_summaries", disallow_rebuild)
    statuses = ["added", "deleted", "modified", "unchanged"]
    for selected in [[], *[[status] for status in statuses], statuses]:
        response = _asgi_request(
            app,
            "GET",
            "/",
            query_string=urlencode({**hidden, "status": selected}, doseq=True),
        )
        assert response.status_code == 200
        document = BeautifulSoup(response.text, "html.parser")
        assert (
            document.select(".status-filter input[name=comparison_job]")[0]["value"]
            == hidden["comparison_job"]
        )
        assert [
            field["value"]
            for field in document.select(".status-filter input[type=checkbox][checked]")
        ] == selected
        assert {
            row.select("td")[0].get_text(strip=True)
            for row in document.select(".page-table tbody tr")
        } == set(selected)
        assert f"{len(selected)} pages" in response.text
        for status in statuses:
            assert (
                document.select(f"#status-count-{status}")[0].get_text(strip=True)
                == "(1)"
            )

    expired = _asgi_request(
        app, "GET", "/", params={**hidden, "comparison_job": "expired-result"}
    )
    assert expired.status_code == 200
    assert "期限切れ" in expired.text
    assert (
        BeautifulSoup(expired.text, "html.parser").select_one(".status-filter") is None
    )


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_preserves_status_filter_through_detail_page(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 詳細画面とコメント保存後に状態フィルターを維持できることを検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        query_string=urlencode(
            [
                ("page_path", "example/index.html"),
                ("old_site", str(old_site)),
                ("new_site", str(new_site)),
                ("db_path", str(db_path)),
                ("user", "Reviewer"),
                ("status_filter_applied", "1"),
                ("status", "added"),
                ("status", "deleted"),
                ("status", "modified"),
                ("status", "unchanged"),
            ]
        ),
    )
    block_id = _first_diff_block_id(detail_response.text)

    assert detail_response.status_code == 200
    assert "status_filter_applied=1" in detail_response.text
    assert "status=unchanged" in detail_response.text
    assert (
        'name="selected_statuses" value="added,deleted,modified,unchanged"'
        in detail_response.text
    )

    comment_response = _asgi_request(
        app,
        "POST",
        "/comments",
        data={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
            "status_filter_applied": "1",
            "selected_statuses": "added,deleted,modified,unchanged",
            "page_path": "example/index.html",
            "diff_block_id": block_id,
            "body": "Needs review.",
        },
    )
    redirect_url = urlparse(comment_response.headers["location"])

    assert comment_response.status_code == 303
    assert "status_filter_applied=1" in redirect_url.query
    assert "status=unchanged" in redirect_url.query


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_switches_diff_display_mode_and_preserves_it(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: changed表示モードの切替、正規化、画面遷移後の維持を検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    base_params = {
        "page_path": "example/index.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
    }

    default_response = _asgi_request(app, "GET", "/page", params=base_params)
    invalid_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={**base_params, "display_mode": "unknown"},
    )
    unified_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={**base_params, "display_mode": "unified"},
    )
    block_id = _first_diff_block_id(unified_response.text)

    assert default_response.status_code == 200
    assert 'data-diff-display-mode="side-by-side"' in default_response.text
    assert 'aria-current="page">左右比較</a>' in default_response.text
    assert "display_mode=unified" in default_response.text
    assert invalid_response.status_code == 200
    assert 'data-diff-display-mode="side-by-side"' in invalid_response.text
    assert 'aria-current="page">左右比較</a>' in invalid_response.text
    assert unified_response.status_code == 200
    assert 'data-diff-display-mode="unified"' in unified_response.text
    assert 'aria-current="page">統合表示</a>' in unified_response.text
    assert "更新前（削除）" in unified_response.text
    assert "更新後（追加）" in unified_response.text
    assert 'name="display_mode" value="unified"' in unified_response.text
    assert "/page/original-compare?" in unified_response.text
    assert "display_mode=unified" in unified_response.text

    comment_response = _asgi_request(
        app,
        "POST",
        "/comments",
        data={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
            "display_mode": "unified",
            "page_path": "example/index.html",
            "diff_block_id": block_id,
            "body": "Unified review.",
        },
    )
    comment_redirect = urlparse(comment_response.headers["location"])

    assert comment_response.status_code == 303
    assert "display_mode=unified" in comment_redirect.query

    original_compare_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={**base_params, "display_mode": "unified"},
    )

    assert original_compare_response.status_code == 200
    assert "/page?page_path=example%2Findex.html" in original_compare_response.text
    assert "display_mode=unified" in original_compare_response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_serves_original_pages_from_detail_links(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 差分詳細から変更前後のオリジナルHTMLを表示できることを検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    (old_site / "example" / "_" / "css").mkdir(parents=True)
    (old_site / "example" / "_" / "css" / "site.css").write_text(
        "body { color: #24292f; }",
        encoding="utf-8",
    )
    app = create_app()
    old_token = server_module._original_site_token(old_site)
    new_token = server_module._original_site_token(new_site)

    old_response = _asgi_request(
        app,
        "GET",
        f"/original/old/{old_token}/example/index.html",
    )
    new_response = _asgi_request(
        app,
        "GET",
        f"/original/new/{new_token}/example/index.html",
    )
    asset_response = _asgi_request(
        app,
        "GET",
        f"/original/old/{old_token}/example/_/css/site.css",
    )

    assert old_response.status_code == 200
    assert old_response.headers["content-type"].startswith("text/html")
    assert "Old paragraph" in old_response.text
    assert new_response.status_code == 200
    assert new_response.headers["content-type"].startswith("text/html")
    assert "New paragraph" in new_response.text
    assert asset_response.status_code == 200
    assert asset_response.headers["content-type"].startswith("text/css")
    assert "#24292f" in asset_response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_shows_original_compare_with_iframes_and_preserves_filter(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 元画面比較で変更前後iframeと状態フィルターを表示できることを検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        query_string=urlencode(
            [
                ("page_path", "example/index.html"),
                ("old_site", str(old_site)),
                ("new_site", str(new_site)),
                ("db_path", str(tmp_path / "review.sqlite3")),
                ("user", "Reviewer"),
                ("status_filter_applied", "1"),
                ("status", "added"),
                ("status", "deleted"),
                ("status", "modified"),
                ("status", "unchanged"),
            ]
        ),
    )

    assert response.status_code == 200
    assert '<body class="original-compare-page">' in response.text
    assert "元画面比較" in response.text
    assert "変更前" in response.text
    assert "変更後" in response.text
    assert 'title="変更前の元画面"' in response.text
    assert 'title="変更後の元画面"' in response.text
    assert 'sandbox="allow-same-origin"' in response.text
    assert "/original/old/" in response.text
    assert "/original/new/" in response.text
    assert "example/index.html" in response.text
    assert "差分詳細" in response.text
    assert "/page?page_path=example%2Findex.html" in response.text
    assert "status_filter_applied=1" in response.text
    assert "status=unchanged" in response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_shows_missing_side_in_original_compare(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 追加・削除ページの元画面比較で存在しない側を表示できることを検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app()

    added_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "example/added.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    deleted_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "example/deleted.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert added_response.status_code == 200
    assert "変更前のページは存在しない。" in added_response.text
    assert "/original/new/" in added_response.text
    assert "/original/old/" not in added_response.text
    assert deleted_response.status_code == 200
    assert "変更後のページは存在しない。" in deleted_response.text
    assert "/original/old/" in deleted_response.text
    assert "/original/new/" not in deleted_response.text


@pytest.mark.scenario("ADR-SC-027")
def test_adr_sc_027_renders_filtered_original_block_annotations(
    tmp_path: Path,
) -> None:
    """ADR-SC-027: 元画面へ側別状態を付け、設定対象外の差分を除外する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    base_params = {
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
    }

    compare_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={"page_path": "example/index.html", **base_params},
    )
    compare_document = BeautifulSoup(compare_response.text, "lxml")
    old_frame = compare_document.select_one('iframe[title="変更前の元画面"]')
    new_frame = compare_document.select_one('iframe[title="変更後の元画面"]')
    assert old_frame is not None
    assert new_frame is not None
    old_overlay_url = urlparse(str(old_frame["src"]))
    new_overlay_url = urlparse(str(new_frame["src"]))
    old_overlay = _asgi_request(
        app,
        "GET",
        old_overlay_url.path,
        query_string=old_overlay_url.query,
    )
    new_overlay = _asgi_request(
        app,
        "GET",
        new_overlay_url.path,
        query_string=new_overlay_url.query,
    )
    old_document = BeautifulSoup(old_overlay.text, "lxml")
    new_document = BeautifulSoup(new_overlay.text, "lxml")
    old_change = next(
        (
            paragraph
            for paragraph in old_document.find_all("p")
            if paragraph.get_text() == "Old paragraph"
        ),
        None,
    )
    new_change = next(
        (
            paragraph
            for paragraph in new_document.find_all("p")
            if paragraph.get_text() == "New paragraph"
        ),
        None,
    )

    assert compare_response.status_code == 200
    # アクセシブル名を追加しても、HTML属性の並び順へ依存しない。
    assert compare_document.select_one(
        '[data-original-highlight-toggle][aria-pressed="true"]'
    )
    assert "差分状態の凡例" in compare_response.text
    assert old_overlay.status_code == 200
    assert new_overlay.status_code == 200
    assert old_change is not None
    assert new_change is not None
    assert old_change.get("data-adr-diff-status") == "changed"
    assert new_change.get("data-adr-diff-status") == "changed"
    assert old_change.get("data-adr-diff-id") == new_change.get("data-adr-diff-id")
    assert old_change.get("data-adr-diff-target") == "1"
    assert new_change.get("data-adr-diff-target") == "1"
    old_heading = old_document.find("h1", string="Example")
    new_heading = new_document.find("h1", string="Example")
    assert old_heading is not None
    assert new_heading is not None
    assert old_heading.get("data-adr-diff-status") is None
    assert new_heading.get("data-adr-diff-status") is None

    for page_path, frame_title, expected_status in (
        ("example/added.html", "変更後の元画面", "added"),
        ("example/deleted.html", "変更前の元画面", "deleted"),
    ):
        response = _asgi_request(
            app,
            "GET",
            "/page/original-compare",
            params={"page_path": page_path, **base_params},
        )
        document = BeautifulSoup(response.text, "lxml")
        frame = document.select_one(f'iframe[title="{frame_title}"]')
        assert frame is not None
        overlay_url = urlparse(str(frame["src"]))
        overlay = _asgi_request(
            app,
            "GET",
            overlay_url.path,
            query_string=overlay_url.query,
        )
        statuses: set[str] = set()
        for element in BeautifulSoup(overlay.text, "lxml").select(
            "[data-adr-diff-status]"
        ):
            status = element.get("data-adr-diff-status")
            assert isinstance(status, str)
            statuses.add(status)
        assert statuses == {expected_status}

    old_site.joinpath("example/link-only.html").write_text(
        '<article class="doc"><p><a href="old.html">Same link</a></p></article>',
        encoding="utf-8",
    )
    new_site.joinpath("example/link-only.html").write_text(
        '<article class="doc"><p><a href="new.html">Same link</a></p></article>',
        encoding="utf-8",
    )
    filtered_compare = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "example/link-only.html",
            "link_attribute_detection": "off",
            **base_params,
        },
    )
    filtered_document = BeautifulSoup(filtered_compare.text, "lxml")
    filtered_frame = filtered_document.select_one('iframe[title="変更前の元画面"]')
    assert filtered_frame is not None
    filtered_url = urlparse(str(filtered_frame["src"]))
    filtered_overlay = _asgi_request(
        app,
        "GET",
        filtered_url.path,
        query_string=filtered_url.query,
    )
    assert (
        BeautifulSoup(filtered_overlay.text, "lxml").select("[data-adr-diff-status]")
        == []
    )


@pytest.mark.scenario("ADR-SC-027")
def test_adr_sc_027_preserves_original_file_and_security_contract(
    tmp_path: Path,
) -> None:
    """ADR-SC-027: 元ファイル、sandbox、CSP、サイトルート検証を維持する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    original_path = old_site / "example/index.html"
    original_html = original_path.read_text(encoding="utf-8")
    original_path.write_text(
        original_html.replace(
            "Old paragraph",
            'Old paragraph<script>dangerous()</script><span onclick="dangerous()">event</span>',
        ),
        encoding="utf-8",
    )
    original_bytes = original_path.read_bytes()
    app = create_app()
    compare_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    compare_document = BeautifulSoup(compare_response.text, "lxml")
    frame = compare_document.select_one('iframe[title="変更前の元画面"]')
    assert frame is not None
    assert frame.get("sandbox") == ["allow-same-origin"]
    overlay_url = urlparse(str(frame["src"]))
    overlay_response = _asgi_request(
        app,
        "GET",
        overlay_url.path,
        query_string=overlay_url.query,
    )
    raw_url = overlay_url._replace(query="")
    raw_response = _asgi_request(app, "GET", raw_url.path)

    assert overlay_response.status_code == 200
    assert "script-src 'none'" in overlay_response.headers["content-security-policy"]
    assert "connect-src 'none'" in overlay_response.headers["content-security-policy"]
    assert 'data-adr-diff-status="changed"' in overlay_response.text
    assert raw_response.status_code == 200
    assert "data-adr-diff-status" not in raw_response.text
    assert original_path.read_bytes() == original_bytes

    other_old_site = tmp_path / "other-old-site"
    other_old_site.mkdir()
    mismatch_query = parse_qs(overlay_url.query)
    mismatch_query["old_site"] = [str(other_old_site)]
    mismatch_response = _asgi_request(
        app,
        "GET",
        overlay_url.path,
        query_string=urlencode(
            [(key, value) for key, values in mismatch_query.items() for value in values]
        ),
    )
    assert mismatch_response.status_code == 404
    assert "does not match comparison state" in mismatch_response.text


@pytest.mark.scenario("ADR-SC-028")
def test_adr_sc_028_builds_original_inline_text_annotations(tmp_path: Path) -> None:
    """ADR-SC-028: 通常文章だけへ既存規則の細粒度差分を付与する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    old_site.joinpath("example/index.html").write_text(
        """
        <html><body><article class="doc">
          <h1>元画面差分</h1>
          <p>設定値を<strong>手動</strong>保存する。<br>
            <em>Use legacy mode.</em>
            <span>https://old.example/docs</span>
            <a href="guide.html">ガイド旧版</a>
            <a class="attachment" href="old.pdf" download>資料A</a>
          </p>
          <p><a href="old-target.html">同じリンク</a></p>
          <pre><code>print("old")</code></pre>
          <table><tr><td>旧セル</td></tr></table>
        </article></body></html>
        """,
        encoding="utf-8",
    )
    new_site.joinpath("example/index.html").write_text(
        """
        <html><body><article class="doc">
          <h1>元画面差分</h1>
          <p>設定値を<strong>自動</strong>保存する。<br>
            <em>Use modern mode.</em>
            <span>https://new.example/docs</span>
            <a href="guide.html">ガイド新版</a>
            <a class="attachment" href="new.pdf" download>資料B</a>
          </p>
          <p><a href="new-target.html">同じリンク</a></p>
          <pre><code>print("new")</code></pre>
          <table><tr><td>新セル</td></tr></table>
        </article></body></html>
        """,
        encoding="utf-8",
    )
    app = create_app()
    compare_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    compare_document = BeautifulSoup(compare_response.text, "lxml")

    def overlay_document(title: str) -> BeautifulSoup:
        """指定側iframeの注釈付きHTMLを取得する。"""
        frame = compare_document.select_one(f'iframe[title="{title}"]')
        assert frame is not None
        overlay_url = urlparse(str(frame["src"]))
        response = _asgi_request(
            app,
            "GET",
            overlay_url.path,
            query_string=overlay_url.query,
        )
        assert response.status_code == 200
        return BeautifulSoup(response.text, "lxml")

    old_document = overlay_document("変更前の元画面")
    new_document = overlay_document("変更後の元画面")
    old_inline = old_document.select('[data-adr-inline-diff-status="deleted"]')
    new_inline = new_document.select('[data-adr-inline-diff-status="added"]')

    assert [element.get_text() for element in old_inline] == [
        "手",
        "legacy",
        "https://old.example/docs",
        "旧",
        "A",
    ]
    assert [element.get_text() for element in new_inline] == [
        "自",
        "modern",
        "https://new.example/docs",
        "新",
        "B",
    ]
    assert old_document.select_one("p > strong > .adr-original-inline-diff-deleted")
    assert new_document.select_one("p > em > .adr-original-inline-diff-added")
    assert old_document.select_one('a[href="guide.html"]') is not None
    assert new_document.select_one('a.attachment[href="new.pdf"][download]') is not None
    assert old_document.select_one("p > br") is not None
    assert new_document.select_one("p > br") is not None
    assert old_document.select("pre [data-adr-inline-diff-status]") == []
    assert new_document.select("table [data-adr-inline-diff-status]") == []
    old_same_link = old_document.find("a", string="同じリンク")
    new_same_link = new_document.find("a", string="同じリンク")
    assert old_same_link is not None
    assert new_same_link is not None
    assert old_same_link.select("[data-adr-inline-diff-status]") == []
    assert new_same_link.select("[data-adr-inline-diff-status]") == []


@pytest.mark.scenario("ADR-SC-029")
def test_adr_sc_029_builds_original_code_line_annotations(tmp_path: Path) -> None:
    """ADR-SC-029: 元画面へ実在コード行の側別状態と元行番号を付ける。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    old_site.joinpath("example/code.html").write_text(
        """<html><body><article class="doc"><h1>Code</h1><pre><code>start()
deleted()

same()
danger(&quot;&lt;script&gt;&quot;)
end()
</code></pre></article></body></html>""",
        encoding="utf-8",
    )
    new_site.joinpath("example/code.html").write_text(
        """<html><body><article class="doc"><h1>Code</h1><pre><code>start()

same()
added()
danger(&quot;&lt;safe&gt;&quot;)
end()
</code></pre></article></body></html>""",
        encoding="utf-8",
    )
    app = create_app()
    compare_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "example/code.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    compare_document = BeautifulSoup(compare_response.text, "lxml")

    def overlay_document(title: str) -> BeautifulSoup:
        """指定側iframeからコード行注釈付きHTMLを取得する。

        Args:
            title: 取得するiframeのアクセシブル名。

        Returns:
            注釈付きHTMLを解析した文書。
        """
        frame = compare_document.select_one(f'iframe[title="{title}"]')
        assert frame is not None
        overlay_url = urlparse(str(frame["src"]))
        response = _asgi_request(
            app,
            "GET",
            overlay_url.path,
            query_string=overlay_url.query,
        )
        assert response.status_code == 200
        return BeautifulSoup(response.text, "lxml")

    old_document = overlay_document("変更前の元画面")
    new_document = overlay_document("変更後の元画面")
    old_lines = old_document.select(".adr-original-code-line")
    new_lines = new_document.select(".adr-original-code-line")

    assert [line.get_text() for line in old_lines] == [
        "start()",
        "deleted()",
        "",
        "same()",
        'danger("<script>")',
        "end()",
    ]
    assert [line.get("data-adr-code-line-status") for line in old_lines] == [
        "unchanged",
        "deleted",
        "unchanged",
        "unchanged",
        "changed",
        "unchanged",
    ]
    assert [line.get_text() for line in new_lines] == [
        "start()",
        "",
        "same()",
        "added()",
        'danger("<safe>")',
        "end()",
    ]
    assert [line.get("data-adr-code-line-status") for line in new_lines] == [
        "unchanged",
        "unchanged",
        "unchanged",
        "added",
        "changed",
        "unchanged",
    ]
    assert [line.get("data-adr-code-line-number") for line in old_lines] == [
        str(index) for index in range(1, 7)
    ]
    assert [line.get("data-adr-code-line-number") for line in new_lines] == [
        str(index) for index in range(1, 7)
    ]
    assert old_document.select('[data-adr-code-line-status="added"]') == []
    assert new_document.select('[data-adr-code-line-status="deleted"]') == []
    assert old_document.select('[data-adr-code-line-status="placeholder"]') == []
    assert new_document.select('[data-adr-code-line-status="placeholder"]') == []
    assert old_document.select("script") == []
    old_code = old_document.select_one("pre > code")
    assert old_code is not None
    assert old_code.get_text() == (
        'start()\ndeleted()\n\nsame()\ndanger("<script>")\nend()\n'
    )


@pytest.mark.scenario("ADR-SC-029")
def test_adr_sc_029_reuses_large_code_alignment_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-029: 元画面用行列も既存の大規模コード回避結果を再利用する。"""
    old_lines = ("same",) * 2_000 + ("old",)
    new_lines = ("same",) * 2_000 + ("new",)
    aligned = server_module._AlignedBlock(
        status="changed",
        block_id="large-code-diff",
        old_block=ContentBlock(kind="code", text="\n".join(old_lines)),
        new_block=ContentBlock(kind="code", text="\n".join(new_lines)),
    )

    with monkeypatch.context() as performance_guard:
        performance_guard.setattr(
            server_module,
            "SequenceMatcher",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("2,000行超でSequenceMatcherを使ってはならない")
            ),
        )
        old_result = server_module._code_line_diff(aligned, "old")
        new_result = server_module._code_line_diff(aligned, "new")

    assert len(old_result) == 2_001
    assert len(new_result) == 2_001
    assert (old_result[-1].line_number, old_result[-1].status, old_result[-1].text) == (
        2_001,
        "changed",
        "old",
    )
    assert (new_result[-1].line_number, new_result[-1].status, new_result[-1].text) == (
        2_001,
        "changed",
        "new",
    )


@pytest.mark.scenario("ADR-SC-030")
def test_adr_sc_030_builds_original_table_row_cell_and_caption_annotations(
    tmp_path: Path,
) -> None:
    """ADR-SC-030: 連続表の境界と複合セルを維持して側別注釈を生成する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    old_site.joinpath("example/tables.html").write_text(
        """
        <html><body><article class="doc"><h1>Tables</h1>
          <table><caption class="title">Table 1. Old title</caption>
            <tr><th>Name</th><th>Detail</th></tr>
            <tr><td rowspan="2">Alpha</td><td><p>Old <a href="guide.html">guide</a><br>line</p>
              <ul><li>Item</li></ul><img src="diagram.svg" alt="Diagram"></td></tr>
            <tr><td colspan="1">Same</td></tr>
          </table>
          <table><caption class="title">Table 2. References</caption>
            <tr><th>Kind</th><th>Link</th></tr>
            <tr><td>Spec</td><td><a href="old.html">Target</a></td></tr>
          </table>
        </article></body></html>
        """,
        encoding="utf-8",
    )
    new_site.joinpath("example/tables.html").write_text(
        """
        <html><body><article class="doc"><h1>Tables</h1>
          <table><caption class="title">Table 1. New title</caption>
            <tr><th>Name</th><th>Detail</th></tr>
            <tr><td rowspan="1">Alpha</td><td><p>New <a href="guide.html">guide</a><br>line</p>
              <ul><li>Item</li></ul><img src="diagram.svg" alt="Diagram"></td></tr>
            <tr><td colspan="1">Same</td></tr>
          </table>
          <table><caption class="title">Table 2. References</caption>
            <tr><th>Kind</th><th>Link</th></tr>
            <tr><td>Spec</td><td><a href="new.html">Target</a></td></tr>
          </table>
        </article></body></html>
        """,
        encoding="utf-8",
    )
    app = create_app()
    compare_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "example/tables.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    compare_document = BeautifulSoup(compare_response.text, "lxml")

    def overlay_document(title: str) -> BeautifulSoup:
        """指定側iframeから表注釈付きHTMLを取得する。

        Args:
            title: 取得するiframeのアクセシブル名。

        Returns:
            注釈付きHTMLを解析した文書。
        """
        frame = compare_document.select_one(f'iframe[title="{title}"]')
        assert frame is not None
        overlay_url = urlparse(str(frame["src"]))
        response = _asgi_request(
            app,
            "GET",
            overlay_url.path,
            query_string=overlay_url.query,
        )
        assert response.status_code == 200
        return BeautifulSoup(response.text, "lxml")

    for document in (
        overlay_document("変更前の元画面"),
        overlay_document("変更後の元画面"),
    ):
        tables = document.select("table")
        assert len(tables) == 2
        first_rows = tables[0].select("tr")
        second_rows = tables[1].select("tr")
        assert len(first_rows) == 3
        assert len(second_rows) == 2
        assert first_rows[0].get("data-adr-diff-status") is None
        assert first_rows[1].get("data-adr-diff-status") == "changed"
        assert first_rows[2].get("data-adr-diff-status") is None
        assert [
            cell.get("data-adr-table-cell-status")
            for cell in first_rows[1].select("td")
        ] == ["changed", "changed"]
        assert first_rows[1].select_one("td[rowspan]") is not None
        assert first_rows[1].select_one('a[href="guide.html"]') is not None
        assert first_rows[1].select_one("br") is not None
        assert first_rows[1].select_one("ul > li") is not None
        assert first_rows[1].select_one('img[src="diagram.svg"]') is not None
        assert first_rows[2].select_one('td[colspan="1"]') is not None
        first_caption = tables[0].select_one("caption")
        second_caption = tables[1].select_one("caption")
        assert first_caption is not None
        assert second_caption is not None
        assert first_caption.get("data-adr-diff-status") == "changed"
        assert second_caption.get("data-adr-diff-status") is None
        assert second_rows[0].get("data-adr-diff-status") is None
        assert second_rows[1].get("data-adr-diff-status") == "changed"
        assert second_rows[1].select("[data-adr-table-cell-status]") == [
            second_rows[1].select("td")[1]
        ]
        assert second_rows[1].select("td")[0].get("data-adr-table-cell-status") is None


@pytest.mark.scenario("ADR-SC-031")
def test_adr_sc_031_builds_original_attribute_structure_and_asset_reasons(
    tmp_path: Path,
) -> None:
    """ADR-SC-031: 属性、構造、画像内容の理由を設定適用後の注釈へ安全に載せる。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    old_site.joinpath("diagram.svg").write_text("<svg>old</svg>", encoding="utf-8")
    new_site.joinpath("diagram.svg").write_text("<svg>new</svg>", encoding="utf-8")
    old_site.joinpath("reasons.html").write_text(
        """
        <html><body><article class="doc">
          <h2 id="old-anchor">設定</h2>
          <p><a href="javascript:dangerous()" title="旧" target="_blank">ガイド</a></p>
          <div class="listingblock"><div class="title">旧コード</div>
            <div class="content"><pre><code class="language-python">run()</code></pre></div>
          </div>
          <figure><img src="diagram.svg" alt="旧図" title="旧題"><figcaption>旧説明</figcaption></figure>
          <table><caption class="title">Table 1. 設定</caption><tr><td rowspan="1">値</td></tr></table>
          <div class="admonitionblock note"><table><tr><td class="icon"><div class="title">Note</div></td>
            <td class="content">注意内容</td></tr></table></div>
        </article></body></html>
        """,
        encoding="utf-8",
    )
    new_site.joinpath("reasons.html").write_text(
        """
        <html><body><article class="doc">
          <h3 id="new-anchor">設定</h3>
          <p><a href="guide.html" title="新" rel="help">ガイド</a></p>
          <div class="listingblock"><div class="title">新コード</div>
            <div class="content"><pre><code class="language-javascript">run()</code></pre></div>
          </div>
          <figure><img src="diagram.svg" alt="新図" title="新題"><figcaption>新説明</figcaption></figure>
          <table><caption class="title">Table 1. 設定</caption><tr><th rowspan="2">値</th></tr></table>
          <div class="admonitionblock warning"><table><tr><td class="icon"><div class="title">Warning</div></td>
            <td class="content">注意内容</td></tr></table></div>
        </article></body></html>
        """,
        encoding="utf-8",
    )
    app = create_app()
    compare_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "reasons.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
            "heading_anchor_detection": "on",
        },
    )
    compare_document = BeautifulSoup(compare_response.text, "lxml")
    old_frame = compare_document.select_one('iframe[title="変更前の元画面"]')
    assert old_frame is not None
    overlay_url = urlparse(str(old_frame["src"]))
    overlay_response = _asgi_request(
        app,
        "GET",
        overlay_url.path,
        query_string=overlay_url.query,
    )
    document = BeautifulSoup(overlay_response.text, "lxml")
    reason_sets = [
        json.loads(str(element["data-adr-diff-reasons"]))
        for element in document.select("[data-adr-diff-reasons]")
    ]
    reasons = [reason for reason_set in reason_sets for reason in reason_set]
    labels = {str(reason["label"]) for reason in reasons}

    assert compare_response.status_code == 200
    assert overlay_response.status_code == 200
    assert {
        "見出しレベル",
        "見出しアンカーID",
        "リンク「ガイド」のhref",
        "リンク「ガイド」のtitle",
        "リンク「ガイド」のtarget",
        "リンク「ガイド」のrel",
        "コードタイトル",
        "コード言語",
        "画像の代替テキスト（alt）",
        "画像のタイトル",
        "画像ファイルの内容が変更された",
        "表セル（行 1、列 1）のセル種別",
        "表セル（行 1、列 1）の行結合",
        "注意ブロックの種別、タイトル、または内容",
    } <= labels
    assert any(reason["technical"] for reason in reasons)
    assert any("SHA-256" in str(reason["label"]) for reason in reasons)
    assert any(reason["old"] == "javascript:dangerous()" for reason in reasons)
    assert document.select('script, [onclick="dangerous()"]') == []


@pytest.mark.scenario("ADR-SC-031")
def test_adr_sc_031_hides_disabled_anchor_and_link_reasons(tmp_path: Path) -> None:
    """ADR-SC-031: ページ設定で無効なアンカーとリンク理由を元画面へ出さない。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    old_site.joinpath("settings.html").write_text(
        '<article class="doc"><h2 id="old">旧設定</h2>'
        '<p><a href="old.html">ガイド</a>を旧手順で使う。</p></article>',
        encoding="utf-8",
    )
    new_site.joinpath("settings.html").write_text(
        '<article class="doc"><h2 id="new">新設定</h2>'
        '<p><a href="new.html">ガイド</a>を新手順で使う。</p></article>',
        encoding="utf-8",
    )
    app = create_app()
    compare_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "settings.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
            "heading_anchor_detection": "off",
            "link_attribute_detection": "off",
        },
    )
    frame = BeautifulSoup(compare_response.text, "lxml").select_one(
        'iframe[title="変更前の元画面"]'
    )
    assert frame is not None
    overlay_url = urlparse(str(frame["src"]))
    overlay_response = _asgi_request(
        app,
        "GET",
        overlay_url.path,
        query_string=overlay_url.query,
    )
    document = BeautifulSoup(overlay_response.text, "lxml")
    reasons = [
        reason
        for element in document.select("[data-adr-diff-reasons]")
        for reason in json.loads(str(element["data-adr-diff-reasons"]))
    ]

    assert reasons
    assert all("アンカー" not in str(reason["label"]) for reason in reasons)
    assert all("リンク" not in str(reason["label"]) for reason in reasons)
    assert any("本文" in str(reason["label"]) for reason in reasons)


@pytest.mark.scenario("ADR-SC-031")
def test_adr_sc_031_explains_added_unavailable_image(tmp_path: Path) -> None:
    """ADR-SC-031: 追加画像の確認不能理由と参照情報を段階表示へ渡す。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    new_site.joinpath("added.html").write_text(
        '<article class="doc"><figure><img src="missing.png" alt="追加図">'
        "<figcaption>追加された図</figcaption></figure></article>",
        encoding="utf-8",
    )
    app = create_app()
    compare_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "added.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    frame = BeautifulSoup(compare_response.text, "lxml").select_one(
        'iframe[title="変更後の元画面"]'
    )
    assert frame is not None
    overlay_url = urlparse(str(frame["src"]))
    overlay_response = _asgi_request(
        app,
        "GET",
        overlay_url.path,
        query_string=overlay_url.query,
    )
    target = BeautifulSoup(overlay_response.text, "lxml").select_one(
        "[data-adr-diff-reasons]"
    )
    assert target is not None
    reasons = json.loads(str(target["data-adr-diff-reasons"]))

    assert any(reason["label"] == "追加された画像" for reason in reasons)
    assert any(reason["label"] == "画像を確認できない理由" for reason in reasons)
    assert any(
        reason["label"] == "画像参照、状態、SHA-256、バイトサイズ"
        and reason["technical"]
        for reason in reasons
    )


@pytest.mark.scenario("ADR-SC-032")
def test_adr_sc_032_renders_original_navigation_comments_and_return_contract(
    tmp_path: Path,
) -> None:
    """ADR-SC-032: 元画面へ一意な移動対象、コメント、保存状態を描画する。"""
    old_site, new_site = _write_original_navigation_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    params = {
        "page_path": "example/index.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
    }
    initial_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params=params,
    )
    initial_document = BeautifulSoup(initial_response.text, "lxml")
    initial_targets = initial_document.select("[data-original-comment-template]")
    assert len(initial_targets) >= 2
    first_block_id = initial_targets[0].get("data-original-diff-id")
    assert isinstance(first_block_id, str)
    CommentRepository(db_path).add_comment(
        "example/index.html",
        first_block_id,
        "既存コメント <script>dangerous()</script>",
        author="Original Reviewer",
    )

    response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params=params,
    )
    document = BeautifulSoup(response.text, "lxml")
    compare = document.select_one("[data-original-compare]")
    navigation = document.select_one(
        '[data-original-diff-navigation][aria-label="元画面の差分ナビゲーション"]'
    )
    targets = document.select("[data-original-comment-template]")
    indexes = [target.get("data-original-target-index") for target in targets]
    block_ids = [target.get("data-original-diff-id") for target in targets]

    assert response.status_code == 200
    assert compare is not None
    assert compare.get("data-original-target-count") == str(len(targets))
    assert navigation is not None
    assert indexes == [str(index) for index in range(1, len(targets) + 1)]
    assert len(set(block_ids)) == len(block_ids)
    assert navigation.select_one(
        '[data-original-navigation-action="first"]:not([disabled])'
    )
    assert navigation.select_one(
        '[data-original-navigation-action="previous"][disabled]'
    )
    assert navigation.select_one(
        '[data-original-navigation-action="next"]:not([disabled])'
    )
    navigation_position = document.select_one("[data-original-navigation-position]")
    navigation_id = document.select_one("[data-original-navigation-id]")
    comment_count = document.select_one("span[data-original-comment-count]")
    assert navigation_position is not None
    assert navigation_id is not None
    assert comment_count is not None
    assert navigation_position.get_text(" ", strip=True) == f"未選択 / {len(targets)}"
    assert navigation_id.get_text(" ", strip=True) == "なし"
    assert comment_count.get_text(strip=True) == "0"
    assert not document.select("[data-original-comment-list] [data-comment-item]")
    assert targets[0].get("data-original-comment-count") == "1"
    assert "Original Reviewer" in response.text
    assert "既存コメント &lt;script&gt;dangerous()&lt;/script&gt;" in response.text
    assert "<script>dangerous()</script>" not in response.text
    form = document.select_one("form[data-original-comment-form]")
    assert form is not None
    assert form.select_one('input[name="return_view"][value="original_compare"]')
    assert form.select_one('input[name="diff_block_id"][value=""]')
    assert form.select_one('input[name="return_fragment"][value=""]')
    assert form.select_one("textarea[required][disabled]")
    assert form.select_one('button[type="submit"][disabled]')
    assert document.select_one("[data-original-location-open][disabled]")


@pytest.mark.scenario("ADR-SC-032")
def test_adr_sc_032_enables_first_for_single_difference(tmp_path: Path) -> None:
    """ADR-SC-032: 差分1件でも初期HTMLの先頭操作を有効にする。

    Args:
        tmp_path: 比較サイトとコメントDBを保存する一時フォルダー。
    """
    old_site, new_site = _write_review_sites(tmp_path)
    response = _asgi_request(
        create_app(),
        "GET",
        "/page/original-compare",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
        },
    )
    assert response.status_code == 200
    document = BeautifulSoup(response.text, "lxml")
    assert len(document.select("[data-original-comment-template]")) == 1
    position = document.select_one("[data-original-navigation-position]")
    assert position is not None
    assert position.get_text(strip=True) == "未選択 / 1"
    for action in ("first", "next"):
        assert document.select_one(
            f'[data-original-navigation-action="{action}"]:not([disabled])'
        )
    assert document.select_one('[data-original-navigation-action="previous"][disabled]')


@pytest.mark.scenario("ADR-SC-032")
def test_adr_sc_032_saves_original_comment_and_preserves_selection(
    tmp_path: Path,
) -> None:
    """ADR-SC-032: 元画面のコメント保存後も設定と選択位置へ復帰する。"""
    old_site, new_site = _write_original_navigation_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    compare_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )
    targets = BeautifulSoup(compare_response.text, "lxml").select(
        "[data-original-comment-template]"
    )
    assert len(targets) >= 2
    second_block_id = targets[1].get("data-original-diff-id")
    assert isinstance(second_block_id, str)

    save_response = _asgi_request(
        app,
        "POST",
        "/comments",
        data={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
            "page_path": "example/index.html",
            "diff_block_id": second_block_id,
            "body": "元画面から保存したコメント",
            "return_view": "original_compare",
            "return_fragment": "diff-target-2",
            "display_mode": "unified",
            "status_filter_applied": "1",
            "selected_statuses": "added,deleted,modified,unchanged",
            "heading_anchor_detection": "on",
            "link_attribute_detection": "off",
        },
    )
    location = urlparse(save_response.headers["location"])
    query = parse_qs(location.query)

    assert save_response.status_code == 303
    assert location.path == "/page/original-compare"
    assert location.fragment == "diff-target-2"
    assert query["display_mode"] == ["unified"]
    assert query["status"] == ["added", "deleted", "modified", "unchanged"]
    assert query["heading_anchor_detection"] == ["on"]
    assert query["link_attribute_detection"] == ["off"]

    redirected_response = _asgi_request(
        app,
        "GET",
        location.path,
        query_string=location.query,
    )
    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        query_string=location.query,
    )
    assert redirected_response.status_code == 200
    assert "元画面から保存したコメント" in redirected_response.text
    assert detail_response.status_code == 200
    assert "元画面から保存したコメント" in detail_response.text


@pytest.mark.scenario("ADR-SC-032")
def test_adr_sc_032_handles_zero_and_missing_side(tmp_path: Path) -> None:
    """ADR-SC-032: 差分0件と追加・削除ページの片側対象を安全に表示する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app()
    base_params = {
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(tmp_path / "review.sqlite3"),
        "user": "Reviewer",
    }
    unchanged_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={"page_path": "example/unchanged.html", **base_params},
    )
    unchanged_document = BeautifulSoup(unchanged_response.text, "lxml")
    added_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={"page_path": "example/added.html", **base_params},
    )
    deleted_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={"page_path": "example/deleted.html", **base_params},
    )
    added_document = BeautifulSoup(added_response.text, "lxml")
    deleted_document = BeautifulSoup(deleted_response.text, "lxml")

    unchanged_compare = unchanged_document.select_one("[data-original-compare]")
    assert unchanged_compare is not None
    assert unchanged_compare.get("data-original-target-count") == "0"
    assert (
        len(unchanged_document.select("[data-original-navigation-action][disabled]"))
        == 3
    )
    assert unchanged_document.select_one("textarea[disabled]")
    assert unchanged_document.select_one("[data-original-location-open][disabled]")
    assert "表示対象の差分はない。" in unchanged_response.text
    assert added_document.select_one(
        '[data-original-comment-template][data-original-diff-status="added"]'
    )
    assert added_document.select_one('iframe[title="変更後の元画面"]')
    assert added_document.select_one('iframe[title="変更前の元画面"]') is None
    assert deleted_document.select_one(
        '[data-original-comment-template][data-original-diff-status="deleted"]'
    )
    assert deleted_document.select_one('iframe[title="変更前の元画面"]')
    assert deleted_document.select_one('iframe[title="変更後の元画面"]') is None


@pytest.mark.scenario("ADR-SC-032")
def test_adr_sc_032_renders_missing_block_position_guides_on_both_sides(
    tmp_path: Path,
) -> None:
    """ADR-SC-032: 追加・削除ブロックの欠落側へ同じ差分番号の位置ガイドを付ける。"""
    old_site, new_site = _write_original_gap_navigation_sites(tmp_path)
    app = create_app()
    response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={
            "page_path": "example/gaps.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    compare_document = BeautifulSoup(response.text, "lxml")
    overlays: dict[str, BeautifulSoup] = {}
    for side, title in (("old", "変更前の元画面"), ("new", "変更後の元画面")):
        frame = compare_document.select_one(f'iframe[title="{title}"]')
        assert frame is not None
        overlay_url = urlparse(str(frame["src"]))
        overlay_response = _asgi_request(
            app,
            "GET",
            overlay_url.path,
            query_string=overlay_url.query,
        )
        assert overlay_response.status_code == 200
        overlays[side] = BeautifulSoup(overlay_response.text, "lxml")

    old_deleted = overlays["old"].find("p", string="削除される段落")
    new_added = overlays["new"].find("p", string="追加される段落")
    old_added_gap = overlays["old"].select_one(
        '.adr-original-gap-marker[data-adr-diff-status="added"]'
    )
    new_deleted_gap = overlays["new"].select_one(
        '.adr-original-gap-marker[data-adr-diff-status="deleted"]'
    )

    assert old_deleted is not None
    assert new_added is not None
    assert old_added_gap is not None
    assert new_deleted_gap is not None
    assert old_added_gap.get("data-adr-diff-target") == new_added.get(
        "data-adr-diff-target"
    )
    assert new_deleted_gap.get("data-adr-diff-target") == old_deleted.get(
        "data-adr-diff-target"
    )
    old_added_next = old_added_gap.find_next("p")
    new_deleted_next = new_deleted_gap.find_next("p")
    assert old_added_next is not None
    assert new_deleted_next is not None
    assert old_added_next.get_text(strip=True) == "末尾の共通段落"
    assert new_deleted_next.get_text(strip=True) == "中間の共通段落"


@pytest.mark.scenario("ADR-SC-033")
def test_adr_sc_033_renders_original_review_info_visibility_contract(
    tmp_path: Path,
) -> None:
    """ADR-SC-033: レビュー領域の表示状態をURL、画面、保存後へ維持する。"""
    old_site, new_site = _write_original_navigation_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    base_params = {
        "page_path": "example/index.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
    }

    for hidden_params in ({}, {"review_info": "hidden"}, {"review_info": "unexpected"}):
        hidden_response = _asgi_request(
            app,
            "GET",
            "/page/original-compare",
            params={**base_params, **hidden_params},
        )
        hidden_document = BeautifulSoup(hidden_response.text, "lxml")
        assert hidden_document.select_one(
            '[data-original-compare][data-review-info="hidden"]'
        )
        assert hidden_document.select_one(
            '[data-original-review-info-toggle][aria-pressed="false"]'
        )
        hidden_state = hidden_document.select_one("[data-original-review-info-state]")
        assert hidden_state is not None
        assert hidden_state.get_text(strip=True) == "OFF"
        assert hidden_document.select_one("[data-original-review-info][hidden]")
        for link in hidden_document.select("[data-original-review-info-link]"):
            query = parse_qs(urlparse(str(link.get("href"))).query)
            assert "review_info" not in query

    visible_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params={**base_params, "review_info": "visible"},
    )
    visible_document = BeautifulSoup(visible_response.text, "lxml")
    visible_toggle = visible_document.select_one("[data-original-review-info-toggle]")
    visible_panel = visible_document.select_one("[data-original-review-info]")
    assert visible_toggle is not None
    assert visible_toggle.get("aria-pressed") == "true"
    assert visible_panel is not None
    assert not visible_panel.has_attr("hidden")
    assert visible_panel.select_one(
        'form[data-original-comment-form] input[name="review_info"][value="visible"]'
    )
    for link in visible_document.select("[data-original-review-info-link]"):
        query = parse_qs(urlparse(str(link.get("href"))).query)
        assert query["review_info"] == ["visible"]

    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={**base_params, "review_info": "visible"},
    )
    detail_document = BeautifulSoup(detail_response.text, "lxml")
    original_compare_link = detail_document.select_one(
        'a.original-link-primary[href*="review_info=visible"]'
    )
    assert original_compare_link is not None
    assert detail_document.select_one('input[name="review_info"][value="visible"]')

    target = visible_document.select_one("[data-original-comment-template]")
    assert target is not None
    block_id = target.get("data-original-diff-id")
    assert isinstance(block_id, str)
    save_response = _asgi_request(
        app,
        "POST",
        "/comments",
        data={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
            "page_path": "example/index.html",
            "diff_block_id": block_id,
            "body": "表示状態を維持するコメント",
            "return_view": "original_compare",
            "return_fragment": "diff-target-1",
            "review_info": "visible",
        },
    )
    save_location = urlparse(save_response.headers["location"])
    assert parse_qs(save_location.query)["review_info"] == ["visible"]
    assert save_location.fragment == "diff-target-1"


@pytest.mark.scenario("ADR-SC-054")
def test_adr_sc_054_validates_original_compare_mode_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-054: 設定APIは許可値だけを保存し、別の起動にも反映する。"""
    settings_path = tmp_path / "settings.sqlite3"
    app = create_app(initial_settings_path=settings_path)
    endpoint = "/settings/original-compare-mode"
    assert (
        _asgi_request(app, "PUT", endpoint, params={"mode": "focus"}).status_code == 204
    )
    assert (
        _asgi_request(app, "PUT", endpoint, params={"mode": "title-off"}).status_code
        == 422
    )
    restarted = create_app(initial_settings_path=settings_path)
    old_site, new_site = _write_original_navigation_sites(tmp_path)
    comparison = _asgi_request(
        restarted,
        "GET",
        "/page/original-compare",
        params={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "page_path": "example/index.html",
            "db_path": str(tmp_path / "review.sqlite3"),
        },
    )
    assert comparison.status_code == 200
    assert 'data-original-saved-mode="focus"' in comparison.text
    monkeypatch.setattr(
        app.state.settings_repository, "save_original_compare_mode", lambda mode: False
    )
    assert (
        _asgi_request(app, "PUT", endpoint, params={"mode": "standard"}).status_code
        == 503
    )


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_rejects_original_page_outside_site_root(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: オリジナルHTML表示でサイト外のパスを拒否できることを検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    (tmp_path / "secret.html").write_text("secret", encoding="utf-8")
    app = create_app()
    old_token = server_module._original_site_token(old_site)

    response = _asgi_request(
        app,
        "GET",
        f"/original/old/{old_token}/../secret.html",
    )

    assert response.status_code == 404
    assert "secret" not in response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_renders_table_rows_as_html_table(tmp_path: Path) -> None:
    """ADR-SC-007: 差分詳細で表全体を維持して変更セルを強調できることを検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / "example" / "index.html").write_text(
        _html_with_table("3.0"),
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        _html_with_table("3.1"),
        encoding="utf-8",
    )
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    assert (
        response.text.count(
            '<table class="content-table tableblock frame-all grid-all stretch">'
        )
        == 1
    )
    assert "table-diff-block" in response.text
    assert "表差分" in response.text
    document = BeautifulSoup(response.text, "html.parser")
    changed_row = document.select_one("tr.content-table-row-changed[data-diff-target]")
    assert changed_row is not None
    assert isinstance(changed_row.get("data-diff-id"), str)
    assert '<td class="content-table-cell content-table-cell-changed">' in response.text
    assert '<span class="cell-diff-label">旧</span>3.0' in response.text
    assert '<span class="cell-diff-label">新</span>3.1' in response.text
    assert "名前" in response.text
    assert "Antora" in response.text
    assert "AsciiDoc" in response.text
    assert "Node.js" in response.text
    assert "名前 | 説明 | バージョン" not in response.text
    assert "更新前" not in response.text
    assert "更新後" not in response.text


@pytest.mark.scenario("ADR-SC-007")
@pytest.mark.parametrize(
    ("old_cells", "new_cells", "expected"),
    (
        (
            ("A", "B", "C"),
            ("X", "A", "B", "C"),
            (
                ("added", "X"),
                ("unchanged", "A"),
                ("unchanged", "B"),
                ("unchanged", "C"),
            ),
        ),
        (
            ("X", "A", "B", "C"),
            ("A", "B", "C"),
            (
                ("deleted", "X"),
                ("unchanged", "A"),
                ("unchanged", "B"),
                ("unchanged", "C"),
            ),
        ),
        (
            ("A", "B", "C"),
            ("A", "X", "B", "C"),
            (
                ("unchanged", "A"),
                ("added", "X"),
                ("unchanged", "B"),
                ("unchanged", "C"),
            ),
        ),
        (
            ("A", "X", "B", "C"),
            ("A", "B", "C"),
            (
                ("unchanged", "A"),
                ("deleted", "X"),
                ("unchanged", "B"),
                ("unchanged", "C"),
            ),
        ),
        (
            ("A", "B", "C"),
            ("A", "B", "C", "X"),
            (
                ("unchanged", "A"),
                ("unchanged", "B"),
                ("unchanged", "C"),
                ("added", "X"),
            ),
        ),
        (
            ("A", "B", "C", "X"),
            ("A", "B", "C"),
            (
                ("unchanged", "A"),
                ("unchanged", "B"),
                ("unchanged", "C"),
                ("deleted", "X"),
            ),
        ),
    ),
    ids=(
        "added-first",
        "deleted-first",
        "added-middle",
        "deleted-middle",
        "added-last",
        "deleted-last",
    ),
)
def test_adr_sc_007_aligns_inserted_and_deleted_table_columns(
    old_cells: tuple[str, ...],
    new_cells: tuple[str, ...],
    expected: tuple[tuple[str, str], ...],
) -> None:
    """ADR-SC-007: 列追加・削除後の同一セルを整列し、対象セルだけを強調できることを検証する。"""
    old_block = ContentBlock(
        kind="table_row",
        text=" | ".join(old_cells),
        cells=old_cells,
        display_cells=old_cells,
        cell_roles=tuple("data" for _cell in old_cells),
    )
    new_block = ContentBlock(
        kind="table_row",
        text=" | ".join(new_cells),
        cells=new_cells,
        display_cells=new_cells,
        cell_roles=tuple("data" for _cell in new_cells),
    )
    aligned_block = server_module._AlignedBlock(
        status="changed",
        block_id="table-columns",
        old_block=old_block,
        new_block=new_block,
    )

    detail_cells = server_module._detail_table_cells(aligned_block)

    assert tuple((cell.status, cell.text) for cell in detail_cells) == expected


@pytest.mark.scenario("ADR-SC-017")
def test_adr_sc_017_marks_inline_semantic_table_cell_as_changed() -> None:
    """ADR-SC-017: 表セル本文が同じでもインライン意味変更セルだけを強調する。"""
    stable_segment = (InlineComparisonSegment(kind="text", text="Stable"),)
    old_block = ContentBlock(
        kind="table_row",
        text="Same | Stable",
        cells=("Same", "Stable"),
        display_cells=("Same", "Stable"),
        cell_roles=("data", "data"),
        cell_inline_comparison_segments=(
            (
                InlineComparisonSegment(kind="strong_start"),
                InlineComparisonSegment(kind="text", text="Same"),
                InlineComparisonSegment(kind="strong_end"),
            ),
            stable_segment,
        ),
    )
    new_block = ContentBlock(
        kind="table_row",
        text="Same | Stable",
        cells=("Same", "Stable"),
        display_cells=("Same", "Stable"),
        cell_roles=("data", "data"),
        cell_inline_comparison_segments=(
            (
                InlineComparisonSegment(kind="emphasis_start"),
                InlineComparisonSegment(kind="text", text="Same"),
                InlineComparisonSegment(kind="emphasis_end"),
            ),
            stable_segment,
        ),
    )
    aligned_block = server_module._AlignedBlock(
        status="changed",
        block_id="table-inline-semantics",
        old_block=old_block,
        new_block=new_block,
    )

    detail_cells = server_module._detail_table_cells(aligned_block)

    assert tuple((cell.status, cell.text) for cell in detail_cells) == (
        ("changed", "Same"),
        ("unchanged", "Stable"),
    )


@pytest.mark.scenario("ADR-SC-018")
def test_adr_sc_018_renders_safe_structure_changes_and_marks_table_cell(
    tmp_path: Path,
) -> None:
    """ADR-SC-018: 構造変更を安全なラベルで表示し、変更セルだけを強調する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    relative_path = Path("docs") / "structure.html"
    old_path = old_site / relative_path
    new_path = new_site / relative_path
    old_path.parent.mkdir(parents=True)
    new_path.parent.mkdir(parents=True)
    old_path.write_text(
        """
        <article class="doc">
          <ul><li>Same item</li><li>Second item</li><li>Third item</li></ul>
          <div class="listingblock">
            <div class="title">Old &lt;img src=x onerror=alert(1)&gt;</div>
            <pre><code data-lang="python">print("same")</code></pre>
          </div>
          <table class="tableblock"><caption class="title">Table 1. Old table</caption>
            <colgroup><col><col></colgroup>
            <tr><td colspan="2">Same cell</td></tr>
            <tr><td>Stable left</td><td>Stable right</td></tr>
          </table>
          <hr>
        </article>
        """,
        encoding="utf-8",
    )
    new_path.write_text(
        """
        <article class="doc">
          <ol><li>Same item</li><li>Second item</li><li>Third item</li></ol>
          <div class="listingblock">
            <div class="title">New &lt;script&gt;alert(1)&lt;/script&gt;</div>
            <pre><code data-lang="ruby">print("same")</code></pre>
          </div>
          <table class="tableblock"><caption class="title">Table 1. New table</caption>
            <colgroup><col></colgroup>
            <tr><td>Same cell</td></tr>
            <tr><td>Stable left</td><td>Stable right</td></tr>
          </table>
          <div style="page-break-after: always"></div>
        </article>
        """,
        encoding="utf-8",
    )

    response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            "page_path": relative_path.as_posix(),
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    for label in (
        "リスト種別",
        "コードタイトル",
        "コード言語",
        "表タイトル",
        "表の列数",
        "列結合",
        "区切り種別",
    ):
        assert label in response.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "<img src=x onerror=alert(1)>" not in response.text
    assert "<script>alert(1)</script>" not in response.text
    soup = BeautifulSoup(response.text, "lxml")
    assert [
        node.get_text(" ", strip=True) for node in soup.select(".structure-change dt")
    ].count("リスト種別") == 1
    assert len(soup.select(".content-table-row-changed")) == 1
    assert len(soup.select(".content-table-cell-changed")) == 1
    assert soup.select_one(".content-table-cell-changed .structure-changes-compact")


@pytest.mark.scenario("ADR-SC-019")
def test_adr_sc_019_renders_nested_list_and_adjacent_tables_as_separate_units(
    tmp_path: Path,
) -> None:
    """ADR-SC-019: 子項目だけを強調し、隣接表をタイトル付きで分割する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    nested_path = Path("docs") / "nested-list.html"
    tables_path = Path("docs") / "adjacent-tables.html"
    for site in (old_site, new_site):
        (site / "docs").mkdir(parents=True)
    (old_site / nested_path).write_text(
        """<article class="doc"><ul><li><p>Parent item</p><ul>
        <li><p>Old child item</p></li><li><p>Same child item</p></li>
        </ul></li></ul></article>""",
        encoding="utf-8",
    )
    (new_site / nested_path).write_text(
        """<article class="doc"><ul><li><p>Parent item</p><ul>
        <li><p>New child item</p></li><li><p>Same child item</p></li>
        </ul></li></ul></article>""",
        encoding="utf-8",
    )
    (old_site / tables_path).write_text(
        """<article class="doc">
        <table class="tableblock"><caption class="title">Table 1. First table</caption>
          <tr><th>Name</th><th>Value</th></tr><tr><td>Alpha</td><td>Same</td></tr>
        </table>
        <table class="tableblock"><caption class="title">Table 2. Second table</caption>
          <tr><th>Name</th><th>Value</th></tr><tr><td>Beta</td>
          <td><a href="old.html">Old value</a></td></tr>
        </table></article>""",
        encoding="utf-8",
    )
    (new_site / tables_path).write_text(
        """<article class="doc">
        <table class="tableblock"><caption class="title">Table 1. First table</caption>
          <tr><th>Name</th><th>Value</th></tr><tr><td>Alpha</td><td>Same</td></tr>
        </table>
        <table class="tableblock"><caption class="title">Table 2. Second table</caption>
          <tr><th>Name</th><th>Value</th></tr><tr><td>Beta</td>
          <td><a href="new.html">New value</a></td></tr>
        </table></article>""",
        encoding="utf-8",
    )
    params = {
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(tmp_path / "review.sqlite3"),
        "user": "Reviewer",
    }

    nested_response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={**params, "page_path": nested_path.as_posix()},
    )
    tables_response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={**params, "page_path": tables_path.as_posix()},
    )

    nested_soup = BeautifulSoup(nested_response.text, "lxml")
    assert nested_response.status_code == 200
    assert [
        item.get("data-list-path") for item in nested_soup.select(".content-list-item")
    ] == ["1", "1.1", "1.1", "1.2"]
    nested_changes = nested_soup.select(".change-block")
    assert len(nested_changes) == 1
    assert "Old child item" in nested_changes[0].get_text(" ", strip=True)
    assert "New child item" in nested_changes[0].get_text(" ", strip=True)
    assert "Parent item" not in nested_changes[0].get_text(" ", strip=True)
    assert "Same child item" not in nested_changes[0].get_text(" ", strip=True)

    tables_soup = BeautifulSoup(tables_response.text, "lxml")
    assert tables_response.status_code == 200
    tables = tables_soup.select("table.content-table")
    assert len(tables) == 2
    assert [
        caption.get_text(" ", strip=True) for caption in tables_soup.select("caption")
    ] == [
        "First table",
        "Second table",
    ]
    changed_rows = tables_soup.select(".content-table-row-changed")
    assert len(changed_rows) == 1
    assert "Beta" in changed_rows[0].get_text(" ", strip=True)
    assert "行 2 / 列 2" in tables_response.text

    crossing_diff = DiffBlock(
        block_id="crossing-table-boundary",
        status="changed",
        old_blocks=(
            ContentBlock(kind="table_row", text="A", table_index=0, row_index=0),
            ContentBlock(kind="table_row", text="B", table_index=0, row_index=1),
            ContentBlock(kind="table_row", text="C", table_index=1, row_index=0),
            ContentBlock(kind="paragraph", text="Tail old"),
        ),
        new_blocks=(
            ContentBlock(kind="table_row", text="X", table_index=0, row_index=0),
            ContentBlock(kind="table_row", text="Y", table_index=1, row_index=0),
            ContentBlock(kind="table_row", text="Z", table_index=1, row_index=1),
            ContentBlock(kind="paragraph", text="Tail new"),
        ),
    )
    crossing_blocks = server_module._aligned_blocks((crossing_diff,))
    first_end = server_module._next_table_end(crossing_blocks, 0)
    second_end = server_module._next_table_end(crossing_blocks, first_end)

    assert first_end == 2
    assert second_end == 4
    assert len(crossing_blocks) == 5
    assert [
        server_module._aligned_table_indexes(block)
        for block in crossing_blocks[:first_end]
    ] == [(0, 0), (0, None)]
    assert [
        server_module._aligned_table_indexes(block)
        for block in crossing_blocks[first_end:second_end]
    ] == [(1, 1), (None, 1)]
    assert crossing_blocks[-1].old_block == crossing_diff.old_blocks[-1]
    assert crossing_blocks[-1].new_block == crossing_diff.new_blocks[-1]
    crossing_items = server_module._detail_display_items(
        (crossing_diff,),
        "docs/crossing.html",
        server_module.ReviewState(
            old_site=None,
            new_site=None,
            db_path=tmp_path / "review.sqlite3",
            user="Reviewer",
        ),
    )
    crossing_tables = [item.table for item in crossing_items if item.table is not None]
    crossing_changes = [item.diff for item in crossing_items if item.diff is not None]

    assert len(crossing_tables) == 2
    assert [len(table.diff_blocks) for table in crossing_tables] == [1, 0]
    assert len(crossing_changes) == 1
    assert crossing_changes[0].show_comments is False

    asymmetric_diff = DiffBlock(
        block_id="asymmetric-table-boundary",
        status="changed",
        old_blocks=crossing_diff.old_blocks[:-1],
        new_blocks=crossing_diff.new_blocks,
    )
    asymmetric_blocks = server_module._aligned_blocks((asymmetric_diff,))
    asymmetric_first_end = server_module._next_table_end(asymmetric_blocks, 0)
    asymmetric_second_end = server_module._next_table_end(
        asymmetric_blocks,
        asymmetric_first_end,
    )

    assert asymmetric_first_end == 2
    assert asymmetric_second_end == 4
    assert len(asymmetric_blocks) == 5
    assert asymmetric_blocks[-1].status == "added"
    assert asymmetric_blocks[-1].old_block is None
    assert asymmetric_blocks[-1].new_block == asymmetric_diff.new_blocks[-1]
    asymmetric_items = server_module._detail_display_items(
        (asymmetric_diff,),
        "docs/asymmetric.html",
        server_module.ReviewState(
            old_site=None,
            new_site=None,
            db_path=tmp_path / "asymmetric-review.sqlite3",
            user="Reviewer",
        ),
    )
    assert len([item for item in asymmetric_items if item.table is not None]) == 2


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_keeps_table_links_matched_after_column_shift() -> None:
    """ADR-SC-007: 列追加でセル位置がずれたリンクを追加・削除へ分解しないことを検証する。"""
    old_reference = InlineReference(
        kind="link",
        text="Guide",
        ordinal=1,
        href="old.html",
        table_index=0,
        row_index=1,
        cell_index=2,
    )
    new_reference = InlineReference(
        kind="link",
        text="Guide",
        ordinal=1,
        href="new.html",
        table_index=0,
        row_index=1,
        cell_index=3,
    )
    old_block = ContentBlock(
        kind="table_row",
        text='Service | Active | Guide [link text="Guide" href="old.html"]',
        cells=(
            "Service",
            "Active",
            'Guide [link text="Guide" href="old.html"]',
        ),
        inline_references=(old_reference,),
    )
    new_block = ContentBlock(
        kind="table_row",
        text='ID | Service | Active | Guide [link text="Guide" href="new.html"]',
        cells=(
            "ID",
            "Service",
            "Active",
            'Guide [link text="Guide" href="new.html"]',
        ),
        inline_references=(new_reference,),
    )
    aligned_block = server_module._AlignedBlock(
        status="changed",
        block_id="table-link-column-shift",
        old_block=old_block,
        new_block=new_block,
    )

    changes = server_module._reference_changes_for_aligned_block(aligned_block)

    assert len(changes) == 1
    assert changes[0].status == "changed"
    assert changes[0].cell_index == 3
    assert tuple(attribute.name for attribute in changes[0].attributes) == ("href",)


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_renders_image_asset_previews(tmp_path: Path) -> None:
    """ADR-SC-007: 画像差分で変更前後のローカル画像プレビューを表示できることを検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example" / "_images").mkdir(parents=True)
    (new_site / "example" / "_images").mkdir(parents=True)
    (old_site / "example" / "_images" / "old.svg").write_text(
        _svg_image("#0969da"),
        encoding="utf-8",
    )
    (new_site / "example" / "_images" / "new.svg").write_text(
        _svg_image("#1a7f37"),
        encoding="utf-8",
    )
    (old_site / "example" / "index.html").write_text(
        _html_with_image(
            "_images/old.svg",
            "Old diagram",
            "Old caption",
            title="Old title",
        ),
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        _html_with_image(
            "_images/new.svg",
            "New diagram",
            "New caption",
            title="New title",
        ),
        encoding="utf-8",
    )
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    old_token = server_module._original_site_token(old_site)
    old_image_response = _asgi_request(
        app,
        "GET",
        f"/original/old/{old_token}/example/_images/old.svg",
    )

    assert response.status_code == 200
    assert "asset-preview asset-preview-image" in response.text
    assert "更新前" in response.text
    assert "更新後" in response.text
    assert "/original/old/" in response.text
    assert "/original/new/" in response.text
    assert "example/_images/old.svg" in response.text
    assert "example/_images/new.svg" in response.text
    assert "Old diagram" in response.text
    assert "New diagram" in response.text
    assert "Old title" in response.text
    assert "New title" in response.text
    assert "Old caption" in response.text
    assert "New caption" in response.text
    assert "画像の属性が変更された" in response.text
    assert 'class="asset-change-attributes"' in response.text
    assert response.text.count('<details class="asset-technical-details">') == 1
    assert '<details class="asset-technical-details" open' not in response.text
    assert "属性サマリー" in response.text
    assert "画像プレビューなし" not in response.text
    assert old_image_response.status_code == 200
    assert old_image_response.headers["content-type"].startswith("image/svg")


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_detects_image_binary_change_with_same_src(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 同じsrcの画像ファイル内容変更を差分として検出できることを検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example" / "_images").mkdir(parents=True)
    (new_site / "example" / "_images").mkdir(parents=True)
    old_image_path = old_site / "example" / "_images" / "diagram.svg"
    new_image_path = new_site / "example" / "_images" / "diagram.svg"
    old_image_path.write_text(_svg_image("#0969da"), encoding="utf-8")
    new_image_path.write_text(_svg_image("#1a7f37"), encoding="utf-8")
    (old_site / "example" / "index.html").write_text(
        _html_with_image("_images/diagram.svg", "Diagram", "Caption"),
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        _html_with_image("_images/diagram.svg", "Diagram", "Caption"),
        encoding="utf-8",
    )
    app = create_app()

    list_response = _asgi_request(
        app,
        "GET",
        "/",
        params={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    old_sha256, old_size = server_module._image_binary_metadata(old_image_path)
    new_sha256, new_size = server_module._image_binary_metadata(new_image_path)

    assert list_response.status_code == 200
    assert "example/index.html" in list_response.text
    assert "modified" in list_response.text
    assert detail_response.status_code == 200
    assert "change-block-changed" in detail_response.text
    assert "画像ファイルの内容が変更された" in detail_response.text
    assert "_images/diagram.svg" in detail_response.text
    assert detail_response.text.count('<details class="asset-technical-details">') == 1
    assert '<details class="asset-technical-details" open' not in detail_response.text
    technical_start = detail_response.text.index(
        '<details class="asset-technical-details">'
    )
    assert old_sha256 not in detail_response.text[:technical_start]
    assert new_sha256 not in detail_response.text[:technical_start]
    assert "binary_sha256" in detail_response.text
    assert old_sha256 in detail_response.text
    assert new_sha256 in detail_response.text
    assert f"{old_size} bytes" in detail_response.text
    assert f"{new_size} bytes" in detail_response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_ignores_identical_image_binary_content(tmp_path: Path) -> None:
    """ADR-SC-007: 同じ画像ファイル内容は画像バイナリ差分として扱わないことを検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example" / "_images").mkdir(parents=True)
    (new_site / "example" / "_images").mkdir(parents=True)
    image = _svg_image("#0969da")
    (old_site / "example" / "_images" / "diagram.svg").write_text(
        image,
        encoding="utf-8",
    )
    (new_site / "example" / "_images" / "diagram.svg").write_text(
        image,
        encoding="utf-8",
    )
    (old_site / "example" / "index.html").write_text(
        _html_with_image("_images/diagram.svg", "Diagram", "Caption"),
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        _html_with_image("_images/diagram.svg", "Diagram", "Caption"),
        encoding="utf-8",
    )

    summaries = server_module.build_page_summaries(
        server_module.ReviewState(
            old_site=old_site,
            new_site=new_site,
            db_path=tmp_path / "review.sqlite3",
            user="Reviewer",
        )
    )
    response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert len(summaries) == 1
    assert summaries[0].relative_path == "example/index.html"
    assert summaries[0].status == "unchanged"
    assert summaries[0].diff_count == 0
    assert response.status_code == 200
    assert 'class="asset-context-summary"' in response.text
    assert response.text.count('<details class="asset-technical-details">') == 1
    assert '<details class="asset-technical-details" open' not in response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_shows_image_preview_placeholders(tmp_path: Path) -> None:
    """ADR-SC-007: リンク切れや外部画像で理由付きプレースホルダーを表示できることを検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / "example" / "index.html").write_text(
        _html_with_image("_images/missing.svg", "Missing diagram", "Missing caption"),
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        _html_with_image(
            "https://example.com/remote.svg",
            "Remote diagram",
            "Remote caption",
        ),
        encoding="utf-8",
    )
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    assert response.text.count("asset-preview-placeholder") == 2
    assert "画像ファイルが見つからない" in response.text
    assert "外部画像はプレビュー対象外である" in response.text
    technical_start = response.text.index('<details class="asset-technical-details">')
    assert response.text.index("画像ファイルが見つからない") < technical_start
    assert response.text.index("外部画像はプレビュー対象外である") < technical_start
    assert '<img src="https://example.com/remote.svg"' not in response.text
    assert "Remote diagram" in response.text
    assert "Remote caption" in response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_summarizes_added_and_deleted_images(tmp_path: Path) -> None:
    """ADR-SC-007: 画像の追加と削除を対象画像パス付きで要約表示できることを検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    for site in (old_site, new_site):
        (site / "example" / "_images").mkdir(parents=True)
        (site / "example" / "_images" / "diagram.svg").write_text(
            _svg_image("#0969da"),
            encoding="utf-8",
        )
    (old_site / "example" / "added.html").write_text(
        _html("Before image"),
        encoding="utf-8",
    )
    (new_site / "example" / "added.html").write_text(
        _html_with_paragraph_and_image("Before image", "_images/diagram.svg"),
        encoding="utf-8",
    )
    (old_site / "example" / "deleted.html").write_text(
        _html_with_paragraph_and_image("Before image", "_images/diagram.svg"),
        encoding="utf-8",
    )
    (new_site / "example" / "deleted.html").write_text(
        _html("Before image"),
        encoding="utf-8",
    )
    app = create_app()

    added_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/added.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    deleted_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/deleted.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert added_response.status_code == 200
    assert "追加された画像" in added_response.text
    assert "_images/diagram.svg" in added_response.text
    assert added_response.text.count('<details class="asset-technical-details">') == 1
    assert deleted_response.status_code == 200
    assert "削除された画像" in deleted_response.text
    assert "_images/diagram.svg" in deleted_response.text
    assert deleted_response.text.count('<details class="asset-technical-details">') == 1


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_highlights_inline_text_diff_segments(tmp_path: Path) -> None:
    """ADR-SC-007: 通常文章の追加語句と削除語句をエスケープして強調できることを検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / "example" / "index.html").write_text(
        _html_with_inline_text("&lt;legacy&gt;", "old"),
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        _html_with_inline_text("&lt;modern&gt;", "new"),
        encoding="utf-8",
    )
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    assert "change-block-changed" in response.text
    assert (
        '<span class="inline-diff inline-diff-deleted">&lt;legacy&gt;</span>'
        in response.text
    )
    assert (
        '<span class="inline-diff inline-diff-added">&lt;modern&gt;</span>'
        in response.text
    )
    assert '<span class="inline-diff inline-diff-deleted">old</span>' in response.text
    assert '<span class="inline-diff inline-diff-added">new</span>' in response.text
    assert "<legacy>" not in response.text
    assert "<modern>" not in response.text


@pytest.mark.scenario("ADR-SC-020")
def test_adr_sc_020_limits_japanese_character_fallback_to_plain_text() -> None:
    """ADR-SC-020: 日本語だけを文字単位にし、ASCII、URL、非本文を従来単位に保つ。"""
    old_segments = server_module._text_diff_segments(
        "設定値を保存する。",
        "設定値を自動保存する。",
        "old",
    )
    new_segments = server_module._text_diff_segments(
        "設定値を保存する。",
        "設定値を自動保存する。",
        "new",
    )

    assert old_segments == ()
    assert [(segment.text, segment.status) for segment in new_segments] == [
        ("設定値を", "unchanged"),
        ("自動", "added"),
        ("保存する。", "unchanged"),
    ]
    assert [
        (segment.text, segment.status)
        for segment in server_module._text_diff_segments(
            "ﾃｽﾄ",
            "ﾃｽﾄﾃﾞｰﾀ",
            "new",
        )
    ] == [("ﾃｽﾄ", "unchanged"), ("ﾃﾞｰﾀ", "added")]
    assert [
        (segment.text, segment.status)
        for segment in server_module._text_diff_segments(
            "autosave",
            "auto-save",
            "new",
        )
    ] == [("auto-save", "added")]
    assert [
        (segment.text, segment.status)
        for segment in server_module._text_diff_segments(
            "設定値",
            "setting",
            "new",
        )
    ] == [("setting", "added")]
    for old_url, new_url in (
        ("https://example.test/旧", "https://example.test/新"),
        ("/docs/旧", "/docs/新"),
        ("mailto:旧@example.test", "mailto:新@example.test"),
        (
            "詳細はhttps://example.test/旧を参照。",
            "詳細はhttps://example.test/新を参照。",
        ),
    ):
        assert [
            (segment.text, segment.status)
            for segment in server_module._text_diff_segments(
                old_url,
                new_url,
                "new",
            )
        ] == [(new_url, "added")]

    for old_text, new_text in (
        ("保存/読込を実行する。", "保存/読込を自動実行する。"),
        ("設定値を保存する?", "設定値を自動保存する?"),
        ("Issue#1を保存する。", "Issue#1を自動保存する。"),
    ):
        segments = server_module._text_diff_segments(old_text, new_text, "new")
        assert [segment.text for segment in segments if segment.status == "added"] == [
            "自動"
        ]

    for kind in ("code", "table_row", "reference"):
        aligned = server_module._AlignedBlock(
            status="changed",
            block_id=f"{kind}-diff",
            old_block=ContentBlock(kind=kind, text="設定値を保存する。"),
            new_block=ContentBlock(kind=kind, text="設定値を自動保存する。"),
        )
        assert server_module._inline_diff_segments(aligned, "new") == ()

    link_attribute_change = server_module._AlignedBlock(
        status="changed",
        block_id="link-attribute-diff",
        old_block=ContentBlock(
            kind="paragraph",
            text='ガイド [link href="old.html"]',
            display_text="ガイド",
        ),
        new_block=ContentBlock(
            kind="paragraph",
            text='ガイド [link href="new.html"]',
            display_text="ガイド",
        ),
    )
    assert server_module._inline_diff_segments(link_attribute_change, "new") == ()


@pytest.mark.scenario("ADR-SC-021")
def test_adr_sc_021_builds_safe_code_line_diff_with_original_line_numbers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-021: コード行の状態と元行番号を安全な表示データとして生成する。"""
    old_code = 'start()\ndeleted()\n\nsame()\ndanger("<script>")\nend()'
    new_code = 'start()\n\nsame()\nadded()\ndanger("<safe>")\nend()'
    aligned = server_module._AlignedBlock(
        status="changed",
        block_id="code-diff",
        old_block=ContentBlock(kind="code", text=old_code),
        new_block=ContentBlock(kind="code", text=new_code),
    )

    old_lines = server_module._code_line_diff(aligned, "old")
    new_lines = server_module._code_line_diff(aligned, "new")

    assert [(line.line_number, line.status, line.text) for line in old_lines] == [
        (1, "unchanged", "start()"),
        (2, "deleted", "deleted()"),
        (3, "unchanged", ""),
        (4, "unchanged", "same()"),
        (None, "placeholder", ""),
        (5, "changed", 'danger("<script>")'),
        (6, "unchanged", "end()"),
    ]
    assert [(line.line_number, line.status, line.text) for line in new_lines] == [
        (1, "unchanged", "start()"),
        (None, "placeholder", ""),
        (2, "unchanged", ""),
        (3, "unchanged", "same()"),
        (4, "added", "added()"),
        (5, "changed", 'danger("<safe>")'),
        (6, "unchanged", "end()"),
    ]
    assert server_module._align_replaced_code_lines(
        ("value = old",),
        ("inserted()", "value = new"),
    ) == ((None, 0), (0, 1))
    assert server_module._align_replaced_code_lines(
        ("removed()", "value = old"),
        ("value = new",),
    ) == ((0, None), (1, 0))
    structure_only = server_module._AlignedBlock(
        status="changed",
        block_id="code-structure-diff",
        old_block=ContentBlock(kind="code", text="same()"),
        new_block=ContentBlock(kind="code", text="same()"),
    )
    assert server_module._code_line_diff(structure_only, "old") == ()
    assert server_module._code_line_diff(structure_only, "new") == ()
    with monkeypatch.context() as performance_guard:
        performance_guard.setattr(
            server_module,
            "SequenceMatcher",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("制限超過時に文字類似度を計算してはならない")
            ),
        )
        matrix_limited_old = tuple(f"old-{index}" for index in range(100))
        matrix_limited_new = tuple(f"new-{index}" for index in range(101))
        assert server_module._best_code_line_positions(
            matrix_limited_old,
            matrix_limited_new,
        ) == tuple(range(100))
        long_line_old = ("a" * 1_001,)
        long_line_new = ("a" * 1_000 + "b", "extra")
        assert server_module._best_code_line_positions(
            long_line_old,
            long_line_new,
        ) == (0,)
        total_limited_old = ("a" * 1_000,) * 10
        total_limited_new = ("b" * 1_000,) * 11
        assert server_module._best_code_line_positions(
            total_limited_old,
            total_limited_new,
        ) == tuple(range(10))
        repeated_old = ("same",) * 2_000 + ("old",)
        repeated_new = ("same",) * 2_000 + ("new",)
        large_pair = server_module._code_line_diff_pair(
            server_module._AlignedBlock(
                status="changed",
                block_id="large-code-diff",
                old_block=ContentBlock(kind="code", text="\n".join(repeated_old)),
                new_block=ContentBlock(kind="code", text="\n".join(repeated_new)),
            )
        )
        assert large_pair[0][-1].status == "changed"
        assert large_pair[1][-1].status == "changed"

    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    page_path = Path("example/code.html")
    (old_site / page_path.parent).mkdir(parents=True)
    (new_site / page_path.parent).mkdir(parents=True)
    (old_site / page_path).write_text(
        '<article class="doc"><h1>Code</h1><div class="listingblock">'
        '<div class="content"><pre><code>'
        'start()\ndeleted()\n\nsame()\ndanger("&lt;script&gt;")\nend()'
        "</code></pre></div></div></article>",
        encoding="utf-8",
    )
    (new_site / page_path).write_text(
        '<article class="doc"><h1>Code</h1><div class="listingblock">'
        '<div class="content"><pre><code>'
        'start()\n\nsame()\nadded()\ndanger("&lt;safe&gt;")\nend()'
        "</code></pre></div></div></article>",
        encoding="utf-8",
    )
    state = server_module.ReviewState(
        old_site=old_site,
        new_site=new_site,
        db_path=tmp_path / "review.sqlite3",
        user="Reviewer",
    )
    original_code_line_diff_pair = server_module._code_line_diff_pair
    code_line_pair_calls = 0

    def track_code_line_diff_pair(
        block: server_module._AlignedBlock,
    ) -> tuple[
        tuple[server_module.DetailCodeLine, ...],
        tuple[server_module.DetailCodeLine, ...],
    ]:
        """画面データ生成ごとのコード行整列回数を記録する。"""
        nonlocal code_line_pair_calls
        code_line_pair_calls += 1
        return original_code_line_diff_pair(block)

    monkeypatch.setattr(
        server_module,
        "_code_line_diff_pair",
        track_code_line_diff_pair,
    )
    detail = server_module.build_page_detail(state, page_path.as_posix())
    assert code_line_pair_calls == 1
    response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            "page_path": page_path.as_posix(),
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(state.db_path),
            "user": state.user,
        },
    )
    soup = BeautifulSoup(response.text, "html.parser")
    assert code_line_pair_calls == 2

    changes = [item.diff for item in detail.display_items if item.diff is not None]
    assert len(changes) == 1
    changed_diff = next(diff for diff in detail.diff_blocks if diff.status == "changed")
    assert changes[0].block_id == changed_diff.block_id
    assert len(soup.select(".comments")) == 1
    assert len(soup.select('.code-line[data-line-status="changed"]')) == 2
    assert len(soup.select('.code-line[data-line-status="added"]')) == 1
    assert len(soup.select('.code-line[data-line-status="deleted"]')) == 1
    assert not soup.select(".code-line-diff script")
    assert "&lt;script&gt;" in response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_renders_only_changed_link_attributes_and_table_location(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: 自然なリンク本文と変更属性だけを安全に表示できることを検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / "example" / "index.html").write_text(
        _html_with_link_diffs("old"),
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        _html_with_link_diffs("new"),
        encoding="utf-8",
    )
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    assert "Read" in response.text
    assert "before continuing." in response.text
    assert (
        '<span class="inline-reference inline-reference-link"> 概要</span>'
        in response.text
    )
    assert '[link text="概要" href="overview.html"]' not in response.text
    assert "リンク属性の変更" in response.text
    assert "リンク\n              「" in response.text
    assert "同名" in response.text
    assert "（2件目）" in response.text
    assert "行 2 / 列 2" in response.text
    assert "<dt>href</dt>" in response.text
    assert "<dt>title</dt>" not in response.text
    assert "javascript:alert(1)" in response.text
    assert 'href="javascript:alert(1)"' not in response.text
    assert "content-table-cell-changed" in response.text
    assert "Target" in response.text
    document = BeautifulSoup(response.text, "html.parser")
    assert document.select("[data-diff-info] .reference-technical-only")
    assert not document.select(".reference-technical-only:not([data-diff-info] *)")


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_matches_link_insertion_without_cascade_and_reorder_as_add_delete() -> (
    None
):
    """ADR-SC-007: 先頭追加を連鎖変更にせず、並べ替えを追加・削除として扱うことを検証する。"""
    first = InlineReference(kind="link", text="A", ordinal=1, href="a.html")
    second = InlineReference(kind="link", text="B", ordinal=2, href="b.html")
    inserted = InlineReference(kind="link", text="X", ordinal=1, href="x.html")
    shifted_first = InlineReference(kind="link", text="A", ordinal=2, href="a.html")
    shifted_second = InlineReference(kind="link", text="B", ordinal=3, href="b.html")
    old_table = InlineReference(
        kind="link",
        text="Table",
        ordinal=1,
        href="old.html",
        table_index=0,
        row_index=1,
        cell_index=2,
    )
    shifted_table = InlineReference(
        kind="link",
        text="Table",
        ordinal=1,
        href="new.html",
        table_index=0,
        row_index=2,
        cell_index=2,
    )

    insertion_pairs = server_module._match_inline_references(
        (first, second),
        (inserted, shifted_first, shifted_second),
    )
    reorder_pairs = server_module._match_inline_references(
        (first, second),
        (shifted_second, shifted_first),
    )
    table_pairs = server_module._match_inline_references(
        (old_table,),
        (shifted_table,),
    )

    assert [
        (old.href if old else None, new.href if new else None)
        for old, new in insertion_pairs
    ] == [
        ("a.html", "a.html"),
        ("b.html", "b.html"),
        (None, "x.html"),
    ]
    assert sum(old is not None and new is not None for old, new in reorder_pairs) == 0
    assert sum(old is not None for old, _new in reorder_pairs) == 2
    assert sum(new is not None for _old, new in reorder_pairs) == 2
    assert table_pairs == ((old_table, shifted_table),)


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_separates_whole_block_and_standalone_reference_details(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: ブロック全体と単独referenceの追加・削除で属性表示を分けることを検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    base_html = '<article class="doc"><h1>References</h1></article>'
    link_html = """
    <article class="doc">
      <h1>References</h1>
      <p>Read <a href="guide.html">Guide</a>.</p>
      <a href="_attachments/spec.pdf" download>Download spec</a>
    </article>
    """
    (old_site / "example" / "added.html").write_text(base_html, encoding="utf-8")
    (new_site / "example" / "added.html").write_text(link_html, encoding="utf-8")
    (old_site / "example" / "deleted.html").write_text(link_html, encoding="utf-8")
    (new_site / "example" / "deleted.html").write_text(base_html, encoding="utf-8")
    app = create_app()

    responses = {
        side: _asgi_request(
            app,
            "GET",
            "/page",
            params={
                "page_path": f"example/{side}.html",
                "old_site": str(old_site),
                "new_site": str(new_site),
                "db_path": str(tmp_path / "review.sqlite3"),
                "user": "Reviewer",
            },
        )
        for side in ("added", "deleted")
    }

    for response in responses.values():
        assert response.status_code == 200
        assert "インラインリンク属性の技術詳細" in response.text
        assert "リンク属性の変更" in response.text
        assert "Guide" in response.text
        assert "Download spec" in response.text
    assert "reference-change-added" in responses["added"].text
    assert "reference-change-deleted" in responses["deleted"].text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_collapses_empty_comment_form_by_default(
    tmp_path: Path,
) -> None:
    """ADR-SC-007: コメントなし差分ブロックの入力フォーム初期折りたたみを検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    document = BeautifulSoup(response.text, "html.parser")
    assert document.select("[data-diff-comments-toggle][aria-expanded='false']")
    assert document.select("[data-diff-comment-region][hidden] .comments")
    assert document.select("[data-comment-compose][aria-expanded='false']")
    assert not document.select(".comment-list")
    assert document.select(".comment-form[hidden] textarea[name='body']")


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_saves_comment_from_diff_detail(tmp_path: Path) -> None:
    """ADR-SC-007: 差分詳細からコメントを保存して再表示できることを検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )
    block_id = _first_diff_block_id(detail_response.text)

    comment_response = _asgi_request(
        app,
        "POST",
        "/comments",
        data={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
            "page_path": "example/index.html",
            "diff_block_id": block_id,
            "body": "Needs review.",
        },
    )
    assert comment_response.status_code == 303

    redirect_url = urlparse(comment_response.headers["location"])
    redirected_response = _asgi_request(
        app,
        "GET",
        redirect_url.path,
        query_string=redirect_url.query,
    )

    assert redirected_response.status_code == 200
    assert '<div class="comment-list">' in redirected_response.text
    assert "Needs review." in redirected_response.text
    assert (
        '<strong>Reviewer</strong>: <span class="comment-body">Needs review.</span>'
        in redirected_response.text
    )
    document = BeautifulSoup(redirected_response.text, "html.parser")
    assert document.select("[data-diff-comment-region][hidden] .comment-list")
    assert document.select(".comment-form[hidden]")
    assert document.select(".diff-comment-badge")[0].get_text(strip=True) == "1"


@pytest.mark.scenario("ADR-SC-039")
def test_adr_sc_039_edits_deletes_comment_and_preserves_return_state(
    tmp_path: Path,
) -> None:
    """ADR-SC-039: 両画面の編集・削除と復帰状態、件数更新を検証する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    base_params = {
        "page_path": "example/index.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
    }
    detail_response = _asgi_request(app, "GET", "/page", params=base_params)
    block_id = _first_diff_block_id(detail_response.text)
    repository = CommentRepository(db_path)
    target = repository.add_comment(
        "example/index.html",
        block_id,
        "Original comment",
        author="Original author",
    )
    resolved = repository.resolve_comment(target.id)
    untouched = repository.add_comment(
        "example/index.html",
        "unrelated-diff-block",
        "Untouched comment",
        author="Another author",
    )
    mutation_data = {
        **base_params,
        "diff_block_id": block_id,
        "display_mode": "unified",
        "review_info": "visible",
        "heading_anchor_detection": "on",
        "link_attribute_detection": "off",
        "status_filter_applied": "1",
        "selected_statuses": "modified,added",
        "return_fragment": "diff-target-1",
    }

    edit_response = _asgi_request(
        app,
        "POST",
        f"/comments/{target.id}/edit",
        data={
            **mutation_data,
            "body": "  <script>alert('safe')</script> edited  ",
        },
    )

    assert edit_response.status_code == 303
    edit_location = urlparse(edit_response.headers["location"])
    edit_query = parse_qs(edit_location.query)
    assert edit_location.path == "/page"
    assert edit_location.fragment == "diff-target-1"
    assert edit_query["display_mode"] == ["unified"]
    assert edit_query["review_info"] == ["visible"]
    assert edit_query["heading_anchor_detection"] == ["on"]
    assert edit_query["link_attribute_detection"] == ["off"]
    assert set(edit_query["status"]) == {"modified", "added"}
    updated = repository.get_comment(target.id)
    assert updated.body == "<script>alert('safe')</script> edited"
    assert updated.updated_at > resolved.updated_at
    assert updated.created_at == target.created_at
    assert updated.page_path == target.page_path
    assert updated.diff_block_id == target.diff_block_id
    assert updated.author == target.author
    assert updated.status == "resolved"
    assert repository.get_comment(untouched.id) == untouched

    edited_page = _asgi_request(
        app,
        "GET",
        edit_location.path,
        query_string=edit_location.query,
    )
    assert (
        "&lt;script&gt;alert(&#39;safe&#39;)&lt;/script&gt; edited" in edited_page.text
    )
    assert f'action="/comments/{target.id}/edit"' in edited_page.text
    assert f'action="/comments/{target.id}/delete"' in edited_page.text
    assert updated.created_at in edited_page.text
    assert updated.updated_at in edited_page.text

    delete_response = _asgi_request(
        app,
        "POST",
        f"/comments/{target.id}/delete",
        data={**mutation_data, "return_view": "original_compare"},
    )

    assert delete_response.status_code == 303
    delete_location = urlparse(delete_response.headers["location"])
    delete_query = parse_qs(delete_location.query)
    assert delete_location.path == "/page/original-compare"
    assert delete_location.fragment == "diff-target-1"
    assert delete_query["display_mode"] == ["unified"]
    assert delete_query["review_info"] == ["visible"]
    assert delete_query["heading_anchor_detection"] == ["on"]
    assert delete_query["link_attribute_detection"] == ["off"]
    assert set(delete_query["status"]) == {"modified", "added"}
    assert repository.list_comments("example/index.html") == (untouched,)
    original_page = _asgi_request(
        app,
        "GET",
        delete_location.path,
        query_string=delete_location.query,
    )
    assert original_page.status_code == 200
    assert "0 comments" in original_page.text
    assert "Original comment" not in original_page.text


@pytest.mark.scenario("ADR-SC-039")
def test_adr_sc_039_rejects_invalid_comment_mutations(tmp_path: Path) -> None:
    """ADR-SC-039: 空本文、不明ID、紐付け不一致を4xxで安全に拒否する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )
    block_id = _first_diff_block_id(detail_response.text)
    repository = CommentRepository(db_path)
    comment = repository.add_comment(
        "example/index.html",
        block_id,
        "Keep unchanged",
        author="Reviewer",
    )
    valid_data = {
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
        "page_path": "example/index.html",
        "diff_block_id": block_id,
        "return_fragment": "diff-target-1",
    }

    blank_response = _asgi_request(
        app,
        "POST",
        f"/comments/{comment.id}/edit",
        data={**valid_data, "body": "  \n "},
    )
    missing_response = _asgi_request(
        app,
        "POST",
        "/comments/999999/edit",
        data={**valid_data, "body": "Missing"},
    )
    mismatch_response = _asgi_request(
        app,
        "POST",
        f"/comments/{comment.id}/delete",
        data={**valid_data, "diff_block_id": "different-block"},
    )
    malformed_response = _asgi_request(
        app,
        "POST",
        f"/comments/{comment.id}/delete",
        data={key: value for key, value in valid_data.items() if key != "page_path"},
    )
    invalid_id_response = _asgi_request(
        app,
        "POST",
        "/comments/not-a-number/edit",
        data={**valid_data, "body": "Invalid"},
    )

    assert blank_response.status_code == 400
    assert missing_response.status_code == 404
    assert mismatch_response.status_code == 409
    assert malformed_response.status_code == 400
    assert invalid_id_response.status_code == 422
    assert repository.get_comment(comment.id) == comment


@pytest.mark.scenario("ADR-SC-042")
def test_adr_sc_042_updates_comment_status_and_preserves_return_state(
    tmp_path: Path,
) -> None:
    """ADR-SC-042: 両画面の状態表示と操作後の復帰条件を維持する。"""
    old_site, new_site = _write_original_navigation_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    base_params = {
        "page_path": "example/index.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
    }
    detail_response = _asgi_request(app, "GET", "/page", params=base_params)
    block_id = _first_diff_block_id(detail_response.text)
    repository = CommentRepository(db_path)
    target = repository.add_comment(
        "example/index.html",
        block_id,
        "Change only my status",
        author="Original author",
    )
    untouched = repository.add_comment(
        "example/index.html",
        block_id,
        "Keep this comment open",
        author="Another author",
    )
    mutation_data = {
        **base_params,
        "diff_block_id": block_id,
        "display_mode": "unified",
        "review_info": "visible",
        "heading_anchor_detection": "on",
        "link_attribute_detection": "off",
        "status_filter_applied": "1",
        "selected_statuses": "modified,added",
        "return_fragment": "diff-target-1",
    }

    open_page_response = _asgi_request(app, "GET", "/page", params=base_params)
    open_page = BeautifulSoup(open_page_response.text, "lxml")
    open_card = open_page.select_one(f'[data-comment-id="{target.id}"]')

    assert open_card is not None
    assert open_card.get("data-comment-status") == "open"
    open_status_label = open_card.select_one(
        '.comment-status[data-comment-status="open"]'
    )
    assert open_status_label is not None
    assert open_status_label.get_text(strip=True) == "未解決（open）"
    open_status_form = open_card.select_one(
        f'form[action="/comments/{target.id}/status"]'
    )
    assert open_status_form is not None
    assert open_status_form.select_one('input[name="status"][value="resolved"]')
    open_status_button = open_status_form.find("button")
    assert open_status_button is not None
    assert open_status_button.get_text(strip=True) == "解決済みにする"
    assert "2 comments" in open_page_response.text

    resolve_response = _asgi_request(
        app,
        "POST",
        f"/comments/{target.id}/status",
        data={**mutation_data, "status": "resolved"},
    )

    assert resolve_response.status_code == 303
    resolve_location = urlparse(resolve_response.headers["location"])
    resolve_query = parse_qs(resolve_location.query)
    assert resolve_location.path == "/page"
    assert resolve_location.fragment == "diff-target-1"
    assert resolve_query["page_path"] == ["example/index.html"]
    assert resolve_query["display_mode"] == ["unified"]
    assert resolve_query["review_info"] == ["visible"]
    assert resolve_query["heading_anchor_detection"] == ["on"]
    assert resolve_query["link_attribute_detection"] == ["off"]
    assert set(resolve_query["status"]) == {"modified", "added"}
    resolved = repository.get_comment(target.id)
    assert resolved.status == "resolved"
    assert resolved.updated_at > target.updated_at
    assert (
        resolved.id,
        resolved.page_path,
        resolved.diff_block_id,
        resolved.author,
        resolved.body,
        resolved.created_at,
    ) == (
        target.id,
        target.page_path,
        target.diff_block_id,
        target.author,
        target.body,
        target.created_at,
    )
    assert repository.get_comment(untouched.id) == untouched
    assert len(repository.list_comments("example/index.html", block_id)) == 2

    resolved_original_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        query_string=resolve_location.query,
    )
    resolved_original = BeautifulSoup(resolved_original_response.text, "lxml")
    resolved_template = resolved_original.select_one(
        f'[data-original-comment-template][data-original-diff-id="{block_id}"]'
    )
    assert resolved_template is not None
    resolved_card = BeautifulSoup(
        resolved_template.decode_contents(), "lxml"
    ).select_one(f'[data-comment-id="{target.id}"]')

    assert resolved_card is not None
    assert resolved_card.get("data-comment-status") == "resolved"
    resolved_status_label = resolved_card.select_one(
        '.comment-status[data-comment-status="resolved"]'
    )
    assert resolved_status_label is not None
    assert resolved_status_label.get_text(strip=True) == "解決済み（resolved）"
    resolved_status_form = resolved_card.select_one(
        f'form[action="/comments/{target.id}/status"]'
    )
    assert resolved_status_form is not None
    assert resolved_status_form.select_one('input[name="status"][value="open"]')
    resolved_status_button = resolved_status_form.find("button")
    assert resolved_status_button is not None
    assert resolved_status_button.get_text(strip=True) == "未解決へ戻す"
    resolved_comment_count = resolved_original.select_one(
        "span[data-original-comment-count]"
    )
    assert resolved_comment_count is not None
    assert resolved_comment_count.get_text(strip=True) == "0"
    assert resolved_template.get("data-original-comment-count") == "2"

    reopen_response = _asgi_request(
        app,
        "POST",
        f"/comments/{target.id}/status",
        data={
            **mutation_data,
            "status": "open",
            "return_view": "original_compare",
        },
    )

    assert reopen_response.status_code == 303
    reopen_location = urlparse(reopen_response.headers["location"])
    reopen_query = parse_qs(reopen_location.query)
    assert reopen_location.path == "/page/original-compare"
    assert reopen_location.fragment == "diff-target-1"
    assert reopen_query["page_path"] == ["example/index.html"]
    assert reopen_query["display_mode"] == ["unified"]
    assert reopen_query["review_info"] == ["visible"]
    assert reopen_query["heading_anchor_detection"] == ["on"]
    assert reopen_query["link_attribute_detection"] == ["off"]
    assert set(reopen_query["status"]) == {"modified", "added"}
    reopened = repository.get_comment(target.id)
    assert reopened.status == "open"
    assert reopened.updated_at > resolved.updated_at
    assert (
        reopened.id,
        reopened.page_path,
        reopened.diff_block_id,
        reopened.author,
        reopened.body,
        reopened.created_at,
    ) == (
        target.id,
        target.page_path,
        target.diff_block_id,
        target.author,
        target.body,
        target.created_at,
    )
    assert repository.get_comment(untouched.id) == untouched
    assert len(repository.list_comments("example/index.html", block_id)) == 2

    reopened_original_response = _asgi_request(
        app,
        "GET",
        reopen_location.path,
        query_string=reopen_location.query,
    )
    reopened_original = BeautifulSoup(reopened_original_response.text, "lxml")
    reopened_template = reopened_original.select_one(
        f'[data-original-comment-template][data-original-diff-id="{block_id}"]'
    )
    assert reopened_template is not None
    reopened_card = BeautifulSoup(
        reopened_template.decode_contents(), "lxml"
    ).select_one(f'[data-comment-id="{target.id}"]')
    assert reopened_card is not None
    assert reopened_card.get("data-comment-status") == "open"
    reopened_status_label = reopened_card.select_one(
        '.comment-status[data-comment-status="open"]'
    )
    assert reopened_status_label is not None
    assert reopened_status_label.get_text(strip=True) == "未解決（open）"
    reopened_comment_count = reopened_original.select_one(
        "span[data-original-comment-count]"
    )
    assert reopened_comment_count is not None
    assert reopened_comment_count.get_text(strip=True) == "0"
    assert reopened_template.get("data-original-comment-count") == "2"


@pytest.mark.scenario("ADR-SC-042")
def test_adr_sc_042_rejects_invalid_comment_status_mutations(
    tmp_path: Path,
) -> None:
    """ADR-SC-042: 不正状態、不明ID、紐付け不一致を安全に拒否する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )
    block_id = _first_diff_block_id(detail_response.text)
    repository = CommentRepository(db_path)
    comment = repository.add_comment(
        "example/index.html",
        block_id,
        "Keep unchanged",
        author="Reviewer",
    )
    valid_data = {
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
        "page_path": "example/index.html",
        "diff_block_id": block_id,
        "return_fragment": "diff-target-1",
    }

    invalid_status_response = _asgi_request(
        app,
        "POST",
        f"/comments/{comment.id}/status",
        data={**valid_data, "status": "closed"},
    )
    missing_status_response = _asgi_request(
        app,
        "POST",
        f"/comments/{comment.id}/status",
        data=valid_data,
    )
    missing_comment_response = _asgi_request(
        app,
        "POST",
        "/comments/999999/status",
        data={**valid_data, "status": "resolved"},
    )
    mismatch_response = _asgi_request(
        app,
        "POST",
        f"/comments/{comment.id}/status",
        data={
            **valid_data,
            "diff_block_id": "different-block",
            "status": "resolved",
        },
    )
    malformed_response = _asgi_request(
        app,
        "POST",
        f"/comments/{comment.id}/status",
        data={
            key: value
            for key, value in {**valid_data, "status": "resolved"}.items()
            if key != "page_path"
        },
    )
    invalid_id_response = _asgi_request(
        app,
        "POST",
        "/comments/not-a-number/status",
        data={**valid_data, "status": "resolved"},
    )

    assert invalid_status_response.status_code == 400
    assert missing_status_response.status_code == 400
    assert missing_comment_response.status_code == 404
    assert mismatch_response.status_code == 409
    assert malformed_response.status_code == 400
    assert invalid_id_response.status_code == 422
    assert repository.get_comment(comment.id) == comment


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize(
    "entry",
    ["initial", "query", "job", "git_initial", "revisions_initial", "revisions_empty"],
)
def test_adr_sc_048_reuses_results_after_licenses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """ADR-SC-048: 起動時・従来URL・ジョブの結果と表示条件を再比較せず再利用する。

    Args:
        tmp_path: 比較用HTMLとDBの保存先。
        monkeypatch: 復帰時に重い処理の再実行を検出するfixture。
        entry: 最初の結果を作成する比較方法と入口。
    """
    initial: dict[str, Any] = {"initial_db_path": tmp_path / "review.sqlite3"}
    params = {
        "db_path": str(tmp_path / "review.sqlite3"),
        "user": "First reviewer",
        "status_filter_applied": "1",
        "status": "modified",
        "display_mode": "unified",
        "review_info": "visible",
    }
    store = ComparisonSessionStore()
    if entry in {"initial", "query", "job"}:
        old_site, new_site = _write_review_sites(tmp_path)
        if entry == "initial":
            initial.update(initial_old_site=old_site, initial_new_site=new_site)
        else:
            params.update(old_site=str(old_site), new_site=str(new_site))
    else:
        snapshot = _git_review_snapshot(tmp_path)
        session = store.create(
            snapshot,
            source_file=tmp_path / "guide.adoc",
            relative_html_paths=() if entry == "revisions_empty" else ("guide.html",),
            mode="git_asciidoc" if entry == "git_initial" else "git_revisions",
            before_ref="before",
            after_ref="after",
            before_commit="a" * 40,
            after_commit="b" * 40,
        )

        def prepared(*args: object) -> ComparisonSession:
            """argsで指定されたGit入力に対して変換済みセッションを返す。"""
            return session

        monkeypatch.setattr(server_module, "prepare_git_comparison", prepared)
        monkeypatch.setattr(server_module, "prepare_git_revision_comparison", prepared)
        if entry == "git_initial":
            initial["initial_adoc_file"] = tmp_path / "guide.adoc"
        else:
            initial.update(
                initial_git_repository=tmp_path,
                initial_before_ref="before",
                initial_after_ref="after",
            )
    app = create_app(comparison_store=store, **initial)
    try:
        if entry == "job":
            started = _asgi_request(
                app,
                "POST",
                "/comparison-jobs",
                data={**params, "request_id": "request-id-oss-result-0001"},
            )
            job_id = json.loads(started.text)["job_id"]
            _wait_for_comparison_job(app, job_id, {"completed"})
            params["comparison_job"] = job_id
        first = _asgi_request(app, "GET", "/", params=params)
        assert first.status_code == 200
        original = BeautifulSoup(first.text, "html.parser")
        license_link = original.select_one('a[aria-label="OSSライセンス"]')
        assert license_link is not None
        license_url = str(license_link["href"])
        # 別の結果を後から表示しても、元のタブが持つ結果IDは置き換わらない。
        second = _asgi_request(
            app,
            "GET",
            "/",
            params={**params, "user": "Second reviewer", "comparison_job": ""},
        )
        assert second.status_code == 200

        def unexpected(*args: object, **kwargs: object) -> Any:
            """args・kwargsの比較処理が復帰時に実行された場合は失敗させる。"""
            raise AssertionError("OSSから戻る際に比較を再実行した")

        for name in (
            "build_page_summaries",
            "scan_sites",
            "_blocks_from_path",
            "_diff_for_blocks",
            "prepare_git_comparison",
            "prepare_git_revision_comparison",
        ):
            monkeypatch.setattr(server_module, name, unexpected)
        for _ in range(2):
            target = urlparse(license_url)
            licenses = _asgi_request(app, "GET", target.path, query_string=target.query)
            document = BeautifulSoup(licenses.text, "html.parser")
            back = document.find("a", string="比較画面へ")
            assert back is not None
            result_url = urlparse(str(back["href"]))
            result_params = parse_qs(result_url.query)
            assert result_params["status"] == ["modified"]
            assert result_params["display_mode"] == ["unified"]
            assert result_params["review_info"] == ["visible"]
            restored = _asgi_request(app, "GET", "/", query_string=result_url.query)
            restored_document = BeautifulSoup(restored.text, "html.parser")
            assert restored.status_code == 200
            assert str(restored_document.select_one("table.page-table")) == str(
                original.select_one("table.page-table")
            )
            assert (
                restored_document.select_one(
                    'input[name="user"][value="First reviewer"]'
                )
                is not None
            )
            assert (
                "指定したリビジョン間に対象の文書変更はない。" in restored.text
                if entry == "revisions_empty"
                else "ページ一覧" in restored.text
            )
    finally:
        app.state.comparison_job_manager.close()
        store.close()


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize("view", ["/page", "/page/original-compare"])
def test_adr_sc_048_licenses_return_from_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    """ADR-SC-048: viewの詳細表示へ渡った結果IDから再比較せず一覧へ戻る。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app(
        initial_old_site=old_site,
        initial_new_site=new_site,
        initial_db_path=tmp_path / "review.sqlite3",
    )
    try:
        result = _asgi_request(app, "GET", "/")
        document = BeautifulSoup(result.text, "html.parser")
        page_link = document.find("a", string="example/index.html")
        assert page_link is not None
        target = urlparse(str(page_link["href"]))
        detail = _asgi_request(app, "GET", view, query_string=target.query)
        detail_document = BeautifulSoup(detail.text, "html.parser")
        license_link = detail_document.select_one('a[aria-label="OSSライセンス"]')
        assert license_link is not None
        target = urlparse(str(license_link["href"]))
        licenses = _asgi_request(app, "GET", target.path, query_string=target.query)
        back = BeautifulSoup(licenses.text, "html.parser").find(
            "a", string="比較画面へ"
        )
        assert back is not None
        target = urlparse(str(back["href"]))

        def unexpected(state: server_module.ReviewState) -> Any:
            """stateから一覧を再生成した場合は失敗させる。"""
            raise AssertionError("一覧を再生成した")

        monkeypatch.setattr(server_module, "build_page_summaries", unexpected)
        restored = _asgi_request(app, "GET", "/", query_string=target.query)
        assert restored.status_code == 200 and "3 pages" in restored.text
    finally:
        app.state.comparison_job_manager.close()


@pytest.mark.scenario("ADR-SC-048")
def test_adr_sc_048_licenses_return_expires_without_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-048: tmp_pathの起動時比較も期限切れで再比較せず案内を表示する。"""
    now = [0.0]
    manager = server_module.ComparisonJobManager(clock=lambda: now[0])
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app(
        initial_old_site=old_site,
        initial_new_site=new_site,
        initial_db_path=tmp_path / "review.sqlite3",
        comparison_job_manager=manager,
    )
    try:
        result = _asgi_request(app, "GET", "/")
        link = BeautifulSoup(result.text, "html.parser").select_one(
            'a[aria-label="OSSライセンス"]'
        )
        assert link is not None
        target = urlparse(str(link["href"]))
        licenses = _asgi_request(app, "GET", target.path, query_string=target.query)
        back = BeautifulSoup(licenses.text, "html.parser").find(
            "a", string="比較画面へ"
        )
        assert back is not None
        target = urlparse(str(back["href"]))
        now[0] = 3600.0

        def unexpected(state: server_module.ReviewState) -> Any:
            """stateに起動時比較対象があっても再比較した場合は失敗させる。"""
            raise AssertionError("期限切れで再比較した")

        monkeypatch.setattr(server_module, "build_page_summaries", unexpected)
        restored = _asgi_request(app, "GET", "/", query_string=target.query)
        assert "この比較ジョブは存在しないか期限切れです。" in restored.text
        assert "ページ一覧" not in restored.text
    finally:
        manager.close()


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize(
    "return_to",
    [
        "",
        "https://example.org/",
        "//example.org/?restore_only=1",
        "/page?restore_only=1",
        "/?old_site=old&new_site=new",
        "/\\example.org/?restore_only=1",
    ],
)
def test_adr_sc_048_rejects_unsafe_licenses_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, return_to: str
) -> None:
    """ADR-SC-048: return_toが直接・不正な場合は起動時比較を自動開始しない。"""
    app = create_app(initial_old_site=tmp_path, initial_new_site=tmp_path)

    def unexpected(state: server_module.ReviewState) -> Any:
        """stateの起動時比較が直接アクセスから実行された場合は失敗させる。"""
        raise AssertionError("入力画面で比較を開始した")

    monkeypatch.setattr(server_module, "build_page_summaries", unexpected)
    licenses = _asgi_request(app, "GET", "/licenses", params={"return_to": return_to})
    back = BeautifulSoup(licenses.text, "html.parser").find("a", string="比較画面へ")
    assert back is not None and back["href"] == "/?restore_only=1"
    restored = _asgi_request(app, "GET", "/", params={"restore_only": "1"})
    assert restored.status_code == 200 and "ページ一覧" not in restored.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_renders_compare_form_processing_contract() -> None:
    """ADR-SC-007: 比較フォームが処理中表示用のHTML契約を持つことを検証する。"""
    app = create_app()

    response = _asgi_request(app, "GET", "/")

    assert response.status_code == 200
    assert "data-compare-form" in response.text
    assert "data-compare-button" in response.text
    assert 'data-default-label="比較"' in response.text
    assert 'data-processing-label="比較中"' in response.text
    assert "data-compare-message" in response.text
    assert 'data-processing-message="比較ジョブを開始しています。"' in response.text
    assert 'role="status"' in response.text
    assert 'aria-live="polite"' in response.text
    assert '<p class="compare-message"' in response.text
    assert "hidden></p>" in response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_compare_form_script_prevents_double_submit() -> None:
    """ADR-SC-007: 比較フォームのJSが連続submitを抑止できることを検証する。"""
    script = (server_module.PACKAGE_DIR / "static" / "app.js").read_text(
        encoding="utf-8"
    )

    assert 'document.querySelector("[data-compare-form]")' in script
    assert 'document.querySelector("[data-compare-button]")' in script
    assert "let compareSubmitting = false;" in script
    assert 'compareForm.addEventListener("submit", async (event) => {' in script
    assert "event.preventDefault();" in script
    assert "setCompareProcessing(true);" in script
    assert "compareButton.disabled = isProcessing;" in script
    assert 'formData.set("request_id", requestId);' in script
    assert "comparisonRequestIdPattern.test(parsed.requestId)" in script
    assert 'return await fetch("/comparison-jobs"' in script
    assert "body: new URLSearchParams(formData)," in script
    assert 'window.addEventListener("pageshow", () => {' in script
    assert "setCompareProcessing(false);" in script
    controls = (server_module.PACKAGE_DIR / "static" / "diff-controls.js").read_text(
        encoding="utf-8"
    )
    assert 'form.querySelector("textarea")?.focus();' in controls


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_versions_static_assets_and_seeds_request_id() -> None:
    """ADR-SC-026: request IDの初期値と内容版付きURLでの静的配信を確認する。"""
    app = create_app()
    response = _asgi_request(app, "GET", "/")
    document = BeautifulSoup(response.text, "html.parser")
    versions = server_module.TEMPLATES.env.globals["static_asset_versions"]
    request_id_input = document.find("input", attrs={"name": "request_id"})
    stylesheet = document.find("link", attrs={"rel": "stylesheet"})
    script = document.select_one('script[src*="/app.js?"]')
    i18n_script = document.select_one('script[src*="/i18n.js?"]')

    assert response.status_code == 200
    assert request_id_input is not None
    assert re.fullmatch(
        r"[A-Za-z0-9_-]{16,128}",
        str(request_id_input.get("value", "")),
    )
    assert stylesheet is not None
    assert (
        stylesheet.get("href")
        == f"http://testserver/static/app.css?v={versions['app.css']}"
    )
    assert script is not None
    assert i18n_script is not None
    assert (
        i18n_script.get("src")
        == f"http://testserver/static/i18n.js?v={versions['i18n.js']}"
    )
    assert (
        script.get("src") == f"http://testserver/static/app.js?v={versions['app.js']}"
    )

    for filename in ("app.css", "i18n.js", "app.js"):
        asset_response = _asgi_request(
            app, "GET", f"/static/{filename}", params={"v": versions[filename]}
        )
        assert asset_response.status_code == 200
        assert (
            asset_response.body
            == (server_module.PACKAGE_DIR / "static" / filename).read_bytes()
        )


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_redirects_html_form_start_and_error_without_json(
    tmp_path: Path,
) -> None:
    """ADR-SC-026: 通常フォームは進捗またはHTMLエラー画面へ遷移する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app()
    initial = _asgi_request(app, "GET", "/")
    document = BeautifulSoup(initial.text, "html.parser")
    request_id_input = document.find("input", attrs={"name": "request_id"})
    assert request_id_input is not None
    request_id = str(request_id_input.get("value", ""))
    data = {
        "comparison_mode": "generated_sites",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(tmp_path / "review.sqlite3"),
        "user": "Reviewer",
        "request_id": request_id,
    }

    started = _asgi_request(
        app,
        "POST",
        "/comparison-jobs",
        data=data,
        accept="text/html,application/xhtml+xml",
    )
    assert started.status_code == 303
    assert started.headers["location"].startswith("/comparison-jobs/")

    invalid_data = {**data, "request_id": "invalid!"}
    rejected = _asgi_request(
        app,
        "POST",
        "/comparison-jobs",
        data=invalid_data,
        accept="text/html,application/xhtml+xml",
    )
    assert rejected.status_code == 303
    retry_url = urlparse(rejected.headers["location"])
    retry = _asgi_request(
        app,
        "GET",
        retry_url.path,
        query_string=retry_url.query,
    )
    assert retry.status_code == 200
    assert retry.headers["content-type"].startswith("text/html")
    assert "request IDの形式が不正である。" in retry.text
    assert str(old_site) in retry.text
    assert not retry.text.lstrip().startswith("{")

    api_rejected = _asgi_request(
        app,
        "POST",
        "/comparison-jobs",
        data=invalid_data,
        accept="application/json",
    )
    assert api_rejected.status_code == 400
    assert json.loads(api_rejected.text) == {"error": "request IDの形式が不正である。"}


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_starts_generated_site_job_idempotently_and_restores_result(
    tmp_path: Path,
) -> None:
    """ADR-SC-026: 同じrequest IDを再送して同じジョブと保存済み結果を返す。"""
    old_site, new_site = _write_review_sites(tmp_path)
    app = create_app()
    data = {
        "comparison_mode": "generated_sites",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(tmp_path / "review.sqlite3"),
        "user": "Reviewer",
        "display_mode": "unified",
        "request_id": "request-id-server-000000001",
    }

    first = _asgi_request(app, "POST", "/comparison-jobs", data=data)
    duplicate = _asgi_request(app, "POST", "/comparison-jobs", data=data)
    first_payload = json.loads(first.text)
    duplicate_payload = json.loads(duplicate.text)

    assert first.status_code == 202
    assert duplicate.status_code == 200
    assert first_payload["created"] is True
    assert duplicate_payload["created"] is False
    assert duplicate_payload["job_id"] == first_payload["job_id"]
    assert duplicate_payload["progress_url"] == first_payload["progress_url"]

    completed = _wait_for_comparison_job(
        app,
        first_payload["job_id"],
        {"completed"},
    )
    assert completed["step_number"] == 4
    assert completed["step_name"] == "結果準備"
    result_query = parse_qs(urlparse(completed["result_url"]).query)
    assert result_query == {
        "comparison_job": [first_payload["job_id"]],
        "display_mode": ["unified"],
    }

    result_url = urlparse(completed["result_url"])
    result = _asgi_request(
        app,
        "GET",
        result_url.path,
        query_string=result_url.query,
    )
    assert result.status_code == 200
    assert "example/index.html" in result.text
    assert "3 pages" in result.text
    assert 'name="display_mode" value="unified"' in result.text


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_renders_reloadable_progress_and_cancels_job(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """ADR-SC-026: 進捗URLの再読込と明示中止が同じジョブ状態を参照する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    runner_started = threading.Event()

    def wait_for_cancel(
        context: server_module.ComparisonJobContext,
        initial_state: server_module.ReviewState,
        session_store: ComparisonSessionStore,
        *,
        display_mode: server_module.DiffDisplayMode,
    ) -> server_module.ComparisonJobResult:
        """中止されるまで固定工程を維持する比較runnerである。

        Args:
            context: テスト対象ジョブのcontext。
            initial_state: 比較開始時の入力状態。
            session_store: 比較セッションストア。
            display_mode: 比較完了後に維持する表示モード。

        Returns:
            中止されなかった場合の固定結果。
        """
        del initial_state, session_store, display_mode
        context.begin_step(1, total_units=3)
        context.advance()
        runner_started.set()
        while True:
            context.raise_if_cancelled()
            time.sleep(0.005)

    monkeypatch.setattr(server_module, "_run_comparison_job", wait_for_cancel)
    app = create_app()
    started = _asgi_request(
        app,
        "POST",
        "/comparison-jobs",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
            "request_id": "request-id-server-000000002",
        },
    )
    payload = json.loads(started.text)
    assert started.status_code == 202
    assert runner_started.wait(timeout=2)

    first_progress = _asgi_request(app, "GET", payload["progress_url"])
    reloaded_progress = _asgi_request(app, "GET", payload["progress_url"])
    state = _asgi_request(
        app,
        "GET",
        f"/api/comparison-jobs/{payload['job_id']}",
    )
    state_payload = json.loads(state.text)

    assert first_progress.status_code == 200
    assert reloaded_progress.status_code == 200
    assert 'data-screen-id="ADR-UI-005"' in first_progress.text
    assert 'aria-busy="true"' in first_progress.text
    assert 'aria-live="polite"' in first_progress.text
    assert "比較を中止" in first_progress.text
    assert state_payload["job_id"] == payload["job_id"]
    assert state_payload["completed_units"] == 1
    assert state_payload["total_units"] == 3

    cancel = _asgi_request(
        app,
        "POST",
        f"/api/comparison-jobs/{payload['job_id']}/cancel",
    )
    assert cancel.status_code == 200
    cancelled = _wait_for_comparison_job(
        app,
        payload["job_id"],
        {"cancelled"},
    )
    assert cancelled["cancel_requested"] is True
    assert cancelled["error"] == "比較を中止した。"


@pytest.mark.scenario("ADR-SC-026")
def test_adr_sc_026_reports_failed_stage_and_restores_retry_inputs(
    tmp_path: Path,
) -> None:
    """ADR-SC-026: 失敗工程を保持し、再実行せず入力値を復元する。"""
    old_site = tmp_path / "missing-old"
    new_site = tmp_path / "missing-new"
    app = create_app()
    started = _asgi_request(
        app,
        "POST",
        "/comparison-jobs",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
            "request_id": "request-id-server-000000003",
        },
    )
    payload = json.loads(started.text)
    failed = _wait_for_comparison_job(app, payload["job_id"], {"failed"})

    assert failed["step_number"] == 2
    assert failed["step_name"] == "比較対象ページの確認"
    assert failed["error"] == "比較対象ページを確認できなかった。"
    assert failed["failure"]["comparison_side"] == "old"
    assert failed["failure"]["comparison_side_label"] == "変更前"
    assert "missing-old" not in failed["error"]
    retry_url = urlparse(failed["retry_url"])
    retry_query = parse_qs(retry_url.query)
    retry_error = retry_query["comparison_error"][0]
    assert failed["failure"]["error_id"] in retry_error
    assert "missing-old" not in retry_error
    retry = _asgi_request(
        app,
        "GET",
        retry_url.path,
        query_string=retry_url.query,
    )
    assert retry.status_code == 200
    assert str(old_site) in retry.text
    assert str(new_site) in retry.text
    assert "この比較ジョブ" not in retry.text


@pytest.mark.scenario("ADR-SC-038")
@pytest.mark.parametrize(
    ("failure_phase", "expected_summary", "expected_operation", "expected_side"),
    (
        (
            "html_extraction",
            "ページの本文を抽出できなかった。",
            "HTML本文の抽出",
            "new",
        ),
        (
            "image_inspection",
            "ページから参照される画像を確認できなかった。",
            "HTML・参照画像の事前確認",
            None,
        ),
        (
            "diff_calculation",
            "ページの差分を計算できなかった。",
            "本文ブロックの差分計算",
            None,
        ),
        (
            "comment_database",
            "コメントDBを読み取れなかった。",
            "コメントDBの準備",
            None,
        ),
    ),
)
def test_adr_sc_038_classifies_comparison_operation_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_phase: str,
    expected_summary: str,
    expected_operation: str,
    expected_side: str | None,
) -> None:
    """ADR-SC-038: ページ比較の既知処理を固定した安全な失敗情報へ分類する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    private_message = f"private failure at {tmp_path / 'secret-input.html'}"

    def fail_operation(*args: object, **kwargs: object) -> object:
        """対象処理で機密文字列を含む例外を発生させる。

        Args:
            args: 差し替え対象へ渡された位置引数。
            kwargs: 差し替え対象へ渡されたキーワード引数。

        Returns:
            この関数は常に失敗するため戻らない。
        """
        raise RuntimeError(private_message)

    patch_targets = {
        "html_extraction": "extract_blocks",
        "image_inspection": "compare_page_fingerprints",
        "diff_calculation": "_diff_for_blocks",
    }
    if failure_phase == "comment_database":
        monkeypatch.setattr(
            server_module.CommentRepository,
            "initialize",
            fail_operation,
        )
    else:
        monkeypatch.setattr(
            server_module,
            patch_targets[failure_phase],
            fail_operation,
        )

    app = create_app()
    started = _asgi_request(
        app,
        "POST",
        "/comparison-jobs",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
            "request_id": f"request-id-{failure_phase}-0001",
        },
    )
    payload = json.loads(started.text)
    failed = _wait_for_comparison_job(app, payload["job_id"], {"failed"})
    failure = failed["failure"]

    assert failed["error"] == expected_summary
    assert failure["summary"] == expected_summary
    assert failure["operation"] == expected_operation
    assert failure["comparison_side"] == expected_side
    assert re.fullmatch(r"ERR-[0-9a-f]{12}", failure["error_id"])
    assert private_message not in json.dumps(failed, ensure_ascii=False)
    if failure_phase == "comment_database":
        assert failure["target_page"] is None
    else:
        assert failure["target_page"] == "example/added.html"


@pytest.mark.scenario("ADR-SC-038")
def test_adr_sc_038_returns_safe_failure_and_retry_summary(tmp_path: Path) -> None:
    """ADR-SC-038: ファイルI/O失敗を安全に返し、入力復帰へ概要を維持する。"""
    old_site = tmp_path / "private-old-site"
    new_site = tmp_path / "private-new-site"
    app = create_app()
    started = _asgi_request(
        app,
        "POST",
        "/comparison-jobs",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "private-review.sqlite3"),
            "user": "Reviewer",
            "request_id": "request-id-safe-failure-0001",
        },
    )
    payload = json.loads(started.text)
    failed = _wait_for_comparison_job(app, payload["job_id"], {"failed"})
    failure = failed["failure"]

    assert failure == {
        "summary": "比較対象ページを確認できなかった。",
        "step_name": "比較対象ページの確認",
        "target_page": None,
        "comparison_side": "old",
        "comparison_side_label": "変更前",
        "operation": "比較フォルダーの確認",
        "cause": "比較フォルダーが見つからないか、内容を読み取れなかった。",
        "action": "変更前・変更後のサイトを再生成し、フォルダーを変更せずに再実行する。",
        "error_id": failure["error_id"],
    }
    assert re.fullmatch(r"ERR-[0-9a-f]{12}", failure["error_id"])
    exposed_failure = json.dumps(
        {"error": failed["error"], "failure": failure},
        ensure_ascii=False,
    )
    assert str(tmp_path) not in exposed_failure
    assert "FileNotFoundError" not in exposed_failure
    assert "Traceback" not in exposed_failure

    retry_url = urlparse(failed["retry_url"])
    retry_error = parse_qs(retry_url.query)["comparison_error"][0]
    assert failure["summary"] in retry_error
    assert failure["error_id"] in retry_error
    assert str(tmp_path) not in retry_error
    retry = _asgi_request(
        app,
        "GET",
        retry_url.path,
        query_string=retry_url.query,
    )
    assert retry.status_code == 200
    assert failure["summary"] in retry.text
    assert failure["error_id"] in retry.text
    assert "比較進捗" not in retry.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_returns_selected_folder_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-007: フォルダー選択APIが選択パスを返せることを検証する。"""
    monkeypatch.setattr(
        server_module,
        "_select_folder",
        lambda: server_module._FolderSelectionResult("/tmp/selected-site"),
    )
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/api/select-folder",
        params={"target": "old_site"},
    )
    payload = json.loads(response.text)

    assert response.status_code == 200
    assert payload == {
        "target": "old_site",
        "path": "/tmp/selected-site",
        "message": "",
    }


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_returns_message_when_folder_dialog_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-007: フォルダー選択不可時に手入力案内を返せることを検証する。"""
    monkeypatch.setattr(
        server_module,
        "_select_folder",
        lambda: server_module._FolderSelectionResult(
            "",
            server_module.FOLDER_SELECTION_UNAVAILABLE_MESSAGE,
        ),
    )
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/api/select-folder",
        params={"target": "new_site"},
    )
    payload = json.loads(response.text)

    assert response.status_code == 200
    assert payload["target"] == "new_site"
    assert payload["path"] == ""
    assert "パスを直接入力してください" in payload["message"]


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_returns_no_message_when_folder_dialog_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-007: フォルダー選択キャンセル時にエラー文言を返さないことを検証する。"""
    monkeypatch.setattr(
        server_module,
        "_select_folder",
        lambda: server_module._FolderSelectionResult(""),
    )
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/api/select-folder",
        params={"target": "old_site"},
    )
    payload = json.loads(response.text)

    assert response.status_code == 200
    assert payload == {
        "target": "old_site",
        "path": "",
        "message": "",
    }


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_selects_folder_with_osascript_on_macos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-007: macOSではosascriptでフォルダー選択できることを検証する。"""
    calls: list[dict[str, Any]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """subprocess.run呼び出しを記録して選択済みパスを返す。

        Args:
            args: subprocess.runへ渡された位置引数。
            kwargs: subprocess.runへ渡されたキーワード引数。

        Returns:
            osascriptが成功した場合のCompletedProcess。
        """
        calls.append({"args": args, "kwargs": kwargs})
        return subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout="/tmp/selected-site\n",
            stderr="",
        )

    monkeypatch.setattr(server_module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(server_module.subprocess, "run", fake_run)

    selection = server_module._select_folder()

    assert selection.path == "/tmp/selected-site"
    assert selection.message == ""
    assert calls[0]["args"] == (["osascript", "-e", "POSIX path of (choose folder)"],)
    assert calls[0]["kwargs"]["capture_output"] is True
    assert calls[0]["kwargs"]["check"] is False
    assert calls[0]["kwargs"]["text"] is True


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_returns_empty_when_osascript_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-007: macOSフォルダー選択のキャンセル時に空パスを返すことを検証する。"""

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """キャンセルされたosascript実行結果を返す。

        Args:
            args: subprocess.runへ渡された位置引数。
            kwargs: subprocess.runへ渡されたキーワード引数。

        Returns:
            osascriptがキャンセルされた場合のCompletedProcess。
        """
        return subprocess.CompletedProcess(
            args=args,
            returncode=1,
            stdout="",
            stderr="User canceled.",
        )

    monkeypatch.setattr(server_module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(server_module.subprocess, "run", fake_run)

    selection = server_module._select_folder()

    assert selection.path == ""
    assert selection.message == ""


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_selects_folder_with_powershell_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-007: WindowsではPowerShellでフォルダー選択できることを検証する。"""
    calls: list[dict[str, Any]] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """subprocess.run呼び出しを記録してWindows選択済みパスを返す。

        Args:
            args: subprocess.runへ渡された位置引数。
            kwargs: subprocess.runへ渡されたキーワード引数。

        Returns:
            PowerShellが成功した場合のCompletedProcess。
        """
        calls.append({"args": args, "kwargs": kwargs})
        return subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout="C:\\Sites\\new-site\r\n",
            stderr="",
        )

    monkeypatch.setattr(server_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(server_module.subprocess, "run", fake_run)

    selection = server_module._select_folder()

    assert selection.path == "C:\\Sites\\new-site"
    assert selection.message == ""
    command = calls[0]["args"][0]
    assert command[:5] == [
        "powershell.exe",
        "-NoProfile",
        "-STA",
        "-WindowStyle",
        "Hidden",
    ]
    assert command[5] == "-Command"
    assert "System.Windows.Forms.FolderBrowserDialog" in command[6]
    assert calls[0]["kwargs"]["capture_output"] is True
    assert calls[0]["kwargs"]["check"] is False
    assert calls[0]["kwargs"]["text"] is True
    assert calls[0]["kwargs"]["encoding"] == "utf-8"
    assert calls[0]["kwargs"]["errors"] == "replace"


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_returns_empty_when_windows_folder_dialog_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-007: Windowsフォルダー選択のキャンセル時に空パスを返すことを検証する。"""

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """キャンセルされたPowerShell実行結果を返す。

        Args:
            args: subprocess.runへ渡された位置引数。
            kwargs: subprocess.runへ渡されたキーワード引数。

        Returns:
            PowerShellでキャンセルされた場合のCompletedProcess。
        """
        return subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout="",
            stderr="",
        )

    monkeypatch.setattr(server_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(server_module.subprocess, "run", fake_run)

    selection = server_module._select_folder()

    assert selection.path == ""
    assert selection.message == ""


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_returns_message_when_windows_folder_dialog_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-007: Windowsフォルダー選択失敗時に手入力案内を返すことを検証する。"""

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """失敗したPowerShell実行結果を返す。

        Args:
            args: subprocess.runへ渡された位置引数。
            kwargs: subprocess.runへ渡されたキーワード引数。

        Returns:
            PowerShellが失敗した場合のCompletedProcess。
        """
        return subprocess.CompletedProcess(
            args=args,
            returncode=1,
            stdout="",
            stderr="Add-Type failed.",
        )

    monkeypatch.setattr(server_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(server_module.subprocess, "run", fake_run)

    selection = server_module._select_folder()

    assert selection.path == ""
    assert "パスを直接入力してください" in selection.message


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_does_not_open_tkinter_folder_dialog_outside_main_thread_on_linux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-007: Linuxのメインスレッド外ではtkinterを開かないことを検証する。"""
    monkeypatch.setattr(server_module.platform, "system", lambda: "Linux")
    selected_paths: list[str] = []
    worker = threading.Thread(
        target=lambda: selected_paths.append(server_module._select_folder_path())
    )

    worker.start()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert selected_paths == [""]


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_shows_error_when_paths_are_missing(tmp_path: Path) -> None:
    """ADR-SC-007: 比較実行時にold/new未入力エラーを表示できることを検証する。"""
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/",
        params={
            "old_site": "",
            "new_site": "",
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    assert "old-siteとnew-siteを指定してください。" in response.text
    assert '<p class="compare-message"' in response.text
    assert "hidden></p>" in response.text


@pytest.mark.scenario("ADR-SC-007")
def test_adr_sc_007_shows_error_when_no_html_files_exist(tmp_path: Path) -> None:
    """ADR-SC-007: 比較対象HTMLがない場合にエラーを表示できることを検証する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    old_site.mkdir()
    new_site.mkdir()
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/",
        params={
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    assert "HTMLファイルが見つかりません。" in response.text
    assert '<p class="compare-message"' in response.text
    assert "hidden></p>" in response.text


@pytest.mark.scenario("ADR-SC-009")
def test_adr_sc_009_skips_block_extraction_for_identical_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-009: HTMLと画像が同一ならページ一覧で本文抽出を呼ばない。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    html = _html("Same paragraph")
    (old_site / "example" / "index.html").write_text(html, encoding="utf-8")
    (new_site / "example" / "index.html").write_text(html, encoding="utf-8")

    def fail_if_extracted(*args: object, **kwargs: object) -> tuple[object, ...]:
        """早期一致ページで本文抽出された場合にテストを失敗させる。"""
        raise AssertionError(f"本文抽出が呼ばれた: {args}, {kwargs}")

    monkeypatch.setattr(server_module, "_blocks_from_path", fail_if_extracted)
    summaries = server_module.build_page_summaries(
        server_module.ReviewState(
            old_site=old_site,
            new_site=new_site,
            db_path=tmp_path / "review.sqlite3",
            user="Reviewer",
        )
    )

    assert len(summaries) == 1
    assert summaries[0].status == "unchanged"
    assert summaries[0].diff_count == 0


@pytest.mark.scenario("ADR-SC-009")
def test_adr_sc_009_detects_inline_image_binary_change_and_renders_dependency(
    tmp_path: Path,
) -> None:
    """ADR-SC-009: インライン画像だけの変更を検出し参照メタデータを表示する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example" / "_images").mkdir(parents=True)
    (new_site / "example" / "_images").mkdir(parents=True)
    html = """
    <article class="doc">
      <p>Inline <img src="_images/diagram.png" alt="Diagram"></p>
    </article>
    """
    old_image = old_site / "example" / "_images" / "diagram.png"
    new_image = new_site / "example" / "_images" / "diagram.png"
    old_image.write_bytes(b"old-inline-image")
    new_image.write_bytes(b"new-inline-image")
    (old_site / "example" / "index.html").write_text(html, encoding="utf-8")
    (new_site / "example" / "index.html").write_text(html, encoding="utf-8")
    state = server_module.ReviewState(
        old_site=old_site,
        new_site=new_site,
        db_path=tmp_path / "review.sqlite3",
        user="Reviewer",
    )

    summaries = server_module.build_page_summaries(state)
    response = _asgi_request(
        create_app(),
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )
    old_sha256, _ = server_module._image_binary_metadata(old_image)
    new_sha256, _ = server_module._image_binary_metadata(new_image)

    assert summaries[0].status == "modified"
    assert summaries[0].diff_count == 1
    assert response.status_code == 200
    assert "image-dependency-details" in response.text
    assert "参照画像ファイル" in response.text
    assert "_images/diagram.png" in response.text
    assert old_sha256 in response.text
    assert new_sha256 in response.text


@pytest.mark.scenario("ADR-SC-009")
def test_adr_sc_009_logs_fingerprint_summary(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADR-SC-009: ハッシュ判定時間と早期スキップ件数をログへ記録する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    html = _html("Same paragraph")
    (old_site / "example" / "index.html").write_text(html, encoding="utf-8")
    (new_site / "example" / "index.html").write_text(html, encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="markup_diff_review"):
        server_module.build_page_summaries(
            server_module.ReviewState(
                old_site=old_site,
                new_site=new_site,
                db_path=tmp_path / "review.sqlite3",
                user="Reviewer",
            )
        )

    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Page summaries completed" in message
        and "hash_checked=1" in message
        and "fast_skipped=1" in message
        and "hash_fallback=0" in message
        and "html_hash_ms=" in message
        and "image_hash_ms=" in message
        for message in messages
    )


@pytest.mark.scenario("ADR-SC-010")
def test_adr_sc_010_switches_comparison_mode_and_validates_input(
    tmp_path: Path,
) -> None:
    """ADR-SC-010: 入力モードを切り替え、選択モードに必要な値だけを検証する。"""
    app = create_app()

    initial = _asgi_request(app, "GET", "/")
    assert initial.status_code == 200
    assert "生成済みサイト" in initial.text
    assert "Git管理の文書" in initial.text
    assert 'value="generated_sites" checked' in initial.text

    missing_adoc = _asgi_request(
        app,
        "GET",
        "/",
        params={"comparison_mode": "git_asciidoc", "adoc_file": ""},
    )
    assert missing_adoc.status_code == 200
    assert "文書ファイルを指定してください。" in missing_adoc.text
    assert 'data-mode-panel="git_asciidoc"' in missing_adoc.text

    missing_site = _asgi_request(
        app,
        "GET",
        "/",
        params={
            "comparison_mode": "generated_sites",
            "old_site": str(tmp_path / "old"),
            "new_site": "",
        },
    )
    assert "old-siteとnew-siteを指定してください。" in missing_site.text


@pytest.mark.scenario("ADR-SC-010")
def test_adr_sc_010_compares_git_asciidoc_and_preserves_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-010: Git変換結果を既存レビューへ渡し、画面遷移でセッションを維持する。"""
    store = ComparisonSessionStore()
    snapshot = _git_review_snapshot(tmp_path)
    source = tmp_path / "repository" / "guide.adoc"
    source.parent.mkdir()
    source.write_text("= Current\n", encoding="utf-8")

    def fake_prepare(
        source_file: Path,
        session_store: ComparisonSessionStore,
    ) -> object:
        """変換済みスナップショットをセッションへ登録する。

        Args:
            source_file: 入力された文書ファイル。
            session_store: アプリケーションのセッションストア。

        Returns:
            登録済み比較セッション。
        """
        return session_store.create(
            snapshot,
            source_file=source_file,
            relative_html_path="guide.html",
            conversion_reports=(
                ConversionReport(
                    side="after",
                    side_label="現在版",
                    source_path="guide.adoc",
                    status="success",
                    diagnostics=(ConversionDiagnostic("WARN", "current warning"),),
                ),
            ),
        )

    monkeypatch.setattr(server_module, "prepare_git_comparison", fake_prepare)
    app = create_app(comparison_store=store)
    db_path = tmp_path / "review.sqlite3"

    page_list = _asgi_request(
        app,
        "GET",
        "/",
        params={
            "comparison_mode": "git_asciidoc",
            "adoc_file": str(source),
            "db_path": str(db_path),
        },
    )
    assert page_list.status_code == 200
    assert "guide.html" in page_list.text
    assert "current warning" in page_list.text
    assert str(snapshot.temporary_root) not in page_list.text
    document = BeautifulSoup(page_list.text, "html.parser")
    assert document.select("#status-count-modified")[0].get_text(strip=True) == "(1)"
    for status in ("added", "deleted", "unchanged"):
        assert (
            document.select(f"#status-count-{status}")[0].get_text(strip=True) == "(0)"
        )
    assert document.select_one("#status-count-conversion_failed") is None
    hidden = {
        str(item["name"]): str(item["value"])
        for item in document.select(".status-filter input[type=hidden]")
    }
    filtered = _asgi_request(app, "GET", "/", params={**hidden, "status": "unchanged"})
    assert filtered.status_code == 200
    assert "0 pages" in filtered.text
    assert BeautifulSoup(filtered.text, "html.parser").select_one(".page-table") is None
    session_id = next(iter(store._sessions))

    detail = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "guide.html",
            "comparison_mode": "git_asciidoc",
            "adoc_file": str(source),
            "comparison_session": session_id,
            "db_path": str(db_path),
        },
    )
    assert detail.status_code == 200
    assert f"session-{session_id}/guide.html" in detail.text
    assert str(snapshot.temporary_root) not in detail.text
    diff_block_id = _first_diff_block_id(detail.text)

    saved = _asgi_request(
        app,
        "POST",
        "/comments",
        data={
            "comparison_mode": "git_asciidoc",
            "adoc_file": str(source),
            "comparison_session": session_id,
            "db_path": str(db_path),
            "user": "Reviewer",
            "page_path": "guide.html",
            "diff_block_id": diff_block_id,
            "body": "review comment",
            "display_mode": "side-by-side",
        },
    )
    assert saved.status_code == 303
    assert f"comparison_session={session_id}" in saved.headers["location"]
    assert str(snapshot.temporary_root) not in saved.headers["location"]


@pytest.mark.scenario("ADR-SC-034")
def test_adr_sc_034_shows_degraded_conversion_notice_and_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-034: degraded時は欠落可能性と側・相対パス・severityを表示する。"""
    store = ComparisonSessionStore()
    snapshot = _git_review_snapshot(tmp_path)
    source = tmp_path / "repository" / "docs" / "guide.adoc"
    source.parent.mkdir(parents=True)
    source.write_text("= Current\n", encoding="utf-8")

    def fake_prepare(
        source_file: Path,
        session_store: ComparisonSessionStore,
    ) -> object:
        """degradedの変換レポートを持つセッションを登録する。

        Args:
            source_file: 入力された文書ファイル。
            session_store: アプリケーションのセッションストア。

        Returns:
            登録済み比較セッション。
        """
        return session_store.create(
            snapshot,
            source_file=source_file,
            relative_html_path="docs/guide.html",
            conversion_reports=(
                ConversionReport(
                    side="before",
                    side_label="HEAD版",
                    source_path="docs/guide.adoc",
                    status="degraded",
                    diagnostics=(
                        ConversionDiagnostic(
                            "ERROR",
                            "include file not found: missing-part.adoc",
                        ),
                    ),
                ),
            ),
        )

    monkeypatch.setattr(server_module, "prepare_git_comparison", fake_prepare)
    response = _asgi_request(
        create_app(comparison_store=store),
        "GET",
        "/",
        params={
            "comparison_mode": "git_asciidoc",
            "adoc_file": str(source),
            "db_path": str(tmp_path / "review.sqlite3"),
        },
    )

    assert response.status_code == 200
    assert 'class="conversion-diagnostics conversion-diagnostics-degraded"' in (
        response.text
    )
    assert 'role="alert"' in response.text
    assert "不完全な文書変換" in response.text
    assert "変換されなかった内容が差分に表示されていない可能性" in response.text
    assert "HEAD版" in response.text
    assert "docs/guide.adoc" in response.text
    assert "ERROR" in response.text
    assert "missing-part.adoc" in response.text
    assert str(snapshot.temporary_root) not in response.text


@pytest.mark.scenario("ADR-SC-010")
def test_adr_sc_010_returns_selected_asciidoc_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-010: ファイル選択APIは選択したAsciiDocパスを入力欄へ返す。"""
    monkeypatch.setattr(
        server_module,
        "_select_file",
        lambda: server_module._FolderSelectionResult("/project/docs/guide.adoc"),
    )

    response = _asgi_request(
        create_app(),
        "GET",
        "/api/select-file",
        params={"target": "adoc_file"},
    )

    assert response.status_code == 200
    assert json.loads(response.text) == {
        "target": "adoc_file",
        "path": "/project/docs/guide.adoc",
        "message": "",
    }


@pytest.mark.scenario("ADR-SC-012")
def test_adr_sc_012_compares_git_revisions_and_separates_statuses(
    tmp_path: Path,
) -> None:
    """ADR-SC-012: Git変更とHTML状態を分け、unchangedも初期表示する。"""
    store = ComparisonSessionStore()
    snapshot = _git_revision_review_snapshot(tmp_path)
    changes = (
        GitPageChange("docs/modified.adoc", "docs/modified.html", "modified"),
        GitPageChange("docs/rendered-same.adoc", "docs/rendered-same.html", "modified"),
        GitPageChange("docs/added.adoc", "docs/added.html", "added"),
        GitPageChange("docs/deleted.adoc", "docs/deleted.html", "deleted"),
    )
    session = store.create(
        snapshot,
        mode="git_revisions",
        relative_html_paths=tuple(change.html_path for change in changes),
        git_changes=changes,
        before_ref="release/v1",
        after_ref="main",
        before_commit="a" * 40,
        after_commit="b" * 40,
    )
    response = _asgi_request(
        create_app(comparison_store=store),
        "GET",
        "/",
        params={
            "comparison_mode": "git_revisions",
            "git_repository": str(snapshot.repository_root),
            "before_ref": "release/v1",
            "after_ref": "main",
            "comparison_session": session.session_id,
            "db_path": str(tmp_path / "review.sqlite3"),
        },
    )

    assert response.status_code == 200
    assert "Gitの2リビジョンを比較" in response.text
    assert "Git変更" in response.text
    assert "HTML状態" in response.text
    assert "docs/modified.html" in response.text
    assert "docs/rendered-same.html" in response.text
    assert "4 pages" in response.text
    assert "release/v1" in response.text
    assert "aaaaaaaaaaaa" in response.text
    assert str(snapshot.temporary_root) not in response.text
    document = BeautifulSoup(response.text, "html.parser")
    for status in ("added", "deleted", "modified", "unchanged"):
        assert (
            document.select(f"#status-count-{status}")[0].get_text(strip=True) == "(1)"
        )
    assert (
        document.select("#status-count-conversion_failed")[0].get_text(strip=True)
        == "(0)"
    )


@pytest.mark.scenario("ADR-SC-012")
def test_adr_sc_012_shows_empty_git_revision_result(tmp_path: Path) -> None:
    """ADR-SC-012: 対象文書変更がない場合を正常な空結果として表示する。"""
    store = ComparisonSessionStore()
    snapshot = _git_revision_review_snapshot(tmp_path, with_pages=False)
    session = store.create(
        snapshot,
        mode="git_revisions",
        relative_html_paths=(),
        before_ref="same",
        after_ref="same",
        before_commit="a" * 40,
        after_commit="a" * 40,
    )
    response = _asgi_request(
        create_app(comparison_store=store),
        "GET",
        "/",
        params={
            "comparison_mode": "git_revisions",
            "comparison_session": session.session_id,
        },
    )

    assert response.status_code == 200
    assert "指定したリビジョン間に対象の文書変更はない。" in response.text
    assert "HTMLファイルが見つかりません" not in response.text

    mismatched = _asgi_request(
        create_app(comparison_store=store),
        "GET",
        "/",
        params={
            "comparison_mode": "git_asciidoc",
            "adoc_file": str(tmp_path / "guide.adoc"),
            "comparison_session": session.session_id,
        },
    )
    assert "比較方法と比較セッションが一致しない。" in mismatched.text


@pytest.mark.scenario("ADR-SC-012")
@pytest.mark.parametrize(
    ("change_status", "missing_sides"),
    [
        ("modified", ("old", "new")),
        ("modified", ("old",)),
        ("modified", ("new",)),
        ("added", ("new",)),
        ("deleted", ("old",)),
    ],
)
@pytest.mark.parametrize(
    "route", ["list", "filter", "job", "job_filter", "detail", "original", "zip"]
)
def test_adr_sc_012_rejects_missing_revision_html_on_review_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change_status: GitChangeStatus,
    missing_sides: tuple[str, ...],
    route: str,
) -> None:
    """ADR-SC-012: 必要HTMLの片側・両側欠落を再表示や出力でエラーにする。

    Args:
        tmp_path: 比較スナップショットとコメントDBの作成先。
        monkeypatch: 保存済み結果を作る比較処理の差替え。
        change_status: modified、added、deletedのGit変更種別。
        missing_sides: 一時HTMLを失わせる比較側。
        route: 一覧・フィルター・完了結果・詳細・元画面・ZIPの要求経路。
    """
    store = ComparisonSessionStore()
    snapshot = _git_revision_review_snapshot(tmp_path)
    html_path = f"docs/{change_status}.html"
    session = store.create(
        snapshot,
        mode="git_revisions",
        relative_html_paths=(html_path,),
        git_changes=(
            GitPageChange(f"docs/{change_status}.adoc", html_path, change_status),
        ),
        before_ref="before",
        after_ref="after",
    )
    app = create_app(comparison_store=store)
    params = {
        "comparison_mode": "git_revisions",
        "comparison_session": session.session_id,
        "db_path": str(tmp_path / "review.sqlite3"),
    }
    try:
        if route in {"job", "job_filter"}:
            monkeypatch.setattr(
                server_module, "prepare_git_revision_comparison", lambda *args: session
            )
            started = _asgi_request(
                app,
                "POST",
                "/comparison-jobs",
                data={
                    **params,
                    "git_repository": str(snapshot.repository_root),
                    "before_ref": "before",
                    "after_ref": "after",
                    "request_id": "request-id-missing-html-0001",
                },
            )
            job_id = json.loads(started.text)["job_id"]
            _wait_for_comparison_job(app, job_id, {"completed"})
            params = {"comparison_job": job_id}
        for side in missing_sides:
            root = snapshot.head_root if side == "old" else snapshot.current_root
            (root / html_path).unlink()

        if route in {"filter", "job_filter"}:
            params.update({"status_filter_applied": "1", "status": "modified"})
        if route in {"list", "filter", "job", "job_filter"}:
            response = _asgi_request(app, "GET", "/", params=params)
            assert response.status_code == 200
            document = BeautifulSoup(response.text, "html.parser")
            error = document.select_one(".error")
            assert error is not None
            assert "比較用HTMLを読み取れない" in error.get_text()
            assert document.select_one(".page-table") is None
            assert "対象の文書変更はない" not in response.text
        elif route == "zip":
            response = _asgi_request(app, "POST", "/review-package", data=params)
            assert response.status_code == 404
        else:
            response = _asgi_request(
                app,
                "GET",
                "/page" if route == "detail" else "/page/original-compare",
                params={**params, "page_path": html_path},
            )
            assert response.status_code == 404
        assert "再度比較する" in response.text
        assert str(snapshot.temporary_root) not in response.text
    finally:
        app.state.comparison_job_manager.close()
        store.close()


@pytest.mark.scenario("ADR-SC-012")
@pytest.mark.parametrize("missing_side", ["old", "new"])
def test_adr_sc_012_fails_job_and_discards_session_for_missing_html(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_side: str,
) -> None:
    """ADR-SC-012: 新規比較の片側HTML欠落を失敗とし、一時結果を破棄する。

    Args:
        tmp_path: 比較スナップショットとコメントDBの作成先。
        monkeypatch: 欠落したHTMLを返す比較処理の差替え。
        missing_side: 失わせる比較元または比較先。
    """
    store = ComparisonSessionStore()
    snapshot = _git_revision_review_snapshot(tmp_path)
    missing_root = (
        snapshot.head_root if missing_side == "old" else snapshot.current_root
    )
    (missing_root / "docs/modified.html").unlink()

    def prepare_missing_html(*args: object) -> ComparisonSession:
        """片側HTMLがない新規セッションを作成する。

        Args:
            args: リポジトリ、比較元、比較先、セッションストア。

        Returns:
            検証前の欠落した比較セッション。
        """
        del args
        return store.create(
            snapshot,
            mode="git_revisions",
            relative_html_paths=("docs/modified.html",),
            git_changes=(
                GitPageChange("docs/modified.adoc", "docs/modified.html", "modified"),
            ),
        )

    monkeypatch.setattr(
        server_module, "prepare_git_revision_comparison", prepare_missing_html
    )
    app = create_app(comparison_store=store)
    try:
        started = _asgi_request(
            app,
            "POST",
            "/comparison-jobs",
            data={
                "comparison_mode": "git_revisions",
                "git_repository": str(snapshot.repository_root),
                "before_ref": "before",
                "after_ref": "after",
                "db_path": str(tmp_path / "review.sqlite3"),
                "request_id": "request-id-missing-html-0002",
            },
        )
        failed = _wait_for_comparison_job(
            app, json.loads(started.text)["job_id"], {"failed"}
        )
        assert failed["failure"]["summary"] == "比較対象のファイルを読み取れなかった。"
        assert failed["failure"]["target_page"] == "docs/modified.html"
        assert failed["failure"]["comparison_side"] == missing_side
        assert failed["result_url"] is None
        assert not store._sessions
        assert not snapshot.temporary_root.exists()
    finally:
        app.state.comparison_job_manager.close()
        store.close()


@pytest.mark.scenario("ADR-SC-012")
@pytest.mark.parametrize("missing_sides", [("old",), ("new",), ("old", "new")])
def test_adr_sc_012_rejects_html_loss_during_page_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_sides: tuple[str, ...],
) -> None:
    """ADR-SC-012: 検証後から走査完了までのHTML消失も空結果にしない。

    Args:
        tmp_path: スナップショットとDBの作成先。
        monkeypatch: 走査直前にHTMLを失わせる差替え。
        missing_sides: 走査中に失わせる比較側。
    """
    snapshot = _git_revision_review_snapshot(tmp_path)
    state = server_module.ReviewState(
        old_site=snapshot.head_root,
        new_site=snapshot.current_root,
        db_path=tmp_path / "review.sqlite3",
        user="Reviewer",
        comparison_mode="git_revisions",
        page_paths=("docs/modified.html",),
        git_changes=(
            GitPageChange("docs/modified.adoc", "docs/modified.html", "modified"),
        ),
    )
    original_scan = server_module.scan_sites

    def scan_after_loss(*args: Any, **kwargs: Any) -> Any:
        """存在確認後の走査で必要HTMLを失わせる。

        Args:
            args: サイト走査の位置引数。
            kwargs: サイト走査のキーワード引数。

        Returns:
            欠落後の実走査結果。
        """
        for side in missing_sides:
            root = snapshot.head_root if side == "old" else snapshot.current_root
            (root / "docs/modified.html").unlink()
        return original_scan(*args, **kwargs)

    monkeypatch.setattr(server_module, "scan_sites", scan_after_loss)
    with pytest.raises(OSError, match="比較用HTMLを読み取れない"):
        server_module.build_page_summaries(state)


@pytest.mark.scenario("ADR-SC-035")
def test_adr_sc_035_shows_failed_conversion_rows_without_review_links(
    tmp_path: Path,
) -> None:
    """ADR-SC-035: 失敗理由と判定不能行を表示し、レビュー導線を生成しない。"""
    store = ComparisonSessionStore()
    snapshot = _git_revision_review_snapshot(tmp_path)
    changes = (
        GitPageChange("docs/modified.adoc", "docs/modified.html", "modified"),
        GitPageChange("docs/added.adoc", "docs/added.html", "added"),
    )
    session = store.create(
        snapshot,
        mode="git_revisions",
        relative_html_paths=("docs/modified.html",),
        git_changes=changes,
        conversion_reports=(
            ConversionReport(
                side="after",
                side_label="比較先",
                source_path="docs/added.adoc",
                status="failed",
                diagnostics=(),
                failure_reason="文書変換結果を解析できない。",
            ),
        ),
        before_ref="before",
        after_ref="after",
        before_commit="a" * 40,
        after_commit="b" * 40,
    )
    response = _asgi_request(
        create_app(comparison_store=store),
        "GET",
        "/",
        params={
            "comparison_mode": "git_revisions",
            "comparison_session": session.session_id,
            "db_path": str(tmp_path / "review.sqlite3"),
        },
    )

    assert response.status_code == 200
    document = BeautifulSoup(response.text, "html.parser")
    alert = document.select_one(".conversion-diagnostics-failed[role='alert']")
    assert alert is not None
    assert "変換できない文書がある" in alert.get_text(" ", strip=True)
    assert "比較先" in alert.get_text(" ", strip=True)
    assert "docs/added.adoc" in alert.get_text(" ", strip=True)
    assert "文書変換結果を解析できない。" in alert.get_text(" ", strip=True)
    failed_row = next(
        row
        for row in document.select(".page-table tbody tr")
        if "docs/added.html" in row.get_text(" ", strip=True)
    )
    assert "判定不能" in failed_row.get_text(" ", strip=True)
    assert failed_row.find("a") is None
    assert [cell.get_text(" ", strip=True) for cell in failed_row.find_all("td")][
        -2:
    ] == [
        "-",
        "-",
    ]
    assert document.find("a", string="docs/modified.html") is not None
    conversion_failed_filter = document.find(
        "input",
        attrs={"name": "status", "value": "conversion_failed"},
    )
    assert conversion_failed_filter is not None
    assert conversion_failed_filter.has_attr("checked")
    assert (
        document.select("#status-count-conversion_failed")[0].get_text(strip=True)
        == "(1)"
    )
    assert document.select("#status-count-modified")[0].get_text(strip=True) == "(1)"
    assert document.select("#status-count-added")[0].get_text(strip=True) == "(0)"


@pytest.mark.scenario("ADR-SC-012")
def test_adr_sc_012_reports_unborn_head_as_input_error(tmp_path: Path) -> None:
    """ADR-SC-012: unborn HEADの原因を示し、再入力画面へ値を復元する。"""
    repository = tmp_path / "unborn-repository"
    repository.mkdir()
    subprocess.run(
        ("git", "-C", str(repository), "init", "-b", "main"),
        check=True,
        capture_output=True,
    )
    app = create_app()
    started = _asgi_request(
        app,
        "POST",
        "/comparison-jobs",
        data={
            "comparison_mode": "git_revisions",
            "git_repository": str(repository),
            "before_ref": "HEAD",
            "after_ref": "HEAD",
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
            "request_id": "request-id-server-000000094",
        },
    )
    payload = json.loads(started.text)
    failed = _wait_for_comparison_job(app, payload["job_id"], {"failed"})

    assert failed["step_number"] == 1
    assert failed["step_name"] == "入力・リビジョン確認"
    assert failed["error"] == "Gitの比較情報を準備できなかった。"
    assert failed["failure"]["operation"] == "Git処理"
    assert "指定したリビジョン" in failed["failure"]["cause"]
    assert "リポジトリ" in failed["failure"]["action"]
    assert "HEADをcommitへ解決できない" not in json.dumps(
        failed,
        ensure_ascii=False,
    )
    retry_url = urlparse(failed["retry_url"])
    retry = _asgi_request(
        app,
        "GET",
        retry_url.path,
        query_string=retry_url.query,
    )
    assert retry.status_code == 200
    assert f'value="{repository}"' in retry.text
    assert retry.text.count('value="HEAD"') == 2


@pytest.mark.scenario("ADR-SC-013")
@pytest.mark.parametrize(
    ("capability", "expected_message"),
    (
        (GitCapability(status="missing"), "Git CLIが見つからないため"),
        (
            GitCapability(
                status="unsupported",
                version=(2, 29, 2),
                version_text="2.29.2",
            ),
            "Git 2.29.2が検出されましたが",
        ),
    ),
)
def test_adr_sc_013_hides_git_modes_when_git_is_unavailable(
    capability: GitCapability,
    expected_message: str,
) -> None:
    """ADR-SC-013: Git利用不可時は生成済みサイト入力だけをHTMLへ出力する。"""
    response = _asgi_request(
        create_app(git_capability=capability),
        "GET",
        "/",
    )

    assert response.status_code == 200
    assert "生成済みサイトを比較" in response.text
    assert 'type="radio"' not in response.text
    assert 'name="comparison_mode" value="generated_sites"' in response.text
    assert 'name="adoc_file"' not in response.text
    assert 'name="git_repository"' not in response.text
    assert 'name="before_ref"' not in response.text
    assert 'name="after_ref"' not in response.text
    assert expected_message in response.text
    assert 'aria-label="Git機能の利用条件"' in response.text


@pytest.mark.scenario("ADR-SC-013")
def test_adr_sc_013_rejects_direct_git_mode_when_git_is_unavailable(
    tmp_path: Path,
) -> None:
    """ADR-SC-013: HTTP直指定はGit処理前に拒否して生成済み入力へ戻す。"""
    app = create_app(git_capability=GitCapability(status="missing"))
    index_response = _asgi_request(
        app,
        "GET",
        "/",
        params={
            "comparison_mode": "git_revisions",
            "git_repository": str(tmp_path / "repository"),
            "before_ref": "before",
            "after_ref": "after",
        },
    )
    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "guide.html",
            "comparison_mode": "git_asciidoc",
            "adoc_file": str(tmp_path / "guide.adoc"),
        },
    )

    assert index_response.status_code == 200
    assert "Gitを使用する比較を利用できません" in index_response.text
    assert 'type="radio"' not in index_response.text
    assert detail_response.status_code == 404
    assert "Gitを使用する比較を利用できません" in detail_response.text


@pytest.mark.scenario("ADR-SC-013")
def test_adr_sc_013_keeps_generated_site_comparison_without_git(
    tmp_path: Path,
) -> None:
    """ADR-SC-013: Git利用不可でも生成済みサイト比較を実行できる。"""
    old_site, new_site = _write_review_sites(tmp_path)
    response = _asgi_request(
        create_app(git_capability=GitCapability(status="missing")),
        "GET",
        "/",
        params={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
        },
    )

    assert response.status_code == 200
    assert "example/index.html" in response.text
    assert "3 pages" in response.text
    assert "Gitを使用する比較を利用できません" not in response.text


@pytest.mark.parametrize(
    ("comparison_mode", "before_ref"),
    (
        ("generated_sites", ""),
        ("git_asciidoc", ""),
        ("git_revisions", "release/v1"),
        ("git_revisions", "a" * 7),
    ),
)
@pytest.mark.scenario("ADR-SC-036")
def test_adr_sc_036_exports_read_only_package_for_all_comparison_modes(
    tmp_path: Path,
    comparison_mode: str,
    before_ref: str,
) -> None:
    """ADR-SC-036: 比較方式と比較元入力に応じた一覧とmanifestを出力する。

    Args:
        tmp_path: テストの出力先。
        comparison_mode: エクスポートする比較方式。
        before_ref: 2リビジョン比較の比較元リビジョン指定。
    """
    db_path = tmp_path / "review.sqlite3"
    request_data = {
        "comparison_mode": comparison_mode,
        "db_path": str(db_path),
        "user": "Reviewer",
    }
    store = ComparisonSessionStore()
    if comparison_mode == "generated_sites":
        old_site, new_site = _write_review_sites(tmp_path)
        request_data.update(
            {
                "old_site": str(old_site),
                "new_site": str(new_site),
            }
        )
    elif comparison_mode == "git_asciidoc":
        snapshot = _git_review_snapshot(tmp_path)
        session = store.create(
            snapshot,
            source_file=tmp_path / "repository" / "guide.adoc",
            relative_html_path="guide.html",
            mode="git_asciidoc",
        )
        request_data.update(
            {
                "adoc_file": str(tmp_path / "repository" / "guide.adoc"),
                "comparison_session": session.session_id,
            }
        )
    else:
        snapshot = _git_revision_review_snapshot(tmp_path)
        paths = (
            "docs/modified.html",
            "docs/rendered-same.html",
            "docs/added.html",
            "docs/deleted.html",
        )
        session = store.create(
            snapshot,
            relative_html_paths=paths,
            mode="git_revisions",
            git_changes=(
                GitPageChange("docs/modified.adoc", paths[0], "modified"),
                GitPageChange("docs/rendered-same.adoc", paths[1], "modified"),
                GitPageChange("docs/added.adoc", paths[2], "added"),
                GitPageChange("docs/deleted.adoc", paths[3], "deleted"),
            ),
            before_ref=before_ref,
            after_ref="b" * 40,
            before_commit="a" * 40,
            after_commit="b" * 40,
        )
        request_data["comparison_session"] = session.session_id

    response = _asgi_request(
        create_app(
            comparison_store=store,
            git_capability=GitCapability(
                status="available",
                version=(2, 50, 0),
                version_text="2.50.0",
            ),
        ),
        "POST",
        "/review-package",
        data=request_data,
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert "attachment;" in response.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format_version"] == "1.0"
        assert manifest["comparison"]["mode"] == comparison_mode
        assert manifest["comparison_id"].startswith("cmp_")
        index_html = archive.read("index.html")
        assert index_html.startswith(b"<!doctype html>")
        assert "assets/app.css" in archive.namelist()
        assert "assets/review-package.js" in archive.namelist()
        assert manifest["pages"]
        if comparison_mode == "git_revisions":
            assert manifest["comparison"]["before_ref"] == before_ref
            assert manifest["comparison"]["before_commit"] == "a" * 40
            assert manifest["comparison"]["after_ref"] == "b" * 40
            assert manifest["comparison"]["after_commit"] == "b" * 40
            index_document = BeautifulSoup(index_html, "lxml")
            revisions = [
                tuple(item.stripped_strings)
                for item in index_document.select(".comparison-summary > div")
                if item.get_text(strip=True).startswith(("比較元", "比較先"))
            ]
            assert revisions == [
                ("比較元", before_ref),
                ("比較元commit", "a" * 40),
                ("比較先", "b" * 40),
            ]
    store.close()


@pytest.mark.scenario("ADR-SC-040")
def test_adr_sc_040_exports_only_comments_for_current_canonical_diffs(
    tmp_path: Path,
) -> None:
    """ADR-SC-040: ZIPの件数とコメントを現在の正規差分IDへ限定する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    state = server_module.ReviewState(
        old_site=old_site,
        new_site=new_site,
        db_path=db_path,
        user="Reviewer",
    )
    detail = server_module.build_page_detail(state, "example/index.html")
    canonical_diff_id = next(
        block.block_id for block in detail.diff_blocks if block.status != "unchanged"
    )
    repository = CommentRepository(db_path)
    repository.add_comment(
        "example/index.html",
        canonical_diff_id,
        "エクスポート対象コメント",
    )
    repository.add_comment(
        "example/index.html",
        "orphan-diff-id",
        "エクスポート対象外コメント",
    )

    response = _asgi_request(
        create_app(),
        "POST",
        "/review-package",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        page_record = next(
            page
            for page in manifest["pages"]
            if page["page_path"] == "example/index.html"
        )
        index_html = archive.read("index.html").decode("utf-8")
        artifact_text = "\n".join(
            archive.read(name).decode("utf-8")
            for name in archive.namelist()
            if name.endswith((".html", ".json"))
        )

    assert page_record["comment_count"] == 1
    assert len(page_record["comments"]) == 1
    assert page_record["comments"][0]["body"] == "エクスポート対象コメント"
    assert "1 comments" in index_html
    assert "エクスポート対象コメント" in artifact_text
    assert "エクスポート対象外コメント" not in artifact_text
    assert len(repository.list_comments("example/index.html")) == 2


@pytest.mark.scenario("ADR-SC-044")
def test_adr_sc_044_exports_diff_block_comment_counts(tmp_path: Path) -> None:
    """ADR-SC-044: 閲覧専用ZIPへブロック別件数と表示処理を出力する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    state = server_module.ReviewState(
        old_site=old_site,
        new_site=new_site,
        db_path=db_path,
        user="Reviewer",
    )
    detail = server_module.build_page_detail(state, "example/index.html")
    block_id = next(
        block.block_id for block in detail.diff_blocks if block.status != "unchanged"
    )
    repository = CommentRepository(db_path)
    repository.add_comment("example/index.html", block_id, "ZIPコメント1")
    resolved = repository.add_comment("example/index.html", block_id, "ZIPコメント2")
    repository.resolve_comment(resolved.id)

    response = _asgi_request(
        create_app(),
        "POST",
        "/review-package",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        page_record = next(
            page
            for page in manifest["pages"]
            if page["page_path"] == "example/index.html"
        )
        detail_html = archive.read(page_record["detail_pages"]["side_by_side"]).decode(
            "utf-8"
        )
        original_html = archive.read(page_record["original_pages"]["compare"]).decode(
            "utf-8"
        )
        package_javascript = archive.read("assets/review-package.js").decode("utf-8")

    detail_document = BeautifulSoup(detail_html, "html.parser")
    matching_counts = {
        str(candidate["data-diff-comment-count"])
        for candidate in detail_document.select(
            "[data-diff-target][data-diff-id][data-diff-comment-count]"
        )
        if candidate["data-diff-id"] == block_id
    }
    assert matching_counts == {"2"}
    assert "target.dataset.diffCommentCount" in package_javascript
    assert "`${position} ${label}（${count}）`" in package_javascript
    assert "コメント%(value5)s件へ移動" in package_javascript
    assert "コメント%(comments)s件を選択" in package_javascript
    original_document = BeautifulSoup(original_html, "html.parser")
    assert original_document.select_one("[data-diff-navigation]") is None
    assert original_document.select_one(
        '[data-original-comment-template][data-original-comment-count="2"]'
    )


@pytest.mark.scenario("ADR-SC-036")
def test_adr_sc_036_exports_in_worker_threads_with_one_site_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-SC-036: ZIP出力をworkerへ移しサイト走査結果を再利用する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    original_scan_sites = server_module.scan_sites
    original_run_in_threadpool = server_module.run_in_threadpool
    scan_count = 0
    threadpool_functions: list[str] = []

    def recording_scan_sites(*args: Any, **kwargs: Any) -> Any:
        """サイト走査回数を記録して既存実装へ委譲する。"""
        nonlocal scan_count
        scan_count += 1
        return original_scan_sites(*args, **kwargs)

    async def recording_run_in_threadpool(
        function: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """workerへ渡した処理名を記録して既存実装へ委譲する。"""
        threadpool_functions.append(function.__name__)
        return await original_run_in_threadpool(function, *args, **kwargs)

    monkeypatch.setattr(server_module, "scan_sites", recording_scan_sites)
    monkeypatch.setattr(
        server_module,
        "run_in_threadpool",
        recording_run_in_threadpool,
    )

    response = _asgi_request(
        create_app(),
        "POST",
        "/review-package",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    assert scan_count == 1
    assert threadpool_functions == ["export_review_package_to_path"]


@pytest.mark.parametrize("display_language", ("ja", "en"))
@pytest.mark.scenario("ADR-SC-036")
def test_adr_sc_036_copies_safe_images_and_excludes_private_paths(
    tmp_path: Path,
    display_language: str,
) -> None:
    """ADR-SC-036: 安全な画像と閲覧専用コメントだけを相対参照で出力する。"""
    old_site = tmp_path / "private-old-site"
    new_site = tmp_path / "private-new-site"
    relative_page = Path("guide") / "index.html"
    for site in (old_site, new_site):
        (site / "guide" / "_images").mkdir(parents=True)
    (old_site / "guide" / "_images" / "marker.png").write_bytes(b"old-image")
    (new_site / "guide" / "_images" / "marker.png").write_bytes(b"new-image")
    old_private_link = "file:///Users/reviewer/private-link.txt"
    new_private_link = "/home/reviewer/private-link.txt"
    old_private_image = "file:///Users/reviewer/private-image.png"
    new_private_image = r"C:\Users\reviewer\private-image.png"
    (old_site / relative_page).write_text(
        _html_with_image_and_unsafe_link(
            "Old",
            old_private_link,
            old_private_image,
        ),
        encoding="utf-8",
    )
    (new_site / relative_page).write_text(
        _html_with_image_and_unsafe_link(
            "New",
            new_private_link,
            new_private_image,
        ),
        encoding="utf-8",
    )
    db_path = tmp_path / "private-review.sqlite3"
    settings_path = tmp_path / "settings.sqlite3"
    settings = server_module.ApplicationSettingsRepository(settings_path)
    settings.save(settings.get(), display_language=display_language)
    app = create_app(initial_settings_path=settings_path)
    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": relative_page.as_posix(),
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )
    comment_id = (
        CommentRepository(db_path)
        .add_comment(
            relative_page.as_posix(),
            _first_diff_block_id(detail_response.text),
            "<script>dangerous comment</script>",
            author="Review Author",
        )
        .id
    )
    CommentRepository(db_path).resolve_comment(comment_id)
    documented_path = "file:///Users/manual/documented-in-comment.png"
    CommentRepository(db_path).add_comment(
        relative_page.as_posix(),
        _first_diff_block_id(detail_response.text),
        f"利用者が記録した参照: {documented_path}",
        author="Review Author",
    )

    response = _asgi_request(
        app,
        "POST",
        "/review-package",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        image_paths = [
            name for name in archive.namelist() if name.startswith("assets/images/")
        ]
        assert len(image_paths) == 2
        page_record = manifest["pages"][0]
        assert page_record["page_path"] == relative_page.as_posix()
        assert page_record["comments"][0]["author"] == "Review Author"
        assert page_record["comments"][0]["status"] == "resolved"
        assert page_record["comments"][0]["created_at"].endswith("+00:00")
        detail_paths = page_record["detail_pages"]
        side_html = archive.read(detail_paths["side_by_side"]).decode("utf-8")
        unified_html = archive.read(detail_paths["unified"]).decode("utf-8")
        assert f'<html lang="{display_language}">' in side_html
        assert "diff-view-side-by-side" in side_html
        assert "diff-view-unified" in unified_html
        assert "../assets/images/" in side_html
        assert "Review Author" in side_html
        assert "resolved" in side_html
        assert "&lt;script&gt;dangerous comment&lt;/script&gt;" in side_html
        assert "<script>dangerous comment</script>" not in side_html
        assert 'href="javascript:' not in side_html
        assert "<form" not in side_html
        assert "?diff_overlay=" not in side_html
        assert server_module.REVIEW_PACKAGE_REDACTED_LOCAL_PATH in side_html
        assert old_private_link not in side_html
        assert new_private_link not in side_html
        assert old_private_image not in side_html
        assert new_private_image not in side_html
        assert documented_path in side_html
        assert str(old_site) not in side_html
        assert str(new_site) not in side_html
        assert "connect-src &#39;none&#39;" not in side_html
        assert "connect-src 'none'" in side_html

        artifact_text = "\n".join(
            archive.read(name).decode("utf-8")
            for name in archive.namelist()
            if name.endswith((".html", ".json", ".css", ".js"))
        )
        assert str(old_site) not in artifact_text
        assert str(new_site) not in artifact_text
        assert str(db_path) not in artifact_text
        assert "private-review.sqlite3" not in artifact_text
        assert old_private_link not in artifact_text
        assert new_private_link not in artifact_text
        assert old_private_image not in artifact_text
        assert new_private_image not in artifact_text
        assert documented_path in artifact_text


@pytest.mark.parametrize(
    "comparison_mode",
    ("generated_sites", "git_asciidoc", "git_revisions"),
)
@pytest.mark.scenario("ADR-SC-037")
def test_adr_sc_037_exports_original_views_for_all_comparison_modes(
    tmp_path: Path,
    comparison_mode: str,
) -> None:
    """ADR-SC-037: 3比較方式で元画面比較と変更前後の元画面を出力する。"""
    request_data = {
        "comparison_mode": comparison_mode,
        "db_path": str(tmp_path / "review.sqlite3"),
        "user": "Reviewer",
    }
    store = ComparisonSessionStore()
    if comparison_mode == "generated_sites":
        old_site, new_site = _write_review_sites(tmp_path)
        request_data.update(
            {
                "old_site": str(old_site),
                "new_site": str(new_site),
            }
        )
    elif comparison_mode == "git_asciidoc":
        snapshot = _git_review_snapshot(tmp_path)
        session = store.create(
            snapshot,
            source_file=tmp_path / "repository" / "guide.adoc",
            relative_html_path="guide.html",
            mode="git_asciidoc",
        )
        request_data.update(
            {
                "adoc_file": str(tmp_path / "repository" / "guide.adoc"),
                "comparison_session": session.session_id,
            }
        )
    else:
        snapshot = _git_revision_review_snapshot(tmp_path)
        paths = (
            "docs/modified.html",
            "docs/rendered-same.html",
            "docs/added.html",
            "docs/deleted.html",
        )
        session = store.create(
            snapshot,
            relative_html_paths=paths,
            mode="git_revisions",
            git_changes=(
                GitPageChange("docs/modified.adoc", paths[0], "modified"),
                GitPageChange("docs/rendered-same.adoc", paths[1], "modified"),
                GitPageChange("docs/added.adoc", paths[2], "added"),
                GitPageChange("docs/deleted.adoc", paths[3], "deleted"),
            ),
            before_ref="release/v1",
            after_ref="main",
            before_commit="a" * 40,
            after_commit="b" * 40,
        )
        request_data["comparison_session"] = session.session_id

    response = _asgi_request(
        create_app(
            comparison_store=store,
            git_capability=GitCapability(
                status="available",
                version=(2, 50, 0),
                version_text="2.50.0",
            ),
        ),
        "POST",
        "/review-package",
        data=request_data,
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        page_record = next(
            record
            for record in manifest["pages"]
            if record["status"] not in {"added", "deleted", "conversion_failed"}
        )
        original_pages = page_record["original_pages"]
        assert all(original_pages.values())
        assert "assets/original-overlay.css" in archive.namelist()
        assert "assets/review-package-original.js" in archive.namelist()
        compare_html = archive.read(original_pages["compare"]).decode("utf-8")
        side_html = archive.read(page_record["detail_pages"]["side_by_side"]).decode(
            "utf-8"
        )
        assert "元画面比較" in side_html
        assert f'href="{Path(original_pages["compare"]).name}"' in side_html
        assert "data-original-compare" in compare_html
        assert 'data-original-diff-frame="old"' in compare_html
        assert 'data-original-diff-frame="new"' in compare_html
        assert "review-package-original.js" in compare_html
        assert "<form" not in compare_html
        for key in ("old", "old_overlay", "new", "new_overlay"):
            original_html = archive.read(original_pages[key]).decode("utf-8")
            assert "Content-Security-Policy" in original_html
        overlay_html = archive.read(original_pages["new_overlay"]).decode("utf-8")
        assert "data-adr-diff-status" in overlay_html
    store.close()


@pytest.mark.scenario("ADR-SC-037")
def test_adr_sc_037_handles_added_and_deleted_original_views(tmp_path: Path) -> None:
    """ADR-SC-037: 追加・削除ページでは存在する側の元画面だけを出力する。"""
    old_site, new_site = _write_review_sites(tmp_path)

    response = _asgi_request(
        create_app(),
        "POST",
        "/review-package",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        records = {record["page_path"]: record for record in manifest["pages"]}
        added = records["example/added.html"]["original_pages"]
        deleted = records["example/deleted.html"]["original_pages"]
        assert added["old"] is None
        assert added["old_overlay"] is None
        assert added["new"] in archive.namelist()
        assert added["new_overlay"] in archive.namelist()
        assert deleted["new"] is None
        assert deleted["new_overlay"] is None
        assert deleted["old"] in archive.namelist()
        assert deleted["old_overlay"] in archive.namelist()
        added_compare = archive.read(added["compare"]).decode("utf-8")
        deleted_compare = archive.read(deleted["compare"]).decode("utf-8")
        assert "変更前のページは存在しない。" in added_compare
        assert "変更後のページは存在しない。" in deleted_compare


@pytest.mark.scenario("ADR-SC-037")
def test_adr_sc_037_exports_missing_block_position_guides(tmp_path: Path) -> None:
    """ADR-SC-037: 閲覧専用元画面にも追加・削除位置ガイドを保持する。"""
    old_site, new_site = _write_original_gap_navigation_sites(tmp_path)
    response = _asgi_request(
        create_app(),
        "POST",
        "/review-package",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        original_pages = manifest["pages"][0]["original_pages"]
        old_overlay = BeautifulSoup(
            archive.read(original_pages["old_overlay"]).decode("utf-8"),
            "lxml",
        )
        new_overlay = BeautifulSoup(
            archive.read(original_pages["new_overlay"]).decode("utf-8"),
            "lxml",
        )

    assert old_overlay.select_one(
        '.adr-original-gap-marker[data-adr-diff-status="added"]'
    )
    assert new_overlay.select_one(
        '.adr-original-gap-marker[data-adr-diff-status="deleted"]'
    )


@pytest.mark.scenario("ADR-SC-039")
def test_adr_sc_039_exports_edited_comments_without_management_controls(
    tmp_path: Path,
) -> None:
    """ADR-SC-039: ZIPへ最終コメント状態だけを読み取り専用で出力する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    detail_response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": "example/index.html",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )
    block_id = _first_diff_block_id(detail_response.text)
    repository = CommentRepository(db_path)
    edited = repository.add_comment(
        "example/index.html",
        block_id,
        "Before edit",
        author="Reviewer",
    )
    deleted = repository.add_comment(
        "example/index.html",
        block_id,
        "Delete before export",
        author="Reviewer",
    )
    edited = repository.update_comment(
        edited.id,
        "<script>alert('export-safe')</script> after edit",
    )
    repository.delete_comment(deleted.id)

    response = _asgi_request(
        app,
        "POST",
        "/review-package",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        page_record = next(
            record
            for record in manifest["pages"]
            if record["page_path"] == "example/index.html"
        )
        assert len(page_record["comments"]) == 1
        assert page_record["comments"][0]["body"] == edited.body
        assert page_record["comments"][0]["updated_at"] == edited.updated_at
        detail_html = archive.read(page_record["detail_pages"]["side_by_side"]).decode(
            "utf-8"
        )
        original_html = archive.read(page_record["original_pages"]["compare"]).decode(
            "utf-8"
        )
        for rendered_html in (detail_html, original_html):
            assert (
                "&lt;script&gt;alert(&#39;export-safe&#39;)&lt;/script&gt; after edit"
                in rendered_html
            )
            assert "Delete before export" not in rendered_html
            assert edited.updated_at in rendered_html
            assert "data-comment-edit" not in rendered_html
            assert f"/comments/{edited.id}/edit" not in rendered_html
            assert f"/comments/{edited.id}/delete" not in rendered_html


@pytest.mark.scenario("ADR-SC-042")
def test_adr_sc_042_exports_comment_status_without_status_controls(
    tmp_path: Path,
) -> None:
    """ADR-SC-042: ZIPへ両状態を表示し状態変更操作を含めない。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    state = server_module.ReviewState(
        old_site=old_site,
        new_site=new_site,
        db_path=db_path,
        user="Reviewer",
    )
    detail = server_module.build_page_detail(state, "example/index.html")
    block_id = next(
        block.block_id for block in detail.diff_blocks if block.status != "unchanged"
    )
    repository = CommentRepository(db_path)
    open_comment = repository.add_comment(
        "example/index.html",
        block_id,
        "Keep open in package",
        author="Open reviewer",
    )
    resolved_comment = repository.add_comment(
        "example/index.html",
        block_id,
        "Resolve before export",
        author="Resolved reviewer",
    )
    resolved_comment = repository.resolve_comment(resolved_comment.id)

    response = _asgi_request(
        create_app(),
        "POST",
        "/review-package",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        page_record = next(
            record
            for record in manifest["pages"]
            if record["page_path"] == "example/index.html"
        )
        rendered_html = (
            archive.read(page_record["detail_pages"]["side_by_side"]).decode("utf-8"),
            archive.read(page_record["detail_pages"]["unified"]).decode("utf-8"),
            archive.read(page_record["original_pages"]["compare"]).decode("utf-8"),
        )

    comments_by_body = {comment["body"]: comment for comment in page_record["comments"]}
    assert page_record["comment_count"] == 2
    assert comments_by_body[open_comment.body]["status"] == "open"
    assert comments_by_body[open_comment.body]["created_at"] == open_comment.created_at
    assert comments_by_body[open_comment.body]["updated_at"] == open_comment.updated_at
    assert comments_by_body[resolved_comment.body]["status"] == "resolved"
    assert (
        comments_by_body[resolved_comment.body]["created_at"]
        == resolved_comment.created_at
    )
    assert (
        comments_by_body[resolved_comment.body]["updated_at"]
        == resolved_comment.updated_at
    )
    for html in rendered_html:
        assert "Keep open in package" in html
        assert "Resolve before export" in html
        assert "未解決（open）" in html
        assert "解決済み（resolved）" in html
        assert 'data-comment-status="open"' in html
        assert 'data-comment-status="resolved"' in html
        assert "/comments/" not in html
        assert "解決済みにする" not in html
        assert "未解決へ戻す" not in html


@pytest.mark.scenario("ADR-SC-043")
def test_adr_sc_043_formats_comment_datetimes_in_jst_across_views(
    tmp_path: Path,
) -> None:
    """ADR-SC-043: コメント日時を全表示でJST化し保存値を維持する。"""
    old_site, new_site = _write_review_sites(tmp_path)
    db_path = tmp_path / "review.sqlite3"
    app = create_app()
    base_params = {
        "page_path": "example/index.html",
        "old_site": str(old_site),
        "new_site": str(new_site),
        "db_path": str(db_path),
        "user": "Reviewer",
    }
    initial_detail = _asgi_request(app, "GET", "/page", params=base_params)
    block_id = _first_diff_block_id(initial_detail.text)
    repository = CommentRepository(db_path)
    comment = repository.add_comment(
        "example/index.html",
        block_id,
        "JST display comment",
        author="Timezone reviewer",
    )
    created_at = "2026-09-14T23:54:56+00:00"
    updated_at = "2026-09-15T00:05:07+00:00"
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute(
            "UPDATE comments SET created_at = ?, updated_at = ? WHERE id = ?",
            (created_at, updated_at, comment.id),
        )

    detail_response = _asgi_request(app, "GET", "/page", params=base_params)
    original_response = _asgi_request(
        app,
        "GET",
        "/page/original-compare",
        params=base_params,
    )
    package_response = _asgi_request(
        app,
        "POST",
        "/review-package",
        data={
            "comparison_mode": "generated_sites",
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(db_path),
            "user": "Reviewer",
        },
    )

    assert detail_response.status_code == 200
    assert original_response.status_code == 200
    assert package_response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(package_response.body)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        page_record = next(
            record
            for record in manifest["pages"]
            if record["page_path"] == "example/index.html"
        )
        exported_comment = next(
            item
            for item in page_record["comments"]
            if item["body"] == "JST display comment"
        )
        package_html = (
            archive.read(page_record["detail_pages"]["side_by_side"]).decode("utf-8"),
            archive.read(page_record["original_pages"]["compare"]).decode("utf-8"),
        )

    expected_datetimes = [created_at, updated_at]
    expected_labels = ["2026/09/15 08:54 JST", "2026/09/15 09:05 JST"]
    for html in (detail_response.text, original_response.text, *package_html):
        document = BeautifulSoup(html, "html.parser")
        template = document.select_one(
            f'[data-original-comment-template][data-original-diff-id="{block_id}"]'
        )
        if template is not None:
            # HTML上で不活性なコメントを、選択時と同じく複製して確認する。
            document = BeautifulSoup(template.decode_contents(), "html.parser")
        card = document.select_one(f'[data-comment-id="{comment.id}"]')
        assert card is not None
        times = card.select("time")
        assert [time_element.get("datetime") for time_element in times] == (
            expected_datetimes
        )
        assert [time_element.get_text(strip=True) for time_element in times] == (
            expected_labels
        )

    stored_comment = repository.get_comment(comment.id)
    assert stored_comment.created_at == created_at
    assert stored_comment.updated_at == updated_at
    assert exported_comment["created_at"] == created_at
    assert exported_comment["updated_at"] == updated_at
    assert server_module.format_comment_datetime(created_at) == expected_labels[0]
    assert server_module.format_comment_datetime("invalid") == "invalid"
    assert (
        server_module.format_comment_datetime("2026-09-14T23:54:56")
        == "2026-09-14T23:54:56"
    )


def _html_with_image_and_unsafe_link(
    text: str,
    href: str,
    private_image_source: str,
) -> str:
    """画像と危険になり得るリンク属性を持つAntora風HTMLを作る。

    Args:
        text: 変更対象の本文。
        href: 比較用リンク属性。
        private_image_source: パス秘匿を確認する画像参照。

    Returns:
        エクスポート安全性テスト用HTML。
    """
    return f"""
    <html><body><article class="doc">
      <h1>Image review</h1>
      <p><a href="{href}">reference</a> {text}</p>
      <div class="imageblock"><div class="content">
        <img src="_images/marker.png" alt="Marker">
      </div></div>
      <div class="imageblock"><div class="content">
        <img src="{private_image_source}" alt="Private marker">
      </div></div>
    </article></body></html>
    """


def _git_review_snapshot(tmp_path: Path) -> GitComparisonSnapshot:
    """サーバーテスト用の変換済みGit比較スナップショットを作る。

    Args:
        tmp_path: pytestの一時ディレクトリ。

    Returns:
        old/new HTMLを持つ比較スナップショット。
    """
    temporary_root = tmp_path / "git-session"
    head_root = temporary_root / "head"
    current_root = temporary_root / "current"
    head_root.mkdir(parents=True)
    current_root.mkdir()
    (head_root / "guide.html").write_text(_html("Old paragraph"), encoding="utf-8")
    (current_root / "guide.html").write_text(_html("New paragraph"), encoding="utf-8")
    return GitComparisonSnapshot(
        temporary_root=temporary_root,
        head_root=head_root,
        current_root=current_root,
        repository_root=tmp_path / "repository",
        relative_source=Path("guide.adoc"),
        head_commit="a" * 40,
        source_exists_at_head=True,
    )


def _git_revision_review_snapshot(
    tmp_path: Path,
    *,
    with_pages: bool = True,
) -> GitComparisonSnapshot:
    """2リビジョン比較の表示に使うold/new HTMLを作る。

    Args:
        tmp_path: pytestが提供する一時フォルダー。
        with_pages: 一覧対象HTMLを生成する場合はTrue。

    Returns:
        2リビジョン比較用の一時スナップショット。
    """
    temporary_root = tmp_path / "git-revision-session"
    head_root = temporary_root / "before"
    current_root = temporary_root / "after"
    repository_root = tmp_path / "example-docs"
    head_root.mkdir(parents=True)
    current_root.mkdir()
    repository_root.mkdir(exist_ok=True)
    if with_pages:
        for root in (head_root, current_root):
            (root / "docs").mkdir()
        (head_root / "docs/modified.html").write_text(_html("Before"), encoding="utf-8")
        (current_root / "docs/modified.html").write_text(
            _html("After"), encoding="utf-8"
        )
        same_html = _html("Rendered same")
        (head_root / "docs/rendered-same.html").write_text(same_html, encoding="utf-8")
        (current_root / "docs/rendered-same.html").write_text(
            same_html, encoding="utf-8"
        )
        (current_root / "docs/added.html").write_text(_html("Added"), encoding="utf-8")
        (head_root / "docs/deleted.html").write_text(_html("Deleted"), encoding="utf-8")
    return GitComparisonSnapshot(
        temporary_root=temporary_root,
        head_root=head_root,
        current_root=current_root,
        repository_root=repository_root,
        relative_source=Path("docs/modified.adoc"),
        head_commit="a" * 40,
        source_exists_at_head=True,
    )


def _write_review_sites(tmp_path: Path) -> tuple[Path, Path]:
    """Web UIテスト用のold/new HTMLフォルダーを作成する。

    Args:
        tmp_path: pytestが提供する一時フォルダー。

    Returns:
        old-siteとnew-siteのパス。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / "example" / "index.html").write_text(
        _html("Old paragraph"),
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        _html("New paragraph"),
        encoding="utf-8",
    )
    (new_site / "example" / "added.html").write_text(
        _html("Added paragraph"),
        encoding="utf-8",
    )
    (old_site / "example" / "deleted.html").write_text(
        _html("Deleted paragraph"),
        encoding="utf-8",
    )
    (old_site / "example" / "unchanged.html").write_text(
        _html("Same paragraph"),
        encoding="utf-8",
    )
    (new_site / "example" / "unchanged.html").write_text(
        _html("Same paragraph"),
        encoding="utf-8",
    )
    return old_site, new_site


def _write_original_navigation_sites(tmp_path: Path) -> tuple[Path, Path]:
    """元画面ナビゲーション用に独立した2差分を持つサイトを作成する。

    Args:
        tmp_path: pytestが提供する一時フォルダー。

    Returns:
        old-siteとnew-siteのパス。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    (old_site / "example" / "index.html").write_text(
        _html_with_separated_paragraphs("変更前の先頭", "変更前の末尾"),
        encoding="utf-8",
    )
    (new_site / "example" / "index.html").write_text(
        _html_with_separated_paragraphs("変更後の先頭", "変更後の末尾"),
        encoding="utf-8",
    )
    return old_site, new_site


def _write_original_gap_navigation_sites(tmp_path: Path) -> tuple[Path, Path]:
    """片側欠落位置ガイド用に追加・削除ブロックを持つ共通ページを作成する。

    Args:
        tmp_path: pytestが提供する一時フォルダー。

    Returns:
        old-siteとnew-siteのパス。
    """
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    (old_site / "example").mkdir(parents=True)
    (new_site / "example").mkdir(parents=True)
    old_site.joinpath("example", "gaps.html").write_text(
        _html_with_original_gaps(include_deleted=True, include_added=False),
        encoding="utf-8",
    )
    new_site.joinpath("example", "gaps.html").write_text(
        _html_with_original_gaps(include_deleted=False, include_added=True),
        encoding="utf-8",
    )
    return old_site, new_site


def _html_with_original_gaps(*, include_deleted: bool, include_added: bool) -> str:
    """元画面の追加・削除位置ガイドを検証するHTMLを返す。

    Args:
        include_deleted: 変更前だけに存在する段落を含めるか。
        include_added: 変更後だけに存在する段落を含めるか。

    Returns:
        共通段落の間に任意の追加・削除段落を置いたHTML文字列。
    """
    deleted = "<p>削除される段落</p>" if include_deleted else ""
    added = "<p>追加される段落</p>" if include_added else ""
    return f"""
    <html><body><article class="doc">
      <h1>追加・削除位置</h1>
      <p>先頭の共通段落</p>
      {deleted}
      <p>中間の共通段落</p>
      {added}
      <p>末尾の共通段落</p>
    </article></body></html>
    """


def _html(paragraph: str) -> str:
    """Antora風のHTML文字列を作成する。

    Args:
        paragraph: article.doc内に配置する段落テキスト。

    Returns:
        HTML文字列。
    """
    return f"""
    <html>
      <body>
        <nav><p>navigation noise</p></nav>
        <article class="doc">
          <h1>Example</h1>
          <p>{paragraph}</p>
        </article>
        <footer><p>footer noise</p></footer>
      </body>
    </html>
    """


def _html_with_separated_paragraphs(first: str, second: str) -> str:
    """変更なし段落で分離した2つの差分候補を持つHTMLを作成する。

    Args:
        first: 先頭の変更段落。
        second: 末尾の変更段落。

    Returns:
        HTML文字列。
    """
    return f"""
    <html>
      <body>
        <article class="doc">
          <h1>元画面レビュー</h1>
          <p>{first}</p>
          <p>変更なしの区切り</p>
          <p>{second}</p>
        </article>
      </body>
    </html>
    """


def _html_with_heading_levels(paragraph: str) -> str:
    """見出しレベル別表示を検証するAntora風HTML文字列を作成する。

    Args:
        paragraph: 見出し列の後に配置する段落テキスト。

    Returns:
        `h1`から`h6`までを含むHTML文字列。
    """
    return f"""
    <html>
      <body>
        <article class="doc">
          <h1 id="source-heading" class="source-heading" style="font-size: 99px">
            Level 1 {paragraph} &lt;script&gt;alert(1)&lt;/script&gt;
          </h1>
          <h2>Level 2</h2>
          <h3>Level 3</h3>
          <h4>Level 4</h4>
          <h5>Level 5</h5>
          <h6>Level 6</h6>
          <p>{paragraph}</p>
        </article>
      </body>
    </html>
    """


def _html_with_table(antora_version: str) -> str:
    """Antora風の表を含むHTML文字列を作成する。

    Args:
        antora_version: Antora行に表示するバージョン文字列。

    Returns:
        表を含むHTML文字列。
    """
    return f"""
    <html>
      <body>
        <article class="doc">
          <h1>Example</h1>
          <p>サンプル表</p>
          <table>
            <tr><th>名前</th><th>説明</th><th>バージョン</th></tr>
            <tr>
              <td>Antora</td>
              <td>AsciiDoc ベースの静的サイトジェネレーター</td>
              <td>{antora_version}</td>
            </tr>
            <tr>
              <td>AsciiDoc</td>
              <td>軽量マークアップ言語</td>
              <td>2.0</td>
            </tr>
            <tr>
              <td>Node.js</td>
              <td>JavaScript ランタイム環境</td>
              <td>20.x</td>
            </tr>
          </table>
        </article>
      </body>
    </html>
    """


def _html_with_image(
    src: str,
    alt: str,
    caption: str,
    *,
    title: str = "",
) -> str:
    """Antora風の画像ブロックを含むHTML文字列を作成する。

    Args:
        src: 画像のsrc属性。
        alt: 画像のalt属性。
        caption: 画像ブロックのキャプション。
        title: 画像のtitle属性。

    Returns:
        画像ブロックを含むHTML文字列。
    """
    title_attribute = f' title="{title}"' if title else ""
    return f"""
    <html>
      <body>
        <article class="doc">
          <h1>Image diff</h1>
          <div class="imageblock">
            <div class="content">
              <img src="{src}" alt="{alt}"{title_attribute}>
            </div>
            <div class="title">{caption}</div>
          </div>
        </article>
      </body>
    </html>
    """


def _html_with_paragraph_and_image(paragraph: str, src: str) -> str:
    """追加・削除テスト用の段落と画像ブロックを持つHTMLを作る。

    Args:
        paragraph: 変更なしの段落本文。
        src: 追加または削除する画像のsrc属性。

    Returns:
        段落に続いて画像ブロックを持つHTML文字列。
    """
    return f"""
    <html>
      <body>
        <article class="doc">
          <h1>Image diff</h1>
          <p>{paragraph}</p>
          <div class="imageblock">
            <div class="content">
              <img src="{src}" alt="Status diagram">
            </div>
            <div class="title">Status diagram</div>
          </div>
        </article>
      </body>
    </html>
    """


def _svg_image(color: str) -> str:
    """テスト用の最小SVG画像を作成する。

    Args:
        color: SVG内の四角形に使う色。

    Returns:
        SVG文字列。
    """
    return f"""
    <svg xmlns="http://www.w3.org/2000/svg" width="32" height="20">
      <rect width="32" height="20" fill="{color}"/>
    </svg>
    """


def _html_with_inline_text(mode: str, package_age: str) -> str:
    """通常文章の細粒度差分を含むAntora風HTML文字列を作成する。

    Args:
        mode: 段落内に表示するモード文字列。
        package_age: リスト項目内に表示するパッケージ種別。

    Returns:
        通常文章の差分を含むHTML文字列。
    """
    return f"""
    <html>
      <body>
        <article class="doc">
          <h1>Inline diff</h1>
          <p>Support {mode} mode for Alpha review.</p>
          <ul>
            <li>Install {package_age} package safely.</li>
          </ul>
        </article>
      </body>
    </html>
    """


def _html_with_link_diffs(side: str) -> str:
    """通常文章、複数リンク、表セルのリンク差分を含むHTMLを作成する。

    Args:
        side: `old`または`new`の表示側。

    Returns:
        リンク表示テスト用のAntora風HTML文字列。
    """
    text_suffix = "old" if side == "old" else "new"
    second_href = "two-old.html" if side == "old" else "javascript:alert(1)"
    table_href = "target-old.html" if side == "old" else "target-new.html"
    return f"""
    <html>
      <body>
        <article class="doc">
          <h1>Link diff</h1>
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


def _first_diff_block_id(html: str) -> str:
    """差分詳細HTMLから最初の差分ブロックIDを取り出す。

    Args:
        html: 差分詳細画面のHTML。

    Returns:
        最初に表示された差分ブロックID。
    """
    marker = '<input type="hidden" name="diff_block_id" value="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]


class AsgiResponse:
    """ASGIアプリから取得したHTTPレスポンスを表す。"""

    def __init__(self, status_code: int, headers: dict[str, str], body: bytes) -> None:
        """レスポンスを初期化する。

        Args:
            status_code: HTTPステータスコード。
            headers: HTTPレスポンスヘッダー。
            body: HTTPレスポンスボディ。
        """
        self.status_code = status_code
        self.headers = headers
        self.body = body

    @property
    def text(self) -> str:
        """レスポンスボディをUTF-8文字列で返す。

        Args:
            なし。

        Returns:
            UTF-8でデコードしたレスポンスボディ。
        """
        return self.body.decode("utf-8")


def _asgi_request(
    app: FastAPI,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    query_string: str | None = None,
    accept: str | None = None,
) -> AsgiResponse:
    """FastAPIアプリへHTTPリクエストを直接送る。

    Args:
        app: テスト対象のFastAPIアプリ。
        method: HTTPメソッド。
        path: リクエストパス。
        params: URLクエリパラメーター。
        data: フォームデータ。
        query_string: エンコード済みURLクエリ文字列。
        accept: Acceptリクエストヘッダー。

    Returns:
        ASGIアプリから返されたHTTPレスポンス。
    """
    return _run_asgi_request(
        app,
        method,
        path,
        params=params,
        data=data,
        query_string=query_string,
        accept=accept,
    )


def _wait_for_comparison_job(
    app: FastAPI,
    job_id: str,
    statuses: set[str],
    *,
    timeout_seconds: float = 3,
) -> dict[str, Any]:
    """比較ジョブが指定状態のいずれかになるまで短く状態APIを取得する。

    Args:
        app: テスト対象のFastAPIアプリ。
        job_id: 待機対象の比較ジョブID。
        statuses: 待機を終了する状態集合。
        timeout_seconds: 実時間の待機上限。

    Returns:
        条件に一致した進捗APIのJSONオブジェクト。

    Raises:
        AssertionError: 上限内に期待状態へ到達しない場合。
    """
    deadline = time.monotonic() + timeout_seconds
    last_payload: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        response = _asgi_request(app, "GET", f"/api/comparison-jobs/{job_id}")
        assert response.status_code == 200
        payload: dict[str, Any] = json.loads(response.text)
        last_payload = payload
        if payload["status"] in statuses:
            return payload
        time.sleep(0.005)
    raise AssertionError(f"job did not reach {statuses}: {last_payload}")


def _run_asgi_request(
    app: FastAPI,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None,
    data: dict[str, str] | None,
    query_string: str | None,
    accept: str | None,
) -> AsgiResponse:
    """イベントループ状態に合わせてASGI呼び出しを同期実行する。

    Args:
        app: テスト対象のFastAPIアプリ。
        method: HTTPメソッド。
        path: リクエストパス。
        params: URLクエリパラメーター。
        data: フォームデータ。
        query_string: エンコード済みURLクエリ文字列。
        accept: Acceptリクエストヘッダー。

    Returns:
        ASGIアプリから返されたHTTPレスポンス。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(
            _call_asgi(
                app,
                method,
                path,
                params=params,
                data=data,
                query_string=query_string,
                accept=accept,
            )
        )

    results: list[AsgiResponse] = []
    errors: list[BaseException] = []

    def run_in_thread() -> None:
        """別スレッドのイベントループでASGI呼び出しを実行する。

        Args:
            なし。
        """
        try:
            results.append(
                asyncio.run(
                    _call_asgi(
                        app,
                        method,
                        path,
                        params=params,
                        data=data,
                        query_string=query_string,
                        accept=accept,
                    )
                )
            )
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_in_thread)
    worker.start()
    # Windows CIの負荷変動でも正常なページ生成を待てる上限とする。
    worker.join(timeout=ASGI_REQUEST_TIMEOUT_SECONDS)
    if worker.is_alive():
        raise TimeoutError("ASGI request did not finish")
    if errors:
        raise errors[0]
    return results[0]


async def _call_asgi(
    app: FastAPI,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None,
    data: dict[str, str] | None,
    query_string: str | None,
    accept: str | None,
) -> AsgiResponse:
    """ASGI callableを呼び出し、レスポンスメッセージを集約する。

    Args:
        app: テスト対象のFastAPIアプリ。
        method: HTTPメソッド。
        path: リクエストパス。
        params: URLクエリパラメーター。
        data: フォームデータ。
        query_string: エンコード済みURLクエリ文字列。
        accept: Acceptリクエストヘッダー。

    Returns:
        ASGIアプリから返されたHTTPレスポンス。
    """
    encoded_query = (
        query_string if query_string is not None else urlencode(params or {})
    )
    body = urlencode(data or {}).encode("utf-8")
    headers = [(b"host", b"testserver")]
    if accept is not None:
        headers.append((b"accept", accept.encode("latin-1")))
    if data is not None:
        headers.append((b"content-type", b"application/x-www-form-urlencoded"))
    messages: list[dict[str, Any]] = []
    request_sent = False
    response_complete = asyncio.Event()

    async def receive() -> Any:
        """ASGIアプリへHTTPリクエスト本文を渡す。

        Args:
            なし。

        Returns:
            ASGI receiveメッセージ。
        """
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        # 接続は最後のレスポンス本文まで維持し、FileResponseの送信を中断しない。
        await response_complete.wait()
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        """ASGIアプリからのHTTPレスポンスメッセージを記録する。

        Args:
            message: ASGI sendメッセージ。
        """
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            response_complete.set()

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": encoded_query.encode("utf-8"),
            "root_path": "",
            "headers": headers,
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        },
        receive,
        send,
    )
    start_message = next(
        message for message in messages if message["type"] == "http.response.start"
    )
    body_bytes = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    response_headers = {
        key.decode("latin-1"): value.decode("latin-1")
        for key, value in start_message.get("headers", [])
    }
    return AsgiResponse(
        status_code=int(start_message["status"]),
        headers=response_headers,
        body=body_bytes,
    )


@pytest.mark.scenario("ADR-SC-022")
def test_adr_sc_022_renders_safe_table_cell_lists_and_breaks(
    tmp_path: Path,
) -> None:
    """ADR-SC-022: 表セル構造を固定タグで安全に更新前後表示する。"""
    old_site = tmp_path / "old-site"
    new_site = tmp_path / "new-site"
    relative_path = Path("docs") / "table-cell-structure.html"
    old_path = old_site / relative_path
    new_path = new_site / relative_path
    old_path.parent.mkdir(parents=True)
    new_path.parent.mkdir(parents=True)
    old_path.write_text(
        """
        <article class="doc"><table><tr><th>内容</th><th>状態</th></tr><tr>
          <td class="unsafe" onclick="alert(1)">
            <p>同じ<br>&lt;script&gt;alert(1)&lt;/script&gt;</p>
            <ul class="source-list"><li>項目A<ul><li>
              <a href="javascript:alert(1)">子項目</a>
            </li></ul></li><li>項目B</li></ul>
          </td><td>変更なし</td>
        </tr></table></article>
        """,
        encoding="utf-8",
    )
    new_path.write_text(
        """
        <article class="doc"><table><tr><th>内容</th><th>状態</th></tr><tr>
          <td><p>同じ &lt;script&gt;alert(1)&lt;/script&gt;</p>
            <ol><li>項目A<ol><li>
              <a href="javascript:alert(1)">子項目</a>
            </li></ol></li><li>項目B</li></ol>
          </td><td>変更なし</td>
        </tr></table></article>
        """,
        encoding="utf-8",
    )
    app = create_app()

    response = _asgi_request(
        app,
        "GET",
        "/page",
        params={
            "page_path": relative_path.as_posix(),
            "old_site": str(old_site),
            "new_site": str(new_site),
            "db_path": str(tmp_path / "review.sqlite3"),
            "user": "Reviewer",
        },
    )

    assert response.status_code == 200
    assert (
        response.text.count('class="content-table-cell content-table-cell-changed"')
        == 1
    )
    assert '<div class="cell-diff-old">' in response.text
    assert '<div class="cell-diff-new">' in response.text
    assert '<ul class="table-cell-list table-cell-list-unordered">' in response.text
    assert '<ol class="table-cell-list table-cell-list-ordered">' in response.text
    assert '<li class="table-cell-list-item">' in response.text
    assert "<br>" in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "<script>alert(1)</script>" not in response.text
    assert "source-list" not in response.text
    assert "onclick" not in response.text
    assert "javascript:alert(1)" not in response.text
    assert response.text.count("変更なし") == 1
