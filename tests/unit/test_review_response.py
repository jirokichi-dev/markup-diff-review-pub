"""編集可能ZIPのスナップショット・返却履歴・DB取込を検証する。"""

from contextlib import closing
from dataclasses import asdict, replace
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
from zipfile import ZipFile

import pytest

from markup_diff_review.repository import CommentRepository
from markup_diff_review.review_response import (
    ResponseBaseline,
    ResponseComment,
    ResponseOperation,
    ResponsePage,
    ReviewResponse,
    ReviewResponseError,
)
from markup_diff_review.server import (
    ReviewState,
    build_page_detail,
    export_review_package_to_path,
)


def _response(
    baseline: ResponseBaseline, *operations: ResponseOperation
) -> ReviewResponse:
    """baselineとoperationsを実際の返却JSON形式で検証して返す。"""
    return ReviewResponse.parse(
        json.dumps(
            {
                "format_version": "1.0",
                "comparison_id": baseline.comparison_id,
                "baseline_sha256": baseline.sha256,
                "operations": [asdict(operation) for operation in operations],
            }
        ).encode()
    )


@pytest.mark.scenario("ADR-SC-059")
def test_adr_sc_059_response_import_transaction(tmp_path: Path) -> None:
    """ADR-SC-059: 登録済み比較への追加・編集・再適用・競合時の原子性を確認する。"""
    repository = CommentRepository(tmp_path / "review.sqlite3")
    existing = repository.add_comment(
        "alpha.html", "alpha-diff", "既存", author="Original"
    )
    repository.resolve_comment(existing.id)
    existing = repository.get_comment(existing.id)
    baseline = ResponseBaseline(
        f"cmp_{uuid4().hex}",
        (
            ResponsePage(
                "alpha.html", ("alpha-diff",), (ResponseComment.from_comment(existing),)
            ),
            ResponsePage("beta.html", ("beta-diff",), ()),
        ),
    )
    repository.register_review_export(baseline)
    new_id = str(uuid4())
    add = ResponseOperation(
        new_id,
        f"new-{new_id}",
        None,
        "add",
        "beta.html",
        "beta-diff",
        "新規",
        "Reviewer",
        "2026-12-29T09:00:00.000Z",
    )
    edit = ResponseOperation(
        str(uuid4()),
        f"base-{existing.id}",
        None,
        "edit",
        "alpha.html",
        "alpha-diff",
        "変更",
        None,
        "2026-12-29T09:01:00.000Z",
    )
    edit_new = ResponseOperation(
        str(uuid4()),
        add.comment_key,
        add.operation_id,
        "edit",
        add.page_path,
        add.diff_block_id,
        "新規を編集",
        None,
        "2026-12-29T09:02:00.000Z",
    )
    response = _response(baseline, add, edit, edit_new)
    other = CommentRepository(tmp_path / "other.sqlite3")
    with pytest.raises(ReviewResponseError, match="does not belong"):
        other.import_review_response(response)
    legacy_path = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(legacy_path)) as connection, connection:
        connection.execute("CREATE TABLE legacy (value TEXT)")
    legacy_bytes = legacy_path.read_bytes()
    with pytest.raises(ReviewResponseError, match="does not belong"):
        CommentRepository(legacy_path, initialize=False).import_review_response(
            response
        )
    assert legacy_path.read_bytes() == legacy_bytes
    with pytest.raises(ReviewResponseError, match="unknown difference"):
        repository.import_review_response(
            _response(baseline, replace(add, diff_block_id="unknown"))
        )
    assert repository.import_review_response(response) == (3, 0)
    assert repository.import_review_response(response) == (0, 3)
    assert repository.get_comment(existing.id) == replace(
        existing, body=edit.body, updated_at=edit.timestamp
    )
    (added,) = repository.list_comments("beta.html")
    assert added.body == edit_new.body
    assert added.created_at == add.timestamp and added.updated_at == edit_new.timestamp
    assert added.status == "open" and added.author == add.author
    # 再返却の追加編集は既適用操作の再適用を避けつつ現在の状態を確認する。
    edit_again = replace(
        edit_new,
        operation_id=str(uuid4()),
        previous_operation_id=edit_new.operation_id,
        body="再変更",
        timestamp="2026-12-29T09:03:00.000Z",
    )
    assert repository.import_review_response(
        _response(baseline, add, edit, edit_new, edit_again)
    ) == (1, 3)
    assert repository.get_comment(added.id).body == "再変更"
    with pytest.raises(ReviewResponseError, match="different content"):
        repository.import_review_response(
            _response(baseline, replace(add, body="改変"))
        )
    # 競合より前にある別コメント追加もロールバックする。
    unrelated_id = str(uuid4())
    unrelated = replace(
        add, operation_id=unrelated_id, comment_key=f"new-{unrelated_id}"
    )
    concurrent = replace(
        edit, operation_id=str(uuid4()), body="別のレビュー担当者の変更"
    )
    with pytest.raises(ReviewResponseError, match="changed or been deleted"):
        repository.import_review_response(_response(baseline, unrelated, concurrent))
    assert repository.list_comments("beta.html") == (repository.get_comment(added.id),)
    with pytest.raises(ReviewResponseError, match="Invalid comment operation"):
        _response(baseline, replace(add, body=" "))


