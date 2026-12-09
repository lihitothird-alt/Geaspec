<#
  bridge-on.ps1 / bridge-off.ps1 / precheck.ps1 が共通で使う関数（直接は実行しない）。
#>

$script:NatName = 'GeaspecVdBridge'
$script:DefaultTarget = 'lg'
$script:DefaultTargetIp = '100.107.188.126'
$script:TailscaleIpPattern = '^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.'
$script:VpnPattern = 'WireGuard|OpenVPN|TAP-Windows|Wintun|ZeroTier|Cisco|AnyConnect|FortiClient|Fortinet|GlobalProtect|PANGP|NordLynx|Juniper|Pulse|SonicWall|VPN'

function Test-IsTailscaleAdapter($a) {
    return ($a.InterfaceDescription -like 'Tailscale*' -or $a.Name -like 'Tailscale*')
}

function Test-IsConflictAdapter($a) {
    # NAT と衝突しうる仮想ネットワーク（WSL2 / Hyper-V / Tailscale 以外の VPN）か判定する
    if (-not $a -or $a.Status -ne 'Up') { return $false }
    if (Test-IsTailscaleAdapter $a) { return $false }
    if ($a.Name -like 'vEthernet*' -or $a.InterfaceDescription -like 'Hyper-V*') { return $true }
    if ($a.InterfaceDescription -match $script:VpnPattern -or $a.Name -match $script:VpnPattern) { return $true }
    return $false
}

function Find-TailscaleExe {
    $c = Get-Command tailscale.exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $p = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
    if (Test-Path $p) { return $p }
    return $null
}

function Find-TailscaleAdapter {
    Get-NetAdapter -ErrorAction SilentlyContinue |
        Where-Object { $_.InterfaceDescription -like 'Tailscale*' -or $_.Name -like 'Tailscale*' } |
        Select-Object -First 1
}

function Get-TailscaleSelfIp {
    $a = Find-TailscaleAdapter
    if (-not $a) { return $null }
    return (Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -match $script:TailscaleIpPattern } |
        Select-Object -First 1).IPAddress
}

function Get-PreferredIPv4Address([int]$ifIndex) {
    $addrs = @(Get-NetIPAddress -InterfaceIndex $ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue)
    if ($addrs.Count -eq 0) { return $null }
    $nonApipa = $addrs | Where-Object { $_.IPAddress -notlike '169.254.*' } | Select-Object -First 1
    if ($nonApipa) { return $nonApipa }
    return ($addrs | Select-Object -First 1)
}

function Resolve-TailscaleTarget([string]$tsExe, [string]$target, [string]$fallbackIp = '') {
    if ($target -match $script:TailscaleIpPattern) {
        return [pscustomobject]@{
            Ok           = $true
            Target       = $target
            Ip           = $target
            PingArg      = $target
            FallbackUsed = $false
            Note         = $null
        }
    }

    $prevEap = $ErrorActionPreference
    $resolved = $null
    $rc = 1
    try {
        $ErrorActionPreference = 'Continue'
        $resolved = (& $tsExe ip -4 $target 2>$null | Select-Object -First 1)
        $rc = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $prevEap }
    if ($rc -eq 0 -and $resolved -and $resolved.Trim() -match '^\d+\.\d+\.\d+\.\d+$') {
        $ip = $resolved.Trim()
        return [pscustomobject]@{
            Ok           = $true
            Target       = $target
            Ip           = $ip
            PingArg      = $target
            FallbackUsed = $false
            Note         = $null
        }
    }

    if ($fallbackIp -and $fallbackIp -match $script:TailscaleIpPattern) {
        return [pscustomobject]@{
            Ok           = $true
            Target       = $target
            Ip           = $fallbackIp
            PingArg      = $fallbackIp
            FallbackUsed = $true
            Note         = "名前「$target」を引けなかったため、アドレス $fallbackIp を使って確認します"
        }
    }

    return [pscustomobject]@{
        Ok           = $false
        Target       = $target
        Ip           = $null
        PingArg      = $null
        FallbackUsed = $false
        Note         = "「$target」が Tailscale に見つかりません。tailscale status の 2 列目の名前、またはアドレス（例: $script:DefaultTargetIp）を -Target で指定してください。"
    }
}

