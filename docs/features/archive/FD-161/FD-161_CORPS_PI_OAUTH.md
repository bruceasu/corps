# FD-161: corps 补齐 pi 的 OAuth、包生态与协议兼容

**Status:** Closed
**Revision:** 29
**Priority:** Medium
**Evidence policy:** Markdown
**Review policy:** Independent

## Problem

FD-160 交付 Python 原生的交互、会话、上下文、基本扩展与程序接口。完整移植还包括语言生态互操作、供应商账号与部分终端能力。

## Work items

- [ ] 1.1 使用纯 Python 实现与 Pi 等效的扩展生命周期、扩展 UI、包清单、来源、安装/更新及项目授权。以 Python 扩展和实际行为验收。
- [ ] 1.2 逐供应商校验 API Key、OAuth 登录、凭据安全持久化、刷新、订阅模型与高级功能。为每个已验证适配器保留协议和真实账户证据。
- [ ] 1.3 把剩余 RPC 命令、完整事件次序、扩展 UI 与会话 JSONL 格式做成兼容测试。继续等价覆盖会话选择器、剪贴板图片、异步键位、外部编辑器、使用量与费用和分享入口。上传使用显式审核及授权。
- [ ] 1.4 对工作区指令、资源层、模型和 MCP 配置、内置工具及 Windows/Linux/macOS 做上游行为对照。覆盖主路径和失败恢复。

## 收尾验收

FD-161 按用户确认归档为 Closed。保留已验证的 Python 核心交付、Windows 测试和工具选择专项复审。原工作项的复选框保留完整范围的验收状态，尚未覆盖的行为在后续按证据验收。

核心交付以 Python CLI 的日常使用、Pi 1.0.2 行为对照及独立复审为准。需要外部服务或设备的验收单列，完成状态按实测证据更新。

| 验收项 | 通过条件 | 当前状态 |
| --- | --- | --- |
| 扩展和资源 | Python 扩展可安装、更新、回退并重载。覆盖项目授权，核对 27 个扩展 UI 方法的主要行为。 | Windows 现有扩展和资源回归通过。 |
| RPC 和会话交换 | 同一客户端驱动两套本地进程，核对核心命令、事件顺序、会话恢复和 JSONL 交换。 | Windows 现有进程对照通过。剩余行为见 1.3。 |
| 配置和内置工具 | 核对指令、资源、模型和工具选择，验证有效覆盖、禁用和异常配置回退。 | 本轮工具选择与派发控制已通过专项独立复审。 |
| MCP | 本机 stdio 服务可握手、列出工具、调用并在启动失败后恢复。 | Windows 本机通过。HTTP 和 OAuth 仍待后续对照。 |
| 独立复审 | 审查核心变更及其验收证据，修正阻塞问题。 | 核心验收结束后执行。 |

| 依赖外部条件的项目 | 所需条件 |
| --- | --- |
| 真实供应商认证和订阅 | 各服务的测试账号、订阅权限和真实刷新验收授权 |
| 跨平台终端 | Linux、macOS 及相应实体终端，用于剪贴板和键盘行为验收 |
| 分享上传 | 测试接收端与单独的上传授权 |

## Verification

