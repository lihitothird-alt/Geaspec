<#
.SYNOPSIS
  借り手 PC（ノート PC）で、Quest がつながっている側（USB か ホットスポット）と
  Tailscale の側をつなぐ。管理者の PowerShell で実行する。

.DESCRIPTION
  何をするかを最初に表示し、y を入力したときだけ変更する。
  変更した内容は bridge-state.json に保存し、bridge-off.ps1 で元に戻す。
  途中で失敗したら、その場で自動的に元に戻す。
  IP 転送は「いまだけ」（ActiveStore）に書くので、再起動や USB の抜き差しでも消える。
  秘密の値（鍵・パスワード・ユーザー名）は使わないし、保存もしない。

  安全のため、次のネットワークは Quest の側として選べない：
   - インターネットへの出口（既定の経路 0.0.0.0/0）を持つもの（ふだんの Wi-Fi・有線・USB の LAN アダプターやドック）
   - vEthernet（WSL・Hyper-V）、Tailscale、ほかの VPN

  -Mode Nat（ふつうはこちら）
     Windows の NAT（New-NetNat）で、Quest の通信をノート PC の Tailscale の
     アドレス（100.x.x.x）に置きかえて lender-pc へ送る。lender-pc 側の設定は不要。
  -Mode Route（予備）
     ノート PC を Tailscale の「サブネット ルーター」にする。Quest のアドレスが
     そのまま lender-pc に見える。Tailscale の管理画面でルートの承認が必要。

.EXAMPLE
  .\bridge-on.ps1 -Side Usb -InterfaceIndex 23   # USB はこの形がおすすめ（番号は adapters.ps1 で確認）
  .\bridge-on.ps1 -Side Hotspot
#>
#Requires -RunAsAdministrator
param(
    [Parameter(Mandatory = $true)][ValidateSet('Usb', 'Hotspot')][string]$Side,
    [ValidateSet('Nat', 'Route')][string]$Mode = 'Nat',
    [int]$InterfaceIndex = 0,
    [switch]$IgnoreConflicts,
    [switch]$Yes
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'bridge-common.ps1')
$StateFile = Join-Path $PSScriptRoot 'bridge-state.json'
$NatName = $script:NatName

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

$VpnPattern = 'WireGuard|OpenVPN|TAP-Windows|Wintun|ZeroTier|Cisco|AnyConnect|FortiClient|Fortinet|GlobalProtect|PANGP|NordLynx|Juniper|Pulse|SonicWall|VPN'

function Test-SideAdapterAllowed($a) {
    # Quest の側として選んでよいか。だめなら理由（文字列）、よければ $null
    if ($a.InterfaceDescription -like 'Tailscale*' -or $a.Name -like 'Tailscale*') { return 'Tailscale のネットワークです' }
    if ($a.Name -like 'vEthernet*' -or $a.InterfaceDescription -like 'Hyper-V*') { return 'vEthernet（WSL・Hyper-V）のネットワークです' }
    if ($a.InterfaceDescription -match $VpnPattern -or $a.Name -match $VpnPattern) { return 'VPN のネットワークのようです' }
    $def = Get-NetRoute -InterfaceIndex $a.ifIndex -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue
    if ($def) { return 'インターネットへの出口（既定の経路）を持っています。ふだんの Wi-Fi・有線・USB の LAN アダプターやドックの可能性があります' }
    return $null
}

function Show-UpAdapters {
    Get-NetAdapter | Where-Object { $_.Status -eq 'Up' } | ForEach-Object {
        $a = (Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress
        $why = Test-SideAdapterAllowed $_
        $mark = if ($why) { '（選べません）' } else { '' }
        '    番号 {0,-4} {1,-28} {2,-45} {3,-16} {4}' -f $_.ifIndex, $_.Name, $_.InterfaceDescription, $a, $mark
    } | Write-Host
}

if (Test-Path $StateFile) {
    Stop-WithMessage "すでに転送が有効です（$StateFile があります）。先に .\bridge-off.ps1 を実行してください。"
}
if (Get-NetNat -Name $NatName -ErrorAction SilentlyContinue) {
    Stop-WithMessage "前回の NAT「$NatName」が残っています。先に .\bridge-off.ps1 を実行してください。"
}

# --- 1. Tailscale の側 ---------------------------------------------------
Write-Step '1. Tailscale の側を探します'
$tsAdapter = Find-TailscaleAdapter
if (-not $tsAdapter) { Stop-WithMessage 'Tailscale のネットワークが見つかりません。Tailscale を入れてログインしてください。' }
if ($tsAdapter.Status -ne 'Up') { Stop-WithMessage "Tailscale のネットワークが切れています（状態: $($tsAdapter.Status)）。タスクバーの Tailscale で Connect してください。" }
$tsIp = (Get-NetIPAddress -InterfaceIndex $tsAdapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -match $script:TailscaleIpPattern } | Select-Object -First 1).IPAddress
if (-not $tsIp) { Stop-WithMessage 'Tailscale のアドレス（100.64〜100.127 で始まる）がありません。タスクバーの Tailscale で Connect してください。' }
Write-Host ("  見つかりました: {0}（番号 {1}、アドレス {2}）" -f $tsAdapter.Name, $tsAdapter.ifIndex, $tsIp)

