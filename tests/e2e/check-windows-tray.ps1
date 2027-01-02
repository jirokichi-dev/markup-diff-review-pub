<#
.SYNOPSIS
ADR-SC-024: 配布物の実トレイをOS入力で操作し、状態と実画面を検証する。
.PARAMETER ExecutablePath
検証するビルド済みexe。ApplicationIdと排他である。
.PARAMETER ApplicationId
インストール済みMSIXのPackageFamilyName!App。
.PARAMETER ArtifactDirectory
検証JSON、UI情報と画面画像の保存先。
.PARAMETER RestartExplorer
使い捨てGitHub Actions runnerでExplorerを実再起動する。
#>
[CmdletBinding()]
param(
    [string]$ExecutablePath = "",
    [string]$ApplicationId = "",
    [Parameter(Mandatory = $true)][string]$ArtifactDirectory,
    [switch]$RestartExplorer
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
if ($env:GITHUB_ACTIONS -ne "true") {
    throw "実トレイ検証は関連付けアプリを操作するため、使い捨てGitHub Actions runnerで実行すること。"
}
if ([string]::IsNullOrEmpty($ExecutablePath) -eq [string]::IsNullOrEmpty($ApplicationId)) {
    throw "ExecutablePathまたはApplicationIdのどちらか一方を指定すること。"
}
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
$ArtifactDirectory = [IO.Path]::GetFullPath($ArtifactDirectory)
New-Item -ItemType Directory -Path $ArtifactDirectory -Force | Out-Null
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, WindowsBase, System.Drawing, System.Windows.Forms
Add-Type -Path (Join-Path $PSScriptRoot "WindowsTrayDriver.cs") -ReferencedAssemblies @(
    "UIAutomationClient", "UIAutomationTypes", "WindowsBase", "System.Drawing", "System.Windows.Forms"
)
[WindowsTrayDriver]::Initialize()

$isMsix = -not [string]::IsNullOrEmpty($ApplicationId)
$port = if ($isMsix) { 8765 } else { 18765 }
$address = "127.0.0.1:$port"
$url = "http://$address"
$logPath = if ($isMsix) {
    Join-Path $env:LOCALAPPDATA "Markup Diff Review\markup-diff-review.log"
} else {
    Join-Path $ArtifactDirectory "日本語 空白 ログ.log"
}
$processName = "markup-diff-review-windows-x64"
$checks = [Collections.Generic.List[string]]::new()
$iconMatchScores = [Collections.Generic.List[double]]::new()
$resetShutdownCycles = [Collections.Generic.List[object]]::new()
$report = [ordered]@{ target = $(if ($isMsix) { "msix" } else { "exe" }); checks = $checks; icon_matches = $iconMatchScores; reset_shutdown_cycles = $resetShutdownCycles }
$edgePolicy = "HKCU:\Software\Policies\Microsoft\Edge"
$policyExisted = Test-Path $edgePolicy
$oldPolicy = Get-ItemProperty -Path $edgePolicy -Name HideFirstRunExperience -ErrorAction SilentlyContinue

<# .SYNOPSIS 期限内に状態を観測し、未達の場合は失敗する。
.PARAMETER Name 検証対象の説明。
.PARAMETER Condition 状態を返す処理。
.PARAMETER Seconds 全体期限の秒数。
#>
function Wait-State {
    param([string]$Name, [scriptblock]$Condition, [int]$Seconds = 30)
    $deadline = [DateTime]::UtcNow.AddSeconds($Seconds)
    do {
        try {
            $result = & $Condition
            if ($result) { return $result }
        } catch [System.Windows.Automation.ElementNotAvailableException] {
            # Explorerの実再起動・popup消去時のstale要素だけ再取得する。
        }
        Start-Sleep -Milliseconds 250
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Timed out: $Name"
}

<# .SYNOPSIS 完了した検証を機械可読JSONとActionsログへ記録する。
.PARAMETER Name 完了項目名。
#>
function Add-Check {
    param([string]$Name)
    $checks.Add($Name)
    Write-Host "[windows-tray][PASS] $Name"
}

<# .SYNOPSIS トレイを実Shell上で探し、必要ならoverflowをクリックして開く。 #>
function Get-Tray {
    $tray = [WindowsTrayDriver]::FindTray($true)
    if ($null -eq $tray) {
        [WindowsTrayDriver]::Key(0x1B)
        [void](Wait-State "Shell notification area ready" {
            ($null -ne [WindowsTrayDriver]::FindTray($true)) -or [WindowsTrayDriver]::OpenOverflow()
        })
        $tray = Wait-State "visible tray" { [WindowsTrayDriver]::FindTray($true) }
    }
    return $tray
}

<# .SYNOPSIS 実アイコンの描画完了を待ち、クリックできるトレイ要素を返す。
.PARAMETER State 証跡の状態名。
#>
function Get-RenderedTray {
    param([string]$State)
    [void](Get-Tray)
    # Explorer再起動直後はUIA項目の表示とアイコンの実描画に時間差がある。
    $matchedIcon = Wait-State "rendered tray icon matches ICO" {
        $candidate = [WindowsTrayDriver]::FindTray($true)
        if ($null -eq $candidate) { return }
        $match = [WindowsTrayDriver]::MatchIcon($candidate,
            (Join-Path $projectRoot "src\markup_diff_review\static\tray.ico"),
            (Join-Path $ArtifactDirectory "$State-icon.png"))
        if ($match -ge 0.90) { return @{ Tray = $candidate; Score = $match } }
        Write-Host "[windows-tray][ICON] $State score=$match (waiting for rendering)"
    } 15
    $iconMatchScores.Add($matchedIcon.Score)
    return $matchedIcon.Tray
}

<# .SYNOPSIS トレイを右クリックし、日本語メニューと実描画を確認する。
.PARAMETER State 証跡の状態名。
.PARAMETER Keyboard Win+BとShift+F10でメニューを開く場合はtrue。
#>
function Open-Menu {
    param([string]$State, [bool]$Keyboard = $false)
    $tray = Get-RenderedTray $State
    if ($Keyboard) {
        [WindowsTrayDriver]::FocusTrayWithKeyboard()
        [WindowsTrayDriver]::Chord([UInt16[]]@(0x10, 0x79)) # Shift+F10。
    } else { [WindowsTrayDriver]::Click($tray, $true) }
    $menu = Wait-State "native popup" { [WindowsTrayDriver]::FindMenu() }
    $names = [WindowsTrayDriver]::MenuNames($menu)
    if (($names -join "|") -cne "Web UIを開く|ログを開く|終了") {
        throw "日本語メニューまたは順序が一致しない: $($names -join '|')"
    }
    [WindowsTrayDriver]::Screenshot((Join-Path $ArtifactDirectory "$State-menu.png"))
    [WindowsTrayDriver]::Describe() | Set-Content (Join-Path $ArtifactDirectory "$State-ui.txt") -Encoding UTF8
    return $menu
}

<# .SYNOPSIS 実サーバーのHTTP状態を確認する。 #>
function Test-Server {
    try {
        $response = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 2
        return $response.StatusCode -eq 200
    } catch { return $false }
}

<# .SYNOPSIS Explorer復元時のプロセス・通知領域・サーバーの観測値を記録する。
.PARAMETER Restart 復元工程と再起動前のPID・session ID。
#>
function Get-ExplorerRestartDiagnostic {
    param([System.Collections.IDictionary]$Restart)
    $diagnostic = [ordered]@{
        stage = $Restart.stage
        session_id = $Restart.session_id
        old_explorer_ids = @($Restart.old_explorer_ids)
        current_explorer_ids = $null
        new_explorer_ids = $null
        expected_app_ids = @($Restart.expected_app_ids)
        current_app_ids = $null
        notification_area_ready = $null
        tray_present = $null
        tray_visible = $null
        http_ready = $null
        probe_errors = @()
    }
    try {
        $diagnostic.current_explorer_ids = @(Get-Process -Name explorer -ErrorAction SilentlyContinue |
            Where-Object { $_.SessionId -eq $Restart.session_id } | ForEach-Object { $_.Id })
        $diagnostic.new_explorer_ids = @($diagnostic.current_explorer_ids |
            Where-Object { $_ -notin $Restart.old_explorer_ids })
    } catch { $diagnostic.probe_errors += "explorer: $($_.Exception.GetType().Name)" }
    try {
        $diagnostic.current_app_ids = @(Get-Process -Name $processName -ErrorAction SilentlyContinue |
            ForEach-Object { $_.Id })
    } catch { $diagnostic.probe_errors += "application: $($_.Exception.GetType().Name)" }
    try {
        $diagnostic.notification_area_ready = [WindowsTrayDriver]::NotificationAreaReady()
    } catch { $diagnostic.probe_errors += "notification_area: $($_.Exception.GetType().Name)" }
    try {
        $diagnostic.tray_present = $null -ne [WindowsTrayDriver]::FindTray($false)
        $diagnostic.tray_visible = $null -ne [WindowsTrayDriver]::FindTray($true)
    } catch { $diagnostic.probe_errors += "tray: $($_.Exception.GetType().Name)" }
    try {
        $diagnostic.http_ready = Test-Server
    } catch { $diagnostic.probe_errors += "http: $($_.Exception.GetType().Name)" }
    return $diagnostic
}

<# .SYNOPSIS 既存callbackログの件数を数える。
.PARAMETER Text 数えるログ本文。
#>
function Count-Log {
    param([string]$Text)
    if (-not (Test-Path -LiteralPath $logPath)) { return 0 }
    $content = Read-Log
    return [regex]::Matches($content, [regex]::Escape($Text)).Count
}

<# .SYNOPSIS アプリが書込中のログを、書込・削除を拒否せずUTF-8で読む。 #>
function Read-Log {
    $stream = [IO.File]::Open($logPath, [IO.FileMode]::Open, [IO.FileAccess]::Read,
        ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
    try {
        $reader = [IO.StreamReader]::new($stream, [Text.Encoding]::UTF8)
        try { return $reader.ReadToEnd() } finally { $reader.Dispose() }
    } finally { $stream.Dispose() }
}

<# .SYNOPSIS 配布物を起動する。再起動も同じ接続先とログを使う。 #>
function Start-App {
    if ($isMsix) {
        Start-Process "explorer.exe" -ArgumentList "shell:AppsFolder\$ApplicationId"
    } else {
        Start-Process -FilePath $ExecutablePath -WorkingDirectory $ArtifactDirectory -ArgumentList @(
            "--no-open-browser", "--port", "$port", "--log-file", "`"$logPath`""
        )
    }
    [void](Wait-State "server HTTP ready" { Test-Server } 60)
    [void](Get-Tray)
}

<# .SYNOPSIS OS関連付けで開いたブラウザの実ウィンドウとURLを確認する。
.PARAMETER Action 実際のUI入力。
.PARAMETER Name 検証名。
#>
function Assert-Browser {
    param([scriptblock]$Action, [string]$Name)
    $before = Count-Log "Opening browser from Windows tray"
    & $Action
    [void](Wait-State "browser callback" { (Count-Log "Opening browser from Windows tray") -gt $before })
    $browserHandle = Wait-State "associated browser window and URL" {
        [WindowsTrayDriver]::FindBrowserWindow($address)
    }
    [WindowsTrayDriver]::Screenshot((Join-Path $ArtifactDirectory "$Name-browser.png"))
    [WindowsTrayDriver]::ActivateNativeWindow($browserHandle)
    [WindowsTrayDriver]::Chord([UInt16[]]@(0x12, 0x73)) # Alt+F4: 次の操作の前に実ウィンドウを閉じる。
    [void](Wait-State "associated browser closed" { -not [WindowsTrayDriver]::WindowExists($browserHandle) })
    Add-Check $Name
}

<# .SYNOPSIS 日本語メニューの終了を選び、正常停止とアイコン消去を確認する。
.PARAMETER Keyboard キーボードで終了を選択する場合はtrue。
#>
function Stop-App {
    param([bool]$Keyboard)
    $before = Count-Log "Windows tray icon stopped"
    $menu = Open-Menu "exit-$Keyboard" $Keyboard
    if ($Keyboard) {
        [WindowsTrayDriver]::ChooseMenuWithKeyboard("終了")
    } else {
        [WindowsTrayDriver]::Click([WindowsTrayDriver]::FindItem($menu, "終了"), $false)
    }
    [void](Wait-State "tray normal shutdown log" { (Count-Log "Windows tray icon stopped") -gt $before })
    [void](Wait-State "all app processes exited" { @(Get-Process -Name $processName -ErrorAction SilentlyContinue).Count -eq 0 })
    if (Test-Server) { throw "終了後もHTTPが応答している。" }
    [void](Wait-State "tray icon removed from Shell" { $null -eq [WindowsTrayDriver]::FindTray($false) })
    if ((Read-Log) -match "Forcing Windows tray web server shutdown|monitor stopped before web server exit") {
        throw "正常終了時に強制終了経路へ入った。"
    }
    [WindowsTrayDriver]::Screenshot((Join-Path $ArtifactDirectory "stopped-$Keyboard.png"))
}

<# .SYNOPSIS 実HTTP接続をRSTで切り、ブラウザの強制切断を短時間で再現する。 #>
function Reset-HttpConnection {
    $client = [Net.Sockets.TcpClient]::new()
    try {
        $client.ReceiveTimeout = 3000
        $client.SendTimeout = 3000
        $client.Connect('127.0.0.1', $port)
        $stream = $client.GetStream()
        $request = [Text.Encoding]::ASCII.GetBytes("GET / HTTP/1.1`r`nHost: $address`r`n`r`n")
        $stream.Write($request, 0, $request.Length)
        # 応答の開始を受信した後、未読データを残してcloseし、RSTを送る。
        $buffer = [byte[]]::new(1)
        if ($stream.Read($buffer, 0, 1) -ne 1 -or $buffer[0] -ne 72) {
            throw '接続リセット前にHTTP応答の開始を確認できない。'
        }
        $client.LingerState = [Net.Sockets.LingerOption]::new($true, 0)
    } finally { $client.Dispose() }
}

$restartContext = $null
try {
    # OS既定ブラウザは変更せず、使い捨てrunnerのEdge初回案内だけ抑制する。
    New-Item -Path $edgePolicy -Force | Out-Null
    New-ItemProperty -Path $edgePolicy -Name HideFirstRunExperience -Value 1 -PropertyType DWord -Force | Out-Null
    $report.dpi = [WindowsTrayDriver]::Dpi()
    if ($isMsix) {
        [void](Wait-State "installed MSIX server" { Test-Server })
    } else { Start-App }
    Add-Check "startup"

    $menu = Open-Menu "initial"
    Add-Check "icon_pixels_and_unicode_menu"
    [WindowsTrayDriver]::Key(0x1B)
    [void](Wait-State "menu cancelled" { $null -eq [WindowsTrayDriver]::FindMenu() })
    $menu = Open-Menu "reopened"
    Add-Check "menu_cancel_reopen"
    Assert-Browser {
        [WindowsTrayDriver]::Click([WindowsTrayDriver]::FindItem($menu, "Web UIを開く"), $false)
    } "mouse_web_menu"

    Assert-Browser { [WindowsTrayDriver]::Click((Get-RenderedTray "mouse-default"), $false) } "mouse_default_action"
    Assert-Browser {
        [WindowsTrayDriver]::FocusTrayWithKeyboard()
        [WindowsTrayDriver]::Key(0x0D)
    } "keyboard_default_action"

    $before = Count-Log "Opening log file from Windows tray"
    $menu = Open-Menu "log" $true
    [WindowsTrayDriver]::ChooseMenuWithKeyboard("ログを開く")
    [void](Wait-State "log callback" { (Count-Log "Opening log file from Windows tray") -gt $before })
    $logWindow = Wait-State "associated log application" {
        [WindowsTrayDriver]::FindVisibleWindow([IO.Path]::GetFileName($logPath))
    }
    [WindowsTrayDriver]::Screenshot((Join-Path $ArtifactDirectory "log-application.png"))
    # ログの関連付け起動はキーボードで検証済み。後処理は対象HWNDへ通常の終了要求を送る。
    [WindowsTrayDriver]::RequestWindowClose($logWindow)
    [void](Wait-State "associated log application closed" {
        $null -eq [WindowsTrayDriver]::FindVisibleWindow([IO.Path]::GetFileName($logPath))
    })
    Add-Check "keyboard_log_menu"

    Stop-App $true
    Add-Check "keyboard_graceful_exit"
    Start-App
    Add-Check "restart_releases_instance_lock"

    if ($RestartExplorer) {
        # GITHUB_ACTIONSガードにより、利用者PCのExplorerを停止しない。
        $sessionId = [Diagnostics.Process]::GetCurrentProcess().SessionId
        $appIds = @(Get-Process -Name $processName | ForEach-Object { $_.Id })
        $explorers = @(Get-Process explorer | Where-Object { $_.SessionId -eq $sessionId })
        $oldExplorerIds = @($explorers | ForEach-Object { $_.Id })
        $restartContext = [ordered]@{
            stage = "old_explorer_exit"
            session_id = $sessionId
            old_explorer_ids = $oldExplorerIds
            expected_app_ids = $appIds
        }
        if ($oldExplorerIds.Count -eq 0) { throw "Explorerが起動していない。" }
        $explorers | Stop-Process -Force
        [void](Wait-State "old Explorer exited" { @(Get-Process -Id $oldExplorerIds -ErrorAction SilentlyContinue).Count -eq 0 })
        Start-Process "explorer.exe"
        $restartContext.stage = "new_explorer_process"
        [void](Wait-State "new Explorer process" {
            @(Get-Process explorer -ErrorAction SilentlyContinue | Where-Object {
                $_.SessionId -eq $sessionId -and $_.Id -notin $oldExplorerIds
            }).Count -gt 0
        })
        # Windows 11のoverflow内の項目は、展開するまでUIAツリーに現れない。
        $restartContext.stage = "visible_tray"
        [void](Get-Tray)
        $restartContext.stage = "app_pid_http"
        foreach ($appId in $appIds) {
            if ($null -eq (Get-Process -Id $appId -ErrorAction SilentlyContinue)) {
                throw "Explorer再起動中にアプリのPIDが変わった。"
            }
        }
        if (-not (Test-Server)) { throw "Explorer再起動でサーバーが停止した。" }
        $restartContext.stage = "restored_menu"
        $menu = Open-Menu "explorer-restored"
        Assert-Browser {
            [WindowsTrayDriver]::Click([WindowsTrayDriver]::FindItem($menu, "Web UIを開く"), $false)
        } "explorer_restart_and_action"
        $restartContext.stage = "restored"
        $report.explorer_restart = Get-ExplorerRestartDiagnostic $restartContext
    }

    Stop-App $false
    Add-Check "mouse_graceful_exit"

    # 同じexe/MSIXを再利用し、再ビルドやCI再試行なしで各2回確認する。
    for ($cycle = 1; $cycle -le 2; $cycle++) {
        $timer = [Diagnostics.Stopwatch]::StartNew()
        Start-App
        for ($reset = 0; $reset -lt 8; $reset++) { Reset-HttpConnection }
        Stop-App ($cycle -eq 1)
        $timer.Stop()
        $resetShutdownCycles.Add([ordered]@{
            cycle = $cycle; connection_resets = 8; elapsed_ms = $timer.ElapsedMilliseconds
        })
        Write-Host "[windows-tray][PASS] reset_shutdown_cycle=$cycle connection_resets=8 elapsed_ms=$($timer.ElapsedMilliseconds)"
    }
    Add-Check "bounded_reset_shutdown_cycles"
    $report.success = $true
} catch {
    $report.success = $false
    $report.error = $_.Exception.ToString() + "`n" + $_.ScriptStackTrace
    if ($null -ne $restartContext -and $restartContext.stage -ne "restored") {
        try {
            $report.explorer_restart = Get-ExplorerRestartDiagnostic $restartContext
        } catch { Write-Warning "Explorer復元の診断取得失敗: $($_.Exception.GetType().Name)" }
    }
    if (Test-Path -LiteralPath $logPath) {
        $logTail = Read-Log
        Write-Host $logTail.Substring([Math]::Max(0, $logTail.Length - 6000))
    }
    try {
        [WindowsTrayDriver]::Screenshot((Join-Path $ArtifactDirectory "failure.png"))
        $diagnostic = [WindowsTrayDriver]::Describe()
        Write-Output ("[windows-tray][BROWSER] " + [WindowsTrayDriver]::BrowserDiagnostic)
        $diagnostic | Set-Content (Join-Path $ArtifactDirectory "failure-ui.txt") -Encoding UTF8
        Write-Host $diagnostic
    } catch { Write-Warning "診断画像取得失敗: $_" }
    throw
} finally {
    $report | ConvertTo-Json -Depth 5 | Set-Content (Join-Path $ArtifactDirectory "result.json") -Encoding UTF8
    Write-Host ($report | ConvertTo-Json -Depth 5 -Compress)
    # 成功時はすでにメニューから終了済み。失敗時だけ残った配布物を回収する。
    Get-Process -Name $processName -ErrorAction SilentlyContinue | Stop-Process -Force
    if ($null -ne $oldPolicy) {
        Set-ItemProperty -Path $edgePolicy -Name HideFirstRunExperience -Value $oldPolicy.HideFirstRunExperience
    } else {
        Remove-ItemProperty -Path $edgePolicy -Name HideFirstRunExperience -ErrorAction SilentlyContinue
        if (-not $policyExisted) { Remove-Item -Path $edgePolicy -ErrorAction SilentlyContinue }
    }
}
