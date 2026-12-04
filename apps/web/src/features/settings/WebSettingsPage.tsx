import { DailyPanels } from "./DailyPanels";
import { dailyPath, workPageId } from "./dailyNavigation";
import { lazy, Suspense } from "react";
import { navigateWeb, useWebAddress } from "../../product/web/webNavigation";
import {
  findSettingTarget,
  settingsTargets,
  type SettingTarget,
} from "./settingsTargets";
import { HomeAssistantSettingsSection } from "./HomeAssistantSettingsSection";
import { homeSettingsSearch } from "./homeDeviceSearch";
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { AgentSettingsSection } from "../agent-settings/AgentSettingsSection";
import { ChannelsSettingsSection } from "../channels-settings/ChannelsSettingsSection";
import {
  getRuntimeContextRevision,
  subscribeRuntimeContext,
} from "../chat/runtimeEndpoint";
import { ModelsSettingsSection } from "./ModelsSettingsSection";
import { VoiceSettingsSection } from "./VoiceSettingsSection";
import { KnowledgeSettingsSection } from "./KnowledgeSettingsSection";
import { SettingsShell } from "./SettingsShell";
import {
  settingsContext,
  type CommonSettingsContext,
} from "./SettingsRuntimeContext";
import {
  defineSettingsRegistry,
  type SettingsSearchRequest,
} from "./settingsRegistry";
import { useSettingsRuntime } from "./useSettingsRuntime";
import {
  ConnectionSettingsSection,
  ExtensionsSettingsSection,
  MemorySettingsSection,
  ScheduleSettingsSection,
} from "./CommonSettingsSections";

const KnowledgePage = lazy(() =>
  import("../knowledge/KnowledgePage").then((m) => ({
    default: m.KnowledgePage,
  })),
);

import { ConversationDataSection } from "./ConversationDataSection";
const sections = defineSettingsRegistry<CommonSettingsContext>()([
  {
    id: "data",
    label: "对话数据",
    description: "清除当前会话、记忆与生成语音",
    icon: "data",
    group: "服务与维护",
    keywords: ["清空", "重置"],
    component: ConversationDataSection,
  },
  {
    id: "channels",
    label: "聊天与渠道",
    description: "QQ、微信、自由交流与回复节奏",
    icon: "channels",
    group: "对话与声音",
    keywords: [
      "延迟",
      "打字",
      "戳一戳",
      "群聊",
      "私聊",
      "语音",
      "权限",
      "表情",
      "照片",
    ],
    component: ChannelsSettingsSection,
  },
  {
    id: "models",
    label: "模型",
    description: "聊天、行为决策与记忆路由",
    icon: "models",
    group: "服务与维护",
    keywords: ["Jev", "TypeSafe", "API Key", "预算", "Embedding"],
    component: ModelsSettingsSection,
  },
  {
    id: "voice",
    label: "声音",
    description: "角色语音与实时对话",
    icon: "voice",
    group: "对话与声音",
    keywords: ["TTS", "Realtime", "麦克风"],
    component: VoiceSettingsSection,
  },
  {
    id: "agent",
    label: "工具与授权",
    description: "能力目录、可用范围与任务授权",
    icon: "skills",
    group: "工具与扩展",
    keywords: ["Agent", "能力与任务", "工具权限"],
    component: AgentSettingsSection,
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
    keywords: ["知识地图", "关系", "图谱", "资料", "来源", "冲突"],
    component: KnowledgeSettingsSection,
  },
  {
    id: "personal-assistant",
    label: "日历账户与提醒设备",
    keywords: ["日程与提醒", "Google", "Apple", "配对"],
    description: "日历来源、默认写入位置与配对设备",
    icon: "companion",
    group: "资料与日程",
    component: ScheduleSettingsSection,
  },
  {
    id: "connection",
    label: "连接与诊断",
    description: "Runtime、参与者与运行记录",
    icon: "models",
    group: "服务与维护",
    component: ConnectionSettingsSection,
    keywords: ["密码", "令牌", "登录", "认证"],
  },
]);

const deepRequests = new Map<SettingTarget, SettingsSearchRequest>(
  settingsTargets.map((target) => [
    target.id,
    { target: target.id, query: "" },
  ]),
);
function resolveRequest(
  section: string,
  id: string | null,
  selection?: SettingsSearchRequest,
) {
  const target = findSettingTarget(id);
  if (
    target &&
    (target.section === section ||
      (section === "work-tasks" && target.id === "work-review"))
  ) {
    return selection?.target === target.id
      ? selection
      : deepRequests.get(target.id);
  }
  return section === "home-assistant" && !selection?.target
    ? selection
    : undefined;
}

type WebSettingsProps = {
  chatReset?: React.RefObject<
    import("../chat/ChatDemoPage").LiveChatReset | null
  >;
  onAskHome?: (request: import("./HomeRequest").HomeRequest) => Promise<void>;
  active?: boolean;
  initialSection?: string;
  address?: string;
  inCall?: boolean;
};

export function WebSettingsPage(props: WebSettingsProps) {
  const epoch = useSyncExternalStore(
    subscribeRuntimeContext,
    getRuntimeContextRevision,
    getRuntimeContextRevision,
  );
  return <WebSettingsContent key={epoch} {...props} />;
}

