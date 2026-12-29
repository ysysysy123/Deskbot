# 本地语音测试

本目录复刻上游语音测试所需的浏览器交互与模型测速，具体差别见 [上游功能对比](upstream-voice-comparison.md)。测试页面独立运行，不要求先加载语音模型；对话时连接真实 `run.py` 服务。

## 本机配置

首次使用先按[交付手册](operations.md)准备本机 `config.yaml` 与 `.env`，两者均被 Git 忽略。下表是示例，设备地址和模型名称按实际部署填写。后续把模型、密钥、地址和程序路径写进 `.env` 即可，系统环境变量优先；修改后重启对应进程。

| 用途 | 地址 |
| --- | --- |
| 电脑浏览器测试 | `http://127.0.0.1:8006/` |
| ESP32 OTA | `http://<局域网主机>:8003/xiaozhi/ota/` |
| ESP32 WebSocket | `ws://<局域网主机>:8000/xiaozhi/v1/` |
| 记忆管理 | `http://127.0.0.1:8004/` |
| 摄像头 MCP | `http://127.0.0.1:8006/mcp` |
| LLM | 智谱 `glm-4-flash`，`https://open.bigmodel.cn/api/paas/v4` |
| 摄像头视觉模型 | 智谱 `glm-4v-flash`；与文字对话模型分别配置 |

使用设备能访问的局域网接口地址，IP 变化后更新 `VOICE_SERVER_PUBLIC_WEBSOCKET_URL`。测试桥默认在本机回环地址连接语音服务，不经过公网。VAD 与 ASR 模型需要单独准备，迁移时修改 `VOICE_VAD_MODEL_PATH`、`VOICE_ASR_MODEL_PATH`。

## 启动

在 `server/voice` 打开两个终端：

```bash
# 终端一：真实语音服务
conda activate xiaozhi
python run.py --config config.yaml
```

```bash
# 终端二：独立测试页面
conda activate xiaozhi
python local_test.py
```

两个终端使用同一个 `xiaozhi` 环境，确保测试页的依赖诊断与真实服务一致。可以用 `--config /path/config.yaml` 选择配置，加载该 YAML 同目录的 `.env`。

浏览器在本机打开 `http://127.0.0.1:8006/`：

1. 点击检查服务，查看依赖及服务连通性。端口通不等于模型推理已通过；部分兼容服务不提供模型列表，应以实际 LLM 测速为准。
2. 填设备 ID 后连接。启用设备 Bearer 认证时可填 Token，留空则测试桥读取 `.env` 中配置的设备 Token；页面不持久保存 Token。
3. 发送文字可跳过 ASR，验证 LLM、记忆与 TTS；麦克风录音结束或上传 WAV 后验证完整语音链路。
4. 回复中点击打断，检查旧播放停止后可以发起新一轮。普通回复结束会播放完已接收音频。
5. 观察转写、回复、耗时及日志，需要时导出日志。

页面顶部的“在线设备”会每 2 秒读取本机语音服务的活动会话，显示每个 `Device-Id`、会话 ID、连接时长和当前阶段（空闲、识别中、思考中或播放中）。多台 ESP32 使用不同 `Device-Id` 连接时会分别列出；断开后会自动移除。默认测试页只监听本机地址，因此列表默认只在本机可见。

在线设备卡片中的“查看历史”会按 `Device-Id` 读取 SQLite 中最近 50 条消息；也可以在测试页填写设备 ID 后点击“加载历史”。历史记录按设备隔离，用户消息在识别后保存，助手消息在语音合成完成后保存。

## 持续麦克风对话

连接后开启持续对话并允许使用麦克风。麦克风会保持开启，说完一句停顿后自动提交，时长由 `VOICE_VAD_MIN_SILENCE_DURATION_MS` 控制（当前 600 ms）；回复播放完后自动等待下一句，也可以手动提交当前一句。长时间不说话不会累积成识别请求；ASR 只返回标点时跳过模型回复，继续监听。

