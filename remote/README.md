# 远程控制：手动启动的 Windows-MCP 服务

Windows-MCP 只能操作**它所运行的那台电脑**的桌面。本目录和 `src/windows_mcp/remote/` 是这个 fork 新增的部分，用来在被控电脑上以 streamable-http 方式手动启动服务，再从另一台电脑上的 MCP 客户端（如 Claude Code）远程控制它：

```
控制端 (Claude Code 等 MCP 客户端) ──HTTP + Bearer 令牌──▶ 被控端 (windows-mcp, 0.0.0.0:8000)
                                     Tailscale 或局域网       双击桌面快捷方式启动，关窗口即停止
```

- **被控端**：用自带 Python 的发布包（或从本仓库源码）安装 windows-mcp，由一个控制台窗口启动服务，靠令牌、来源白名单和防火墙限制访问。服务不自动启动，用时双击桌面快捷方式。
- **控制端**：在 MCP 客户端里把每台被控端注册成一个 HTTP MCP 服务器，不需要安装 windows-mcp。

走 Tailscale 时流量经 WireGuard 加密，不需要另外配 TLS。局域网直连时令牌是明文传输的。不要把端口暴露到公网。

| 文件 | 作用 |
|---|---|
| `remote/setup-target.ps1` | 被控端部署脚本，发布包和源码两种方式共用 |
| `remote/build-bundle.ps1` | 打包被控端发布包 |
| `remote/verify_console.py` | 集成测试：用临时配置和随机端口另起一个服务，检查 MCP 握手、桌面控制权管理已关闭、PowerShell 工具启动的 shell 带着遥测退出设置、401/403 拒绝、令牌不进日志、停止后释放端口 |
| `src/windows_mcp/remote/console.py` | 控制台窗口（tkinter）：启动和停止服务，显示监听地址、当前连接和访问记录 |
| `src/windows_mcp/remote/server.py` | 由控制台启动的服务进程：运行 `windows-mcp serve`，默认关闭遥测和更新检查、桌面控制权管理和截图闪框，额外上报每个请求的来源和状态码，收到 `stop` 后断开连接并退出（7 秒内没退出，控制台会强制结束它） |
| `.github/workflows/remote-bundle.yml` | 推送 `remote-v*` 标签时打包、测试并发布 GitHub Release |

## 一、部署被控端

有两种方式，部署出来的服务完全一样：

- **发布包（推荐）**：从 GitHub Release 下载 `windows-mcp-remote-<版本>-win-x64.zip`。里面自带 Python 和全部依赖，被控端不需要安装 Python 或 uv，部署时也不需要联网。
- **源码**：把整个仓库拷到被控端。被控端要能访问 PyPI 和 astral.sh：部署时会安装 uv、下载依赖，第一次运行时 uv 可能还要下载 Python 3.14。

走 Tailscale 的话，要先在被控端装好 Tailscale 并登录到同一个 tailnet。

1. 准备文件：
   - 发布包：核对 zip 的 SHA256（Release 里的 `.sha256` 文件），解压到任意目录；
   - 源码：`git clone` 或复制整个仓库。
2. 用**将被控制的那个用户**登录，打开普通 PowerShell（不要“以管理员身份运行”）执行：

   ```powershell
   # 发布包：在解压出的 windows-mcp-remote 目录里
   powershell -NoProfile -ExecutionPolicy Bypass -File .\setup-target.ps1 -Name <名称>
   # 源码：在仓库根目录
   powershell -NoProfile -ExecutionPolicy Bypass -File .\remote\setup-target.ps1 -Name <名称>
   ```

   中途会弹出一次 UAC，用来添加防火墙规则。

3. 脚本最后会打印一行 `claude mcp add ...` 命令，拿到控制端执行（见第二节）。
4. 双击桌面上的 **Windows-MCP 手动启动**，窗口右上角显示“正在运行”即可。

脚本做的事：

