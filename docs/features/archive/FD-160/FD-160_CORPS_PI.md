# FD-160: corps 移植 pi 的交互运行时、会话与集成接口

**Status:** Complete
**Revision:** 7
**Priority:** Medium
**Evidence policy:** Markdown
**Review policy:** Independent

## Problem

FD-159 接入了原生工具循环。`corps` 仍需覆盖 pi 的交互、会话、上下文和集成能力。

## Solution

以本地 `pi/packages/coding-agent` 和 `pi/packages/agent` 为规格。模型适配器汇总流式事件，工具只接收完整、正常收尾的调用。终端和程序入口共用原生循环。对话只有一个线程负责修改会话。终端接收插话、后续消息和停止请求，现有工具审批仍有效。

会话保留可定位的历史与活动分支，旧 JSON 可以继续读取。压缩摘要属于产生它的历史路径，只作用于下次发给模型的上下文。以已有 Python 配置、知识及工具分发为基础接入模板、扩展和自动化。扩展的本地信任、供应商凭据和外部分享均需单独遵守用户授权。

## Work items

- [x] 1.1 原生流式响应、执行中插话、后续队列、停止与恢复草稿。
- [x] 1.2 会话树、另存分支和复制、继续和定位、退出后恢复、会话导出。
- [x] 1.3 手动和自动压缩、溢出恢复、可配的保留窗口、分支摘要。
- [x] 2.1 单次运行、JSON 事件、Python SDK 和常用 RPC 命令，流转经相同授权入口。
- [x] 2.2 工作区资源发现、模板、Skills、主题、主要键位、受信任的本地 Python 扩展和资源包登记。
- [x] 2.3 用户自定义兼容端点、现有供应商原生工具与流式适配、模型选择和部分推理选项。当前进程可设置或移除 API Key。
- [x] 2.4 路径式文本和图片附件、复制、工具输出预览、设置与本地导出，适配既有终端入口。
- [x] 3.1 核对本批 Python 行为和外部兼容缺口。余下的扩展生态、OAuth、安全凭据存储、完整协议与终端平台验收由 FD-161 继续。

## Acceptance

- 用户能边看输出边调整方向，第二条消息可以排队。停止之后未执行的消息可恢复，未确认的半截工具数据永远不触发操作。
- 分支切换不删历史，旧会话可恢复。自动及手动压缩保留近期完整的调用和结果，失败保持可恢复。
- 交互、自动化和扩展进入相同授权路径。持久化、并发、RPC 和扩展信任须做独立复审。

## Scope

源码 `D:/03_projects/AI-tools/pi`，实现仓库 `D:/03_projects/AI-tools/corps`。本批交付 Python 用户入口，后续按 [FD-161](../../FD-161/FD-161_CORPS_PI_OAUTH.md) 继续完整移植。TypeScript 插件、OAuth 真实账号及外部分享需要另有可验证的契约和运行权限。

## Verification

- 目标仓库执行 `PYTHONPATH=src;src/tests` 配置下的 `.venv/Scripts/python.exe -B -m unittest test_pi_runtime test_native_agent_loop`，22 项通过，包括真实 prompt_toolkit 输入循环、正常入口的离线 RPC、会话并发写拒绝、分支压缩、OpenAI 流式工具、Anthropic 停止标记及 Gemini 签名。模型响应使用合成数据。
- 对 17 个 Python 文件运行内存 `compile()`，`git diff --check` 通过。未调用真实模型、OAuth 或外部包源，也未运行整库测试。
- 采用 Independent 策略核对会话持久化、终端并发、模型请求及扩展的权限边界。
- 首轮复审后的修复覆盖目录外自动读取、轮换循环停止、Anthropic 逐块闭合、会话归档互斥与 DeepSeek 当轮推理字段。聚焦用例包含不信任的 Windows 重解析点、停令拦截工具派发、阻止切换供应商或结构化格式修复，以及当轮推理不落盘。最终重跑 22 项并编译通过。
- [首轮独立复审](reviews/FD-160-000004-review.md) 请求修复工作区路径泄露、轮换停止与插话、Anthropic 工具块结束、会话生命周期写入锁及 DeepSeek 推理工具消息回传。
- [聚焦独立复核](reviews/FD-160-000006-review.md) 通过。独立核对五项修复及回归断言，未重复运行测试或请求真实供应商。

## Sources

- [试点 FD-159 的 corps 交付](../FD-159/FD-159_CORPS_NATIVE_LOOP.md)
- 本地 pi 的 `docs/usage.md`、`docs/sessions.md`、`docs/compaction.md`、`docs/index.md`，以及 `packages/agent/src/agent-loop.ts`。

**Completed:** 2026-11-29
**Disposition reason:** Independent recheck passed the Python runtime, terminal, sessions and integration slice
