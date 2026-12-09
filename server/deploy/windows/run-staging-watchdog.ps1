# Geaspec テスト環境 (staging) を動かし続ける見張り役。タスク スケジューラから起動される。
#   - 8001 番 (テスト環境) で誰も待ち受けていなければ start-staging.ps1 を起動する
#   - サーバーが止まったら、少し待ってから起動し直す
#   - 本番 (8000 番・%LocalAppData%\GeaspecSite) には触らない
# 手で動かす必要はありません。設定は install-staging-autostart.ps1 で行います。
param(
    [string]$StartScript = "$HOME\GeaspecSite-staging\start-staging.ps1",
    [int]$Port = 8001,
    [int]$RestartDelaySec = 15,
    [string]$LogFile = "$HOME\GeaspecSite-staging\autostart.log"
)
$ErrorActionPreference = "Continue"

function Write-Log([string]$message) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $message
    try { Add-Content -Path $LogFile -Value $line -Encoding UTF8 } catch { }
}

function Test-PortListening([int]$p) {
    try {
        return [bool](Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction Stop)
    } catch {
        return $false
    }
}

if ($Port -eq 8000) {
    Write-Log "8000 番は本番なので扱いません。終了します"
    exit 2
}
if (-not (Test-Path $StartScript)) {
    Write-Log "起動スクリプトが見つかりません: $StartScript"
    exit 2
}

Write-Log "見張りを始めました (port $Port, $StartScript)"
while ($true) {
    if (Test-PortListening $Port) {
        # 手で起動したものなど、もう動いているときは何もしない
        Start-Sleep -Seconds 60
        continue
    }
    Write-Log "テスト環境のサーバーを起動します"
    $started = Get-Date
    try {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $StartScript 2>&1 | ForEach-Object { "$_" } | Add-Content -Path $LogFile -Encoding UTF8
        Write-Log ("テスト環境のサーバーが止まりました (終了コード {0})" -f $LASTEXITCODE)
    } catch {
        Write-Log "テスト環境のサーバーを起動できませんでした: $_"
    }
    # すぐに落ち続けるときは、間をあけてログが埋まらないようにする
    if (((Get-Date) - $started).TotalSeconds -lt 60) {
        Start-Sleep -Seconds ([Math]::Max($RestartDelaySec, 60))
    } else {
        Start-Sleep -Seconds $RestartDelaySec
    }
}