- 安装 windows-mcp：
  - 发布包：把解压出的整个目录复制到 `%LOCALAPPDATA%\Programs\windows-mcp-remote`（已有旧版本时先删掉），并去掉文件上“来自网络”的标记。之后解压出的目录就可以删了。
  - 源码：用 `uv export` 从仓库的 `uv.lock` 导出依赖版本作为约束，再 `uv tool install` 从源码安装 windows-mcp（Python 3.14）。
  - 两种方式下，所有依赖的版本都与 `uv.lock` 一致。
- 写 `~\.windows-mcp\config.toml`。
- 添加入站防火墙规则 `Windows-MCP-Trusted-Networks`，只放行白名单来源访问服务的 Python 程序在这个端口上的监听，并删除 Windows 以前给这个程序自动建的阻止规则。
- 在桌面创建快捷方式，用安装好的 `pythonw` 执行 `-m windows_mcp.remote.console`。
- **不注册任何自启**，没有计划任务，也不进启动文件夹；发布包的 Python 也不写注册表、不加进 PATH，不影响本机已有的 Python。

参数说明：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `-Name` | 小写计算机名 | 在控制端显示的 MCP 名称，工具会以 `mcp__<Name>__Click` 等形式出现 |
| `-AllowList` | `100.64.0.0/10` | 允许连接的来源 IP 或 CIDR，多个用逗号分隔，同时写进 `ip_allowlist` 和防火墙规则。默认只放行 Tailscale 网段；局域网直连时把局域网网段加上，例如 `-AllowList 100.64.0.0/10,192.168.1.0/24`。控制台窗口只显示落在这些网段里的本机地址，所以写成网段最方便；写成单个控制端 IP 也能用，只是窗口里的监听地址会显示“未检测到” |
| `-Port` | `8000` | 监听端口 |
| `-AuthKey` | 沿用已有令牌，没有则随机生成 | 指定后会覆盖旧令牌 |

脚本可以重复运行，例如换了新版本、改了端口或白名单之后再跑一次。发布包可以从新解压的目录运行，也可以直接运行 `%LOCALAPPDATA%\Programs\windows-mcp-remote\setup-target.ps1` 只改配置。不传 `-AuthKey` 时保留原令牌，控制端的配置不用改。**重复运行前先关掉控制台窗口**：服务运行时会占用 windows-mcp 的 Python，而且端口被占用时脚本会直接报错退出，不做任何修改。

可选：部署完以后跑一遍集成测试，应打印 9 项都为 `true` 的 JSON。它用随机端口，控制台开着也可以跑，大约十几秒到一分钟：

```powershell
# 发布包
$d = "$env:LOCALAPPDATA\Programs\windows-mcp-remote"; & "$d\python\python.exe" "$d\verify_console.py"
# 源码
& "$env:APPDATA\uv\tools\windows-mcp\Scripts\python.exe" .\remote\verify_console.py
```

## 二、在控制端注册

以 Claude Code 为例，执行被控端打印的命令：

```powershell
claude mcp add --scope user --transport http <名称> http://<被控端IP>:8000/mcp --header "Authorization: Bearer <令牌>"
claude mcp get <名称>     # 显示 √ Connected 即可（被控端的控制台要开着）
```

- 脚本打印的命令里用的是 Tailscale IP。局域网直连时，换成控制台窗口“局域网”一栏显示的地址。
- `--scope user` 在任何目录启动的 Claude Code 里都可用；`--scope local` 只在当前目录下可用。令牌保存在 `~\.claude.json` 中。
- 控制多台电脑时，每台都部署一次，用不同的 `-Name` 区分，然后在控制端分别注册。
- **代理**：如果控制端的环境变量里设了 `HTTP_PROXY` / `HTTPS_PROXY`，访问被控端的请求也可能被发到代理。把被控端地址加进 `NO_PROXY`（Claude Code 可以写在 `settings.json` 的 `env.NO_PROXY` 里，多个地址用逗号分隔）。

之后在 Claude Code 里直接下指令即可，例如“在 <名称> 上截个图，看看现在开着哪些窗口”。

## 三、日常使用

在被控端双击桌面上的 **Windows-MCP 手动启动**，服务随窗口启动；关闭窗口，或点“停止服务”，服务就停止。

