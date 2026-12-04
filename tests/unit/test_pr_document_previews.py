"""公開条件、最新PRの再照合と不正なPages入力の拒否を検証する。"""

import hashlib
from pathlib import Path
import shutil
from zipfile import ZipFile

import pytest

import pr_document_previews as preview
from markup_diff_review.review_package import write_review_package

SITE = preview.Site("owner/repository", "1" * 40, "https://owner.github.io/repository")


def _pull_row(number: int, *, state: str = "open", private: bool = False) -> dict:
    """number、state、privateを反映した、合成のGitHub PR応答を返す。"""
    return {
        "number": number,
        "state": state,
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
        files={**dict.fromkeys(preview._REQUIRED, b"test"), **(more_files or {})},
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
    """ADR-SC-053: fork、競合する更新、クローズ、古い実行と既存サイトを照合する。"""
    pages = [[_pull_row(1), _pull_row(2)], [_pull_row(3, private=True)]]
    monkeypatch.setattr(preview, "github", lambda *args, **kwargs: pages)

    def make_stub(cli: Path, remote: str, pull: preview.Pull, scratch: Path) -> Path:
        """CLIを置き換え、公開可能なpullのZIPをscratchに返す。"""
        assert remote == "https://github.com/owner/repository.git"
        return _bundle(scratch / "preview.zip", pull)

    monkeypatch.setattr(preview, "make_package", make_stub)
    source = tmp_path / "pages-site"
    source.mkdir()
    (source / "index.html").write_text("Existing site", encoding="utf-8")
    before = preview.open_pulls(SITE)
    assert set(before) == {1, 2}
    first = tmp_path / "first"
    preview.assemble(SITE, before, source, first, Path("cli"))
    assert {path.name for path in (first / "pr").iterdir()} == {"1", "2"}

    pages[0][0]["base"]["sha"] = "4" * 40
    changed = preview.open_pulls(SITE)
    assert changed[1].base == "4" * 40
    assert preview.snapshot(SITE, before) != preview.snapshot(SITE, changed)
    second = tmp_path / "second"
    lines = preview.assemble(SITE, changed, source, second, Path("cli"))
    assert (
        lines[0] == f"- PR #1 <{SITE.url}/pr/1/> (base: {'4' * 40}, head: {'3' * 40})"
    )
    assert {path.name for path in (second / "pr").iterdir()} == {"1", "2"}

    pages[0][0]["state"] = "closed"
    after = preview.open_pulls(SITE)
    assert preview.snapshot(SITE, changed) != preview.snapshot(SITE, after)
    third = tmp_path / "third"
    preview.assemble(SITE, after, source, third, Path("cli"))
    assert not (third / "pr/1").exists()
    assert (third / "pr/2/index.html").is_file()
    assert (third / "index.html").read_text(encoding="utf-8") == "Existing site"


@pytest.mark.scenario("ADR-SC-053")
def test_adr_sc_053_rejects_unpublishable_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-053: 予期しないファイル、異なるSHA、能動SVGを公開しない。"""
    pull = preview.Pull(1, "2" * 40, "3" * 40)
    other = preview.Pull(2, "2" * 40, "4" * 40)
    mismatch = _bundle(tmp_path / "mismatch.zip", other)
    with pytest.raises(ValueError, match="comparison metadata"):
        preview.extract_package(mismatch, tmp_path / "wrong", pull)

    injected = tmp_path / "injected.zip"
    shutil.copyfile(mismatch, injected)
    with ZipFile(injected, "a") as archive:
        archive.writestr("../outside.html", b"invalid entry")
    with pytest.raises(ValueError, match="Unexpected review ZIP entry"):
        preview.extract_package(injected, tmp_path / "invalid", other)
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
