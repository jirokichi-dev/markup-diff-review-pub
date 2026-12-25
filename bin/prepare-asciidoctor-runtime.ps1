# Windows x64配布向けの固定Node.jsとAsciidoctor.js依存を検証して準備する。

$ErrorActionPreference = "Stop"

$SCRIPT_DIR = Split-Path -Parent $MyInvocation.MyCommand.Path
$PROJECT_DIR = (Resolve-Path (Join-Path $SCRIPT_DIR "..")).Path
$NODE_VERSION = "24.24.0"
$NODE_ARCHIVE = "node-v$NODE_VERSION-win-x64.zip"
$NODE_ARCHIVE_SHA256 = "97cde0e6f2bfc44422cdb37ea507ca06f257b8bd70852ee532d44684e46561fc"
$NODE_BINARY_SHA256 = "48d1892809ac34d21aed7b21b3fbf6d6a4273b34a6637215e02f2d8fcefcb38e"

if ($env:PROCESSOR_ARCHITECTURE -notin @("AMD64", "x86_64")) {
    throw "対象外のWindowsアーキテクチャである: $env:PROCESSOR_ARCHITECTURE"
}

$CACHE_DIR = Join-Path $PROJECT_DIR "build/runtime-cache/node"
$ARCHIVE_PATH = Join-Path $CACHE_DIR $NODE_ARCHIVE
$NODE_STAGE_DIR = Join-Path $PROJECT_DIR "src/markup_diff_review/runtime/node"
$ASCIIDOCTOR_DIR = Join-Path $PROJECT_DIR "src/markup_diff_review/runtime/asciidoctor"
New-Item -ItemType Directory -Force -Path $CACHE_DIR, $NODE_STAGE_DIR | Out-Null

if (-not (Test-Path -LiteralPath $ARCHIVE_PATH -PathType Leaf)) {
    Invoke-WebRequest `
        -Uri "https://nodejs.org/dist/v$NODE_VERSION/$NODE_ARCHIVE" `
        -OutFile $ARCHIVE_PATH
}

$actualArchiveHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $ARCHIVE_PATH).Hash.ToLowerInvariant()
if ($actualArchiveHash -ne $NODE_ARCHIVE_SHA256) {
    throw "Node.js配布物のSHA-256が一致しない: $NODE_ARCHIVE"
}

$extractDir = Join-Path ([System.IO.Path]::GetTempPath()) ("markup-diff-review-node-" + [guid]::NewGuid())
try {
    Expand-Archive -LiteralPath $ARCHIVE_PATH -DestinationPath $extractDir
    $extractedRoot = Join-Path $extractDir ($NODE_ARCHIVE -replace '\.zip$', '')
    $sourceNode = Join-Path $extractedRoot "node.exe"
    $actualNodeHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $sourceNode).Hash.ToLowerInvariant()
    if ($actualNodeHash -ne $NODE_BINARY_SHA256) {
        throw "展開したnode.exeのSHA-256が一致しない。"
    }
    Copy-Item -LiteralPath $sourceNode -Destination (Join-Path $NODE_STAGE_DIR "node.exe") -Force
    Copy-Item -LiteralPath (Join-Path $extractedRoot "LICENSE") -Destination (Join-Path $NODE_STAGE_DIR "LICENSE") -Force
}
finally {
    if (Test-Path -LiteralPath $extractDir) {
        Remove-Item -LiteralPath $extractDir -Recurse -Force
    }
}

Push-Location $ASCIIDOCTOR_DIR
try {
    npm ci --omit=dev --ignore-scripts
}
finally {
    Pop-Location
}

& (Join-Path $NODE_STAGE_DIR "node.exe") --version
Write-Output "Asciidoctor.js runtime prepared for Windows x64."