# --- 2. Quest の側 --------------------------------------------------------
Write-Step "2. Quest の側（$Side）を探します"
$sideAdapter = $null
if ($InterfaceIndex -gt 0) {
    $sideAdapter = Get-NetAdapter -InterfaceIndex $InterfaceIndex -ErrorAction SilentlyContinue
    if (-not $sideAdapter) { Stop-WithMessage "番号 $InterfaceIndex のネットワークはありません。.\adapters.ps1 で番号を確かめてください。" }
}
elseif ($Side -eq 'Hotspot') {
    $sideAdapter = Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and $_.InterfaceDescription -like '*Wi-Fi Direct Virtual*' } |
        Where-Object { Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like '192.168.137.*' } } |
        Select-Object -First 1
}
else {
    # USB NCM らしい名前のものだけ。「USB」だけの名前（USB の LAN アダプターやドック）は選ばない。
    $cands = @(Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and $_.InterfaceDescription -match 'NCM|Remote NDIS|RNDIS|Android|Quest|Meta|Oculus' } |
            Where-Object { -not (Test-SideAdapterAllowed $_) })
    if ($cands.Count -eq 1) { $sideAdapter = $cands[0] }
    elseif ($cands.Count -gt 1) { Write-Host '  USB NCM らしいものが 2 つ以上あります。番号で選んでください。' -ForegroundColor Yellow }
}

if (-not $sideAdapter) {
    Write-Host '  自動では決められませんでした。いまつながっているネットワークの一覧です：' -ForegroundColor Yellow
    Show-UpAdapters
    if ($Yes) { Stop-WithMessage '-InterfaceIndex で番号を指定してください。' }
    $ans = Read-Host '  Quest の側の「番号」を入力してください（やめるときは何も入れずに Enter）'
    if (-not $ans) { Stop-WithMessage 'やめました。何も変えていません。' }
    $n = 0
    if (-not [int]::TryParse($ans.Trim(), [ref]$n)) { Stop-WithMessage "「$ans」は番号ではありません。何も変えていません。" }
    $sideAdapter = Get-NetAdapter -InterfaceIndex $n -ErrorAction SilentlyContinue
    if (-not $sideAdapter) { Stop-WithMessage "番号 $n のネットワークはありません。" }
}

$why = Test-SideAdapterAllowed $sideAdapter
if ($why) { Stop-WithMessage "「$($sideAdapter.Name)」（$($sideAdapter.InterfaceDescription)）は選べません：$why。.\adapters.ps1 で USB をつないだあとに新しく出た番号を確かめてください。" }

$sideAddr = Get-NetIPAddress -InterfaceIndex $sideAdapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $sideAddr) { Stop-WithMessage "「$($sideAdapter.Name)」に IPv4 アドレスがありません。USB のときは README の A-2「インターネット接続の共有」を先に行ってください。" }
$sidePrefix = Get-NetworkPrefix $sideAddr.IPAddress $sideAddr.PrefixLength
Write-Host ("  選びました: {0}（{1}、番号 {2}、アドレス {3}、範囲 {4}）" -f $sideAdapter.Name, $sideAdapter.InterfaceDescription, $sideAdapter.ifIndex, $sideAddr.IPAddress, $sidePrefix)

if ($sideAddr.IPAddress -like '169.254.*') {
    Write-Host '  注意：アドレスが 169.254.x.x です。これは「相手からアドレスをもらえていない」しるしです。' -ForegroundColor Yellow
    Write-Host '        README の A-2「インターネット接続の共有」をしてから、もう一度実行するのがおすすめです。' -ForegroundColor Yellow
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
$newRoutes = @()
if ($Mode -eq 'Nat') {
    $existing = @(Get-NetNat -ErrorAction SilentlyContinue)
    if ($existing.Count -gt 0) {
        Write-Host '  すでに Windows の NAT があります（Windows は NAT を 1 つしか持てません）：' -ForegroundColor Yellow
        $existing | Format-Table Name, InternalIPInterfaceAddressPrefix -AutoSize | Out-String | Write-Host
        Stop-WithMessage 'Hyper-V や Docker などが使っている可能性があります。-Mode Route を試すか、その NAT を止めてからにしてください。'
    }
    # WSL2 や Hyper-V の Default Switch は Get-NetNat に出ない NAT を使うことがある
    $conf = @(Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.Status -eq 'Up' -and ($_.Name -like 'vEthernet*' -or (($_.InterfaceDescription -match $VpnPattern) -and $_.InterfaceDescription -notlike 'Tailscale*')) })
    if ($conf.Count -gt 0) {
        Write-Host '  NAT とぶつかるかもしれないネットワークが動いています：' -ForegroundColor Yellow
        $conf | ForEach-Object { Write-Host ('    {0}（{1}）' -f $_.Name, $_.InterfaceDescription) }
        if (-not $IgnoreConflicts) {
            Stop-WithMessage 'WSL（wsl --shutdown）・Hyper-V・Docker・ほかの VPN を止めてからもう一度実行するか、-Mode Route を使ってください（分かったうえで続けるときは -IgnoreConflicts）。'
        }
    }
}
else {
    $tsExe = Find-TailscaleExe
    if (-not $tsExe) { Stop-WithMessage 'tailscale.exe が見つかりません。' }
    try { $prevRoutes = Get-AdvertisedRoutes $tsExe }
    catch { Stop-WithMessage '今の Tailscale のルート設定を読めませんでした。上書きして消さないよう、ここで止めます。' }
    $newRoutes = @(@($prevRoutes) + $sidePrefix | Select-Object -Unique)
}