持续模式没有总时长限制，每一轮仍遵守最多 30 秒（或服务配置的更短上限），到达上限自动提交。模型生成和扬声器播放期间仍持续检测语音，Silero VAD 判定连续约 180 ms 语音后自动打断旧回复，清空旧播放并开始接收新一句；无需先点击打断按钮。仍可手动打断。停止持续模式会释放麦克风，断开连接或关闭页面也会停止采集。

测试桥使用本地 Silero 模型与静音时长划分轮次；页面同时请求浏览器回声消除和降噪。VAD 判断是否有人说话，回声消除负责减少扬声器声音回录，两者作用不同；实际效果依赖浏览器、麦克风和扬声器，可先戴耳机测试自动打断。此改动仅作用于浏览器测试桥，原生 ESP32 连接尚未增加回复期间的 VAD 打断。电脑休眠、网络中断或浏览器冻结后台页面仍会影响会话。

原生 ESP32 使用 `auto` 或 `realtime` 监听模式时，语音服务会在一轮 `tts.stop` 后重新进入服务端监听，设备无需再次发送 `listen.start`；`manual` 模式仍按设计在一轮后回到空闲，需要再次按键或唤醒。

## 摄像头

摄像头可以独立于语音连接开启，支持实时预览、拍照和保存快照；关闭摄像头或页面后释放摄像头。手动预览与快照在当前浏览器处理。对话调用拍照工具时，单张 JPEG 经本机 MCP 传给对话后端；启用视觉模型后，该图像还会发往配置的视觉服务，不持续上传视频。

`CameraMcpDialogueBackend` 已把摄像头工具接入实际对话。保持测试页打开并连接语音服务，可说或输入“打开摄像头”“看看我手里是什么”“关闭摄像头”。首次使用需允许浏览器摄像头权限。工具绑定当前语音会话，多标签页时不会任意选择其他页面的摄像头。

明确的开关、拍照和观察指令由后端直接调用 MCP，根据实际执行结果回答。“打开摄像头看看看到了什么”“你看到了什么？”等观察请求会直接拍照。摄像头关闭时，拍照工具先自动开启摄像头，并等待首帧画面就绪。照片交给视觉模型分析，实际描述直接交给 TTS。

验收时对照“看看桌上有什么”和“我昨天看到桌上有个杯子”。前一句应拍照一次，后一句和“拍照功能怎么用？”都应保持零次调用。识别规则偏向明确短句，遇到未识别的观察请求可以改说“拍张照”。在设备上说“小智，停下，看看前面有什么”时只应收到停止指令。

文字对话继续使用 `glm-4-flash`，图像由独立的 `glm-4v-flash` 处理。明确观察请求直接播报视觉描述，普通模型工具循环则将视觉结果交回文字模型。`AppConfig` 默认关闭 MCP 和视觉能力；本机测试在 `.env` 中启用，迁移时可使用以下配置：

```dotenv
VOICE_MCP_ENABLED=true
VOICE_MCP_URL=http://127.0.0.1:8006/mcp
VOICE_MCP_TIMEOUT_SECONDS=20
VOICE_MCP_MAX_ROUNDS=3
VOICE_VISION_ENABLED=true
VOICE_VISION_MODEL=glm-4v-flash
VOICE_VISION_BASE_URL=
VOICE_VISION_API_KEY=
VOICE_VISION_TIMEOUT_SECONDS=60
```

`VOICE_VISION_BASE_URL` 留空时继承文字服务地址。只有两者地址相同（忽略末尾斜线）才允许复用文字密钥。单独的视觉端点需要认证时，请配置 `VOICE_VISION_API_KEY`。`VOICE_MCP_MAX_ROUNDS` 限制单轮对话的工具调用轮数；超时单位均为秒。修改后重启语音服务与测试页服务。只启用 MCP 而未启用视觉时，仍可控制摄像头、拍照，但不能解读图像。

