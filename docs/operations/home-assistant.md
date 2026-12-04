# Home Assistant MCP 接入与验收

日历与提醒事项使用用户已有的 Google/Apple 服务。Home Assistant 只承担家居控制。

## 宁宁的日常家居对话

Web 和桌面的日常麦克风显式请求 `cascade`，失败时可重试。鲁班猫的普通唤醒也进入级联。识别定稿后，明确指令由家居 Skill 校验并执行，回执经过当前角色的 TTS、表情、打断和播放链路。连续通话在主人选择 GPT‑Live 后开启，通话中可调用同一项家居能力。旧版 OpenAI Realtime 只提供其原有的只读工具。

“我有点热”进入角色对话。已知所在房间时，Runtime 可以读取该房间已授权的温湿度，将本轮事实交给 `chat`。房间未知时，宁宁可以先问所在房间。设备提议保留在当前会话最多两分钟，只有紧接上一轮、已向主人展示或播放的提议能用“好”确认。设备同名或多个选项仍需明确选择。派发前复查授权，撤销及失去当前轮次立即生效。

日常语音和文字共用模型设置中的 `chat` 角色。当前家庭配置选用 `gemini-4-hydrogen-xhigh`。回退时分别恢复主聊角色原有模型和语音连接模式。设备名、实测值和设备回执按数据处理，角色模型只负责表达。

### 级联语音先回应感受

主人在通话中说“我有点热”“有点冷”或“好闷”时，宁宁可以先用当前角色声线接一句。已定稿的主人轮次通过入口检查后，Runtime 并行启动开场回应和原有家居查询。小模型只看到角色名、语气、冷热感受和几句备选口语。读数、设备目录、历史对话和工具都留在原有路径。每项传感器读取仍复核授权。

读取结束后，主聊模型可以在第一句语音合成期间组织回答。设备回执和第一句音频都就绪后，主聊有 1.5 秒给出一段可朗读的文字。超时或首段失败时，宁宁直接读出本次设备回执，沿用当前轮次的确认问题。房间未知时她会先问所在房间。打断会取消本轮仍在等待的查询、模型和播报。

`home_assistant.voice_ack_model` 默认取 `auto`。当前 Hydrogen 主聊使用同一网关的 `gemini-3.5-flash-lite` 选择开场语，小模型最多等 2.2 秒。其他主聊默认使用本地短句。此项可以填写同网关模型名，或设为 `local` 直接使用本地短句。普通闲聊、明确控灯指令和 GPT‑Live 连续通话继续使用各自的会话路径。

## 当前边界

Runtime 的 MCP Host 已支持 Streamable HTTP。私网目标需要操作员在服务器配置中列出精确来源，连接本身还需开启 `allow_remote`。配置默认为空；这项改动不会自动连接 HA 或改变设备状态。

在 `runtime.toml` 已有 `[security]` 表中合并：

```toml
[security]
mcp_private_origins = ["http://10.78.78.115:8123"]
```

也可用服务器环境变量 `CHATWAIFU_SECURITY__MCP_PRIVATE_ORIGINS='["http://10.78.78.115:8123"]'`。修改后重启 Runtime。只接受 RFC1918 IPv4 字面地址，匹配协议、IP 和端口；不能配置通配符、DNS 名、路径、凭据或 metadata/link-local 地址。

## 接入步骤

1. 从常驻 Runtime 所在机器确认能访问 HA。以 Runtime 主机的连通性为准。2026-11-30 将正式连接切到 HA 的 NetBird 设备地址，旧 LAN 地址从 Runtime 主机访问超时。
2. 在 HA 的设备与服务中添加官方 Model Context Protocol Server 集成，选择对 AI 暴露的设备。
3. 在 ChatWaifu 现有 MCP 管理页添加 Streamable HTTP 连接：URL `http://10.78.78.115:8123/api/mcp`，开启远程访问，network policy 为 `allow`、sandbox 为 `disabled`。HA 访问令牌只填秘密输入框，由 Runtime 的秘密存储保管。
4. 测试连接和发现工具，先读状态。保持现有 Skill 权限、调用确认与主人私聊限制。
5. 用用户选定的一盏灯验证控制与状态回读，再扩大实体范围。不要以工具调用成功代替真实灯具确认。

