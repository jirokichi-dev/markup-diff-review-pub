"""公開条件、最新PRの再照合と不正なPages入力の拒否を検証する。"""

import hashlib
import json
from pathlib import Path
import shutil
from zipfile import ZipFile

from bs4 import BeautifulSoup
import pytest

import pr_document_previews as preview
from markup_diff_review.review_package import write_review_package

SITE = preview.Site("owner/repository", "1" * 40, "https://owner.github.io/repository")


def _pull_row(number: int, *, private: bool = False) -> dict:
    """numberとforkの公開範囲privateを持つ、合成のGitHub PR応答を返す。"""
    return {
        "number": number,
        "title": f"PR {number} title",
        "state": "open",
        "merged_at": None,
        "base": {
            "sha": "2" * 40,
            "repo": {"full_name": SITE.repository, "private": False},
        },
        "head": {
            "sha": "3" * 40,
            "repo": {"full_name": "fork/docs", "private": private},
        },
    }


def _bundle(
    path: Path, pull: preview.Pull, *, more_files: dict[str, bytes] | None = None
) -> Path:
    """pullの比較情報とmore_filesを持つ小さな閲覧専用ZIPをpathへ書く。"""
    write_review_package(
        path,
        comparison_id="test",
        created_at="2026-01-01T00:00:00Z",
        comparison_mode="git_revisions",
        comparison_metadata={
            "before_ref": pull.base,
            "after_ref": pull.head,
            "before_commit": pull.base,
            "after_commit": pull.head,
        },
        pages=[],
        files={
            **dict.fromkeys(preview._REQUIRED, b"test"),
            "index.html": b'<section class="panel review-package-summary"></section>',
            **(more_files or {}),
        },
    )
    return path


def _assert_preview_sizes(page: BeautifulSoup, root: Path, numbers: list[int]) -> None:
    """pageの容量表示をrootの公開ファイルと、対象PRのnumbersから照合する。"""
    sizes = [
        sum(
            len(path.read_bytes())
            for path in (root / "pr" / str(number)).rglob("*")
            if path.is_file()
        )
        for number in numbers
    ]
    assert page.select("thead th")[-1].get_text() == "Size (MB)"
    rows = page.select("tbody tr")
    assert [row.select("td")[-1].get_text() for row in rows] == [
        f"{size / 1_000_000:.2f}" for size in sizes
    ]
    total = page.select_one('section[aria-label="Published pull request previews"] p')
    assert total is not None
    assert total.get_text() == f"Total: {sum(sizes) / 1_000_000:.2f} MB"


