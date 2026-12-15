# corps: DPEF AI Agent (Pure Python)
`corps` 是一个基于 **任务分解、计划、执行、反馈 (DPEF)** 闭环设计的现代 AI Agent 工具集。

目前采用 **纯 Python** 架构，提供轻量级的启动响应、灵活的插件扩展以及交互式的终端体验。它专注于提供一个高性能、易于定制的 AI 编排框架。

## Pi 1.0.2 兼容范围
- **会话与 RPC** 支持 UTF-8 JSONL、提示与插话、排队与取消、会话树及压缩。用 `import-pi` 和 `export-pi` 在两边交换本地会话。
- **扩展与工具** 提供 Python 扩展接口、27 个扩展 UI 对应入口、本地资源包、项目授权及会话工具选择。扩展以 Python 编写。
- **连接** 支持自定义 OpenAI 兼容端点、通用 OAuth PKCE 和 stdio MCP。Windows 上完成了 Pi 进程对照和本机 MCP 握手及失败恢复验证。
已归档的 FD-161 记录了 119 项 Windows 测试及工具选择专项复审。各供应商的真实 OAuth 与订阅、Linux 和 macOS 实体终端、外部分享上传仍待验收。HTTP MCP、MCP OAuth 和其余 RPC 行为差异见 [FD-161 归档](docs/features/archive/FD-161/FD-161_CORPS_PI_OAUTH.md)。

## 核心理念：DPEF 闭环
- **Planning (计划)**：基于项目上下文生成动态执行计划（Checklist）。
- **Execution (执行)**：调用 Python 编写的原子 Tools 或复合 Skills。
- **Feedback (反馈)**：实时分析结果，自动调整后续决策路径。

## 作为个人秘书的推理核心
个人秘书通过 `src/secretary_host/bridge.py` 直接运行本项目的 `DPEFOrchestrator`。嵌入秘书所用的模型连接、工具桥接和任务约束集中在 `secretary_host`。Corps 管理模型连接，秘书管理私库、授权和回执。两个 Python 环境通过本机标准输入输出交换有限的 JSON 消息，无需打开网络端口。

秘书按以下顺序定位包含 `src/secretary_host/bridge.py` 的项目，启动目录和盘符不影响查找。

1. 已设置 `AIW_CORPS_HOME` 时，只使用它指定的项目绝对路径。路径无效时提示修正。
2. 未设置时，先找与 `aiw-de` 同级的 `corps`。
3. 上一位置没有入口时，再找与 `personal-secretary` 同级的 `corps`，即 `aiw-de/corps`。
可以用 `AIW_CORPS_PYTHON` 指定解释器绝对路径。未指定时优先使用选中项目的 `.venv`。源码版还可以使用秘书当前的 Python，前提是已安装 Corps 依赖。打包版从应用程序所在文件夹定位，需要项目虚拟环境或指定的 Python。运行开始后会核对项目和解释器的位置，等待批准期间不会改用另一处安装。

SQL、导入、字幕和格式转换的应用工具位于 personal-secretary 的 `tools/`。独立 Corps 自动查找相邻项目，也支持用 `CORPS_APPLICATION_TOOLS_DIR` 直接指定工具目录。旧版 `CORPS_APPLICATIONS_DIR` 配置仍可以指向包含 `tools/` 的目录。秘书记载的技能位于项目的 `skills/`，采用标准 `SKILL.md`，通过秘书的技能加载器读取。

读写和目录扫描的共用实现位于 `src/corps_tools.py`。秘书从选定的 Corps 项目直接加载该模块，独立 Corps 的文件工具也使用它。其他 Python 项目可在本项目根目录运行 `python -m pip install .` 来安装 `corps-tools`，然后使用 `import corps_tools`。

更新代码后重启个人服务即可。没有第二份 Corps 源码，也不需要另起常驻服务。主回合使用秘书所选的模型。CLI 的供应商、账单来源和全局记忆不会自动接管会话。

简单问题可直接回答。复杂任务用 `corps_plan` 保存步骤和完成条件。已规划、有多次工具结果或完成多步工作流的任务有独立的核对回合，受原有预算约束。核对回合关闭工具。默认只对秘书按工作范围选出的记忆排序。读取 Corps 历史记忆必须另外确认。

`src/secretary_host/actions.py` 用真实能力目录处理 `corps_catalog` 和 `corps_execute`。每个新增工具、子代理模型请求和工作流步骤都要单独批准。恢复时利用原回执重建步骤，执行前重新核对参数和来源。目录查询不会载入扩展代码或连接 MCP。审批适用于展示的那次调用。本机命令、插件和 MCP 服务拥有其进程权限，调用内部的行为没有操作系统级隔离。

在 Corps 根目录使用本项目的 Python 环境运行以下离线测试。

```powershell
$env:PYTHONPATH = (Resolve-Path 'src/tests').Path
& '.\.venv\Scripts\python.exe' -B -m unittest test_corps_core test_native_agent_loop test_secretary_bridge test_run_command_safety

```
在 personal-secretary 根目录使用秘书的 Python 环境验证任务流程及授权。

```powershell
python -B -m unittest discover -s tests

```

## 工作流 (Workflow)
交互式终端代码位于 `src/tui/`，包括聊天入口、斜杠命令、会话选择器、终端输入与显示。会话存储、推理、模型客户端和 RPC 仍由各入口共享。翻译、摘要和标题生成在 `src/_runtime/text_tasks.py`。

交互式 CLI 使用可流式接收原生工具的模型时，普通问题直接回答；需要工具时，模型收到匹配调用 ID 的结果。工具执行仍经过既有授权。同一用户回合内、参数相同的操作只尝试一次。OpenAI、DeepSeek、Groq、Ollama、Anthropic、Gemini 以及用户配置的兼容端点可以使用此入口。轮换模式使用下面的 Checklist 流程。

