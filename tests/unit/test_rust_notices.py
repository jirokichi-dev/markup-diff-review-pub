"""Rust内包依存の通知と親wheelの更新漏れをオフラインで検証する。"""

import json
from pathlib import Path
import shutil

import pytest

import update_rust_notices as rust

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.scenario("ADR-SC-048")
@pytest.mark.parametrize(
    "change", ["none", "line-endings", "same-version-wheel", "policy", "lock", "notice"]
)
def test_adr_sc_048_rust_notice_input_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """ADR-SC-048: tmp_pathのchangeで親wheel・policy・lock・通知の不整合を検出する。"""
    for relative in (Path("uv.lock"), rust.POLICY, rust.REPORT, rust.CARGO_LOCK):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    shutil.copytree(ROOT / rust.LICENSES, tmp_path / rust.LICENSES)

    def no_network(*args, **kwargs):
        """オフライン検証中に取得処理を呼ばないことを確認する。"""
        pytest.fail("Rust check contacted the network")

    monkeypatch.setattr(rust, "fetch_assets", no_network)
    if change == "line-endings":
        for path in [
            tmp_path / rust.CARGO_LOCK,
            *(tmp_path / rust.LICENSES).rglob("*"),
        ]:
            if path.is_file():
                path.write_bytes(
                    path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                )
    elif change == "same-version-wheel":
        wheel = rust.parent_assets(tmp_path)[1]
        path = tmp_path / "uv.lock"
        path.write_text(path.read_text().replace(wheel["sha256"], "0" * 64))
    elif change == "policy":
        path = tmp_path / rust.POLICY
        policy = json.loads(path.read_text())
        policy["rust_version"] += "-changed"
        path.write_text(json.dumps(policy))
    elif change == "lock":
        with (tmp_path / rust.CARGO_LOCK).open("a") as stream:
            stream.write("\n# changed\n")
    elif change == "notice":
        path = next(
            (tmp_path / rust.LICENSES / "runtime/rust-pydantic-core").rglob("*LICENSE*")
        )
        path.unlink()
    if change in {"none", "line-endings"}:
        rust.check(tmp_path)
    else:
        with pytest.raises((ValueError, FileNotFoundError)):
            rust.check(tmp_path)


@pytest.mark.scenario("ADR-SC-048")
def test_adr_sc_048_rust_dependency_roles() -> None:
    """ADR-SC-048: 通常・build・proc macroと共通依存を分け、devだけの依存へ到達しない。"""
    packages = [
        {
            "id": name,
            "targets": [{"kind": ["proc-macro" if name == "macro" else "lib"]}],
        }
        for name in ("root", "runtime", "macro", "shared", "build", "dev")
    ]

    def dependency(name: str, kind: str | None = None) -> dict:
        """name/kindをCargo metadata形式の依存辺へ変換する。"""
        return {"pkg": name, "dep_kinds": [{"kind": kind}]}

    metadata = {
        "packages": packages,
        "resolve": {
            "root": "root",
            "nodes": [
                {
                    "id": "root",
                    "deps": [
                        dependency("runtime"),
                        dependency("macro"),
                        dependency("build", "build"),
                        dependency("dev", "dev"),
                    ],
                },
                {"id": "runtime", "deps": [dependency("shared")]},
                {"id": "macro", "deps": [dependency("shared")]},
                {"id": "build", "deps": []},
                {"id": "shared", "deps": []},
                {"id": "dev", "deps": []},
            ],
        },
    }
    roles = rust.dependency_roles(metadata)
    assert roles["runtime"] == {"runtime"}
    assert roles["macro"] == {"build"}
    assert roles["build"] == {"build"}
    assert roles["shared"] == {"runtime", "build"}
    assert "dev" not in roles
