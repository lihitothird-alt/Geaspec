# Geaspec テスト環境 (staging, 8001 番) を自動で起動するように、タスク スケジューラに登録する。
#   - ログインしたとき・5 分ごとに見張り役 (run-staging-watchdog.ps1) を起動する (二重には起動しない)
#   - Orca やターミナルを閉じても、テスト環境のサーバーは止まらない
#   - 本番 (8000 番・%LocalAppData%\GeaspecSite・443 番の Funnel) には触らない
#
# 使い方 (lg で、テスト環境を動かしているユーザーの PowerShell から):
#   .\install-staging-autostart.ps1               # ログインしたら起動 (管理者でなくてよい)
#   .\install-staging-autostart.ps1 -AtStartup    # パソコンの起動時にも起動 (ログイン前から。管理者の PowerShell で)
# 元に戻す: .\uninstall-staging-autostart.ps1
param(
    [string]$TaskName = "Geaspec Staging (8001)",
    [string]$StartScript = "$HOME\GeaspecSite-staging\start-staging.ps1",
    [int]$Port = 8001,
    [switch]$AtStartup,
    [switch]$NoStartNow
)
$ErrorActionPreference = "Stop"

if ($Port -eq 8000) { throw "8000 番は本番です。テスト環境の自動起動には使えません" }
if (-not (Test-Path $StartScript)) { throw "テスト環境の起動スクリプトが見つかりません: $StartScript" }
$watchdog = Join-Path $PSScriptRoot "run-staging-watchdog.ps1"
if (-not (Test-Path $watchdog)) { throw "run-staging-watchdog.ps1 が見つかりません: $watchdog" }

# リポジトリの外 (テスト環境のデータのフォルダ) に見張り役を写しておく。
# リポジトリを pull・ブランチ切り替えしても、自動起動が壊れないようにする
$dataDir = Split-Path -Parent $StartScript
$installed = Join-Path $dataDir "run-staging-watchdog.ps1"
Copy-Item -Path $watchdog -Destination $installed -Force

$user = "$env:USERDOMAIN\$env:USERNAME"
$arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$installed`" -StartScript `"$StartScript`" -Port $Port"
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $arguments -WorkingDirectory $dataDir

$triggers = @()
$triggers += New-ScheduledTaskTrigger -AtLogOn -User $user
# 見張り役が何かで止まっても、5 分以内に起動し直す (動いていれば何もしない)
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$triggers += $repeat
if ($AtStartup) {
    $triggers += New-ScheduledTaskTrigger -AtStartup
    # ログインしていなくても動かす (パスワードは保存しない。ネットワークのフォルダは使えないが、テスト環境はローカルだけで動く)
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
} else {
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
}

$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Principal $principal `
    -Settings $settings -Description "Geaspec テスト環境 (port $Port) を自動で起動する。本番 (8000) には触らない。元に戻す: uninstall-staging-autostart.ps1" `
    -Force | Out-Null
Write-Host "登録しました: $TaskName"
Write-Host "  見張り役: $installed"
Write-Host "  ログ:     $(Join-Path $dataDir 'autostart.log')"

if (-not $NoStartNow) {
    Start-ScheduledTask -TaskName $TaskName
    Write-Host "いま起動しました。1 分ほどしてから http://127.0.0.1:$Port/ を開いて確かめてください"
}
Write-Host "Tailscale の 8443 番の公開は、一度 'tailscale funnel --bg --https=8443 http://127.0.0.1:$Port' をしてあれば再起動後も残ります ('tailscale funnel status' で確認)"