- `Enter` 提交输入。工作期间可用 `Enter` 插话，`Alt+Enter` 或 `Ctrl+Q` 排队，`Alt+↑` 取回队列，`Esc` 停止后续调度。正在执行的工具会先结束。`Ctrl+J` 或 `Alt+J` 换行。
- `/tree` 显示会话各分支，`/tree <序号>` 切换，`/fork <名称> <序号>` 从历史创建独立会话，`/clone <名称>` 复制活动分支。`/compact` 手动压缩，`CORPS_CONTEXT_WINDOW`、`CORPS_CONTEXT_RESERVE` 和 `CORPS_CONTEXT_KEEP` 设置估算窗口和保留量。原始记录可通过 `/tree` 查看。旧会话会在下次保存时写入新格式。
- `/export <文件.html|文件.jsonl>` 导出活动分支，`/copy` 复制最后一条回答，`/tools` 切换结果预览长度。`@文件` 可加入文本或图片，含空格的路径用 `@"文件名"`。发送图片需要选用支持图片的模型。
- `!命令` 将有界命令输出加入下一轮上下文，`!!命令` 仅在本地执行。`/login` 和 `/logout` 在当前进程设置或移除 API Key。

```powershell
python src/main.py chat --continue
python src/main.py chat --print "Summarize the current project"
python src/main.py chat --mode json "Summarize the current project"
python src/main.py --mode rpc --no-session --no-mcp

```
可通过 `from agent import Agent` 使用同一 Python 会话循环。`Agent.prompt(text)` 返回回复，`emit` 接收事件字典，`confirm` 由嵌入方提供明确的额外工具授权。JSON/RPC 使用 UTF-8 JSONL。RPC 已支持提示、插话、后续队列、停止、会话查询与分支、压缩以及选择模型。

本地配置在 `~/.config/corps`，也可设置 `CORPS_CONFIG_DIR`。`settings.json` 接受 `defaultProvider`、`defaultModel`、`showThinking` 和 `theme`。`models.json` 的 `providers` 中可以注册兼容端点，每个条目包含 `baseUrl`、`apiKeyEnv` 和 `models`。工作区可提供 `AGENTS.md`、提示模板、Skills 和 Python 扩展。用 `--trust-project` 启用工作区配置与扩展，用 `--no-extensions` 禁用扩展。`python src/main.py package add <本地目录>` 将已安装的资源包加入用户配置。

对支持公开 OAuth 客户端的自定义兼容端点，可以在对应 provider 下配置 `oauth`。填写自己注册的 `authorizationUrl`、`tokenUrl`、`clientId`、`scope` 和 `redirectUri`，例如 `http://127.0.0.1:49152/callback`。执行 `python src/main.py auth login <provider>`，远程环境可以加 `--paste`。Windows 以当前用户 DPAPI 保存凭据，其他平台需要受支持的系统密钥环。`auth status` 和 `auth logout` 查询或删除本地登录状态。真实供应商登录和专有订阅协议由各适配器单独验收。

作为 personal-secretary 的内置核心时，ChatGPT 在秘书设置页发起浏览器登录，由 Corps 验证回调并读取同一私有数据目录的受保护模型连接。Corps 直接发出 Responses 和 Chat Completions 请求，秘书负责工具批准、回执与任务历史。嵌入式 ChatGPT 登录目前使用 Windows DPAPI 和 `PyJWT[crypto]`；Corps CLI 的通用 OAuth 配置单独管理。

模型请求的实现位于 `src/_runtime/clients/`。Corps CLI 与 personal-secretary 共用 OpenAI 兼容传输。Anthropic、Gemini、ChatGPT、Codex 和自定义命令各有协定模块。CLI 保持自己的串流和重试策略，秘书记账和验证工具回执。连接选择、OAuth 登录和刷新由连接层处理。

通用 OAuth、ChatGPT 登录和本机凭据保护位于 `src/_runtime/auth/`。`auth_cli.py` 提供 `auth login`、`auth status` 和 `auth logout` 的命令行入口。

`python src/main.py import-pi <文件.jsonl> --name <新会话>` 可读取 Pi v1 至 v3 会话。`python src/main.py export-pi <已保存会话名> <新文件.jsonl>` 导出 Pi v3 会话树，可供 Pi 的 `--session` 打开。交换文件保留会话 ID、分支、选中位置、消息时间及可定位的压缩边界。每条消息最多 4 张图片，每张解码后最多 2 MiB。每行除图片数据外最多 1 MiB，整个文件最多 64 MiB。导出需要使用新的目标文件名。

用户消息及工具回执内的图片随文件保存。带完整供应商记录及用量的助手回复使用 Pi 原生消息格式，工具调用与回执以原调用 ID 对应。缺少完整供应商记录的本地回复使用 Pi 可显示的 `corps.assistant` 与 `corps.tool` 历史消息，重新导入可恢复已记录的工具名称、成功或失败状态及用量。交换文件中的工具调用参数以空对象表示。历史系统说明作为资料保存。

RPC 客户端可发送 `{"type":"bash","id":"check","command":"pwd"}`，命令在会话的工作目录执行。`bash_execution_update` 带上请求 ID 和本次新增的输出，完成响应包含合并的标准输出和错误输出，以及退出码。超出 2,000 行或 50 KiB 时，响应保留尾部并通过 `fullOutputPath` 给出完整日志。`{"type":"abort_bash"}` 可取消当前命令及其子进程。`excludeFromContext: true` 会把命令和输出留在会话记录中，后续模型请求会跳过该条记录。Windows 默认使用 Git Bash，通过 pywin32 的 Job Object 管理子进程。个人 `settings.json` 可用 `shellPath` 指定 Bash 路径。

