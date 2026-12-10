<#
.SYNOPSIS
  借り手 PC（友だちのパソコン）で、Quest がつながっている側（USB か ホットスポット）と
  Tailscale の側（相手：lg / 100.107.188.126）をつなぐ。管理者の PowerShell で実行する。

.DESCRIPTION
  1. 実行の前に、Tailscale がオンで lg（100.107.188.126）に届くか（tailscale ping、
     direct＝直接 か DERP＝中継 か）を事前チェックする。届かなければ何も変えずに止まる。
  2. 何を変えるかを最初にすべて表示し、y を入力したときだけ変更する。
  3. 変更した内容は bridge-state.json に保存し、bridge-off.ps1 で元に戻す。
  4. 途中で失敗したり Ctrl+C で中断したりしたら、その場で自動的に元に戻す。
  5. IP 転送は「いまだけ」（ActiveStore）に書くので再起動で消えるが、
     Windows の NAT（GeaspecVdBridge）は再起動しても残るため、終了時は必ず bridge-off.ps1 で消す。
  秘密の値（鍵・パスワード・ユーザー名）は使わないし、保存もしない。

  安全のため、次のネットワークは Quest の側として選べない：
   - インターネットへの出口（既定の経路 0.0.0.0/0）を持つもの（ふだんの Wi-Fi・有線・USB の LAN アダプターやドック）
   - vEthernet（WSL・Hyper-V）、Tailscale、ほかの VPN

  -Mode Nat（ふつうはこちら）
     Windows の NAT（New-NetNat）で、Quest の通信をこのパソコンの Tailscale の
     アドレス（100.x.x.x）に置きかえて lg（100.107.188.126）へ送る。lg 側の設定は不要。
  -Mode Route（予備）
     このパソコンを Tailscale の「サブネット ルーター」にする。Quest のアドレスが
     そのまま lg に見える。Tailscale の管理画面でルートの承認が必要。

.EXAMPLE
  .\bridge-on.ps1 -Side Usb -InterfaceIndex 23   # USB はこの形がおすすめ（番号は adapters.ps1 で確認）
  .\bridge-on.ps1 -Side Hotspot
#>
#Requires -RunAsAdministrator
param(
    [Parameter(Mandatory = $true)][ValidateSet('Usb', 'Hotspot')][string]$Side,
    [ValidateSet('Nat', 'Route')][string]$Mode = 'Nat',
    [string]$Target = 'lg',
    [int]$InterfaceIndex = 0,
    [switch]$IgnoreConflicts,
    [switch]$SkipPeerCheck,
    [switch]$Yes
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'bridge-common.ps1')
$StateFile = Join-Path $PSScriptRoot 'bridge-state.json'
$NatName = $script:NatName
$fallbackIp = if ($Target -eq $script:DefaultTarget) { $script:DefaultTargetIp } else { '' }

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

$VpnPattern = $script:VpnPattern

function Test-SideAdapterAllowed($a) {
    # Quest の側として選んでよいか。だめなら理由（文字列）、よければ $null
    if (Test-IsTailscaleAdapter $a) { return 'Tailscale のネットワークです' }
    if ($a.Name -like 'vEthernet*' -or $a.InterfaceDescription -like 'Hyper-V*') { return 'vEthernet（WSL・Hyper-V）のネットワークです' }
    if ($a.InterfaceDescription -match $VpnPattern -or $a.Name -match $VpnPattern) { return 'VPN のネットワークのようです' }
    $def = Get-NetRoute -InterfaceIndex $a.ifIndex -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue
    if ($def) { return 'インターネットへの出口（既定の経路）を持っています。ふだんの Wi-Fi・有線・USB の LAN アダプターやドックの可能性があります' }
    return $null
}

