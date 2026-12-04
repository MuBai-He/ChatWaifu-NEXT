import { RkDisplayPanel } from "../settings/RkDisplayPanel";
import { CalendarTargets } from "../settings/CalendarTargets";
import type { SettingsSearchRequest } from "./settingsRegistry";
import { useState } from "react";
import { AgentDevelopmentPanel } from "../agent-settings/AgentDevelopmentPanel";
import { MemoryControlCenter } from "../chat/MemoryControlCenter";
import { SkillsControlCenter } from "../chat/SkillsControlCenter";
import { SkillConfirmationPrompt } from "../chat/SkillConfirmationPrompt";
import { InteractionDiagnosticsPanel } from "../diagnostics/InteractionDiagnosticsPanel";
import { AgendaOverview } from "../personal-assistant/AgendaOverview";
import { OrganizerPanel } from "../personal-assistant/OrganizerPanel";
import { PersonalCalendarPanel } from "../personal-assistant/PersonalCalendarPanel";
import {
  useConnectionControls,
  useScopeControls,
} from "../connection/clientControls";
import { McpConnectionsPanel } from "./McpConnectionsPanel";
import { PasswordSettingsPanel } from "../connection/PasswordSettingsPanel";
import { SettingsTabs } from "./SettingsTabs";
import { SettingsGroup, SettingsSectionIntro } from "./SettingsPrimitives";
import type { CommonSettingsContext } from "./SettingsRuntimeContext";

type Props = {
  context: CommonSettingsContext;
  active?: boolean;
  daily?: boolean;
  searchRequest?: import("./settingsRegistry").SettingsSearchRequest;
};

export function MemorySettingsSection({ context, active }: Props) {
  return (
    <>
      <SettingsSectionIntro
        icon="memory"
        title="记忆与资料"
        description="查看记忆建议、修正事实和管理遗忘。照片与表情在对应消息渠道中管理。"
      />
      <SettingsGroup
        title="结构化记忆"
        description="每条记忆都有来源，敏感内容需要确认。"
      >
        <MemoryControlCenter
          sessionId={context.sessionId}
          key={context.sessionId ?? "pending"}
          embedded
          active={active}
          onChanged={context.data.refreshMemories}
        />
      </SettingsGroup>
    </>
  );
}

export function ExtensionsSettingsSection({
  context,
  active = true,
  searchRequest,
}: Props) {
  const [tab, setTab] = useState<"skills" | "plugins" | "mcp" | "development">(
    "skills",
  );
  const [lastRequest, setLastRequest] = useState<
    SettingsSearchRequest | undefined
  >(undefined);
  if (lastRequest !== searchRequest) {
    setLastRequest(searchRequest);
    if (searchRequest?.target === "candidates") setTab("development");
    if (searchRequest?.target === "dev-plugin") setTab("plugins");
  }
  const [developmentVisited, setDevelopmentVisited] = useState(false);
  if (tab === "development" && !developmentVisited) setDevelopmentVisited(true);
  const [mcpVisited, setMcpVisited] = useState(false);
  return (
    <section className="extensions-settings">
      <SkillConfirmationPrompt sessionId={active ? context.sessionId : null} />
      <div className="extensions-overview">
        <div>
          <h2>让角色拥有更多能力</h2>
          <p>
            查看 Skills、安装插件或连接 MCP 服务。可用范围在“工具与授权”中查看。
          </p>
        </div>
      </div>
      <SettingsTabs
        label="扩展分类"
        prefix="extensions"
        tabs={[
          { id: "skills", label: "Skills" },
          { id: "plugins", label: "插件" },
          { id: "mcp", label: "MCP" },
          { id: "development", label: "候选功能审批" },
        ]}
        selected={tab}
        onSelect={(id) => {
          setTab(id);
          if (id === "mcp") setMcpVisited(true);
        }}
      />
      <div
        role="tabpanel"
        id={`extensions-content-${tab === "plugins" ? "plugins" : "skills"}`}
        aria-labelledby={`extensions-tab-${tab === "plugins" ? "plugins" : "skills"}`}
        hidden={tab !== "skills" && tab !== "plugins"}
      >
        <SkillsControlCenter
          sessionId={context.sessionId}
          presentation="embedded"
          view={tab === "plugins" ? "plugins" : "skills"}
          active={active && (tab === "skills" || tab === "plugins")}
        />
      </div>
      {developmentVisited && context.sessionId && (
        <div
          hidden={tab !== "development"}
          data-settings-target="candidates"
          tabIndex={-1}
          id="extensions-content-development"
          aria-labelledby="extensions-tab-development"
          role="tabpanel"
        >
          <AgentDevelopmentPanel sessionId={context.sessionId} />
        </div>
      )}
      {mcpVisited ? (
        <div
          role="tabpanel"
          id="extensions-content-mcp"
          aria-labelledby="extensions-tab-mcp"
          hidden={tab !== "mcp"}
        >
          <McpConnectionsPanel
            sessionId={context.sessionId}
            presentation="embedded"
            active={active && tab === "mcp"}
          />
        </div>
      ) : null}
    </section>
  );
}

