# Deskbot Voice 部署、演示和签收

适用于 Linux 单机、单进程、小智 WebSocket v1。服务负责 16 kHz 单声道 Opus 上行、Silero 端点、SenseVoice、对话和工具、SQLite、24 kHz Opus 下行，帧长 60 ms。固件负责录放音、回声处理、插话清队列和实际动作。团队通用协议与固件均未在本次改动中迁移。

[开发断点和逐项证据](delivery.md) · [Windows 安装](../README.md) · [测试台操作](local-testing.md) · [设备计时](../../../docs/voice-device-timing-and-acceptance-2026-11-04.md) · [草稿 PR](https://github.com/ysysysy123/Deskbot/pull/10)

## 一、独立准备

以下命令从仓库根进入服务目录。运行账号需要独立的可写 data 目录，模型只读即可。先确认当前分支和端口归属，已有服务使用相同端口时不要重复启动。安装步骤用于新环境。

```bash
cd server/voice
git status -sb
command -v ffmpeg
python3.11 -m venv "$HOME/deskbot-voice-env"
source "$HOME/deskbot-voice-env/bin/activate"
python -m pip install torch==2.2.2 torchaudio==2.2.2 --index-url https://download.pytorch.org/whl/cpu
python -m pip install -r requirements.txt
python -m pip check
umask 077
mkdir -p data
test -e config.yaml || cp config.example.yaml config.yaml
test -e .env || touch .env
```

需安装系统 libopus 和 FFmpeg。Ubuntu 对应 libopus0、ffmpeg。也可在独立 Conda 环境预装 Python 3.11、CPU 版 PyTorch 与 torchaudio 2.2.2，再执行 pip 安装应用依赖。CPU 组合参考 [PyTorch 版本表](https://pytorch.org/get-started/previous-versions/)。运行时工作目录固定为 server/voice，相对路径基于工作目录。模型和音频不在 Git 中，向团队取得授权副本。

| 配置 | 操作 |
|---|---|
| 模型 | VOICE_ASR_MODEL_PATH 指向含 model.pt 和配置等文件的完整 SenseVoiceSmall 目录。VOICE_VAD_MODEL_PATH 下应有 src/silero_vad/data/silero_vad.onnx |
| 对话 | VOICE_LLM_BASE_URL 为 OpenAI 兼容接口前缀，VOICE_LLM_MODEL 必须是端点上实际可用的模型。默认本机 11434/v1，不随项目安装。密钥只放 VOICE_LLM_API_KEY |
| 发声 | tts.provider 默认 edge，需要联网。离线用 command，tts.command 读 UTF-8 标准输入，输出裸 PCM，24 kHz 单声道 s16le。无本地引擎时仅运行下方隔离演练。离线时设 VOICE_MUSIC_ENABLED=false |
| 存储 | 默认 data/memory.db，SQLite WAL。不同设备使用不同标识，复用标识会访问已有记忆。数据库目录和日志限运行账号访问 |
| 工具 | 默认关闭。需要时设置 VOICE_MCP_ENABLED=true，先只开放所需白名单。照片解读还要设置 VOICE_VISION_ENABLED、VOICE_VISION_MODEL，按需设置 VOICE_VISION_BASE_URL、VOICE_VISION_API_KEY。只有两者端点一致时才回退到文字密钥，改用其他端点时单独配置视觉凭据 |

系统环境优先于 YAML 同目录的 .env，再到 config.yaml 和程序默认值。空环境变量也能覆盖 YAML。只在本机编辑密钥，设备用 VOICE_AUTH_TOKEN，管理用不同的 VOICE_MEMORY_ADMIN_TOKEN。禁止在 YAML、命令参数、PR、日志附件里放真实凭据。首次自检先看监听和认证，勿直接复用旧机器上的配置。

## 二、无付费验收

准备一段获准使用、约两秒、结尾无长静音的合成普通话，存为 data/sample.wav。不要使用个人录音。输出使用独立目录。

```bash
python run.py --check
OUT=$(mktemp -d)
python scripts/smoke_runtime.py data/sample.wav
CUDA_VISIBLE_DEVICES="" OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1 HF_HUB_OFFLINE=1 MODELSCOPE_OFFLINE=1 \
  python scripts/benchmark_voice_server.py data/sample.wav --offline --warmup 1 --repeat 30 --json "$OUT/offline.json"
python scripts/check_vad_endpoints.py data/sample.wav --json "$OUT/vad.json"
```

- --check 仅查包、模型文件、Opus 初始化、所选合成命令或 FFmpeg、配置端口重复与存储访问权限。返回 0 通过，1 有失败项，2 参数或配置错误。端口占用、权重内容、网络连通性另验。
- smoke_runtime.py 仅使用传入配置的本地模型路径，在临时目录和端口启动独立进程。通过 --check --release 和 --probe 后，同连接完成十轮手动音频并用 SIGTERM 退出。脚本复用端口和临时 SQLite 启动第二个进程，重新探测并追问一轮。回环对话服务核对请求中的历史顺序和内容，缺失或错序即失败。输出的启动时间从创建子进程前算到探针通过，含每秒一次的启动检查和探针开销。合成命令输出一帧静音，听感另验。
- --offline 跑真实 Silero、SenseVoice、WebSocket、Opus 和 SQLite，逐帧发送，模拟对话及合成。首包计时从文件末帧发出算起，文件内的尾部静音会缩短剩余端点等待。去掉 --offline 会调用配置的真实服务，须单独授权。
- 纯代码回归用独立测试环境，安装 requirements-test.txt、系统音频库和 Node 22。先运行 python -m pytest -q 和 node --test tests/browser/local_test.test.cjs，再运行 DESKBOT_SOAK_TURNS=250 python -m pytest -q -s tests/integration/test_delivery.py。最后一条使用四路模拟设备，失败即停，成功输出延迟分布。长稳可增大每路轮数。

## 三、启动与网络边界

| 场景 | 条件 |
|---|---|
| 本机调试 | 示例绑定回环。8000 为 WS，8003 为 OTA/健康/照片，8004 为私有管理，8006 为可选测试台。测试台可代理管理请求，只允许本机可信用户访问，不转发 |
| 受控实验室 | 设备须有已配发的 bearer，auth.mode=bearer、auth.ota_include_token=false。显式设置 server.host、server.ota_host 为实验网接口地址，设置 server.public_websocket_url 为设备可达的 ws://主机:8000/xiaozhi/v1/，OTA 为 http://主机:8003/xiaozhi/ota/。限制来源，明文链路只用于隔离实验网，未配发凭据先找设备负责人 |
| TLS 代理 | 后端只绑定回环，外部地址 wss://域名/xiaozhi/v1/。使用 [Nginx](../deploy/nginx.conf.example) 或 [Caddy](../deploy/Caddyfile.example) 示例，设置证书、来源策略、频率限制和超时，只开放 TLS 端口。照片上传路径 /mcp/vision/explain 使用同一 HTTPS 域名与端口，未启用视觉时可省略。禁止代理管理和测试台。外网开放另行评审 |

设备凭据当前为共享 bearer，Device-Id 仅用于路由和记忆分区。allowlist 只筛选声明的 ID。团队签收要求 bearer、OTA 不返回凭据、管理仅回环。发布自检不覆盖 TLS、防火墙和固件凭据配置。旧配置如果监听所有网卡且没有鉴权，先在隔离环境修正并安排授权变更窗口。

```bash
# 发布前必须通过。仅本机调试可用 --check。
python run.py --check --release
# 由获准的操作人在空闲端口启动
python -u run.py --config config.yaml
# 在另一个同环境终端检查
python run.py --probe
curl -fsS http://127.0.0.1:8003/health
curl -fsS http://127.0.0.1:8003/readyz
```

如果只绑定实验网接口，curl 使用对应地址。/health 返回 ok 表示 HTTP 存活，/readyz 返回 ready 表示本地模型和监听初始化完成。--probe 同时检查 HTTP 状态和 v1 hello，使用保留标识 deskbot-health-probe。allowlist 调试时要包含该标识。三项都不发起真实对话。

使用 bearer 时，探针先确认匿名握手被服务端以 1008 拒绝，再带凭据验证握手。配置要求 OTA 不发凭据时，探针还会读取设备发现响应，检查 websocket 中没有 token 字段。若自检通过而探针报告 FAIL voice 或 FAIL ota，先核对当前监听进程是否仍在使用旧配置，再查对应接口。不要记录发现响应正文。探针只连接配置中的后端监听地址，设备到代理的链路另验。

可选 [systemd 模板](../deploy/deskbot-voice.service.example) 使用前按实际账号、环境和工作目录调整。它在启动前执行发布检查，应用自行读取 .env。由管理员核对后安装，避免与桌面启动器同时接管。前台用 Ctrl+C 正常退出，服务管理器发 SIGTERM。异常连续重启会触发启动限制，先查失败原因。

## 四、故障定位和恢复

| 现象 | 首查与处理 |
|---|---|
| 自检失败或启动后退出 | 确认工作目录、解释器、pip check、FFmpeg 路径、模型完整性。端口冲突用 ss -ltn 检查，保留已有进程，改隔离配置再试 |
| HTTP 通而握手失败 | 核实设备凭据、WS 路径、会话上限和代理 Upgrade。检查 OTA 广播地址是否能从设备所在网络访问。不要把含凭据的 OTA 响应贴进工单 |
| 无识别、提前断句 | 查看 no_input 和设备音量。先用固定样本跑端点脚本，再比麦克风。不要只为缩短等待就下调 600 ms |
| 识别正常但无声 | 对照 error_stage、first_text_ms、first_pcm_ms、first_audio_ms，区分模型等待、合成或转码、设备排队。命令合成只输出 PCM，进程错误保留退出码。修复后复测同连接下一轮 |
| 动作未确认 | 现场优先确保设备停止，检查工具声明、回执与连接。移动结果未知时服务端会尝试停止。主动停止被拒绝、超时或缺少确认时，同一会话也会阻止移动和转向，直到收到成功停止回执。重连会新建会话，需另行核对物理状态。禁止把回执当成实际位移 |
| 拍照失败 | 核对 MCP 与视觉开关、权限、端点和认证。401 查凭据，413 查 4 MiB 图片和 8 KiB 问题，503 查视觉开关，502 查上游。只用获准的测试图 |
| 重启后记忆异常 | 查账号、目录权限、磁盘余量、数据库位置和设备标识。禁止直接删库。变更前用 SQLite 在线备份或停写后备份数据库及 WAL，先在副本验证恢复 |

前台日志走标准错误，systemd 下按实际单元名用 journalctl -u deskbot-voice.service 查看。仅在本机保留原始日志。交接只附场景、样本数、分位数、失败环节与去标识结论。原始串口、对话、图片、数据库、.env 和绝对路径不上传。回退前保留当前代码、配置与数据副本，经负责人批准切回上一已验版本，先用数据库副本跑自检、探针、三轮对话和重连，确认兼容再恢复流量。

## 五、团队验收单

每次填写日期、候选分支和 PR 检查序号、操作者角色、板型与固件版本、接线、供电、网络、模型与音量。每一项填成功数/总数、失败原因、证据位置和复测状态。未测留空。仅获得相应授权后打开麦克风、相机、运动、外部服务或变更设备网络。

| 阶段 | 演示步骤和通过条件 | 记录 |
|---|---|---|
| 软件基线 | 新环境自检、进程演练、全套回归、四路和自动语音基线，关联 PR 的 CI 通过 | 见交付记录 |
| M2 真实语音 | PC 先验证授权端点和播音，再用 ESP32 连续十轮问答。穿插短句、停顿、追问，反馈状态正确，逐轮听到完整回复 | 待实机 |
| M2 延迟 | 30 次短问答，按下表标注外录。另记服务端和设备分位数，每次标注首字是否缺失 | 待实机 |
| M3 工具 | 先查询状态和传感器，再测经硬件负责人许可的受限动作及停止。否定和组合请求无意外动作，照片只用约定测试场景，核对真实设备回执 | 待实机 |
| M4 故障 | 同一设备断网重连可继续问答，等待静音超过两分钟再开口，播放尾音和连续两轮插话可恢复。隔离测试环境模拟模型失败和重启，记录恢复耗时与残留音频 | 待实机 |
| M4 换人 | 另一成员按手册独立配置，持续演示 30 分钟。先问答，再插话、工具、断线恢复、重连追问，最后检查日志和会话回收。无崩溃、卡死、串话或错误动作 | 待换人 |
| 评审 | Voice 与设备负责人确认 PR、硬件影响和残留风险。恢复策略经过授权演练。签收前保持草稿 | 待评审 |

**外录测量**。创建空表，使用同一份录音时间轴的整数毫秒。reply 从人声结束到扬声器首声，interrupt 和 interrupt_loud 从插话开始到旧语音实际停音，echo 仅播放机器人语音观察误触发，留空时间列。每行结果填 ok 或 failed，漏答、切掉首字、残音、未停止、回声误触发均记失败。缺测保留空行。普通和较高音量插话各 10 次，每组 P95 至多 300 ms，回声 10 次无误触发。首声至少 30 个有效样本，先记录分布。样本数是本轮建议下限，按实测扩充，保存失败记录。

```bash
OUT=$(mktemp -d)
python scripts/check_acoustic_acceptance.py "$OUT/trials.csv" --template
# 填表后执行，返回 1 表示有失败、缺测或超标
python scripts/check_acoustic_acceptance.py "$OUT/trials.csv"
python scripts/summarize_device_timings.py /path/to/serial.log --json "$OUT/device.json"
python scripts/summarize_voice_timings.py /path/to/voice.log --output "$OUT/server.json"
```

**定位延迟**。外录、设备单调时钟、服务端流水线分别统计，按 turn_id 关联，禁止直接跨时钟相减。汇总脚本不会替你判断实际动作或听感。仅在有预算和授权时用同一组固定输入做真实网络服务的前后各 30 轮对照，记录请求数、失败数、P50/P95、整轮耗时和试听。历史首包 P50 降低 20% 是优化目标，尚未验收。

**交接顺序**。先在 PR 核对最新检查，取得现场授权后选定隔离测试机、板卡和凭据，再从本表第一个待验场景执行。把脱敏统计、失败归因与下一步追加到交付记录。发现失败先保留证据并补回归，复测后才变更状态。