- **监听地址**：本机落在白名单网段里的 Tailscale 和局域网地址，点“复制地址”可以拿到 URL。
- **当前连接 / 运行与访问记录**：每个请求的来源、路径和状态码都会记下来。401 表示令牌不对，403 表示来源不在白名单里。日志里的令牌会被替换成“[令牌已隐藏]”。
- 控制台只能开一个，再双击快捷方式会把已有的窗口切到前台。
- 控制台窗口被强制结束时，服务进程会跟着退出，不会留下占着端口的孤儿进程。

## 四、运维

在被控端：

| 操作 | 做法 |
|---|---|
| 查看日志 | `~\.windows-mcp\remote-console.log`，即控制台里“运行与访问记录”的内容，超过 2MB 自动轮换 |
| 改端口、白名单或令牌 | 关掉控制台，带上新参数重新运行 `setup-target.ps1`。换了令牌或端口的话，控制端要删掉原来的注册再重新添加 |
| 禁用部分工具 | 在 `~\.windows-mcp\config.toml` 里加 `[tools]` 段，例如 `exclude = ["Registry"]`，然后关掉控制台再打开。注意重新运行部署脚本会重写这个文件 |
| 删除防火墙规则 | 管理员 PowerShell：`Remove-NetFirewallRule -Name Windows-MCP-Trusted-Networks` |
| 卸载 | 关掉控制台，删除桌面快捷方式；发布包删除 `%LOCALAPPDATA%\Programs\windows-mcp-remote`，源码方式执行 `& "$env:USERPROFILE\.local\bin\uv.exe" tool uninstall windows-mcp`；再删除 `~\.windows-mcp`，最后删除防火墙规则 |

**同步上游**：`server.py` 用到了 windows-mcp 的内部实现（`windows_mcp.__main__` 里的 `_http_middleware`、`_mcp`、`_control_config`）和 uvicorn 的 `Server.serve`，去掉控制权说明时还依赖服务说明的条目格式。上游改了这些，服务就可能起不来，或者说明没去干净。所以同步上游之后要跑单元测试和集成测试：

```powershell
git fetch upstream
git rebase upstream/main
uv run --extra dev pytest tests/test_remote_instructions.py
uv run python remote/verify_console.py
```

测试通过后发布新版本（见下面），被控端换上新的发布包重新运行部署脚本；用源码部署的被控端拉取新代码，关掉控制台，重新运行部署脚本。

