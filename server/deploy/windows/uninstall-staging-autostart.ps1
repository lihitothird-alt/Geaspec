# install-staging-autostart.ps1 で登録した、テスト環境 (staging) の自動起動を元に戻す。
#   - タスク スケジューラの登録を消し、見張り役とテスト環境のサーバー (staging.py) を止める
#   - install がテスト環境のデータのフォルダに写した run-staging-watchdog.ps1 も消す
#   - 本番 (8000 番・%LocalAppData%\GeaspecSite) には触らない
# 使い方:
#   .\uninstall-staging-autostart.ps1                     # 登録を消して、テスト環境のサーバーも止める
#   .\uninstall-staging-autostart.ps1 -KeepServerRunning  # 登録だけ消す (動いているサーバーはそのまま)
param(
    [string]$TaskName = "Geaspec Staging (8001)",
    [string]$DataDir = "$HOME\GeaspecSite-staging",
    [switch]$KeepServerRunning
)
$ErrorActionPreference = "Stop"

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "登録を消しました: $TaskName"
} else {
    Write-Host "登録はありませんでした: $TaskName"
}

# 見張り役 (残っていれば) を止める
Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" |
    Where-Object { $_.CommandLine -like "*run-staging-watchdog.ps1*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Write-Host "見張り役を止めました (PID $($_.ProcessId))" }

if (-not $KeepServerRunning) {
    # テスト環境のサーバーだけを止める (コマンドラインに staging.py を含む python)。本番 (8000) の python は対象外
    Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
        Where-Object { $_.CommandLine -like "*staging.py*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Write-Host "テスト環境のサーバーを止めました (PID $($_.ProcessId))" }
}
# install が写した見張り役を消す (ログ autostart.log は調べるときのために残す)
$copied = Join-Path $DataDir "run-staging-watchdog.ps1"
if (Test-Path $copied) {
    Remove-Item -Path $copied -Force
    Write-Host "写した見張り役を消しました: $copied"
}
Write-Host "元に戻しました。手で起動するときは、これまでどおり start-staging.ps1 を使ってください"
