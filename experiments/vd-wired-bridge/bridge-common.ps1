<#
  bridge-on.ps1 と bridge-off.ps1 が共通で使う関数（直接は実行しない）。
#>

$script:NatName = 'GeaspecVdBridge'
$script:TailscaleIpPattern = '^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.'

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

function Get-AdvertisedRoutes([string]$tsExe) {
    # 失敗したら例外を投げる（「空とみなして上書き」はしない）
    $raw = & $tsExe debug prefs 2>$null | Out-String
    if ($LASTEXITCODE -ne 0 -or -not $raw.Trim()) { throw 'tailscale debug prefs が失敗しました' }
    $prefs = $raw | ConvertFrom-Json
    return @($prefs.AdvertiseRoutes | Where-Object { $_ -and $_ -ne '0.0.0.0/0' -and $_ -ne '::/0' })
}

function Set-ForwardingChecked([int]$idx, [string]$value) {
    # 変更して、本当にその値になったかを確かめる。成功なら $true
    try {
        Set-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -Forwarding $value -PolicyStore ActiveStore -ErrorAction Stop
        $now = [string](Get-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -ErrorAction Stop).Forwarding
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
        if (Get-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -ErrorAction SilentlyContinue) {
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
        if (-not (Get-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -ErrorAction SilentlyContinue)) {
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
            & $ts set ("--advertise-routes=" + $prevRoutes)
            if ($LASTEXITCODE -eq 0) { Write-Host "  Tailscale のルート広告を前の状態（$(if ($prevRoutes) { $prevRoutes } else { 'なし' })）に戻しました" }
            else { $ok = $false; Write-Host '  tailscale set が失敗し、ルート広告を戻せませんでした' -ForegroundColor Red }
        }
        else { $ok = $false; Write-Host '  tailscale.exe が見つからず、ルート広告を戻せませんでした' -ForegroundColor Red }
        Write-Host '    Tailscale の管理画面（Machines → このノート PC → Edit route settings）で承認したルートも、いらなければ外してください。'
    }
    return $ok
}
