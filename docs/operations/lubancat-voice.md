# LubanCat 语音终端

Logitech C310 采集单声道 16 kHz 音频。Sherpa-ONNX 在板上检测「你好宁宁」。待命音频只保留在循环内存，命中后才与 Runtime 建立 WebRTC，回送句首缓冲。Runtime 在 VAD 开始后连接回环 wxtype，边接收边转写。只有 WeType 定稿可以提交对话。

## 安装

1. 在 Runtime 主机运行只监听回环的 wxtype。wxtype 使用微信输入法云端。源码服务器[默认关闭实时语音](remote-client.md#远程语音)。在服务器私有 `server.env` 中设置 `CHATWAIFU_REALTIME__ENABLED=true`，将 `CHATWAIFU_REALTIME__WETYPE_PORT` 设为实际端口。代理启用鉴权时，用 `CHATWAIFU_REALTIME__WETYPE_TOKEN` 配置同一个令牌。核对 `runtime.toml` 的 `[realtime]` 保持默认的 `input_sample_rate = 16000`、`echo_enabled = false` 和 `ice_transport_policy = "all"`，然后重启 Runtime。板端回声消除可单独配置。
2. 终端沿用桌宠连接配置，绑定当前主人私聊。旧版桌宠可用 `voice.toml` 中的 `session_id` 指定主人私聊。
3. 将 [终端文件](../../deploy/lubancat/) 安装到 ~/.local/share/chatwaifu-voice/current。在同级 venv 安装 requirements.txt。模型选 [Sherpa-ONNX WenetSpeech 中文 KWS](https://k2-fsa.github.io/sherpa/onnx/kws/pretrained_models/index.html#sherpa-onnx-kws-zipformer-wenetspeech-3-3m-2024-01-01-chinese) 的 epoch 12 INT8 版。
4. 在桌宠配置目录保存 voice.toml。运行 pactl list short sources 确认完整 C310 节点名。C310 当前以 25.5 dB 硬件增益运行，待命时应用有界自适应增益。关键词文件为「你好宁宁」配置了连读发音和单独门限。将 chatwaifu-voice.service 安装到用户 systemd，重新加载并启用。需要在登录前启动时启用用户 linger。桌宠麦克风按钮可静音。

```toml
source = "<C310 source from pactl list short sources>"
model = "/home/cat/.local/share/chatwaifu-voice/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
keywords = "/home/cat/.local/share/chatwaifu-voice/current/keywords.txt"
output = "xiaoai"
live_enabled = false
```

小爱模式由 ChatWaifu 生成回复，HA 调用指定音箱的原生文本播报，音色由小爱决定。HA 在 configuration.yaml 的 cw2_home.xiaoai_speaker 中设固定音箱实体，Runtime 启用 CHATWAIFU_HOME_ASSISTANT__XIAOAI_SPEAKER_ENABLED。使用 execute=false。小爱接口接受请求后，终端按预计发音时长暂停送音，再留 8 秒接追问。实际出声须现场核对。

本地模式设 output 为 local，用 sink 指定 Pulse 输出节点。省略时跟随服务启动时的默认输出。实测扬声器和 PipeWire 回声消除后可启用 live_enabled。说「陪我聊聊」切换到 GPT‑Live，需要 Runtime 已启用 Live 和出网授权。说「结束聊天」或 30 秒空闲结束通话。

## 外放音乐的回声参考

在本地输出模式下，可在板端 voice.toml 选择音箱混音作为回声参考。

```toml
output = "local"
echo_cancel = true
echo_reference = "speaker_monitor"
wake_playback_fallback = true
```

将 AirPlay、DLNA 和 CW2 语音的音频送至同一个实际立体声输出。可用 `sink` 固定 CW2 的物理输出，也可省略该项以使用系统默认设备。启用后通过 `pw-link -l` 确认 `cw2_voice_monitor_reference` 的两路输入来自所选音箱的 monitor 端口，并确认清理后的单声道 `cw2_voice_monitor_capture` 进入语音进程。这样直接播放到同一个音箱的投歌、提示音和回复都会出现在回声参考里。

播放中漏过唤醒词时，启用 `wake_playback_fallback` 可用原始 C310 辅助唤醒。只有处理后的麦克风同时出现近端人声迹象、且音箱参考没有同一唤醒词时，才接受备用结果。等待音箱参考确认约 350 毫秒。清理后的音频继续送给对话和转写。

使用系统默认输出时，切换音箱会让 systemd 重启语音终端，并把麦克风与新音箱重新配对。切换时可能中断当前通话。选择固定 `sink` 时，其他播放服务也应路由到该设备。参考线路断开时终端会关闭采集并由 systemd 重启。需要回到原有 CW2 语音参考路径时，可设置 `echo_reference = "voice_output"`。

语音终端分别等待转写和生成回复。转写完成后进入生成回复阶段，给模型和语音合成留出独立的等待时间。需要额外确认的工具在无确认入口的语音终端会返回权限结果。鲁班猫已配置音乐能力时，「现在几点了」读取板上本地时钟后直接生成语音回复。

## 3588 桌宠状态栏

在当前工作树的 `apps/web/public/vendor/live2d` 准备已授权的 Cubism Core、渲染桥接脚本和宁宁模型资源，再运行 `pnpm --filter @chatwaifu/web build:desktop`。在 `apps/web/dist/desktop/vendor/live2d` 核对这些文件和模型引用的贴图。使用 Cargo 直接编译 ARM64 发布二进制时加上 `--features tauri/custom-protocol`，让 Tauri 从 `apps/web/dist/desktop` 内嵌界面。省略该特性时，桌宠会尝试连接本地开发服务器。切换后，检查物理显示器上的宁宁模型和「待命 · 你好宁宁」，并核对桌宠已绑定当前主人会话。语音服务和桌宠分别由 `chatwaifu-voice` 与 `chatwaifu-desktop` 用户服务管理。

全屏 Web 在板端使用 `VITE_CW2_LOCAL_WAKE_FEEDBACK=1 pnpm --filter @chatwaifu/web build:web`。本机代理只在 `127.0.0.1` 给该页面提供 `/_cw2_voice_status`，映射到 `voice-status.json` 并关闭缓存。从开始连接到收音、转写、播放和等待追问期间，屏幕边缘持续亮起；回到待机、静音、离线或错误状态后熄灭。

## 桌前与床位唤醒对比

先记录摄像头当前摆位，再移至不受显示器遮挡且远离出风口的位置。在两个位置各留出桌前、床上、安静、风扇开启的独立样本组。每个正例 WAV 只说一次「你好宁宁」或「你好宁宁，几点了」，片尾留至少一秒。负例包含电视、普通对话、近音词和风扇声。录真人样本时可通过桌宠按钮暂时静音，避免触发真实对话。录音工具直接读取指定 C310，在板上保存 WAV。

```bash
cd ~/.local/share/chatwaifu-voice
config=~/.config/local.chatwaifu.next/voice.toml
corpus=~/cw2-wake-samples
venv/bin/python current/wake_eval.py --config "$config" record "$corpus/positive/bed-quiet" --trials 20
venv/bin/python current/wake_eval.py --config "$config" record "$corpus/negative/tv/sample.wav" --seconds 1800
venv/bin/python current/wake_eval.py --config "$config" score "$corpus"
venv/bin/python current/wake_eval.py --config "$config" score "$corpus" --raw
venv/bin/python current/wake_eval.py --config "$config" score "$corpus" --denoise "$PWD/gtcrn_simple.onnx"
venv/bin/python current/wake_eval.py --config "$config" score "$corpus" \
  --model "$PWD/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20" \
  --model-suffix=-epoch-13-avg-2-chunk-16-left-64.onnx
```

评分命令可组合 `--raw`、`--denoise`、`--model` 和 `--keywords`。按场景查看命中数、负例误触发次数、输入电平和回放速度。检测时间以 WAV 开头为基准。调门限时复制关键词文件，用 `--keywords` 传入实验副本。对照组使用同一批 WAV，另用独立样本验收。目标为桌前至少 19/20、床位至少 18/20，安静和风扇场景各测一组。累计 8 小时负例最多误触一次，并现场确认连说命令时保留句首。

候选使用 [GTCRN 模型](https://github.com/k2-fsa/sherpa-onnx/releases/download/speech-enhancement-models/gtcrn_simple.onnx) 和 [Sherpa 中文／英文 KWS](https://k2-fsa.github.io/sherpa/onnx/kws/pretrained_models/index.html)。GTCRN 只处理待命时送入唤醒模型的音频，命令采集和通话内的结束词继续读取原路径。在胜出配置对应的 `voice.toml` 设置 `wake_gain = false`、`wake_denoise_model = "/绝对路径/gtcrn_simple.onnx"` 或修改 `model` 与 `wake_model_suffix`。省略可选字段时使用 WenetSpeech 原文件名、开启原增益并关闭降噪。发布前备份配置和 `current` 指向，重启用户服务后核对 `standby`，用真实语音再验一次。回退时恢复这两项并重启服务。

可在 `voice.toml` 末尾添加可选的 `[standby_wake_model]` 表，按主模型的格式设置 `model`、`keywords` 和 `wake_model_suffix`。第二个模型仅在待机时处理同一份音频，词表只列「你好宁宁」。任一模型命中后清空两边的解码状态，通话内的「结束聊天」沿用主模型。移除这个表并重启语音服务即可恢复单模型。

采集人在不同位置的样本时，让说话人在就位后掌握开始信号；即时聊天消息可能晚于板端的录音窗口。先用离线语音活动检测核对 WAV 中的人声段，再和板端唤醒时间对齐。未收清人声的录音单独记录，不计入唤醒召回率。

## 家居与回退

现有灯具授权文件与设置接口继续承载逐实体和逐动作授权。Runtime 可配置 home_assistant.climates 和 home_assistant.covers，HA 用集成配置或 cw2_home.extra_entities 列出相同实体。新增设备初始无授权。对已提交的清晰单设备语音指令，Runtime 可直接解析并通过有审计的家居 Skill 派发。例如「开走廊灯」「把空调设到 24 度」「把窗帘打开一半」。较复杂的指令交给模型选择工具。窗帘会区分正在移动和到位。连接中断后先查询状态。

异常时先停板上服务。Runtime 可切回上一部署版本、停用专用配置后重启。HA 配置和组件可从升级前备份恢复。验收分开记录真人唤醒、语义定稿、音箱出声和设备实际动作。
