# start-weixin-patched.ps1 — 带版本伪装的微信启动器（2026-12-15）
#
# 背景：微信 4.1.10.27 登录时被服务端强制要求升级（"当前微信版本过低，请升级至最新版本"）。
# 直接拉起 Weixin.exe 会卡在版本过低提示上。本脚本调用 weixin_launcher_bot.py：
#   拉起 Weixin.exe（带 hook 参数）→ 等 Weixin.dll 加载 → 立刻改写内存里 8 处
#   版本号立即数（4.1.10.27 → 4.2.1.53）→ 退出（补丁常驻在微信进程里，不占常驻内存）。
# 所有"自动重启微信"的路径（deploy-hook / watchdog / wechat-power / safe-restart / start-bot）
# 都统一改走这里。
param(
  [string]$Exe = 'D:\wxhook\wx4110\Weixin.exe',
  [string]$Python = 'D:\Python311\python.exe',
  [string]$Source = '0xF2541A1B',
  [string]$Target = '0xF2542135',
  [int]$TimeoutSec = 20
)
$launcher = Join-Path $PSScriptRoot 'weixin_launcher_bot.py'
if (-not (Test-Path $launcher)) { Write-Output ('错误：缺少启动器 ' + $launcher); exit 2 }
if (-not (Test-Path $Python)) { Write-Output ('错误：缺少 python ' + $Python); exit 2 }
& $Python $launcher --exe $Exe --source $Source --target $Target --timeout $TimeoutSec 2>&1 |
  ForEach-Object { Write-Output $_ }
exit $LASTEXITCODE