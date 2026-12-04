import { HomeAssistantSettingsSection } from "../settings/HomeAssistantSettingsSection";
import { homeSettingsSearch } from "../settings/homeDeviceSearch";
import {
  MemorySettingsSection,
  ExtensionsSettingsSection,
} from "../settings/CommonSettingsSections";
import { ConnectionSettingsSection } from "./ConnectionSettingsSection";
import { AgentSettingsSection } from "../agent-settings/AgentSettingsSection";
import { AppearanceSettingsSection } from "./AppearanceSettingsSection";
import { ChannelsSettingsSection } from "../channels-settings/ChannelsSettingsSection";
import { CompanionSettingsPanel } from "./CompanionSettingsPanel";
import { DataSettingsSection } from "./DataSettingsSection";
import type { DesktopSettingsContext } from "./DesktopSettingsContext";
import { ModelsSettingsSection } from "./ModelsSettingsSection";
import { defineSettingsRegistry } from "./settingsRegistry";
import { VoiceSettingsSection } from "./VoiceSettingsSection";
import { PersonalAssistantSettingsSection } from "./PersonalAssistantSettingsSection";
import { KnowledgeSettingsSection } from "../settings/KnowledgeSettingsSection";

export const desktopSettingsRegistry =
  defineSettingsRegistry<DesktopSettingsContext>()([
    {
      id: "connection",
      group: "服务与维护",
      label: "连接与诊断",
      description: "运行方式与对话范围",
      icon: "models",
      component: ConnectionSettingsSection,
      keywords: ["密码", "令牌", "登录", "认证"],
    },
    {
      id: "appearance",
      group: "对话与声音",
      label: "桌宠",
      description: "窗口与显示",
      icon: "pet",
      component: AppearanceSettingsSection,
    },
    {
      id: "companion",
      group: "对话与声音",
      label: "陪伴",
      description: "唤醒、主动与休眠",
      icon: "companion",
      component: () => <CompanionSettingsPanel />,
    },
    {
      id: "voice",
      group: "对话与声音",
      label: "声音",
      description: "角色语音",
      icon: "voice",
      component: VoiceSettingsSection,
    },
    {
      id: "models",
      group: "服务与维护",
      label: "模型",
      description: "聊天、行为决策与记忆路由",
      keywords: ["Jev", "TypeSafe", "API Key", "预算"],
      icon: "models",
      component: ModelsSettingsSection,
    },
    {
      id: "channels",
      group: "对话与声音",
      label: "聊天与渠道",
      description: "QQ、微信、自由交流与回复节奏",
      keywords: ["打字", "延迟", "语音", "戳一戳", "群聊", "表情", "照片"],
      icon: "channels",
      component: ChannelsSettingsSection,
    },
    {
      id: "data",
      group: "服务与维护",
      label: "本地数据与模型包",
      description: "数据清理与 Worker Pack",
      icon: "data",
      component: DataSettingsSection,
    },
    {
      id: "agent",
      group: "工具与扩展",
      label: "工具与授权",
      keywords: ["Agent", "能力与任务", "工具权限"],
      description: "能力目录、可用范围与任务授权",
      icon: "data",
      component: AgentSettingsSection,
    },
    {
      id: "personal-assistant",
      group: "资料与日程",
      label: "日历账户与提醒设备",
      keywords: ["日程与提醒", "Google", "Apple", "配对"],
      description: "日历来源、默认写入位置与配对设备",
      icon: "companion",
      component: PersonalAssistantSettingsSection,
    },
    {
      id: "memory",
      label: "记忆与资料",
      description: "记忆建议、事实与来源",
      icon: "memory",
      group: "资料与日程",
      component: MemorySettingsSection,
    },
    {
      id: "knowledge",
      label: "知识图谱",
      description: "关系地图、记忆事项与来源",
      icon: "memory",
      group: "资料与日程",
      keywords: ["知识地图", "图谱", "关系", "来源", "冲突"],
      component: KnowledgeSettingsSection,
    },
    {
      id: "home-assistant",
      label: "智能家居",
      description: "Home Assistant 设备与动作授权",
      icon: "home",
      group: "智能家居",
      keywords: ["HA"],
      searchRequest: homeSettingsSearch,
      component: HomeAssistantSettingsSection,
    },
    {
      id: "extensions",
      label: "扩展与 MCP",
      keywords: ["扩展管理", "开发审批"],
      description: "Skills、插件和服务连接",
      icon: "plugin",
      group: "工具与扩展",
      component: ExtensionsSettingsSection,
    },
  ]);

export type DesktopSettingsSectionId =
  (typeof desktopSettingsRegistry)[number]["id"];
