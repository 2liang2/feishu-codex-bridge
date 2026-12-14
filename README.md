# 飞书 Codex 会话桥接

在飞书机器人私聊中查看和操作本机 Codex 会话。桥接器通过飞书 CLI 的 WebSocket 长连接接收事件，调用飞书消息接口发送回复，并通过本机 Codex App Server 读写会话。

## 飞书命令

| 命令 | 行为 |
| --- | --- |
| `/list` 或 `/list 2` | 按最近更新时间列出会话，显示序号、状态、标题、项目、更新时间、模型、思考强度和权限。 |
| `/status 2` | 查看第 2 个会话的运行状态、用时、计划和最近公开进展，不额外调用模型。 |
| `/answer 2` | 打开第 2 个会话当前可回答的问题，按卡片或文字提示提交。 |
| `/history 2` 或 `/history 2 3` | 查看第 2 个会话的对话。第二个数字是历史页码，第 1 页为最新一页。长页自动发送 Markdown 文件。 |
| `/summary 2` | 概括第 2 个会话最近对话的主要内容。 |
| `/side 2 为什么这样设计？` | 基于第 2 个会话的上下文单独提问，原任务继续运行。 |
| `/send 2 先检查测试` | 给第 2 个会话发消息。运行时向当前轮次插话，空闲时开启下一轮。 |
| `/stop 2` | 取消该会话待启动的续聊，并请求中断当前轮次，保留会话和已有历史。 |
| `/new 帮我检查测试` | 在 `new_thread_cwd` 指定的目录创建会话并发送第一条消息。 |
| `/help` | 查看命令和示例。 |

桥接器只处理指定账号的文字私聊和发给该账号的卡片操作。经 `/new`、`/send`、`/side` 或 `/summary` 启动的任务会先发回执，执行结束后引用触发任务的原消息回复结果。序号以机器人最后一次成功发出的 `/list` 为准。每页从 1 重新编号，命令被接收后会固定目标会话。会话列表和历史均支持第 1 至 100 页。

