<#
.SYNOPSIS
  速さを測るための「送り手」（home-pc で、管理者の PowerShell で実行）。
  precheck.ps1 がつなぎに来たら、10 秒間データを送り続ける。

.DESCRIPTION
  - Tailscale のアドレス（100.x.x.x）でだけ待ち受ける。
  - Windows ファイアウォールに一時的な許可ルール「Geaspec speed test (temp)」を作る
    （ポート 38899、相手が Tailscale の範囲 100.64.0.0/10 のときだけ）。
  - 終わるとき（-MaxClients 回送ったあと、または Ctrl+C）にそのルールを消す。
  送るのは意味のないデータ（0 の並び）だけ。何も受け取らない。
#>
#Requires -RunAsAdministrator
param(
    [int]$Port = 38899,
    [int]$Seconds = 10,
    [int]$MaxClients = 5,
    [switch]$Yes
)

$ErrorActionPreference = 'Stop'
$RuleName = 'Geaspec speed test (temp)'

$ts = Get-NetAdapter | Where-Object { $_.InterfaceDescription -like 'Tailscale*' -or $_.Name -like 'Tailscale*' } | Select-Object -First 1
if (-not $ts) { Write-Host 'Tailscale のネットワークが見つかりません。' -ForegroundColor Red; exit 1 }
$ip = (Get-NetIPAddress -InterfaceIndex $ts.ifIndex -AddressFamily IPv4 | Where-Object { $_.IPAddress -like '100.*' } | Select-Object -First 1).IPAddress
if (-not $ip) { Write-Host 'Tailscale のアドレスがありません。Connect してください。' -ForegroundColor Red; exit 1 }

Write-Host "`n== これから次のことをします ==" -ForegroundColor Cyan
Write-Host "  (1) ファイアウォールに一時ルール「$RuleName」を作る（TCP $Port、相手 100.64.0.0/10 のみ）"
Write-Host "  (2) $ip`:$Port で待ち受け、つないできた相手に $Seconds 秒間データを送る（最大 $MaxClients 回）"
Write-Host "  (3) 終わったらルールを消す（Ctrl+C で途中でやめても消す）"
if (-not $Yes) { if ((Read-Host "`n続けますか？ (y/N)") -ne 'y') { Write-Host 'やめました。'; exit 1 } }

$listener = $null
try {
    if (-not (Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName $RuleName -Direction Inbound -Protocol TCP -LocalPort $Port -RemoteAddress '100.64.0.0/10' -Action Allow | Out-Null
    }
    $listener = New-Object System.Net.Sockets.TcpListener ([System.Net.IPAddress]::Parse($ip)), $Port
    $listener.Start()
    Write-Host "`n待っています… ノート PC で .\precheck.ps1 を実行してください（やめるときは Ctrl+C）"
    $buf = New-Object byte[] 65536
    $served = 0
    while ($served -lt $MaxClients) {
        if (-not $listener.Pending()) { Start-Sleep -Milliseconds 200; continue }
        $c = $listener.AcceptTcpClient()
        Write-Host ("  {0} からつながりました。{1} 秒送ります…" -f $c.Client.RemoteEndPoint, $Seconds)
        $s = $c.GetStream()
        $sw = [System.Diagnostics.Stopwatch]::StartNew(); $total = 0L
        try {
            while ($sw.Elapsed.TotalSeconds -lt $Seconds) { $s.Write($buf, 0, $buf.Length); $total += $buf.Length }
        } catch { Write-Host '  相手が途中で切りました' }
        $c.Close(); $served++
        Write-Host ('  送り終わり：{0:N1} MB（{1:N0} Mbps）' -f ($total / 1e6), (($total * 8 / 1e6) / $sw.Elapsed.TotalSeconds))
    }
}
finally {
    if ($listener) { $listener.Stop() }
    Remove-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
    Write-Host "一時ルールを消して終わりました。"
}
