# create_desktop_shortcut.ps1
# 在桌面创建 "Codex 续跑守护" 快捷方式（指向 keeper_gui.py）
param(
    [string]$DesktopPath = ""   # 留空 = 当前用户真实桌面；测试时可传入临时目录
)

$ErrorActionPreference = "Stop"
$keeperDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$gui = Join-Path $keeperDir "keeper_gui.py"
if (-not (Test-Path $gui)) {
    Write-Error "找不到 $gui"
    exit 1
}

# 定位 python 解释器：PATH 上的 python/py 优先，跳过应用商店的假 python
$py = $null
foreach ($candidate in @("python", "py")) {
    $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notmatch "WindowsApps") {
        $py = $cmd.Source
        break
    }
}
if (-not $py) {
    $anaconda = "D:\Anaconda\python.exe"
    if (Test-Path $anaconda) { $py = $anaconda }
}
if (-not $py) {
    Write-Error "未找到 python 解释器，请先安装 Anaconda 或 python.org 版本"
    exit 1
}

if (-not $DesktopPath) {
    $DesktopPath = [Environment]::GetFolderPath("Desktop")
}
$lnkPath = Join-Path $DesktopPath "Codex 续跑守护.lnk"

$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut($lnkPath)
$sc.TargetPath = $py
$sc.Arguments = '"' + $gui + '"'
$sc.WorkingDirectory = $keeperDir
$sc.IconLocation = "$py,0"
$sc.Description = "Codex 限额续跑守护（图形界面）"
$sc.Save()

# 回读验证
$check = $ws.CreateShortcut($lnkPath)
Write-Host "已创建快捷方式：$lnkPath"
Write-Host "目标：$($check.TargetPath)"
Write-Host "参数：$($check.Arguments)"
Write-Host "工作目录：$($check.WorkingDirectory)"
