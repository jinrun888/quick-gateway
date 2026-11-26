# start_gateway.ps1 —— 统一启动网关（单实例 + 自动刷新 + 兜底上游）
#
# 用法:
#   .\start_gateway.ps1                  # 自己号池优先，不可用时切 sskiro
#   .\start_gateway.ps1 -ForceFallback   # 强制只走 sskiro
#   .\start_gateway.ps1 -NoFallback      # 只用自己号池
#   .\start_gateway.ps1 -NoRefresh       # 关闭凭据自动刷新

param(
    [switch]$ForceFallback,
    [switch]$NoFallback,
    [switch]$NoRefresh,
    [int]$Conns = 2,
    [int]$Port = 8820,
    [int]$RefreshMin = 8
)

$ErrorActionPreference = 'Continue'
Set-Location 'D:\kiro-shiyong\kiro_stu'

# ---- 自动挑一个装了 cbor2 的解释器（不同 python 环境差别很大）----
$cands = @(
    'python',
    'python',
    'python'
)
$PY = $null
foreach ($c in $cands) {
    if ($c -ne 'python' -and -not (Test-Path $c)) { continue }
    $t = & $c -c "import cbor2, requests" 2>&1
    if ($LASTEXITCODE -eq 0) { $PY = $c; break }
}
if (-not $PY) {
    Write-Host '找不到装了 cbor2 的 python，先执行: pip install cbor2 requests'
    exit 1
}
Write-Host "解释器: $PY"

# 停掉所有旧网关并清锁
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*proto_gateway*' } |
    ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {} }
Start-Sleep -Seconds 2
Remove-Item 'gateway.lock' -Force -ErrorAction SilentlyContinue

$env:PYTHONWARNINGS = 'ignore'
$env:TOOL_SPEC_ONCE = '0'
# 备用上游：不填就不启用（密钥请用环境变量，别写进仓库）
$env:FALLBACK_BASE = if ($env:FALLBACK_BASE) { $env:FALLBACK_BASE } else { '' }
# $env:FALLBACK_KEY 由外部环境提供，脚本不设置

if ($NoFallback) {
    $env:FALLBACK_BASE = ''
    $env:FALLBACK_KEY = ''
    $env:FALLBACK_FORCE = '0'
    Write-Host '模式: 仅自己号池'
} elseif ($ForceFallback) {
    $env:FALLBACK_FORCE = '1'
    Write-Host '模式: 强制走 sskiro'
} else {
    $env:FALLBACK_FORCE = '0'
    Write-Host '模式: 自己号池优先，不可用时切 sskiro'
}

if ($NoRefresh) {
    $env:AUTO_REFRESH = '0'
    Write-Host '自动刷新: 关闭'
} else {
    $env:AUTO_REFRESH = '1'
    $env:REFRESH_MIN = "$RefreshMin"
    $env:REFRESH_STALE_H = '0'
    Write-Host "自动刷新: 每 $RefreshMin 分钟扫一次（只刷鉴权失败的号）"
}

$cmdArgs = "proto_gateway2.py $Port --conns $Conns"
Start-Process -FilePath $PY -ArgumentList $cmdArgs `
    -RedirectStandardOutput '_pgw2.log' -RedirectStandardError '_pgw2.err' -WindowStyle Hidden

Start-Sleep -Seconds 12
$h = curl.exe -s --max-time 8 "http://127.0.0.1:$Port/health"
Write-Host "健康: $h"

try {
    $j = $h | ConvertFrom-Json
    $runs = 0
    if ($j.refresh) { $runs = $j.refresh.runs }
    Write-Host ("槽 {0} | 账号 {1} | 有额度 {2} 个 | 限流 {3} | 刷新轮次 {4}" -f `
        $j.slots, $j.accounts, $j.usable, $j.throttled, $runs)
} catch {
    Write-Host '健康信息解析失败，看 _pgw2.err'
}

$n = 0
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*proto_gateway*' } |
    ForEach-Object { $n++ }
Write-Host "网关实例数: $n (必须是 1)"