<#
.SYNOPSIS
  実験中に友だちのパソコン（借り手 PC）で動かしておく「見張り」（管理者の PowerShell、何も変更しない）。
  2 秒ごとに次を表示する：
   - Quest の側と Tailscale の側を流れる量（Mbps）。映像が流れると数十 Mbps になる
   - Quest の側に見える相手（Quest のアドレス）
   - NAT を通った通信（Quest → lg / 100.107.188.126 など）
  Ctrl+C で止める。
#>
param([int]$IntervalSec = 2)

. (Join-Path $PSScriptRoot 'bridge-common.ps1')
$StateFile = Join-Path $PSScriptRoot 'bridge-state.json'
$sideIdx = $null
$targetName = $script:DefaultTarget
$targetIp = $script:DefaultTargetIp
if (Test-Path $StateFile) {
    try {
        $stObj = Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($stObj.SideIfIndex) { $sideIdx = [int]$stObj.SideIfIndex }
        if ($stObj.Target) { $targetName = [string]$stObj.Target }
        if ($stObj.TargetIp) { $targetIp = [string]$stObj.TargetIp }
    } catch { }
}
$ts = Find-TailscaleAdapter
if (-not $sideIdx) { Write-Host 'bridge-state.json がないので、Quest の側が分かりません。Tailscale の量だけ表示します。' -ForegroundColor Yellow }

function Get-Bytes($idx) {
    if (-not $idx) { return $null }
    $a = Get-NetAdapter -InterfaceIndex $idx -ErrorAction SilentlyContinue
    if (-not $a) { return $null }
    $st = Get-NetAdapterStatistics -Name $a.Name -ErrorAction SilentlyContinue
    if (-not $st) { return $null }
    return @{ Rx = [double]$st.ReceivedBytes; Tx = [double]$st.SentBytes }
}

$prevSide = Get-Bytes $sideIdx; $prevTs = if ($ts) { Get-Bytes $ts.ifIndex } else { $null }
while ($true) {
    Start-Sleep -Seconds $IntervalSec
    $nowSide = Get-Bytes $sideIdx; $nowTs = if ($ts) { Get-Bytes $ts.ifIndex } else { $null }
    Clear-Host
    Write-Host ("見張り中 {0}（相手: {1} / {2}、Ctrl+C で止める）" -f (Get-Date -Format 'HH:mm:ss'), $targetName, $targetIp) -ForegroundColor Cyan
    if ($nowSide -and $prevSide) {
        Write-Host ('  Quest の側   ：Quest へ {0,7:N1} Mbps / Quest から {1,7:N1} Mbps' -f (($nowSide.Tx - $prevSide.Tx) * 8 / 1e6 / $IntervalSec), (($nowSide.Rx - $prevSide.Rx) * 8 / 1e6 / $IntervalSec))
    }
    elseif ($sideIdx) { Write-Host '  Quest の側   ：見つかりません（USB が抜けた・ホットスポットが止まった？）' -ForegroundColor Yellow }
    if ($nowTs -and $prevTs) {
        Write-Host ('  Tailscale 側：受信   {0,7:N1} Mbps / 送信     {1,7:N1} Mbps' -f (($nowTs.Rx - $prevTs.Rx) * 8 / 1e6 / $IntervalSec), (($nowTs.Tx - $prevTs.Tx) * 8 / 1e6 / $IntervalSec))
    }
    if ($sideIdx) {
        Write-Host "`n  Quest の側に見える相手："
        Get-NetNeighbor -InterfaceIndex $sideIdx -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.State -in 'Reachable', 'Stale', 'Delay', 'Probe' -and $_.IPAddress -notmatch '\.255$|^22[4-9]\.|^23\d\.' } |
            ForEach-Object { Write-Host ('    {0,-16} {1}' -f $_.IPAddress, $_.State) }
    }
    Write-Host "`n  NAT を通った通信（新しいもの最大 15 件）："
    $sess = @(Get-NetNatSession -ErrorAction SilentlyContinue | Select-Object -Last 15)
    if ($sess.Count -eq 0) { Write-Host '    （まだありません）' }
    foreach ($x in $sess) {
        $mark = if ($x.ExternalDestinationAddress -eq $targetIp) { "← $targetName（Tailscale）へ" }
            elseif ($x.ExternalDestinationAddress -match $script:TailscaleIpPattern) { '← Tailscale へ' }
            else { '' }
        Write-Host ('    {0}:{1} → {2}:{3} {4} {5}' -f $x.InternalSourceAddress, $x.InternalSourcePort, $x.ExternalDestinationAddress, $x.ExternalDestinationPort, $x.Protocol, $mark)
    }
    $prevSide = $nowSide; $prevTs = $nowTs
}