撤销接入时禁用/删除 MCP 连接，并清除服务器允许项。已建立连接的配置策略以 Runtime 启动时为准，移除允许项后重启使现有连接关闭。HA 侧也可撤销令牌或取消暴露实体。

## 协议兼容性与意图路由

- **MCP 资源模板发现兼容**：实测 Home Assistant 2026.9.3 在正式 Runtime 连接中协商 MCP 协议 `2025-11-25`，支持 `resources/list` 并返回静态 assist-context 资源，但未注册方法 `resources/templates/list`（响应 JSON-RPC `-32601 Method not found`）。此前独立探测使用的协议为 `2025-03-26`。Runtime 在 `_list_resource_templates` 仅针对首分页捕获 `-32601` 并返回空列表；保留所有其他错误码、分页启动后的错误、必选列表方法以及超时/取消，防止全量发现被阻断或局部失败静默漏报。
- **智能家居中英文语义归一化**：针对 HA 工具英文字符描述（如 `intent__HassTurnOn`、`light__HassLightSet`、`climate__HassClimateSetTemperature`、`homeassistant__GetLiveContext`），在 `RuntimeSkillRouter` 对称扩展中英文概念词表（设备开关、亮度控制、空调/温度调节、设备状态查询），支持驼峰命名分词与短语匹配。按工具元数据为中文控制与状态问询提供相关候选；通用词匹配不等于完整意图理解，具体目标与操作仍由模型选择，执行仍经权限与确认。HA 状态工具的实际描述也提及天气，可能在天气查询中成为只读候选。所有投影工具保留严格的本地确认（`confirmation_required=True`）、权限校验、副作用分级以及 `cw_` 不透明命名。

## 验证记录

- 2026-09-22：已有 MCP 网络检查共 20 项通过，包括真实回环 SSE/Streamable HTTP 通信、DNS 固定、TLS 和新增的精确私网来源/拒绝越界场景；修改代码的 Ruff 与 Pyright 通过。真实 HA 工具发现和设备控制待网络与授权完成。
- 2026-10-08：针对 HA `-32601` 资源模板方法缺失与中文意图路由完成针对性修复与回归验证：
  - MCP 连接发现回归测试 9 项全部通过（验证首分页缺失模板方法时保留工具/静态资源/提示词、其他错误码与分页后错误严格失败、常规分页与必选方法不受影响）。
  - RuntimeSkillRouter 路由回归测试通过（验证中文开关、调光调亮、温控、状态查询，以及英文 `turn the light on/off` 召回；未启用技能排除、测试中的无关问询排除、调用确认与权限边界保留）。
  - MCP、Runtime Skill 与能力发现定向回归共 **167 项通过**；修改的 Python 文件通过 Ruff 格式与 lint 检查、严格 Pyright 类型检查，`pnpm build:web` 通过。
  - 常驻服务器部署版本 `home-assistant-mcp-20261008`：复制原 `bubble-typing-20261007` 部署源码，仅覆盖 `runtime_skills/host_connections.py` 与 `runtime_skills/agent_router.py`；其余 265 个 Runtime 文件保持原部署版本。服务重启后健康状态 `ok`，连接状态 `ready`。Web 仍使用 `chat-clean-interface-20261008`。
  - 正式连接成功发现 **24 个工具、1 个静态资源、0 个资源模板、1 个提示词**；访问令牌在 Runtime 本地秘密存储中保管，不回显到浏览器。
  - 真实模型会话输入“走廊灯现在开着吗？请查询实时状态。”，模型调用 `homeassistant__GetLiveContext`；经一次性确认后获得 `off`，回答“我查了一下，走廊灯现在是关着的哦。”。
  - 对走廊灯执行一次开灯与关灯验收：初始状态 `off`，`intent__HassTurnOn` 后 HA 回读 `on`，`intent__HassTurnOff` 后 HA 回读 `off`。最终恢复原状态，测试会话已关闭。每次调用使用一次性确认，没有授予永久执行权限。
  - **验证边界**：已验证常驻 Runtime、真实 HA MCP、模型工具选择、单灯控制及 HA 实体状态回读；未观察灯具实际发光，也未验收其他设备、QQ/微信渠道或实时语音会话。工具成功与实体状态回读不等同于现场物理观察。

