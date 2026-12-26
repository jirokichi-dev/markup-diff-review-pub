"""本文抽出とブロック分割シナリオを検証するテストである。"""

import json

import pytest
from bs4 import BeautifulSoup, Tag

from markup_diff_review.differ import diff_blocks
from markup_diff_review.extractor import annotate_original_html, extract_blocks
from markup_diff_review.models import (
    SourceNodeCodeLine,
    SourceNodeDiffAnnotation,
    SourceNodeDiffReason,
    SourceNodeGapAnnotation,
    SourceNodeTableCell,
    SourceNodeTextDiffSegment,
)


@pytest.mark.scenario("ADR-SC-031")
def test_adr_sc_031_serializes_original_reasons_as_inert_text() -> None:
    """ADR-SC-031: 変更理由を実行可能なHTMLへ変換せず注釈属性へ保持する。"""
    html = (
        '<html><body><article class="doc"><p onclick="original()">'
        '<a href="javascript:original()">Guide</a></p></article></body></html>'
    )
    paragraph = extract_blocks(html)[0]
    assert paragraph.source_node_id is not None
    reasons = (
        SourceNodeDiffReason(
            label='<img src=x onerror="dangerous()">のhref',
            old_value="javascript:dangerous()",
            new_value='safe.html" onclick="dangerous()',
        ),
        SourceNodeDiffReason(
            label="完全な属性",
            old_value="<script>dangerous()</script>",
            new_value=None,
            technical=True,
        ),
    )

    annotated = annotate_original_html(
        html,
        (
            SourceNodeDiffAnnotation(
                source_node_id=paragraph.source_node_id,
                diff_block_id="reason-diff",
                status="changed",
                target_index=1,
                reasons=reasons,
            ),
        ),
        stylesheet_url="/static/original-overlay.css?v=test",
    )
    document = BeautifulSoup(annotated, "lxml")
    target = document.select_one('[data-adr-diff-id="reason-diff"]')

    assert target is not None
    assert json.loads(str(target["data-adr-diff-reasons"])) == [
        {
            "label": reasons[0].label,
            "old": reasons[0].old_value,
            "new": reasons[0].new_value,
            "technical": False,
        },
        {
            "label": reasons[1].label,
            "old": reasons[1].old_value,
            "new": None,
            "technical": True,
        },
    ]
    assert document.select("script") == []
    assert document.select("img") == []
    assert len(document.select('a[href="javascript:original()"]')) == 1


@pytest.mark.scenario("ADR-SC-027")
def test_adr_sc_027_assigns_display_only_source_node_ids() -> None:
    """ADR-SC-027: 主要ブロックと可視本文へ再現可能な抽出元IDを付与する。"""
    html = """
    <html><body><nav><p>Noise</p></nav><article class="doc">
      <h1>Heading</h1>
      <p>Paragraph</p>
      <ul><li>Item</li></ul>
      <pre><code>print("code")</code></pre>
      <table><tr><td>Cell</td></tr></table>
      <figure><img src="image.png" alt="Image"></figure>
      <section><span>Custom visible text</span></section>
    </article></body></html>
    """

    first = extract_blocks(html)
    second = extract_blocks(html)

    assert [block.source_node_id for block in first] == [
        block.source_node_id for block in second
    ]
    assert all(block.source_node_id for block in first)
    assert len({block.source_node_id for block in first}) == len(first)
    assert {block.kind for block in first} >= {
        "heading",
        "paragraph",
        "list_item",
        "code",
        "table_row",
        "asset",
    }
    assert "Custom visible text" in {block.display_text for block in first}


@pytest.mark.scenario("ADR-SC-027")
def test_adr_sc_027_annotates_only_matching_original_nodes() -> None:
    """ADR-SC-027: 元HTMLでは対応するsource nodeだけへ安全な注釈を付ける。"""
    html = """
    <!doctype html><html><head><title>Original</title></head><body>
      <article class="doc"><h1>Same heading</h1><p>Changed paragraph</p></article>
    </body></html>
    """
    blocks = extract_blocks(html)
    paragraph = next(block for block in blocks if block.kind == "paragraph")
    assert paragraph.source_node_id is not None

    annotated = annotate_original_html(
        html,
        (
            SourceNodeDiffAnnotation(
                source_node_id=paragraph.source_node_id,
                diff_block_id="example.html:1:old:new",
                status="changed",
                target_index=1,
            ),
            SourceNodeDiffAnnotation(
                source_node_id="adr-source-missing",
                diff_block_id="missing",
                status="added",
                target_index=2,
            ),
        ),
        stylesheet_url="/static/original-overlay.css?v=test",
    )
    document = BeautifulSoup(annotated, "lxml")
    highlighted = document.select("[data-adr-diff-status]")

    assert len(highlighted) == 1
    assert highlighted[0].name == "p"
    assert highlighted[0].get("data-adr-source-node-id") == paragraph.source_node_id
    assert highlighted[0].get("data-adr-diff-id") == "example.html:1:old:new"
    assert highlighted[0].get("data-adr-diff-target") == "1"
    assert highlighted[0].get("aria-describedby") == "adr-diff-description-1"
    heading = document.select_one("h1")
    assert heading is not None
    assert heading.get("data-adr-diff-status") is None
    assert document.select_one(
        'link[data-adr-original-overlay-style][href="/static/original-overlay.css?v=test"]'
    )
    assert "変更差分" in document.get_text()


