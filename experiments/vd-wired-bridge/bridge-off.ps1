<#
.SYNOPSIS
  bridge-on.ps1 でした変更を元に戻す。管理者の PowerShell で実行する。

.DESCRIPTION
  bridge-state.json（bridge-on.ps1 が書いた記録）を読んで、
  NAT の削除・IP 転送を前の状態に・Tailscale のルートを前の状態に、を行う。
  記録がないときは、名前 GeaspecVdBridge の NAT だけを探して消す。
  「インターネット接続の共有」と「モバイル ホットスポット」は手で戻す（README 参照）。
#>
#Requires -RunAsAdministrator
param([switch]$Yes)

$ErrorActionPreference = 'Continue'
$StateFile = Join-Path $PSScriptRoot 'bridge-state.json'
$NatName = 'GeaspecVdBridge'

function Find-TailscaleExe {
    $c = Get-Command tailscale.exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $p = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
    if (Test-Path $p) { return $p }
    return $null
}

if (-not (Test-Path $StateFile)) {
    Write-Host '記録ファイル（bridge-state.json）がありません。' -ForegroundColor Yellow
    $nat = Get-NetNat -Name $NatName -ErrorAction SilentlyContinue
    if ($nat) {
        Write-Host "名前 $NatName の NAT が残っています。消します。"
        if (-not $Yes) { if ((Read-Host '続けますか？ (y/N)') -ne 'y') { exit 1 } }
        Remove-NetNat -Name $NatName -Confirm:$false
        Write-Host '消しました。'
    }
    else { Write-Host "名前 $NatName の NAT もありません。戻すものはありません。" }
    Write-Host 'IP 転送の前の状態は記録がないので自動では戻せません。次のコマンドで Forwarding が Enabled のものを確認し、'
    Write-Host '必要なら Set-NetIPInterface -InterfaceIndex <番号> -AddressFamily IPv4 -Forwarding Disabled で戻してください。'
    Get-NetIPInterface -AddressFamily IPv4 | Where-Object { $_.Forwarding -eq 'Enabled' } | Format-Table ifIndex, InterfaceAlias, Forwarding -AutoSize
    exit 0
}

$s = Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json

Write-Host "`n== これから次のことをします ==" -ForegroundColor Cyan
if ($s.NatCreated) { Write-Host "  NAT「$NatName」を消す" }
Write-Host ("  IP 転送を前の状態に戻す：番号 {0} → {1}、番号 {2} → {3}" -f $s.SideIfIndex, $s.SideForwardingPrev, $s.TsIfIndex, $s.TsForwardingPrev)
if ($s.RoutesChanged) {
    $prev = @($s.PrevRoutes) -join ','
    Write-Host ("  Tailscale のルート広告を前の状態に戻す：tailscale set --advertise-routes={0}" -f $prev)
}
if (-not $Yes) { if ((Read-Host "`n続けますか？ (y/N)") -ne 'y') { Write-Host 'やめました。'; exit 1 } }

$ok = $true
if ($s.NatCreated) {
    if (Get-NetNat -Name $NatName -ErrorAction SilentlyContinue) {
        Remove-NetNat -Name $NatName -Confirm:$false
        if (Get-NetNat -Name $NatName -ErrorAction SilentlyContinue) { $ok = $false; Write-Host '  NAT を消せませんでした' -ForegroundColor Red }
        else { Write-Host '  NAT を消しました' }
    }
    else { Write-Host '  NAT はもうありませんでした' }
}

foreach ($pair in @(@($s.SideIfIndex, $s.SideForwardingPrev), @($s.TsIfIndex, $s.TsForwardingPrev))) {
    $idx = [int]$pair[0]; $prev = [string]$pair[1]
    if (-not $prev) { $prev = 'Disabled' }
    if (Get-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -ErrorAction SilentlyContinue) {
        Set-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -Forwarding $prev
        Write-Host "  番号 $idx の IP 転送を $prev にしました"
    }
    else { Write-Host "  番号 $idx のネットワークはもうありません（USB を抜いた・ホットスポットを止めた）。戻す必要はありません。" }
}

if ($s.RoutesChanged) {
    $ts = Find-TailscaleExe
    if ($ts) {
        & $ts set ("--advertise-routes=" + (@($s.PrevRoutes) -join ','))
        if ($LASTEXITCODE -eq 0) { Write-Host '  Tailscale のルート広告を戻しました（管理画面の承認済みルートも不要なら消してください）' }
        else { $ok = $false; Write-Host '  tailscale set が失敗しました' -ForegroundColor Red }
    }
    else { $ok = $false; Write-Host '  tailscale.exe が見つからずルートを戻せませんでした' -ForegroundColor Red }
}

if ($ok) {
    Remove-Item $StateFile
    Write-Host "`n元に戻しました。インターネット接続の共有やホットスポットを使った場合は、README の「元に戻す」も行ってください。" -ForegroundColor Green
}
else {
    Write-Host "`n一部戻せませんでした。記録ファイルは残しています。もう一度実行してください（この設定は再起動しても残ります）。" -ForegroundColor Yellow
}
