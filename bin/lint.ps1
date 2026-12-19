# Ruff、Black、Pyrightの静的解析と利用OSS一覧の同期検証を実行する。

$ErrorActionPreference = "Stop"

$SCRIPT_DIR = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $SCRIPT_DIR/..

Write-Host "=== 静的解析を開始 ===" -ForegroundColor Cyan

Write-Host ""
Write-Host "--- Ruff (lint) を実行 ---" -ForegroundColor Yellow
uv run ruff check src tests bin
if ($LASTEXITCODE -ne 0) {
    Write-Host "[NG] Ruff でエラーが検出された" -ForegroundColor Red
    exit 1
}
Write-Host "[OK] Ruff チェック成功" -ForegroundColor Green

Write-Host ""
Write-Host "--- Black (format check) を実行 ---" -ForegroundColor Yellow
uv run black --check src tests bin
if ($LASTEXITCODE -ne 0) {
    Write-Host "[NG] Black でフォーマットエラーが検出された" -ForegroundColor Red
    Write-Host "     修正するには: uv run black src tests bin" -ForegroundColor Yellow
    exit 1
}
Write-Host "[OK] Black チェック成功" -ForegroundColor Green

Write-Host ""
Write-Host "--- Pyright (type check) を実行 ---" -ForegroundColor Yellow
uv run pyright
if ($LASTEXITCODE -ne 0) {
    Write-Host "[NG] Pyright で型エラーが検出された" -ForegroundColor Red
    exit 1
}
Write-Host "[OK] Pyright チェック成功" -ForegroundColor Green

# 翻訳カタログと実行用翻訳資産の同期を検証する。
uv run python bin/update_localization.py --check
if ($LASTEXITCODE -ne 0) {
    Write-Host "[NG] 翻訳カタログを更新する必要がある" -ForegroundColor Red
    exit 1
}

# 依存追加・更新時に利用OSS一覧の再生成漏れを検出する。
uv run python bin/update_oss_inventory.py --check
if ($LASTEXITCODE -ne 0) {
    Write-Host "[NG] 利用OSS一覧を更新する必要がある" -ForegroundColor Red
    exit 1
}

# 配布候補台帳と正本の変更をオフラインで検出する。
uv run python bin/distribution_materials.py --check
if ($LASTEXITCODE -ne 0) {
    Write-Host "[NG] Windows配布台帳の確認が必要である" -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host "=== すべての静的解析が完了した ===" -ForegroundColor Cyan