实机工具还受 `mcp.allowed_device_tools` 白名单限制。新增固件工具前先把完整名称加入配置；未列入白名单的工具不会提供给模型。`VOICE_MCP_ENABLED=false` 时，即使设备在 hello 中声明 MCP，服务端也不会初始化或转发设备工具。

MCP 服务地址为 `http://127.0.0.1:8006/mcp`，提供 `self_camera_start`、`self_camera_take_photo`、上游兼容别名 `self.camera.take_photo`、`self_camera_stop` 和 `self_camera_status`；拍照结果以 MCP image content 返回，图片不经过语音 WebSocket。外部 Agent 可使用 JSON-RPC `initialize`、`tools/list`、`tools/call` 访问它；多个测试页同时打开时，通过参数 `_meta` 中的 `deskbot/session_id` 指定语音会话。

实机固件在 WebSocket hello 的 `features.mcp=true` 且服务端 MCP 已启用时，语音服务器会自动通过当前设备的同一条 WebSocket 转发 `tools/list` 和 `tools/call`。运动调用由服务端要求 `duration_ms` 在 1 到 5000 毫秒之间；取消一轮或断开连接时会尽力发送 `self.motion.stop`。设备断开时不会继续保留待处理的 MCP 请求。语音示例包括“向前走一秒”“马上停下”“现在姿态怎么样”和“看看前面有什么”。

这条实机链路仍由 `VOICE_MCP_ENABLED=true` 总开关控制；它不需要把实机 MCP 当成 HTTP 地址填写，设备工具来自当前语音 WebSocket 会话。麦克风继续使用 `listen.start/stop` 协议，不作为 MCP 工具暴露。

麦克风和摄像头必须使用本机 `localhost/127.0.0.1` 或 HTTPS 安全上下文；直接访问局域网 HTTP 地址可能无法取得采集权限。单轮录音最长跟随 `VOICE_SERVER_MAX_RECORDING_SECONDS`，默认 30 秒，持续对话没有总时长限制。

页面发送 16 kHz 单声道 PCM，测试桥编码为设备协议的 60 ms 原始 Opus；回复按 24 kHz 解码播放。此方式验证真实协议和语音服务，但不会测试 ESP32 的拾音、回声、喇叭或 Wi-Fi 稳定性。

## 模型测速

```bash
conda activate xiaozhi
python performance_tester.py llm --repeat 3 --json data/llm-benchmark.json
python performance_tester.py asr --audio samples/speech.wav --repeat 3
python performance_tester.py tts --text '你好，这是语音合成测试。' --repeat 3
python performance_tester.py all --audio samples/speech.wav --json data/performance.json
```

`--json -` 输出纯 JSON。测速使用真实 Provider，失败返回非零退出码；不下载模型，不用模拟回复代替。结果分别记录初始化、首响应和总耗时；ASR/TTS 还有音频时长与实时率。当前 ASR 是整段识别，Edge TTS 收到音频后即流式转码；TTS 首响应是首块 PCM 到达的时间。

## 当前依赖状态

`xiaozhi` Conda 环境已安装 Python 3.11、CPU Torch 2.2.2/torchaudio 2.2.2、FunASR 1.2.7、ONNX Runtime 1.30.0、Edge TTS 7.2.6、FFmpeg 8 与 libopus。Silero ONNX 和 SenseVoiceSmall（含 `model.pt`）均复用上游模型目录。2026-09-23 已用中文示例音频完成真实 ASR，并通过 8003 health/OTA 检查；Edge TTS 已生成 `data/check-tts-conda.wav`。

2026-09-22 已使用本机 `.env` 对智谱 `glm-4-flash` 发起一次真实流式调用：首段文本约 847 ms，总耗时约 1173 ms；结果在本机 `data/glm-benchmark.json`。这是单次观测，不是稳定延迟承诺。智谱 `/models` 列表未包含该旧模型，但实际调用成功，因此测试页只把列表作为辅助诊断。

