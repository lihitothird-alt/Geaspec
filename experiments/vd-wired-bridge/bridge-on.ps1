<#
.SYNOPSIS
  借り手 PC（ノート PC）で、Quest がつながっている側（USB か ホットスポット）と
  Tailscale の側をつなぐ。管理者の PowerShell で実行する。

.DESCRIPTION
  何をするかを最初に表示し、y を入力したときだけ変更する。
  変更した内容は bridge-state.json に保存し、bridge-off.ps1 で元に戻す。
  秘密の値（鍵・パスワード・ユーザー名）は使わないし、保存もしない。

  -Mode Nat（ふつうはこちら）
     Windows の NAT（New-NetNat）で、Quest の通信をノート PC の Tailscale の
     アドレス（100.x.x.x）に置きかえて home-pc へ送る。home-pc 側の設定は不要。
  -Mode Route（予備）
     ノート PC を Tailscale の「サブネット ルーター」にする。Quest のアドレスが
     そのまま home-pc に見える。Tailscale の管理画面でルートの承認が必要。

.EXAMPLE
  .\bridge-on.ps1 -Side Usb
  .\bridge-on.ps1 -Side Hotspot
  .\bridge-on.ps1 -Side Usb -InterfaceIndex 23
#>
#Requires -RunAsAdministrator
param(
    [Parameter(Mandatory = $true)][ValidateSet('Usb', 'Hotspot')][string]$Side,
    [ValidateSet('Nat', 'Route')][string]$Mode = 'Nat',
    [int]$InterfaceIndex = 0,
    [switch]$Yes
)

$ErrorActionPreference = 'Stop'
$StateFile = Join-Path $PSScriptRoot 'bridge-state.json'
$NatName = 'GeaspecVdBridge'

function Write-Step($text) { Write-Host "`n== $text ==" -ForegroundColor Cyan }
function Stop-WithMessage($text) { Write-Host "`n[止めました] $text" -ForegroundColor Red; exit 1 }

function Get-NetworkPrefix([string]$ip, [int]$len) {
    $bytes = ([System.Net.IPAddress]::Parse($ip)).GetAddressBytes()
    [Array]::Reverse($bytes)
    $n = [BitConverter]::ToUInt32($bytes, 0)
    $all = [uint64]4294967295
    $mask = if ($len -eq 0) { [uint32]0 } else { [uint32](($all -shl (32 - $len)) -band $all) }
    $net = [BitConverter]::GetBytes([uint32]($n -band $mask))
    [Array]::Reverse($net)
    return ('{0}/{1}' -f ([System.Net.IPAddress]::new($net)).ToString(), $len)
}

function Find-TailscaleExe {
    $c = Get-Command tailscale.exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $p = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
    if (Test-Path $p) { return $p }
    return $null
}

function Save-State($state) { $state | ConvertTo-Json -Depth 5 | Set-Content -Path $StateFile -Encoding UTF8 }

if (Test-Path $StateFile) {
    Stop-WithMessage "すでに転送が有効です（$StateFile があります）。先に .\bridge-off.ps1 を実行してください。"
}

# --- 1. Tailscale の側 ---------------------------------------------------
Write-Step '1. Tailscale の側を探します'
$tsAdapter = Get-NetAdapter | Where-Object { $_.InterfaceDescription -like 'Tailscale*' -or $_.Name -like 'Tailscale*' } | Select-Object -First 1
if (-not $tsAdapter) { Stop-WithMessage 'Tailscale のネットワークが見つかりません。Tailscale を入れてログインしてください。' }
if ($tsAdapter.Status -ne 'Up') { Stop-WithMessage "Tailscale のネットワークが切れています（状態: $($tsAdapter.Status)）。タスクバーの Tailscale で Connect してください。" }
$tsIp = (Get-NetIPAddress -InterfaceIndex $tsAdapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like '100.*' } | Select-Object -First 1).IPAddress
Write-Host ("  見つかりました: {0}（番号 {1}、アドレス {2}）" -f $tsAdapter.Name, $tsAdapter.ifIndex, $tsIp)