function WebSettingsContent({
  active = true,
  address,
  initialSection,
  inCall = false,
  chatReset,
  onAskHome,
}: WebSettingsProps) {
  const currentAddress = useWebAddress();
  const runtime = useSettingsRuntime({ visible: active });
  const context = settingsContext(runtime);
  context.resetConversationAndMemory = () => {
    const liveChat = chatReset?.current;
    return liveChat && liveChat.sessionId === runtime.sessionId
      ? liveChat.reset()
      : runtime.resetAll();
  };
  const priorActive = useRef(active);
  const [voiceStatusError, setVoiceStatusError] = useState(false);
  const refreshVoice = runtime.refreshTtsProviders;
  useEffect(() => {
    let current = true;
    if (active && !priorActive.current) {
      void refreshVoice().then(
        () => {
          if (current) setVoiceStatusError(false);
        },
        () => {
          if (current) setVoiceStatusError(true);
        },
      );
    }
    priorActive.current = active;
    return () => {
      current = false;
    };
  }, [active, refreshVoice]);
  const url = new URL(address ?? currentAddress, location.origin);
  const sectionId = url.pathname.split("/")[2] ?? initialSection;
  const area =
    url.pathname === "/work" || url.pathname === "/knowledge"
      ? "work"
      : url.pathname === "/home"
        ? "home"
        : "settings";
  const selectedId =
    area === "work"
      ? workPageId(url.searchParams.get("view"))
      : area === "home"
        ? "home-assistant"
        : sections.some((s) => s.id === sectionId)
          ? sectionId
          : "overview";
  const [visited, setVisited] = useState(() => new Set<string>());
  if (active && !visited.has(selectedId))
    setVisited(new Set([...visited, selectedId]));
  const [ephemeral, setEphemeral] = useState<SettingsSearchRequest>();
  const request = resolveRequest(
    selectedId,
    url.searchParams.get("target"),
    ephemeral,
  );
  const select = (id: string, search?: SettingsSearchRequest) => {
    setEphemeral(search);
    const path =
      dailyPath(id) ?? (id === "overview" ? "/settings" : "/settings/" + id);
    const destination = new URL(path, location.origin);
    if (search?.target) destination.searchParams.set("target", search.target);
    navigateWeb(destination.pathname + destination.search);
  };
  function openTask(id: SettingTarget) {
    if (id === "microphone" || id === "talk-mode") navigateWeb("/?quick=" + id);
    else if (id === "avatar-lab")
      window.open("/avatar-lab", "_blank", "noopener");
    else if (id === "work-review")
      select("work-tasks", { query: "", target: id });
    else if (id === "records") navigateWeb("/knowledge?tab=records");
    else select(findSettingTarget(id)!.section, { query: "", target: id });
  }
  return (
    <SettingsShell
      area={area}
      sections={sections}
      selectedId={selectedId}
      onSelect={select}
      context={context}
      connection={runtime.connection}
      subtitle="设置中心"
      onTask={openTask}
      request={active ? request : undefined}
      recordsHref="/knowledge?tab=records"
      currentVoice={
        voiceStatusError
          ? undefined
          : runtime.ttsProviders.find(
              (p) => p.provider_id === runtime.ttsProviderId,
            )?.display_name
      }
      footer={
        <a className="settings-return" href="/">
          {inCall ? "通话中 · 返回对话" : "返回对话"}
        </a>
      }
    >
      <DailyPanels
        selected={selectedId}
        visited={visited}
        context={context}
        active={active}
        records={
          <Suspense fallback={<p role="status">正在打开个人资料…</p>}>
            <KnowledgePage
              workspaceSessionId={runtime.sessionId}
              active={active && selectedId === "work-records"}
              workspace
              requestedTab={
                selectedId === "work-records"
                  ? url.searchParams.get("tab")
                  : undefined
              }
            />
          </Suspense>
        }
        openAccounts={() => openTask("calendar-target")}
      />
      {sections
        .filter(
          (s) =>
            visited.has(s.id) ||
            (s.id === "personal-assistant" && visited.has("work-agenda")),
        )
        .map((section) => {
          const Component: import("../settings/settingsRegistry").SettingsSectionDefinition<CommonSettingsContext>["component"] =
            section.component;
          const isAgenda =
            section.id === "personal-assistant" && selectedId === "work-agenda";
          const showing = section.id === selectedId || isAgenda;
          return (
            <div key={section.id} hidden={!showing}>
              <Component
                context={context}
                onAskHome={
                  onAskHome && runtime.sessionId
                    ? (text) =>
                        onAskHome({ sessionId: runtime.sessionId!, text })
                    : undefined
                }
                daily={area === "home" || isAgenda}
                active={active && showing}
                searchRequest={section.id === selectedId ? request : undefined}
              />
            </div>
          );
        })}
      {runtime.error && (
        <p role="alert" className="settings-error">
          {runtime.error}
          {runtime.connection === "offline" && (
            <button onClick={runtime.reconnect}>立即重连</button>
          )}
        </p>
      )}
    </SettingsShell>
  );
}