@pytest.mark.scenario("ADR-SC-032")
def test_adr_sc_032_inserts_missing_side_gap_markers_at_block_boundary() -> None:
    """ADR-SC-032: 片側にない追加・削除を隣接ブロック境界のガイドで示す。"""
    html = """
    <html><body><article class="doc">
      <h1>Heading</h1><p>Before</p><p>After</p>
    </article></body></html>
    """
    blocks = extract_blocks(html)
    before = next(block for block in blocks if block.display_text == "Before")
    after = next(block for block in blocks if block.display_text == "After")
    assert before.source_node_id is not None
    assert after.source_node_id is not None

    annotated = annotate_original_html(
        html,
        (
            SourceNodeGapAnnotation(
                source_node_id=before.source_node_id,
                placement="after",
                diff_block_id="deleted-diff",
                status="deleted",
                target_index=1,
            ),
            SourceNodeGapAnnotation(
                source_node_id=after.source_node_id,
                placement="before",
                diff_block_id="added-diff",
                status="added",
                target_index=2,
            ),
        ),
        stylesheet_url="/static/original-overlay.css?v=test",
    )
    document = BeautifulSoup(annotated, "lxml")
    article = document.select_one("article.doc")
    assert article is not None
    children = [child for child in article.children if isinstance(child, Tag)]
    assert [child.name for child in children] == ["h1", "p", "span", "span", "p"]
    markers = document.select(".adr-original-gap-marker[data-adr-diff-gap]")
    assert [marker.get("data-adr-diff-status") for marker in markers] == [
        "deleted",
        "added",
    ]
    assert [marker.get("data-adr-diff-target") for marker in markers] == ["1", "2"]
    assert [marker.get_text(strip=True) for marker in markers] == [
        "削除位置",
        "追加位置",
    ]
    assert all(marker.get("role") == "button" for marker in markers)
    assert "削除位置。選択すると同じ差分の詳細へ移動する。" in document.get_text()


@pytest.mark.scenario("ADR-SC-032")
def test_adr_sc_032_inserts_valid_gap_marker_row_inside_table() -> None:
    """ADR-SC-032: 表行の片側欠落は全列を覆う位置ガイド行で示す。"""
    html = """
    <html><body><article class="doc"><table>
      <tr><td colspan="2">Before</td><td>Value</td></tr>
      <tr><td>After</td><td>Value</td><td>Value</td></tr>
    </table></article></body></html>
    """
    rows = [block for block in extract_blocks(html) if block.kind == "table_row"]
    assert len(rows) == 2
    assert rows[1].source_node_id is not None

    annotated = annotate_original_html(
        html,
        (
            SourceNodeGapAnnotation(
                source_node_id=rows[1].source_node_id,
                placement="before",
                diff_block_id="deleted-table-row",
                status="deleted",
                target_index=1,
            ),
        ),
        stylesheet_url="/static/original-overlay.css?v=test",
    )
    document = BeautifulSoup(annotated, "lxml")
    gap_row = document.select_one("tr.adr-original-gap-row")
    marker = document.select_one(
        '.adr-original-gap-marker[data-adr-diff-id="deleted-table-row"]'
    )

    assert gap_row is not None
    assert gap_row.find_parent("table") is not None
    assert gap_row.select_one('td[colspan="3"]') is not None
    assert marker is not None
    assert marker.find_parent("tr") == gap_row


@pytest.mark.scenario("ADR-SC-028")
def test_adr_sc_028_annotates_inline_text_without_rebuilding_markup() -> None:
    """ADR-SC-028: 元インライン構造を維持して削除範囲だけを注釈する。"""
    html = """
    <html><body><article class="doc">
      <h2>設定値を<strong>手動</strong><em>保存する。</em><br>
        <a href="guide-old.html" title="Guide">旧ガイド</a>
        <a class="attachment" href="file-old.pdf" download>資料A</a>
      </h2>
    </article></body></html>
    """
    heading = extract_blocks(html)[0]
    assert heading.display_text == "設定値を 手動 保存する。 旧ガイド 資料A"
    assert heading.source_node_id is not None

    annotated = annotate_original_html(
        html,
        (
            SourceNodeDiffAnnotation(
                source_node_id=heading.source_node_id,
                diff_block_id="heading-diff",
                status="changed",
                target_index=1,
                inline_segments=(
                    SourceNodeTextDiffSegment("設定値を ", "unchanged"),
                    SourceNodeTextDiffSegment("手動", "deleted"),
                    SourceNodeTextDiffSegment(" 保存する。 ", "unchanged"),
                    SourceNodeTextDiffSegment("旧", "deleted"),
                    SourceNodeTextDiffSegment("ガイド 資料", "unchanged"),
                    SourceNodeTextDiffSegment("A", "deleted"),
                ),
            ),
        ),
        stylesheet_url="/static/original-overlay.css?v=test",
    )
    document = BeautifulSoup(annotated, "lxml")
    highlighted = document.select('[data-adr-inline-diff-status="deleted"]')

    assert [element.get_text() for element in highlighted] == ["手動", "旧", "A"]
    assert document.select_one("h2 > strong > .adr-original-inline-diff-deleted")
    assert document.select_one("h2 > em") is not None
    assert document.select_one("h2 > br") is not None
    guide = document.select_one('a[href="guide-old.html"]')
    attachment = document.select_one('a.attachment[href="file-old.pdf"][download]')
    assert guide is not None
    assert attachment is not None
    assert guide.select_one(".adr-original-inline-diff-deleted") is not None
    assert attachment.select_one(".adr-original-inline-diff-deleted") is not None
    assert all(element.name == "span" for element in highlighted)
    assert all(not element.has_attr("href") for element in highlighted)
    assert all(not element.has_attr("onclick") for element in highlighted)