function Parse-TailscalePingLines([string[]]$lines) {
    $arr = @($lines | Where-Object { $null -ne $_ } | ForEach-Object { [string]$_ })
    $direct = @($arr | Where-Object { $_ -match 'pong' -and $_ -notmatch 'DERP' }).Count
    $derp = @($arr | Where-Object { $_ -match 'pong' -and $_ -match 'via DERP' }).Count
    $tms = @($arr | ForEach-Object {
        if ($_ -match 'pong.*in\s+([\d\.]+)\s*ms') { [double]$Matches[1] }
    })
    $path = if ($direct -gt 0 -and $derp -eq 0) {
        'direct（直接）'
    }
    elseif ($direct -gt 0) {
        '最初は DERP、のちに direct'
    }
    elseif ($derp -gt 0) {
        'DERP（中継）'
    }
    else {
        '応答なし'
    }
    $avg = if ($tms.Count -gt 0) { ($tms | Measure-Object -Average).Average } else { $null }
    $max = if ($tms.Count -gt 0) { ($tms | Measure-Object -Maximum).Maximum } else { $null }
    return [pscustomobject]@{
        Reachable   = (($direct + $derp) -gt 0)
        DirectCount = $direct
        DerpCount   = $derp
        Path        = $path
        AvgMs       = $avg
        MaxMs       = $max
        Samples     = $tms.Count
    }
}

function Test-TailscalePeer([string]$tsExe, [string]$target, [int]$count = 3, [string]$fallbackIp = '') {
    $prevEap = $ErrorActionPreference
    $status = ''
    $statusRc = 1
    try {
        $ErrorActionPreference = 'Continue'
        $status = (& $tsExe status 2>&1 | Out-String)
        $statusRc = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $prevEap }

    if ($statusRc -ne 0 -or $status -match 'Logged out|NeedsLogin|Tailscale is stopped') {
        return [pscustomobject]@{
            Ok       = $false
            Error    = 'Tailscale にログインしていないか止まっています。タスクバーの Tailscale から Log in / Connect してください。'
            Status   = $status
            Resolved = $null
            Ping     = $null
            RawLines = @()
        }
    }

    $res = Resolve-TailscaleTarget -tsExe $tsExe -target $target -fallbackIp $fallbackIp
    if (-not $res.Ok) {
        return [pscustomobject]@{
            Ok       = $false
            Error    = $res.Note
            Status   = $status
            Resolved = $res
            Ping     = $null
            RawLines = @()
        }
    }

    $rawLines = @()
    try {
        $ErrorActionPreference = 'Continue'
        $rawLines = @(& $tsExe ping --until-direct=false -c $count $res.PingArg 2>&1 | ForEach-Object { [string]$_ })
    }
    finally { $ErrorActionPreference = $prevEap }

    $ping = Parse-TailscalePingLines $rawLines
    return [pscustomobject]@{
        Ok       = $ping.Reachable
        Error    = if ($ping.Reachable) { $null } else { "$target（$($res.Ip)）から tailscale ping の返事がありませんでした。$target の電源と Tailscale がオンか確認してください。" }
        Status   = $status
        Resolved = $res
        Ping     = $ping
        RawLines = $rawLines
    }
}

function Get-AdvertisedRoutes([string]$tsExe) {
    # 失敗したら例外を投げる（「空とみなして上書き」はしない）
    $prevEap = $ErrorActionPreference
    $raw = ''
    $rc = 1
    try {
        $ErrorActionPreference = 'Continue'
        $raw = & $tsExe debug prefs 2>$null | Out-String
        $rc = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $prevEap }
    if ($rc -ne 0 -or -not $raw.Trim()) { throw 'tailscale debug prefs が失敗しました' }
    $prefs = $raw | ConvertFrom-Json
    return @($prefs.AdvertiseRoutes | Where-Object { $_ -and $_ -ne '0.0.0.0/0' -and $_ -ne '::/0' })
}

function Set-ForwardingChecked([int]$idx, [string]$value) {
    # 変更して、本当にその値になったかを確かめる。成功なら $true
    try {
        Set-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -Forwarding $value -PolicyStore ActiveStore -ErrorAction Stop
        $now = [string](Get-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -PolicyStore ActiveStore -ErrorAction Stop).Forwarding
        return ($now -eq $value)
    }
    catch { return $false }
}