@pytest.mark.scenario("ADR-SC-059")
def test_adr_sc_059_editable_package_export(tmp_path: Path) -> None:
    """ADR-SC-059: 編集可能形式の基準情報と出力元DB、従来ZIPの分離を確認する。"""
    old = tmp_path / "old"
    new = tmp_path / "new"
    for site, text in ((old, "旧"), (new, "新")):
        site.mkdir()
        (site / "alpha.html").write_text(
            f'<article class="doc"><h1>見出し</h1><p>{text}本文</p></article>',
            encoding="utf-8",
        )
    state = ReviewState(
        old,
        new,
        tmp_path / "review.sqlite3",
        "Reviewer",
        settings_path=tmp_path / "settings.sqlite3",
    )
    detail = build_page_detail(state, "alpha.html")
    diff_id = next(
        block.block_id for block in detail.diff_blocks if block.status != "unchanged"
    )
    repository = CommentRepository(state.db_path)
    existing = repository.add_comment("alpha.html", diff_id, "既存", author="Reviewer")
    editable = tmp_path / "editable.zip"
    readonly = tmp_path / "readonly.zip"
    export_review_package_to_path(editable, state, editable=True)
    export_review_package_to_path(readonly, state)
    with ZipFile(editable) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format_version"] == "2.0"
        assert manifest["pages"][0]["comments"][0]["comment_id"] == str(existing.id)
        baseline_json = (
            archive.read("assets/review-response-data.js")
            .decode()
            .removeprefix("globalThis.reviewResponseBaseline = ")
            .removesuffix(";\n")
        )
        data = json.loads(baseline_json)
        assert data["baseline_sha256"] == manifest["baseline_sha256"]
        baseline = ResponseBaseline.from_serialized(json.dumps(data))
        assert baseline.sha256 == manifest["baseline_sha256"]
        assert str(tmp_path) not in baseline_json
        assert repository.import_review_response(_response(baseline)) == (0, 0)
        assert b"data-review-editable" in archive.read("index.html")
        assert b"connect-src 'none'" in archive.read("index.html")
    with ZipFile(readonly) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format_version"] == "1.0"
        assert "baseline_sha256" not in manifest
        assert "comment_id" not in manifest["pages"][0]["comments"][0]
        assert "assets/review-response.js" not in archive.namelist()
        assert b"data-review-editable" not in archive.read("index.html")
    with closing(sqlite3.connect(state.db_path)) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM review_response_exports"
        ).fetchone() == (1,)
    with pytest.raises(ValueError):
        export_review_package_to_path(editable, state, editable=True)
    with closing(sqlite3.connect(state.db_path)) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM review_response_exports"
        ).fetchone() == (1,)


@pytest.mark.scenario("ADR-SC-059")
def test_adr_sc_059_cli_editable_export_and_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-059: CLIの明示的な編集可能ZIP出力と返却取込を確認する。"""
    import typer
    from typer.testing import CliRunner
    from markup_diff_review import cli as cli_module

    def unexpected_start(*_args: object, **_kwargs: object) -> None:
        """ZIP出力・返却時にWebサーバーを起動したら失敗させる。"""
        pytest.fail("Unexpected web server start")

    monkeypatch.setattr(cli_module, "run_server", unexpected_start)
    app = typer.Typer(add_completion=False)
    app.command()(cli_module.main)
    old, new = tmp_path / "old", tmp_path / "new"
    for root, text in ((old, "Before"), (new, "After")):
        root.mkdir()
        (root / "guide.html").write_text(
            f"<article class=doc><p>{text}</p></article>", encoding="utf-8"
        )
    database = tmp_path / "review.sqlite3"
    destination = tmp_path / "editable.zip"
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            str(old),
            str(new),
            "--db",
            str(database),
            "--log-file",
            str(tmp_path / "run.log"),
            "--export-zip",
            str(destination),
        ],
    )
    assert result.exit_code == 0, result.output
    with ZipFile(destination) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["format_version"] == "2.0"
    comment_id = str(uuid4())
    operation = ResponseOperation(
        comment_id,
        f"new-{comment_id}",
        None,
        "add",
        "guide.html",
        manifest["pages"][0]["diff_block_ids"][0],
        "返却コメント",
        "Reviewer",
        "2026-12-29T02:00:00Z",
    )
    response_path = tmp_path / "response.json"
    response_path.write_text(
        json.dumps(
            {
                "format_version": "1.0",
                "comparison_id": manifest["comparison_id"],
                "baseline_sha256": manifest["baseline_sha256"],
                "operations": [asdict(operation)],
            }
        ),
        encoding="utf-8",
    )
    result = runner.invoke(
        app, ["--import-review-response", str(response_path), "--db", str(database)]
    )
    assert result.exit_code == 0, result.output
    assert "1 applied, 0 skipped" in result.output
    assert (
        CommentRepository(database).list_comments("guide.html")[0].body
        == "返却コメント"
    )
    assert runner.invoke(app, ["--editable-zip"]).exit_code != 0
    assert runner.invoke(app, ["--read-only-zip"]).exit_code != 0
    legacy_destination = tmp_path / "legacy.zip"
    result = runner.invoke(
        app,
        [
            str(old),
            str(new),
            "--db",
            str(database),
            "--log-file",
            str(tmp_path / "run.log"),
            "--export-zip",
            str(legacy_destination),
            "--editable-zip",
        ],
    )
    assert result.exit_code == 0, result.output
    with ZipFile(legacy_destination) as archive:
        assert json.loads(archive.read("manifest.json"))["format_version"] == "2.0"