@pytest.mark.scenario("ADR-SC-028")
def test_adr_sc_028_falls_back_when_normalized_text_does_not_match() -> None:
    """ADR-SC-028: 正規化本文が一致しない場合はブロック強調だけを残す。"""
    html = (
        '<html><body><article class="doc"><p>Original text</p></article></body></html>'
    )
    paragraph = extract_blocks(html)[0]
    assert paragraph.source_node_id is not None

    annotated = annotate_original_html(
        html,
        (
            SourceNodeDiffAnnotation(
                source_node_id=paragraph.source_node_id,
                diff_block_id="paragraph-diff",
                status="changed",
                target_index=1,
                inline_segments=(
                    SourceNodeTextDiffSegment("Different ", "unchanged"),
                    SourceNodeTextDiffSegment("text", "deleted"),
                ),
            ),
        ),
        stylesheet_url="/static/original-overlay.css?v=test",
    )
    document = BeautifulSoup(annotated, "lxml")
    block = document.select_one('[data-adr-diff-status="changed"]')

    assert block is not None
    assert block.get_text(strip=True) == "Original text"
    assert block.select("[data-adr-inline-diff-status]") == []


@pytest.mark.scenario("ADR-SC-029")
def test_adr_sc_029_annotates_plain_code_lines_as_safe_text() -> None:
    """ADR-SC-029: プレーンなコードへ実在行番号と状態を安全に付与する。"""
    html = """
    <html><body><article class="doc"><pre><code>same()
old(&quot;&lt;script&gt;&quot;)

removed()
</code></pre></article></body></html>
    """
    code_block = extract_blocks(html)[0]
    assert code_block.kind == "code"
    assert code_block.source_node_id is not None
    assert code_block.text.splitlines() == [
        "same()",
        'old("<script>")',
        "",
        "removed()",
    ]

    annotated = annotate_original_html(
        html,
        (
            SourceNodeDiffAnnotation(
                source_node_id=code_block.source_node_id,
                diff_block_id="code-diff",
                status="changed",
                target_index=1,
                code_lines=(
                    SourceNodeCodeLine("same()", 1, "unchanged"),
                    SourceNodeCodeLine('old("<script>")', 2, "changed"),
                    SourceNodeCodeLine("", 3, "unchanged"),
                    SourceNodeCodeLine("removed()", 4, "deleted"),
                ),
            ),
        ),
        stylesheet_url="/static/original-overlay.css?v=test",
    )
    document = BeautifulSoup(annotated, "lxml")
    code = document.select_one("pre > code")
    lines = document.select(".adr-original-code-line")

    assert code is not None
    assert [line.get("data-adr-code-line-number") for line in lines] == [
        "1",
        "2",
        "3",
        "4",
    ]
    assert [line.get("data-adr-code-line-status") for line in lines] == [
        "unchanged",
        "changed",
        "unchanged",
        "deleted",
    ]
    assert [line.get_text() for line in lines] == [
        "same()",
        'old("<script>")',
        "",
        "removed()",
    ]
    assert code.get_text() == 'same()\nold("<script>")\n\nremoved()\n'
    assert document.select("script") == []
    assert "&lt;script&gt;" in annotated
    assert document.select('[data-adr-code-line-status="placeholder"]') == []


@pytest.mark.scenario("ADR-SC-029")
def test_adr_sc_029_falls_back_for_syntax_highlighted_code() -> None:
    """ADR-SC-029: 複数DOMノードのコードはブロック強調だけへ戻す。"""
    html = """
    <html><body><article class="doc">
      <pre><code><span class="keyword">print</span>(&quot;old&quot;)</code></pre>
    </article></body></html>
    """
    code_block = extract_blocks(html)[0]
    assert code_block.source_node_id is not None
    code_lines = tuple(
        SourceNodeCodeLine(text, index, "changed")
        for index, text in enumerate(code_block.text.splitlines(), start=1)
    )

    annotated = annotate_original_html(
        html,
        (
            SourceNodeDiffAnnotation(
                source_node_id=code_block.source_node_id,
                diff_block_id="code-diff",
                status="changed",
                target_index=1,
                code_lines=code_lines,
            ),
        ),
        stylesheet_url="/static/original-overlay.css?v=test",
    )
    document = BeautifulSoup(annotated, "lxml")
    block = document.select_one('pre[data-adr-diff-status="changed"]')

    assert block is not None
    assert block.select_one("code > span.keyword") is not None
    assert block.select("[data-adr-code-line-status]") == []