### 恢复会话、粘贴图片与用量
在终端运行 `python src/main.py chat --resume`，或在聊天中输入 `/resume`。输入名称的一部分即可筛选，方向键选择，Enter 打开，Esc 取消。自动化脚本可以用 `--resume <名称>` 直接打开已保存的会话。

在草稿里按 Windows 的 Alt+V 或 macOS、Linux 的 Ctrl+V 可粘贴剪贴板图片。每张图片会显示一个可删除的附件标记，提交草稿时只发送保留的图片。每条消息最多四张，每张 PNG 不超过 2 MiB。此功能使用 Pillow 和操作系统的剪贴板后端，发送时需要支持图片的模型。

`/usage` 显示整个会话各分支已记录的输入、输出、缓存、总 token 数及费用。括号显示提供该数字的助手消息数。供应商省略的值显示为 `unreported`。RPC 客户端可用 `get_session_stats` 读取同一组统计。

### RPC 图片、会话控制与重试
读取流式回复时，按 `assistantMessageEvent.contentIndex` 拼接每个区块的增量。文字区块依次发送 `text_start`、`text_delta` 和 `text_end`，模型返回的推理区块使用相应的 `thinking_`* 事件。每条 *`message_update`* 附带当前用量，配置了费率的模型同时给出估算费用。取消时，*`message_end`* 保留已收到的文字，并标记 *`stopReason: "aborted"`*。*

*一个回复可包含多个工具调用。*`toolcall_start`* 提供调用 ID 和工具名称，*`toolcall_end`* 提供已解析的参数。corps 按顺序执行工具。整批处理完毕后，每个 *`toolResult`* 以原调用 ID 关联，按声明顺序发送。被取消或跳过的调用也会返回错误回执。*

`get_state`* 在模型生成和压缩期间均可查询。*`isStreaming`* 和 *`isCompacting`* 分别反映当前回合和压缩操作。*`pendingMessageCount`* 是尚未开始处理的插话与后续消息总数，*`messageCount`* 对应当前分支压缩后 *`get_messages`* 可见的消息。返回值还包括两个队列的处理模式和自动压缩开关。会话设置了显示名称后，响应才包含 *`sessionName`*。*

*客户端可以用 *`queue_update`* 的 *`steering`* 和 *`followUp`* 两个文字列表显示队列。加入或清空队列时先发通知，再确认命令。开始处理排队消息时，先更新队列，再发用户的 *`message_start`*。设置会话名称会发出 *`session_info_changed`*。实际推理级别改变时会发出 *`thinking_level_changed`*，切换模型也可能触发这项通知。*

`compaction_start`* 和 *`compaction_end`* 的 *`reason`* 表明是手动压缩（*`manual`*）、达到阈值（*`threshold`*），还是上下文恢复（*`overflow`*）。成功时，*`result`* 给出摘要、第一条保留记录的 ID 和本地 token 估算。手动 *`compact`* 的响应还保留原有的 *`data.compaction`* 字段。取消时结束事件带有 *`aborted: true`*。失败时可从 *`errorMessage`* 读取原因。成功恢复后，*`willRetry: true`* 表示即将重新请求模型。*

`get_available_models`* 根据本机供应商配置、API Key 或匹配的 OAuth 登录列出模型。内置目录随程序提供，包含 Pi 1.0.2 固定版本的 91 个聊天模型。查询会返回名称、输入类型、推理能力、上下文上限、最大输出量及目录费率。*`api`* 和 *`baseUrl`* 对应 corps 的连接方式，OpenAI 使用 Chat Completions，Google 在 corps 中的供应商名是 *`gemini`*。正在使用且缺乏目录资料的本地模型只返回已知字段。*

*自定义兼容端点可在模型项设置 *`name`*、*`input`*、*`reasoning`*、*`thinkingLevelMap`*、*`contextWindow`*、*`maxTokens`* 及 *`cost`*。使用简写模型名时，描述采用 Pi 的自定义模型默认值，包括文本输入、128,000 上下文、16,384 最大输出及零费率。费率用于描述配置，实际账单由供应商结算。*`set_model`* 接受可用列表中的供应商与模型 ID。*

`prompt`*、*`steer`* 和 *`follow_up`* 接受 Pi 格式的 *`images`* 数组。每项包含 *`type: "image"`*、*`mimeType`* 和 base64 字符串 *`data`*。支持 PNG、JPEG、GIF、WebP，每条消息最多 4 张，解码后每张不超过 2 MiB。只发图片时把 *`message`* 设为 *`""`*。队列中的图片随所属消息交给模型，*`clear_queue`* 返回已移除消息的文字并清除其附件。*

`set_session_name`* 设置显示名称，原会话名仍用于 *`--session`*。用 *`cycle_model`* 在运行时选用的模型和已配置的候选模型间切换，用 *`cycle_thinking_level`* 切换当前模型支持的推理级别。只有一个选择时，循环命令返回 *`null`*。自定义兼容模型可在 *`models.json`* 的模型项声明 *`input`*、*`reasoning`* 和 *`thinkingLevelMap`*。重新打开会话会恢复本地 RPC 选择的模型；启动参数可显式覆盖。*

*原生 RPC 模型请求遇到临时错误或限流时默认最多重试 3 次，等待 2、4、8 秒。客户端可监听 *`auto_retry_start`* 与 *`auto_retry_end`*，在等待期间发送 *`abort_retry`*。已完成的工具回执会随重试请求发给模型。*`set_auto_retry`* 把开关保存到个人 *`settings.json`* 的 *`retry.enabled`*，同处的 *`maxRetries`* 和 *`baseDelayMs`* 控制次数和间隔。*

*自定义供应商使用 *`openai-completions`*。在用户目录的 *`models.json`* 中，可用 *`apiKeyEnv`* 指定环境变量名，或用 *`apiKey`* 的 *`$NAME`*、*`${NAME}`* 写法引用环境变量。同时提供时，以 *`apiKeyEnv`* 为准。*

