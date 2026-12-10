<#
.SYNOPSIS
  事前チェック（借り手のパソコンで実行。管理者でなくてよい）。
  Tailscale で lg（100.107.188.126）と「直接」つながるか、往復の遅れ、lg からの速さの目安を表示する。

.DESCRIPTION
  1. tailscale status（自分がログインしているか、自分の 100.x アドレスと lg が見えるか）
  2. tailscale netcheck（この回線で直接つながりやすいか）
  3. tailscale ping を 10 回（direct＝直接 か DERP＝中継 か、遅れ）
  4. ふつうの ping を 20 回（平均・最大・失敗の数）
  5. 速さ：lg で speed-server.ps1 を動かしているときだけ、lg → このパソコン の速さを 10 秒測る
     （VD の映像は lg の「上り」で送られるので、これが目安になる）
  何も変更しない。

.EXAMPLE
  .\precheck.ps1
  .\precheck.ps1 -Target lg
  .\precheck.ps1 -Target 100.107.188.126
#>
param(
    [string]$Target = 'lg',
    [int]$SpeedPort = 38899
)

. (Join-Path $PSScriptRoot 'bridge-common.ps1')
function Write-Step($text) { Write-Host "`n== $text ==" -ForegroundColor Cyan }

$tsExe = Find-TailscaleExe
if (-not $tsExe) { Write-Host 'tailscale.exe が見つかりません。Tailscale を入れてください。' -ForegroundColor Red; exit 1 }

$fallbackIp = if ($Target -eq $script:DefaultTarget) { $script:DefaultTargetIp } else { '' }
$summary = [ordered]@{}

$selfIp = Get-TailscaleSelfIp
if ($selfIp) { $summary['このパソコンの Tailscale'] = $selfIp }

Write-Step '1. tailscale status'
$status = & $tsExe status 2>&1 | Out-String
Write-Host $status
if ($LASTEXITCODE -ne 0 -or $status -match 'Logged out|NeedsLogin|Tailscale is stopped') { Write-Host 'Tailscale にログインしていないか止まっています。タスクバーの Tailscale から Log in / Connect してください。' -ForegroundColor Red; exit 1 }

$resolved = Resolve-TailscaleTarget -tsExe $tsExe -target $Target -fallbackIp $fallbackIp
if (-not $resolved.Ok) { Write-Host $resolved.Note -ForegroundColor Red; exit 1 }
if ($resolved.Note) { Write-Host "  注：$($resolved.Note)" -ForegroundColor Yellow }
$targetIp = $resolved.Ip
Write-Host "→ $Target のアドレス：$targetIp"
$summary["相手（$Target）のアドレス"] = $targetIp

Write-Step '2. tailscale netcheck（この回線の性質）'
$nc = & $tsExe netcheck 2>&1 | Out-String
Write-Host $nc
if ($nc -match 'MappingVariesByDestIP:\s*true') { Write-Host '  注意：MappingVariesByDestIP が true です。この回線は「直接」になりにくい種類の NAT です（中継 DERP になりやすい）。' -ForegroundColor Yellow }
if ($nc -match '\* UDP:\s*false') { Write-Host '  注意：UDP が通っていません。ほぼ確実に中継 DERP になります。' -ForegroundColor Yellow }

Write-Step "3. tailscale ping $($resolved.PingArg)（10 回）"
$tp = @(& $tsExe ping --until-direct=false -c 10 $resolved.PingArg 2>&1 | ForEach-Object { [string]$_ })
$tp | ForEach-Object { Write-Host "  $_" }
$parsed = Parse-TailscalePingLines $tp
$path = $parsed.Path
$summary['Tailscale の経路'] = $path
if ($parsed.Samples -gt 0) { $summary['tailscale ping 平均/最大'] = '{0:N0} ms / {1:N0} ms' -f $parsed.AvgMs, $parsed.MaxMs }

Write-Step "4. ping $targetIp（20 回）"
$pinger = New-Object System.Net.NetworkInformation.Ping
$rtts = @(); $lost = 0
for ($i = 0; $i -lt 20; $i++) {
    try { $r = $pinger.Send($targetIp, 1000) } catch { $r = $null }
    if ($r -and $r.Status -eq 'Success') { $rtts += $r.RoundtripTime; Write-Host -NoNewline ("{0} " -f $r.RoundtripTime) }
    else { $lost++; Write-Host -NoNewline 'x ' }
    Start-Sleep -Milliseconds 200
}
Write-Host ''
if ($rtts.Count -gt 0) {
    $avg = ($rtts | Measure-Object -Average).Average; $max = ($rtts | Measure-Object -Maximum).Maximum
    $summary['ping 平均/最大/失敗'] = '{0:N0} ms / {1} ms / {2} 回' -f $avg, $max, $lost
}
else {
    $summary['ping 平均/最大/失敗'] = "全部失敗（$Target のファイアウォールが ping を止めているかも。tailscale ping の値を使う）"
}

Write-Step "5. $Target からの速さ（ポート $SpeedPort）"
$mbps = $null
$client = New-Object System.Net.Sockets.TcpClient
try {
    $iar = $client.BeginConnect($targetIp, $SpeedPort, $null, $null)
    if (-not $iar.AsyncWaitHandle.WaitOne(3000)) { throw 'timeout' }
    $client.EndConnect($iar)
    $client.ReceiveTimeout = 15000
    $stream = $client.GetStream()
    $buf = New-Object byte[] 65536
    $total = 0L
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while (($n = $stream.Read($buf, 0, $buf.Length)) -gt 0) {
        $total += $n
        if ($sw.ElapsedMilliseconds % 1000 -lt 5) { Write-Host -NoNewline '.' }
    }
    $sw.Stop()
    $mbps = ($total * 8 / 1e6) / [Math]::Max($sw.Elapsed.TotalSeconds, 0.001)
    Write-Host ''
    Write-Host ('  {0:N1} MB を {1:N1} 秒で受け取りました → {2:N0} Mbps' -f ($total / 1e6), $sw.Elapsed.TotalSeconds, $mbps)
    $summary["$Target → この PC の速さ"] = '{0:N0} Mbps' -f $mbps
}
catch {
    Write-Host "  測れませんでした。$Target で speed-server.ps1 を動かしてから、もう一度実行すると測れます（速さを測らないならこのままで OK）。" -ForegroundColor Yellow
    $summary["$Target → この PC の速さ"] = '未測定'
}
finally { $client.Close() }

Write-Step 'まとめ（記録表に書き写してください）'
$summary.GetEnumerator() | ForEach-Object { Write-Host ('  {0,-28} {1}' -f $_.Key, $_.Value) }

Write-Host "`n見方の目安："
Write-Host '  ◎ direct で平均 20 ms 未満、速さ 80 Mbps 以上 … 実験に向いています'
Write-Host '  ○ direct で平均 40 ms 未満、速さ 40 Mbps 以上 … VD のビットレートを下げれば試せます'
Write-Host '  × DERP（中継）、平均 60 ms 以上、速さ 30 Mbps 未満 … つながってもカクつきます。回線を変えるのがおすすめ'
if ($path -like 'DERP*') { Write-Host "`n  いまは DERP（中継）です。杉井さんに伝えてください（回線を変えると direct になることがあります）。" -ForegroundColor Yellow }
elseif ($path -eq '応答なし') { Write-Host "`n  $Target（$targetIp）から返事がありません。$Target の電源と Tailscale を確認してください。" -ForegroundColor Red }
