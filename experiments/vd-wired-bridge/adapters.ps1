<#
.SYNOPSIS
  USB でつないだときに Windows に「新しく出たネットワーク」を見つける（何も変更しない）。

.EXAMPLE
  .\adapters.ps1 -Before   # Quest を USB でつなぐ「前」に 1 回
  .\adapters.ps1           # つないだ「後」に 1 回 → 新しく出たものを表示
#>
param([switch]$Before)

$snap = Join-Path $PSScriptRoot 'adapters-before.json'
function Get-Now {
    Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | ForEach-Object {
        $ip = (Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1)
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
    $new = @($now | Where-Object { $d = $_.Description; -not ($old | Where-Object { $_.Description -eq $d }) })
    Write-Host '== USB をつないだあとに新しく出たもの ==' -ForegroundColor Cyan
    if ($new.Count -eq 0) { Write-Host '  ありません。' -ForegroundColor Yellow }
    else { $new | Format-Table Index, Name, Description, Status, IPv4 -AutoSize | Out-String | Write-Host }
    Write-Host '見方：'
    Write-Host '  - 新しく出たものの Index（番号）を記録表に書く。bridge-on.ps1 -InterfaceIndex <番号> で使える'
    Write-Host '  - IPv4 が 169.254.x.x や空 → まだアドレスがない。README の「インターネット接続の共有」へ'
    Write-Host '  - 何も出ない → USB の線がデータ用でない、Quest 側で許可していない、VD が USB を使っていない、のどれか'
}
else { Write-Host '（比べる記録がありません。つなぐ前に .\adapters.ps1 -Before を実行すると、新しく出たものだけ表示できます）' }
