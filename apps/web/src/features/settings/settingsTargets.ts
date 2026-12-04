type Destination = {
  id: string;
  section: string;
  label: string;
  detail: string;
  desktopDetail?: string;
  product?: "web" | "desktop";
  aliases: string[];
};

export const settingsTargets = [
  {
    id: "conversation-data",
    section: "data",
    label: "清理当前对话数据",
    detail: "核对会话、记忆与生成语音的清除范围",
    aliases: ["重置", "清空", "清空对话", "对话数据", "清除当前数据"],
  },
  {
    id: "model-packs",
    section: "data",
    product: "desktop",
    label: "本地模型包",
    detail: "Worker Pack · 安装与完整性校验",
    aliases: ["安装模型包", "校验模型包", "cwpack"],
  },
  {
    id: "dev-plugin",
    section: "extensions",
    label: "Local Echo 测试插件",
    detail: "扩展管理 · 插件开发测试",
    aliases: ["开发测试", "Local Echo", "测试插件"],
  },

  {
    id: "group-routes",
    section: "channels",
    label: "QQ群成员与回复权限",
    detail: "选择账号和群，核对允许回复的成员",
    aliases: ["群路由", "群成员", "谁可以让宁宁回复"],
  },
  {
    id: "rebuild-index",
    section: "models",
    label: "重建向量索引",
    detail: "向量模型 · 索引状态与重建",
    aliases: ["重建索引", "重新索引", "Embedding 索引"],
  },
  {
    id: "test-voice",
    section: "voice",
    label: "试听角色声音",
    detail: "语音服务 · 保存并试听",
    aliases: ["试音", "试听", "测试语音"],
  },
  {
    id: "calendar-target",
    section: "personal-assistant",
    label: "默认写入目标",
    detail: "选择 Google 日历、待办列表或 Apple 来源",
    aliases: ["默认日历", "默认写入位置", "默认待办", "写入目标"],
  },
  {
    id: "runtime-service",
    product: "desktop",
    section: "connection",
    label: "本地服务与模型资源",
    detail: "查看本地服务、休眠或唤醒模型",
    aliases: ["重启本地服务", "休眠", "唤醒模型", "服务维护"],
  },
  {
    id: "interaction-log",
    section: "connection",
    label: "单次互动诊断",
    detail: "查看当前服务的互动与交付事件",
    aliases: ["运行记录", "互动记录", "交付诊断"],
  },
  {
    id: "work-review",
    section: "agent",
    label: "委托与待核对事项",
    detail: "宁宁的委托 · 待核对、执行依据与时间线",
    aliases: ["待核对", "行动时间线", "核对结果", "执行记录", "任务文件"],
  },
  {
    id: "candidates",
    section: "extensions",
    label: "候选功能审批",
    detail: "扩展管理 · 审阅与启用具体版本",
    aliases: ["候选功能", "开发审批", "插件审批"],
  },
  {
    id: "avatar-lab",
    product: "web",
    section: "extensions",
    label: "Avatar Lab 角色实验室",
    detail: "独立开发页 · 渲染、动作、音频与事件",
    aliases: ["角色实验", "动作实验", "口型调试", "Avatar Lab"],
  },
  {
    id: "voice",
    section: "voice",
    label: "宁宁的声音",
    detail: "选择角色回答时使用的音色",
    aliases: ["音色", "声音", "角色语音", "换声音", "换音色"],
  },
  {
    id: "microphone",
    desktopDetail: "桌宠 · 检查本机输入方式",
    section: "voice",
    label: "麦克风与说话方式",
    detail: "选择输入设备或检查麦克风",
    aliases: ["麦克风", "话筒", "输入设备", "换麦克风"],
  },
  {
    id: "talk-mode",
    desktopDetail: "桌宠 · 查看唤醒与说话方式",
    section: "voice",
    label: "按住说话与自由对话",
    detail: "语音输入方式",
    aliases: ["说话方式", "按住说话", "语音响应方式", "自由对话", "开放麦克风"],
  },
  {
    id: "records",
    desktopDetail: "在浏览器打开 · 核对来源原文",
    section: "knowledge",
    label: "打开个人资料",
    detail: "记忆与事项 · 核对来源原文",
    aliases: ["收件箱", "原文", "出处", "资料", "事项", "来源"],
  },
  {
    id: "weixin-cadence",
    section: "channels",
    label: "微信回复节奏",
    detail: "微信 · 回复样式与发送节奏",
    aliases: ["打字", "打字速度", "分段", "回复节奏", "发送节奏", "延迟"],
  },
  {
    id: "qq-cadence",
    section: "channels",
    label: "QQ 回复节奏",
    detail: "QQ · 回复样式与发送节奏",
    aliases: ["打字", "打字速度", "分段", "回复节奏", "发送节奏", "延迟"],
  },
  {
    id: "audience",
    section: "channels",
    label: "谁能给宁宁发消息",
    detail: "消息渠道 · 交流与权限",
    aliases: ["权限", "授权", "自由交流", "自动回复"],
  },
  {
    id: "tools",
    section: "agent",
    label: "宁宁能使用哪些工具",
    detail: "能力与任务 · 能力与权限",
    aliases: ["权限", "授权", "工具权限"],
  },
  {
    id: "home",
    section: "home-assistant",
    label: "家居设备授权",
    detail: "选择房间、设备与允许的动作",
    aliases: ["权限", "授权", "家居权限", "家电权限"],
  },
] as const satisfies readonly Destination[];

export type SettingTarget = (typeof settingsTargets)[number]["id"];

export function findSettingTarget(id: string | null | undefined) {
  return settingsTargets.find((target) => target.id === id);
}

export function matchingTargets(query: string) {
  const term = query.trim().normalize("NFKC").toLowerCase();
  if (!term) return [];
  if (term === "权限" || term === "授权")
    return settingsTargets.filter((t) =>
      (t.aliases as readonly string[]).includes(term),
    );
  return settingsTargets.filter(
    (target) =>
      [target.label, target.detail, ...target.aliases].some((word) =>
        word.toLowerCase().includes(term),
      ) ||
      ((target.id === "qq-cadence" || target.id === "weixin-cadence") &&
        term.includes(target.id === "qq-cadence" ? "qq" : "微信") &&
        target.aliases.some((alias) => term.includes(alias))),
  );
}