@pytest.mark.scenario("ADR-SC-030")
def test_adr_sc_030_annotates_real_table_rows_cells_and_caption() -> None:
    """ADR-SC-030: 元の表構造を維持して実在する行・セル・表題だけを注釈する。"""
    html = """
    <html><body><article class="doc">
      <table class="tableblock original-table">
        <caption class="title">Table 1. Old title</caption>
        <thead><tr><th scope="col">Name</th><th scope="col">Detail</th></tr></thead>
        <tbody><tr><td rowspan="2">Alpha</td><td aria-label="元ラベル">
          <p>Old <a href="guide.html">guide</a><br>line</p>
          <ul><li>Item</li></ul><img src="image.png" alt="Image">
        </td></tr><tr><td colspan="1">Same</td></tr></tbody>
      </table>
      <table><caption class="title">Table 2. Next</caption>
        <tr><td>Second table</td></tr>
      </table>
    </article></body></html>
    """
    rows = tuple(block for block in extract_blocks(html) if block.kind == "table_row")
    assert len(rows) == 4
    assert all(row.source_node_id is not None for row in rows)

    annotated = annotate_original_html(
        html,
        (
            SourceNodeDiffAnnotation(
                source_node_id=rows[1].source_node_id or "",
                diff_block_id="first-table-cell",
                status="changed",
                target_index=1,
                table_row_index=1,
                table_cells=(SourceNodeTableCell(1, "changed"),),
                table_caption_status="changed",
            ),
            SourceNodeDiffAnnotation(
                source_node_id=rows[2].source_node_id or "",
                diff_block_id="first-table-other-row",
                status="unchanged",
                target_index=1,
                table_row_index=2,
                table_caption_status="changed",
            ),
            SourceNodeDiffAnnotation(
                source_node_id=rows[3].source_node_id or "",
                diff_block_id="second-table-cell",
                status="changed",
                target_index=2,
                table_row_index=0,
                table_cells=(SourceNodeTableCell(0, "changed"),),
            ),
        ),
        stylesheet_url="/static/original-overlay.css?v=test",
    )
    document = BeautifulSoup(annotated, "lxml")
    tables = document.select("table")
    first_rows = tables[0].select("tr")
    changed_cell = first_rows[1].select("td")[1]

    assert len(tables) == 2
    assert len(first_rows) == 3
    assert first_rows[1].get("data-adr-diff-status") == "changed"
    assert first_rows[2].get("data-adr-diff-status") is None
    assert changed_cell.get("data-adr-table-cell-status") == "changed"
    assert changed_cell.get("data-adr-table-row-number") == "2"
    assert changed_cell.get("data-adr-table-cell-number") == "2"
    assert "行 2、列 2、変更セル" in str(changed_cell.get("aria-label"))
    assert changed_cell.get("data-adr-original-aria-label") == "元ラベル"
    assert changed_cell.select_one('a[href="guide.html"]') is not None
    assert changed_cell.select_one("br") is not None
    assert changed_cell.select_one("ul > li") is not None
    assert changed_cell.select_one('img[src="image.png"][alt="Image"]') is not None
    assert first_rows[1].select_one('td[rowspan="2"]') is not None
    assert first_rows[2].select_one('td[colspan="1"]') is not None
    first_caption = tables[0].select_one("caption")
    assert first_caption is not None
    assert first_caption.get("data-adr-diff-status") == "changed"
    assert len(tables[0].select("caption[data-adr-diff-status]")) == 1
    assert tables[1].select_one('td[data-adr-table-cell-status="changed"]') is not None


@pytest.mark.scenario("ADR-SC-030")
def test_adr_sc_030_rejects_missing_or_duplicate_table_cells() -> None:
    """ADR-SC-030: セル番号を一意に対応できない場合は行枠だけへ戻す。"""
    html = "<html><body><article class='doc'><table><tr><td>A</td></tr></table></article></body></html>"
    row = extract_blocks(html)[0]
    assert row.source_node_id is not None

    annotated = annotate_original_html(
        html,
        (
            SourceNodeDiffAnnotation(
                source_node_id=row.source_node_id,
                diff_block_id="invalid-cell",
                status="changed",
                target_index=1,
                table_row_index=0,
                table_cells=(
                    SourceNodeTableCell(0, "changed"),
                    SourceNodeTableCell(0, "deleted"),
                    SourceNodeTableCell(2, "changed"),
                ),
            ),
        ),
        stylesheet_url="/static/original-overlay.css?v=test",
    )
    document = BeautifulSoup(annotated, "lxml")

    assert document.select_one('tr[data-adr-diff-status="changed"]') is not None
    assert document.select("[data-adr-table-cell-status]") == []


@pytest.mark.scenario("ADR-SC-002")
def test_adr_sc_002_extracts_article_doc_and_excludes_navigation() -> None:
    """ADR-SC-002: article.docを優先し、ナビゲーション要素を除外することを検証する。"""
    html = """
    <html>
      <body>
        <main><p>main should not win</p></main>
        <article class="doc">
          <header><p>header noise</p></header>
          <nav><p>nav noise</p></nav>
          <h1>Selected title</h1>
          <p>Selected paragraph</p>
          <footer><p>footer noise</p></footer>
        </article>
      </body>
    </html>
    """

    blocks = extract_blocks(html)

    assert [(block.kind, block.text) for block in blocks] == [
        ("heading", "Selected title"),
        ("paragraph", "Selected paragraph"),
    ]


@pytest.mark.scenario("ADR-SC-002")
def test_adr_sc_002_applies_custom_body_and_exclusion_selectors() -> None:
    """ADR-SC-002: 個別の本文候補と除外をCSSセレクターで評価する。"""
    html = """
    <article class="doc"><p>Default article</p></article>
    <main>
      <section><p>Fallback section</p></section>
      <div><section data-content="guide">
        <h2>Guide</h2>
        <div><p>Visible detail</p><p class="draft">Draft detail</p></div>
        <p data-role="related">Related links</p>
      </section></div>
    </main>
    """

    blocks = extract_blocks(
        html,
        body_selectors=("#missing", 'main div > section[data-content="guide"]', "main"),
        excluded_selectors=('div > p.draft, p[data-role="related"]',),
    )

    assert [(block.kind, block.text) for block in blocks] == [
        ("heading", "Guide"),
        ("paragraph", "Visible detail"),
    ]


