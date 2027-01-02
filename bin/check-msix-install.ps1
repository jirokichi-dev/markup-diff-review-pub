<#
.SYNOPSIS
開発専用の自己署名MSIXをインストールし、起動、永続化パス、アンインストールを検証する。

.DESCRIPTION
CI用の一時証明書を作成してLocalMachine\TrustedPeopleへ公開鍵だけを登録する。
秘密鍵はCurrentUser\Myにだけ保持し、検証後に証明書とインストール済みパッケージを削除する。
ローカルPCでの誤実行を避けるため、CI外では-AllowLocalを明示する必要がある。
#>

[CmdletBinding()]
param(
    [switch]$AllowLocal
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if (-not $AllowLocal -and $env:CI -ne "true" -and $env:GITHUB_ACTIONS -ne "true") {
    throw "この検証は一時パッケージと証明書を登録する。CI外で実行する場合は-AllowLocalを明示すること。"
}

$scriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = [System.IO.Path]::GetFullPath((Join-Path $scriptDirectory ".."))
$packageName = "MarkupDiffReview.Development"
$publisher = "CN=Markup Diff Review Development"
$publisherDisplayName = "Markup Diff Review Development"
$msixPath = Join-Path $projectRoot "dist\markup-diff-review-windows-x64.msix"
$previousMsixPath = Join-Path $projectRoot "dist\markup-diff-review-windows-x64-previous.msix"
$tamperedMsixPath = Join-Path $projectRoot "build\markup-diff-review-tampered.msix"
$cerPath = Join-Path $projectRoot "dist\markup-diff-review-development.cer"
$logPath = Join-Path $env:LOCALAPPDATA "Markup Diff Review\markup-diff-review.log"
$updateMarkerPath = Join-Path $env:LOCALAPPDATA "Markup Diff Review\msix-update-$([guid]::NewGuid()).txt"
$updateMarkerContent = "Markup Diff Review MSIX update persistence marker"
$processName = "markup-diff-review-windows-x64"
$certificate = $null
$trustedCertificate = $null
$installedPackage = $null
$startedProcesses = @()

try {
    New-Item -ItemType Directory -Path (Split-Path -Parent $cerPath) -Force | Out-Null
    $certificate = New-SelfSignedCertificate `
        -Type CodeSigningCert `
        -Subject $publisher `
        -FriendlyName "Markup Diff Review CI MSIX Development" `
        -CertStoreLocation "Cert:\CurrentUser\My" `
        -HashAlgorithm "SHA256" `
        -KeyAlgorithm "RSA" `
        -KeyLength 3072 `
        -KeyExportPolicy NonExportable `
        -NotAfter (Get-Date).AddDays(7)
    if ($certificate.Subject -cne $publisher) {
        throw "開発用証明書Subjectが期待値と一致しない: $($certificate.Subject)"
    }
    Export-Certificate -Cert $certificate -FilePath $cerPath -Force | Out-Null
    $trustedCertificate = Import-Certificate `
        -FilePath $cerPath `
        -CertStoreLocation "Cert:\LocalMachine\TrustedPeople"

    & (Join-Path $scriptDirectory "build-msix.ps1") `
        -PackageName $packageName `
        -Publisher $publisher `
        -PublisherDisplayName $publisherDisplayName `
        -CertificateThumbprint $certificate.Thumbprint `
        -Version "0.0.0.1" `
        -OutputPath $previousMsixPath

    # signtool verify用の一時登録を外し、手動登録スクリプトの初回経路を検証する。
    $trustedPath = "Cert:\LocalMachine\TrustedPeople\$($certificate.Thumbprint)"
    Remove-Item -LiteralPath $trustedPath -Force

    # 実署名を残したままPNGを改ざんし、初回登録前と登録済みの両経路で拒否を確認する。
    Copy-Item -LiteralPath $previousMsixPath -Destination $tamperedMsixPath -Force
    # Windows PowerShell 5.1ではZipArchiveModeの定義も明示的に読み込む。
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::Open(
        $tamperedMsixPath, [System.IO.Compression.ZipArchiveMode]::Update)
    try {
        $entry = $archive.GetEntry("Assets/StoreLogo.png")
        if ($null -eq $entry) {
            throw "改ざん検証用MSIXのPNGが見つからない。"
        }
        $stream = $entry.Open()
        try {
            $firstByte = $stream.ReadByte()
            $stream.Position = 0
            $stream.WriteByte([byte]($firstByte -bxor 1))
        } finally {
            $stream.Dispose()
        }
    } finally {
        $archive.Dispose()
    }
    $rejected = $false
    try {
        & (Join-Path $scriptDirectory "install-msix-certificate.ps1") `
            -CertificatePath $cerPath -MsixPath $tamperedMsixPath
    } catch {
        Write-Host "Tampered MSIX rejected before registration: $($_.Exception.Message)"
        $rejected = $true
    }
    if (-not $rejected -or (Test-Path -LiteralPath $trustedPath)) {
        throw "改ざんMSIXを拒否できない、または失敗後に新規証明書が残っている。"
    }

    & (Join-Path $scriptDirectory "install-msix-certificate.ps1") `
        -CertificatePath $cerPath -MsixPath $previousMsixPath
    $trustedCertificate = Get-Item -LiteralPath $trustedPath
    # 再実行して登録済みの場合も成功し、同じ証明書を重複登録しないことを確認する。
    & (Join-Path $scriptDirectory "install-msix-certificate.ps1") `
        -CertificatePath $cerPath -MsixPath $previousMsixPath

    $rejected = $false
    try {
        & (Join-Path $scriptDirectory "install-msix-certificate.ps1") `
            -CertificatePath $cerPath -MsixPath $tamperedMsixPath
    } catch {
        Write-Host "Tampered MSIX rejected with existing certificate: $($_.Exception.Message)"
        $rejected = $true
    }
    if (-not $rejected -or -not (Test-Path -LiteralPath $trustedPath)) {
        throw "改ざんMSIXを拒否できない、または登録済み証明書を削除している。"
    }

    Add-AppxPackage -Path $previousMsixPath
    $installedPackage = Get-AppxPackage -Name $packageName
    if ($null -eq $installedPackage) {
        throw "更新前MSIXをインストール後にPackage Identityを取得できない。"
    }
    New-Item -ItemType Directory -Path (Split-Path -Parent $updateMarkerPath) -Force | Out-Null
    Set-Content -LiteralPath $updateMarkerPath -Value $updateMarkerContent -Encoding UTF8

    & (Join-Path $scriptDirectory "build-msix.ps1") `
        -PackageName $packageName `
        -Publisher $publisher `
        -PublisherDisplayName $publisherDisplayName `
        -CertificateThumbprint $certificate.Thumbprint `
        -OutputPath $msixPath

    & (Join-Path $scriptDirectory "install-msix-certificate.ps1") `
        -CertificatePath $cerPath -MsixPath $msixPath
    Add-AppxPackage -Path $msixPath
    $installedPackage = Get-AppxPackage -Name $packageName
    if ($null -eq $installedPackage) {
        throw "MSIXをインストール後にPackage Identityを取得できない。"
    }
    if ($installedPackage.Publisher -cne $publisher) {
        throw "インストール済みMSIXのPublisherが一致しない。"
    }
    if ([version]$installedPackage.Version -le [version]"0.0.0.1") {
        throw "同一Identityの高いVersionへMSIXを更新できない。"
    }
    if ((Get-Content -LiteralPath $updateMarkerPath -Raw -Encoding UTF8).Trim() -cne $updateMarkerContent) {
        throw "MSIX更新後に利用者データを維持できない。"
    }

    $launchStartedAt = [DateTime]::UtcNow
    Start-Process "explorer.exe" -ArgumentList "shell:AppsFolder\$($installedPackage.PackageFamilyName)!App"
    $deadline = (Get-Date).AddSeconds(45)
    do {
        Start-Sleep -Seconds 1
        $startedProcesses = @(Get-Process -Name $processName -ErrorAction SilentlyContinue)
        $logUpdated = (Test-Path -LiteralPath $logPath -PathType Leaf) -and
            ((Get-Item -LiteralPath $logPath).LastWriteTimeUtc -ge $launchStartedAt)
    } while ((-not $logUpdated -or $startedProcesses.Count -eq 0) -and (Get-Date) -lt $deadline)

    if ($startedProcesses.Count -eq 0) {
        throw "スタートメニュー登録からMSIXアプリを起動できない。"
    }
    if (-not $logUpdated) {
        throw "MSIX起動後にLOCALAPPDATAの既定ログを確認できない: $logPath"
    }
    $logText = Get-Content -LiteralPath $logPath -Raw -Encoding UTF8
    if ($logText -notmatch "Starting Markup Diff Review server") {
        throw "MSIX起動ログにWebサービス開始を確認できない。"
    }

    # 実配布物から全通知を読めることを、ビルド元の正本と照合する。
    $licenseResponse = $null
    $licenseError = ""
    $licenseDeadline = (Get-Date).AddSeconds(30)
    do {
        try {
            $licenseResponse = Invoke-WebRequest `
                -Uri "http://127.0.0.1:8765/licenses" -UseBasicParsing -TimeoutSec 3
        } catch {
            $licenseError = $_.Exception.Message
            Start-Sleep -Milliseconds 500
        }
    } while ($null -eq $licenseResponse -and (Get-Date) -lt $licenseDeadline)
    if ($null -eq $licenseResponse -or $licenseResponse.StatusCode -ne 200) {
        throw "MSIXのOSS画面が正常に応答しない: $licenseError"
    }
    if ($licenseResponse.Content -notmatch 'data-screen-id="ADR-UI-007"') {
        throw "MSIXのOSS画面IDが一致しない。"
    }
    $licenseDirectory = Join-Path $projectRoot "src\markup_diff_review\licenses"
    $licenseManifest = Get-Content -LiteralPath (Join-Path $licenseDirectory "manifest.json") `
        -Raw -Encoding UTF8 | ConvertFrom-Json
    $decodedLicensePage = [System.Net.WebUtility]::HtmlDecode($licenseResponse.Content)
    $noticeCount = 0
    foreach ($category in @("python", "runtime")) {
        foreach ($entry in $licenseManifest.$category.PSObject.Properties) {
            $expectedHeading = "<strong>" + [regex]::Escape($entry.Name) +
                "</strong>\s+" + [regex]::Escape($entry.Value.version)
            if ($licenseResponse.Content -notmatch $expectedHeading) {
                throw "MSIXのOSS名または版がビルド元と一致しない: $($entry.Name)"
            }
            foreach ($notice in $entry.Value.notices) {
                $expectedText = [System.IO.File]::ReadAllText(
                    (Join-Path $licenseDirectory $notice.path), [System.Text.Encoding]::UTF8)
                if (-not $decodedLicensePage.Contains($expectedText)) {
                    throw "MSIXの通知本文がビルド元と一致しない: $($entry.Name)"
                }
                $noticeCount++
            }
        }
    }
    Write-Host "MSIX OSS license page verification passed: notices=$noticeCount" -ForegroundColor Green

    # 同じネイティブe2eで実MSIXのトレイ終了と再起動まで確認する。
    # 通常PCでの-AllowLocal検証は従来範囲に留め、関連付けアプリを操作しない。
    if ($env:GITHUB_ACTIONS -eq "true") {
        $savedTrayAppId = $env:ADR_WINDOWS_TRAY_APP_ID
        try {
            $env:ADR_WINDOWS_TRAY_APP_ID = "$($installedPackage.PackageFamilyName)!App"
            uv run --project $projectRoot pytest `
                (Join-Path $projectRoot "tests/e2e/test_windows_tray_native.py") -s --no-cov
            if ($LASTEXITCODE -ne 0) { throw "MSIXの実トレイ操作検証に失敗した。" }
            # 正常系のプロセスはメニューから終了済みであり、強制停止しない。
            $startedProcesses = @()
        } finally {
            $env:ADR_WINDOWS_TRAY_APP_ID = $savedTrayAppId
        }
    }

    Write-Host "MSIX install/start/persistence/uninstall precheck passed: $($installedPackage.PackageFullName)" -ForegroundColor Green
} finally {
    foreach ($process in $startedProcesses) {
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
    }
    if ($null -ne $installedPackage) {
        Remove-AppxPackage -Package $installedPackage.PackageFullName -ErrorAction SilentlyContinue
    }
    if ($null -ne $trustedCertificate) {
        Remove-Item -LiteralPath "Cert:\LocalMachine\TrustedPeople\$($trustedCertificate.Thumbprint)" -Force -ErrorAction SilentlyContinue
    }
    if ($null -ne $certificate) {
        Remove-Item -LiteralPath "Cert:\CurrentUser\My\$($certificate.Thumbprint)" -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $updateMarkerPath -PathType Leaf) {
        Remove-Item -LiteralPath $updateMarkerPath -Force
    }
    if (Test-Path -LiteralPath $previousMsixPath -PathType Leaf) {
        Remove-Item -LiteralPath $previousMsixPath -Force
    }
    if (Test-Path -LiteralPath $tamperedMsixPath -PathType Leaf) {
        Remove-Item -LiteralPath $tamperedMsixPath -Force
    }
}

if ($null -ne (Get-AppxPackage -Name $packageName)) {
    throw "検証用MSIXをアンインストールできない。"
}
Write-Host "MSIX uninstall verification passed." -ForegroundColor Green