- Revision 28 在 Windows 以 Pi 1.0.2 的 npm 锁文件和通过 SHA-256 校验的模型目录执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages test_github_mcp`，119 项全部通过。真实 CLI 对照以 `--tools read` 覆盖读取、工具回执、重试及取消。Python 用例覆盖分层修改、排除、停用、重载及受限会话拦截子派发。六个变更的 Python 文件通过内存编译。
- Revision 28 独立复审发现内置 `subagent` 子进程不继承工具选择。修复后在有工具选择限制的会话中停用该入口，复查了候选、实际派发和 Skill 调用三处。专项复审通过。corps 重载会立即应用新的工具名单。 [复审记录](reviews/tool-selection.md)
- Revision 27 在 Pi 1.0.2 临时副本按 npm 锁文件安装依赖，执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages test_github_mcp`。118 项均执行，117 项首轮通过。首轮使用最新公开模型数据，模型目录用例收到 88 个模型而预期为 91。按 Pi 的 `nix/model-catalog.json` 下载并校验 SHA-256 后，对锁定目录单独重跑该用例，91 个模型逐项通过。新增测试文件通过内存编译。进程对照使用本地合成数据和回环服务。
- Revision 27 用真实 MCP SDK 子进程验证 stdio。先用不存在的脚本触发启动失败，再在同一管理器加载有效配置，完成握手、发现工具、回显调用及会话清理。仅使用临时目录和合成输入。
- Revision 26 执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages test_github_mcp`。89 项通过，28 项需要 Pi 临时副本的用例跳过。五个变更的 Python 文件通过内存编译。真实 MCP 服务器握手、模型服务调用、上游进程对照、Linux 和 macOS 尚待实测。
- Revision 26 对照 Pi 1.0.2 的本地模型及 MCP 配置文档和加载源码。离线用例验证两种环境变量引用、凭据不出现在模型列表、未信任项目隔离、同名 stdio 配置覆盖、停用与重新启用、旧环境变量配置回退，以及错误诊断不输出配置值。使用显式配置目录时不要求可用的系统家目录。
- Revision 25 对照 Pi 1.0.2 的项目资源冲突用例以及设置对象合并逻辑。Windows 用用户目录、安装包、`.pi` 和 `.corps` 同时验证设置继承、数组和空值覆盖、Skill 和提示模板的内容与来源。项目未经信任时采用已启用资源包。无效设置使重载失败并保留原资源，删除覆盖后回退至低优先级来源。
- Revision 25 执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages`，82 项通过，28 项需要 Pi 临时副本的用例跳过。两个变更的 Python 文件通过内存编译。上游进程对照、Linux 和 macOS 尚待实测。
- Revision 24 对照 Pi 1.0.2 的 `loadProjectContextFiles`、资源加载用例和 CLI 参数。Windows 测试覆盖嵌套 worktree 同名去重、异名继承、缺失指令和无效 Git 元数据的回退。通过两个真实 corps CLI 进程在根命令及 `chat` 子命令验证禁用选项。重载后仍保留受信任层的系统提示。
- Revision 24 运行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages`，81 项通过，28 项需要 Pi 临时副本的对照用例跳过。3 个变更的 Python 文件通过内存编译。Linux、macOS 及真实 Pi 进程对照尚待实测。
- Revision 23 对照 Pi 1.0.2 的交互和 RPC 源码。Windows 键盘管道验证了内嵌和浮层提交、终端监听器改写输入、浮层位置及焦点、重复完成、Esc、信号、超时、组件释放、工厂错误和主草稿的游标恢复。RPC 请求处理器验证工厂不被调用，也不会发送消息。
- Revision 23 运行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages`。79 项通过，28 项上游对照用例因未配置 Pi 临时副本而跳过。7 个变更的 Python 文件通过内存编译。实体终端和 Linux、macOS 尚待实测。
- Revision 22 对照 Pi 1.0.2 的交互编辑器切换和 RPC 实现。Windows 键盘管道验证了在原游标位置继续写入、恢复默认编辑器、提交、拒绝无效组件，以及重载和退出时释放组件。RPC 请求处理器验证不调用工厂、不发送消息，读取返回空值。
- Revision 22 运行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages`。78 项通过，28 项因本次没有配置 Pi 临时副本而跳过。6 个变更的 Python 文件通过内存编译。实体终端及 Linux、macOS 尚待实测。
- Revision 21 在 Windows 运行 `python -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages`，104 项全部通过。11 个变更的 Python 文件通过内存编译。真实 Pi 和 corps RPC 进程均可重复取消监听，且没有发出额外协议消息。键盘管道覆盖未完整终端序列的超时处理。实体终端及 Linux、macOS 尚待实测。
- Revision 21 使用 Pi 1.0.2 的 `StdinBuffer`、交互扩展上下文及终端输入分发，对照 Python 监听器和编辑器收到的事件次序。覆盖改写、消费、空串后再改写、重复登记、同一事件内取消与追加、括号贴上、中文和清理。
- Windows 键盘管道覆盖改写方向键、Meta 输入、拆成两次到达的 CSI-u、Kitty 重复字符与释放事件、含换行的贴上，以及命令后同一批次里尚未处理的输入。主输入框、扩展对话框和会话选择器均通过正常入口验收。另验证失败重载保留旧登记，成功重载移除临时登记，旧取消函数不会影响新一代监听器。
- 会话选择器测试发现 `TERM=dumb` 每次读取都创建临时的 prompt_toolkit Application。已将监听器接到实际接收输入的实例，选择器的扩展回调在主 UI 线程执行。没有 VT 字符序列的传统 Windows 鼠标事件与光标位置回报沿用 prompt_toolkit 的原生处理。
- Revision 20 在 Windows 执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages`，101 项全部通过，八个变更的 Python 文件通过内存编译。真实 Pi 和 corps RPC 进程均跳过标签更新并继续处理后续消息。另核对中文宽字换行、ANSI 颜色、分页、重试时丢弃旧片段。实体终端、Linux 与 macOS 待实测。
- Revision 20 对照 Pi 1.0.2 的交互扩展上下文及助手消息组件，比较九次画面变化。覆盖已完成与串流中的回复、连续片段、只含空白的片段、多行标签、空标签、恢复预设，以及展开时改名后再次收起。
- Windows 键盘管道驱动真实终端循环。合成模型先请求工具，再返回思考片段与答复。核对当前分支的历史与串流同步改名、Ctrl+T 展开后草稿和游标保留、重载回到默认标签、切换分支和新建会话时隔离内容，并检查临时会话文件没有两段思考原文。该用例还覆盖批次中包含一个未知工具时，终端显示失败回执并继续接收下一次回复。
- Revision 19 最终在 Windows 执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages`，98 项全部通过，八个变更的 Python 文件通过内存编译。使用真实 Pi 与 corps RPC 进程核对登记补全后跳过工厂、没有额外协议消息。终端通过键盘输入管道验收，实体终端、Linux 和 macOS 待实测。
- Revision 19 在 Windows 对照 Pi 1.0.2 交互模式的扩展上下文及编辑器。两端使用相同的示例提供器，核对工厂重建次序、查询与选用的委托次序、强制查询标志、合并后的符号触发及中日韩标点边界。Python 终端键盘用例覆盖内置指令和文件补全、强制查询后继续筛选、自定义多行替换及游标、过期异步结果、重载后区分配置登记和临时登记。
- 退出时有进行中的异步查询，旧实现会先停止协程，提供器清理时读到的取消信号为假。用 Alt+Q 的键盘测试复现后，改为主提示结束时先通知提供器，原用例已通过。
- Revision 18 在 Windows 执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli test_resource_packages`，96 项全部通过。八个变更的 Python 文件通过内存编译。终端画面使用键盘管道验收，Linux/macOS 和实体终端仍待实测。
- Revision 18 对照 Pi 1.0.2 的交互扩展上下文，核对页首工厂参数、安装时同步展开状态、切换展开、替换与释放顺序，以及页尾的原始状态文本和可用供应商数。两个真实 RPC 进程都跳过工厂且没有额外消息。Python 终端通过键盘输入管道验证对话框期间替换组件、返回后保持草稿与游标、Ctrl+O 同步页首、页尾工厂失败恢复默认，以及重载时释放组件。
- 在 Windows 临时 Git 仓库分别使用 files 和 reftable 引用后端，验证普通仓库、链接工作树及 detached HEAD 的分支读取。隔离用例用原子替换的 HEAD 验证变化通知、取消订阅及释放页尾后停止监察。
- Revision 17 的 Windows 六组回归共 94 项通过，六个变更的 Python 文件通过内存编译。
- Revision 17 在隔离的 Pi 1.0.2 交互扩展上下文和 corps 的 Python 指示器上重放同一组 22 步操作，逐步对照渲染文字、动画间隔和计时器的启停。覆盖回合外预设、回合中换字与换画格、重复显示、隐藏后恢复、静态与空画格、还原默认和跨回合保留设置。两个真实 RPC 进程都忽略这三个方法，之后继续发送相同的通知并正常应答。
- Windows 键盘输入管道验证了真正的动画换帧、自定义 ANSI 颜色、对话框内即时更新、草稿和游标保留、回合结束和中止后隐藏，以及 `/reload` 后恢复默认。实体终端的字形与 Linux/macOS 显示待实测。
- Revision 16 在 Windows 使用 Pi 1.0.2 的交互扩展上下文及主题控制器，逐项核对内置目录、深浅两个主题各 56 个色值、短十六进制和 OKLCH/OKHSL 边界样例。按名称切换、传入调色盘和名称无效时，两端的返回值、当前主题及保存的偏好均一致。两个真实 RPC 进程按同一脚本执行主题操作，收到的通知内容和次序一致，主题操作本身没有发出协议消息。
- Python 终端通过键盘输入管道验证切换时的提示符颜色、既有组件的调色盘、草稿及游标。用临时配置验证项目授权、名称冲突、循环变量、保存失败以及用 `/theme` 临时切换后的偏好。Windows 六组回归覆盖 RPC、运行时、Python 扩展、执行循环、OAuth CLI 和资源包，共 92 项通过。十个变更的 Python 文件通过内存编译。
- Revision 15 在 Windows 运行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli`，83 项通过。最终版本另跑终端及 SDK 的两项专项回归，八个变更的 Python 文件通过内存编译。
- 在隔离 Pi 1.0.2 源码副本中，用其交互模式的扩展上下文设置、重复设置和切换展开状态，已有组件收到三次实际变更。用同一客户端驱动 Pi 与 corps 的真实 RPC 进程，启动、两次展开、一次收起均读回假，设置操作没有发送 RPC 消息。corps 终端的键盘管道及渲染画面覆盖 Ctrl+O、重载后自定义 F7、运行中使用 `/tools`、翻页时保留草稿、收到新结果时刷新，以及切换分支和会话后隔离历史结果。实体终端按键及 Linux/macOS 画面尚待实测。
- Revision 14 在 Windows 运行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli`，81 项通过。最终版本另跑四项草稿、撤销及对话框回归通过，七个变更的 Python 文件通过内存编译。
- 将相同的十组输入送入 Pi 1.0.2 实际 Editor 和 Python 草稿实现，逐项核对显示文字、展开全文及游标处继续输入的结果，覆盖路径前空格、换行、控制字符、行数和 UTF-16 长度边界。两个 RPC 进程均在粘贴后发送原文、读取返回空字符串，客户端无需回覆。Python 终端用键盘输入管道验证长粘贴在游标处插入、整块删除、提交和历史保留全文，另验证替换后的撤销和对话框期间访问主草稿。实体终端键盘、输入法及 Linux/macOS 显示仍待验收。
- Revision 13 在 Windows 执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli`，78 项通过。五个变更的 Python 文件通过内存编译。同一客户端驱动隔离的 Pi 1.0.2 和 corps RPC 进程，逐项比对四种显示更新的消息、顺序和唯一 ID，覆盖省略字段、空值、原始多行文本和跳过组件工厂。客户端不回复显示请求，两端均能继续处理下一条命令。
- 终端验收通过键盘输入管道读取 prompt_toolkit 实际渲染的画面，核对状态顺序、组件上下位置、十条截断、替换时释放自定义组件、重新加载后清除显示，以及对话框期间改写多行草稿后由用户提交。标题核对到终端输出接口，实体终端的窗口标题和 Linux/macOS 显示仍待实机验收。
- Revision 12 最终回归执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli`，76 项全部通过。6 个变更的 Python 文件通过内存编译。
- Revision 12 在 Windows 将相同按键输入 Pi 1.0.2 的选择器、单行输入框、多行编辑器和 corps 的终端提示。另用同一 RPC 客户端加载各自的隔离示例扩展，对照请求 ID、可选字段、空字符串、取消、过期回复、正超时、零超时及扩展主动取消。corps 的聊天主循环另验收了取消对话框后在原游标位置继续编辑多行草稿。在临时目录通过 `VISUAL` 调用测试编辑器，确认 Ctrl+G 带回 Windows 换行的文本，用户按 Enter 后才提交。终端测试使用键盘输入管道，未进行实体键盘或输入法验收。