@pytest.mark.scenario("ADR-SC-003")
def test_adr_sc_003_splits_antora_body_into_review_blocks() -> None:
    """ADR-SC-003: 見出し、段落、リスト、表、コードをブロック化できることを検証する。"""
    html = """
    <article class="doc">
      <h2>Heading</h2>
      <p>Paragraph text</p>
      <ul>
        <li>First item</li>
        <li>Second item</li>
      </ul>
      <table>
        <tr><th>Name</th><th>Value</th></tr>
        <tr><td>Alpha</td><td>1</td></tr>
      </table>
      <pre><code>print("hello")
print("world")</code></pre>
    </article>
    """

    blocks = extract_blocks(html)

    assert [(block.kind, block.text) for block in blocks] == [
        ("heading", "Heading"),
        ("paragraph", "Paragraph text"),
        ("list_item", "First item"),
        ("list_item", "Second item"),
        ("table_row", "Name | Value"),
        ("table_row", "Alpha | 1"),
        ("code", 'print("hello")\nprint("world")'),
    ]
    assert blocks[4].cells == ("Name", "Value")
    assert blocks[4].cell_roles == ("header", "header")
    assert blocks[4].table_index == 0
    assert blocks[4].row_index == 0
    assert blocks[5].cells == ("Alpha", "1")
    assert blocks[5].cell_roles == ("data", "data")
    assert blocks[5].table_index == 0
    assert blocks[5].row_index == 1


@pytest.mark.scenario("ADR-SC-003")
def test_adr_sc_003_preserves_heading_levels_for_display_and_comparison() -> None:
    """ADR-SC-003: h1からh6までのレベルを表示用かつ比較用に保持する。"""
    html = """
    <article class="doc">
      <h1>Level 1</h1>
      <h2>Level 2</h2>
      <h3>Level 3</h3>
      <h4>Level 4</h4>
      <h5>Level 5</h5>
      <h6>Level 6</h6>
      <p>Paragraph</p>
    </article>
    """

    blocks = extract_blocks(html)

    assert [block.heading_level for block in blocks] == [1, 2, 3, 4, 5, 6, None]
    assert [block.kind for block in blocks[:6]] == ["heading"] * 6


@pytest.mark.scenario("ADR-SC-045")
def test_adr_sc_045_preserves_six_long_heading_levels_as_display_context() -> None:
    """ADR-SC-045: h1-h6の長文階層だけを見出し位置として全文保持する。"""
    headings = tuple(character * 200 for character in "階ＡＢＣＤＥ")
    html = f"""
    <article class="doc">
      <p>見出し前</p>
      <h1>{headings[0]}</h1><h2>{headings[1]}</h2><h3>{headings[2]}</h3>
      <h4>{headings[3]}</h4><h5>{headings[4]}</h5><h6>{headings[5]}</h6>
      <p>最深部</p>
      <h7>独自h7</h7>
      <p>独自h7の後</p>
    </article>
    """

    blocks = extract_blocks(html)

    assert blocks[0].heading_path == ()
    deepest = next(block for block in blocks if block.text == "最深部")
    assert deepest.heading_path == headings
    assert all(len(heading) == 200 for heading in deepest.heading_path)
    custom = next(block for block in blocks if block.text == "独自h7")
    after_custom = next(block for block in blocks if block.text == "独自h7の後")
    assert custom.kind != "heading"
    assert custom.heading_level is None
    assert custom.heading_path == headings
    assert after_custom.heading_path == headings


@pytest.mark.scenario("ADR-SC-015")
def test_adr_sc_015_extracts_heading_anchor_and_suppresses_self_link() -> None:
    """ADR-SC-015: 見出しIDを抽出し、Antora自己リンクだけを通常リンクから除外する。"""
    html = """
    <article class="doc">
      <h2 id="old-anchor">
        <a class="anchor" href="#old-anchor"></a>
        Heading <a href="guide.html" title="Guide">Guide</a>
      </h2>
    </article>
    """

    (heading,) = extract_blocks(html)

    assert heading.kind == "heading"
    assert heading.heading_anchor_id == "old-anchor"
    assert heading.text == (
        'Heading Guide [link text="Guide" href="guide.html" title="Guide"]'
    )
    assert heading.legacy_diff_id_text == (
        'Heading Guide [link href="#old-anchor"] '
        '[link text="Guide" href="guide.html" title="Guide"]'
    )
    assert heading.display_text == "Heading Guide"
    assert len(heading.inline_references) == 1
    assert heading.inline_references[0].href == "guide.html"