export function ScheduleSettingsSection({
  context,
  active = true,
  daily = false,
}: Props) {
  const [notice, setNotice] = useState("");
  return (
    <div className="personal-assistant-settings">
      {!daily && <CalendarTargets ready={Boolean(context.sessionId)} />}
      <SettingsSectionIntro
        icon="companion"
        title={daily ? "日程与提醒" : "日历账户与提醒设备"}
        description={
          daily
            ? "查看安排和计划提醒，核对原账户中的事项。"
            : "选择日历来源、默认写入位置和接收提醒的设备。"
        }
      />
      {context.sessionId ? (
        <>
          <div hidden={!daily}>
            <AgendaOverview
              sessionId={context.sessionId}
              active={active && daily}
            />
          </div>
          <div data-calendar-provider="apple" tabIndex={-1}>
            <OrganizerPanel
              sessionId={context.sessionId}
              active={active}
              mode={daily ? "daily" : "settings"}
            />
          </div>
          <div data-calendar-provider="google" tabIndex={-1}>
            <SettingsGroup
              title="Google 日历与任务"
              description="管理当前 Runtime 已连接的账号；首次授权和权限升级请从桌面设置完成。"
            >
              <PersonalCalendarPanel
                mode={daily ? "daily" : "settings"}
                sessionId={context.sessionId}
                onUpgrade={() =>
                  setNotice(
                    "请在桌面应用的“日程与提醒”中升级 Google 账号权限。",
                  )
                }
              />
              {notice && <p role="status">{notice}</p>}
            </SettingsGroup>
          </div>
        </>
      ) : (
        <p role="status">连接后可查看当前参与者的日程。</p>
      )}
    </div>
  );
}

export function ConnectionSettingsSection({ context, active = true }: Props) {
  const connection = useConnectionControls();
  const scope = useScopeControls();
  return (
    <>
      <SettingsSectionIntro
        icon="models"
        title="连接与诊断"
        description="确认配置保存到哪个 Runtime，管理参与者，并检查模型与消息的运行记录。"
      />
      <SettingsGroup
        title="当前连接"
        description="切换 Runtime 或参与者后，设置会重新读取对应范围。"
      >
        <div className="settings-action-row">
          <div>
            <strong>
              {connection?.mode === "remote" ? "远程 Runtime" : "当前 Runtime"}
            </strong>
            <small>
              {context.runtime.health
                ? `版本 ${context.runtime.health.version}`
                : "等待连接"}
            </small>
          </div>
          <button
            type="button"
            disabled={!connection}
            onClick={() => connection?.open()}
          >
            连接设置
          </button>
        </div>
        <div className="settings-action-row">
          <div>
            <strong>对话参与者</strong>
            <small>管理自己的名称、角色和当前对话范围。</small>
          </div>
          <button
            type="button"
            disabled={!scope}
            onClick={(event) => scope?.open(event.currentTarget)}
          >
            管理参与者
          </button>
        </div>
      </SettingsGroup>
      {active && context.runtime.connection === "connected" && (
        <RkDisplayPanel key={context.sessionId} />
      )}
      <PasswordSettingsPanel
        active={active}
        online={context.runtime.connection === "connected"}
      />
      <InteractionDiagnosticsPanel
        sessionId={context.sessionId}
        runtimeOnline={context.runtime.connection === "connected"}
      />
    </>
  );
}
