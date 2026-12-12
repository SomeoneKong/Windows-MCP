<#
.SYNOPSIS
  在被控 Windows 电脑上部署 Windows-MCP 远程服务（桌面快捷方式手动启动）。

.DESCRIPTION
  以“将被控制的那个用户”登录后，在普通（非管理员）PowerShell 中运行。两种用法：
    发布包：解压 windows-mcp-remote-*.zip，在解压出的目录里运行
      powershell -NoProfile -ExecutionPolicy Bypass -File .\setup-target.ps1
    源码：把整个仓库拷到被控端，在仓库根目录运行
      powershell -NoProfile -ExecutionPolicy Bypass -File .\remote\setup-target.ps1

  脚本会：
    1. 发布包：把整个目录复制到 %LOCALAPPDATA%\Programs\windows-mcp-remote，用自带的 Python，不需要联网
       源码：安装 uv（如未安装），按仓库的 uv.lock 锁定依赖，从源码安装 windows-mcp
    2. 写入 ~/.windows-mcp/config.toml（streamable-http、0.0.0.0、Bearer 令牌、来源白名单）
    3. 添加只放行白名单来源的入站防火墙规则（会弹出一次 UAC）
    4. 在桌面创建“Windows-MCP 手动启动”快捷方式
    5. 打印控制端需要执行的 claude mcp add 命令

  windows-mcp 的匿名遥测由 windows_mcp.remote.server 默认关闭，不需要另设环境变量。
  服务不会自动启动：双击桌面快捷方式打开控制台窗口即启动服务，关闭窗口即停止服务。
  可重复运行：未指定 -AuthKey 时沿用已有令牌，控制端配置无需改动。运行前要先关掉控制台窗口。

.PARAMETER AllowList
  允许连接的来源 IP / CIDR，多个用逗号分隔。默认只放行 Tailscale 网段 100.64.0.0/10。
  局域网直连时把局域网网段加进来，例如 -AllowList 100.64.0.0/10,192.168.1.0/24。
  控制台窗口只显示落在这些网段里的本机地址，所以这里写网段，不写单个控制端 IP。

.PARAMETER Port
  监听端口，默认 8000。

.PARAMETER AuthKey
  Bearer 令牌。不指定时沿用已有令牌，没有则随机生成。

.PARAMETER Name
  控制端里给这台电脑起的 MCP 名称，默认是小写计算机名。
#>
param(
    [string[]]$AllowList = @("100.64.0.0/10"),
    [int]$Port = 8000,
    [string]$AuthKey,
    [string]$Name = $env:COMPUTERNAME.ToLower()
)

$ErrorActionPreference = "Stop"

$PythonVersion = "3.14"

function Invoke-Native {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "命令失败（退出码 $LASTEXITCODE）：$Exe $($Arguments -join ' ')" }
}

# -File 方式传参时 "a,b" 会作为一个字符串传入，这里统一拆分
$AllowList = @($AllowList -split "," | ForEach-Object { $_.Trim() } | Where-Object { $_ })
if ($AllowList.Count -eq 0) { throw "AllowList 不能为空" }

# 发布包里本脚本旁边是自带的 Python；源码方式下本脚本在仓库的 remote 目录里
$isBundle = Test-Path (Join-Path $PSScriptRoot "python\pythonw.exe")
$repo = Split-Path -Parent $PSScriptRoot
if (-not $isBundle) {
    foreach ($f in @("pyproject.toml", "uv.lock", "src\windows_mcp\remote\console.py")) {
        if (-not (Test-Path (Join-Path $repo $f))) {
            throw "缺少 $f。用发布包时要在解压出的目录里运行本脚本；用源码时要把整个仓库拷到被控端"
        }
    }
}

# 控制台运行时会锁住 windows-mcp 的 Python，重装会失败；端口被别的程序占用时服务也起不来
$owner = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($owner) {
    $proc = Get-Process -Id $owner.OwningProcess -ErrorAction SilentlyContinue
    throw "端口 $Port 正被进程 $($owner.OwningProcess)（$($proc.ProcessName)）监听。先关掉 Windows-MCP 控制台窗口；不是它的话用 -Port 换一个端口"
}