@pytest.mark.scenario("ADR-SC-016")
def test_adr_sc_016_extracts_auxiliary_and_custom_visible_text_without_duplicates() -> (
    None
):
    """ADR-SC-016: 補助本文と独自HTML可視本文をDOM順かつ重複なしで抽出する。"""
    html = """
    <article class="doc">
      <div id="footnotes">
        <div class="footnote" id="_footnotedef_1">
          <a href="#_footnoteref_1">1</a>. Old footnote body
        </div>
      </div>
      <dl><dt>Old term</dt><dd><p>Same description.</p></dd></dl>
      <div class="stemblock"><div class="content">\\[sqrt(4) = 2\\]</div></div>
      <details>
        <summary>Old collapsible title</summary>
        <div class="content"><p>Same collapsible body.</p></div>
      </details>
      <div class="quoteblock">
        <blockquote><p>Same quotation body.</p></blockquote>
        <div class="attribution">— Old Author<br><cite>Old Source</cite></div>
      </div>
      <section class="custom-widget">
        <div>Old custom message</div>
        <button type="button" onclick="alert('ignored')">Old button label</button>
        <p>Known paragraph</p>
        <script>dangerousScript()</script>
        <style>.dangerous { display: block; }</style>
        <template>Template text</template>
        <noscript>Noscript text</noscript>
        <div hidden>Hidden text</div>
        <div aria-hidden="true">ARIA hidden text</div>
      </section>
    </article>
    """

    blocks = extract_blocks(html)
    display_texts = [block.display_text for block in blocks]

    assert display_texts == [
        "1 . Old footnote body",
        "Old term",
        "Same description.",
        r"\[sqrt(4) = 2\]",
        "Old collapsible title",
        "Same collapsible body.",
        "Same quotation body.",
        "— Old Author Old Source",
        "Old custom message",
        "Old button label",
        "Known paragraph",
    ]
    assert display_texts.count("Known paragraph") == 1
    all_text = " ".join(block.text for block in blocks)
    assert "onclick" not in all_text
    assert "dangerousScript" not in all_text
    assert "Hidden text" not in all_text
    assert "ARIA hidden text" not in all_text


@pytest.mark.scenario("ADR-SC-017")
def test_adr_sc_017_extracts_inline_semantics_in_dom_order() -> None:
    """ADR-SC-017: インライン要素の意味と通常テキストをDOM順に抽出する。"""
    html = """
    <article class="doc">
      <p>Before <strong onclick="ignored()">bold</strong><br>after
        <a href="guide.html" onclick="ignored()"><em>Guide</em></a>
        <span class="image"><img src="marker.svg" alt="Marker" onerror="ignored()"></span>
        <span class="icon" aria-label="Note" onmouseover="ignored()">
          <i class="fa fa-heart" aria-hidden="true"></i>
        </span> End
      </p>
    </article>
    """

    block = extract_blocks(html)[0]

    assert [
        (segment.kind, segment.text) for segment in block.inline_comparison_segments
    ] == [
        ("text", "Before"),
        ("strong_start", ""),
        ("text", "bold"),
        ("strong_end", ""),
        ("line_break", ""),
        ("text", "after"),
        ("reference_start", 'link text="Guide" href="guide.html"'),
        ("emphasis_start", ""),
        ("text", "Guide"),
        ("emphasis_end", ""),
        ("reference_end", ""),
        ("media", 'image src="marker.svg" alt="Marker"'),
        (
            "icon",
            'icon class="icon" aria-label="Note" child1_class="fa fa-heart"',
        ),
        ("text", "End"),
    ]
    assert block.display_text == (
        'Before bold after Guide End [image src="marker.svg" alt="Marker"] '
        '[icon class="icon" aria-label="Note" child1_class="fa fa-heart"]'
    )
    comparison_text = " ".join(
        segment.text for segment in block.inline_comparison_segments
    )
    assert "onclick" not in comparison_text
    assert "onerror" not in comparison_text
    assert "onmouseover" not in comparison_text


@pytest.mark.scenario("ADR-SC-017")
def test_adr_sc_017_detects_nested_font_awesome_icon_change() -> None:
    """ADR-SC-017: 標準的なicon wrapper内のFont Awesome class変更を検出する。"""
    old_html = """
    <article class="doc"><p>State
      <span class="icon"><i class="fa fa-heart" aria-hidden="true"></i></span>
    </p></article>
    """
    new_html = """
    <article class="doc"><p>State
      <span class="icon"><i class="fa fa-star" aria-hidden="true"></i></span>
    </p></article>
    """

    old_block = extract_blocks(old_html)[0]
    new_block = extract_blocks(new_html)[0]
    diffs = diff_blocks("component/page.html", [old_block], [new_block])

    assert 'child1_class="fa fa-heart"' in old_block.text
    assert 'child1_class="fa fa-star"' in new_block.text
    assert [diff.status for diff in diffs] == ["changed"]


@pytest.mark.scenario("ADR-SC-018")
def test_adr_sc_018_extracts_normalized_block_structure_metadata() -> None:
    """ADR-SC-018: リスト、コード、表、区切りの構造情報を固定キーへ正規化する。"""
    html = """
    <article class="doc">
      <div class="ulist"><ul class="disc"><li>Same item</li></ul></div>
      <div class="listingblock">
        <div class="title">Source title <span hidden>hidden</span></div>
        <div class="content"><pre class="highlight"><code
          class="language-Python hljs" data-lang="Python">print("same")</code></pre></div>
      </div>
      <table class="tableblock layout-class" style="width: 100%">
        <caption class="title">Table 3. Table title</caption>
        <colgroup><col style="width: 50%"><col style="width: 50%"></colgroup>
        <tbody>
          <tr><td class="tableblock" colspan="2">Combined cell</td></tr>
          <tr><td>Left</td><td>Right</td></tr>
        </tbody>
      </table>
      <hr class="layout-class">
      <div class="pagebreak" style="color: red; page-break-after: always"></div>
      <div id="footnotes"><hr><div class="footnote" id="_footnotedef_1">Note</div></div>
    </article>
    """

    blocks = extract_blocks(html)
    by_kind = {block.kind: block for block in blocks if block.kind != "separator"}
    table_rows = [block for block in blocks if block.kind == "table_row"]
    separators = [block for block in blocks if block.kind == "separator"]

    assert {
        metadata.key: metadata.value
        for metadata in by_kind["list_item"].structure_metadata
    } == {"list_kind": "unordered"}
    assert {
        metadata.key: metadata.value for metadata in by_kind["code"].structure_metadata
    } == {"code_title": "Source title", "code_language": "python"}
    assert len(table_rows) == 2
    assert all(
        {metadata.key: metadata.value for metadata in row.structure_metadata}
        == {"table_title": "Table title", "table_column_count": "2"}
        for row in table_rows
    )
    table = table_rows[0]
    assert tuple(
        {metadata.key: metadata.value for metadata in cell_metadata}
        for cell_metadata in table.cell_structure_metadata
    ) == (
        {"cell_role": "data", "cell_rowspan": "1", "cell_colspan": "2"},
    )
    assert [block.display_text for block in separators] == ["水平線", "改ページ"]
    assert [block.structure_metadata[0].value for block in separators] == [
        "horizontal_rule",
        "page_break",
    ]