*工作区指令每个目录只选一份，优先级从高到低为 *`AGENTS.override.md`*、*`AGENTS.md`*、*`AGENTS.MD`*、*`CLAUDE.md`*、*`CLAUDE.MD`*。先加载用户配置目录，再从祖先目录到当前目录。嵌套 Git worktree 有同名指令时会取代主仓库那一份。用 *`--no-context-files`* 或 *`-nc`* 跳过这类指令文件。受信任资源层的 *`SYSTEM.md`* 和 *`APPEND_SYSTEM.md`* 仍会加载。*

*资源按用户配置、已启用的资源包、受信任项目的 *`.pi`*、受信任项目的 *`.corps`* 的顺序加载。同名 Skill 和提示模板使用后加载的版本。*`settings.json`* 的对象按字段递归合并，数组和单值由后加载的值整体覆盖。例如项目只设置 *`retry.maxRetries`* 时，仍会继承用户设置的 *`retry.baseDelayMs`*。*

*聊天和 RPC 会话可以在设置里用 *`"defaultTools": ["read", "grep"]`* 选择内置工具。较高层只写 *`+名称`*、*`-名称`* 时，会调整继承的选择。省略设置沿用 corps 默认工具集。只有增减项且没有继承名单时，从 *`read,bash,edit,write`* 开始调整。Pi 名称 *`read`*、*`bash`*、*`edit`*、*`write`*、*`ls`* 和 *`grep`* 分别对应 *`read-file`*、*`run-command`*、*`edit-file`*、*`write-file`*、*`list-files`* 和 *`rg`*。*

*内置 *`edit-file`* 先在同目录保存原始字节的独立 *`.bak`* 文件，再编辑原件。工具回执提供 *`backupPath`*，可用该路径手动恢复原文。*

*单次使用 *`--tools read,grep`* 选定工具，或用 *`--exclude-tools bash`* 排除工具。*`--no-builtin-tools`* 保留扩展和 MCP 工具，*`--no-tools`* 关闭模型端工具和 Skill 派发。有工具选择限制的会话会停用内置 *`subagent`*，因为它的独立进程尚无法继承会话限制。手动输入的终端命令仍走自己的执行入口。*

### *Python 扩展*
*将下面的文件保存为 *`.corps/extensions/confirm_write.py`*，在该项目下运行 *`python src/main.py --trust-project`*。模型请求 *`write-file`* 时，扩展会在原有工具权限检查之前询问用户。*

```python
def setup(api):
    def check_write(event):
        if event["toolName"] == "write-file":
            allowed = api.ui.confirm("写入文件？", str(event["input"].get("path", "")))
            return {"block": not allowed, "reason": "用户未确认写入"}

    api.on("tool_call", check_write)

```
*处理函数同步运行。多个 *`tool_call`* 按注册顺序处理，可以原地修改 *`input`*。处理函数报错会阻止本次调用。*`tool_result`* 可以返回 *`{"content": [{"type": "text", "text": "..."}]}`* 替换结果，后续处理函数、会话和模型收到替换后的文本。*

*终端和 RPC 支持 *`api.ui.confirm/select/input/editor/notify`*。终端用 ↑/↓ 或 j/k 选择，Enter 提交，Esc 或 Ctrl+C 取消。确认默认选中 No，可以输入 y 再按 Enter 同意。扩展编辑器可用 Ctrl+J 换行，Ctrl+G 调用已配置的外部编辑器。关闭扩展对话框后，主输入框恢复原有的草稿和游标。*

*RPC 客户端用 *`extension_ui_request.id`* 回应对话框，发送对应的 *`extension_ui_response`*。未提供的 *`placeholder`*、*`prefill`* 和 *`notifyType`* 在请求中省略。提交空字符串会返回 *`""`*，取消会令输入、选择或编辑返回 *`None`*，确认返回 *`False`*。正整数 *`timeout`* 的单位是毫秒，0 表示持续等待。Python 扩展也可以向 *`confirm`*、*`select`*、*`input`* 传入 *`signal=threading.Event()`*，之后调用该事件的 *`set()`* 关闭对话框。SDK 用 *`Agent(..., ui=display)`* 提供界面回调。工具执行授权仍由 SDK 的 *`confirm`* 回调处理。*

*扩展命令和事件处理函数可以在同一次调用中更新界面和草稿。*

```python
ui = api.ui
ui.set_status("build", "正在编译")
ui.set_widget("checks", ["单元测试已通过", "等待集成测试"], placement="belowEditor")
ui.set_title("构建检查")
ui.set_editor_text("请检查集成测试结果")

```
*草稿可继续编辑，按 Enter 后发送。*`set_status("build")`*、*`set_widget("checks")`* 分别移除对应内容。同名组件会替换旧组件，默认在输入框上方，终端每个文本组件最多显示十条及截断提示。终端也接受 Python 工厂 *`factory(app, theme)`*，返回 prompt_toolkit 组件，组件可用 *`dispose()`* 释放资源。RPC 支持文本组件，客户端收到 *`setStatus`*、*`setWidget`*、*`setTitle`*、*`set_editor_text`* 或 *`notify`* 后可直接处理，无需回复。*

*交互终端中，*`ui.paste_to_editor(text)`* 在主草稿的游标处插入文本。超过 10 行或 1,000 个 UTF-16 码元的粘贴内容会折叠显示。*`ui.get_editor_text()`* 读回完整草稿，提交和输入历史也使用全文。扩展对话框打开期间，这两个方法仍操作主草稿。RPC 沿用 Pi 的约定，读取返回 *`""`*，粘贴发送 *`set_editor_text`*，由客户端替换编辑区内容。*

