"""日本語の語句比較と、語分割の上限外での表示用文字比較を扱う。"""

from collections.abc import Iterable, Sequence
from difflib import SequenceMatcher
from functools import lru_cache
import json
from pathlib import Path
import subprocess
import sys

from markup_diff_review.asciidoctor_runtime import (
    AsciidoctorRuntimeError,
    resolve_node_executable,
)
from markup_diff_review.subprocess_config import subprocess_creation_flags

type TextPair = tuple[str, str]
type TextOperation = tuple[str, str, str]
type WordDiffs = dict[TextPair, tuple[TextOperation, ...] | None]

_REGION_LIMIT = 512
_PAGE_LIMIT = 8192
_SHORT_EDIT_LIMIT = 2
_SEGMENT_SCRIPT = """
const readFileSync = require("node:fs").readFileSync;
const segmenter = new Intl.Segmenter("ja", { granularity: "word" });
if (segmenter.resolvedOptions().locale !== "ja") process.exit(1);
const texts = JSON.parse(readFileSync(0, "utf8"));
process.stdout.write(JSON.stringify(
  texts.map(text => Array.from(segmenter.segment(text), part => part.segment))
));
"""


def build_word_diffs(regions: Iterable[TextPair]) -> WordDiffs:
    """置換区間を一括語分割し、対象外の区間には文字単位の強調を用意する。

    Args:
        regions: 現行の日本語細粒度比較の対象となる置換区間。

    Returns:
        区間から表示差分への写像。語分割の処理失敗時は対象区間の値がNoneとなる。
    """
    diffs: WordDiffs = {}
    selected: list[TextPair] = []
    word_size = 0
    character_budget = _PAGE_LIMIT
    for region in regions:
        if region in diffs:
            continue
        region_size = sum(map(len, region))
        if (
            max(map(len, region)) <= _REGION_LIMIT
            and word_size + region_size <= _PAGE_LIMIT
        ):
            diffs[region] = None
            selected.append(region)
            word_size += region_size
        else:
            # 語分割の対象外は共通部分を確定し、別のページ予算で文字比較する。
            diffs[region], used = _compare_overflow_region(*region, character_budget)
            character_budget -= used
    if not selected:
        return diffs
    texts = tuple(dict.fromkeys(text for pair in selected for text in pair))
    try:
        words = dict(
            zip(texts, _split_words(resolve_node_executable(), texts), strict=True)
        )
    except (AsciidoctorRuntimeError, OSError, subprocess.SubprocessError, ValueError):
        return diffs
    diffs.update(
        ((before, after), _compare_words(words[before], words[after]))
        for before, after in selected
    )
    return diffs


def _compare_overflow_region(
    before: str, after: str, character_budget: int
) -> tuple[tuple[TextOperation, ...], int]:
    """語分割の対象外を比較し、表示差分と文字比較に使った文字数を返す。

    Args:
        before: 変更前の置換区間。
        after: 変更後の置換区間。
        character_budget: このページで文字比較に使える残りコードポイント数。
    """
    prefix_size = 0
    for old_character, new_character in zip(before, after):
        if old_character != new_character:
            break
        prefix_size += 1

    old_end, new_end = len(before), len(after)
    # 先頭として確定した文字を末尾に重複して含めない。
    while (
        old_end > prefix_size
        and new_end > prefix_size
        and before[old_end - 1] == after[new_end - 1]
    ):
        old_end -= 1
        new_end -= 1

    operations: list[TextOperation] = []
    if prefix_size:
        prefix = before[:prefix_size]
        operations.append(("equal", prefix, prefix))

    old_middle = before[prefix_size:old_end]
    new_middle = after[prefix_size:new_end]
    used = 0
    if old_middle and new_middle:
        middle_size = len(old_middle) + len(new_middle)
        if (
            max(len(old_middle), len(new_middle)) <= _REGION_LIMIT
            and middle_size <= character_budget
        ):
            operations.extend(_operations(old_middle, new_middle))
            used = middle_size
        else:
            operations.append(("replace", old_middle, new_middle))
    elif old_middle:
        operations.append(("delete", old_middle, ""))
    elif new_middle:
        operations.append(("insert", "", new_middle))

    if old_end < len(before):
        suffix = before[old_end:]
        operations.append(("equal", suffix, suffix))
    return tuple(operations), used


@lru_cache(maxsize=16)
def _split_words(node: Path, texts: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    """既存ランタイムで語分割し、応答から元本文を再構成できるか確認する。

    Args:
        node: 現在の実行形態で利用するNode.js。
        texts: 上限内で分割を要求する本文。
    """
    # 配布物から展開されたNode.jsは初回起動に時間がかかることがある。
    timeout_seconds = 5 if getattr(sys, "frozen", False) else 2
    result = subprocess.run(
        (str(node), "-e", _SEGMENT_SCRIPT),
        input=json.dumps(texts, ensure_ascii=True),
        capture_output=True,
        encoding="utf-8",
        timeout=timeout_seconds,
        check=True,
        creationflags=subprocess_creation_flags(),
    )
    payload = json.loads(result.stdout)
    if not isinstance(payload, list) or len(payload) != len(texts):
        raise ValueError("語境界の応答件数が入力と一致しない")
    segments: list[tuple[str, ...]] = []
    for text, words in zip(texts, payload, strict=True):
        if (
            not isinstance(words, list)
            or not all(isinstance(word, str) and word for word in words)
            or "".join(words) != text
        ):
            raise ValueError("語境界の応答から元本文を復元できない")
        segments.append(tuple(words))
    return tuple(segments)


def _operations(old: Sequence[str], new: Sequence[str]) -> tuple[TextOperation, ...]:
    """比較した各区間を変更前後の文字列へ戻す。

    Args:
        old: 変更前の語句または文字列。
        new: 変更後の語句または文字列。
    """
    return tuple(
        (tag, "".join(old[a1:a2]), "".join(new[b1:b2]))
        for tag, a1, a2, b1, b2 in SequenceMatcher(
            a=old, b=new, autojunk=False
        ).get_opcodes()
    )


def _compare_words(
    old: tuple[str, ...], new: tuple[str, ...]
) -> tuple[TextOperation, ...]:
    """語句変更のうち短い挿入・削除を文字単位に絞る。

    Args:
        old: 変更前側の語句。
        new: 変更後側の語句。
    """
    result: list[TextOperation] = []
    for tag, before, after in _operations(old, new):
        if tag == "replace":
            char_ops = _operations(before, after)
            changed = [operation for operation in char_ops if operation[0] != "equal"]
            if len(changed) == 1:
                kind, removed, added = changed[0]
                if (
                    kind in {"insert", "delete"}
                    and len(removed + added) <= _SHORT_EDIT_LIMIT
                ):
                    result.extend(char_ops)
                    continue
        result.append((tag, before, after))
    return tuple(result)
