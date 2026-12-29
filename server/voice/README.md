# 小智 ESP32 语音 Server

**团队交付入口**　[独立部署、故障恢复、演示和验收](docs/operations.md) · [测试报告与未完成任务](docs/delivery.md) · [评审 PR](https://github.com/ysysysy123/Deskbot/pull/10)

先用 `python run.py --check` 检查依赖，发布前加 `--release`，授权启动后用 `python run.py --probe` 检查就绪和认证握手。本机模型演练使用 `python scripts/smoke_runtime.py data/sample.wav`，自行准备合成短语音。

这是一个从零实现的单进程 Python Server，兼容小智 WebSocket 二进制协议 v1：ESP32 上传无容器 Opus，服务端按 `VAD → SenseVoice ASR → SQLite 记忆 → OpenAI 兼容 LLM → Edge TTS → Opus` 处理。默认部署目标是可信局域网，设备以 `Device-Id` 隔离记忆。

语音服务的后续演进参考 [xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server) 的消息处理、Provider 分层和 TTS 队列设计。当前默认通过 LLM 对话，也可注入 `DialogueBackend` 接入 Agent。实现边界、配置和接入示例见 [语音架构与 Agent 接口](docs/voice-agent-integration.md)。

当前本机测试入口、网络地址与启动步骤见 [本地语音测试](docs/local-testing.md)，与完整上游源码的功能差别见 [功能对比](docs/upstream-voice-comparison.md)。

## 1. 架构与明确不做的事情

服务包含三个独立监听器：`8000` 是语音 WebSocket，`8003` 是 OTA 配置、实机照片上传分析和健康检查，`8004` 是仅供本机使用的会话、设备工具诊断和记忆管理 API。语音、模型、记忆分别通过 Provider 接口连接；SQLite 保存消息、摘要进度和简单的相关历史，首版不引入向量数据库。`/health` 只表示进程存活，`/readyz` 还会表示服务是否完成启动。

`listen.start` 需要 `mode`；设备发送的 `listen.stop` 和 `listen.detect` 可以省略它。带文本的 `detect` 直接进入对话和语音回复链路，不调用 ASR。对话文本接收与 TTS 合成通过有界句子队列并行；Edge TTS 边接收 MP3 边转码输出 PCM，并在当前句播放期间提前合成后续句子。服务端最多排队约 6 秒 PCM，同时只进行一个合成请求；下行 Opus 包仍按音频帧时长节奏发送，避免实机播放队列在长回复时溢出丢包。

本地测试页支持摄像头 MCP，并通过 `CameraMcpDialogueBackend` 把打开、关闭和拍照工具接入对话。明确的开关、拍照和观察指令直接执行；观察请求会自动开启摄像头、等待画面并拍照。启用视觉配置后，JPEG 交给独立的 `glm-4v-flash` 分析，明确观察请求的视觉描述直接交给 TTS；其他对话仍可通过模型工具循环调用摄像头，并由文字模型组织回复。浏览器摄像头与实机摄像头分别绑定各自会话；使用方法和 `.env` 配置见 [本地语音测试](docs/local-testing.md#摄像头)。`AppConfig` 默认关闭 MCP 和视觉能力，可在本机 `.env` 中启用。

浏览器持续对话使用 Silero VAD 分轮，回复期间检测到连续约 180 ms 语音时自动打断，停止旧播放并接收新一句。采集时请求浏览器回声消除，效果依赖设备和浏览器，可戴耳机测试。

原生 ESP32 新增设备端 AEC＋realtime＋WebSocket 的插话交接：播放时保留最近 3 个 60 ms Opus 包，VAD 检测到讲话后本地清空播放队列，依次发送 abort、listen/start 和预录音。旧回复的 tts.stop 到达前忽略迟到的 tts.start；停止报文已到达、队列仍播放尾音时也支持插话，此时不再等待第二次停止报文。正常排空后将预录音交还监听链路。MQTT/UDP 和服务端 AEC 保留原路径；实机回声、首字完整性与实际停音仍待硬件验收。

语音 WebSocket 支持设备 MCP 初始化、工具发现和调用；工具与当前实机会话绑定，默认只把配置白名单内的设备工具交给模型，照片通过初始化下发的 HTTP 地址上传分析。服务仍不包含协议 v2/v3、MQTT/UDP、固件包托管、通用 IoT 工具、声纹、多租户或 Web 管理台。Edge TTS 需要外网；也可以使用 `tts.provider: command` 接入本地命令。

“往前移动一下”“往前再走一步”“往前走两步”等明确运动请求直接调用实机工具；“再走一步”只沿用紧邻的上一条用户直行指令的方向。明确停下优先，复杂动作分开说。“步”按每步 500 ms 的短时移动处理，不代表测量过的距离；单次运动仍限制在 5 秒内。执行回复只表示设备工具确认收到指令，实际位移需要实机验证。

## 2. Windows Python 3.10、Opus DLL 与 FFmpeg

推荐使用 Miniconda/Anaconda PowerShell：

```powershell
conda create -n xiaozhi-voice python=3.10 -y
conda activate xiaozhi-voice
conda install -c conda-forge libopus ffmpeg -y
$env:VOICE_OPUS_DLL_DIR = "$env:CONDA_PREFIX\Library\bin"
ffmpeg -version
```

`VOICE_OPUS_DLL_DIR` 必须指向包含 `opus.dll` 的目录。推荐把实际目录写进 `.env`，启动服务时会在加载 Opus 前读取。也可以写入当前用户环境：

```powershell
[Environment]::SetEnvironmentVariable("VOICE_OPUS_DLL_DIR", "$env:CONDA_PREFIX\Library\bin", "User")
```

FFmpeg 必须在 `PATH` 中，负责把 Edge TTS 或连通性测试的媒体转换为单声道 16-bit PCM。

## 3. 安装依赖

在本目录执行：

```powershell
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip install -r requirements-dev.txt
Copy-Item config.example.yaml config.yaml
Copy-Item .env.example .env
```

生产环境可以不安装 `requirements-dev.txt`。不要把 `config.yaml`、`.env`、真实 Token 或 API Key 提交到 Git。

### 使用 `.env`

编辑与 `config.yaml` 同目录的 `.env`，可以直接填写模型、密钥和环境路径：

```dotenv
VOICE_LLM_BASE_URL=http://127.0.0.1:11434/v1
VOICE_LLM_MODEL=qwen2.5
VOICE_LLM_API_KEY=
VOICE_TTS_VOICE=zh-CN-XiaoxiaoNeural
# Windows 按实际位置填写：
# VOICE_OPUS_DLL_DIR='D:\Miniconda3\envs\xiaozhi-voice\Library\bin'
```

优先级为 **系统环境变量 > `.env` > `config.yaml` > 默认值**。所有 YAML 配置都支持 `VOICE_<SECTION>_<FIELD>` 形式，例如 `VOICE_SERVER_WS_PORT=8000`、`VOICE_MUSIC_ENABLED=false`。列表使用 YAML/JSON 数组，例如 `VOICE_AUTH_ALLOWED_DEVICES='[device-a, device-b]'`。

兼容原有的 `VOICE_MEMORY_ADMIN_TOKEN`、`NETEASE_API_URL` 和 `FFMPEG` 变量。`FFMPEG` 可指定主服务转码、ASR 检查和音乐网关使用的程序路径。`NETEASE_COOKIE` 也可直接放入 `.env`。独立音乐网关读取 `server/voice/.env`；三个 `check_*` 脚本读取所选配置文件同目录的 `.env`。

值按字面读取，不展开 `$VAR` 或 `${VAR}`；路径请填写实际位置，Windows 路径建议使用单引号。没有 `.env` 时仍可沿用现有配置。修改后重新启动相应进程生效，`.env` 已被 Git 忽略。

在本目录使用 `python run.py --config config.yaml` 启动，无需手动设置 `PYTHONPATH`。原有 `python -m voice_server` 入口仍可使用，但需要先让 Python 找到 `src`。

## 4. 本地 SenseVoice 与 Silero 模型路径

准备离线模型目录，并在 `config.yaml` 中填写相对路径或绝对路径：

```yaml
vad:
  model_path: models/snakers4_silero-vad
asr:
  model_path: models/SenseVoiceSmall
```

Silero 目录内必须存在 `src/silero_vad/data/silero_vad.onnx`。SenseVoice 路径由 FunASR `AutoModel` 直接加载；先在联网机器下载完整模型，再复制整个模型目录，可以避免运行时下载。服务输入固定为 16 kHz、16-bit、单声道 PCM。

## 5. OpenAI 兼容 LLM、智谱与 Ollama

连接远程 OpenAI 兼容服务时，端点和模型可放 YAML 或 `.env`，密钥放 `.env` 或系统环境变量：

本机当前使用智谱，`.env` 对应配置如下；`VOICE_LLM_API_KEY` 填自己的密钥：

```dotenv
VOICE_LLM_BASE_URL=https://open.bigmodel.cn/api/paas/v4
VOICE_LLM_MODEL=glm-4-flash
VOICE_LLM_API_KEY=
```

其他兼容服务示例：

```yaml
llm:
  base_url: https://llm.example.com/v1
  model: your-chat-model
```

```powershell
$env:VOICE_LLM_API_KEY = "<operator-supplied-api-key>"
```

全本地 Ollama 示例：

```powershell
ollama pull qwen2.5
ollama serve
```

```yaml
llm:
  base_url: http://127.0.0.1:11434/v1
  model: qwen2.5
```

本地 Ollama 不需要真实 API Key，代码会使用不具权限意义的本地占位值完成 OpenAI SDK 初始化。

## 6. TTS

```yaml
tts:
  provider: edge
  voice: zh-CN-XiaoxiaoNeural
  rate: +0%
  volume: +0%
  timeout_s: 30
```

Edge TTS 会访问微软语音服务。输出先经 FFmpeg 转为 24 kHz、16-bit、单声道 PCM，再按 60 ms 编码为 Opus。可用 `edge-tts --list-voices` 查看当前可用音色。

若要完全在本机合成，设置 `tts.provider: command` 和 `tts.command`。命令不经过 shell，接收 UTF-8 文本 stdin，并向 stdout 输出 24 kHz、单声道、little-endian s16le 原始 PCM，例如：

```yaml
tts:
  provider: command
  command: "my-local-tts --raw --sample-rate 24000 --channels 1"
```

命令输出为空或不是偶数个 PCM 字节时，本轮会失败并播报错误提示。

## 7. 启动与健康检查

### ESP32 局域网歌曲播放

固件保持官方 MQTT 对话服务不变。识别到“播放歌曲/我想听/来一首”等请求后，
会访问固件中配置的电脑音乐网关地址，由下面的轻量网关搜索
网易云音乐并输出 Ogg/Opus 音频。电脑和设备必须连接同一个局域网。

本地音乐网关示例为 `http://<局域网主机>:8010/music?q=...`；修改语音服务 `.env` 不会自动修改固件里已有的网关地址。

先确认 `ffmpeg` 命令可以在 PowerShell 中运行：

```powershell
ffmpeg -version
python .\scripts\music_http_server.py
```

如果系统没有单独安装 FFmpeg，网关会使用 `imageio-ffmpeg` 携带的版本：

```powershell
python -m pip install -r .\requirements-music.txt
python -m pip install imageio-ffmpeg
```

免费歌曲不需要账号。需要会员权限的歌曲，可以在服务端进程启动前设置网易云
Cookie；Cookie 不要提交到 GitHub：

```powershell
$env:NETEASE_COOKIE = "MUSIC_U=你的Cookie; __csrf=你的值"
python .\scripts\music_http_server.py
```

Cookie 只会由服务端访问网易云，ESP32 不会接触账号信息。

浏览器打开 `http://127.0.0.1:8010/health` 应返回 `ok`。若 Windows 防火墙
弹窗，请允许 Python 在专用网络通信；设备访问地址使用电脑局域网 IP，不要使用
`127.0.0.1`。固件中的 `MUSIC_SERVER_URL` 可在 menuconfig 中修改。

先确认 `config.yaml`、`.env`、模型和 Opus DLL，然后启动：

```powershell
python run.py --config config.yaml
```

另开终端检查：

```powershell
Invoke-RestMethod http://127.0.0.1:8003/health
Invoke-RestMethod -Method Post http://127.0.0.1:8003/xiaozhi/ota/
```

健康响应应为 `{"status":"ok"}`，OTA 响应应包含 `version: 1` 与 `/xiaozhi/v1/` 地址。健康检查只证明 HTTP 进程存活；ASR、LLM、TTS 分别使用第 12 节脚本验证。

`GET http://127.0.0.1:8003/readyz` 返回 `200` 才表示服务已经完成启动；启动中或停止时返回 `503`。

## 8. ESP32 OTA 地址与 Windows 防火墙

把 ESP32 的 OTA 地址设为：

```text
http://<电脑局域网IP>:8003/xiaozhi/ota/
```

示例默认仅绑定回环。设备联调先按交付手册配置认证，明确把 `server.host` 和 `server.ota_host` 设为受控实验网接口地址。按需限制设备来源，只开放设备所需端口，保留 `8004` 与 `8006` 为本机私用。

```powershell
New-NetFirewallRule -DisplayName "Xiaozhi Voice WS" -Direction Inbound -Protocol TCP -LocalPort 8000 -Profile Private,Domain -Action Allow
New-NetFirewallRule -DisplayName "Xiaozhi Voice OTA" -Direction Inbound -Protocol TCP -LocalPort 8003 -Profile Private,Domain -Action Allow
```

确认电脑与 ESP32 在同一可信网段，并使用 `ipconfig` 找到电脑的 IPv4 地址。

## 9. 记忆查询、保存与清除

管理服务默认只监听 `127.0.0.1:8004`。建议即使在本机也设置独立管理 Token：

```powershell
$env:VOICE_MEMORY_ADMIN_TOKEN = "<memory_admin_token>"
```

以下命令使用同一个设备 ID；管理 Token 与设备 Bearer Token 不同：

```powershell
curl.exe -H "Authorization: Bearer <memory_admin_token>" "http://127.0.0.1:8004/api/v1/memory/device-a?limit=10"

curl.exe -X POST -H "Authorization: Bearer <memory_admin_token>" -H "Content-Type: application/json" -d '{"session_id":"manual-1","role":"user","content":"我喜欢红茶"}' "http://127.0.0.1:8004/api/v1/memory/device-a/messages"

curl.exe -X DELETE -H "Authorization: Bearer <memory_admin_token>" "http://127.0.0.1:8004/api/v1/memory/device-a"
```

GET 返回摘要、有效事实和最近消息；POST 只接受 `user`/`assistant`；每个设备默认最多保留 5000 条消息，DELETE 同时删除该设备消息、摘要与事实，不能恢复。

### 长期事实与闲时整理

服务现在分别保存近期消息、会话摘要和长期事实。长期事实记录身份、偏好、约定、待办及用户原文出处，跨会话保留；偏好更新后旧版本退出当前上下文。旧数据库首次启动时自动新增表，保留原有消息和摘要。

普通对话结束并空闲 `memory.idle_delay_s`（默认 20 秒）后，达到 12 条新增消息时用一次模型请求整理摘要和事实。新讲话或文本输入会取消待执行/正在执行的后台整理；没有轮询扫描。`记住……`、`忘掉……` 等明确命令会在当轮处理并保存，再播报结果，因此这类命令会增加一次整理模型调用的等待。失败时保留原文并明确说明没有完成长期保存。

事实按 Device-Id 隔离，同一设备的不同使用者仍未自动区分。相关历史按词面匹配度排序，并排除已进入近期上下文的消息。模型历史资料受 `memory.context_max_chars` 约束；事实另有条数和字符预算。新用户更正优先于旧事实，所有系统资料统一组装，普通 LLM 与 MCP 路径使用一致规则。

管理 API 支持：

- `GET /api/v1/memory/{device_id}/facts`：当前事实；增加 `?include_inactive=true` 可查看旧版本和遗忘状态。
- `POST /api/v1/memory/{device_id}/facts`：创建或更新同一事实键。例如 `{"fact_key":"preference.coffee","content":"咖啡偏好：喜欢拿铁","keywords":["咖啡","拿铁"]}`。
- `DELETE /api/v1/memory/{device_id}/facts/{fact_key}`：遗忘该项，同时排除匹配主题关键词的旧消息、清理摘要中的对应句子。
- 原有 `DELETE /api/v1/memory/{device_id}` 现在同时清除消息、摘要、事实和检索排除记录。

单项遗忘用于从回答上下文中移除该项，不物理擦除原始消息或事实版本。原文排除使用已知主题关键词，对完全不同措辞的语义关联仍有局限；长期事实抽取也依赖配置模型的质量。

本地测试页的历史中会显示当前长期事实，设备卡片增加记忆、成句、合成开始、首 PCM 与首音频发送时间。被打断的回复保存已发送语音段并标记中断；没有设备播放确认时，这不等于用户已经听到。

## 10. 扩展 TTS Provider

实现 `src/voice_server/providers/base.py` 中的 `TTSProvider` 契约即可：`synthesize(text)` 必须异步产出 24 kHz、16-bit、单声道、little-endian PCM 字节块，不能直接产出 WAV、MP3 或 Ogg 容器。例如：

```python
class LocalTTSProvider:
    async def synthesize(self, text: str):
        pcm = await local_engine_to_24k_mono_s16le(text)
        for offset in range(0, len(pcm), 2880):
            yield pcm[offset:offset + 2880]
```

如果需要 Python 原生引擎，也可以实现同一契约并在 `ServerApplication.from_config()` 中替换 Provider；WebSocket、会话、Opus 和记忆代码不需要修改。

## 11. 可信局域网配网与未来公网部署

示例配置 `auth.mode: none` 仅供回环调试。上线公网分两个阶段，顺序不能颠倒。

可信局域网配网阶段：

1. 生成强随机设备 Token，放入 `VOICE_AUTH_TOKEN`，把 `auth.mode` 改为 `bearer`。
2. 只在隔离、可信的局域网内临时设置 `auth.ota_include_token: true`，让 ESP32 从 OTA 响应取得并安全保存 Token。
3. 如只需要设备白名单，可使用 `auth.mode: allowlist` 和 `allowed_devices`；它不能替代公网 Bearer Token。当前内置模式互斥，因此公网额外白名单应放在防火墙/反向代理层，或实现同时校验 Token 与 `Device-Id` 的自定义 `Authenticator`。

公网切换阶段：

1. 先把 `auth.ota_include_token` 改回 `false` 并重启；确认公网 OTA 响应绝不含 Token。
2. 配置 `server.public_websocket_url: wss://voice.example.com/xiaozhi/v1/`，并继续使用强 Bearer Token。
3. 将 `server.host`、`server.ota_host`、`admin_api.host` 都绑定到 `127.0.0.1`。使用 [Caddy 示例](deploy/Caddyfile.example) 或 [Nginx 示例](deploy/nginx.conf.example) 在同机终止 TLS；代理必须原样保留 `/xiaozhi/v1/` 和 `/xiaozhi/ota/`。
4. DNS 指向服务器；使用受信 TLS 证书，只允许 `wss://`，不要让 ESP32 忽略证书校验。
5. 云防火墙与 Windows 防火墙只公开 `443`。不公开 `8000`、`8003`、`8004`，也不代理 `/api/`；为已知来源增加 IP 白名单，并启用代理示例中的请求速率、连接数、请求体和超时限制。
6. 每台设备使用独立高熵 Token 更安全；当前配置是单一 Token，如需吊销单台设备，请在公开前实现可插拔的设备凭据存储/`Authenticator`。定期轮换凭据并检查代理日志中没有 Authorization 值。

公网最小安全线是：Bearer Token + 来源白名单、`ota_include_token: false`、WSS/TLS、只开放 443、管理端口永不暴露。Caddy/Nginx 示例都故意不提供 `/api/` 路由。

## 12. 连通性脚本、自动化测试与真机验收

脚本只有在真正执行检查时才加载重模型或访问服务；`--help` 不会加载模型：

```powershell
python scripts/check_asr.py --config config.yaml .\samples\speech.wav
python scripts/check_llm.py --config config.yaml "你好"
python scripts/check_tts.py --config config.yaml "你好" --output data\check-tts.wav
```

以下语音与记忆检查使用临时记忆库，不读取真实聊天历史，也不启停现有实例；在线检查需要当前模型配置和外网：

```bash
python scripts/check_memory.py --json /tmp/memory-check.json
python scripts/benchmark_memory.py --json /tmp/memory-benchmark.json
python scripts/check_voice_turn.py data/check-tts-conda.wav --paced --json /tmp/voice-check.json
python scripts/benchmark_voice_segments.py --repeat 30 --json /tmp/segment-benchmark.json
python scripts/benchmark_tts_stages.py --repeat 30 --json /tmp/tts-stage.json
python scripts/benchmark_llm_first_text.py --repeat 30 --json /tmp/llm-first-text.json
python scripts/benchmark_voice_server.py data/check-tts-conda.wav --repeat 30 --json /tmp/websocket-benchmark.json
python scripts/check_vad_endpoints.py data/check-tts-conda.wav --json /tmp/vad-check.json
```

`check_memory.py` 用合成的“记住→改口→忘掉”检查真实模型和跨会话回答。`check_voice_turn.py` 运行一次真实 ASR→LLM→TTS→Opus，`--paced` 模拟实机的发送节奏；`--first-clause-chars 0` 可关闭首段短语切分用于对比。它不经过真实 WebSocket、VAD 和扬声器，单次结果不代表 P50/P95。

`benchmark_memory.py` 不调用模型，在初始 0/500/5000 条合成历史（非空场景加 20 条事实和摘要）上测量本地写入与检索的 P50/P95；默认每种规模 30 轮，临时库使用默认保留和上下文预算。它测耗时，不评价模型的语义召回质量。

`benchmark_voice_segments.py` 固定文字流、交替比较整句和短首段，使用真实 TTS 与按节奏发送的 Opus；记录首音频、总时长、请求数及包间隔的 P50/P95。`benchmark_voice_server.py` 在本机随机端口启动隔离实例，经实际 WebSocket 串行测试真实 ASR/LLM/TTS/Opus，每轮使用新的合成设备 ID；记录阶段耗时、客户端等待、进程 CPU 和内存。两者均排除预热样本，结果只代表相应场景，不包含实机扬声器和回声。

`check_vad_endpoints.py` 使用配置的 Silero、本地慢放及插入停顿，比较 450/600 ms 端点，不访问云端。它不能替代真实人声自然停顿和设备麦克风验收。

`benchmark_tts_stages.py` 固定文本比较默认 FFmpeg 与输入小块读取，分别记录首媒体、进程创建、首 PCM 和媒体到 PCM 的 P50/P95；不修改默认参数。`benchmark_llm_first_text.py` 使用固定合成问题记录首文字与明确的 SDK 重试事件计数。两者统计时排除预热，并保留失败样本；测量结论见 [阶段实测](../../docs/voice-stage-analysis-2026-11-04.md)。

ASR 脚本直接读取 16 kHz/16-bit/单声道 PCM WAV；其他 FFmpeg 可读媒体会先转为 16 kHz PCM。TTS 检查文件固定为 24 kHz/16-bit/单声道 WAV。

普通自动化测试不调用真实模型、外网或收费 API：

固件的设备时钟事件可通过 `python scripts/summarize_device_timings.py /tmp/deskbot-serial.log --json /tmp/device-timings.json` 只读汇总。输出包含 VAD 结束、音频入队、codec 输出及队列清理的实际样本数与分位数；格式和实机验收方法见 [设备侧计时](../../docs/voice-device-timing-and-acceptance-2026-11-04.md)。

只运行测试时可安装 `requirements-test.txt`，无需安装 Torch、FunASR、ONNX Runtime 或下载模型；系统需安装 libopus，真实转码测试需要 FFmpeg，浏览器逻辑测试需要 Node.js。Linux 示例：

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
.venv/bin/python -m pytest -q
node --test tests/browser/local_test.test.cjs
```

根目录 `Repository checks` 工作流会在 PR 和 main push 中运行这两组离线测试；测试覆盖 HTTP／WebSocket、SQLite、Opus、转码与浏览器逻辑，不调用在线模型。

```powershell
$env:VOICE_OPUS_DLL_DIR = "$env:CONDA_PREFIX\Library\bin"
python -m pytest -q
python -m compileall -q src scripts
git diff --check
```

有 ESP32、模型和有效服务配置后，再逐项人工完成以下六项；没有硬件时不得把它们标记为已通过：

1. ESP32 OTA 指向 `http://<电脑局域网IP>:8003/xiaozhi/ota/`，成功取得 v1 WebSocket 地址并完成 hello。
2. 连续完成三轮语音对话，第三轮回答能使用前两轮上下文。
3. 播报过程中发送中断，旧音频立即停止，且可以马上开始下一轮。
4. 重启 Server 后，同一设备仍能读到历史消息或摘要。
5. 第二台设备无法读取第一台设备的消息或摘要。
6. 使用第 9 节 API 查询、追加并清除指定设备的记忆，结果与 SQLite 持久化一致。

仓库中的离线集成测试会启动真实 HTTP/WebSocket 监听器，使用真实 SQLite 和 Opus、Fake ASR/LLM/TTS，覆盖 OTA、hello、手动语音流、持久化、设备隔离与 abort；它不能替代以上真机验收。