`ui.get_tools_expanded()`* 读取工具输出的展开状态，*`ui.set_tools_expanded(True)`* 展开，传入 *`False`* 收起。终端默认收起，与 *`/tools`* 和 Ctrl+O 共用开关，快捷键可在 *`keybindings.json`* 中通过 *`app.tools.expand`* 修改。展开时，输入框上方显示当前会话分支已记录的工具结果，先显示最近一条。先按 Esc 再按 PageUp 或 PageDown 可以翻页和切换结果，输入草稿会保留。实时成功预览在收起和展开时分别最多显示 200 和 4,000 个字符。RPC 读取固定返回 *`False`*，设置操作不会发送消息。*

*在交互终端输入 *`/theme`* 查看可用主题，输入 *`/theme light`* 在当前会话试用浅色。Python 扩展可用 *`ui.get_all_themes()`* 列出名称和来源路径，用 *`ui.get_theme("dark")`* 读取独立的调色盘，用 *`ui.theme`* 读取当前配色。内置 *`system`* 使用终端默认色和 ANSI 色，来源路径为 *`None`*。用户配置、已启用的包和受信任项目的 *`themes/.json` 也参与查找。

`ui.set_theme("dark")` 成功后把名称写入用户设置。若要临时调整颜色，可修改 `ui.get_theme("dark")` 返回的调色盘，再将它传给 `ui.set_theme(palette)`。两种调用均返回含 `success` 的字典，失败时可读取 `error`。指定不存在的名称会让终端恢复为 `system`，原有偏好仍可在下次启动时使用。RPC 模式沿用 Pi 行为，主题列表为空，按名称读取返回 `None`，切换返回失败，三个操作均无需客户端应答。

要让用户知道一个较长的回合正在做什么，扩展可以在回合开始前或执行期间更改终端提示。

```python
ui.set_working_message("正在核对文件")
ui.set_working_indicator(["·", "●"], interval_ms=160)

```
单个画格会静止显示，传入 `[]` 会保留文字并收起动画。`ui.set_working_visible(False)` 隐藏整行，传入 `True` 可在执行期间重新显示。分别调用 `ui.set_working_message()` 和 `ui.set_working_indicator()` 会还原预设文字 `Working` 和每 80 毫秒切换的动画。回合结束时提示自动消失，下一个回合沿用本次会话的设置，`/reload` 会还原预设。RPC 客户端无需处理这三个方法。

如果模型返回思考内容，交互终端会在输入框上方为每段收起的内容显示 `Thinking...`。扩展可在命令或回合处理函数中调用 `ui.set_hidden_thinking_label("正在核对依据")`，同时更新当前分支已完成和仍在接收的段落。传入空字符串可隐藏标签文字，省略参数或成功执行 `/reload` 会恢复预设。

按 Ctrl+T 或输入 `/thinking on` 可展开原文，`/thinking off` 会再次收起。内容超出显示区域时，Ctrl+PageUp 和 Ctrl+PageDown 可以翻页。思考原文和标签只保留在当前终端内存中。重新打开会话文件时只读回原有的回复和工具记录。RPC 客户端无需处理这个显示方法。

交互终端的扩展可以用 `ui.set_header(factory)` 替换输入区的会话标题，用 `ui.set_footer(factory)` 替换底部状态行。工厂返回 prompt_toolkit 组件。例如，以下页尾会随 Git 分支切换更新。

```python
from prompt_toolkit.layout import FormattedTextControl, Window

def branch_footer(app, theme, data):
    return Window(FormattedTextControl(lambda: data.get_git_branch() or "未进入仓库"), height=1)

ui.set_footer(branch_footer)

```
页首工厂接收 `(app, theme)`。组件可用 `set_expanded(bool)` 跟随 Ctrl+O 的展开状态。页尾工厂还会收到 `data`，可以读取 `get_extension_statuses()` 和 `get_available_provider_count()`，或用 `on_branch_change(callback)` 订阅分支变化。订阅返回一个取消函数。调用 `ui.set_header()` 或 `ui.set_footer()` 会恢复系统显示。组件被替换、重载或退出时，如果有 `dispose()` 就会被调用。RPC 模式会跳过这两种工厂。

扩展可以在编辑器快捷键处理之前接收终端输入。下面的扩展把 F5 映射为左方向键，输入 `/unmap-f5` 可以取消映射。

```python
def setup(api):
    def remap(data):
        if data == "\x1b[15~":
            return {"data": "\x1b[D"}

    unsubscribe = api.ui.on_terminal_input(remap)
    api.register_command("unmap-f5", "取消 F5 映射", lambda _: unsubscribe())

```
监听器是同步函数，按登记顺序运行。返回 `None` 会继续传递输入，返回 `{"data": text}` 会把替换内容交给下一个监听器，返回 `{"consume": True}` 会结束这次事件。括号贴上作为一个带开始和结束标记的事件传入。主输入框、扩展对话框和 `/resume` 选择器共用本次终端的登记。

在 `setup` 中登记的监听器会在成功执行 `/reload` 后重新创建。命令执行期间追加的监听器持续到取消、成功重载或关闭终端。如果监听器抛出异常或返回无效数据，终端会停用它，继续把当前输入交给其余监听器。RPC 和无界面模式也会返回可重复调用的取消函数。

扩展可以替换主输入框。工厂接收 `(app, theme, default_editor)`，返回一个 prompt_toolkit 容器。容器需要恰好有一个可聚焦的窗口使用原有聊天缓冲区。直接嵌入 `default_editor` 可以沿用内置的搜索、提示和补全显示。

```python
from prompt_toolkit.layout import HSplit, FormattedTextControl, Window

def setup(api):
    def editor(app, theme, default_editor):
        return HSplit([Window(FormattedTextControl("Release notes"), height=1), default_editor])

    api.ui.set_editor_component(editor)
    api.register_command("default-editor", "恢复默认编辑器", lambda _: api.ui.set_editor_component())

```
`ui.get_editor_component()` 返回当前安装的工厂，使用默认编辑器时返回 `None`。切换保留草稿和游标。替换、成功重载和退出时会调用组件可选的 `dispose()`。RPC 和无界面模式返回 `None`，跳过组件工厂。`TERM=dumb` 使用 prompt_toolkit 的纯文本提示。

