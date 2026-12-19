"""実行単位で表示言語を選択し、翻訳カタログからUI文言を取得する。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import gettext
import json
from pathlib import Path
import re
from typing import Any

DEFAULT_LANGUAGE = "ja"
AUTOMATIC_LANGUAGE = "auto"
LANGUAGE_NAMES = {"ja": "日本語", "en": "English"}
LOCALE_DIR = Path(__file__).parent / "locales"
_LANGUAGE = ContextVar("display_language", default=DEFAULT_LANGUAGE)
_LANGUAGE_RANGE = re.compile(
    r"(?P<tag>[a-z]{1,8}(?:-[a-z0-9]{1,8})*)"
    r"(?:\s*;\s*q=(?P<quality>0(?:\.\d{0,3})?|1(?:\.0{0,3})?))?\s*",
    re.ASCII | re.IGNORECASE,
)


def resolve_language(preference: str, accept_language: str = "") -> str:
    """保存値preferenceと要求のaccept_languageから対応言語を選択する。"""
    if preference in LANGUAGE_NAMES:
        return preference
    candidates = [
        (float(match["quality"] or "1"), match["tag"].lower())
        for item in accept_language.split(",")
        if (match := _LANGUAGE_RANGE.fullmatch(item.strip())) is not None
    ]
    names = {key.lower(): key for key in LANGUAGE_NAMES}
    for quality, tag in sorted(candidates, key=lambda candidate: -candidate[0]):
        if quality == 0:
            continue
        while tag:
            if tag in names:
                return names[tag]
            tag = tag.rpartition("-")[0]
            # 拡張タグの切り詰めで末尾に単独の拡張識別子が残った場合も除く。
            if "-" in tag and len(tag.rpartition("-")[2]) == 1:
                tag = tag.rpartition("-")[0]
    return DEFAULT_LANGUAGE


def language() -> str:
    """引数なしで現在のリクエストまたはコマンドの表示言語を返す。"""
    return _LANGUAGE.get()


@contextmanager
def use_language(value: str) -> Iterator[None]:
    """valueを現在の処理へ適用し、終了時に呼び出し元の言語を復元する。"""
    token = _LANGUAGE.set(value)
    try:
        yield
    finally:
        _LANGUAGE.reset(token)


@lru_cache
def _catalog(value: str) -> gettext.NullTranslations:
    """valueの同梱カタログを読み込み、欠落した文言は日本語原文へ戻す。"""
    return gettext.translation(
        "messages", localedir=LOCALE_DIR, languages=[value], fallback=True
    )


def N_(message: str) -> str:
    """定数messageを抽出対象としてマークし、表示前まで原文を保持する。"""
    return message


def translate(message: str, **values: Any) -> str:
    """messageを翻訳し、valuesで名前付きプレースホルダーを埋める。"""
    translated = _catalog(language()).gettext(message)
    return translated % values if values else translated


def pgettext(context: str, message: str) -> str:
    """用途contextを持つmessageの翻訳を返す。"""
    return _catalog(language()).pgettext(context, message)


def ngettext(singular: str, plural: str, count: int) -> str:
    """件数countに応じてsingularまたはpluralの訳文を返す。"""
    return _catalog(language()).ngettext(singular, plural, count)


@lru_cache
def javascript_messages(value: str) -> dict[str, str]:
    """表示言語valueのJS用訳文を取得する。日本語原文はクライアントも保持する。"""
    catalog = _catalog(value)
    message_ids = json.loads(
        (LOCALE_DIR / "javascript.json").read_text(encoding="utf-8")
    )
    return {
        message: translated
        for message in message_ids
        if (translated := catalog.gettext(message)) != message
    }