function Show-UpAdapters {
    Get-NetAdapter | Where-Object { $_.Status -eq 'Up' } | ForEach-Object {
        $addrObj = Get-PreferredIPv4Address $_.ifIndex
        $a = if ($addrObj) { $addrObj.IPAddress } else { '' }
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

# --- 1. Tailscale の側と lg への事前チェック -------------------------------
Write-Step "1. Tailscale がオンか、$Target へ届くか確かめます"
$tsAdapter = Find-TailscaleAdapter
if (-not $tsAdapter) { Stop-WithMessage 'Tailscale のネットワークが見つかりません。Tailscale を入れてログインしてください。何も変えていません。' }
if ($tsAdapter.Status -ne 'Up') { Stop-WithMessage "Tailscale のネットワークが切れています（状態: $($tsAdapter.Status)）。タスクバーの Tailscale で Connect してください。何も変えていません。" }
$tsIp = Get-TailscaleSelfIp
if (-not $tsIp) { Stop-WithMessage 'Tailscale のアドレス（100.64〜100.127 で始まる）がありません。タスクバーの Tailscale で Connect してください。何も変えていません。' }
Write-Host ("  このパソコンの Tailscale：{0}（番号 {1}、アドレス {2}）" -f $tsAdapter.Name, $tsAdapter.ifIndex, $tsIp)

$tsExe = Find-TailscaleExe
$targetIp = if ($fallbackIp) { $fallbackIp } else { $Target }
$targetPath = '未確認'
if (-not $SkipPeerCheck) {
    if (-not $tsExe) { Stop-WithMessage 'tailscale.exe が見つかりません。Tailscale が正しく入っているか確認してください。何も変えていません。' }
    $peer = Test-TailscalePeer -tsExe $tsExe -target $Target -count 3 -fallbackIp $fallbackIp
    if ($peer.Resolved -and $peer.Resolved.Note) {
        Write-Host ("  注：{0}" -f $peer.Resolved.Note) -ForegroundColor Yellow
    }
    if ($peer.RawLines.Count -gt 0) {
        Write-Host ("  tailscale ping {0}（3 回）：" -f $peer.Resolved.PingArg)
        $peer.RawLines | ForEach-Object { Write-Host "    $_" }
    }
    if (-not $peer.Ok) {
        Stop-WithMessage "$($peer.Error) 何も変えていません。"
    }
    $targetIp = $peer.Resolved.Ip
    $targetPath = $peer.Ping.Path
    $msInfo = if ($null -ne $peer.Ping.AvgMs) { ('平均 {0:N0} ms / 最大 {1:N0} ms' -f $peer.Ping.AvgMs, $peer.Ping.MaxMs) } else { '時間不明' }
    Write-Host ("  相手 {0}（{1}）に届きました：{2}（{3}）" -f $Target, $targetIp, $targetPath, $msInfo) -ForegroundColor Green
    if ($targetPath -like 'DERP*') {
        Write-Host '  注意：いまは DERP（中継）です。設定は続けられますが、映像がカクつきやすくなります。' -ForegroundColor Yellow
    }
}
else {
    Write-Host '  （-SkipPeerCheck が指定されたため、相手への tailscale ping を省きました）' -ForegroundColor Yellow
}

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

if ($sideAdapter.Status -ne 'Up') {
    Stop-WithMessage "「$($sideAdapter.Name)」（番号 $($sideAdapter.ifIndex)）はいまつながっていません（状態: $($sideAdapter.Status)）。.\adapters.ps1 で Status が Up の番号を確かめてください。何も変えていません。"
}

$why = Test-SideAdapterAllowed $sideAdapter
if ($why) { Stop-WithMessage "「$($sideAdapter.Name)」（$($sideAdapter.InterfaceDescription)）は選べません：$why。.\adapters.ps1 で USB をつないだあとに新しく出た番号を確かめてください。" }

$sideAddr = Get-PreferredIPv4Address $sideAdapter.ifIndex
if (-not $sideAddr) { Stop-WithMessage "「$($sideAdapter.Name)」に IPv4 アドレスがありません。杉井さんに相談してください（必要なら『インターネット接続の共有』を先に行います）。何も変えていません。" }
$sidePrefix = Get-NetworkPrefix $sideAddr.IPAddress $sideAddr.PrefixLength
Write-Host ("  選びました: {0}（{1}、番号 {2}、アドレス {3}、範囲 {4}）" -f $sideAdapter.Name, $sideAdapter.InterfaceDescription, $sideAdapter.ifIndex, $sideAddr.IPAddress, $sidePrefix)

if ($sideAddr.IPAddress -like '169.254.*') {
    Write-Host '  注意：アドレスが 169.254.x.x です。これは「相手からアドレスをもらえていない」しるしです。' -ForegroundColor Yellow
    Write-Host '        いったん止めて杉井さんに相談するのがおすすめです（必要なら『インターネット接続の共有』を行います）。' -ForegroundColor Yellow
    if (-not $Yes) {
        $a = Read-Host '  それでも続けますか？ (y/N)'
        if ($a.Trim() -ne 'y') { Stop-WithMessage 'やめました。何も変えていません。' }
    }
}

# --- 3. 事前の確認 --------------------------------------------------------
$sideIf = Get-NetIPInterface -InterfaceIndex $sideAdapter.ifIndex -AddressFamily IPv4 -PolicyStore ActiveStore
$tsIf = Get-NetIPInterface -InterfaceIndex $tsAdapter.ifIndex -AddressFamily IPv4 -PolicyStore ActiveStore
$prevRoutes = @()
$newRoutes = @()
if ($Mode -eq 'Nat') {
    $existing = @(Get-NetNat -ErrorAction SilentlyContinue)
    if ($existing.Count -gt 0) {
        Write-Host '  すでに Windows の NAT があります（Windows は NAT を 1 つしか持てません）：' -ForegroundColor Yellow
        $existing | Format-Table Name, InternalIPInterfaceAddressPrefix -AutoSize | Out-String | Write-Host
        Stop-WithMessage 'Hyper-V や Docker などが使っている可能性があります。-Mode Route を試すか、その NAT を止めてからにしてください。'
    }
    # WSL2（Windows 11 では Hidden 属性）や Hyper-V の Default Switch、他 VPN は NAT とぶつかることがある
    $conf = @(Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | Where-Object { Test-IsConflictAdapter $_ })
    if ($conf.Count -gt 0) {
        Write-Host '  NAT とぶつかるかもしれないネットワークが動いています：' -ForegroundColor Yellow
        $conf | ForEach-Object { Write-Host ('    {0}（{1}）' -f $_.Name, $_.InterfaceDescription) }
        if (-not $IgnoreConflicts) {
            Stop-WithMessage 'WSL（wsl --shutdown）・Hyper-V・Docker・ほかの VPN を止めてからもう一度実行するか、-Mode Route を使ってください（分かったうえで続けるときは -IgnoreConflicts）。'
        }
    }
}
else {
    if (-not $tsExe) { Stop-WithMessage 'tailscale.exe が見つかりません。' }
    try { $prevRoutes = Get-AdvertisedRoutes $tsExe }
    catch { Stop-WithMessage '今の Tailscale のルート設定を読めませんでした。上書きして消さないよう、ここで止めます。' }
    $newRoutes = @(@($prevRoutes) + $sidePrefix | Select-Object -Unique)
}

# --- 4. 何をするかを表示 --------------------------------------------------
Write-Step '3. これから次のことをします'
Write-Host ("  つなぐ相手：{0}（{1}、Tailscale の経路：{2}）" -f $Target, $targetIp, $targetPath)
Write-Host ("  (1) IP 転送を「有効」にする（いまだけ。再起動や抜き差しで消える）：{0}（今: {1}）と {2}（今: {3}）" -f $sideAdapter.Name, $sideIf.Forwarding, $tsAdapter.Name, $tsIf.Forwarding)
if ($Mode -eq 'Nat') {
    Write-Host ("  (2) Windows の NAT を作る：New-NetNat -Name {0} -InternalIPInterfaceAddressPrefix {1}（再起動しても残るため、終わったら必ず .\bridge-off.ps1 で消す）" -f $NatName, $sidePrefix)
    Write-Host ("      → Quest から {0}（{1}）への通信は、このパソコンの Tailscale アドレス（{2}）から来たように見えます。" -f $Target, $targetIp, $tsIp)
}
else {
    Write-Host ("  (2) Tailscale のルートを広告する：tailscale set --advertise-routes={0}" -f ($newRoutes -join ','))
    Write-Host ("      （今の広告：{0}）" -f $(if ($prevRoutes.Count) { $prevRoutes -join ',' } else { 'なし' }))
    Write-Host  '      → このあと Tailscale の管理画面（Machines → このパソコン → Edit route settings）で承認が必要です。'
    Write-Host ("      → {0} 側は「Use Tailscale subnets」（accept-routes）が有効である必要があります。" -f $Target)
}
Write-Host ("  しないこと：{0} の設定変更、ファイアウォールの変更、秘密の値の保存。" -f $Target)
Write-Host  '  途中で失敗・中断したら：その場で自動的に元に戻します。'
Write-Host ("  元に戻す方法：.\bridge-off.ps1（USB を抜く・ホットスポットを止める「前」に。記録ファイル: {0}）" -f $StateFile)

if (-not $Yes) {
    $a = Read-Host "`n  続けますか？ (y/N)"
    if ($a.Trim() -ne 'y') { Stop-WithMessage 'やめました。何も変えていません。' }
}

# --- 5. 実行（先に記録してから変える。失敗や Ctrl+C でその場で戻す） ---------
$state = [ordered]@{
    Created            = (Get-Date).ToString('s')
    Target             = $Target
    TargetIp           = $targetIp
    Side               = $Side
    Mode               = $Mode
    SideIfIndex        = $sideAdapter.ifIndex
    SideName           = $sideAdapter.Name
    SidePrefix         = $sidePrefix
    SideForwardingPrev = [string]$sideIf.Forwarding
    TsIfIndex          = $tsAdapter.ifIndex
    TsIp               = $tsIp
    TsForwardingPrev   = [string]$tsIf.Forwarding
    NatCreated         = $false
    RoutesChanged      = $false
    PrevRoutes         = @($prevRoutes)
}
function Save-State { $state | ConvertTo-Json -Depth 5 | Set-Content -Path $StateFile -Encoding UTF8 }

Write-Step '4. 変更しています'
$committed = $false
$errorMsg = $null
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
    $committed = $true
}
catch {
    $errorMsg = $_.Exception.Message
}
finally {
    if (-not $committed) {
        if ($errorMsg) { Write-Host "`n  失敗しました：$errorMsg" -ForegroundColor Red }
        else { Write-Host "`n  途中で中断されました。" -ForegroundColor Yellow }
        Write-Host '  ここまでの変更を元に戻します…' -ForegroundColor Yellow
        if (Restore-Bridge ([pscustomobject]$state)) {
            Remove-Item $StateFile -ErrorAction SilentlyContinue
            Write-Host '  元に戻しました。何も変わっていない状態です。' -ForegroundColor Green
        }
        else {
            Write-Host '  一部戻せませんでした。.\bridge-off.ps1 を実行してください（記録ファイルは残しています）。' -ForegroundColor Red
        }
    }
}
if (-not $committed) { exit 1 }

Write-Step '5. できました'
Write-Host ("  Quest の側の範囲 {0} から Tailscale（{1} / {2}）へ通れるようにしました。" -f $sidePrefix, $Target, $targetIp)
Write-Host '  次に：別の管理者 PowerShell で .\watch.ps1 を動かしながら、Quest の Virtual Desktop を開いてください。'
Write-Host '  終わったら：.\bridge-off.ps1（USB を抜く・ホットスポットを止める前に）'