飞书里的 `/list` 优先使用交互卡片，未启用卡片时和 `/help` 一样使用富文本表格。`/list` 的权限列也显示审批策略。App Server 缺少的权限信息可从最近保存的本机会话记录补充，读不到的设置以 `—` 显示。[飞书富文本消息格式](https://open.feishu.cn/document/server-docs/im-v1/message-content-description/create_json?lang=zh-CN)

`/send` 沿用目标会话的模型、思考强度、沙盒和审批策略。已加载的会话使用当前设置，未加载的会话使用 App Server 恢复后的设置。`/new` 使用 App Server 配置的默认模型和思考强度，以完全访问（`danger-full-access`）权限和 `never` 审批策略启动新会话。`never` 关闭 Codex 命令审批提示，外部服务和连接器仍按各自的授权规则处理。[Codex 沙盒与审批](https://learn.chatgpt.com/docs/agent-approvals-security#run-without-approval-prompts)

`/summary` 默认读取最近 20 轮的用户和 Codex 文字，最多取末尾 24,000 个字符。它使用 App Server 的默认模型，在独立的临时只读会话中生成中文 Markdown 摘要。先给出主要结论或当前进展，再按实际内容分节，保留关键技术细节。临时会话不会进入 `codex resume`，摘要可从飞书聊天记录找回。[Codex 临时会话说明](https://learn.chatgpt.com/docs/environments/network-file-systems)

不同会话可以并行执行。同一会话的 `/send` 按桥接器收到命令的顺序提交。前一条启动后，后续消息可直接插话。若上一轮已经结束，桥接器会等它退订后再启动下一轮。

`/stop` 会取消这个会话里尚未交给 Codex 启动的续聊。如果启动请求已经发出，桥接器会等到能确认轮次后再请求中断。停止后仍可发送新的 `/send`。

桌面端发起的轮次在桌面端显示最终结果，飞书会确认插话或中断请求的处理情况。要在飞书实时查看并操作桌面端正在运行的任务，请使用下文的共享 App Server 模式。

## 在飞书回答 Codex 的问题

通过飞书新建或续聊启动的轮次，收到 Codex 的结构化提问时会主动发送「Codex 等你回答」卡片。每题选择一项，或在允许自填时输入最多 1000 字。选项和文字都填了会采用文字。答完所有题后点「提交回答」，答案会送回发问的轮次。点「取消」会跳过这组问题，若要终止任务请用「停止」或 `/stop 序号`。

- **重新打开**　发送 `/list`，在对应会话点「回答」，也可以发送 `/answer 序号`。等待输入且能确认轮次的进度卡也有「回答」。同一问题打开多次只能提交一次。其他端已回答、轮次结束、连接断开或服务重启后，旧卡都不能继续提交。
- **仅在桌面端聊天**　桥接器默认不推送问题，也不代答。共享 App Server 模式下，查询列表和进度只读取状态。主动点「回答」或使用 `/answer 序号` 时，桥接器才会临时连接对应会话，读取该轮次仍待处理的一组问题，处理完即退订。若原客户端不支持重放或问题已过期，请在原客户端查看。向桌面任务插话不会开启自动推送。
- **文字回退**　卡片未启用、过大或发送失败时，机器人会发题目和随机代号。按提示发送 `/answer 问题代号 答案`。选择题填从 1 开始的序号，多题每行一个答案。发送 `/answer 问题代号 /cancel` 可跳过。会话序号只用于打开问题，不能代替问题代号直接提交。
- **适用范围**　同步提问使用 [Codex App Server 的 requestUserInput 请求](https://learn.chatgpt.com/docs/app-server)，异步提问使用 Codex 的结构化答复格式，仅在原轮次运行时可答。普通聊天里的问句仍用 `/send` 续聊。权限审批、已知的连接器授权和标注为敏感输入的问题不生成问答卡。摘要和侧聊不会发起交互式问答。

桥接器只为飞书新建或从未加载状态恢复的会话启用普通模式提问工具，不改全局配置。已加载的会话沿用原有工具设置，是否发起结构化提问由 Codex 决定。问题和答案不写入桥接器的 SQLite 数据库，飞书和 Codex 各自的会话记录仍可能保留内容。请勿通过问答卡提交密码、密钥等敏感信息。

**飞书自测**　发送 `/new 请调用 request_user_input 工具，先让我选择蓝色或绿色，等我回答后只复述我的选择。不要修改文件。` 收到提问后先用 `/list` 重新打开，再任选一张提交。两张卡都应更新为已处理，最终回复应与选择一致。

## 接收 Markdown 回复

`/summary`、`/send`、`/new`、`/side` 和对应的卡片操作都引用原消息或表单回复。默认正文在 4,000 个字符以内时，飞书直接显示 Markdown 富文本。超过 4,000 个字符时，机器人将完整结果作为一份 UTF-8 的 `.md` 文件回复，避免拆开代码块和表格。会话标题和 `/new` 附加的操作提示不计入正文长度。

桥接器直接使用模型输出，不会再调用模型排版。回执、插话和停止确认等短通知继续使用文字或原卡片。富文本或文件发送失败时，桥接器会用普通文字引用回复，必要时分段发送。模型输出中的远程图片不会由桥接器自动下载或上传。

## 查看历史

发送 `/history 序号 [页码]` 或点列表中的「历史」。每页默认 5 轮，按页内时间从早到晚排列。

- 短页直接显示对话。已答复的轮次省略过程说明，尚未答复的轮次显示最近一条进展。
- 默认当页原始对话超过 1,000 个字符，或纯文字回复加上标题和翻页提示后超过此长度时，机器人发送一个 UTF-8 的 `.md` 文件。文件按轮次区分提问和回答，保留代码块、缩进和表格，公开的过程说明集中在文末。多页历史保留翻页卡片。
- 文件发送需要机器人具备 [飞书文件上传权限](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/file/create)（`im:resource:upload` 或 `im:resource`）。桥接器用私有临时目录生成文件，发送后清理。发送失败时显示一条预览，卡片可点「重试发送」。

## 单次侧聊

发送 `/side 序号 问题`，或者在会话列表或进度卡点「侧聊」，输入问题后点「独立提问」。卡片表单最多 1000 个字符，每张表单只能提交一次。表单始终指向打开它的会话，即使后来刷新了列表。

每次提问都会单独调用模型，使用提问时可获取的会话快照。正在执行的步骤可能还没有写入快照。侧聊之间不共享问答，原会话历史和持久会话列表不会增加侧聊记录。问答仍保留在飞书私聊里。要改变主任务的执行方向，请使用 `/send`。`/stop` 只控制主任务。

侧聊需要支持临时分支的 [Codex App Server](https://learn.chatgpt.com/docs/app-server)。桥接器通过 `thread/fork` 创建只读临时分支，禁用沙盒网络、Shell、搜索、子代理和已配置的 MCP 服务，结束后退订分支。无法验证分支来源、临时属性或只读权限时，桥接器取消提问，不会将问题转发给原会话。

**飞书自测**（将 1 换成实际序号，逐条发送）

1. `/list` 选择一个已有对话的会话。选择运行中的会话还可以观察主任务是否继续执行。
2. `/side 1 请以“松树7429”开头，用一句话说明这个会话的目标。` 确认先收到回执，随后收到引用回复。
3. `/history 1` 确认主会话里没有刚才的提问和标记。
4. `/status 1` 查看主任务状态。在返回的卡片上点「侧聊」也可以独立提问。

## 卡片与进度

- `/list` 每页最多 5 个会话。每行都有「历史」「摘要」「侧聊」。空闲会话可「续聊」，只有运行中的会话显示「进度」。翻页会原地更新卡片，文字命令使用最新列表的编号。旧列表仍指向原会话，但不能改动新列表的编号。
- 「新建」和「续聊」会打开最多 1000 字符的输入表单。新建权限与 `/new` 相同。「插话」只发给卡片绑定的运行中轮次，若轮次已切换或结束就取消发送。「停止」需二次确认，只中断卡片对应的轮次。无法确认轮次时不会显示这两个按钮。表单提交与确认操作只能生效一次。
- `/status 序号` 和「进度」显示查询时的状态，点「刷新」重新获取。飞书发起的新轮次还会在原回执卡上自动更新，最后引用命令或表单发送完整回复。执行过程中同一状态的操作变化每 10 秒最多更新一次，计划和公开说明合并约 1 秒，状态变化、手动刷新与最终结果优先。进度卡更新失败不会重跑 Codex。
- 桥接器读取 Codex 已发布的计划、公开进度说明和可识别的操作类型。没有计划时不推测步骤或完成百分比，不转发内部推理、命令参数或终端输出。共享服务器上的其他客户端任务按需读取状态和最近可用的公开记录，可能只能获取运行状态。进度查询不创建模型轮次，点击「摘要」才会运行 `/summary`。
- 卡片只接受原私聊和指定账号的回调。SQLite 保存卡片与会话、轮次、标题和页码的绑定，最多 14 天，不保存表单正文。卡片过期或提示内容已变化时，重新发送 `/list`。

## 快速开始

### 1. 准备本机工具

- 安装 Python 3.10 或以上版本。
- 安装 Codex CLI，并在运行桥接器的系统账号下登录。用 `codex login status` 检查登录状态。[Codex CLI 安装](https://learn.chatgpt.com/docs/cli)
- 安装飞书 CLI，并准备一个飞书自建应用及其机器人。[飞书 CLI 安装](https://open.feishu.cn/document/no_class/mcp-archive/feishu-cli-installation-guide.md)

原有命令验证使用 Codex CLI `0.174.0` 和飞书 CLI `1.0.101`。进度查询还在 Codex CLI `0.177.3` 环境做过共享连接只读验证。换机或升级后可运行 `doctor` 检查连接。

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

**启用交互卡片**（可选）

1. 在飞书开放平台进入应用的「事件与回调 → 回调配置」，选择使用长连接接收回调，添加「卡片回传交互」`card.action.trigger`。它和接收消息的事件分开配置，不需要公网回调地址。
2. 确认机器人具备读取卡片所需的 `im:message:readonly` 和更新已发送卡片的权限（如 `im:message:update`），保存并发布应用版本。参见 [飞书 CLI 卡片回调说明](https://github.com/larksuite/cli/blob/main/skills/lark-im/references/lark-im-card-action-reply.md)。
3. 使用服务运行账号执行 `doctor`。回调预检未通过时继续提供文字和富文本命令。发布后发送 `/list` 可重新检查并自动启用，失败后 30 秒内不重复检查。预检只检查订阅和相关前置条件，实际更新权限可通过列表的「刷新」按钮验证。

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
| `cards_enabled` | 默认 `true`，自动预检卡片回调。设置为 `false` 仅使用文字和富文本，仍支持 `/status`。 |
| `lark_profile` | 可选。使用的飞书 CLI profile。 |
| `codex_home` | 可选。指定 Codex 会话和配置目录。省略时使用子进程环境中的 `CODEX_HOME` 或 Codex 默认目录。 |
| `codex_socket` | 可选。现有 Codex App Server 的 Unix 套接字路径。设置后优先使用此连接，需要安装 `shared` 扩展。 |
| `codex_args` | 默认 `["app-server", "--listen", "stdio://"]`。有共享 App Server 时可改用 `["app-server", "proxy"]`。连接自定义套接字时，在数组末尾加入 `"--sock"` 和套接字路径。 |
| `new_thread_cwd` | 可选。`/new` 创建会话时使用的工作目录，默认是配置文件所在目录。可填写相对配置文件的路径或绝对路径。目录必须已经存在。示例中的 `"new_thread_cwd": "."` 使用默认位置。 |
| `state_db` | 默认 `.bridge/state.sqlite3`。相对路径以配置文件所在目录为基准。 |
| `timezone` | 可选。默认使用本机时区，也可填写本机支持的 IANA 时区，例如 `Asia/Shanghai`。 |
| `page_size`、`history_page_size` | 每页会话和历史轮次数量，均可设为 1 至 20，默认分别为 10 和 5。启用卡片时飞书会话列表使用 `min(page_size, 5)`。 |
| `summary_turns` | 生成摘要时读取的最近轮次，可设为 1 至 50，默认 20。最多取末尾 24,000 个字符。 |
| `history_file_threshold` | 历史每页转文件的字符阈值，默认 1000。 |
| `summary_file_threshold` | 摘要转文件的字符阈值，默认 4000。 |
| `reply_file_threshold` | 续聊、新建会话和侧聊的回复转文件阈值，默认 4000 个字符。 |
| `request_timeout` | 单次 Codex RPC 的超时秒数，默认 20。 |
| `turn_timeout` | 一轮任务的执行时限，单位为秒。省略或设置为 `null` 时等待该轮完成，填写正数可设上限。 |

三项文件阈值可分别设置为 1 至 30,000 的整数。修改服务使用的 `config.json` 后重启生效。即使未超过字符阈值，若富文本或历史卡片编码后超过 30 KiB，桥接器也会改发文件。

## 后台运行与排查

前台验证成功后，可用 systemd 等进程管理器守护 `run`。服务应使用已配置两个 CLI 的系统账号，并能通过 `PATH` 找到它们，或在配置中填写可执行文件的绝对路径。`--config` 使用绝对路径时更方便从不同工作目录启动。同一份本地 SQLite 状态库由一个桥接进程使用。

- **收不到飞书回复**。检查应用版本、机器人可用范围、事件订阅、`owner_open_id` 和 `chat_id`。运行 `lark-cli event status --current` 查看当前应用的事件监听状态。
- **找不到会话或看不到桌面端的运行状态**。先在终端运行 `list`，再核对运行账号、`codex_home` 和 `codex_socket`。
- **`/send` 提示会话被另一个 Codex 进程占用**。优先让两个客户端连接同一个 App Server。也可结束原客户端中的当前任务并退出会话，等该 App Server 释放会话后重试。[会话回收机制](https://learn.chatgpt.com/docs/app-server#unsubscribe-from-a-loaded-thread)

### 回执、去重和历史查询

- 桥接器按飞书消息 ID 去重。文字消息发送失败时，使用相同的幂等键重试一次。结果从富文本或文件回退到文字时，第一段文字沿用原结果的幂等键。启动前的回执两次都未确认时，桥接器不会启动任务，并允许飞书重投同一条消息。若原序号已指向其他会话，桥接器会拒绝执行。飞书不一定会重投，手动重发会产生新的消息 ID。
- 已提交的任务或插话不会因为回复失败而自动重跑。若未收到结果或服务在执行中退出，请先用 `/history` 核对进度。桥接器会拒绝收到的交互式审批请求，需要手动审批的操作可以在 Codex 客户端发起。
- `/history` 在后台查询并发送结果，最多同时处理两条，期间仍可用 `/stop`。共享套接字模式按需另开一条连接读取历史，供 `/history` 和 `/summary` 复用。历史响应超过 16 MiB 时，桥接器会尝试读取经会话 ID 校验的本地记录。如仍无法获取历史，可调小 `history_page_size` 或 `summary_turns`。

## 换机器与发布

在新机器上安装两个 CLI，重新配置飞书应用并登录 Codex，按示例创建本机 `config.json`。如需继续旧会话，通过私有渠道迁移所需的 Codex 会话数据。启动前运行 `doctor` 和终端 `list` 核对。

提交仓库时使用 `config.example.json`。`.gitignore` 已排除默认的本机配置、状态库和日志。飞书 App Secret、Codex 凭据和会话数据留在本机或私有存储中。如需为他人使用或分发项目授予许可，可按你的意愿添加许可证。

## 开发

```bash
python3 -m unittest discover -s tests -v
```

GitHub Actions 使用 Python 3.10 和 3.13，运行测试并检查安装后的命令入口。
