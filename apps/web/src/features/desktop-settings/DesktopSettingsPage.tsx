import { useCallback, useEffect, useState, useSyncExternalStore } from "react";
import { CompanionSettingsPanel } from "./CompanionSettingsPanel";
import { DailyPanels } from "../settings/DailyPanels";
import { dailyPages } from "../settings/dailyNavigation";
import { KnowledgeSettingsSection } from "../settings/KnowledgeSettingsSection";
import { ProductIcon } from "../../components/ProductIcon";
import {
  getRuntimeContextRevision,
  isRemoteRuntime,
  readRuntimeRequestContext,
  subscribeRuntimeContext,
} from "../chat/runtimeEndpoint";
import { useDesktopPreferences } from "../desktop-pet/useDesktopPreferences";
import { SettingsShell } from "../settings/SettingsShell";
import {
  findSettingTarget,
  type SettingTarget,
} from "../settings/settingsTargets";
import type { SettingsSearchRequest } from "../settings/settingsRegistry";
import { settingsContext } from "../settings/SettingsRuntimeContext";
import type { SettingsRuntimeContext } from "./DesktopSettingsContext";
import { DesktopOnboardingDialog } from "./DesktopOnboardingDialog";
import {
  completeDesktopOnboarding,
  isDesktopOnboardingCompleted,
} from "./desktopOnboarding";
import { desktopSettingsRegistry } from "./desktopSettingsRegistry";
import { visibleSettingsSections } from "./settingsRegistry";
import { useSettingsRuntime } from "./useSettingsRuntime";

declare global {
  interface Window {
    __CW_SETTINGS_ENTRY__?: "overview" | "voice";
  }
}
function initialSection() {
  const section = new URLSearchParams(location.search).get("section");
  if (section === "voice" || section === "overview") return section;
  return window.__CW_SETTINGS_ENTRY__ ?? "overview";
}

export function DesktopSettingsPage() {
  const epoch = useSyncExternalStore(
    subscribeRuntimeContext,
    getRuntimeContextRevision,
    getRuntimeContextRevision,
  );
  return <DesktopSettingsContent key={epoch} />;
}

