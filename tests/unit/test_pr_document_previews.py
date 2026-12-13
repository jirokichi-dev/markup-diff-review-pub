"""公開条件、最新PRの再照合と不正なPages入力の拒否を検証する。"""

import hashlib
import json
from pathlib import Path
import shutil
from zipfile import ZipFile

import pytest

import pr_document_previews as preview
from markup_diff_review.review_package import write_review_package

SITE = preview.Site("owner/repository", "1" * 40, "https://owner.github.io/repository")


def _pull_row(number: int, *, private: bool = False) -> dict:
    """numberとforkの公開範囲privateを持つ、合成のGitHub PR応答を返す。"""
    return {
        "number": number,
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
        return _bundle(scratch / "preview.zip", pull)

    monkeypatch.setattr(preview, "make_package", make_stub)
    source = tmp_path / "pages-site"
    source.mkdir()
    (source / "index.html").write_text("Existing site", encoding="utf-8")
    before = preview.published_pulls(SITE)
    assert set(before) == {1, 2}
    first = tmp_path / "first"
    preview.assemble(SITE, before, source, first, Path("cli"))
    assert {path.name for path in (first / "pr").iterdir()} == {"1", "2"}

    pages[0][0]["base"]["sha"] = "4" * 40
    changed = preview.published_pulls(SITE)
    assert changed[1].base == "4" * 40
    assert preview.snapshot(SITE, before) != preview.snapshot(SITE, changed)
    second = tmp_path / "second"
    lines = preview.assemble(SITE, changed, source, second, Path("cli"))
    assert (
        lines[0] == f"- PR #1 <{SITE.url}/pr/1/> (base: {'4' * 40}, head: {'3' * 40})"
    )
    assert {path.name for path in (second / "pr").iterdir()} == {"1", "2"}

    pages[0][0].update(state="closed", merged_at="2026-01-01T00:00:00Z")
    merged = preview.published_pulls(SITE)
    assert merged[1] == preview.Pull(1, changed[1].base, changed[1].head, merged=True)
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
    assert (fourth / "index.html").read_text(encoding="utf-8") == "Existing site"


@pytest.mark.scenario("ADR-SC-053")
def test_adr_sc_053_rejects_unpublishable_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-053: 予期しないファイル、異なるSHA、能動SVGを公開しない。"""
    pull = preview.Pull(1, "2" * 40, "3" * 40)
    other = preview.Pull(2, "2" * 40, "4" * 40)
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