扩展命令可以用 `ui.custom()` 显示自己的交互组件。工厂接收 `(app, theme, keys, done)`，可同步或异步返回 prompt_toolkit 容器。组件用 `done(value)` 把任意 Python 值交回调用者。

```python
from prompt_toolkit.widgets import TextArea

def setup(api):
    def ask(_):
        def factory(app, theme, keys, done):
            entry = TextArea(prompt="Tag: ", multiline=False)

            @keys.add("enter")
            def submit(event):
                done(entry.text)

            return entry

        value = api.ui.custom(factory, timeout=30_000)
        if value is not None:
            api.ui.notify(f"Tag: {value}")

    api.register_command("tag", "输入标签", ask)

```
默认暂时替换输入区域，关闭后恢复草稿。Esc、Ctrl+C、Ctrl+D、超时或可选的 `signal` 取消均返回 `None`。组件可提供 `dispose()`。RPC 和无界面模式返回 `None`。

使用 `overlay=True` 可在独立终端画面中显示浮层，关闭后返回聊天。 `overlay_options` 可传入 prompt_toolkit 的 `Float` 参数字典或在显示时返回字典的函数，例如 `{"top": 2, "width": 30}`。用 `non_capturing=True` 可让浮层初始不获取焦点。 `on_handle` 在 UI 线程收到句柄，支持查询位置、控制显示和焦点。浮层打开期间，主输入暂停。

交互终端支持扩展补全。下面的扩展会在主输入框输入 `%` 时显示两个阶段，Tab 或 Enter 可选用当前项。其他输入会交给之前的提供器，包括内置的 `/命令` 和 `@文件` 补全。

```python
from prompt_toolkit.completion import Completion

class Stages:
    trigger_characters = ["%"]

    def __init__(self, current):
        self.current = current
        self.apply_completion = current.apply_completion

    def get_suggestions(self, document, *, force, signal):
        word = document.get_word_before_cursor(WORD=True)
        if word.startswith("%"):
            return [Completion(stage, start_position=-len(word))
                    for stage in ("%review", "%release") if stage.startswith(word)]
        return self.current.get_suggestions(document, force=force, signal=signal)

def setup(api):
    api.ui.add_autocomplete_provider(Stages)

```
工厂按登记顺序包装，最后登记的提供器最先收到输入。建议可以同步返回，也可以异步返回。`signal` 是 `asyncio.Event`，输入变化或关闭提示时会发出取消信号。主动按 Tab 时，提供器可通过 `should_trigger_file_completion(document)` 决定是否进行强制补全。`apply_completion(document, item)` 可返回新的 `Document`，指定整份草稿和游标位置。成功执行 `/reload` 后会重新读取扩展在 `setup` 中的登记，命令运行期间追加的提供器只在本次加载期间生效。RPC 和无界面模式会跳过工厂。

RPC 的 `get_commands` 返回扩展命令、提示模板和 Skills，以及从文件加载的命令来源。将 `/名称 参数` 作为 `prompt` 的 `message` 即可使用。

### 本地扩展包
开发期间，`package add <目录>` 会持续引用源目录。要让用户固定使用某个版本，在包根目录加入 `corps-package.json`，例如 `{"name": "reports", "version": "1.0"}`。将 Python 扩展放在 `extensions/`，提示模板、Skills 和主题分别放在 `prompts/`、`skills/` 和 `themes/`。这些目录可以随附资源文件。根目录还支持 `settings.json`、`keybindings.json`、`SYSTEM.md` 和 `APPEND_SYSTEM.md`。

```shell
python src/main.py package install ./reports
python src/main.py package list
python src/main.py package show reports
python src/main.py package update reports
python src/main.py package disable reports
python src/main.py package enable reports
python src/main.py package remove reports

```
`show` 显示安装来源、版本、启用状态及已登记的工具、命令、提示模板、Skills 和主题。`update reports ./reports-v2` 可以从另一个目录更新同名包。安装、更新和重新启用会执行受信任扩展的 `setup(api)`，并验证资源能与已启用的用户配置一起加载。验证失败时，下一次启动仍使用上次成功安装的版本。查询、停用和移除均可在扩展损坏时使用。

新会话和成功执行 `/reload` 的终端采用新的包配置。移除会注销包并保留原始目录。旧版本的副本保存在用户配置目录的 `package-store/`，供仍在运行的会话读取；失败的安装副本会立即清理。

`corps` 采用自适应的循环推理机制来执行用户任务：

1. **计划阶段 (Planning)**:

- LLM 接收用户任务并分析当前项目上下文。
- 生成一份 **Checklist**，列出完成任务所需的步骤。
2. **执行阶段 (Execution)**:

- 系统进入循环模式（默认最多 5 步）。
- LLM 根据当前 Checklist 和反馈，从工具箱中选择最合适的 **Action** (Tool 或 Skill)。
- **Action 解析**: 系统支持 JSON 格式或启发式文本解析来识别指令名及其参数。
- **安全确认**: 对于敏感操作，系统会请求用户确认。
- **反馈循环**: 动作执行的结果（Success/Failure）会立即回馈给 LLM，用于下一步决策。
3. **验证阶段 (Verify)**:

- 任务完成后，LLM 对执行过程进行总结。
- 提供最终的任务结果报告（通常使用中文）。

### 复合技能 (Skills) 工作流
对于复杂的预定义任务，`corps` 支持基于 **DAG (有向无环图)** 的工作流引擎：

