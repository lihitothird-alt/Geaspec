<#
.SYNOPSIS
  USB でつないだときに Windows に「新しく出た（またはつながった）ネットワーク」を見つける（何も変更しない）。

.EXAMPLE
  .\adapters.ps1 -Before   # Quest を USB でつなぐ「前」に 1 回
  .\adapters.ps1           # つないだ「後」に 1 回 → 新しく出たもの・つながったものを表示
#>
param([switch]$Before)

$snap = Join-Path $PSScriptRoot 'adapters-before.json'
function Get-Now {
    Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | ForEach-Object {
        $addrs = @(Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue)
        $ip = $addrs | Where-Object { $_.IPAddress -notlike '169.254.*' } | Select-Object -First 1
        if (-not $ip) { $ip = $addrs | Select-Object -First 1 }
        [pscustomobject]@{
            Index = $_.ifIndex; Name = $_.Name; Description = $_.InterfaceDescription; Status = [string]$_.Status
            IPv4 = if ($ip) { '{0}/{1}' -f $ip.IPAddress, $ip.PrefixLength } else { '' }
        }
    }
}

$now = @(Get-Now)
if ($Before) {
    $now | ConvertTo-Json | Set-Content $snap -Encoding UTF8
    Write-Host "いまのネットワーク $($now.Count) 個を覚えました。Quest を USB でつないでから、.\adapters.ps1 をもう一度実行してください。"
    exit 0
}

Write-Host '== いまつながっているネットワーク ==' -ForegroundColor Cyan
$now | Where-Object Status -eq 'Up' | Format-Table Index, Name, Description, IPv4 -AutoSize | Out-String | Write-Host

if (Test-Path $snap) {
    $old = @(Get-Content $snap -Raw -Encoding UTF8 | ConvertFrom-Json)
    # 1) 前は存在しなかったアダプター、または 2) 前は Up でなかったのに今回 Up になったアダプター
    $changed = @($now | Where-Object {
        $cur = $_
        $prev = $old | Where-Object { $_.Index -eq $cur.Index -and $_.Description -eq $cur.Description } | Select-Object -First 1
        if (-not $prev) { return $true }
        return ($prev.Status -ne 'Up' -and $cur.Status -eq 'Up')
    })
    Write-Host '== USB をつないだあとに新しく出た・つながったもの ==' -ForegroundColor Cyan
    if ($changed.Count -eq 0) { Write-Host '  ありません。' -ForegroundColor Yellow }
    else { $changed | Format-Table Index, Name, Description, Status, IPv4 -AutoSize | Out-String | Write-Host }
    Write-Host '見方：'
    Write-Host '  - 出たものの Index（番号）を杉井さんに伝えてください。次で使います：.\bridge-on.ps1 -Side Usb -InterfaceIndex <番号>'
    Write-Host '  - IPv4 が 169.254.x.x や空 → まだアドレスがない状態（杉井さんと相談して次の手順へ）'
    Write-Host '  - 何も出ない → USB の線が充電専用、Quest 側で許可していない、VD が USB を使っていない、のどれか'
}
else { Write-Host '（比べる記録がありません。つなぐ前に .\adapters.ps1 -Before を実行すると、新しく出たものだけ表示できます）' }