官方文档：[MCP Server](https://www.home-assistant.io/integrations/mcp_server/)。

社区参考：[Cannot connect Claude or Cursor to HA MCP_Server](https://community.home-assistant.io/t/cannot-connect-claude-or-cursor-to-ha-mcp-server/874621)。该帖讨论旧版 SSE 代理配置，与本次 `resources/templates/list` 缺失不是同一故障；本次修复依据实际 HA 响应与 Runtime 回归测试。

## 授权后直接控制灯光

新接入由 CW2 的设置和内置 `home.light` Skill 管理，权限精确到实体和动作。部署分三阶段，先确认文字控灯，再启用 Assist，最后启用 CW2 语音。家庭设备由 HA 管理，当前四盏候选为主灯、走廊灯、窗边氛围灯和床底灯。灯带 2 待核对实物。屏幕挂灯的五个相对控制按钮留到单独验收。

### 文字对话

1. 先验证 Runtime 自身的 `/v1/runtime/health`，再从常驻 Runtime 主机验证 HA 私网入口。2026-11-29 验证了现有 NetBird 设备地址可达 HA，HA 主机也能通过正式域名访问 CW2 HTTPS。旧家庭 LAN 地址从 Runtime 主机访问超时。
2. 将 [cw2_home 集成](../../deploy/home-assistant/custom_components/cw2_home) 安装到 HA 的 `custom_components/cw2_home`，重启 HA，然后在设备与服务中添加 **ChatWaifu NEXT**。输入一个单独生成的 32–128 位字母数字密钥，以及首批四个 `light.*` 实体 ID。实体在 HA 中还要向 Assist 暴露。ESPHome 灯带 1 对应窗边氛围灯，灯带 3 对应床底灯。
3. 合并以下设置到服务使用的 `runtime.toml`，按 HA 的实际实体 ID 填写四个条目。这些地址和实体 ID 都由操作员配置。

```toml
[home_assistant]
origin = "http://192.168.1.20:8123"

[[home_assistant.lights]]
entity_id = "light.hallway"
name = "走廊灯"

[[home_assistant.lights]]
entity_id = "light.bed_strip"
name = "床底灯"
aliases = ["床底灯带"]
brightness = true
temperature = true
```

将同一个设备控制密钥写入 Runtime 的私有环境变量 `CHATWAIFU_HOME_ASSISTANT__CONTROL_KEY`，重启 Runtime。HTTP 地址应在可信私网或加密隧道内，仅接受准确的私有 IPv4 来源。实际生产配置里加入主灯和窗边氛围灯，主灯只允许查询与开关，窗边氛围灯的能力与床底灯一致。

4. 在 CW2 **设置 → 智能家居** 勾选每盏灯可直接执行的动作并保存。也可先点「勾选全部已接入灯具的动作」，核对后保存。默认无授权。已有通用 HA MCP 连接通过一次性确认独立工作。切换到新入口后，可在 Runtime 禁用该 HA MCP 连接，避免对话同时选择两个 HA 工具。
5. 在主人私聊分别验收状态、开、关、调亮度及色温，并同时观察实物。测试「关所有灯」、不明确的「把灯带调暗」、撤销授权和设备离线。切断连接后先查询实际状态。关键词「所有灯」只覆盖此目录内按动作逐项授权的灯。
6. 要暂停控制，可在 CW2 清空授权，或禁用 HA 集成。切到不同 HA 实例前清空旧授权，再配置新目录和密钥。

### HA Assist

文字验收后，另外生成一个专用 Assist 密钥，通过 `CHATWAIFU_HOME_ASSISTANT__ASSIST_KEY` 交给 Runtime。需要其他角色时配置 `assist_character_id`。重新配置 HA 集成，填受信任的 CW2 HTTPS 来源、同一个 Assist 密钥和你的 HA 用户 ID。在独立的 Assist 配置中把对话代理选为 **ChatWaifu NEXT**，关闭该配置的优先本地处理，让指令经过 CW2 的设备授权。使用登录后的 HA 界面先验文字。设备身份或空用户上下文无法替代个人身份。

验收「打开床底灯」后接「调到 20%」，观察是否保持在同一个 Assist 会话。另用一个未绑定账号验证请求会被拒绝。切换当前 Assist 配置的对话代理可回退。

### CW2 实时语音

通过前两阶段后，将 `home_assistant.voice_enabled` 设为 `true` 并重启 Runtime。先用级联语音，再测 OpenAI Live。同一实体沿用已配置的动作权限。分别在动作发出前和发出后改口，再测试断线重连。以实物变化和 HA 回读为准，任何失去当前轮次的回复均不得进入旧通话播放。此开关默认关闭，可通过恢复为 `false` 回退。

## 按实物浏览与授权

升级 Runtime、Web 和 HA 的 `cw2_home` 组件后，打开 CW2 的「设置 → 智能家居」。目录通过专用密钥读取 HA 注册表。默认显示家电。电脑、打印机、网络及诊断可从「查找电脑与其他设备」搜索。设备详情同时显示 HA 能力、Assist 暴露、CW2 接入、已保存的逐动作授权和入口可用性。名称、房间、分类和常用程度保存在现有家居配置文件中，只影响发现。多路 ESPHome 灯具各自是一个照明回路，同一空调下的风速及风向实体归在同一台设备。

现有 `lights`、`climates`、`covers` 接入和权限继续有效。新增监测、独立空调选择器或挂灯按钮时，在 HA 的既有 `cw2_home` 配置下加入明确的实体与动作绑定。下面使用示例实体 ID。检查 HA 设备页的实体 ID 后再填配置。

```yaml
cw2_home:
  scoped_entities:
    sensor.bedroom_temperature: read
    sensor.bedroom_humidity: read
    select.bedroom_ac_fan: fan_speed
    select.bedroom_ac_vertical: vertical_swing
    select.bedroom_ac_horizontal: horizontal_swing
    button.lightbar_dim: dim
    button.lightbar_brighter: brighten
    button.lightbar_cooler: cooler
    button.lightbar_warmer: warmer
    sensor.printer_remaining_time: read
    sensor.ubuntu_cpu_load: read
```

合并同一个 `cw2_home` 节点下的既有 `extra_entities` 和 `xiaoai_speaker` 后，按 HA 的部署流程加载。所选实体还须向 Assist 暴露。最后由主人在 CW2 对每个所需动作保存授权。只有明确绑定的监测实体可读取。虚拟机的 `switch` 实体最多绑定 `read`，对应的开关、重启和关机动作都没有专用派发路径。新增灯具在 HA 的 CW2 集成名单中加入并暴露后，仍需在 CW2 授权，卧室群控只派发实际照明回路。

传统语音、主人文字和已绑定的 Assist 使用同一套设备解析。GPT‑Live 在允许调用工具时可以调用范围受限的家居入口。旧版 OpenAI Realtime 保留只读边界，需要控制家居时可选传统语音或 GPT‑Live。小爱继续使用独立播报接口。

海尔风速及风向返回 HA 原生选项，`保持制冷` 时核对原有及回读的模式。挂灯按钮只报告派发，亮度百分比需要设备提供可读状态。窗帘回读区分移动与到位。

「半小时后提醒我关空调」沿用提醒权限、目标终端和创建回执。「半小时后替我关空调」不会创建提醒或设备执行任务。后续如需设备定时执行，需要单独保存绑定设备、动作、到期时间和主人身份的可撤销授权，到期时复核当前权限及设备状态，以幂等标识派发并记录结果。