- Revision 11 最终回归执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli`，71 项全部通过。7 个变更的 Python 文件通过内存编译。
- Revision 11 在 Windows 用同一客户端驱动 Pi 1.0.2 与 corps 的真实 RPC 进程。回环模型覆盖批量插话、相同文字分属两个队列、清空队列、会话改名和模型切换时推理级别回落。两端逐项对照手动压缩成功、重复压缩、取消后再次压缩，以及阈值、长度截断和 HTTP 400 上下文溢出的回合顺序。另以 Python 用例核对摘要保存失败后分支和已完成回复仍可读取。模型输入与用量均为测试数据。

- Revision 10 最终回归命令为 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli`，66 项全部通过。
- Revision 10 在 Windows 使用相同 RPC 客户端、同一个回环模型端点和隔离会话驱动 Pi 1.0.2 与 corps。对照正常回复、推理与文字分块、双工具调用、流中取消和输出长度截断。验收逐项检查消息事件顺序、区块索引、最终回复、调用 ID、缓存读写及分段费率。两端通过 `get_last_assistant_text` 均可读回取消前已收到的文字。另以 Python 用例验证工具批次取消后余下调用返回错误，以及压缩后重试会开始独立的回复。七个变更的 Python 文件通过内存编译。模型用量和费率均来自测试数据。