function DesktopSettingsContent() {
  const desktop = useDesktopPreferences();
  const [sectionId, setSectionId] = useState<string>(initialSection);
  const runtime = useSettingsRuntime({
    previewAvatar: sectionId === "appearance",
  });
  const [visited, setVisited] = useState(
    () => new Set<string>([initialSection()]),
  );
  const [area, setArea] = useState<"settings" | "work" | "home">("settings");
  const [recordsHref, setRecordsHref] = useState<string>();
  useEffect(() => {
    let active = true;
    void readRuntimeRequestContext()
      .then(({ connection }) => {
        if (active)
          setRecordsHref(
            new URL("/knowledge?tab=records", connection.baseUrl).href,
          );
      })
      .catch(() => {
        if (active) setRecordsHref(undefined);
      });
    return () => {
      active = false;
    };
  }, [runtime.connection]);
  const [onboardingOpen, setOnboardingOpen] = useState(
    () =>
      desktop.desktopHost &&
      initialSection() === "overview" &&
      !isRemoteRuntime() &&
      !isDesktopOnboardingCompleted(),
  );
  const context: SettingsRuntimeContext = {
    ...settingsContext(runtime),
    desktop,
  };
  const sections = visibleSettingsSections(
    desktopSettingsRegistry,
    context,
    desktop.desktopHost ? "desktop" : "browser",
  );
  const [searchTarget, setSearchTarget] = useState<{
    id: string;
    request: SettingsSearchRequest;
  }>();
  const select = useCallback((id: string, request?: SettingsSearchRequest) => {
    setSearchTarget(request ? { id, request } : undefined);
    const page = id === "daily-home" ? "home-assistant" : id;
    setArea(
      id === "daily-home"
        ? "home"
        : dailyPages.some((p) => p.id === id)
          ? "work"
          : "settings",
    );
    setSectionId(page);
    setVisited((current) =>
      current.has(page) ? current : new Set([...current, page]),
    );
  }, []);
  useEffect(() => {
    function receive() {
      const entry = window.__CW_SETTINGS_ENTRY__;
      delete window.__CW_SETTINGS_ENTRY__;
      if (entry === "voice" || entry === "overview") {
        select(entry);
        if (entry === "voice") setOnboardingOpen(false);
      }
    }
    window.addEventListener("cw-settings-open", receive);
    const url = new URL(location.href);
    if (url.searchParams.has("section") && window.__CW_SETTINGS_ENTRY__) {
      const section = initialSection();
      url.searchParams.delete("section");
      history.replaceState(history.state, "", url);
      window.__CW_SETTINGS_ENTRY__ = section;
    }
    receive();
    return () => window.removeEventListener("cw-settings-open", receive);
  }, [select]);
  function openTask(id: SettingTarget) {
    const target = findSettingTarget(id)!;
    select(id === "work-review" ? "work-tasks" : target.section, {
      query: "",
      target: id,
    });
  }
  const micTarget = searchTarget?.request.target;
  const inputHelp = micTarget === "microphone" || micTarget === "talk-mode";
  return (
    <>
      <SettingsShell
        area={area}
        className="desktop-settings-page"
        sections={sections}
        selectedId={sectionId}
        onSelect={select}
        context={context}
        connection={runtime.connection}
        subtitle="桌面设置中心"
        request={searchTarget?.request}
        onTask={openTask}
        currentVoice={
          runtime.ttsProviders.find(
            (p) => p.provider_id === runtime.ttsProviderId,
          )?.display_name
        }
        recordsHref={recordsHref}
        desktop
        footer={
          !isRemoteRuntime() && (
            <button
              className="settings-guide"
              type="button"
              onClick={(event) => {
                event.currentTarget.focus();
                setOnboardingOpen(true);
              }}
            >
              <ProductIcon name="story" />
              <span>
                新手引导<small>API、声音与麦克风</small>
              </span>
            </button>
          )
        }
      >
        <DailyPanels
          selected={sectionId}
          visited={visited}
          context={context}
          active
          records={
            <KnowledgeSettingsSection
              context={context}
              active={sectionId === "work-records"}
            />
          }
          openAccounts={() => openTask("calendar-target")}
        />
        {inputHelp && (
          <section
            className="settings-group"
            data-settings-target={micTarget}
            tabIndex={-1}
          >
            <h2>麦克风与说话方式</h2>
            <p>
              {desktop.nativeVoiceConfigured
                ? "本机已配置语音终端。回到桌宠可检查终端状态、静音或恢复唤醒；输入设备由本机终端管理。"
                : "回到桌宠开始语音，按系统提示允许麦克风。输入设备由系统选择，接通后可在桌宠静音。"}
            </p>
            <button onClick={() => select("companion")}>
              查看唤醒与说话方式
            </button>
          </section>
        )}
        {sections
          .filter(
            (section) =>
              section.id !== "companion" &&
              (visited.has(section.id) ||
                (section.id === "personal-assistant" &&
                  visited.has("work-agenda"))),
          )
          .map((section) => {
            const Component: import("../settings/settingsRegistry").SettingsSectionDefinition<SettingsRuntimeContext>["component"] =
              section.component;
            const isAgenda =
              section.id === "personal-assistant" &&
              sectionId === "work-agenda";
            const showing = section.id === sectionId || isAgenda;
            return (
              <div key={section.id} hidden={!showing}>
                <Component
                  context={context}
                  onAskHome={
                    runtime.sessionId
                      ? async (text) => {
                          const request = {
                            sessionId: runtime.sessionId,
                            text,
                          };
                          if (desktop.desktopHost) {
                            const { invoke } =
                              await import("@tauri-apps/api/core");
                            await invoke("review_home_request", { request });
                          } else {
                            sessionStorage.setItem(
                              "cw2.preview.home-request",
                              JSON.stringify(request),
                            );
                            window.location.assign("/desktop-pet");
                          }
                        }
                      : undefined
                  }
                  daily={area === "home" || isAgenda}
                  active={showing}
                  searchRequest={
                    searchTarget?.id === section.id
                      ? searchTarget.request
                      : undefined
                  }
                />
              </div>
            );
          })}
        {(visited.has("connection") || visited.has("companion")) && (
          <div hidden={sectionId !== "companion" && sectionId !== "connection"}>
            <CompanionSettingsPanel maintenance={sectionId === "connection"} />
          </div>
        )}
        {(context.runtime.error || desktop.error) && (
          <p className="settings-error" role="alert">
            {desktop.error ?? context.runtime.error}
            {runtime.connection === "offline" && (
              <button onClick={runtime.reconnect}>立即重连</button>
            )}
          </p>
        )}
      </SettingsShell>
      <DesktopOnboardingDialog
        open={onboardingOpen && !isRemoteRuntime()}
        onDefer={() => setOnboardingOpen(false)}
        onComplete={() => {
          completeDesktopOnboarding();
          setOnboardingOpen(false);
        }}
        onNavigate={(section) => {
          select(section);
          setOnboardingOpen(false);
        }}
      />
    </>
  );
}