# --- 2. Quest の側 --------------------------------------------------------
Write-Step "2. Quest の側（$Side）を探します"
$sideAdapter = $null
if ($InterfaceIndex -gt 0) {
    $sideAdapter = Get-NetAdapter -InterfaceIndex $InterfaceIndex -ErrorAction SilentlyContinue
    if (-not $sideAdapter) { Stop-WithMessage "番号 $InterfaceIndex のネットワークはありません。" }
}
elseif ($Side -eq 'Hotspot') {
    $sideAdapter = Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and $_.InterfaceDescription -like '*Wi-Fi Direct Virtual*' } |
        Where-Object { Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like '192.168.137.*' } } |
        Select-Object -First 1
}
else {
    $cands = @(Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and $_.InterfaceDescription -match 'NCM|Remote NDIS|RNDIS|Android|Quest|Meta|Oculus|USB' -and $_.InterfaceDescription -notlike 'Tailscale*' })
    if ($cands.Count -eq 1) { $sideAdapter = $cands[0] }
}

if (-not $sideAdapter) {
    Write-Host '  自動では決められませんでした。いまつながっているネットワークの一覧です：' -ForegroundColor Yellow
    Get-NetAdapter | Where-Object { $_.Status -eq 'Up' } | ForEach-Object {
        $a = (Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress
        '    番号 {0,-4} {1,-28} {2,-45} {3}' -f $_.ifIndex, $_.Name, $_.InterfaceDescription, $a
    } | Write-Host
    if ($Yes) { Stop-WithMessage '-InterfaceIndex で番号を指定してください。' }
    $ans = Read-Host '  Quest の側の「番号」を入力してください（やめるときは何も入れずに Enter）'
    if (-not $ans) { Stop-WithMessage 'やめました。何も変えていません。' }
    $sideAdapter = Get-NetAdapter -InterfaceIndex ([int]$ans) -ErrorAction SilentlyContinue
    if (-not $sideAdapter) { Stop-WithMessage "番号 $ans のネットワークはありません。" }
}
if ($sideAdapter.ifIndex -eq $tsAdapter.ifIndex) { Stop-WithMessage 'Quest の側と Tailscale の側が同じです。番号を選び直してください。' }

$sideAddr = Get-NetIPAddress -InterfaceIndex $sideAdapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $sideAddr) { Stop-WithMessage "「$($sideAdapter.Name)」に IPv4 アドレスがありません。USB のときは README の「インターネット接続の共有」を先に行ってください。" }
$sidePrefix = Get-NetworkPrefix $sideAddr.IPAddress $sideAddr.PrefixLength
Write-Host ("  見つかりました: {0}（{1}、番号 {2}、アドレス {3}、範囲 {4}）" -f $sideAdapter.Name, $sideAdapter.InterfaceDescription, $sideAdapter.ifIndex, $sideAddr.IPAddress, $sidePrefix)

if ($sideAddr.IPAddress -like '169.254.*') {
    Write-Host '  注意：アドレスが 169.254.x.x です。これは「相手からアドレスをもらえていない」しるしです。' -ForegroundColor Yellow
    Write-Host '        README の「インターネット接続の共有（USB のとき）」をしてから、もう一度実行するのがおすすめです。' -ForegroundColor Yellow
    if (-not $Yes) {
        $a = Read-Host '  それでも続けますか？ (y/N)'
        if ($a -ne 'y') { Stop-WithMessage 'やめました。何も変えていません。' }
    }
}

# --- 3. 事前の確認 --------------------------------------------------------
$sideIf = Get-NetIPInterface -InterfaceIndex $sideAdapter.ifIndex -AddressFamily IPv4
$tsIf = Get-NetIPInterface -InterfaceIndex $tsAdapter.ifIndex -AddressFamily IPv4
$tsExe = $null
$prevRoutes = @()
if ($Mode -eq 'Nat') {
    $existing = @(Get-NetNat -ErrorAction SilentlyContinue)
    if ($existing.Count -gt 0) {
        Write-Host '  すでに Windows の NAT があります（Windows は NAT を 1 つしか持てません）：' -ForegroundColor Yellow
        $existing | Format-Table Name, InternalIPInterfaceAddressPrefix -AutoSize | Out-String | Write-Host
        Stop-WithMessage 'Hyper-V や Docker などが使っている可能性があります。-Mode Route を試すか、その NAT を止めてからにしてください。'
    }
}
else {
    $tsExe = Find-TailscaleExe
    if (-not $tsExe) { Stop-WithMessage 'tailscale.exe が見つかりません。' }
    try {
        $prefs = & $tsExe debug prefs | Out-String | ConvertFrom-Json
        if ($prefs.AdvertiseRoutes) { $prevRoutes = @($prefs.AdvertiseRoutes | Where-Object { $_ -ne '0.0.0.0/0' -and $_ -ne '::/0' }) }
    } catch { Write-Host '  （今の Tailscale のルート設定を読めませんでした。空とみなします）' -ForegroundColor Yellow }
}

