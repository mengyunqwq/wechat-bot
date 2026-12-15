# wechat-paths.ps1 — 路径自动探测（2026-12-15）
# 被各脚本 dot-source：. (Join-Path $PSScriptRoot 'wechat-paths.ps1')
# 解析顺序：显式参数 → 环境变量 → 常见位置 → 脚本相对位置 → 兜底
# 环境变量：WECHAT_BOT_HOME / WECHAT_EXE / WECHAT_CLIENT_DIR / WECHAT_BOT_DATA /
#          WECHAT_BRIDGE_DIR / PYTHON_EXE

function Get-BotHome {
  if ($env:WECHAT_BOT_HOME -and (Test-Path $env:WECHAT_BOT_HOME)) { return (Resolve-Path $env:WECHAT_BOT_HOME).Path }
  $parent = Split-Path -Parent $PSScriptRoot
  if ($parent -and ((Test-Path (Join-Path $parent 'wx-bridge')) -or (Test-Path (Join-Path $parent 'data')))) { return $parent }
  return 'D:\微信deepseek'
}

function Resolve-WechatClientDir([string]$Current = '') {
  if ($Current -and (Test-Path (Join-Path $Current 'Weixin.exe'))) { return (Resolve-Path $Current).Path }
  if ($env:WECHAT_CLIENT_DIR -and (Test-Path (Join-Path $env:WECHAT_CLIENT_DIR 'Weixin.exe'))) { return (Resolve-Path $env:WECHAT_CLIENT_DIR).Path }
  if ($env:WECHAT_EXE -and (Test-Path $env:WECHAT_EXE)) { return (Split-Path -Parent $env:WECHAT_EXE) }
  $cands = @('D:\wxhook\wx4110', 'C:\wxhook\wx4110', (Join-Path $env:USERPROFILE 'wxhook\wx4110'))
  foreach ($c in $cands) { if ($c -and (Test-Path (Join-Path $c 'Weixin.exe'))) { return $c } }
  foreach ($root in @('D:\wxhook', 'C:\wxhook', (Join-Path $env:USERPROFILE 'wxhook'), (Join-Path (Split-Path -Parent $PSScriptRoot) 'wxhook'))) {
    if ($root -and (Test-Path $root)) {
      $hit = Get-ChildItem $root -Directory -ErrorAction SilentlyContinue | ForEach-Object { Join-Path $_.FullName 'Weixin.exe' } | Where-Object { Test-Path $_ } | Select-Object -First 1
      if ($hit) { return (Split-Path -Parent $hit) }
    }
  }
  return ''
}

function Resolve-WechatExe([string]$Current = '') {
  if ($Current -and (Test-Path $Current)) { return (Resolve-Path $Current).Path }
  if ($env:WECHAT_EXE -and (Test-Path $env:WECHAT_EXE)) { return (Resolve-Path $env:WECHAT_EXE).Path }
  $dir = Resolve-WechatClientDir ''
  if ($dir) { return (Join-Path $dir 'Weixin.exe') }
  return ''
}

function Resolve-BridgeDir([string]$Current = '') {
  if ($Current -and (Test-Path (Join-Path $Current 'server.mjs'))) { return (Resolve-Path $Current).Path }
  if ($env:WECHAT_BRIDGE_DIR -and (Test-Path (Join-Path $env:WECHAT_BRIDGE_DIR 'server.mjs'))) { return (Resolve-Path $env:WECHAT_BRIDGE_DIR).Path }
  $cand = Join-Path (Get-BotHome) 'wx-bridge'
  if (Test-Path (Join-Path $cand 'server.mjs')) { return $cand }
  return ''
}

function Resolve-DataDir([string]$Current = '') {
  if ($Current -and (Test-Path $Current)) { return (Resolve-Path $Current).Path }
  if ($env:WECHAT_BOT_DATA -and (Test-Path $env:WECHAT_BOT_DATA)) { return (Resolve-Path $env:WECHAT_BOT_DATA).Path }
  return (Join-Path (Get-BotHome) 'data')
}

function Resolve-LogDir {
  return (Join-Path (Resolve-DataDir '') 'logs')
}

function Resolve-NodeExe {
  foreach ($p in @('C:\Program Files\nodejs\node.exe', 'C:\Program Files (x86)\nodejs\node.exe')) { if (Test-Path $p) { return $p } }
  $cmd = Get-Command node -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  return $null
}

function Resolve-PythonExe([string]$Current = '') {
  if ($Current -and (Test-Path $Current)) { return $Current }
  if ($env:PYTHON_EXE -and (Test-Path $env:PYTHON_EXE)) { return $env:PYTHON_EXE }
  $cands = @('D:\Python311\python.exe', 'C:\Python311\python.exe', 'C:\Python312\python.exe', 'D:\Python312\python.exe')
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if ($cmd) { $cands += $cmd.Source }
  foreach ($c in $cands) {
    if (-not $c -or -not (Test-Path $c)) { continue }
    try {
      $info = & $c -c "import struct,sys;print(struct.calcsize('P')*8, sys.version_info[0]*100+sys.version_info[1])" 2>$null
      $parts = ("$info".Trim() -split '\s+')
      if ($parts.Count -ge 2 -and $parts[0] -eq '64' -and [int]$parts[1] -ge 310) { return $c }
    } catch { }
  }
  return ''
}

# 4.1.10.27 → 0xF2541A1B（高 12 位固定 0xF25；major/minor/patch 各 4 位，build 8 位）
function Convert-VersionToHex([string]$Version) {
  if ($Version -notmatch '^(\d+)\.(\d+)\.(\d+)\.(\d+)') { return '' }
  $maj = [int]$Matches[1]; $min = [int]$Matches[2]; $pat = [int]$Matches[3]; $bld = [int]$Matches[4]
  $v = (0xF25 -shl 20) -bor ($maj -shl 16) -bor ($min -shl 12) -bor ($pat -shl 8) -bor $bld
  return ('0x{0:X8}' -f $v)
}

# 从客户端目录里的 Weixin.dll（或 Weixin.exe）的 FileVersion 推出源版本号
function Get-WeixinVersionHex([string]$ClientDir) {
  if (-not $ClientDir) { return '' }
  $dlls = @()
  $dlls += Get-ChildItem (Join-Path $ClientDir '4.*\Weixin.dll') -ErrorAction SilentlyContinue
  $direct = Join-Path $ClientDir 'Weixin.dll'
  if (Test-Path $direct) { $dlls += Get-Item $direct }
  $dll = $dlls | Select-Object -First 1
  if ($dll) { return (Convert-VersionToHex $dll.VersionInfo.FileVersion) }
  $exe = Join-Path $ClientDir 'Weixin.exe'
  if (Test-Path $exe) { return (Convert-VersionToHex (Get-Item $exe).VersionInfo.FileVersion) }
  return ''
}