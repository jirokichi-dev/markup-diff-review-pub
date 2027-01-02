<#
.SYNOPSIS
Windows x64実行ファイルから検証済みMSIXを生成する。

.DESCRIPTION
Package IdentityとPublisherを外部入力として受け取り、専用stagingへexe、PNG資産、
生成済みAppxManifest.xmlだけを配置する。makeappxの通常検証を有効にしたままpackし、
証明書ストアまたはPFXで署名した場合はsigntoolで検証する。

.PARAMETER Unsigned
構造検証専用の未署名MSIXを生成する。未署名成果物はインストール可能な配布物ではない。
#>

[CmdletBinding()]
param(
    [string]$PackageName = $env:MSIX_PACKAGE_NAME,
    [string]$Publisher = $env:MSIX_PUBLISHER,
    [string]$PublisherDisplayName = $env:MSIX_PUBLISHER_DISPLAY_NAME,
    [string]$Version = $env:MSIX_VERSION,
    [ValidateSet("x64")]
    [string]$Architecture = "x64",
    [string]$ExecutablePath,
    [string]$OutputPath,
    [string]$MakeAppxPath = $env:MAKEAPPX_PATH,
    [string]$SignToolPath = $env:SIGNTOOL_PATH,
    [string]$CertificateThumbprint = $env:MSIX_CERTIFICATE_THUMBPRINT,
    [string]$PfxPath = $env:MSIX_CERTIFICATE_PFX_PATH,
    [ValidateNotNullOrEmpty()]
    [ValidatePattern('^[A-Za-z_][A-Za-z0-9_]*$')]
    [string]$PfxPasswordEnvironmentVariable = "MSIX_CERTIFICATE_PFX_PASSWORD",
    [string]$TimestampUrl = $env:MSIX_TIMESTAMP_URL,
    [switch]$Unsigned
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$scriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = [System.IO.Path]::GetFullPath((Join-Path $scriptDirectory ".."))
$stagingRoot = Join-Path $projectRoot "build\msix-staging"
$verificationRoot = Join-Path $projectRoot "build\msix-verify"
$manifestTemplate = Join-Path $projectRoot "msix\AppxManifest.template.xml"
$assetsSource = Join-Path $projectRoot "msix\Assets"
$executableName = "markup-diff-review-windows-x64.exe"

if ([string]::IsNullOrWhiteSpace($ExecutablePath)) {
    $ExecutablePath = Join-Path $projectRoot "dist\$executableName"
}
if ([string]::IsNullOrWhiteSpace($OutputPath)) {
    $OutputPath = Join-Path $projectRoot "dist\markup-diff-review-windows-x64.msix"
}

function Resolve-AbsolutePath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,
        [Parameter(Mandatory = $true)]
        [string]$BasePath
    )

    if ([System.IO.Path]::IsPathRooted($Path)) {
        return [System.IO.Path]::GetFullPath($Path)
    }
    return [System.IO.Path]::GetFullPath((Join-Path $BasePath $Path))
}

function Resolve-WindowsSdkTool {
    param(
        [Parameter(Mandatory = $true)]
        [string]$ToolName,
        [AllowNull()]
        [AllowEmptyString()]
        [string]$RequestedPath
    )

    if (-not [string]::IsNullOrWhiteSpace($RequestedPath)) {
        $resolvedRequestedPath = Resolve-AbsolutePath -Path $RequestedPath -BasePath $projectRoot
        if (-not (Test-Path -LiteralPath $resolvedRequestedPath -PathType Leaf)) {
            throw "指定された${ToolName}が見つからない: $resolvedRequestedPath"
        }
        return $resolvedRequestedPath
    }

    $command = Get-Command $ToolName -ErrorAction SilentlyContinue
    if ($null -ne $command) {
        return $command.Source
    }

    $programFilesX86 = [Environment]::GetFolderPath([Environment+SpecialFolder]::ProgramFilesX86)
    if (-not [string]::IsNullOrWhiteSpace($programFilesX86)) {
        $sdkBinRoot = Join-Path $programFilesX86 "Windows Kits\10\bin"
        if (Test-Path -LiteralPath $sdkBinRoot -PathType Container) {
            $versionDirectories = Get-ChildItem -LiteralPath $sdkBinRoot -Directory |
                Where-Object { $_.Name -match '^\d+\.\d+\.\d+\.\d+$' } |
                Sort-Object { [version]$_.Name } -Descending
            foreach ($versionDirectory in $versionDirectories) {
                $candidate = Join-Path $versionDirectory.FullName "x64\$ToolName"
                if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                    return $candidate
                }
            }
        }
    }

    throw "Windows SDKの${ToolName}を検出できない。Windows SDKをインストールするかパスを指定すること。"
}