$configDir = Join-Path $env:USERPROFILE ".windows-mcp"
$configFile = Join-Path $configDir "config.toml"

# 1. windows-mcp
if ($isBundle) {
    $installDir = Join-Path $env:LOCALAPPDATA "Programs\windows-mcp-remote"
    $source = $PSScriptRoot.TrimEnd("\")
    if ($source -ine $installDir) {
        if ($source.StartsWith("$installDir\", [StringComparison]::OrdinalIgnoreCase)) {
            throw "不要把发布包解压到 $installDir 里面，换个目录解压再运行"
        }
        Write-Host "== 安装到 $installDir"
        if (Test-Path $installDir) {
            try { Remove-Item -LiteralPath $installDir -Recurse -Force }
            catch { throw "无法删除旧版本 $installDir（$($_.Exception.Message)）。先关掉 Windows-MCP 控制台窗口再运行" }
        }
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $installDir) | Out-Null
        Copy-Item -LiteralPath $source -Destination $installDir -Recurse
    }
    # 从网上下载的 zip 解压出来的文件带“来自网络”标记，启动时会弹安全警告
    Get-ChildItem -LiteralPath $installDir -Recurse -File | Unblock-File
    $toolScripts = Join-Path $installDir "python"
} else {
    $uv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
    if (-not (Test-Path $uv)) {
        Write-Host "== 安装 uv"
        powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
        if (-not (Test-Path $uv)) { throw "uv 安装失败：未找到 $uv" }
    }

    Write-Host "== 从 $repo 安装 windows-mcp（依赖版本按 uv.lock；没有 Python $PythonVersion 时 uv 会自动下载）"
    $constraints = Join-Path ([IO.Path]::GetTempPath()) "windows-mcp-constraints-$PID.txt"
    try {
        Invoke-Native $uv @("export", "--project", $repo, "--frozen", "--no-dev", "--no-hashes",
            "--no-emit-project", "--no-header", "--quiet", "--output-file", $constraints)
        Invoke-Native $uv @("tool", "install", $repo, "--python", $PythonVersion,
            "--constraints", $constraints, "--reinstall-package", "windows-mcp", "--compile-bytecode")
    } finally {
        Remove-Item -LiteralPath $constraints -ErrorAction SilentlyContinue
    }
    $toolScripts = Join-Path (& $uv tool dir) "windows-mcp\Scripts"
}
$python = Join-Path $toolScripts "python.exe"
$pythonw = Join-Path $toolScripts "pythonw.exe"
foreach ($exe in @($python, $pythonw)) { if (-not (Test-Path $exe)) { throw "未找到 $exe" } }
& $python -c "import tkinter, windows_mcp.remote.console"
if ($LASTEXITCODE -ne 0) { throw "控制台模块无法导入。如果是缺少 tkinter，重装 Python 时勾选 Tcl/Tk" }

# 2. 配置文件
New-Item -ItemType Directory -Force -Path $configDir | Out-Null
if (-not $AuthKey -and (Test-Path $configFile)) {
    $m = Select-String -Path $configFile -Pattern '^\s*auth_key\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($m) { $AuthKey = $m.Matches[0].Groups[1].Value; Write-Host "== 沿用已有令牌" }
}
if (-not $AuthKey) {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $AuthKey = [Convert]::ToBase64String($bytes).TrimEnd("=").Replace("+", "-").Replace("/", "_")
    Write-Host "== 已生成新令牌"
}
if ($AuthKey -match '["\\\s]') { throw "AuthKey 不能包含引号、反斜杠或空白字符" }

$allowToml = ($AllowList | ForEach-Object { "`"$_`"" }) -join ", "
$toml = @"
[server]
transport = "streamable-http"
host = "0.0.0.0"
port = $Port
auth_key = "$AuthKey"

[security]
ip_allowlist = [$allowToml]
"@
# tomllib 不接受 BOM，必须写无 BOM 的 UTF-8
[IO.File]::WriteAllText($configFile, $toml + "`n", (New-Object Text.UTF8Encoding $false))
Write-Host "== 已写入 $configFile"

# 早期版本把控制台程序拷进配置目录，现在它们随 windows-mcp 包安装
foreach ($f in @("manual_console.pyw", "manual_server.py", "verify-manual-console.py")) {
    $old = Join-Path $configDir $f
    if (Test-Path $old) { Remove-Item -LiteralPath $old; Write-Host "== 已删除旧文件 $old" }
}

# 3. 防火墙：只放行白名单来源
# 规则要指明程序：程序没有允许规则时，Windows 会在它首次监听时弹窗询问并先建阻止规则，
# 阻止规则优先于放行规则，服务就连不上了。venv 里的 python.exe 只是启动器，监听的是它背后的解释器
$listener = & $python -c "import os, sys; print(os.path.realpath(sys._base_executable))"
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $listener)) { throw "无法确定监听端口的 Python 程序" }
$program = $listener.Replace("'", "''")
$ruleName = "Windows-MCP-Trusted-Networks"
$remote = ($AllowList | ForEach-Object { "'$_'" }) -join ","
$fwCmd = "`$ErrorActionPreference = 'Stop'; " +
         "Remove-NetFirewallRule -Name '$ruleName' -ErrorAction SilentlyContinue; " +
         "Get-NetFirewallApplicationFilter | Where-Object Program -eq '$program' | Get-NetFirewallRule | " +
         "Where-Object { `$_.Action -eq 'Block' -and `$_.Direction -eq 'Inbound' } | Remove-NetFirewallRule; " +
         "New-NetFirewallRule -Name '$ruleName' -DisplayName 'Windows-MCP (TCP $Port)' -Direction Inbound -Action Allow " +
         "-Program '$program' -Protocol TCP -LocalPort $Port -RemoteAddress $remote -Profile Any -EdgeTraversalPolicy Block | Out-Null"
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Host "== 配置防火墙规则 $ruleName（放行 $($AllowList -join ', ') -> TCP $Port）"
if ($isAdmin) {
    Invoke-Expression $fwCmd
} else {
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($fwCmd))
    $p = Start-Process powershell -Verb RunAs -Wait -PassThru -ArgumentList "-NoProfile -EncodedCommand $encoded"
    if ($p.ExitCode -ne 0) { throw "防火墙规则添加失败（退出码 $($p.ExitCode)）" }
}

