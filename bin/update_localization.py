"""gettextカタログをソースから同期し、実行用資産と翻訳の整合性を検証する。"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from io import BytesIO
import json
from pathlib import Path
import re

from babel.messages.catalog import Catalog
from babel.messages.extract import DEFAULT_KEYWORDS, extract_from_dir
from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po, write_po

SOURCE = Path(__file__).resolve().parents[1] / "src" / "markup_diff_review"
LOCALES = SOURCE / "locales"
METHODS = (
    ("**.py", "python"),
    ("templates/**.html", "jinja2"),
    ("static/**.js", "javascript"),
)
TEMPLATE_DATE = datetime(2000, 1, 1, tzinfo=UTC)
HEADER = "# Markup Diff Review message catalog.\n# This file is distributed under the MIT License."
PLACEHOLDER = re.compile(r"%\(([a-zA-Z_][a-zA-Z_0-9]*)\)([sd])")


def extract_catalog() -> tuple[Catalog, list[str]]:
    """引数なしで翻訳テンプレートとJSが参照するメッセージIDを返す。"""
    catalog = Catalog(header_comment=HEADER, creation_date=TEMPLATE_DATE, fuzzy=False)
    javascript = set()
    for path, line, message, comments, context in extract_from_dir(
        SOURCE,
        method_map=METHODS,
        keywords={**DEFAULT_KEYWORDS, "translate": None},
        comment_tags=("TRANSLATORS:",),
        strip_comment_tags=True,
    ):
        catalog.add(
            message,
            locations=[(Path(path).as_posix(), line)],
            auto_comments=comments,
            context=context,
        )
        if path.endswith(".js"):
            if not isinstance(message, str) or context is not None:
                raise ValueError(f"Unsupported JavaScript message at {path}:{line}")
            javascript.add(message)
    return catalog, sorted(javascript)


def po_bytes(catalog: Catalog) -> bytes:
    """catalogを時刻・行番号の変動を抑えたPO形式に変換する。"""
    output = BytesIO()
    write_po(output, catalog, width=100, sort_output=True, include_lineno=False)
    return output.getvalue().rstrip(b"\n") + b"\n"


def compile_catalog(catalog: Catalog) -> tuple[bytes, list[str]]:
    """catalogをMOへ変換し、欠けた訳文と形式エラーを報告する。"""
    missing = []
    for message in tuple(catalog):
        if not message.id:
            continue
        translations = (
            (message.string,) if isinstance(message.string, str) else message.string
        )
        if message.fuzzy or not translations or not all(translations):
            missing.append(str(message.id))
            catalog.delete(message.id, context=message.context)
            continue
        source = message.id if isinstance(message.id, str) else message.id[0]
        expected = set(PLACEHOLDER.findall(source))
        if any(set(PLACEHOLDER.findall(value)) != expected for value in translations):
            raise ValueError(
                f"Invalid placeholders in {catalog.locale}: {message.id!r}"
            )
    errors = list(catalog.check())
    if errors:
        raise ValueError(f"Invalid translations in {catalog.locale}: {errors!r}")
    output = BytesIO()
    write_mo(output, catalog)
    return output.getvalue(), missing


def update_assets(check: bool) -> int:
    """checkの場合は正本を書き換えず、生成差分があれば1を返す。"""
    template, javascript = extract_catalog()
    artifacts = {
        LOCALES / "messages.pot": po_bytes(template),
        LOCALES
        / "javascript.json": (
            json.dumps(javascript, ensure_ascii=False, indent=2) + "\n"
        ).encode(),
    }
    sources = sorted(LOCALES.glob("*/LC_MESSAGES/messages.po"))
    for source in sources:
        with source.open("rb") as stream:
            catalog = read_po(stream, locale=source.parents[1].name, abort_invalid=True)
        catalog.update(template, no_fuzzy_matching=True, update_header_comment=False)
        artifacts[source] = po_bytes(catalog)
        compiled, missing = compile_catalog(catalog)
        artifacts[source.with_suffix(".mo")] = compiled
        if missing:
            print(f"{catalog.locale}: {len(missing)} untranslated or fuzzy messages")
            for message in missing:
                print(f"  {message}")
    mismatches = []
    for path, expected in artifacts.items():
        if path.is_file():
            data = path.read_bytes()
            # GitでCRLFへ展開したテキスト資産も同じ内容として検証する。
            if path.suffix != ".mo":
                data = data.replace(b"\r\n", b"\n")
            if data == expected:
                continue
        if check:
            mismatches.append(path.relative_to(SOURCE))
        else:
            path.write_bytes(expected)
    if mismatches:
        print("Run uv run python bin/update_localization.py")
        for path in mismatches:
            print(path)
    return int(bool(mismatches))


def main() -> int:
    """翻訳カタログの同期または検査コマンドを実行する。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    return update_assets(parser.parse_args().check)


if __name__ == "__main__":
    raise SystemExit(main())