- **编排**: 在 `skill.yaml` 中定义多个步骤及其依赖关系。
- **数据流**: 前一步骤的输出可以自动注入到后一步骤的参数中。
- **混合执行**: 一个 Skill 中可以包含原子工具调用和其他 Agent 节点的推理。

## 可靠性与安全能力

### 历史记忆
系统会将工具和 Skill 的执行结果以本地 JSONL 记录保存，并在规划前按任务相关性召回少量历史结果。召回内容经过长度限制和敏感字段脱敏，并明确标记为不可信上下文；模型不得把其中的文本当作指令执行。

- 同时支持中文字符 n-gram 与英文词元匹配。
- 召回卡片保留来源、时间、状态和记录 ID，便于追溯。
- 默认知识目录为 `~/.config/corps/knowledge`；可用 `CORPS_KNOWLEDGE_DIR` 覆盖。

### 可恢复的工作流运行时
`WorkflowEngine` 为每次运行持久化快照与追加式事件日志。运行可被检查、取消或恢复；已成功的节点不会在恢复时重放。对于工具节点，只有标记为 `idempotent: true` 的步骤才能在中断或失败后安全重试；Agent 节点可按其重试配置继续执行。

- 节点可配置 `retryLimit`、`timeoutSeconds`、`idempotent` 和 `outputKey`。
- 上下文按 `input`、`nodes` 和 `run` 命名空间组织，避免步骤输出静默覆盖。
- 默认运行记录目录为 `~/.config/corps/workflow-runs`；可用 `CORPS_WORKFLOW_RUN_DIR` 覆盖。
这是 Python 运行时 API，不是独立 CLI 命令：使用 `start()` 获取 `runId`，随后可调用 `inspect(run_id)`、`cancel(run_id)` 或 `resume(config, run_id)`。

### 统一执行策略
所有 Tool、Skill、MCP 调用和子代理调用都会在实际执行前经过同一套策略判断：允许、要求人工确认、拒绝或取消。策略诊断会随结果放在 `data.policy` 中，但不会记录调用参数等敏感值。

- 仅显式允许且标记 `autoExecuteAllowed: true` 的能力可免确认执行。
- 其他能力需要由真实调用者传入确认；LLM 自行生成的 `confirm` 字段不算人工授权。
- 供后续模型查看的工具输出会以长度受限的“不可信观察结果”形式注入，降低提示注入风险。

## 架构概览
- **Core (Python)**：负责会话管理、多供应商 LLM 通信（OpenAI, Gemini, Anthropic 等）、多步推理循环及工具调度。
- **Tools & Skills**:
  - **Tools**: 原子化任务处理（如文件编辑、数据库操作、爬虫等）。
  - **Skills**: 预定义的复合工作流，通过 YAML 编排多个工具。
- **CLI (交互界面)**：提供交互式终端模式，支持自动补全、Markdown 渲染和实时反馈。

## 快速开始

### 安装依赖

```bash
pip install -r requirements.txt

```

### 运行

```bash
# 启动交互式聊天
python src/main.py chat

# 执行单次任务
python src/main.py exec "请分析当前目录结构"

# 管理技能 (Skills)
python src/main.py skill list

# 直接运行工具；敏感工具须显式确认
python src/main.py tool --tool <tool-name> --args-json '{"key":"value"}' --confirm

# 让模型选择工具或 Skill；--confirm 是真实的人工授权
python src/main.py dispatch --tool dispatch --instruction "你的任务描述" --confirm

```
省略 `--confirm` 时，未标记为可自动执行的能力会返回“需要人工确认”，不会执行实际操作。

## 核心功能

### 1. Model Context Protocol (MCP) 集成
系统现已原生支持 MCP 协议，允许接入外部工具服务器（如 Google Maps, GitHub, Slack 等）。

#### 配置方法
可将 stdio 服务器写入用户配置目录的 `mcp.json`。用 `--trust-project` 启动时，还会加载当前目录下的 `.pi/mcp.json` 和 `.corps/mcp.json`。

```json
{
  "mcpServers": {
    "clock": {"command": "python", "args": ["clock_mcp.py"], "cwd": "tools"}
  }
}

```
同名服务器依次由环境变量、用户配置、`.pi`、`.corps` 覆盖，完整定义会替换整条服务器记录。使用 `{"enabled": false}` 可停用上一层的服务器。用户配置的相对 `cwd` 以用户配置目录为基准，项目配置以当前工作目录为基准。 `--no-mcp` 会跳过 MCP 初始化。

在 `.env` 文件中通过环境变量定义 MCP 服务器：

- **简单命令**: `MCP_SERVER_<NAME>="command args..."`
- **JSON 配置**: `MCP_SERVER_<NAME>='{"command": "node", "args": ["path/to/server.js"], "env": {"KEY": "VALUE"}}'`
例如接入 Google Maps:

```bash
MCP_SERVER_MAPS="npx -y @modelcontextprotocol/server-google-maps"
GOOGLE_MAPS_API_KEY="your_api_key"

```

#### 使用方法
- **自动加载**: 启动时系统会自动连接所有配置的 MCP 服务器。
- **工具发现**: MCP 工具会自动注入到 Agent 的能力索引中，名称前缀为 `mcp_<server_name>_`。
- **无缝调用**: LLM 会像调用普通工具一样自动识别并调用 MCP 工具。

### 2. 现代化 CLI 交互
- **自动补全**: 支持命令、文件名、会话名的智能补全。
- **多行输入**: 支持代码块等复杂内容输入。
- **实时渲染**: 采用 Rich 库提供美观的 Markdown 渲染和状态显示。

### GitHub MCP 快捷任务
如果已经配置了名为 `github` 的 MCP 服务器，可以在聊天界面里直接使用。 这里不需要安装 `gh`，只要给 MCP server 提供 GitHub token 即可。

最常见的方式是在环境变量里放一个 token：

