<#
.SYNOPSIS
  打包被控端发布包：自带 Python 的 windows-mcp，被控端不需要装 Python、uv，也不需要联网。

.DESCRIPTION
  在仓库根目录运行（需要 uv 和网络，用来下载 Python 和依赖）：
    powershell -NoProfile -ExecutionPolicy Bypass -File .\remote\build-bundle.ps1

  产物在 dist\ 下：
    windows-mcp-remote-<版本>-win-x64.zip 和对应的 .sha256

  zip 里是 windows-mcp-remote\ 目录：
    python\              独立的 CPython（python-build-standalone，版本取自 .python-version），
                         windows-mcp 和按 uv.lock 锁定的依赖装在它的 site-packages 里
    setup-target.ps1     部署脚本，检测到同目录下的 python\ 时按发布包方式部署
    verify_console.py    集成测试
    README.md、LICENSE.md、VERSION.txt

.PARAMETER Version
  写进文件名和 VERSION.txt 的版本，默认取 git describe。
#>
param(
    [string]$Version
)

$ErrorActionPreference = "Stop"

function Invoke-Native {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "命令失败（退出码 $LASTEXITCODE）：$Exe $($Arguments -join ' ')" }
}

$repo = Split-Path -Parent $PSScriptRoot
$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv) { $uv = Join-Path $env:USERPROFILE ".local\bin\uv.exe" }
if (-not (Test-Path $uv)) { throw "找不到 uv" }
if (-not $Version) { $Version = (git -C $repo describe --tags --always --dirty).Trim() }
$pythonVersion = (Get-Content (Join-Path $repo ".python-version") -TotalCount 1).Trim()
$commit = (git -C $repo rev-parse HEAD).Trim()

$dist = Join-Path $repo "dist"
$work = Join-Path $dist "bundle-work"
$bundle = Join-Path $work "windows-mcp-remote"
# 发布标签以 remote- 开头，文件名里去掉它，避免出现 windows-mcp-remote-remote-…
$name = "windows-mcp-remote-$($Version -replace '^remote-', '')-win-x64"
if (Test-Path $work) { Remove-Item -LiteralPath $work -Recurse -Force }
New-Item -ItemType Directory -Force -Path $bundle | Out-Null

# 1. 独立 Python：装进工作目录，不写注册表、不往 PATH 放可执行文件
Write-Host "== 下载 Python $pythonVersion"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $work "pythons"
Invoke-Native $uv @("python", "install", $pythonVersion, "--no-bin", "--no-registry")
$installed = @(Get-ChildItem -LiteralPath $env:UV_PYTHON_INSTALL_DIR -Directory -Filter "cpython-$pythonVersion-windows-x86_64-*")
if ($installed.Count -ne 1) { throw "没有找到唯一的 cpython-$pythonVersion 目录" }
Copy-Item -LiteralPath $installed[0].FullName -Destination (Join-Path $bundle "python") -Recurse
$python = Join-Path $bundle "python\python.exe"
# 发布包里的 Python 只给 windows-mcp 用：去掉 uv 加的管理标记和自带的 pip
Remove-Item -LiteralPath (Join-Path $bundle "python\Lib\EXTERNALLY-MANAGED") -ErrorAction SilentlyContinue
Get-ChildItem -LiteralPath (Join-Path $bundle "python\Lib\site-packages") -Directory |
    Where-Object { $_.Name -eq "pip" -or $_.Name -like "pip-*.dist-info" } |
    Remove-Item -Recurse -Force

# 2. windows-mcp 和锁定的依赖
Write-Host "== 构建 windows-mcp 并安装依赖（版本按 uv.lock）"
$wheels = Join-Path $work "wheel"
Invoke-Native $uv @("build", $repo, "--wheel", "--out-dir", $wheels, "--quiet")
$wheel = @(Get-ChildItem -LiteralPath $wheels -Filter "windows_mcp-*.whl")
if ($wheel.Count -ne 1) { throw "没有找到唯一的 windows-mcp wheel" }
$constraints = Join-Path $work "constraints.txt"
Invoke-Native $uv @("export", "--project", $repo, "--frozen", "--no-dev", "--no-hashes",
    "--no-emit-project", "--no-header", "--quiet", "--output-file", $constraints)
$sitePackages = Join-Path $bundle "python\Lib\site-packages"
Invoke-Native $uv @("pip", "install", "--python", $python, "--target", $sitePackages,
    "--constraints", $constraints, "--quiet", $wheel[0].FullName)
# --target 生成的入口 exe 里写死了构建机上的 Python 路径，direct_url.json 里是构建机上 wheel 的路径
Remove-Item -LiteralPath (Join-Path $sitePackages "bin") -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem -LiteralPath $sitePackages -Directory -Filter "windows_mcp-*.dist-info" |
    ForEach-Object { Remove-Item -LiteralPath (Join-Path $_.FullName "direct_url.json") -ErrorAction SilentlyContinue }
Invoke-Native $python @("-I", "-B", "-c", "import tkinter, win32api, windows_mcp.remote.console, windows_mcp.remote.server")

# 预编译字节码，加快被控端首次启动。.pyc 里会写入源文件路径，所以先清掉构建过程中生成的，
# 再以 python\ 为根重新编译，只留相对路径；unchecked-hash 让 .pyc 不依赖文件修改时间
Write-Host "== 编译字节码"
$bundlePython = Join-Path $bundle "python"
Get-ChildItem -LiteralPath $bundlePython -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
# -B：compileall 自己导入的模块不在导入时写 .pyc；-f：全部重新编译，不沿用已有的。
# 个别包里带有不是 Python 3 语法的文件，编译失败只影响它们自己，所以不检查退出码
& $python -I -B -m compileall -f -q -j 0 -s $bundlePython --invalidation-mode unchecked-hash (Join-Path $bundlePython "Lib") | Out-Null

# 3. 部署脚本和文档
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "setup-target.ps1") -Destination $bundle
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "verify_console.py") -Destination $bundle
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "README.md") -Destination $bundle
Copy-Item -LiteralPath (Join-Path $repo "LICENSE.md") -Destination $bundle
$versionText = "version: $Version`ncommit: $commit`npython: $pythonVersion`n"
[IO.File]::WriteAllText((Join-Path $bundle "VERSION.txt"), $versionText, (New-Object Text.UTF8Encoding $false))

# 4. 打包
New-Item -ItemType Directory -Force -Path $dist | Out-Null
$zip = Join-Path $dist "$name.zip"
Remove-Item -LiteralPath $zip, "$zip.sha256" -ErrorAction SilentlyContinue
Write-Host "== 压缩 $zip"
# Windows 自带的 bsdtar；PATH 里可能先找到 Git 带的 GNU tar，它不会写 zip
$tar = Join-Path $env:SystemRoot "System32\tar.exe"
Invoke-Native $tar @("-a", "-c", "-f", $zip, "-C", $work, "windows-mcp-remote")
$hash = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLower()
[IO.File]::WriteAllText("$zip.sha256", "$hash  $name.zip`n", (New-Object Text.UTF8Encoding $false))
Remove-Item -LiteralPath $work -Recurse -Force

$sizeMb = [math]::Round((Get-Item -LiteralPath $zip).Length / 1MB, 1)
Write-Host "完成：$zip（$sizeMb MB）" -ForegroundColor Green
Write-Host "SHA256：$hash"