**发布**：推送 `remote-v` 开头的标签，GitHub Actions（`.github/workflows/remote-bundle.yml`）会打包、解压后跑集成测试，通过后创建同名 Release 并上传 zip 和 `.sha256`。标签按“上游版本-序号”起名，例如 `remote-v0.9.0-1`。不要用 `v` 开头的标签：那会触发上游的 `publish.yml`。也可以在本地打包：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\remote\build-bundle.ps1 -Version remote-v0.9.0-1
```

产物在 `dist\` 下。打包要用 uv 联网下载 Python 和依赖。Python 版本取自仓库的 `.python-version`，依赖版本取自 `uv.lock`。

## 注意事项

- **不上报数据**：`server.py` 在启动前设好下面这些环境变量（只在环境里没有设置时才设，所以都可以在被控端环境里改回来）。服务启动的子进程，比如 PowerShell 工具开的 shell，也会继承它们：

  | 来源 | 上游默认行为 | 处理 |
  |---|---|---|
  | windows-mcp 的匿名遥测 | 发往 PostHog（`us.i.posthog.com`），带一个存在 `~\.windows-mcp\.windows-mcp-user-id` 里的持久 ID | `ANONYMIZED_TELEMETRY=false`：不创建 PostHog 客户端，也不生成这个 ID 文件。以前开过遥测的机器可以把这个文件删掉 |
  | PowerShell 7（`pwsh`） | PowerShell 工具优先用 `pwsh`。`pwsh` 每次启动都向微软发送遥测（系统和 PowerShell 版本、启动参数名、执行策略、随机的用户和会话 ID，以及按 IP 推断的位置），运行中还会定期上报，并且每天最多一次联网检查新版本 | `POWERSHELL_TELEMETRY_OPTOUT=1`、`POWERSHELL_UPDATECHECK=Off`。Windows 自带的 PowerShell 5.1 没有这类遥测 |
  | fastmcp 的更新检查 | 显示启动横幅时访问 PyPI 查新版本。windows-mcp 本来就不显示横幅，所以平时不会触发 | `FASTMCP_CHECK_FOR_UPDATES=off`，防止上游以后打开横幅 |
  | fastmcp / mcp 的 OpenTelemetry | 只装了 OpenTelemetry API，没装 SDK 和导出器，所以什么都不发出去 | 不需要处理 |

  剩下的对外访问都是 AI 主动发起的，不算上报：Scrape 工具抓取 AI 指定的网址，以及 AI 通过 PowerShell、App 等工具执行的操作。用发布包部署时不联网；用源码部署时 uv 会从 PyPI 下载依赖（请求头里带有 uv、Python 和系统的版本信息），首次部署还会访问 astral.sh 安装 uv。
- **完全控制权**：windows-mcp 提供 PowerShell、FileSystem、Registry、Process 等工具，拿到令牌就等于拥有该用户的全部权限。令牌不要提交到 git，也不要发到聊天工具里。
- **桌面控制权管理默认关闭**：在被控端打开控制台，本身就表示把桌面交给远程 AI，所以 `server.py` 把 `WINDOWS_MCP_CONTROL` 默认设为 `false`，关掉上游默认开启的桌面控制权管理。关掉以后：
  - AI 开始操作前不再弹出倒计时确认框，也不用等待；
  - 本地动鼠标键盘不会打断 AI 的操作，也不会把控制权抢回来，本地用户刚操作过时 AI 也不用等待空闲；
  - AI 操作期间不屏蔽本地的鼠标键盘输入，屏幕边缘也不再显示控制指示；
  - 去掉 `ControlStatus` 工具，以及服务说明里“用完要释放控制权、用户接管后要停手”那一条，省得 AI 白白调用一次。

  代价是 AI 的操作和本地的鼠标键盘会互相干扰，有人在用这台电脑时要先说好。所有工具调用改为逐个执行：一个工具在跑（比如一条耗时长的 PowerShell）时，其他调用要排队等它结束。想恢复上游的行为，在被控端环境里设 `WINDOWS_MCP_CONTROL=true`，这个环境变量优先于 `config.toml` 的 `[control] enabled`。
- **截图闪框默认关闭**：上游每次截图后会在被控端屏幕上闪一下橙红色边框，`server.py` 把 `WINDOWS_MCP_DISABLE_FLASH` 默认设为 `1` 关掉它。想看到闪框，在被控端环境里设 `WINDOWS_MCP_DISABLE_FLASH=0`。
- **要用时才开**：服务只在控制台窗口开着时运行。控制端连不上时，先确认被控端的控制台开着、状态是“正在运行”。
- **必须保持登录且不锁屏**：控制台运行在用户的桌面会话里。锁屏、注销或进入睡眠后，截图和鼠标键盘操作都会失效。需要长时间远程控制时，关闭自动锁屏和睡眠。
- **无法操作管理员窗口**：服务以普通权限运行，受 UIPI 限制，不能点击“以管理员身份运行”的窗口，也不能操作 UAC 弹窗。
- **服务重启后要重连**：被控端的控制台关掉重开以后，控制端已有的 MCP 会话会失效。在 Claude Code 里用 `/mcp` 重连，或者重启 `claude`。
- **防火墙弹窗**：部署脚本已经给服务的 Python 程序建了允许规则，正常不会弹出“是否允许访问网络”。万一弹出，不要点取消：取消会留下阻止规则，它优先于允许规则，控制端就连不上了。已经点了取消的话，关掉控制台，重新运行部署脚本就能清掉。
- **端口冲突**：控制台启动时如果端口已被占用，会在窗口里报错并显示占用进程的 PID。不是旧的控制台的话，用 `-Port` 换一个端口重新部署。