@pytest.mark.scenario("ADR-SC-018")
def test_adr_sc_018_ignores_unrelated_layout_classes_and_styles() -> None:
    """ADR-SC-018: AsciiDocの意味に無関係なclassとstyleを比較値へ含めない。"""
    old_html = """
    <article class="doc">
      <ul class="disc old-layout"><li style="color: red">Same item</li></ul>
      <div class="listingblock old-layout"><div class="title">Same title</div>
        <pre class="old-highlight"><code data-lang="python">print("same")</code></pre></div>
      <table class="tableblock old-layout" style="width: 50%">
        <caption class="title">Table 1. Same table</caption><colgroup><col></colgroup>
        <tr><td class="old-cell" style="text-align: left">Same cell</td></tr>
      </table>
      <div style="break-after: avoid"><span>First</span><span>Second</span></div>
    </article>
    """
    new_html = """
    <article class="doc">
      <ul class="square new-layout"><li style="color: blue">Same item</li></ul>
      <div class="listingblock new-layout"><div class="title">Same title</div>
        <pre class="new-highlight"><code class="language-python">print("same")</code></pre></div>
      <table class="tableblock new-layout" style="width: 100%">
        <caption class="title">Table 1. Same table</caption><colgroup><col></colgroup>
        <tr><td class="new-cell" style="text-align: right">Same cell</td></tr>
      </table>
      <div style="color: red"><span>First</span><span>Second</span></div>
    </article>
    """

    old_blocks = extract_blocks(old_html)
    new_blocks = extract_blocks(new_html)

    assert diff_blocks("component/page.html", old_blocks, new_blocks) == ()


@pytest.mark.scenario("ADR-SC-019")
def test_adr_sc_019_extracts_nested_list_items_with_display_hierarchy() -> None:
    """ADR-SC-019: 入れ子リストを重複しない項目単位と階層情報へ分ける。"""
    html = """
    <article class="doc"><ul>
      <li><p>Parent item</p><ul>
        <li><p>Child one <span class="image"><img src="child.png" alt="child"></span></p></li>
        <li><p>Child two</p><ol><li><p>Grandchild</p></li></ol></li>
      </ul></li>
      <li><p>Second parent</p></li>
    </ul></article>
    """

    list_items = [block for block in extract_blocks(html) if block.kind == "list_item"]

    assert [block.text for block in list_items] == [
        "Parent item",
        'Child one [image src="child.png" alt="child"]',
        "Child two",
        "Grandchild",
        "Second parent",
    ]
    assert [block.list_depth for block in list_items] == [1, 2, 2, 3, 1]
    assert [block.list_path for block in list_items] == [
        (1,),
        (1, 1),
        (1, 2),
        (1, 2, 1),
        (2,),
    ]
    assert [block.list_kind for block in list_items] == [
        "unordered",
        "unordered",
        "unordered",
        "ordered",
        "unordered",
    ]
    assert list_items[0].image_dependencies == ()
    assert [dependency.source for dependency in list_items[1].image_dependencies] == [
        "child.png"
    ]