function Invoke-NativeCommand {
    param(
        [Parameter(Mandatory = $true)]
        [string]$FilePath,
        [Parameter(Mandatory = $true)]
        [string[]]$Arguments,
        [Parameter(Mandatory = $true)]
        [string]$Description
    )

    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "${Description}に失敗した。終了コード: $LASTEXITCODE"
    }
}

function Resolve-SigningCertificate {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Thumbprint
    )

    $normalizedThumbprint = $Thumbprint.Replace(" ", "").ToUpperInvariant()
    $certificate = @(
        Get-ChildItem Cert:\CurrentUser\My, Cert:\LocalMachine\My -ErrorAction SilentlyContinue |
            Where-Object { $_.Thumbprint -ceq $normalizedThumbprint }
    ) | Select-Object -First 1
    if ($null -eq $certificate -or -not $certificate.HasPrivateKey) {
        throw "秘密鍵を持つ署名証明書を指定のthumbprintで取得できない。"
    }
    return $certificate
}

if ($env:OS -ne "Windows_NT") {
    throw "MSIXビルドはWindowsでのみ実行できる。"
}
foreach ($requiredValue in @{
    PackageName = $PackageName
    Publisher = $Publisher
    PublisherDisplayName = $PublisherDisplayName
}.GetEnumerator()) {
    if ([string]::IsNullOrWhiteSpace([string]$requiredValue.Value)) {
        throw "$($requiredValue.Key)を引数または対応するMSIX_*環境変数で指定すること。"
    }
}
if ($Unsigned -and (-not [string]::IsNullOrWhiteSpace($CertificateThumbprint) -or -not [string]::IsNullOrWhiteSpace($PfxPath))) {
    throw "-Unsignedと署名証明書は同時に指定できない。"
}
if (-not $Unsigned -and [string]::IsNullOrWhiteSpace($CertificateThumbprint) -and [string]::IsNullOrWhiteSpace($PfxPath)) {
    throw "署名には-CertificateThumbprintまたは-PfxPathが必要である。構造検証だけなら-Unsignedを指定すること。"
}
if (-not [string]::IsNullOrWhiteSpace($CertificateThumbprint) -and -not [string]::IsNullOrWhiteSpace($PfxPath)) {
    throw "-CertificateThumbprintと-PfxPathは同時に指定できない。"
}

$resolvedExecutablePath = Resolve-AbsolutePath -Path $ExecutablePath -BasePath $projectRoot
$resolvedOutputPath = Resolve-AbsolutePath -Path $OutputPath -BasePath $projectRoot
if (-not (Test-Path -LiteralPath $resolvedExecutablePath -PathType Leaf)) {
    throw "Windows実行ファイルが見つからない: $resolvedExecutablePath"
}
foreach ($requiredPath in ($manifestTemplate, $assetsSource)) {
    if (-not (Test-Path -LiteralPath $requiredPath)) {
        throw "MSIX入力が見つからない: $requiredPath"
    }
}

$resolvedMakeAppxPath = Resolve-WindowsSdkTool -ToolName "makeappx.exe" -RequestedPath $MakeAppxPath
$resolvedSignToolPath = $null
if (-not $Unsigned) {
    $resolvedSignToolPath = Resolve-WindowsSdkTool -ToolName "signtool.exe" -RequestedPath $SignToolPath
}

