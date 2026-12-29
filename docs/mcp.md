# MCP stdio 服务

`dji_studio_cli.mcp_server` 为现有 `dji-studio` CLI 提供标准 MCP stdio 入口。实现只使用 Python 标准库，复用现有命令行、退出码和 JSON 输出契约。

MCP 服务本身不会直接读写 SQLite、运行中的 `.proj`、Studio 设置或 Codex 配置。在 macOS 上，CLI 会在启动 Studio 之前把导出文件夹写入它的 `setting.ini`。调用 `create-draft`、`export` 或 `batch` 时，既有 CLI 仍会按原方式驱动 DJI Studio。

## 启动

在仓库根目录运行：

```powershell
$env:PYTHONPATH = 'C:\Apps\dji-studio-cli\src'
& 'C:\Apps\dji-studio-cli\.venv\Scripts\python.exe' -m dji_studio_cli.mcp_server
```

进程从 stdin 逐行读取 UTF-8 JSON-RPC 2.0 消息，向 stdout 写入一行一个 JSON 响应。stdout 只包含协议消息，诊断信息应写入 stderr。stdin 到达 EOF 后，服务等待已接收的任务完成再退出。

## macOS

用 Python 3.11+ 启动，`PYTHONPATH` 指向仓库的 `src`。`headless` 默认 `true`，Studio 在虚拟显示器上运行，只在点弹窗时短暂借用鼠标指针，详见 [README 的“macOS”一节](../README.md#macos)。“辅助功能”和“屏幕录制”权限要授给 MCP 客户端，屏幕不能锁定。缺哪项权限、该授给哪个应用，用 `doctor` 工具查看。

使用 JSON 配置的 MCP 客户端（如 Claude Desktop）可合并以下内容。从 Dock 启动的程序没有终端的 `PATH`，所以 `command` 要写 Python 的绝对路径（在终端运行 `which python3` 查看）。FFmpeg 会自动在 Homebrew 和 MacPorts 的目录中查找。

```json
{
  "mcpServers": {
    "dji-studio": {
      "command": "/opt/homebrew/bin/python3",
      "args": ["-m", "dji_studio_cli.mcp_server"],
      "env": { "PYTHONPATH": "/Users/you/dji-studio-cli/src" }
    }
  }
}
```

Codex 使用 `~/.codex/config.toml`：

```toml
[mcp_servers.dji_studio]
command = "/opt/homebrew/bin/python3"
args = ["-m", "dji_studio_cli.mcp_server"]
startup_timeout_sec = 20
tool_timeout_sec = 7200
env = { PYTHONPATH = "/Users/you/dji-studio-cli/src" }
```

## Windows 上的 Codex 配置样例

以下配置供手动合并到 `%USERPROFILE%\.codex\config.toml`。路径使用 TOML 单引号字面量，反斜杠无需转义。

```toml
[mcp_servers.dji_studio]
command = 'C:\Apps\dji-studio-cli\.venv\Scripts\python.exe'
args = ['-m', 'dji_studio_cli.mcp_server']
startup_timeout_sec = 20
tool_timeout_sec = 7200
env = { PYTHONPATH = 'C:\Apps\dji-studio-cli\src', PYTHONUTF8 = '1', PYTHONIOENCODING = 'utf-8' }
```

`tool_timeout_sec` 应大于计划中的 CLI 超时总和。单次导出常用 `900`，全景或长任务可用 `1800`，批次按任务数和单项超时估算。示例的 `7200` 秒覆盖长时间本地导出，Codex 重启或重新加载 MCP 配置后生效。

## JSON-RPC 方法

服务支持以下 MCP 方法：

- `initialize`：协商协议版本并返回 `tools` 能力、服务名和版本。支持 `2025-06-18`、`2025-03-26`、`2024-11-05`；请求其他版本时返回 `2025-06-18`。
- `notifications/initialized`：作为通知接收，不返回响应。
- `ping`：返回空对象 `{}`。
- `tools/list`：返回十一个工具的完整描述及严格输入 schema。
- `tools/call`：校验参数后执行指定工具。

无效 JSON 返回 `-32700`，无效请求返回 `-32600`，未知方法返回 `-32601`，未知工具、缺失参数、多余参数或类型错误返回 `-32602`，意外内部失败返回 `-32603`。JSON-RPC 数组批次也会被接受并同步处理。

## 工具

所有工具的参数对象都设置 `additionalProperties: false`。没有通用命令、参数数组或 shell 透传入口。

| 工具 | 参数 | 默认值 | 对应 CLI |
| --- | --- | --- | --- |
| `doctor` | 无 | 无 | `doctor --json` |
| `verify-draft` | `project`、`materials[]` | 无 | `verify-draft ... --json` |
| `create-draft` | `materials[]`、`timeout`、`headless` | `timeout=240`、`headless=true` | `create-draft ... --json` |
| `export` | `input`、`output`、`preset`、`range`、`timeout`、`resume`、`headless` | `preset=draft-video-4k60-high-sdr`、`timeout=900`、`resume=false`、`headless=true` | `export ... --json` |
| `batch` | `source`、`output_dir`、`preset`、`range`、`timeout`、`resume`、`headless` | `preset=draft-video-4k60-high-sdr`、`timeout=900`、`resume=false`、`headless=true` | `batch ... --json` |
| `plan` | `spec` | 无（只读） | `plan --json -- SPEC` |
| `analyze` | `input`、`noise_db`、`min_silence`、`pad`、`min_keep`、`scenes`、`scene_threshold`、`level` | `noise_db=-35`、`min_silence=0.5`、`pad=0.15`、`min_keep=0.3`、`scenes=false`、`scene_threshold=10`、`level=false`（只读；`level` 测全景的倾斜和转向，约需片长 2 倍时间） | `analyze --json ... -- FILE` |
| `apply` | `spec`、`approve`、`headless` | `headless=true` | `apply --approve=HASH --json [--headless] -- SPEC` |
| `outputs` | `spec` | 无（只读） | `outputs --json -- SPEC` |
| `describe` | 无 | 无（只读、无需探测 Studio/草稿） | `describe --json` |
| `preview` | `spec`、`loudness` | `loudness=false`（只读） | `preview --json [--loudness] -- SPEC` |

`headless` 默认 `true`，映射为 `--headless`：Studio 在不显示的独立桌面上运行，不占用用户的鼠标、键盘、前台和剪贴板，详见 README“无界面模式”。

**界面模式默认禁止。** 服务给它启动的每个 CLI 子进程设置 `DJI_CLI_FORBID_GUI=1`，因此 `headless=false` 会以退出 3 `gui_forbidden` 拒绝，不会动用鼠标或剪贴板。确需界面模式时，在 MCP 配置的 `env` 中加 `DJI_MCP_ALLOW_GUI = '1'`。

**后端与只读预览。** `describe` 返回统一的后端合同，不探测 Studio 或草稿；`doctor` 补宿主安装和可用性。spec 顶层 `backend` 可选 auto/native/ffmpeg，原生阶段按运行条件预检，历史版本仅提示，不自动降级。FFmpeg 预览 `preview` 可分别测量整片与选段响度，未处理来源只能提供暂定剪辑，已核验粗剪另测实际成片响度。只读、不编码输出。详见 [工作流核验与交付封装](workflows.md)。`package` 目前只有 CLI 入口，不在 MCP 工具表中。

**`plan` / `apply` 与审批。** `plan` 只读，返回各片段动作、参数变化和 `plan_hash`；`apply` 只在当前计划的哈希与 `approve` 一致时执行，详见 README“工程描述文件与审批”。审批的真正关口是 MCP 客户端的工具权限：把 `plan` 设为自动允许、`apply` 设为每次询问，`apply` 调用就必须经你点头。spec 中只有 ffmpeg 阶段（特效、音频、粗剪）要执行时，`apply` 不启动 Studio，`headless=true` 时也直接在本进程运行，即使你桌面上开着 Studio 也不会被拒绝。批次结果的 `structuredContent.type` 为 `apply_result`（批处理为 `batch_result`）。

`preset` 只接受 `draft-video-4k60-high-sdr`、`panorama`、`panorama-8k`、`standard-h264`。`timeout` 必须是有限正数。`materials` 至少包含一个非空路径并按数组顺序传给 CLI。`range` 使用 `START:END` 字符串，最终由既有 CLI 按 30 fps 项目帧网格校验。

## 参数映射与进程边界

每个工具在 `build_cli_args` 中映射到固定的 argv，然后通过以下形式执行：

```text
<当前 Python 解释器> -m dji_studio_cli <固定子命令与白名单选项> --json
```

子进程设置 `shell=False`，stdin 指向 `DEVNULL`，避免子进程读取 MCP 协议输入。用户提供的路径只作为已知选项的 `--name=value` 值，或放在位置参数分隔符 `--` 之后。输入值即使以 `--` 开头，也不会变成新的 CLI 选项。服务还会在启动子进程前拒绝未知字段、错误类型、非有限数值、非法枚举和含 NUL 的字符串。

协议校验失败直接返回 JSON-RPC `-32602`，不会启动 CLI。CLI 成功执行并返回 JSON 时，MCP `tools/call` 的结果包含：

```json
{
  "content": [{"type": "text", "text": "<与 structuredContent 相同的紧凑 JSON>"}],
  "structuredContent": {"现有 CLI JSON 字段": "原值"},
  "isError": false
}
```

CLI 以非零退出码结束但输出了既定 JSON 时，JSON 内容原样放入 `content` 和 `structuredContent`，同时把 `isError` 设为 `true`。例如 `verify-draft` 的顺序错误会保留 `error.code=timeline_order_mismatch`。若子进程无法启动、输出不是预期 JSON，或批次缺少最终 `type=summary` 行，则返回 `isError=true` 和 `type=mcp_cli_error` 的说明对象。

`batch` 在 CLI 中输出多行 JSON。MCP 将它包装为一个对象，保留每一项原始载荷和最终汇总：

```json
{
  "type": "batch_result",
  "results": [
    {"job_id": "...", "status": "success", "output": "..."}
  ],
  "summary": {
    "type": "summary",
    "total": 1,
    "succeeded": 1,
    "skipped": 0,
    "failed": 0,
    "partial": false,
    "exit_code": 0,
    "elapsed_ms": 1234
  }
}
```

## 并发与串行执行

`create-draft`、`export`、`batch`、`apply` 和 `preview` 共用容量为 1 的执行队列，按收到顺序逐个调用 CLI。前一个长任务完成之前，下一个长任务不会启动。`doctor` 与 `verify-draft` 使用独立的小型执行队列，`initialize`、`ping` 和 `tools/list` 在读取线程中直接响应，因此长导出期间仍可查询服务状态和工具列表。

所有响应经同一把写锁逐行写入 stdout，异步完成的响应可能不按请求顺序到达，调用方应按 JSON-RPC `id` 对应。

## 调用示例

初始化：

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"codex","version":"local"}}}
```

列出工具：

```json
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
```

只读校验草稿：

```json
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"verify-draft","arguments":{"project":"D:\\工程\\示例.proj","materials":["D:\\素材\\甲.OSV","D:\\素材\\乙.OSV"]}}}
```

通过现有 CLI 导出草稿：

```json
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"export","arguments":{"input":"7","output":"D:\\成片\\全景.mp4","preset":"panorama","timeout":1800,"resume":false}}}
```

路径参数建议使用绝对路径。传给 CLI 的相对路径以 MCP 服务进程的当前工作目录为基准。`export`、`create-draft` 和 `batch` 会触发真实 DJI Studio 操作并可能运行数分钟，其他检查和恢复规则与 [README 的 CLI 章节](../README.md) 一致。
