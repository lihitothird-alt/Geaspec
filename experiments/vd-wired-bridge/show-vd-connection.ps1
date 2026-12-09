<#
.SYNOPSIS
  lg（貸し手 PC / 100.107.188.126）で実行（管理者でなくてよい、何も変更しない）。
  Virtual Desktop Streamer に「どこから」つながっているかを表示する。
  つながった相手が 100.x.x.x なら Tailscale 経由、それ以外ならインターネット直や LAN 経由。
  -BorrowerPcIp / -QuestIp を渡すと「友だちの PC 経由」か「Quest 直接」かをはっきり表示できる。

.EXAMPLE
  .\show-vd-connection.ps1          # 1 回だけ表示
  .\show-vd-connection.ps1 -Watch   # 2 秒ごとに表示（Ctrl+C で止める）
  .\show-vd-connection.ps1 -Watch -BorrowerPcIp 100.x.x.x -QuestIp 100.y.y.y
#>
param(
    [switch]$Watch,
    [string]$BorrowerPcIp = '',
    [string]$QuestIp = ''
)

function Get-Kind([string]$addr) {
    if ($BorrowerPcIp -and $addr -eq $BorrowerPcIp) { return 'Tailscale 経由（友だちの PC ＝有線ブリッジ成功）' }
    if ($QuestIp -and $addr -eq $QuestIp) { return 'Tailscale 経由（友だちの Quest 直接）' }
    if ($addr -match '^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.') { return 'Tailscale 経由（100.x：PC か Quest か IP で確認）' }
    if ($addr -match '^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)') { return 'LAN か Tailscale のサブネット経由' }
    if ($addr -match '^(127\.|::1|0\.0\.0\.0|::$)') { return '自分自身' }
    return 'インターネット直（Tailscale ではない）'
}

function Show-Once {
    $procs = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -like 'VirtualDesktop*' })
    Write-Host ("{0}  [lg] VD のプロセス：{1}" -f (Get-Date -Format 'HH:mm:ss'), (($procs | ForEach-Object { $_.ProcessName }) -join ', ')) -ForegroundColor Cyan
    if ($procs.Count -eq 0) { Write-Host '  Virtual Desktop Streamer が動いていません。' -ForegroundColor Yellow; return }
    $ids = $procs.Id
    $conns = @(Get-NetTCPConnection -ErrorAction SilentlyContinue | Where-Object {
            ($ids -contains $_.OwningProcess) -or ($_.LocalPort -ge 38810 -and $_.LocalPort -le 38840)
        } | Where-Object { $_.State -eq 'Established' -and $_.RemoteAddress -notmatch '^(127\.|::1)' })
    if ($conns.Count -eq 0) {
        Write-Host '  いま VD につながっている相手はいません（待ち受け中）。'
    }
    foreach ($c in $conns) {
        Write-Host ('  相手 {0,-16} ポート {1,-6} ← こちら {2}:{3}   {4}' -f $c.RemoteAddress, $c.RemotePort, $c.LocalAddress, $c.LocalPort, (Get-Kind $c.RemoteAddress))
    }
    Write-Host '  （VD のクラウドとの通信も 1 本出ることがあります。Quest をつないだ瞬間に増える行を見てください）'
}

if ($Watch) { while ($true) { Clear-Host; Show-Once; Start-Sleep -Seconds 2 } } else { Show-Once }
