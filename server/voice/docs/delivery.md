# Voice 产品交付记录

[Issue #9](https://github.com/ysysysy123/Deskbot/issues/9) · 分支 codex/voice-reliability → main · [团队路线图](../../../docs/roadmap.md) · [实机计时定义](../../../docs/voice-device-timing-and-acceptance-2026-11-04.md)

## 接手方法

从仓库根 AGENTS.md 开始。下表是唯一任务状态表。定位进行中或依赖已满足的首项待做，再查末尾记录与本地差异。证据分离线模拟、本地模型、网络提供方、真机四类。功能通过不代替发布签收。

| 任务 | 级别与依赖 | 通过条件 | 状态 |
|---|---|---|---|
| V0 接手与基线 | P0 无 | 复核已有九次修复、分支、离线套件 | 已验证 |
| V1 动作与工具 | P0 V0 | 限制越权、错误回执与超时后继续移动 | 已验证 |
| V2 运行边界 | P0 V0 | 本机测试台、配置与日志不泄露对话和凭据 | 已验证 |
| V3a TTS 子进程 | P0 V0 | 大量诊断输出及中断回收 | 已验证 |
| V3b 握手检查 | P0 V0 | 拒绝握手不误报健康 | 已验证 |
| V3 故障恢复 | P0 V0 | 终止信号、资源回收、异常后的下一轮 | 已验证 |
| V4 部署自检 | P0 V2 | 零付费检查依赖、模型、监听策略和就绪条件 | 已验证 |
| V5 持续回归 | P1 V1–3 | 回环多轮、并发、重连、故障注入、延迟与泄漏检查 | 已验证 |
| V6 语音链路 | P1 V4 | 本地模型与音频验证，首声与停顿对照 | 待做 |
| V7 发布资料 | P1 V4–6 | 启动维护手册、证据、验收表、草稿 PR 和 CI 结果 | 待做 |
| H 实机与换人签收 | 发布必需 V7 | 10 轮、30 个首声样本、插话与断网、换人演示 30 分钟、团队评审 | 待授权 |

## 已知边界和基线

沿用小智 WebSocket v1、设备 MCP 和模块化 ASR/LLM/TTS。未改顶层协议、固件与其他服务。历史 30 轮手动回环首包 P50/P95 为 3471.7/6919.9 ms，见 [逐轮报告](../../../docs/voice-websocket-benchmark-2026-11-01.json)。当前需要用相同网络提供方复测才能谈改善。设备内部计时与外录分开，停音 P95 300 ms 是验收目标。

## 验证与决策日志

- 2026-12-14 V0。开发分支与 origin 一致，领先 main 9 项。已包括动作明确确认、取消时收回执、意图限制、重复动作、空识别、PCM 拼帧、检索、首声分段、未确认语义。server/voice 下 Python 3.11 执行 python -m pytest -q -p no:cacheprovider 通过 406，Node 22 执行 node --test tests/browser/local_test.test.cjs 通过 16。下一项 V1，从设备工具参数和超时路径开始。

- V1 断点。复测设备工具超时、未确认和越界参数，先运行 tests/test_device_mcp.py。关联 [草稿 PR #10](https://github.com/ysysysy123/Deskbot/pull/10)。

- V1 验证。新加 7 例先全部失败，修复后设备桥和 WebSocket 31 例通过，完整 Python 413、Node 16。按板端 dual_wheel_controller.cc 契约限制范围，动作结果未知时请求停止，未确认前拒绝移动。取消确认任务也能唤醒等待写出的接收者。下一项 V2。

- V2 断点。检查 session 日志与测试台代理边界。回归 tests/test_config.py、tests/session 与集成。

- V2 验证。原测试台允许外部绑定，ASR 错误正文进入日志，2 个复现测试失败。改后专项 34、完整 Python 415、Node 16 通过。示例服务仅回环，原有用户配置保持不变。交付前仍需检查实际监听与认证。下一项 V3。

- V3a 断点。本地 TTS 先读 stdout 再读 stderr，使用隔离子进程连续输出诊断复现管道等待。

- V3a 验证。500 KB stderr 的本机子进程原测试超出外部 6 秒限制。改用 DEVNULL、保留退出码，复用转码回收逻辑。诊断过量与大块 PCM 中断均通过，音频专项 15、全套 417/16。依据 [asyncio 管道等待说明](https://docs.python.org/3.11/library/asyncio-subprocess.html)。下一项 V3b。

- V3b 断点。复测 WS 已升级但鉴权拒绝。健康探测用专用虚拟 ID，避免占用实际设备会话。

- V3b 验证。原错误认证仍显示健康，新增失败用例后验证专用 ID 的 hello、会话与 24 kHz 回包。测试台集成 17、全套 418/16 通过。探测不会发起对话。下一项 V3 进程退出。

- V3 断点。在独立 Python 测试子进程发 SIGTERM，检查是否执行 stop。

- V3 验证。隔离进程原来收到 SIGTERM 未运行 stop，改后正常退出并记录清理。生命周期 18、全套 419/16 通过。用 [asyncio 信号回调](https://docs.python.org/3.11/library/asyncio-eventloop.html#unix-signals) 走已有关闭流程。下一项 V4。

- V4 断点。用本机两套环境对照依赖缺失和监听策略。只做进程内检查，不连运行中服务。

- V4 验证。新增 4 例，全套 423/16。python run.py --check 验证本机完整环境 13 项通过，轻量环境正确报告缺 funasr、torch、onnxruntime。加 --release 后本机配置未过 device_auth，临时进程模拟 bearer 后通过。发布要求 bearer、OTA 不发令牌、管理仅回环。自检不连网，端口只查配置重复，权重加载在 V6。下一项 V5。

- V5 断点。按 listen.stop 到第一帧的客户端计时，隔离端口和临时数据库，验证多设备重连与提供方异常。

- V5 复现。4 路连续轮次中，客户端收到 tts.stop 立即请求下一轮，服务端仍在写入上一轮记忆，丢弃手动开始并最终空闲关闭。三类提供方故障与合成中断网 4 例已过。优先修复此竞态。

- V5 验证。收到 stop 后的下一次开始等待收尾，播放中的打断逻辑保持。新增 5 例，全套 428/16。DESKBOT_SOAK_TURNS=250 python -m pytest -q -s tests/integration/test_delivery.py，4 路共 1000/1000 轮，重连 4 次，16.28 秒，手动提交至首包 P50/P95/P99 2.95/6.52/9.39 ms，关闭后无残留会话与新增异步任务。真实 WS、Opus、SQLite，固定 ASR、LLM 和单帧模拟 TTS。三种连续故障各两轮后恢复，断流后重连成功。下一项 V6。