@pytest.mark.scenario("ADR-SC-053")
def test_adr_sc_053_checks_public_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-SC-053: リポジトリ・Pages・既定ブランチの公開条件が揃う場合だけ進む。"""
    endpoints = {
        "repos/owner/repository": {"visibility": "private", "default_branch": "main"},
        "repos/owner/repository/branches/main": {"commit": {"sha": SITE.revision}},
        "repos/owner/repository/pages": {
            "public": True,
            "build_type": "workflow",
            "html_url": SITE.url,
        },
    }
    monkeypatch.setattr(preview, "github", endpoints.__getitem__)
    assert preview.public_site(SITE.repository, SITE.revision) is None
    endpoints["repos/owner/repository"]["visibility"] = "public"
    assert preview.public_site(SITE.repository, "2" * 40) is None
    assert preview.public_site(SITE.repository, SITE.revision) == SITE
    endpoints["repos/owner/repository/pages"]["public"] = False
    assert preview.public_site(SITE.repository, SITE.revision) is None
    del endpoints["repos/owner/repository/pages"]
    assert preview.public_site(SITE.repository, SITE.revision) is None


@pytest.mark.scenario("ADR-SC-053")
def test_adr_sc_053_reconciles_all_live_previews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-053: 更新、マージ後の固定SHA、未マージクローズと既存サイトを照合する。"""
    pages = [[_pull_row(1), _pull_row(2)], [_pull_row(3, private=True)]]
    pages[1][0].update(state="closed", merged_at="2026-01-01T00:00:00Z")

    def list_pulls(endpoint: str, *, paginate: bool) -> list:
        """endpointとpaginateがマージ済みPRを含む一覧を要求することを確認する。"""
        assert (
            endpoint
            == f"repos/{SITE.repository}/pulls?state=all&sort=created&direction=asc&per_page=100"
        )
        assert paginate
        return pages

    monkeypatch.setattr(preview, "github", list_pulls)

    def make_stub(cli: Path, remote: str, pull: preview.Pull, scratch: Path) -> Path:
        """CLIを置き換え、公開可能なpullのZIPをscratchに返す。"""
        assert remote == "https://github.com/owner/repository.git"
        size = pull.number * 1_000_000 + (50_000 if pull.base == "4" * 40 else 0)
        return _bundle(
            scratch / "preview.zip", pull, more_files={"assets/app.css": b"a" * size}
        )

    monkeypatch.setattr(preview, "make_package", make_stub)
    source = tmp_path / "pages-site"
    source.mkdir()
    existing = b"<!doctype html><html><body><h1>Existing site</h1></body></html>"
    (source / "index.html").write_bytes(existing)
    (source / "asset.txt").write_text("Existing asset", encoding="utf-8")
    before = preview.published_pulls(SITE)
    assert set(before) == {1, 2}
    first = tmp_path / "first"
    preview.assemble(SITE, before, source, first, Path("cli"))
    assert {path.name for path in (first / "pr").iterdir()} == {"1", "2"}
    first_page = BeautifulSoup((first / "index.html").read_bytes(), "html.parser")
    rows = first_page.select("tbody tr")
    assert [row.select("td")[1].get_text() for row in rows] == [
        "PR 1 title",
        "PR 2 title",
    ]
    assert [link["href"] for link in rows[0].select("a")] == [
        f"{SITE.url}/pr/1/",
        f"https://github.com/{SITE.repository}/commit/{before[1].base}",
        f"https://github.com/{SITE.repository}/commit/{before[1].head}",
    ]
    assert [cell.get_text() for cell in rows[0].select("td")[:-1]] == [
        "#1",
        before[1].title,
        before[1].base,
        before[1].head,
    ]
    assert first_page.select_one("body > h1") is not None
    assert (first / "asset.txt").read_text(encoding="utf-8") == "Existing asset"
    _assert_preview_sizes(first_page, first, [1, 2])

    title = '更新 <img src=x onerror="alert(1)"> & documentation'
    pages[0][0]["title"] = title
    renamed = preview.published_pulls(SITE)
    assert renamed[1].title == title
    assert renamed[1].base == before[1].base
    assert renamed[1].head == before[1].head
    assert preview.snapshot(SITE, before) != preview.snapshot(SITE, renamed)

    pages[0][0]["base"]["sha"] = "4" * 40
    changed = preview.published_pulls(SITE)
    assert changed[1].base == "4" * 40
    assert preview.snapshot(SITE, renamed) != preview.snapshot(SITE, changed)
    second = tmp_path / "second"
    lines = preview.assemble(SITE, changed, source, second, Path("cli"))
    assert (
        lines[0] == f"- PR #1 <{SITE.url}/pr/1/> (base: {'4' * 40}, head: {'3' * 40})"
    )
    assert {path.name for path in (second / "pr").iterdir()} == {"1", "2"}
    second_page = BeautifulSoup((second / "index.html").read_bytes(), "html.parser")
    rows = second_page.select("tbody tr")
    assert len(rows) == 2
    assert rows[0].select("td")[1].get_text() == title
    assert rows[0].select("td")[2].get_text() == changed[1].base
    assert rows[0].select("td")[2].select("a")[0]["href"] == (
        f"https://github.com/{SITE.repository}/commit/{changed[1].base}"
    )
    assert not rows[0].select("img")
    _assert_preview_sizes(second_page, second, [1, 2])
    assert rows[0].select("td")[-1].get_text() == "1.05"

    pages[0][0].update(state="closed", merged_at="2026-01-01T00:00:00Z")
    merged = preview.published_pulls(SITE)
    assert merged[1] == preview.Pull(
        1, changed[1].base, changed[1].head, title, merged=True
    )
    assert preview.snapshot(SITE, changed) != preview.snapshot(SITE, merged)
    third = tmp_path / "third"
    preview.assemble(SITE, merged, source, third, Path("cli"))
    index = (third / "pr/1/index.html").read_bytes()
    assert b'href="https://github.com/owner/repository/pull/1"' in index
    manifest = json.loads((third / "pr/1/manifest.json").read_bytes())
    assert manifest["comparison"]["before_commit"] == changed[1].base
    assert manifest["comparison"]["after_commit"] == changed[1].head
    record = next(row for row in manifest["files"] if row["path"] == "index.html")
    assert record["size"] == len(index)
    assert record["sha256"] == hashlib.sha256(index).hexdigest()
    _assert_preview_sizes(
        BeautifulSoup((third / "index.html").read_bytes(), "html.parser"),
        third,
        [1, 2],
    )

    later_site = preview.Site(SITE.repository, "5" * 40, SITE.url)
    pages[0][1]["base"]["sha"] = later_site.revision
    later = preview.published_pulls(later_site)
    assert later[1] == merged[1]
    assert later[2].base == later_site.revision
    pages[0][1]["state"] = "closed"
    removed = preview.published_pulls(later_site)
    assert preview.snapshot(later_site, later) != preview.snapshot(later_site, removed)
    fourth = tmp_path / "fourth"
    preview.assemble(later_site, removed, source, fourth, Path("cli"))
    assert (fourth / "pr/1/index.html").read_bytes() == index
    assert not (fourth / "pr/2").exists()
    fourth_page = BeautifulSoup((fourth / "index.html").read_bytes(), "html.parser")
    rows = fourth_page.select("tbody tr")
    assert len(rows) == 1
    assert [cell.get_text() for cell in rows[0].select("td")[:-1]] == [
        "#1",
        title,
        merged[1].base,
        merged[1].head,
    ]
    assert fourth_page.select_one("body > h1") is not None
    assert (source / "index.html").read_bytes() == existing
    _assert_preview_sizes(fourth_page, fourth, [1])