@pytest.mark.scenario("ADR-SC-003")
def test_adr_sc_003_extracts_non_text_and_reference_blocks() -> None:
    """ADR-SC-003: 非テキスト要素と参照属性をブロック化できることを検証する。"""
    html = """
    <article class="doc">
      <p>
        See <a href="guide.html" title="Guide">Guide</a>
        <span class="icon"><i class="fa fa-check"></i></span>.
      </p>
      <div class="imageblock">
        <div class="content">
          <img src="_images/arch.png" alt="Architecture" width="640">
        </div>
        <div class="title">Architecture overview</div>
      </div>
      <figure>
        <img src="flow.svg" alt="Flow">
        <figcaption>Flow diagram</figcaption>
      </figure>
      <div class="videoblock">
        <div class="content">
          <iframe src="demo.html" title="Demo"></iframe>
        </div>
      </div>
      <div class="admonitionblock warning">
        <table>
          <tr>
            <td class="icon"><div class="title">Warning</div></td>
            <td class="content">Check <a href="config.html">config</a>.</td>
          </tr>
        </table>
      </div>
      <a href="_attachments/spec.pdf" download>Download spec</a>
    </article>
    """

    blocks = extract_blocks(html)

    assert [(block.kind, block.text) for block in blocks] == [
        (
            "paragraph",
            'See Guide . [link text="Guide" href="guide.html" title="Guide"] '
            '[icon class="icon" child1_class="fa fa-check"]',
        ),
        (
            "asset",
            'image class="imageblock" img src="_images/arch.png" '
            'alt="Architecture" width="640" caption="Architecture overview"',
        ),
        (
            "asset",
            'image img src="flow.svg" alt="Flow" caption="Flow diagram"',
        ),
        (
            "asset",
            'video class="videoblock" iframe src="demo.html" title="Demo"',
        ),
        (
            "admonition",
            'admonition type="warning" title="Warning" content="Check config . '
            '[link text=\\"config\\" href=\\"config.html\\"]"',
        ),
        (
            "reference",
            'attachment text="Download spec" href="_attachments/spec.pdf" download=""',
        ),
    ]
    assert blocks[1].asset_kind == "image"
    assert blocks[1].asset_src == "_images/arch.png"
    assert blocks[1].asset_alt == "Architecture"
    assert blocks[1].asset_title is None
    assert blocks[1].asset_caption == "Architecture overview"
    assert blocks[2].asset_kind == "image"
    assert blocks[2].asset_src == "flow.svg"
    assert blocks[2].asset_alt == "Flow"
    assert blocks[2].asset_caption == "Flow diagram"
    assert blocks[0].display_text == (
        'See Guide . [icon class="icon" child1_class="fa fa-check"]'
    )
    assert [segment.kind for segment in blocks[0].display_segments] == [
        "text",
        "link",
        "text",
    ]
    assert blocks[0].inline_references[0].href == "guide.html"
    assert blocks[0].inline_references[0].title == "Guide"
    assert blocks[4].display_text == "Warning Check config ."
    assert blocks[5].display_text == "Download spec"
    assert blocks[5].inline_references[0].kind == "attachment"


@pytest.mark.scenario("ADR-SC-003")
def test_adr_sc_003_keeps_natural_link_text_and_table_cell_positions() -> None:
    """ADR-SC-003: 比較用サマリーと自然なリンク表示データを分離できることを検証する。"""
    html = """
    <article class="doc">
      <p>
        Read <a href="overview.html" title="Overview">概要</a> and
        <a href="api.html" target="_blank" rel="noopener">API</a>.
      </p>
      <table>
        <tr><th>項目</th><th>参照</th></tr>
        <tr>
          <td>導入</td>
          <td><a href="start.html" type="text/html">はじめに</a></td>
        </tr>
      </table>
    </article>
    """

    paragraph, header_row, data_row = extract_blocks(html)

    assert paragraph.text == (
        'Read 概要 and API . [link text="概要" href="overview.html" '
        'title="Overview"] [link text="API" href="api.html" target="_blank" '
        'rel="noopener"]'
    )
    assert paragraph.display_text == "Read 概要 and API ."
    assert [reference.ordinal for reference in paragraph.inline_references] == [1, 2]
    assert [reference.href for reference in paragraph.inline_references] == [
        "overview.html",
        "api.html",
    ]
    assert header_row.display_cells == ("項目", "参照")
    assert data_row.cells == (
        "導入",
        'はじめに [link text="はじめに" href="start.html" type="text/html"]',
    )
    assert data_row.display_cells == ("導入", "はじめに")
    table_reference = data_row.inline_references[0]
    assert (
        table_reference.table_index,
        table_reference.row_index,
        table_reference.cell_index,
    ) == (0, 1, 1)
    assert data_row.cell_display_segments[1][0].kind == "link"


@pytest.mark.scenario("ADR-SC-022")
def test_adr_sc_022_extracts_table_cell_block_structure() -> None:
    """ADR-SC-022: 表セルの段落・リスト・改行を意味セグメントへ変換する。"""
    html = """
    <article class="doc">
      <table><tr>
        <td>
          <p>導入<br><a href="guide.html">ガイド</a></p>
          <ul><li>項目A<ul><li>子項目</li></ul></li><li>項目B</li></ul>
        </td>
        <td>変更なし</td>
      </tr></table>
    </article>
    """

    row = extract_blocks(html)[0]
    display_segments = row.cell_display_segments[0]
    comparison_segments = row.cell_inline_comparison_segments[0]

    assert row.display_cells == ("導入 ガイド 項目A 子項目 項目B", "変更なし")
    assert [segment.kind for segment in display_segments] == [
        "paragraph_start",
        "text",
        "line_break",
        "link",
        "paragraph_end",
        "list_start",
        "list_item_start",
        "text",
        "list_start",
        "list_item_start",
        "text",
        "list_item_end",
        "list_end",
        "list_item_end",
        "list_item_start",
        "text",
        "list_item_end",
        "list_end",
    ]
    assert [
        segment.text for segment in display_segments if segment.kind == "list_start"
    ] == ["unordered", "unordered"]
    assert any(segment.kind == "paragraph_start" for segment in comparison_segments)
    assert any(segment.kind == "line_break" for segment in comparison_segments)
    assert [
        segment.text for segment in comparison_segments if segment.kind == "list_start"
    ] == ["unordered", "unordered"]
    assert [segment.kind for segment in row.inline_comparison_segments].count(
        "table_cell_start"
    ) == 2
    assert row.inline_references[0].href == "guide.html"
    assert (
        next(
            segment for segment in display_segments if segment.kind == "link"
        ).reference_index
        == 0
    )
