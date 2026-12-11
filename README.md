# 飞书 Codex 会话桥接

在飞书机器人私聊中查看和操作本机 Codex 会话。桥接器通过飞书 CLI 的 WebSocket 长连接接收事件，调用飞书消息接口发送回复，并通过本机 Codex App Server 读写会话。

## 飞书命令

| 命令 | 行为 |
| --- | --- |
| `/list` 或 `/list 2` | 按最近更新时间列出会话，显示序号、状态、标题、项目、更新时间、模型、思考强度和权限。 |
| `/history 2` 或 `/history 2 3` | 查看第 2 个会话的用户与助手消息。第二个数字是历史页码，第 1 页为最新一页。 |
| `/summary 2` | 概括第 2 个会话最近对话的主要内容。 |
| `/send 2 先检查测试` | 给第 2 个会话发消息。有活跃轮次时补充到当前轮，否则开启下一轮。 |
| `/stop 2` | 仅中断第 2 个会话的当前轮次，保留会话和已有历史。 |
| `/new 帮我检查测试` | 在 `new_thread_cwd` 指定的目录创建会话并发送第一条消息。 |
| `/help` | 查看命令和示例。 |

桥接器处理指定账号的文字私聊。经 `/new`、`/send` 或 `/summary` 启动的任务会先发回执，执行结束后引用触发任务的原消息回复结果。序号以机器人最后一次成功发出的 `/list` 为准。每页从 1 重新编号，命令被接收后会固定目标会话。会话列表和历史均支持第 1 至 100 页。