@pytest.mark.scenario("ADR-SC-053")
def test_adr_sc_053_preview_total_uses_unrounded_bytes(tmp_path: Path) -> None:
    """ADR-SC-053: 全PRの容量は表示用に丸める前のバイト数を合計する。"""
    pulls = [preview.Pull(n, "2" * 40, "3" * 40, f"PR {n}") for n in (1, 2)]
    for pull in pulls:
        directory = tmp_path / "pr" / str(pull.number)
        (directory / "assets").mkdir(parents=True)
        (directory / "index.html").write_bytes(b"a" * 1000)
        (directory / "assets" / "app.css").write_bytes(
            b"a" * (pull.number * 1_000_000 + 3000)
        )
    # プレビュー外の既存サイトの資産は合計へ含めない。
    (tmp_path / "asset.bin").write_bytes(b"a" * 1_000_000)
    index = tmp_path / "index.html"
    preview.add_preview_index(index, SITE, pulls)
    page = BeautifulSoup(index.read_bytes(), "html.parser")
    assert [row.select("td")[-1].get_text() for row in page.select("tbody tr")] == [
        "1.00",
        "2.00",
    ]
    total = page.select_one('section[aria-label="Published pull request previews"] p')
    assert total is not None
    assert total.get_text() == "Total: 3.01 MB"


@pytest.mark.scenario("ADR-SC-053")
def test_adr_sc_053_rejects_unpublishable_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-053: 予期しないファイル、異なるSHA、能動SVGを公開しない。"""
    pull = preview.Pull(1, "2" * 40, "3" * 40, "Rejected PR")
    other = preview.Pull(2, "2" * 40, "4" * 40, "Published PR")
    mismatch = _bundle(tmp_path / "mismatch.zip", other)
    with pytest.raises(ValueError, match="comparison metadata"):
        preview.extract_package(mismatch, tmp_path / "wrong", SITE, pull)

    injected = tmp_path / "injected.zip"
    shutil.copyfile(mismatch, injected)
    with ZipFile(injected, "a") as archive:
        archive.writestr("../outside.html", b"invalid entry")
    with pytest.raises(ValueError, match="Unexpected review ZIP entry"):
        preview.extract_package(injected, tmp_path / "invalid", SITE, other)
    assert not (tmp_path / "outside.html").exists()

    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg"><animate attributeName="href"/></svg>'
    )
    name = f"assets/images/{hashlib.sha256(svg).hexdigest()}.svg"

    def make_stub(cli: Path, remote: str, pr: preview.Pull, scratch: Path) -> Path:
        """PR 1へ能動SVGを混ぜ、同じバッチのPR 2へ通常のZIPを返す。"""
        return _bundle(
            scratch / "data.zip", pr, more_files={name: svg} if pr == pull else None
        )

    monkeypatch.setattr(preview, "make_package", make_stub)
    dest = tmp_path / "site"
    lines = preview.assemble(
        SITE, {1: pull, 2: other}, Path("unused-site"), dest, Path("cli")
    )
    assert "validation failed" in lines[0]
    assert not (dest / "pr/1").exists()
    assert (dest / "pr/2/index.html").is_file()
    top = BeautifulSoup((dest / "index.html").read_bytes(), "html.parser")
    rows = top.select("tbody tr")
    assert len(rows) == 1
    assert rows[0].select("td")[1].get_text() == other.title
    assert rows[0].select("a")[0]["href"] == f"{SITE.url}/pr/2/"
    _assert_preview_sizes(top, dest, [2])


@pytest.mark.scenario("ADR-SC-053")
def test_adr_sc_053_preserves_existing_top_page_with_no_previews(
    tmp_path: Path,
) -> None:
    """ADR-SC-053: 0件のときも既存HTMLと空状態をトップページに表示する。"""
    source = tmp_path / "pages-site"
    source.mkdir()
    original = (
        b'<!doctype html>\r\n<html lang="en"><body><h1>Existing site</h1>\r\n'
        b'<script>const example = "</body>";</script>\r\n'
        b"</body></html><!-- </body> -->\r\n"
    )
    (source / "index.html").write_bytes(original)
    destination = tmp_path / "site"
    assert preview.assemble(SITE, {}, source, destination, Path("cli")) == []
    content = (destination / "index.html").read_bytes()
    page = BeautifulSoup(content, "html.parser")
    section = page.select_one("body > section")
    assert section is not None
    assert [p.get_text() for p in section.select("p")] == [
        "No PR document previews are available.",
        "Total: 0.00 MB",
    ]
    start = content.index(b"\n<section aria-label=")
    end = content.index(b"</section>\n") + len(b"</section>\n")
    assert content[:start] + content[end:] == original

    default = tmp_path / "default"
    preview.assemble(SITE, {}, tmp_path / "absent", default, Path("cli"))
    top = BeautifulSoup((default / "index.html").read_bytes(), "html.parser")
    heading = top.select_one("body > h1")
    assert heading is not None
    assert heading.get_text() == "PR document previews"
    assert "No PR document previews are available." in top.get_text()
    assert "Total: 0.00 MB" in top.get_text()
