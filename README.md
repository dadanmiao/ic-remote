# IC Remote

本机通过 OpenSSH 操作 Linux EDA 项目：读文件、上传修改、下载报告、后台运行仿真与综合、查看状态和日志。
服务器不需要 Codex、互联网、SSHFS 或额外 Python 包。当前工具通过命令行供用户和本地助手调用，不修改 Codex/MCP 配置。

客户端使用 Python 3.12 标准库及现有 `ssh`、`ssh-keygen`。远端使用 Python 3.6+。
运行时配置、身份私钥和收集结果保存在仓库之外。`runtime.json` 记录运行要求，无 pip 依赖。

## 首次配置与认证

本机持久安装使用已有 DevTools 注册的 Python，不安装或替换运行时：

```powershell
& .\install.ps1
& "$env:USERPROFILE\Documents\Codex\DevTools\ic-remote.ps1" --version
```

源码保存在 `Documents/Codex/Projects/ic-remote`，入口为 `Documents/Codex/DevTools/ic-remote.ps1`，
并登记到 DevTools 的 `registry.json`。安装脚本只复制明确列出的源码和测试，不复制配置、密钥或测试接收数据。
后文的 `python ic_remote.py` 均可替换为此持久入口。

在可见的终端运行。以下使用通用示例，实际主机和项目目录由配置决定：

```powershell
python ic_remote.py init --host lab-server --user student --root /home/student/ic-project
python ic_remote.py authorize
python ic_remote.py doctor
```

`init` 仅在本机生成配置及专用 Ed25519 密钥，不连接服务器，不替换已有配置或密钥。
Windows 默认配置路径为 `%USERPROFILE%/Documents/Codex/DevTools/config/ic-remote/lab.json`；
其他系统为 `~/.config/ic-remote/lab.json`。可以在操作前指定 `--config PATH`。

为了无交互运行，专用私钥不设口令；Windows 上收紧文件 ACL，保留当前用户、系统和管理员权限，其他系统为 0600。
它是持久登录凭据，不得提交或分享。公钥保存在私钥同名 `.pub` 文件中。

`authorize` 通过你当前账号的 SSH 登录，将这一条公钥加入 `~/.ssh/authorized_keys`，重复执行不重复添加。
密码只由 OpenSSH 在终端处理，本工具不读取或保存密码，也不把密码放进命令行。
该操作会授予本机密钥持久的账号登录能力，因此需要用户亲自在终端完成首次认证。
若首次连接主机，先在普通 SSH 登录中核实并接受正确的主机指纹；工具始终要求已有可信主机密钥。
工具不会关闭主机校验、开启代理转发、更改 sshd、防火墙或系统代理。

撤销访问时，在服务器 `authorized_keys` 中只移除此专用公钥对应的一行。
备份本机配置及受保护的密钥即可复用；若私钥遗失，重新生成专用密钥并登记新公钥。

## 文件操作

```powershell
python ic_remote.py ls
python ic_remote.py cat rtl/fetch.v
python ic_remote.py upload .\fetch.v rtl/fetch.v
python ic_remote.py download reports/timing.txt .\outputs\timing.txt
```

上传、下载均校验 SHA-256，先写临时文件再原子替换，失败不覆盖目标文件。
修改多人协作文件时，可根据之前的远程 SHA-256 使用条件写入：

```powershell
python ic_remote.py upload .\fetch.v rtl/fetch.v --if-sha256 PREVIOUS_HASH
```

文件操作会解析真实路径，拒绝 `..`、绝对路径或符号链接造成的项目根目录逃逸。
文本读取默认上限 256 KiB，大文件使用 download。

## 后台任务

```powershell
python ic_remote.py start -- bash run_sim.sh
python ic_remote.py status JOB_ID --wait 30
python ic_remote.py logs JOB_ID
python ic_remote.py logs JOB_ID --offset BYTE_OFFSET
python ic_remote.py collect JOB_ID
```

