<#
.SYNOPSIS
  bridge-on.ps1 でした変更（lg へのブリッジ設定）を元に戻す。管理者の PowerShell で実行する。

.DESCRIPTION
  bridge-state.json（bridge-on.ps1 が書いた記録）を読んで、
  NAT の削除・IP 転送を前の状態に・Tailscale のルートを前の状態に、を行う。
  ひとつずつ「本当に戻ったか」を確かめ、全部戻せたときだけ記録を消す。
  記録がない（または壊れている）ときも、名前 GeaspecVdBridge の NAT を探して消し、
  残りの確認方法を表示する。
  「インターネット接続の共有」と「モバイル ホットスポット」は手で戻す（friend-guide.md / README.md 参照）。
#>
#Requires -RunAsAdministrator
param([switch]$Yes)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'bridge-common.ps1')
$StateFile = Join-Path $PSScriptRoot 'bridge-state.json'
$NatName = $script:NatName

function Invoke-FallbackCleanup {
    $nat = Get-NetNat -Name $NatName -ErrorAction SilentlyContinue
    if ($nat) {
        Write-Host "名前 $NatName の NAT が残っています。消します。"
        if (-not $Yes) { if ((Read-Host '続けますか？ (y/N)').Trim() -ne 'y') { exit 1 } }
        try { Remove-NetNat -Name $NatName -Confirm:$false -ErrorAction Stop } catch { }
        if (Get-NetNat -Name $NatName -ErrorAction SilentlyContinue) { Write-Host '消せませんでした。' -ForegroundColor Red; exit 1 }
        Write-Host '消しました。'
    }
    else { Write-Host "名前 $NatName の NAT はありません。" }

    Write-Host "`nIP 転送：bridge-on.ps1 は「いまだけ」（ActiveStore）に書くので、再起動すると必ず元に戻ります。"
    Write-Host 'いま Forwarding が Enabled のもの：'
    Get-NetIPInterface -AddressFamily IPv4 -PolicyStore ActiveStore | Where-Object { $_.Forwarding -eq 'Enabled' } | Format-Table ifIndex, InterfaceAlias, Forwarding -AutoSize | Out-String | Write-Host
    Write-Host '  すぐ戻したいときは：Set-NetIPInterface -InterfaceIndex <番号> -AddressFamily IPv4 -Forwarding Disabled -PolicyStore ActiveStore'

    $ts = Find-TailscaleExe
    if ($ts) {
        try {
            $r = Get-AdvertisedRoutes $ts
            Write-Host ("`nTailscale のルート広告（-Mode Route を使ったときに関係）：{0}" -f $(if ($r.Count) { $r -join ',' } else { 'なし' }))
            if ($r.Count) { Write-Host '  実験で足したもの（192.168.137.0/24 など）があれば：tailscale set --advertise-routes=<残したいものだけ、なければ空>' }
        } catch { Write-Host "`nTailscale のルート広告を読めませんでした。-Mode Route を使った場合は tailscale set --advertise-routes= で確認してください。" }
    }
}

$s = $null
if (-not (Test-Path $StateFile)) {
    Write-Host '記録ファイル（bridge-state.json）がありません。分かる範囲で安全に片づけます。' -ForegroundColor Yellow
    Invoke-FallbackCleanup
    exit 0
}

try {
    $s = Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $s) { throw '空のファイルです' }
}
catch {
    Write-Host "記録ファイル（bridge-state.json）を読めませんでした（$($_.Exception.Message)）。分かる範囲で安全に片づけます。" -ForegroundColor Yellow
    Invoke-FallbackCleanup
    exit 0
}

$targetLabel = if ($s.Target) {
    if ($s.TargetIp -and $s.TargetIp -ne $s.Target) { "$($s.Target)（$($s.TargetIp)）" } else { "$($s.Target)" }
} else { "$($script:DefaultTarget)（$($script:DefaultTargetIp)）" }
$sideLabel = if ($s.SideName) { "$($s.SideName)（番号 $($s.SideIfIndex)）" } else { "番号 $($s.SideIfIndex)" }

Write-Host "`n== これから次のことをします ==" -ForegroundColor Cyan
Write-Host "  対象：$targetLabel とのブリッジ設定を元に戻します"
Write-Host "  NAT「$NatName」があれば消す"
Write-Host ("  IP 転送を前の状態に戻す：{0} → {1}、Tailscale（番号 {2}）→ {3}" -f $sideLabel, $s.SideForwardingPrev, $s.TsIfIndex, $s.TsForwardingPrev)
if ($s.RoutesChanged) {
    $prev = @($s.PrevRoutes | Where-Object { $_ }) -join ','
    Write-Host ("  Tailscale のルート広告を前の状態に戻す：tailscale set --advertise-routes={0}" -f $prev)
}
if (-not $Yes) { if ((Read-Host "`n続けますか？ (y/N)").Trim() -ne 'y') { Write-Host 'やめました。'; exit 1 } }

if (Restore-Bridge $s) {
    Remove-Item $StateFile
    Write-Host "`n元に戻しました。インターネット接続の共有やホットスポットを使った場合は、手順書の「元に戻す」も行ってください。" -ForegroundColor Green
}
else {
    Write-Host "`n一部戻せませんでした。記録ファイルは残しています。もう一度実行してください（IP 転送は再起動でも元に戻ります）。" -ForegroundColor Yellow
    exit 1
}