# 4. 桌面快捷方式
$lnkPath = Join-Path ([Environment]::GetFolderPath("Desktop")) "Windows-MCP 手动启动.lnk"
$lnk = (New-Object -ComObject WScript.Shell).CreateShortcut($lnkPath)
$lnk.TargetPath = $pythonw
$lnk.Arguments = "-m windows_mcp.remote.console"
$lnk.WorkingDirectory = $configDir
$lnk.IconLocation = "$env:SystemRoot\System32\shell32.dll,17"
$lnk.Description = "手动启动 Windows-MCP，显示监听地址和连接；关闭窗口即停止服务。"
$lnk.Save()
Write-Host "== 已创建快捷方式 $lnkPath"

# 5. 输出控制端命令
$targetIp = $null
$tailscale = "C:\Program Files\Tailscale\tailscale.exe"
if (Test-Path $tailscale) {
    try { $targetIp = (& $tailscale ip -4 2>$null | Select-Object -First 1) } catch { }
}
if (-not $targetIp) { $targetIp = "<本机IP>" }

Write-Host ""
Write-Host "部署完成。服务不会自动启动：双击桌面上的“Windows-MCP 手动启动”即启动服务，关闭窗口即停止。" -ForegroundColor Green
Write-Host "在控制端执行（局域网直连时换成控制台窗口里显示的局域网地址；--scope 见 remote\README.md）："
Write-Host ""
Write-Host "  claude mcp add --scope user --transport http $Name http://${targetIp}:$Port/mcp --header `"Authorization: Bearer $AuthKey`"" -ForegroundColor Cyan
Write-Host ""
Write-Host "令牌等同于这台电脑的完全控制权，请勿外泄。"