# --- 4. 何をするかを表示 --------------------------------------------------
Write-Step '3. これから次のことをします'
Write-Host ("  (1) IP 転送を「有効」にする（いまだけ。再起動や抜き差しで消える）：{0}（今: {1}）と {2}（今: {3}）" -f $sideAdapter.Name, $sideIf.Forwarding, $tsAdapter.Name, $tsIf.Forwarding)
if ($Mode -eq 'Nat') {
    Write-Host ("  (2) Windows の NAT を作る：New-NetNat -Name {0} -InternalIPInterfaceAddressPrefix {1}" -f $NatName, $sidePrefix)
    Write-Host  '      → Quest から lender-pc への通信は、このノート PC の Tailscale アドレスから来たように見えます。'
}
else {
    Write-Host ("  (2) Tailscale のルートを広告する：tailscale set --advertise-routes={0}" -f ($newRoutes -join ','))
    Write-Host ("      （今の広告：{0}）" -f $(if ($prevRoutes.Count) { $prevRoutes -join ',' } else { 'なし' }))
    Write-Host  '      → このあと Tailscale の管理画面（Machines → このノート PC → Edit route settings）で承認が必要です。'
    Write-Host  '      → lender-pc 側は「Use Tailscale subnets」（accept-routes）が有効である必要があります。'
}
Write-Host  '  しないこと：lender-pc の設定変更、ファイアウォールの変更、秘密の値の保存。'
Write-Host  '  途中で失敗したら：その場で自動的に元に戻します。'
Write-Host ("  元に戻す方法：.\bridge-off.ps1（USB を抜く・ホットスポットを止める「前」に。記録ファイル: {0}）" -f $StateFile)

if (-not $Yes) {
    $a = Read-Host "`n  続けますか？ (y/N)"
    if ($a -ne 'y') { Stop-WithMessage 'やめました。何も変えていません。' }
}

# --- 5. 実行（先に記録してから変える。失敗したらその場で戻す） ----------------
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
    PrevRoutes         = @($prevRoutes)
}
function Save-State { $state | ConvertTo-Json -Depth 5 | Set-Content -Path $StateFile -Encoding UTF8 }

Write-Step '4. 変更しています'
try {
    Save-State
    foreach ($idx in @($sideAdapter.ifIndex, $tsAdapter.ifIndex)) {
        if (-not (Set-ForwardingChecked $idx 'Enabled')) { throw "番号 $idx の IP 転送を有効にできませんでした" }
    }
    Write-Host '  (1) IP 転送を有効にしました'

    if ($Mode -eq 'Nat') {
        $state.NatCreated = $true; Save-State     # 先に「作るつもり」を記録
        New-NetNat -Name $NatName -InternalIPInterfaceAddressPrefix $sidePrefix -ErrorAction Stop | Out-Null
        Write-Host '  (2) NAT を作りました'
    }
    else {
        $state.RoutesChanged = $true; Save-State  # 先に「変えるつもり」を記録
        & $tsExe set ("--advertise-routes=" + ($newRoutes -join ','))
        if ($LASTEXITCODE -ne 0) { throw 'tailscale set が失敗しました' }
        Write-Host '  (2) ルートを広告しました。管理画面で承認してください。'
    }
}
catch {
    Write-Host "`n  失敗しました：$($_.Exception.Message)" -ForegroundColor Red
    Write-Host '  ここまでの変更を元に戻します…' -ForegroundColor Yellow
    if (Restore-Bridge ([pscustomobject]$state)) {
        Remove-Item $StateFile -ErrorAction SilentlyContinue
        Write-Host '  元に戻しました。何も変わっていない状態です。' -ForegroundColor Green
    }
    else {
        Write-Host '  一部戻せませんでした。.\bridge-off.ps1 を実行してください（記録ファイルは残しています）。' -ForegroundColor Red
    }
    exit 1
}

Write-Step '5. できました'
Write-Host "  Quest の側の範囲 $sidePrefix から Tailscale（lender-pc）へ通れるようにしました。"
Write-Host '  次に：別の管理者 PowerShell で .\watch.ps1 を動かしながら、Quest の Virtual Desktop を開いてください。'
Write-Host '  終わったら：.\bridge-off.ps1（USB を抜く・ホットスポットを止める前に）'
