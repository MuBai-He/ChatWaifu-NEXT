import { useEffect, useState } from "react";
import { getTtsConfigurationRegistrations } from "../chat/runtimeClient";
import type { TtsConfigurationRegistration } from "../chat/types";
import {
  buildTtsProviderChoices,
  providerSelectorValue,
  readTtsProviderPreferences,
  resolveProviderSelection,
  saveTtsProviderPreference,
} from "../chat/ttsProviderPresentation";
import { RealtimeConfigurationPanel } from "../chat/RealtimeConfigurationPanel";
import { TtsConfigurationPanel } from "./TtsConfigurationPanel";
import type { CommonSettingsContext } from "./SettingsRuntimeContext";
import { SettingsGroup, SettingsSectionIntro } from "./SettingsPrimitives";

export function VoiceSettingsSection({
  context,
  searchRequest,
}: {
  context: Pick<CommonSettingsContext, "voice">;
  searchRequest?: import("./settingsRegistry").SettingsSearchRequest;
}) {
  const { voice } = context;
  const [registry, setRegistry] = useState<{
    sessionId: string | null;
    items: TtsConfigurationRegistration[];
    error?: string;
  } | null>(null);
  const [pending, setPending] = useState<{
    sessionId: string | null;
    providerId: string;
  } | null>(null);
  const [configurationBusy, setConfigurationBusy] = useState(false);
  useEffect(() => {
    let active = true;
    void getTtsConfigurationRegistrations()
      .then((items) => {
        if (active) setRegistry({ sessionId: voice.sessionId, items });
      })
      .catch(() => {
        if (active)
          setRegistry({
            sessionId: voice.sessionId,
            items: [],
            error: "语音配置入口暂时无法读取，请重新打开声音设置重试。",
          });
      });
    return () => {
      active = false;
    };
  }, [voice.sessionId]);
  const registrations =
    registry?.sessionId === voice.sessionId ? registry.items : [];
  const pendingProviderId =
    pending?.sessionId === voice.sessionId ? pending.providerId : null;
  const displayedProviderId = pendingProviderId ?? voice.ttsProviderId;
  const preferences = readTtsProviderPreferences(voice.ttsProviders);
  const choices = buildTtsProviderChoices(
    voice.ttsProviders,
    voice.ttsProviderId,
    preferences,
  );
  const selected = voice.ttsProviders.find(
    (provider) => provider.provider_id === displayedProviderId,
  );
  const activeChoice = choices.find(
    (provider) =>
      provider.id ===
      providerSelectorValue(voice.ttsProviders, voice.ttsProviderId),
  );
  const configurable = registrations.some(
    (item) => item.provider_id === displayedProviderId,
  );
  const activate = async (nextProviderId: string) => {
    if (nextProviderId !== voice.ttsProviderId)
      await voice.changeTtsProvider(nextProviderId);
    setPending(null);
  };

  const changeProvider = async (selectionId: string) => {
    const nextProviderId = resolveProviderSelection(
      selectionId,
      voice.ttsProviders,
      displayedProviderId,
      preferences,
    );
    saveTtsProviderPreference(voice.ttsProviders, nextProviderId);
    if (
      voice.ttsProviders.find((item) => item.provider_id === nextProviderId)
        ?.status === "unavailable"
    ) {
      setPending({ sessionId: voice.sessionId, providerId: nextProviderId });
      return;
    }
    await activate(nextProviderId);
  };
  const changeConfiguredProvider = (next: string) => {
    saveTtsProviderPreference(voice.ttsProviders, next);
    setPending({ sessionId: voice.sessionId, providerId: next });
  };

  return (
    <div className="voice-settings-section">
      <section className="desktop-settings-voice-card">
        <SettingsSectionIntro
          icon="voice"
          title="角色声音"
          description="选择角色回答时使用的语音，配置本地合成或云端实时对话。"
        />
        <label className="desktop-settings-select-row">
          <div>
            <strong>角色语音</strong>
            <small>
              {selected
                ? `${selected.presentation?.variant_label ? `${selected.presentation.variant_label} · ` : ""}${selected.model}`
                : "正在读取 Runtime 配置"}
            </small>
          </div>
          <select
            value={providerSelectorValue(
              voice.ttsProviders,
              displayedProviderId,
            )}
            disabled={
              !voice.sessionId || voice.ttsSwitching || configurationBusy
            }
            onChange={(event) => void changeProvider(event.target.value)}
            data-settings-target="voice"
            aria-label="选择角色语音"
          >
            {choices.length ? (
              choices.map((provider) => (
                <option
                  value={provider.id}
                  key={provider.id}
                  disabled={
                    provider.status === "unavailable" &&
                    !registrations.some(
                      (item) => item.provider_id === provider.actualProviderId,
                    )
                  }
                >
                  {provider.displayName}
                </option>
              ))
            ) : (
              <option
                value={providerSelectorValue(
                  voice.ttsProviders,
                  voice.ttsProviderId,
                )}
              >
                正在读取…
              </option>
            )}
          </select>
        </label>
        {pendingProviderId && pendingProviderId !== voice.ttsProviderId && (
          <div className="voice-settings-pending" role="status">
            <span>
              当前仍使用{activeChoice?.displayName ?? "原有语音"}。
              {selected?.status === "unavailable"
                ? "请先完成下方配置。"
                : "配置就绪后可启用所选语音。"}
            </span>
            <button
              type="button"
              disabled={
                selected?.status === "unavailable" ||
                !voice.sessionId ||
                voice.ttsSwitching ||
                configurationBusy
              }
              onClick={() => void activate(pendingProviderId)}
            >
              使用此语音
            </button>
          </div>
        )}
        {registry?.sessionId === voice.sessionId && registry.error && (
          <p role="status" className="desktop-settings-info">
            {registry.error}
          </p>
        )}
      </section>

      <SettingsGroup title="可用语音" description="模型只在需要时加载">
        {choices.length ? (
          choices.map((provider) => (
            <div className="desktop-settings-provider" key={provider.id}>
              <i className={provider.status} />
              <div>
                <strong>{provider.displayName}</strong>
                <small>
                  {provider.variantLabel ? `${provider.variantLabel} · ` : ""}
                  {provider.model} · {provider.languages.join(" / ")}
                </small>
              </div>
              <span>
                {provider.selected
                  ? "使用中"
                  : provider.modelLoaded
                    ? "已加载"
                    : provider.status === "ready"
                      ? "可用"
                      : provider.status === "unavailable"
                        ? "需配置或连接"
                        : "未加载"}
              </span>
            </div>
          ))
        ) : (
          <p className="desktop-settings-empty">等待 Runtime 返回语音能力…</p>
        )}
      </SettingsGroup>

      {searchRequest?.target === "test-voice" && !configurable && (
        <p data-settings-target="test-voice" tabIndex={-1}>
          当前音色没有单独的试听表单。可在对话中收听，或选择可配置的语音服务后保存并试听。
        </p>
      )}
      {configurable && (
        <TtsConfigurationPanel
          key={displayedProviderId}
          preferredProviderId={displayedProviderId}
          registrations={registrations}
          onProviderIdChange={changeConfiguredProvider}
          onBusyChange={setConfigurationBusy}
          onSaved={voice.refreshTtsProviders}
        />
      )}

      <RealtimeConfigurationPanel />

      <p className="desktop-settings-info">
        麦克风采集和声音播放由对话窗口负责，设置页不会建立第二条媒体链路，因此不会产生重叠语音。
      </p>
    </div>
  );
}