独立页面会显示当前依赖状态。离线自动测试使用真实 WebSocket、Opus 和模拟模型，覆盖文字、录音分帧、尾帧补齐、回复与打断；它不代表真实识别或外网合成已通过。

2026-09-23 已通过连续两轮真实 ASR → 智谱 GLM → Edge TTS 测试，结果在本机 `data/continuous-acceptance.json`；浏览器实际麦克风持续运行超过 100 秒，完成多轮回复后自动恢复监听，并成功开启摄像头预览。此测试不等于数小时稳定性验收。

2026-09-24 使用中文录音以实时 PCM 帧进入测试桥，验证真实 Silero → ASR → GLM → TTS 链路：首轮 TTS 未结束时，第二段话音起始约 362 ms 后触发打断，随后新一轮识别和回复正常；静音未触发打断，旧音频未混入新轮。结果在本机 `data/vad-barge-in-acceptance.json`。这是录音输入验收，尚未验证当前扬声器与麦克风组合的回声效果。

同日通过真实浏览器验证对话打开摄像头、拍照后视觉回答及关闭释放设备；两页同时连接时工具只发送给绑定会话。结果摘要在 `data/camera-dialogue-acceptance.json`，不含照片。

随后针对组合指令补充验收：摄像头关闭时上传“打开摄像头看看看到了什么”的语音样本，实际 ASR 正确转写、直接拍照工具自动开启摄像头并返回画面描述，首段回复约 4.49 秒；持续麦克风模式也实际转写了“你打开摄像头看看有什么。”并完成同样流程。结果记录于 `data/camera-combined-acceptance.json`，不含图像。2026-10-11 回归测试为 342 项 Python、16 项浏览器逻辑与 7 项启动器测试通过。

```bash
.venv/bin/python -m pytest -q
node --test tests/browser/local_test.test.cjs
```

持续模式测试覆盖静音等待、自动分轮、播放结束后恢复、空识别和合成失败后的恢复、连接保活；浏览器逻辑测试还覆盖长时间采集、手动提交、打断保留麦克风、摄像头快照和关闭后释放设备。自动测试使用模拟媒体设备，实际硬件仍需在本机允许权限后验证。


## 设备工具诊断与启动器（2026-10-02）

- 桌面启动图标打开面板；选择模式后启动。视觉模式负责照片分析，文字模式也保留设备 MCP。最近成功模式和模型会保存，下次打开沿用。
- 关闭图标停止本仓库的面板、语音服务和测试页。启动器按脚本实际路径识别进程，允许重启时复用 TIME_WAIT 端口。
- 日志位置：`~/.local/state/deskbot/launcher.log`、`voice.log`、`tester.log`。
- 在线设备卡片的“已连接”表示语音 WebSocket 可用；“工具就绪”表示 MCP initialize 和所有工具分页均成功。失败原因与最近一次调用单独显示。
- “读取姿态”“读取底盘状态”“读取设备状态”直接查询选定实机，浏览器不冒充同 Device-Id 重连。
- 实机摄像头通过 `8003/mcp/vision/explain` 接收 multipart 照片，地址由 initialize 下发，视觉服务共用当前配置。工具返回分析文字时直接播报，无需再调用文字模型改写。
- 每轮 ASR、首段文字、首段语音、总耗时在设备卡片显示；后三项从本轮录音提交/文字发送后服务端开始处理时累计。
- `file://` 打开页面仅显示本地 HTTP 入口，正常使用 `http://127.0.0.1:8006/`。

回归测试：在 `server/voice` 执行 `PYTHONPATH=src:. .venv/bin/python -m pytest -q`；仓库根目录执行 `node --test server/voice/tests/browser/local_test.test.cjs` 和 `server/voice/.venv/bin/python -m pytest -q tools/tests/test_deskbot_launcher.py`。