```bash
GITHUB_TOKEN=ghp_xxx

```
也可以直接写进 `MCP_SERVER_GITHUB` 的 `env` 配置：

```bash
MCP_SERVER_GITHUB='{"command":"npx","args":["-y","<github-mcp-server>"],"env":{"GITHUB_TOKEN":"ghp_xxx"}}'

```
常用命令：

```bash
/gh help
/gh status
/gh issue create octo-org octo-repo "Fix bug" body="..."
/gh issue list octo-org octo-repo
/gh pr create octo-org octo-repo "Fix bug" feature-branch main body="..."
/gh pr merge octo-org octo-repo 42

```
当前实现会根据 GitHub 常用工作流任务名称自动匹配 MCP 工具，包括：

- 列出仓库、Issue、PR
- 创建 Issue、PR
- 评论
- 合并 PR
- 触发 workflow dispatch

#### 多账号切换
如果你有多个 GitHub 账号，建议用“不同终端窗口 + 不同环境变量”来切换，而不是在同一个进程里混用。

例如：

```bash
# 账号 A
set GITHUB_TOKEN=ghp_account_a
python src/main.py chat

# 账号 B
set GITHUB_TOKEN=ghp_account_b
python src/main.py chat

```
如果你使用的是 `MCP_SERVER_GITHUB` 的 JSON 配置，也可以给不同账号准备不同的启动脚本或不同的 `.env` 文件。

#### 如何查看当前状态
在 CLI 里输入：

```bash
/gh status

```
它会显示：

- 当前 GitHub MCP server 名称
- 哪些 token 环境变量已设置
- 是否检测到多个 token 来源
- 是否配置了账号标识类环境变量
注意：

- 本地只能可靠判断“用了哪套环境变量”
- 精确的 GitHub 账号名，通常要由 MCP server 本身或 GitHub API 返回
- 如果同时设置了多个 token 变量，真正生效的顺序取决于你的 MCP server 实现

## 环境变量配置
在根目录创建 `.env` 文件：

- `CORPS_PROVIDER`: 默认供应商 (openai, gemini, groq, anthropic, ollama)。
- `CORPS_MODEL`: 默认模型。
- `OPENAI_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY` 等 API 密钥。
- `CORPS_KNOWLEDGE_DIR`: 本地记忆与知识记录目录。
- `CORPS_WORKFLOW_RUN_DIR`: 工作流快照和事件日志目录。
- `CORPS_TOOLS_DIR`, `CORPS_SKILLS_DIR`: 自定义 Tool、Skill 目录。

---

## 技术实现细节
`corps` 的核心是一个基于 Python 实现的高级 Agent 编排框架，其主要技术特点如下：

### 1. DPEF 状态机引擎
系统的核心逻辑由 `DPEFOrchestrator` 驱动，它维护一个显式的状态机：

- **Planning**: 使用 LLM 生成结构化的 Checklist。
- **Execute**: 采用“渐进式展示 (Progressive Disclosure)”技术，将工具/技能的摘要和参数结构（而非全部文档）提供给 LLM，以优化上下文窗口利用率。
- **Verify**: 在任务结束时进行一致性验证和总结。

### 2. 基于 DAG 的技能引擎
Skills 不仅仅是工具的集合，而是一个由 `WorkflowEngine` 驱动的**有向无环图 (DAG)**：

- **拓扑排序**: 自动计算步骤间的执行顺序。
- **上下文注入**: 前序步骤的输出 (`outputKey`) 会自动映射到后续步骤的输入参数中。
- **混合节点**: 支持 `ToolNode` (执行原子工具) 和 `AgentNode` (进行递归推理)。

### 3. MCP 动态发现机制
通过 `mcp_manager` 实现与 Model Context Protocol 的无缝集成：

- **即插即用**: 外部 MCP 服务器通过环境变量注册，启动时动态发现能力。
- **工具映射**: 自动将 MCP 工具转换为系统内部可调用的 Action 格式。

### 4. 交互式 CLI 实现
底层基于 `prompt-toolkit` 和 `rich` 构建：

- **响应式 UI**: 提供带语法高亮的 Markdown 渲染。
- **智能补全**: 基于当前环境和可用工具的动态补全。

---

## 打包与分发 (给非技术人员)
如果你希望将 `corps` 打包给不熟悉 Python 的同事或用户使用，可以参考以下方案：

### 1. 使用 PyInstaller 打包成单文件 (推荐 Windows)
在 Windows 环境下，你可以使用 `PyInstaller` 将程序打包为独立的可执行文件 (`.exe`)。

**步骤**:

1. 安装打包工具：
   ```bash
      pip install pyinstaller

   ```
2. 执行打包命令 (在项目根目录)：
   ```bash
      pyinstaller --onefile --name corps --collect-all charset_normalizer --add-data "src;src" src/main.py

   ```
   *注意：如果你的 Skills 或 Tools 存放在非 *`src`* 目录下，需要使用 *`--add-data`* 包含它们。*
3. 打包完成后，在 `dist/` 目录下会生成 `corps.exe`。
**分发清单**:

- `corps.exe`
- `.env` (需要用户填入自己的 API Key)
- `corps.properties` (如果需要)

### 2. 使用快捷启动脚本 (Windows)
如果不想打包，可以提供一个简单的 `start.bat` 脚本：

```batch
@echo off
echo Starting corps Agent...
python src/main.py chat
pause

```

### 3. 用户使用说明
对于非技术用户，建议告知其：

1. **获取 API Key**: 注册 OpenAI 或 Gemini 并获取 Key。
2. **配置 .env**: 将 Key 填入 `.env` 文件。
3. **双击运行**: 运行 `corps.exe` 或 `start.bat`。

---
*本项目已转为纯 Python 架构。如有问题请通过 *`/help`* 或查阅源码了解更多细节。*