function Restore-Bridge($s) {
    # 記録 $s をもとに元に戻す。全部戻せたら $true。
    # NAT は記録のフラグに関係なく、名前で探して必ず消す（途中で止まった場合の取り残し対策）。
    $ok = $true

    $nat = Get-NetNat -Name $script:NatName -ErrorAction SilentlyContinue
    if ($nat) {
        try { Remove-NetNat -Name $script:NatName -Confirm:$false -ErrorAction Stop } catch { }
        if (Get-NetNat -Name $script:NatName -ErrorAction SilentlyContinue) { $ok = $false; Write-Host "  NAT「$($script:NatName)」を消せませんでした" -ForegroundColor Red }
        else { Write-Host "  NAT「$($script:NatName)」を消しました" }
    }
    else { Write-Host "  NAT「$($script:NatName)」はありません（消すものなし）" }

    # IP 転送：Quest の側
    if ($null -ne $s.SideIfIndex) {
        $prev = [string]$s.SideForwardingPrev; if (-not $prev) { $prev = 'Disabled' }
        $idx = [int]$s.SideIfIndex
        if (Get-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -PolicyStore ActiveStore -ErrorAction SilentlyContinue) {
            if (Set-ForwardingChecked $idx $prev) { Write-Host "  Quest の側（番号 $idx）の IP 転送を $prev に戻しました" }
            else { $ok = $false; Write-Host "  Quest の側（番号 $idx）の IP 転送を $prev に戻せませんでした" -ForegroundColor Red }
        }
        else {
            Write-Host "  Quest の側（番号 $idx）はもうありません（USB を抜いた・ホットスポットを止めた）。"
            Write-Host '    転送の設定は「いまだけ」（ActiveStore）にしか書いていないので、つなぎ直すと元の状態に戻ります。'
        }
    }

    # IP 転送：Tailscale の側（番号が変わっていたら名前で探し直す）
    if ($null -ne $s.TsIfIndex) {
        $prev = [string]$s.TsForwardingPrev; if (-not $prev) { $prev = 'Disabled' }
        $idx = [int]$s.TsIfIndex
        if (-not (Get-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -PolicyStore ActiveStore -ErrorAction SilentlyContinue)) {
            $ta = Find-TailscaleAdapter
            if ($ta) { Write-Host "  Tailscale の番号が $idx から $($ta.ifIndex) に変わっていました"; $idx = $ta.ifIndex } else { $idx = $null }
        }
        if ($null -ne $idx) {
            if (Set-ForwardingChecked $idx $prev) { Write-Host "  Tailscale の側（番号 $idx）の IP 転送を $prev に戻しました" }
            else { $ok = $false; Write-Host "  Tailscale の側（番号 $idx）の IP 転送を $prev に戻せませんでした" -ForegroundColor Red }
        }
        else { Write-Host '  Tailscale のネットワークが見つかりません（止まっている）。転送の設定は「いまだけ」なので再起動で消えます。' -ForegroundColor Yellow }
    }

    # Tailscale のルート広告（Route のときだけ）
    if ($s.RoutesChanged) {
        $ts = Find-TailscaleExe
        $prevRoutes = @($s.PrevRoutes | Where-Object { $_ }) -join ','
        if ($ts) {
            $prevEap = $ErrorActionPreference
            $rc = 1
            try {
                $ErrorActionPreference = 'Continue'
                & $ts set ("--advertise-routes=" + $prevRoutes)
                $rc = $LASTEXITCODE
            }
            catch {
                $rc = 1
                Write-Host "  tailscale set の実行中にエラーが出ました：$($_.Exception.Message)" -ForegroundColor Red
            }
            finally { $ErrorActionPreference = $prevEap }
            if ($rc -eq 0) { Write-Host "  Tailscale のルート広告を前の状態（$(if ($prevRoutes) { $prevRoutes } else { 'なし' })）に戻しました" }
            else { $ok = $false; Write-Host '  tailscale set が失敗し、ルート広告を戻せませんでした' -ForegroundColor Red }
        }
        else { $ok = $false; Write-Host '  tailscale.exe が見つからず、ルート広告を戻せませんでした' -ForegroundColor Red }
        Write-Host '    Tailscale の管理画面（Machines → このパソコン → Edit route settings）で承認したルートも、いらなければ外してください。'
    }
    return $ok
}
