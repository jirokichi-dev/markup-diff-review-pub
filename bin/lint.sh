#!/usr/bin/env bash
# Ruff、Black、Pyrightの静的解析と利用OSS一覧の同期検証を実行する。

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

echo "=== 静的解析を開始 ==="

echo ""
echo "--- Ruff (lint) を実行 ---"
uv run ruff check src tests bin
if [ $? -ne 0 ]; then
    echo "[NG] Ruff でエラーが検出された"
    exit 1
fi
echo "[OK] Ruff チェック成功"

echo ""
echo "--- Black (format check) を実行 ---"
uv run black --check src tests bin
if [ $? -ne 0 ]; then
    echo "[NG] Black でフォーマットエラーが検出された"
    echo "     修正するには: uv run black src tests bin"
    exit 1
fi
echo "[OK] Black チェック成功"

echo ""
echo "--- Pyright (type check) を実行 ---"
uv run pyright
if [ $? -ne 0 ]; then
    echo "[NG] Pyright で型エラーが検出された"
    exit 1
fi
echo "[OK] Pyright チェック成功"

# OS固有APIの型エラーをWindows実機検証の前に検出する。
echo ""
echo "--- Pyright (Windows type check) を実行 ---"
uv run pyright --pythonplatform Windows
if [ $? -ne 0 ]; then
    echo "[NG] Pyright (Windows) で型エラーが検出された"
    exit 1
fi
echo "[OK] Pyright (Windows) チェック成功"

# 翻訳カタログと実行用翻訳資産の同期を検証する。
uv run python bin/update_localization.py --check
if [ $? -ne 0 ]; then
    echo "[NG] 翻訳カタログを更新する必要がある"
    exit 1
fi

# 依存追加・更新時に利用OSS一覧の再生成漏れを検出する。
uv run python bin/update_oss_inventory.py --check
if [ $? -ne 0 ]; then
    echo "[NG] 利用OSS一覧を更新する必要がある"
    exit 1
fi

# 配布候補台帳と正本の変更をオフラインで検出する。
uv run python bin/distribution_materials.py --check
if [ $? -ne 0 ]; then
    echo "[NG] Windows配布台帳の確認が必要である"
    exit 1
fi

echo ""
echo "=== すべての静的解析が完了した ==="