# --- 4. 何をするかを表示 --------------------------------------------------
Write-Step '3. これから次のことをします'
Write-Host ("  (1) IP 転送を「有効」にする：{0}（今: {1}）と {2}（今: {3}）" -f $sideAdapter.Name, $sideIf.Forwarding, $tsAdapter.Name, $tsIf.Forwarding)
if ($Mode -eq 'Nat') {
    Write-Host ("  (2) Windows の NAT を作る：New-NetNat -Name {0} -InternalIPInterfaceAddressPrefix {1}" -f $NatName, $sidePrefix)
    Write-Host  '      → Quest から home-pc への通信は、このノート PC の Tailscale アドレスから来たように見えます。'
}
else {
    $newRoutes = @($prevRoutes + $sidePrefix | Select-Object -Unique)
    Write-Host ("  (2) Tailscale のルートを広告する：tailscale set --advertise-routes={0}" -f ($newRoutes -join ','))
    Write-Host  '      → このあと Tailscale の管理画面（Machines → このノート PC → Edit route settings）で承認が必要です。'
    Write-Host  '      → home-pc 側は「Use Tailscale subnets」（accept-routes）が有効である必要があります。'
}
Write-Host  '  しないこと：home-pc の設定変更、ファイアウォールの変更、秘密の値の保存。'
Write-Host ("  元に戻す方法：.\bridge-off.ps1（記録ファイル: {0}）" -f $StateFile)

if (-not $Yes) {
    $a = Read-Host "`n  続けますか？ (y/N)"
    if ($a -ne 'y') { Stop-WithMessage 'やめました。何も変えていません。' }
}

# --- 5. 実行（ひとつずつ記録しながら） -------------------------------------
$state = [ordered]@{
    Created            = (Get-Date).ToString('s')
    Side               = $Side
    Mode               = $Mode
    SideIfIndex        = $sideAdapter.ifIndex
    SideName           = $sideAdapter.Name
    SidePrefix         = $sidePrefix
    SideForwardingPrev = [string]$sideIf.Forwarding
    TsIfIndex          = $tsAdapter.ifIndex
    TsForwardingPrev   = [string]$tsIf.Forwarding
    NatCreated         = $false
    RoutesChanged      = $false
    PrevRoutes         = $prevRoutes
}
Save-State $state

Write-Step '4. 変更しています'
Set-NetIPInterface -InterfaceIndex $sideAdapter.ifIndex -AddressFamily IPv4 -Forwarding Enabled
Set-NetIPInterface -InterfaceIndex $tsAdapter.ifIndex -AddressFamily IPv4 -Forwarding Enabled
Write-Host '  (1) IP 転送を有効にしました'

if ($Mode -eq 'Nat') {
    New-NetNat -Name $NatName -InternalIPInterfaceAddressPrefix $sidePrefix | Out-Null
    $state.NatCreated = $true; Save-State $state
    Write-Host '  (2) NAT を作りました'
}
else {
    & $tsExe set ("--advertise-routes=" + ($newRoutes -join ','))
    if ($LASTEXITCODE -ne 0) { Write-Host '  (2) tailscale set が失敗しました。bridge-off.ps1 で元に戻してください。' -ForegroundColor Red; exit 1 }
    $state.RoutesChanged = $true; Save-State $state
    Write-Host '  (2) ルートを広告しました。管理画面で承認してください。'
}

Write-Step '5. できました'
Write-Host "  Quest の側の範囲 $sidePrefix から Tailscale（home-pc）へ通れるようにしました。"
Write-Host '  次に：別の管理者 PowerShell で .\watch.ps1 を動かしながら、Quest の Virtual Desktop を開いてください。'
Write-Host '  終わったら：.\bridge-off.ps1'