- Revision 9 在 Windows 用隔离会话、回环模型及 Pi 1.0.2 CLI 执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli`，63 项通过。对照五个供应商的 91 个模型，逐项核对名称、输入、窗口、费率及其余公开字段，按实际适配器核对 OpenAI 协议、DeepSeek 地址及 Google 名称。两边均验证列举与切换自定义模型、排队后清空、手动压缩中读状态以及压缩后的消息数。另验证 corps 自动压缩时两个状态标志同时成立、失败后清除压缩状态，以及本地 OAuth 凭据过滤。10 个变更 Python 文件通过内存编译。补充分段费率后重跑对应两项用例通过。供应商 Key、OAuth 记录和回环推理均使用测试数据。
- Revision 8 在 Windows 使用 Pi 1.0.2 临时副本、隔离会话和本机回环服务，执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli`，58 项通过。10 个变更 Python 文件通过内存编译。命令产生 2,500 行时，两个 CLI 都返回最后 2,000 行，完整日志可读。会话交换用例还核对超过 1 MiB 的 PNG、图文顺序、成功和失败的工具回执、分支隔离及原始工具参数脱敏。
- Revision 7 在临时 Pi 源码副本安装锁定的依赖并校验模型目录的 SHA-256。设置 `CORPS_PI_CHECKOUT` 和 `PYTHONPATH=src;src/tests`，执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_pi_runtime test_python_extensions test_native_agent_loop test_oauth_cli`，54 项通过。覆盖回环模型接收图片、超过 1 MiB 的纯图片输入、取消队列、模型控制、跨进程恢复、重试次数和事件顺序。11 个变更 Python 文件通过内存编译。模型响应和 HTTP 503 均由本机测试服务产生。
- Revision 6 的同组回归通过 46 项，包括 Pi 与 corps 的多工具成功、单项失败和取消对照，以及会话选择、图片草稿和用量记录。14 个变更 Python 文件通过内存编译。

- 先使用本地合成流、隔离配置及本机进程。真实账户登录、下载包和发布使用单独授权。
- 项目归属及语言已确认。后续设计、实现和验收在独立的 `corps` 仓库进行。现有 npm 扩展的二进制或源码兼容不属于本设计。
- %% NEEDS_INPUT: 真实 OAuth 和模型协议验收依赖目标服务的测试账号和调用授权。先完成不依赖真实凭据的协议与本地实现。

## 当前进度

- 1.4 新增 `defaultTools`、`--tools`、`--exclude-tools`、`--no-tools` 和 `--no-builtin-tools`。模型工具列表与实际派发使用同一选择，可执行 Skill 对内层工具沿用该选择。保留 corps 未配置时的默认工具集合以及用户手动命令入口。

- 1.4 对照用户级 `models.json` 及 MCP 配置。自定义 OpenAI 兼容模型支持 Pi 的两种环境变量引用。MCP 支持用户和受信任项目的 stdio `mcp.json`，覆盖按服务器记录进行，且能停用或重新启用上一层定义。HTTP MCP、MCP OAuth 以及 Pi 的其他模型 API 和内置模型覆盖字段仍有差异。

- 1.4 对照 Pi 的同名 Skill、提示模板和设置合并规则。项目资源仍优先于用户资源，沿用 corps 已启用资源包及受信任的 `.pi`、`.corps` 层。嵌套设置改为按字段递归合并。Pi 对 `defaultTools` 的特殊合并属于内置工具配置的后续对照。

- 1.4 已核对指令文件优先级、祖先顺序及嵌套 Git worktree 的同名文件去重。加入 `--no-context-files` 和 `-nc`，覆盖启动与重载。保留普通文件检查、重解析点拒绝、32 KiB 大小限制与祖先扫描范围，以及既有的受信任系统提示层。

- 1.1、1.3 Pi 的 27 个公开扩展 UI 方法均已有 Python 对应入口。新增 `custom()` 支持同步或异步工厂、替换输入区域、浮层、完成回调和取消。浮层采用 prompt_toolkit 的 `Float` 参数和独立终端画面。RPC 和无界面模式跳过工厂。
- 1.1、1.3 交互终端支持 `set_hidden_thinking_label(label)`。思考区可在模型输出期间展开和收起，按当前会话的可见分支显示。原文只保留在终端内存中，沿用现有会话文件和模型上下文格式。
- Python 终端通过 Ctrl+T 或 `/thinking` 整体展开纯文本。Pi 在每条回复内按 Markdown 排版以及鼠标单独展开一段的交互，留在终端工作项 1.3。
- 1.1、1.3 扩展可通过 `add_autocomplete_provider(factory)` 给主输入框添加补全，接收 prompt_toolkit 的 `Document` 并返回 `Completion` 候选项。
- 1.1、1.3 交互终端支持自定义页首和页尾。原有启动横幅保留在终端历史中，活动页首占用会话标题的位置。页尾按需读取可用供应商数量并监察 Git 分支，分支检查间隔约一秒。
- 1.1、1.3 扩展可通过 `set_working_message`、`set_working_visible` 和 `set_working_indicator` 配置当前会话的执行提示。
- 1.1、1.3 扩展可枚举、读取和切换主题。终端支持内置主题以及现有资源目录中的 Pi JSON 或 corps 双色主题。`system` 使用 Pi 在终端未报告颜色时的 ANSI 配色。跟随终端明暗切换、查询终端实际色盘、主题文件自动重载及跨平台实机显示仍待验证与补齐。
- 1.1、1.3 扩展可读取和设置工具输出展开状态，与终端命令及可配置快捷键同步。展开时从当前分支读取已保存的工具结果，按终端宽度分页，保持编辑器焦点。RPC 读取固定返回假，设置不会发出 UI 请求。
- 1.1、1.3 扩展可读取主草稿全文并在游标处粘贴。终端折叠长文本，RPC 读取返回空字符串，粘贴复用既有消息。
- 1.1、1.3 扩展可以按名称更新状态和组件，设置终端标题，以及改写主输入框草稿。文本组件支持上下布局和移除，交互终端还支持返回 prompt_toolkit 组件的 Python 工厂。扩展对话框打开时仍可更新主草稿。
- 1.1、1.3 已对照扩展对话框的键盘操作、RPC 请求字段、取消值和超时。Python 终端进入对话框前交出主输入框的键盘读取权，返回后恢复草稿和游标。确认框沿用 corps 的默认 No，Pi 默认选中 Yes。真实终端对 Shift+Enter 的编码取决于宿主，Ctrl+J 也可换行。

- 1.3 已对照队列更新、会话改名、有效推理级别变化、手动压缩和自动压缩的 RPC 通知。每条排队消息开始前按次序更新两个队列。模型回复报告的用量达到阈值时，在当前回合结束后压缩。corps 同时保留发送请求前的本地长度检查，过长输入可先触发压缩。压缩失败会保留原分支。手动取消在进行中的模型调用到达取消检查点后生效。真实供应商的网络取消延迟待验收。接下来继续核对终端与扩展 UI 的交互及取消行为。

- 1.3 补齐流式助手回复和多工具回执的 RPC 事件。客户端可按索引组装区块，通过 `usage` 读取当前用量，并在最终消息读取兼容端点返回的响应 ID 与停止原因。工具参数在完整解析后才公开，corps 按顺序执行工具。推理文字只随当前回合发送，历史仍沿用原有的记录字段。下一步对照队列变化、压缩起止及会话设置变更的通知，随后继续核对终端与扩展 UI。

- 1.3 补齐 `get_state` 和 `get_available_models`。RPC 可在手动及自动压缩时读取状态。手动压缩占用当前会话写入权。消息数与当前分支压缩后的可见列表一致，排队数来自尚未消费的两个队列。Pi 在首个模型回合追加系统消息，corps 在请求时组装系统提示，因此同一示例续问后的可见消息数可能相差一条。后续继续对照会话事件的字段及次序。
- 1.3 内置模型描述取自 Pi 1.0.2 对应的固定目录，原始数据 SHA-256 为 `d28b6de6985826060b6e2ccf589d16800d9fdbc40681ae4c698421c92d2ff86f`。提取五个已接入供应商的 91 个聊天模型，运行时使用本地数据。模型状态、列表和切换响应共用相同描述。OpenAI 采用 corps 已实现的 Chat Completions 协议，Google 沿用 corps 的 `gemini` 名称。自定义模型只公开受支持的描述字段，OAuth 可用性检查只读取本机登录记录。实时价格、账户对单个模型的权限及供应商实际调用仍待另行验收。

- 1.3 实现本地 RPC 的 `bash` 和 `abort_bash`。在 Windows 用相同的客户端驱动 Pi 与 corps，核对工作目录、退出码、流式输出、取消后的复用，并通过操作系统进程句柄确认孙进程已退出。设置 `excludeFromContext` 的命令可在会话中查看，续问时回环服务只收到公开输出。
- 1.3 会话交换保留用户图文顺序、工具回执里的图片、工具调用 ID、已记录的错误状态及分支。真实 Pi CLI 和重新启动的 corps CLI 读取同一组记录，回环模型收到选中分支内的图片和历史回执。本地未完整记录的供应商用量保留已知字段，工具原始参数继续脱敏。Linux/macOS 的进程树取消、其余 RPC 和终端行为仍待验收。

- 1.3 在相同回环服务上运行 Pi 1.0.2 与 Python RPC 客户端对照。逐条比对首次提问、插话和后续消息的图片字节，验证清空队列释放附件。模型实际收到切换后的模型 ID 与推理参数。设置显示名称后，原会话 ID、文件路径及重新打开后的名称均已核对。
- 1.3 原生回合按单次模型请求重试。工具成功和失败回执先保存，再发送模型请求。回环服务在收到两份回执后注入 HTTP 503，对照重试成功、等待时取消及停用重试三条路径；成功路径两次请求的消息完全相同，三条路径的工具均各执行一次。已核对重试与 Agent 开始、结束、稳定事件的次序。模型目录的供应商完整描述、完整 RPC 事件载荷与真实账号验收仍待完成。

- 1.3 多工具回合通过同一个 RPC 客户端对照本机 Pi 1.0.2 与 corps。回环模型在一条回复中要求读取两个临时文件。两个 CLI 都把成功内容与缺失文件错误按原调用 ID 交回模型，为每个调用发送结束事件和工具消息，并在下一次回复结束或取消时保留第一回合的结果。corps 在完整解析调度参数后发出工具参数事件，按声明顺序执行。Windows 下，经编排器启动的外部工具使用独立标准输入。
- 1.3 终端接入可筛选的会话选择器、草稿剪贴板图片及 `/usage`。原生模型回合按助手消息保存已报告的用量，RPC 统计覆盖整个会话，分别给出每个数字的报告覆盖数。终端用例使用隔离会话、真实提示输入与合成图片。真实系统剪贴板、各平台键位和供应商账单仍待验收。

- 1.3 新增 `export-pi`，输出可由 Pi 直接读取的 v3 JSONL。移植了非活动分支的 RPC 派生、用户与可核实的助手消息时间戳、历史会话 ID、v1 压缩索引以及 v3 不保留旧消息的压缩边界。导出保留树结构，历史系统说明与工具回执作为资料。未记录实测用量的本地回复保留文本。
- 使用本机 Pi 1.0.2 源码临时副本，按其 npm 锁文件及固定 SHA-256 的目录数据启动真实 Pi CLI。设置 `CORPS_PI_CHECKOUT` 后执行 `.venv/Scripts/python.exe -B -m unittest test_pi_rpc_compat test_oauth_cli test_native_agent_loop test_pi_runtime test_python_extensions`，39 项通过。相同的 Python 客户端对照两个真实 RPC 进程：文本与树、游标、非活动分支派生、克隆及取消；普通文本串流和中途取消的主要事件顺序由回环 SSE 样例验证。没有供应商登录或真实推理。完整事件载荷、多工具回合与跨平台终端仍在 1.3、1.4 范围内。

- 1.1 已实现个人范围内的本地 Python 包安装、查看版本与导出项、更新、停用、启用和移除。保留原有目录链接；有版本清单的包使用独立副本。先验证候选版本，再在文件锁内核对并替换登记记录。`/reload` 构建候选资源成功后才交接现有资源。
- `.venv/Scripts/python.exe -B -m unittest test_resource_packages test_python_extensions test_pi_runtime` 在隔离目录通过 29 项。实际 CLI 完成 1.0 安装、2.0 更新、3.0 注册失败、重启仍执行 2.0，以及停用、重新启用和移除。额外覆盖旧登记格式、名称冲突、无效主题与键位、更新竞争、链接文件和运行中重新加载失败。安装验收只验证资源加载及样例命令，不会运行第三方工具的实际业务操作。

- 1.1、1.3 已接入本地 Python `tool_call` 和文本 `tool_result`。原生及轮换循环共用工具拦截、参数去重、既有权限检查与结果处理。终端、SDK 和 RPC 支持扩展对话框及通知；RPC 可发现并执行扩展命令、模板和 Skills，并显示文件来源。
- 在隔离目录运行 `.venv/Scripts/python.exe -B -m unittest test_python_extensions test_native_agent_loop test_pi_runtime`，30 项通过。覆盖临时文件的允许写入、拒绝、取消、改参后去重、结果替换、真实终端输入和 RPC 子进程的超时、断线、过期响应。模型响应使用本地样例。扩展包清单、更多终端组件、其余 RPC 及各供应商的订阅验收仍待完成。

- 已实现用户自有公开 OAuth 客户端的通用授权码和 PKCE 核心，支持外部浏览器、本机回调和手工回填地址。令牌绑定注册配置；Windows 使用当前用户的 DPAPI，其他系统要求可用的系统密钥环。服务专有协议另行适配。 [RFC 8252](https://www.rfc-editor.org/rfc/rfc8252.html) · [RFC 7636](https://www.rfc-editor.org/rfc/rfc7636.html) · [Windows DPAPI](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata)
- 常规 CLI 已接入 `auth login/status/logout`，模型运行时对已登记的 HTTPS 兼容端点使用与注册配置匹配的令牌。刷新与本机注销通过跨进程锁协调。
- 首版 `import-pi` 接入 CLI 时支持 Pi v1–v3 文本、分支和可定位的压缩摘要，历史系统文本作为资料保存。图片双向交换见 Revision 8。
- `.venv/Scripts/python.exe -B -m unittest test_oauth_cli` 五项通过，覆盖 PKCE 回调、合成令牌与端点绑定、Windows 临时凭据加密和 Pi 会话分支导入。内存编译七个后续文件通过，实际供应商登录未运行，本 FD 仍需独立复审。

## Sources

- [首批实现 FD-160](../FD-160/FD-160_CORPS_PI.md)
- 本地 pi 的 `docs/extensions.md`、`docs/packages.md`、`docs/providers.md`、`docs/session-format.md`、`docs/rpc-commands.md`、`docs/rpc-extension-ui.md` 和 `docs/themes.md`。

**Closed:** 2026-12-02
**Disposition reason:** 按用户确认，归档已交付的 Python 核心范围。保留 119 项 Windows 验证及工具选择专项复审。其余 RPC 和工具行为差异、真实 OAuth 与订阅、跨平台终端及分享上传留作后续验收。