try {
    foreach ($temporaryPath in ($stagingRoot, $verificationRoot)) {
        if (Test-Path -LiteralPath $temporaryPath) {
            Remove-Item -LiteralPath $temporaryPath -Recurse -Force
        }
        New-Item -ItemType Directory -Path $temporaryPath -Force | Out-Null
    }
    $appDirectory = Join-Path $stagingRoot "app"
    $assetDirectory = Join-Path $stagingRoot "Assets"
    New-Item -ItemType Directory -Path $appDirectory, $assetDirectory -Force | Out-Null
    Copy-Item -LiteralPath $resolvedExecutablePath -Destination (Join-Path $appDirectory $executableName)

    $requiredAssets = @("StoreLogo.png", "Square150x150Logo.png", "Square44x44Logo.png")
    foreach ($assetName in $requiredAssets) {
        $assetPath = Join-Path $assetsSource $assetName
        if (-not (Test-Path -LiteralPath $assetPath -PathType Leaf)) {
            throw "MSIX PNG資産が見つからない: $assetPath"
        }
        Copy-Item -LiteralPath $assetPath -Destination (Join-Path $assetDirectory $assetName)
    }

    $manifestPath = Join-Path $stagingRoot "AppxManifest.xml"
    $manifestArguments = @(
        "run", "python", "-m", "markup_diff_review.msix",
        "--template", $manifestTemplate,
        "--output", $manifestPath,
        "--staging-root", $stagingRoot,
        "--package-name", $PackageName,
        "--publisher", $Publisher,
        "--publisher-display-name", $PublisherDisplayName,
        "--architecture", $Architecture,
        "--executable-name", $executableName
    )
    if (-not [string]::IsNullOrWhiteSpace($Version)) {
        $manifestArguments += @("--version", $Version)
    }
    Invoke-NativeCommand `
        -FilePath "uv" `
        -Arguments $manifestArguments `
        -Description "MSIX manifest生成"

    $outputDirectory = Split-Path -Parent $resolvedOutputPath
    New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null
    if (Test-Path -LiteralPath $resolvedOutputPath) {
        Remove-Item -LiteralPath $resolvedOutputPath -Force
    }
    Invoke-NativeCommand `
        -FilePath $resolvedMakeAppxPath `
        -Arguments @("pack", "/d", $stagingRoot, "/p", $resolvedOutputPath, "/o") `
        -Description "makeappx pack"

    $signingState = "unsigned"
    if (-not $Unsigned) {
        $signArguments = @("sign", "/fd", "SHA256")
        if (-not [string]::IsNullOrWhiteSpace($CertificateThumbprint)) {
            $certificate = Resolve-SigningCertificate -Thumbprint $CertificateThumbprint
            if ($certificate.Subject -cne $Publisher) {
                throw "manifest Publisherと署名証明書Subjectが完全一致しない。Publisher='$Publisher' Subject='$($certificate.Subject)'"
            }
            $signArguments += @("/sha1", $certificate.Thumbprint)
        } else {
            $resolvedPfxPath = Resolve-AbsolutePath -Path $PfxPath -BasePath $projectRoot
            if (-not (Test-Path -LiteralPath $resolvedPfxPath -PathType Leaf)) {
                throw "PFXが見つからない: $resolvedPfxPath"
            }
            $plainTextPassword = [Environment]::GetEnvironmentVariable($PfxPasswordEnvironmentVariable)
            if ([string]::IsNullOrEmpty($plainTextPassword)) {
                throw "PFX署名には環境変数${PfxPasswordEnvironmentVariable}が必要である。"
            }
            $pfxCertificate = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($resolvedPfxPath, $plainTextPassword)
            if ($pfxCertificate.Subject -cne $Publisher) {
                throw "manifest PublisherとPFX証明書Subjectが完全一致しない。Publisher='$Publisher' Subject='$($pfxCertificate.Subject)'"
            }
            $signArguments += @("/f", $resolvedPfxPath, "/p", $plainTextPassword)
        }
        if (-not [string]::IsNullOrWhiteSpace($TimestampUrl)) {
            $signArguments += @("/tr", $TimestampUrl, "/td", "SHA256")
        }
        $signArguments += $resolvedOutputPath
        Invoke-NativeCommand -FilePath $resolvedSignToolPath -Arguments $signArguments -Description "signtool sign"
        Invoke-NativeCommand `
            -FilePath $resolvedSignToolPath `
            -Arguments @("verify", "/pa", "/v", $resolvedOutputPath) `
            -Description "signtool verify"
        $signingState = "signed-and-verified"
    }

    Invoke-NativeCommand `
        -FilePath $resolvedMakeAppxPath `
        -Arguments @("unpack", "/p", $resolvedOutputPath, "/d", $verificationRoot, "/o") `
        -Description "makeappx unpack検証"
    foreach ($verifiedPath in @(
        (Join-Path $verificationRoot "AppxManifest.xml"),
        (Join-Path $verificationRoot "app\$executableName"),
        (Join-Path $verificationRoot "Assets\StoreLogo.png"),
        (Join-Path $verificationRoot "Assets\Square150x150Logo.png"),
        (Join-Path $verificationRoot "Assets\Square44x44Logo.png")
    )) {
        if (-not (Test-Path -LiteralPath $verifiedPath -PathType Leaf)) {
            throw "MSIX展開検証で必須ファイルが見つからない: $verifiedPath"
        }
    }

    Write-Host "MSIX package: $resolvedOutputPath" -ForegroundColor Green
    Write-Host "Identity: $PackageName" -ForegroundColor Green
    Write-Host "Publisher: $Publisher" -ForegroundColor Green
    Write-Host "Signing: $signingState" -ForegroundColor $(if ($Unsigned) { "Yellow" } else { "Green" })
    if ($Unsigned) {
        Write-Warning "未署名MSIXは構造検証専用であり、インストール可能な配布物ではない。"
    }
} finally {
    foreach ($temporaryPath in ($stagingRoot, $verificationRoot)) {
        if (Test-Path -LiteralPath $temporaryPath) {
            Remove-Item -LiteralPath $temporaryPath -Recurse -Force
        }
    }
}
