"""配布台帳の変更検出と、過去版を保持する資料の実byte列を検証する。"""

from copy import deepcopy
import json
from pathlib import Path
import shutil
import sys

import pytest

import distribution_materials as materials
from relink_windows import extract_archive

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def candidate(tmp_path: Path) -> tuple[Path, dict, Path]:
    """tmp_pathへ正本と小さい固定取得物を用意し、独立した候補台帳を返す。"""
    root = tmp_path / "repository"
    ledger = materials.read_json(ROOT / materials.LEDGER)
    for name in (
        "pyproject.toml",
        "uv.lock",
        *materials.BUILD_INPUTS,
        "bin/distribution_materials.py",
        "bin/update_oss_inventory.py",
        *ledger["recipes"],
        "docs/distribution/pydantic-core-rust-policy.json",
        "docs/distribution/pydantic-core-Cargo.lock",
        "docs/audits/pydantic-core-windows-20261031.json",
    ):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    shutil.copytree(ROOT / materials.LICENSES, root / materials.LICENSES)
    payload = b"fixed source bytes"
    for review in ledger["reviews"]:
        review["state"] = "pending"
    ledger["assets"] = [
        {
            "id": "fixture",
            "filename": "source.tar.gz",
            "url": "https://example.com/source.tar.gz",
            "sha256": materials.digest(payload),
        }
    ]
    ledger["native_sources"] = []
    cache = tmp_path / "cache"
    path = materials.cached_asset(cache, ledger["assets"][0])
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    return root, ledger, cache


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize(
    "change",
    [
        "none",
        "wheel",
        "build",
        "notice",
        "app-license",
        "recipe",
        "dev-only",
        "app-version",
        "crlf",
    ],
)
def test_adr_sc_048_distribution_input_changes(
    candidate: tuple[Path, dict, Path], change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-048: candidateへchangeを加え、配布に影響する入力だけをオフライン検出する。"""
    root, ledger, _ = candidate

    def no_network(*args, **kwargs):
        """checkがネットワークを使った場合は検証を失敗させる。"""
        pytest.fail("offline check contacted the network")

    monkeypatch.setattr(materials, "urlopen", no_network)
    if change == "wheel":
        path = root / "uv.lock"
        url = ledger["inputs"]["python"]["lxml"]["wheels"][0]["url"]
        old_hash = ledger["inputs"]["python"]["lxml"]["wheels"][0]["hash"]
        text = path.read_text()
        assert url in text
        path.write_text(text.replace(old_hash, "sha256:" + "0" * 64))
    elif change == "build":
        path = root / materials.BUILD_INPUTS[0]
        path.write_text(path.read_text() + "\n# changed collection\n")
    elif change == "notice":
        path = root / materials.LICENSES / "lxml/00-LICENSE.txt"
        path.unlink()
    elif change == "app-license":
        # 本体許諾の変更も、第三者通知と同じく古い資料の流用を拒否する。
        path = root / "LICENSE"
        path.write_bytes(path.read_bytes() + b"\nchanged application terms\n")
    elif change == "recipe":
        path = root / "bin/distribution_materials.py"
        path.write_text(path.read_text() + "\n# changed source delivery recipe\n")
    elif change == "dev-only":
        path = root / "uv.lock"
        path.write_text(
            path.read_text().replace(
                'name = "black"\nversion = ',
                'name = "black"\nversion = "0.0.0"\nprevious_version = ',
            )
        )
    elif change == "app-version":
        path = root / "pyproject.toml"
        path.write_text(
            path.read_text().replace('version = "0.5.0"', 'version = "0.5.1"')
        )
    elif change == "crlf":
        for name in materials.BUILD_INPUTS:
            path = root / name
            path.write_bytes(
                path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            )
    if change in ("wheel", "build", "notice", "app-license", "recipe"):
        with pytest.raises(ValueError, match="入力が古い"):
            materials.validate_ledger(root, ledger)
    else:
        materials.validate_ledger(root, ledger)


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize(
    "change", ["unchanged", "whole-exe", "added", "removed", "changed"]
)
def test_adr_sc_048_distribution_component_diff(change: str) -> None:
    """ADR-SC-048: changeに応じた部品差分を検出し、全体exe hashの変更とは分ける。"""
    ledger = materials.read_json(ROOT / materials.LEDGER)
    audit = {
        "artifact_sha256": materials.digest(b"synthetic executable bytes"),
        "entries": [
            {"path": path, "sha256": sha256, "native": True}
            for path, sha256 in ledger["native_baseline"].items()
        ],
    }
    python_dll = next(
        item for item in audit["entries"] if item["path"].startswith("python")
    )
    if change == "whole-exe":
        audit["artifact_sha256"] = "0" * 64
    elif change == "added":
        audit["entries"].append(
            {"path": "unknown.dll", "native": True, "sha256": "0" * 64}
        )
    elif change == "removed":
        audit["entries"].remove(python_dll)
    elif change == "changed":
        python_dll["sha256"] = "0" * 64
    report = materials.compare_bundle(ledger, audit)
    assert report["artifact_sha256"] == audit["artifact_sha256"]
    assert bool(report["added"]) is (change == "added")
    assert bool(report["removed"]) is (change == "removed")
    assert bool(report["changed"]) is (change == "changed")
    assert report["distribution_approved"] is False
    assert report["pending_reviews"]


@pytest.mark.scenario("ADR-SC-048")
def test_adr_sc_048_distribution_archive_reuse(
    candidate: tuple[Path, dict, Path], tmp_path: Path
) -> None:
    """ADR-SC-048: candidateの取得物を再利用し、異なる新規版の追加後も過去版を検証できる。"""
    root, ledger, cache = candidate
    store = tmp_path / "store"
    first = materials.store_materials(root, ledger, cache, store, "v0.5.0-one")
    # 受領者がソースtarを開く前にも本体の許諾本文を照合できる。
    assert (first / "LICENSE").read_bytes() == (root / "LICENSE").read_bytes()
    assert materials.read_json(first / "manifest.json")["files"]["LICENSE"] == (
        materials.digest((root / "LICENSE").read_bytes())
    )
    original = (first / "manifest.json").read_bytes()
    assert materials.store_materials(root, ledger, cache, store, "v0.5.0-one") == first
    second = materials.store_materials(root, ledger, cache, store, "v0.5.0-two")
    assert second != first
    assert (first / "manifest.json").read_bytes() == original
    objects_before = len(list((store / "objects").iterdir()))
    attached = tmp_path / "artifact.exe"
    attached.write_bytes(b"new app binary")
    third = materials.store_materials(
        root, ledger, cache, store, "v0.5.1-three", (attached,), "1" * 40
    )
    record = json.loads((third / "distribution.json").read_text())
    assert record["source_commit"] == "1" * 40
    assert record["attachments"]["artifact.exe"] == materials.digest(b"new app binary")
    assert len(list((store / "objects").iterdir())) == objects_before + 2
    materials.verify_record(first)
    materials.verify_record(second)
    materials.verify_record(third)
    with pytest.raises(ValueError, match="上書きできない"):
        materials.store_materials(root, ledger, cache, store, "v0.5.0-one", (attached,))
    # recordsは独立して移送でき、objectディレクトリがなくても検証可能である。
    moved = tmp_path / "offline-recipient"
    shutil.copytree(first, moved)
    materials.verify_record(moved)


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize(
    "failure",
    [
        "missing-source",
        "bad-source",
        "missing-notice",
        "pending-review",
        "missing-record-file",
        "extra-record-file",
    ],
)
def test_adr_sc_048_distribution_refuses_incomplete_materials(
    candidate: tuple[Path, dict, Path], tmp_path: Path, failure: str
) -> None:
    """ADR-SC-048: candidateのfailureを検出し、不完全な資料や未確認構成の承認を拒否する。"""
    root, ledger, cache = candidate
    if failure in ("missing-source", "bad-source"):
        source = materials.cached_asset(cache, ledger["assets"][0])
        if failure == "missing-source":
            source.unlink()
        else:
            source.write_bytes(b"different source")
        with pytest.raises(ValueError, match="欠落またはhash不一致"):
            materials.verify_assets(cache, ledger)
    elif failure == "missing-notice":
        (root / materials.LICENSES / "lxml/00-LICENSE.txt").unlink()
        with pytest.raises(ValueError, match="入力が古い"):
            materials.store_materials(
                root, ledger, cache, tmp_path / "store", "incomplete"
            )
    elif failure == "pending-review":
        ledger["state"] = "approved"
        with pytest.raises(ValueError, match="未確認事項"):
            materials.validate_ledger(root, ledger)
    else:
        record = materials.store_materials(
            root, ledger, cache, tmp_path / "store", "valid"
        )
        if failure == "missing-record-file":
            # Windowsではread-only属性がunlinkを拒否するため、欠落を再現する前に解除する。
            (record / "README.txt").chmod(0o644)
            (record / "README.txt").unlink()
        else:
            (record / "unregistered").write_bytes(b"unexpected")
        with pytest.raises(ValueError, match="一覧が一致しない"):
            materials.verify_record(record)


@pytest.mark.scenario("ADR-SC-048")
def test_adr_sc_048_distribution_lock_asset_binding(
    candidate: tuple[Path, dict, Path],
) -> None:
    """ADR-SC-048: candidateの正本を更新しても、古いwheel取得物の流用を拒否する。"""
    root, ledger, _ = candidate
    original = materials.read_json(ROOT / materials.LEDGER)
    ledger["assets"] = deepcopy(original["assets"])
    ledger["assets"][-1]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="lockfileと異なる"):
        materials.validate_ledger(root, ledger)


@pytest.mark.scenario("ADR-SC-048")
def test_adr_sc_048_distribution_archive_path_safety(tmp_path: Path) -> None:
    """ADR-SC-048: tmp_pathへ細工したarchiveを用意し、外への書き込みを拒否する。"""
    import zipfile

    archive = tmp_path / "escape.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("../outside", b"invalid")
    with pytest.raises(ValueError, match="不正な資料パス"):
        extract_archive(archive, tmp_path / "extracted")
    assert not (tmp_path / "outside").exists()


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize(
    ("change", "changed_input"),
    [
        ("source", "assets"),
        ("build-wheel", "build_python:pyinstaller"),
        ("setuptools", "build_python:setuptools"),
        ("cpython", "python"),
        ("workflow", "file:.github/workflows/windows-tests.yml"),
    ],
)
def test_adr_sc_048_distribution_relink_reuse(change: str, changed_input: str) -> None:
    """ADR-SC-048: 成功証跡を再利用し、changeやSDK変更の要因を診断する。"""
    ledger = materials.read_json(ROOT / materials.LEDGER)
    environment = {"compiler": "v143", "sdk": "10.0.19041.0"}
    ledger["relink"] = {"state": "pending"}
    assert materials.relink_reasons(ledger, environment) == ["固定成功証跡が未登録"]
    ledger["relink"] = {
        "state": "verified",
        "input_key": materials.relink_key(ledger),
        "input_hashes": materials.relink_input_hashes(ledger),
        "environment": environment,
    }
    assert not materials.needs_relink(ledger, environment)
    assert materials.relink_reasons(ledger, {**environment, "sdk": "10.0.26100.0"}) == [
        "環境変更: sdk: '10.0.19041.0' -> '10.0.26100.0'"
    ]
    if change == "source":
        ledger["assets"][0]["sha256"] = "0" * 64
    elif change == "build-wheel":
        ledger["inputs"]["python"]["pyinstaller"]["wheels"][0]["hash"] = (
            "sha256:" + "0" * 64
        )
    elif change == "setuptools":
        ledger["inputs"]["python"]["setuptools"]["wheels"][0]["hash"] = (
            "sha256:" + "0" * 64
        )
    elif change == "cpython":
        ledger["inputs"]["runtime"][materials.WINDOWS_CPYTHON]["version"] = "3.14.999"
    else:
        ledger["inputs"]["files"][".github/workflows/windows-tests.yml"] = "0" * 64
    assert materials.needs_relink(ledger, environment)
    assert f"入力変更: {changed_input}" in materials.relink_reasons(ledger, environment)


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize("change", ["none", "missing", "key", "environment", "failed"])
def test_adr_sc_048_distribution_relink_report_integrity(
    candidate: tuple[Path, dict, Path], change: str
) -> None:
    """ADR-SC-048: candidateの固定成功証跡と台帳の対応をchange別に検証する。"""
    root, ledger, _ = candidate
    report_path = "docs/audits/relink-fixture.json"
    input_key = materials.relink_key(ledger)
    environment = {"sdk": "10.0.26100.0"}
    ledger["relink"] = {
        "state": "verified",
        "input_key": input_key,
        "environment": environment,
        "report": report_path,
    }
    report = {
        "input_key": input_key,
        "environment": environment,
        "original_rejected_probe": True,
        "modified_probe_passed": True,
        "modified_exe_http_passed": True,
    }
    if change == "key":
        report["input_key"] = "0" * 64
    elif change == "environment":
        report["environment"] = {"sdk": "10.0.19041.0"}
    elif change == "failed":
        report["modified_probe_passed"] = False
    if change != "missing":
        (root / report_path).write_bytes(materials.encoded(report))
        ledger["recipes"].append(report_path)
    materials.refresh_inputs(root, ledger)
    if change == "none":
        materials.validate_ledger(root, ledger)
    else:
        with pytest.raises(ValueError, match="固定成功証跡"):
            materials.validate_ledger(root, ledger)


@pytest.mark.scenario("ADR-SC-048")
def test_adr_sc_048_distribution_review_reuse(
    candidate: tuple[Path, dict, Path],
) -> None:
    """ADR-SC-048: candidateの入力変更で影響する確認だけを戻し、未変更ソースの確認を再利用する。"""
    root, ledger, _ = candidate
    review = ledger["reviews"][0]
    review.update(
        {
            "state": "verified",
            "evidence": "source bytes checked",
            "input_paths": [["assets"]],
        }
    )
    review["basis_sha256"] = materials.review_basis(ledger, review)
    materials.validate_ledger(root, ledger)
    path = root / materials.BUILD_INPUTS[0]
    path.write_text(path.read_text() + "\n# changed build input\n")
    materials.refresh_inputs(root, ledger)
    assert review["state"] == "verified"
    ledger["assets"][0]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="確認済み記録の入力が変わっている"):
        materials.validate_ledger(root, ledger)
    materials.refresh_inputs(root, ledger)
    assert review["state"] == "pending"
    # ランタイムを追加・更新しても、未変更のCPythonの確認は再利用する。
    component = {
        "id": "fixture-cpython",
        "state": "verified",
        "evidence": "CPython checked",
        "input_paths": [["inputs", "runtime", "CPython (Windows配布)"]],
    }
    component["basis_sha256"] = materials.review_basis(ledger, component)
    ledger["reviews"].append(component)
    manifest_path = root / materials.LICENSES / "manifest.json"
    manifest = materials.read_json(manifest_path)
    manifest["runtime"]["Node.js"]["version"] = "updated independently"
    manifest_path.write_bytes(materials.encoded(manifest))
    materials.refresh_inputs(root, ledger)
    assert component["state"] == "verified"
    manifest["runtime"]["CPython (Windows配布)"]["artifact_sha256"] = "0" * 64
    manifest_path.write_bytes(materials.encoded(manifest))
    materials.refresh_inputs(root, ledger)
    assert component["state"] == "pending"


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize("payload", [b"fixed source bytes", b"wrong upstream bytes"])
def test_adr_sc_048_distribution_fetch_hash(
    candidate: tuple[Path, dict, Path], payload: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-048: candidateの取得をpayloadで置換し、hash一致前の内容を正式cacheへ置かない。"""
    import io

    _, ledger, cache = candidate
    target = materials.cached_asset(cache, ledger["assets"][0])
    target.unlink()

    class Response(io.BytesIO):
        """固定URLのHTTP応答をオフラインで表現する。"""

        def geturl(self) -> str:
            """検証対象のHTTPS取得URLを返す。"""
            return "https://example.com/source.tar.gz"

    monkeypatch.setattr(materials, "urlopen", lambda *args, **kwargs: Response(payload))
    if payload == b"fixed source bytes":
        materials.fetch_assets(cache, ledger)
        materials.verify_assets(cache, ledger)
    else:
        with pytest.raises(ValueError, match="取得物のhash不一致"):
            materials.fetch_assets(cache, ledger)
        assert not target.exists()


@pytest.mark.scenario("ADR-SC-048")
def test_adr_sc_048_material_zip_roundtrip(
    candidate: tuple[Path, dict, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-SC-048: candidateのソース付き資料をZIPで運び、過去版・hash・未承認状態を保持する。"""
    root, ledger, cache = candidate
    record = materials.store_materials(
        root,
        ledger,
        cache,
        tmp_path / "store",
        "v0.5.0-first",
        source_commit="a" * 40,
        source_tree_clean=True,
        application_source=b"exact git archive bytes",
    )
    output = tmp_path / "release-materials.zip"
    materials.export_record(record, output)
    original = output.read_bytes()
    transported = extract_archive(output, tmp_path / "received")
    materials.verify_record(transported)
    assert (
        transported / "application/markup-diff-review-source.tar"
    ).read_bytes() == b"exact git archive bytes"
    assert (
        materials.read_json(transported / "distribution.json")["source_tree_clean"]
        is True
    )
    materials.export_record(record, output)
    assert output.read_bytes() == original
    other = materials.store_materials(
        root, ledger, cache, tmp_path / "store", "v0.5.0-other"
    )
    with pytest.raises(ValueError, match="上書き"):
        materials.export_record(other, output)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "distribution_materials",
            "--export-record",
            str(record),
            "--require-approved",
        ],
    )
    with pytest.raises(SystemExit) as failure:
        materials.main()
    assert failure.value.code == 1
