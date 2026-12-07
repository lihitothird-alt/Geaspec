<#
.SYNOPSIS
  事前チェック（借り手のノート PC で実行。管理者でなくてよい）。
  Tailscale で lender-pc と「直接」つながるか、往復の遅れ、lender-pc からの速さの目安を表示する。

.DESCRIPTION
  1. tailscale status（自分がログインしているか、lender-pc が見えるか）
  2. tailscale netcheck（この回線で直接つながりやすいか）
  3. tailscale ping を 10 回（direct＝直接 か DERP＝中継 か、遅れ）
  4. ふつうの ping を 20 回（平均・最大・失敗の数）
  5. 速さ：lender-pc で speed-server.ps1 を動かしているときだけ、lender-pc → ノート PC の速さを 10 秒測る
     （VD の映像は lender-pc の「上り」で送られるので、これが目安になる）
  何も変更しない。

.EXAMPLE
  .\precheck.ps1
  .\precheck.ps1 -Target lender-pc
#>
param(
    [string]$Target = 'lender-pc',
    [int]$SpeedPort = 38899
)

function Write-Step($text) { Write-Host "`n== $text ==" -ForegroundColor Cyan }

$tsExe = (Get-Command tailscale.exe -ErrorAction SilentlyContinue).Source
if (-not $tsExe) { $p = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'; if (Test-Path $p) { $tsExe = $p } }
if (-not $tsExe) { Write-Host 'tailscale.exe が見つかりません。Tailscale を入れてください。' -ForegroundColor Red; exit 1 }

$summary = [ordered]@{}

Write-Step '1. tailscale status'
$status = & $tsExe status 2>&1 | Out-String
Write-Host $status
if ($status -match 'Logged out|NeedsLogin|stopped') { Write-Host 'Tailscale にログインしていないか止まっています。タスクバーの Tailscale から Log in / Connect してください。' -ForegroundColor Red; exit 1 }

$targetIp = (& $tsExe ip -4 $Target 2>$null | Select-Object -First 1)
if (-not $targetIp) { Write-Host "「$Target」が tailnet に見つかりません。名前を確かめて -Target で指定してください（上の一覧の 2 列目が名前）。" -ForegroundColor Red; exit 1 }
$targetIp = $targetIp.Trim()
Write-Host "→ $Target のアドレス：$targetIp"

Write-Step '2. tailscale netcheck（この回線の性質）'
$nc = & $tsExe netcheck 2>&1 | Out-String
Write-Host $nc
if ($nc -match 'MappingVariesByDestIP:\s*true') { Write-Host '  注意：MappingVariesByDestIP が true です。この回線は「直接」になりにくい種類の NAT です（中継 DERP になりやすい）。' -ForegroundColor Yellow }
if ($nc -match '\* UDP:\s*false') { Write-Host '  注意：UDP が通っていません。ほぼ確実に中継 DERP になります。' -ForegroundColor Yellow }

Write-Step "3. tailscale ping $Target（10 回）"
$tp = & $tsExe ping --until-direct=false -c 10 $Target 2>&1
$tp | ForEach-Object { Write-Host "  $_" }
$direct = @($tp | Where-Object { $_ -match 'pong' -and $_ -notmatch 'DERP' }).Count
$derp = @($tp | Where-Object { $_ -match 'via DERP' }).Count
$tms = @($tp | ForEach-Object { if ($_ -match 'in ([\d\.]+)\s*ms') { [double]$Matches[1] } })
$path = if ($direct -gt 0 -and $derp -eq 0) { 'direct（直接）' } elseif ($direct -gt 0) { '最初は DERP、のちに direct' } elseif ($derp -gt 0) { 'DERP（中継）' } else { '応答なし' }
$summary['Tailscale の経路'] = $path
if ($tms.Count -gt 0) { $summary['tailscale ping 平均/最大'] = '{0:N0} ms / {1:N0} ms' -f ($tms | Measure-Object -Average).Average, ($tms | Measure-Object -Maximum).Maximum }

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
    $summary['ping 平均/最大/失敗'] = '全部失敗（lender-pc のファイアウォールが ping を止めているかも。tailscale ping の値を使う）'
}

Write-Step "5. lender-pc からの速さ（ポート $SpeedPort）"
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
    $summary['lender-pc → ノート PC の速さ'] = '{0:N0} Mbps' -f $mbps
}
catch {
    Write-Host "  測れませんでした。lender-pc で speed-server.ps1 を動かしてから、もう一度実行すると測れます。" -ForegroundColor Yellow
    $summary['lender-pc → ノート PC の速さ'] = '未測定'
}
finally { $client.Close() }

Write-Step 'まとめ（記録表に書き写してください）'
$summary.GetEnumerator() | ForEach-Object { Write-Host ('  {0,-28} {1}' -f $_.Key, $_.Value) }

Write-Host "`n見方の目安："
Write-Host '  ◎ direct で平均 20 ms 未満、速さ 80 Mbps 以上 … 実験に向いています'
Write-Host '  ○ direct で平均 40 ms 未満、速さ 40 Mbps 以上 … VD のビットレートを下げれば試せます'
Write-Host '  × DERP（中継）、平均 60 ms 以上、速さ 30 Mbps 未満 … つながってもカクつきます。回線を変えるのがおすすめ'
if ($path -like 'DERP*') { Write-Host "`n  いまは DERP（中継）です。README の「direct にならないとき」を見てください。" -ForegroundColor Yellow }
