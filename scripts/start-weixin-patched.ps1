# start-weixin-patched.ps1 — 带版本伪装的微信启动器（2026-12-15）
#
# 背景：微信 4.1.10.27 登录时被服务端强制要求升级（"当前微信版本过低，请升级至最新版本"）。
# 直接拉起 Weixin.exe 会卡在版本过低提示上。本脚本调用 weixin_launcher_bot.py：
#   拉起 Weixin.exe（带 hook 参数）→ 等 Weixin.dll 加载 → 立刻改写内存里 8 处
#   版本号立即数（如 4.1.10.27 → 4.2.1.53）→ 退出（补丁常驻在微信进程里，不占常驻内存）。
#
# 路径全部自动探测，无需写死本机路径：
#   微信客户端：-Exe → WECHAT_EXE → WECHAT_CLIENT_DIR → D:\wxhook\wx4110 → 常见位置扫描
#   Python    ：-Python → PYTHON_EXE → 常见位置 → PATH（要求 64 位 3.10+）
#   源版本号  ：-Source → 从客户端 Weixin.dll 的 FileVersion 自动推算
#   目标版本号：-Target → WECHAT_SPOOF_TARGET → 默认 4.2.1.53 (0xF2542135)
param(
  [string]$Exe = '',
  [string]$Python = '',
  [string]$Source = '',
  [string]$Target = '',
  [int]$TimeoutSec = 20,
  [switch]$DryRun
)
. (Join-Path $PSScriptRoot 'wechat-paths.ps1')

if (-not $Exe) { $Exe = Resolve-WechatExe '' }
if (-not $Exe -or -not (Test-Path $Exe)) {
  Write-Output '错误：找不到 Weixin.exe（用 -Exe 或环境变量 WECHAT_EXE / WECHAT_CLIENT_DIR 指定）'
  exit 2
}
if (-not $Python) { $Python = Resolve-PythonExe '' }
if (-not $Python) {
  Write-Output '错误：找不到 64 位 Python 3.10+（用 -Python 或环境变量 PYTHON_EXE 指定）'
  exit 2
}

$clientDir = Split-Path -Parent $Exe
if (-not $Source) { $Source = Get-WeixinVersionHex $clientDir }
if (-not $Source) { $Source = '0xF2541A1B' }
if (-not $Target) {
  if ($env:WECHAT_SPOOF_TARGET) { $Target = $env:WECHAT_SPOOF_TARGET } else { $Target = '0xF2542135' }
}

if ($DryRun) {
  Write-Output ('exe    = ' + $Exe)
  Write-Output ('python = ' + $Python)
  Write-Output ('source = ' + $Source)
  Write-Output ('target = ' + $Target)
  exit 0
}

$launcher = Join-Path $PSScriptRoot 'weixin_launcher_bot.py'
if (-not (Test-Path $launcher)) { Write-Output ('错误：缺少启动器 ' + $launcher); exit 2 }

& $Python $launcher --exe $Exe --source $Source --target $Target --timeout $TimeoutSec 2>&1 |
  ForEach-Object { Write-Output $_ }
exit $LASTEXITCODE