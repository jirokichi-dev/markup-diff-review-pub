# PyInstallerでMarkup Diff Reviewの実行ファイルを作成する。

$ErrorActionPreference = "Stop"

$SCRIPT_DIR = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $SCRIPT_DIR/..

& .\bin\prepare-asciidoctor-runtime.ps1
uv run --isolated --locked --no-default-groups --group build python -m markup_diff_review.build_exe @args
if ($LASTEXITCODE -ne 0) {
    throw "独立環境での配布ビルドに失敗した"
}