飞书里的 `/list` 和 `/help` 使用富文本表格。`/list` 的权限列也显示审批策略。App Server 缺少的权限信息可从最近保存的本机会话记录补充，读不到的设置以 `—` 显示。[飞书富文本消息格式](https://open.feishu.cn/document/server-docs/im-v1/message-content-description/create_json?lang=zh-CN)

`/send` 沿用目标会话的模型、思考强度、沙盒和审批策略。已加载的会话使用当前设置，未加载的会话使用 App Server 恢复后的设置。`/new` 使用 App Server 配置的默认模型和思考强度，以完全访问（`danger-full-access`）权限和 `never` 审批策略启动新会话。`never` 关闭 Codex 命令审批提示，外部服务和连接器仍按各自的授权规则处理。[Codex 沙盒与审批](https://learn.chatgpt.com/docs/agent-approvals-security#run-without-approval-prompts)

`/summary` 默认读取最近 20 轮的用户和 Codex 文字，最多取末尾 24,000 个字符。它使用 App Server 的默认模型，在独立的临时只读会话中直接概括主要内容。临时会话不会进入 `codex resume`，摘要可从飞书聊天记录找回。[Codex 临时会话说明](https://learn.chatgpt.com/docs/environments/network-file-systems)

不同会话可以并行执行。一个会话正在运行时，`/new` 可以开始新会话，发给另一个空闲会话的 `/send` 也可以开启新一轮。结果在各自完成后引用原命令返回。同一个会话运行期间，`/send` 把文字补充给当前轮次，`/stop` 中断当前轮次。

桌面端发起的轮次在桌面端显示最终结果，飞书会确认补充或中断请求的处理情况。要在飞书实时查看并操作桌面端正在运行的任务，请使用下文的共享 App Server 模式。

## 快速开始

### 1. 准备本机工具

- 安装 Python 3.10 或以上版本。
- 安装 Codex CLI，并在运行桥接器的系统账号下登录。用 `codex login status` 检查登录状态。[Codex CLI 安装](https://learn.chatgpt.com/docs/cli)
- 安装飞书 CLI，并准备一个飞书自建应用及其机器人。[飞书 CLI 安装](https://open.feishu.cn/document/no_class/mcp-archive/feishu-cli-installation-guide.md)

已验证的版本为 Codex CLI `0.174.0` 和飞书 CLI `1.0.101`。换机或升级后可运行 `doctor` 检查连接。

### 2. 配置飞书机器人

首次使用飞书 CLI 时，运行 `lark-cli config init` 按提示配置应用。已有应用可以继续使用。若用 `--name codex-bridge` 保存为独立配置，后续 CLI 命令用 `lark-cli --profile codex-bridge` 开头，并在桥接器的 `config.json` 中设置 `"lark_profile": "codex-bridge"`。

1. 在飞书开放平台启用机器人能力，将自己的飞书账号加入应用的可用范围。
2. 配置通过长连接接收事件，订阅「接收消息」`im.message.receive_v1`。申请 `im:message.p2p_msg:readonly` 和机器人发消息权限（如 `im:message:send_as_bot`），再发布应用版本。[飞书长连接说明](https://open.feishu.cn/document/ukTMukTMukTM/uYDNxYjL2QTM24iN0EjN/event-subscription-configure-) · [飞书发送消息权限](https://open.feishu.cn/document/server-docs/im-v1/message/create)
3. 确认自己在该应用下的 `open_id`。如果已用自己的账号登录同一个应用，运行 `lark-cli auth status --json`，查看 `identities.user.openId`。更换应用后需要重新确认这个值。

也可以在桥接器启动前临时监听事件，从自己的飞书账号给机器人发一条测试私信。输出里的 `sender_id` 用作 `owner_open_id`，`chat_id` 可用来将桥接器限制在这个私聊。

```bash
lark-cli event consume im.message.receive_v1 --as bot --max-events 1 --timeout 60s \
  --jq '{sender_id, chat_id, chat_type}'
```

### 3. 创建本机配置

```bash
cp config.example.json config.json
```

将 `owner_open_id` 改为上一步确认的值。若希望 `/new` 在特定项目中开始会话，将 `new_thread_cwd` 设为该项目中已经存在的目录。

### 4. 选择连接方式并启动

- **独立 App Server（默认）**。桥接器启动自己的 Codex App Server，可查询同一 Codex 数据目录里的已保存会话。若旧会话保存在自定义目录，用 `codex_home` 指向该目录。此模式的运行状态来自桥接器自己的 App Server。
- **共享 App Server**。需要在飞书查看或控制桌面端的运行中会话时，用 `python3 -m pip install '.[shared]'` 安装依赖，在 `config.json` 中把 `codex_socket` 设为桌面端正在使用的 Unix 套接字路径。使用 Codex 管理的 App Server 时，取 `codex app-server daemon version` 输出中的 `socketPath`。桥接器运行期间，共享 App Server 需保持可用。[Codex App Server 文档](https://learn.chatgpt.com/docs/app-server)

配置好后，在项目根目录运行以下命令。

```bash
python3 -m feishu_codex_bridge --config config.json doctor
python3 -m feishu_codex_bridge --config config.json list
python3 -m feishu_codex_bridge --config config.json run
```

`doctor` 检查飞书事件前置条件和 Codex 会话接口。终端 `list` 可用来核对可见会话。`run` 启动前台监听，按 Ctrl+C 停止。启动后，在机器人私聊中发送 `/help`，确认回复能收到。

也可以用 `python3 -m pip install .` 安装项目。安装后可用 `feishu-codex-bridge` 替换 `python3 -m feishu_codex_bridge`，其余参数相同。

## 配置参考

配置文件为 JSON，示例见 [config.example.json](config.example.json)。两个 CLI 使用各自的登录配置。

| 字段 | 默认值或用途 |
| --- | --- |
| `owner_open_id` | 必填。允许使用桥接器的个人飞书账号 ID，形如 `ou_…`。 |
| `chat_id` | 可选。进一步限制为指定的机器人私聊，形如 `oc_…`。 |
| `lark_cli`、`codex` | 默认使用 PATH 上的 `lark-cli`、`codex`。也可指定各自的可执行文件绝对路径。 |
| `lark_profile` | 可选。使用的飞书 CLI profile。 |
| `codex_home` | 可选。指定 Codex 会话和配置目录。省略时使用子进程环境中的 `CODEX_HOME` 或 Codex 默认目录。 |
| `codex_socket` | 可选。现有 Codex App Server 的 Unix 套接字路径。设置后优先使用此连接，需要安装 `shared` 扩展。 |
| `codex_args` | 默认 `["app-server", "--listen", "stdio://"]`。有共享 App Server 时可改用 `["app-server", "proxy"]`。连接自定义套接字时，在数组末尾加入 `"--sock"` 和套接字路径。 |
| `new_thread_cwd` | 可选。`/new` 创建会话时使用的工作目录，默认是配置文件所在目录。可填写相对配置文件的路径或绝对路径。目录必须已经存在。示例中的 `"new_thread_cwd": "."` 使用默认位置。 |
| `state_db` | 默认 `.bridge/state.sqlite3`。相对路径以配置文件所在目录为基准。 |
| `timezone` | 可选。默认使用本机时区，也可填写本机支持的 IANA 时区，例如 `Asia/Shanghai`。 |
| `page_size`、`history_page_size` | 每页会话和历史轮次数量，均可设为 1 至 20，默认分别为 10 和 5。 |
| `summary_turns` | 生成摘要时读取的最近轮次，可设为 1 至 50，默认 20。最多取末尾 24,000 个字符。 |
| `request_timeout` | 单次 Codex RPC 的超时秒数，默认 20。 |
| `turn_timeout` | 一轮任务的执行时限，单位为秒。省略或设置为 `null` 时等待该轮完成，填写正数可设上限。 |

## 后台运行与排查

前台验证成功后，可用 systemd 等进程管理器守护 `run`。服务应使用已配置两个 CLI 的系统账号，并能通过 `PATH` 找到它们，或在配置中填写可执行文件的绝对路径。`--config` 使用绝对路径时更方便从不同工作目录启动。同一份本地 SQLite 状态库由一个桥接进程使用。

- **收不到飞书回复**。检查应用版本、机器人可用范围、事件订阅、`owner_open_id` 和 `chat_id`。运行 `lark-cli event status --current` 查看当前应用的事件监听状态。
- **找不到会话或看不到桌面端的运行状态**。先在终端运行 `list`，再核对运行账号、`codex_home` 和 `codex_socket`。
- **`/send` 提示会话被另一个 Codex 进程占用**。优先让两个客户端连接同一个 App Server。也可结束原客户端中的当前任务并退出会话，等该 App Server 释放会话后重试。[会话回收机制](https://learn.chatgpt.com/docs/app-server#unsubscribe-from-a-loaded-thread)

桥接器按飞书消息 ID 去重。消息监听与任务执行相互独立，长任务运行期间可以继续用 `/list` 查看状态。桥接器会拒绝它收到的交互式审批请求，需要手动审批的操作可以在 Codex 客户端发起。服务若在执行中退出，可用 `/history` 检查原会话的进度再重试。历史接口不可用时，桥接器会尝试读取同一会话的本地记录。

## 换机器与发布

在新机器上安装两个 CLI，重新配置飞书应用并登录 Codex，按示例创建本机 `config.json`。如需继续旧会话，通过私有渠道迁移所需的 Codex 会话数据。启动前运行 `doctor` 和终端 `list` 核对。

提交仓库时使用 `config.example.json`。`.gitignore` 已排除默认的本机配置、状态库和日志。飞书 App Secret、Codex 凭据和会话数据留在本机或私有存储中。如需为他人使用或分发项目授予许可，可按你的意愿添加许可证。

## 开发

```bash
python3 -m unittest discover -s tests -v
```

GitHub Actions 使用 Python 3.10 和 3.13，运行测试并检查安装后的命令入口。
