"""日本語の表示用差分へ既存のNode.jsが返す語境界を適用する。"""

from collections.abc import Iterable, Sequence
from difflib import SequenceMatcher
from functools import lru_cache
import json
from pathlib import Path
import subprocess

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
    """有効な置換区間を一括分割し、語句比較の結果を返す。

    Args:
        regions: 現行の日本語細粒度比較の対象となる置換区間。

    Returns:
        上限内の区間から結果への写像。解析失敗時の値はNoneである。
    """
    selected: WordDiffs = {}
    size = 0
    for region in regions:
        if region in selected or max(map(len, region)) > _REGION_LIMIT:
            continue
        region_size = sum(map(len, region))
        if size + region_size <= _PAGE_LIMIT:
            selected[region] = None
            size += region_size
    if not selected:
        return selected
    texts = tuple(dict.fromkeys(text for pair in selected for text in pair))
    try:
        words = dict(
            zip(texts, _split_words(resolve_node_executable(), texts), strict=True)
        )
    except (AsciidoctorRuntimeError, OSError, subprocess.SubprocessError, ValueError):
        return selected
    return {
        (before, after): _compare_words(words[before], words[after])
        for before, after in selected
    }


@lru_cache(maxsize=16)
def _split_words(node: Path, texts: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    """既存ランタイムで語分割し、応答から元本文を再構成できるか確認する。

    Args:
        node: 現在の実行形態で利用するNode.js。
        texts: 上限内で分割を要求する本文。
    """
    result = subprocess.run(
        (str(node), "-e", _SEGMENT_SCRIPT),
        input=json.dumps(texts, ensure_ascii=True),
        capture_output=True,
        encoding="utf-8",
        timeout=2,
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