任务在服务器项目的 `.ic-remote/jobs/JOB_ID` 中保存命令、状态、合并输出和退出码。
状态按阶段发布为不可变快照，避免查询时读取到正在改写的 JSON；服务器项目的 Git 忽略规则应包含 `.ic-remote/`。
SSH 连接断开后仍可运行；终端查询无需持续占用连接。单次等待上限 30 秒，未完成时返回当前状态，继续查询即可。
`queued` / `starting` / `running` 均不代表完成。状态为 `failed` 时，status、collect 和等待完成的 workflow 返回非零退出码。
进程启动失败也会记录为 failed，不将错误转换为成功。

命令以参数列表执行，默认不使用 Shell。需要 Shell 语法时必须明确调用 `bash -lc`。
例如使用已确认的工具绝对路径：

```powershell
python ic_remote.py start -- /path/to/vivado -mode batch -source scripts/run.tcl
python ic_remote.py start -- /path/to/dc_shell -f scripts/synth.tcl
```

按需在配置的 `environment` 中设置当前任务需要的环境变量，不修改服务器全局配置。
任务命令和输出会写入日志，勿把密码或令牌作为任务参数。

**权限边界：** 文件 API 限制在配置目录内；运行命令会继承 SSH 账号权限，工具不是操作系统沙箱。
普通公钥也不限制到该目录。仅运行已授权项目的命令，不在共享服务器上使用该工具执行无关系统操作。
本版本不实现远程删除或自动终止其他进程。

## 前端选型实验的一键流程

使用前面准备好的实验目录作为输入，工具只上传明确的文件清单，不递归上传工程、结果或身份文件：

```powershell
python ic_remote.py workflow smoke --source C:\path\rv64-frontend-eval --wait 30
python ic_remote.py workflow baseline --source C:\path\rv64-frontend-eval --wait 30
```

流程为校验本地输入 → 校验上传 → 后台运行 → 查询状态 → 完成后收集报告。
超过等待上限仍运行时，使用返回的 JOB_ID 继续 status、logs、collect。
collect 收集任务状态、完整输出，以及脚本打印的 `Results directory:` 下的顶层 JSON、LOG、TXT 文件；不下载仿真可执行文件和大型构建目录。
结果默认存放在本机配置同级的 `results/JOB_ID`，不进入仓库。

## 测试与维护

```powershell
python -m unittest discover -s tests -v
```

本地测试执行真实 worker 子进程及后台 runner，覆盖二进制传输、哈希失败不覆盖、条件更新、路径逃逸、参数不被 Shell 求值、失败退出码、增量日志和报告收集。
它们不需要服务器密钥，但不能替代真实 SSH、服务器许可证或 EDA 功能验证。
CI 在 Windows 和 Linux 上执行相同测试；同时检查远端 worker 和 runner 的 Python 3.6 语法。

源码文件为 `ic_remote.py`、`remote_worker.py`；修改后执行测试，再做真实服务器 smoke。
版本管理只提交源码、配置模板、运行要求、说明和测试，不提交本机配置、私钥或接收数据。

## 实连验证记录（2026-11-04）

- 在 CentOS 8 / Python 3.6.8 服务器完成专用公钥认证及 doctor。
- 自动上传并后台执行 GCC/VCS smoke，通过，校验下载 17 个日志和报告文件。
- 自动执行原前端基线，测试发现不匹配时 workflow/status/collect 返回失败，日志和摘要仍能完整收集。
- 独立 GNU 汇编器参考检查通过，工具支持通过通用 start 接口执行额外验证任务。
- 原 RTL 未修改；实际账号、身份文件、任务命令和接收数据只保存在本机配置目录及服务器实验目录，不进入本仓库。

这证明文件传输、后台执行、状态查询及报告收集已在真实服务器闭环运行；
不代表某个 RTL 已通过全部功能验证，也不代表 EDA 综合和物理时序已经验证。
