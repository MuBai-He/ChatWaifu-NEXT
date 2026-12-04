import { HarnessActivityNotice } from "./HarnessActivityNotice";
import { VoiceCallMenu } from "./VoiceCallMenu";
import {
  useConnectionControls,
  useScopeControls,
} from "../connection/clientControls";
import { isRemoteRuntime } from "./runtimeEndpoint";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { BrandMark } from "../../components/BrandMark";
import { ProductIcon } from "../../components/ProductIcon";
import { MusicScene } from "../music/MusicScene";
import { useMusicMode } from "../music/useMusicMode";
import { SkillConfirmationPrompt } from "./SkillConfirmationPrompt";
import { navigateWeb } from "../../product/web/webNavigation";
import {
  buildTtsProviderChoices,
  providerSelectorValue,
  readTtsProviderPreferences,
  resolveProviderSelection,
  saveTtsProviderPreference,
} from "./ttsProviderPresentation";
import { useChatSession } from "./useChatSession";

const MINIMAL_INTERFACE_KEY = "chatwaifu.web.minimal-interface.v1";

function readMinimalInterface(): boolean {
  try {
    return window.localStorage.getItem(MINIMAL_INTERFACE_KEY) === "true";
  } catch {
    return false;
  }
}

import { HomeRequestPreview, type HomeRequest } from "../settings/HomeRequest";

export type LiveChatReset = {
  sessionId: string;
  reset: () => Promise<boolean>;
};
type ChatDemoPageProps = {
  resetRef?: React.RefObject<LiveChatReset | null>;
  homeRequest?: HomeRequest | null;
  clearHomeRequest?: (req: HomeRequest) => void;
  mediaOwner?: boolean;
  musicModeAvailable?: boolean;
  active?: boolean;
  quickSetting?: string | null;
  onCallChange?: (connected: boolean) => void;
  onOpenVoiceSettings?: () => void;
};

export function ChatDemoPage({
  mediaOwner = true,
  musicModeAvailable = false,
  resetRef,
  active = true,
  quickSetting,
  onCallChange,
  onOpenVoiceSettings,
  homeRequest,
  clearHomeRequest,
}: ChatDemoPageProps) {
  const connectionControls = useConnectionControls();
  const scopeControls = useScopeControls();
  const music = useMusicMode(musicModeAvailable);
  const settingsButton = useRef<HTMLButtonElement>(null);
  const stageRef = useRef<HTMLElement>(null);
  const dialogueMotion = useRef<Animation[]>([]);
  useLayoutEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const panels = Array.from(
      stage.querySelectorAll<HTMLElement>(
        ":scope > :is(.vn-dialogue, .vn-notices)",
      ),
    );
    const previousLeft = panels.map(
      (panel) => panel.getBoundingClientRect().left,
    );
    dialogueMotion.current.forEach((animation) => animation.cancel());
    stage.dataset.musicDialogue = String(music.open);

    if (window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches)
      return;
    const offsets = panels.map(
      (panel, index) =>
        previousLeft[index] - panel.getBoundingClientRect().left,
    );
    dialogueMotion.current = panels.flatMap((panel, index) =>
      Math.abs(offsets[index]) > 1 && typeof panel.animate === "function"
        ? [
            panel.animate(
              [
                { transform: `translateX(${offsets[index]}px)`, opacity: 0.58 },
                { transform: "none", opacity: 1 },
              ],
              { duration: 540, easing: "cubic-bezier(0.18, 0.8, 0.2, 1)" },
            ),
          ]
        : [],
    );
  }, [music.open]);
  const {
    canvasRef,
    avatarManifest,
    snapshot,
    rendererKind,
    avatarWarning,
    touch,
    character,
    sessionId,
    messages,
    connection,
    error,
    resetting,
    ttsProviders,
    ttsProviderId,
    ttsSwitching,
    voiceState,
    voiceCall,
    voiceConnected,
    voiceDevices,
    voiceDeviceId,
    voiceInputLevel,
    voiceActivationMode,
    voiceTransmitting,
    voiceActivity,
    voiceTranscript,
    setVoiceDeviceId,
    setVoiceActivationMode,
    beginPushToTalk,
    endPushToTalk,
    refreshVoiceDevices,
    refreshTtsProviders,
    toggleVoice,
    changeTtsProvider,
    send: sendMessage,
    interruptActive,
    canInterrupt,
    interrupting,
    interruptNotice,
    resetAll,
  } = useChatSession({ playbackEnabled: mediaOwner });
  const [minimalInterface, setMinimalInterface] =
    useState(readMinimalInterface);
  const changeMinimalInterface = (enabled: boolean) => {
    setMinimalInterface(enabled);
    try {
      window.localStorage.setItem(MINIMAL_INTERFACE_KEY, String(enabled));
    } catch {
      // The current page still works when browser storage is unavailable.
    }
  };
  const [draft, setDraft] = useState("");
  const [historyOpen, setHistoryOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [avatarFraming, setAvatarFraming] = useState<"bust" | "full">("bust");
  const ttsProviderPreferences = readTtsProviderPreferences(ttsProviders);
  const ttsProviderChoices = buildTtsProviderChoices(
    ttsProviders,
    ttsProviderId,
    ttsProviderPreferences,
  );
  const ttsSelectorValue = providerSelectorValue(ttsProviders, ttsProviderId);
  const selectTtsProvider = (selectionId: string) => {
    const providerId = resolveProviderSelection(
      selectionId,
      ttsProviders,
      ttsProviderId,
      ttsProviderPreferences,
    );
    saveTtsProviderPreference(ttsProviders, providerId);
    void changeTtsProvider(providerId);
  };
  const quickPanel = useRef<HTMLElement>(null);
  const lastActive = useRef(active);
  const [voiceRefreshFailed, setVoiceRefreshFailed] = useState(false);
  useEffect(() => {
    onCallChange?.(voiceConnected);
  }, [onCallChange, voiceConnected]);
  useEffect(() => {
    let current = true;
    if (active && !lastActive.current) {
      void refreshTtsProviders().then(
        () => {
          if (current) setVoiceRefreshFailed(false);
        },
        () => {
          if (current) setVoiceRefreshFailed(true);
        },
      );
    }
    lastActive.current = active;
    return () => {
      current = false;
    };
  }, [active, refreshTtsProviders]);
  const requestedControl =
    quickSetting === "microphone" || quickSetting === "talk-mode"
      ? quickSetting
      : null;
  const [lastQuick, setLastQuick] = useState<string | null>(null);
  if (lastQuick !== requestedControl) {
    setLastQuick(requestedControl);
    if (requestedControl) setSettingsOpen(true);
  }
  useEffect(() => {
    if (!active || !requestedControl || !settingsOpen) return;
    const control = quickPanel.current?.querySelector<HTMLSelectElement>(
      requestedControl === "microphone"
        ? '[aria-label="选择麦克风"]'
        : '[aria-label="语音响应方式"]',
    );
    (control?.disabled ? quickPanel.current : control)?.focus();
    control?.scrollIntoView({ block: "nearest" });
  }, [active, requestedControl, settingsOpen]);
  const historyRef = useRef<HTMLDivElement>(null);
  const voiceButton = useRef<HTMLButtonElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const voiceConnecting =
    !voiceConnected &&
    (voiceCall.switching ||
      ["requesting", "connecting", "reconnecting"].includes(voiceState));
  const canSend = Boolean(
    sessionId && connection === "connected" && !resetting,
  );
  const currentMessage = messages.at(-1);
  const currentSpeaker = currentMessage
    ? currentMessage.role === "user"
      ? "你"
      : (character?.display_name ?? "绫地宁宁")
    : (character?.display_name ?? "绫地宁宁");
  const currentText = currentMessage
    ? currentMessage.text
    : character?.greeting || "你好呀，Runtime 准备好后我们就可以聊天。";

  useEffect(() => {
    const history = historyRef.current;
    if (historyOpen && history) history.scrollTop = history.scrollHeight;
  }, [historyOpen, messages]);

  const previouslyShown = useRef(active);
  useEffect(() => {
    if (active && !previouslyShown.current && !requestedControl)
      composer.current?.focus({ preventScroll: true });
    previouslyShown.current = active;
  }, [active, requestedControl]);
  const [sending, setSending] = useState(false);
  const send = async () => {
    const text = draft.trim();
    if (!text || sending || !voiceCall.canSendDuringVoice) return;
    setSending(true);
    try {
      if (await sendMessage(text))
        setDraft((current) => (current === draft ? "" : current));
    } finally {
      setSending(false);
    }
  };

  useEffect(() => {
    if (!resetRef || !sessionId) return;
    resetRef.current = {
      sessionId,
      reset: async () => {
        const ok = await resetAll();
        if (ok) setHistoryOpen(false);
        return ok;
      },
    };
    return () => {
      resetRef.current = null;
    };
  }, [resetRef, sessionId, resetAll]);
  const connectionLabel =
    connection === "connected"
      ? isRemoteRuntime()
        ? "远程已连接"
        : "本地已连接"
      : connection === "offline"
        ? "服务已断开"
        : "正在连接";
  return (
    <main
      className={
        "vn-shell" +
        (minimalInterface ? " vn-shell-minimal" : "") +
        (music.open ? " vn-shell-music" : "")
      }
    >
      {active && <SkillConfirmationPrompt sessionId={sessionId} />}
      {active && <HarnessActivityNotice sessionId={sessionId} />}
      <section ref={stageRef} className="vn-stage" aria-label="Conversation">
        <div className="vn-sky" aria-hidden="true">
          <i className="vn-moon" />
          <i className="vn-horizon" />
          <i className="vn-glow one" />
          <i className="vn-glow two" />
        </div>

        <header className="vn-topbar">
          {!minimalInterface ? (
            <a className="vn-brand" href="/" aria-label="ChatWaifu NEXT home">
              <span className="vn-brand-mark" aria-hidden="true">
                <BrandMark />
              </span>
              <span className="vn-brand-copy">
                <small>
                  {isRemoteRuntime()
                    ? "CONNECTED CHARACTER STORY"
                    : "LOCAL CHARACTER STORY"}
                </small>
                <strong>
                  ChatWaifu <em>NEXT</em>
                </strong>
              </span>
            </a>
          ) : null}
          <div className="vn-session-tools">
            {scopeControls && (
              <button
                type="button"
                aria-label="切换参与者与场景"
                title={scopeControls.label}
                onClick={(event) => scopeControls.open(event.currentTarget)}
              >
                <ProductIcon name="participants" />
                参与者与场景
              </button>
            )}
            {connectionControls ? (
              <button
                type="button"
                className={"vn-runtime " + connection}
                aria-label="服务器连接"
                aria-description={connectionLabel}
                title="服务器连接"
                onClick={connectionControls.open}
              >
                <i aria-hidden="true" />
                {connectionLabel}
              </button>
            ) : (
              <span className={"vn-runtime " + connection}>
                <i aria-hidden="true" />
                {connectionLabel}
              </span>
            )}
          </div>
        </header>

        {!minimalInterface ? (
          <div className="vn-character-title">
            <p>綾地 寧々</p>
            <h1>{character?.display_name ?? "绫地宁宁"}</h1>
            <span>{character?.tagline ?? "正在连接角色 Runtime…"}</span>
          </div>
        ) : null}
        <button
          className={`avatar-frame vn-avatar framing-${avatarFraming}`}
          type="button"
          onClick={touch}
          aria-label="Touch avatar"
          data-avatar-status={snapshot?.status ?? "loading"}
        >
          <canvas key={rendererKind} ref={canvasRef} />
          <span className="avatar-state">
            {rendererKind === "live2d" ? "Live2D" : "Fallback"} ·{" "}
            {snapshot?.runtime.procedural.mode ?? "loading"} ·{" "}
            {snapshot?.runtime.expression ?? "neutral"}
            {snapshot?.runtime.motion ? ` · ${snapshot.runtime.motion}` : ""}
          </span>
        </button>

        {avatarWarning ? (
          <p className="avatar-warning" title={avatarWarning}>
            Live2D 未就绪，当前使用安全回退
          </p>
        ) : null}

        <nav className="vn-system-menu" aria-label="游戏菜单">
          <button type="button" onClick={() => navigateWeb("/work")}>
            <ProductIcon name="story" />
            资料与事项
          </button>
          <button type="button" onClick={() => navigateWeb("/home")}>
            <ProductIcon name="home" />
            家居
          </button>
          <button
            type="button"
            aria-pressed={historyOpen}
            onClick={() => {
              setHistoryOpen((open) => !open);
              setSettingsOpen(false);
            }}
          >
            <ProductIcon name="history" />
            <small>LOG</small>
            历史
          </button>
          <button
            type="button"
            aria-pressed={settingsOpen}
            ref={settingsButton}
            onClick={() => {
              setSettingsOpen((open) => !open);
              setHistoryOpen(false);
            }}
          >
            <ProductIcon name="controlCenter" />
            <small>CONFIG</small>
            快捷设置
          </button>
        </nav>

        {historyOpen ? (
          <aside className="vn-history-panel" aria-label="对话历史">
            <header>
              <div>
                <small>BACKLOG</small>
                <strong>对话历史</strong>
              </div>
              <button
                type="button"
                aria-label="关闭对话历史"
                onClick={() => setHistoryOpen(false)}
              >
                <ProductIcon name="close" />
              </button>
            </header>
            <div className="vn-history-list" ref={historyRef}>
              {messages.length ? (
                messages.map((message) => (
                  <article
                    className={"vn-history-message " + message.role}
                    key={message.id}
                  >
                    <span>
                      {message.role === "user"
                        ? "你"
                        : (character?.display_name ?? "绫地宁宁")}
                    </span>
                    <p>{message.text}</p>
                  </article>
                ))
              ) : (
                <p className="vn-history-empty">故事还没有开始。</p>
              )}
            </div>
          </aside>
        ) : null}

        {settingsOpen ? (
          <aside
            ref={quickPanel}
            tabIndex={-1}
            className="vn-settings-panel"
            aria-label="聊天快捷设置"
          >
            <header>
              <div>
                <small>CHARACTER &amp; SYSTEM</small>
                <strong>聊天快捷设置</strong>
              </div>
              <button
                type="button"
                aria-label="关闭聊天快捷设置"
                onClick={() => setSettingsOpen(false)}
              >
                <ProductIcon name="close" />
              </button>
            </header>
            <a
              className="vn-settings-link"
              href="/settings"
              onClick={(event) => {
                if (
                  !event.metaKey &&
                  !event.ctrlKey &&
                  !event.shiftKey &&
                  !event.altKey
                )
                  setSettingsOpen(false);
              }}
            >
              <ProductIcon name="controlCenter" />
              <span>所有设置</span>
              <span className="vn-settings-link-arrow" aria-hidden="true">
                →
              </span>
            </a>
            {voiceRefreshFailed && (
              <p role="status">当前音色未能刷新，请打开声音设置核对。</p>
            )}
            <p className="vn-settings-hint">
              聊天行为、决策模型、记忆和任务统一在设置中心管理。
            </p>
            <label className="vn-interface-toggle">
              <span>
                <strong>简洁界面</strong>
                <small id="vn-minimal-interface-description">
                  隐藏左上角标识、角色介绍和底部说明，仅保存在此浏览器。
                </small>
              </span>
              <input
                type="checkbox"
                role="switch"
                aria-label="简洁界面"
                aria-describedby="vn-minimal-interface-description"
                checked={minimalInterface}
                onChange={(event) =>
                  changeMinimalInterface(event.target.checked)
                }
              />
            </label>
            {musicModeAvailable ? (
              <label className="vn-interface-toggle">
                <span>
                  <strong>音乐模式</strong>
                  <small id="vn-music-mode-description">
                    从手机投歌时自动切换到歌词画面。
                  </small>
                </span>
                <input
                  type="checkbox"
                  role="switch"
                  aria-label="音乐模式"
                  aria-describedby="vn-music-mode-description"
                  checked={music.enabled}
                  onChange={(event) =>
                    music.changeEnabled(event.target.checked)
                  }
                />
              </label>
            ) : null}
            <label>
              <span>角色构图</span>
              <select
                value={avatarFraming}
                onChange={(event) =>
                  setAvatarFraming(event.target.value as "bust" | "full")
                }
                aria-label="角色构图"
              >
                <option value="bust">上半身（推荐）</option>
                <option value="full">全身</option>
              </select>
            </label>
            <label>
              <span>角色声音</span>
              <select
                value={ttsSelectorValue}
                onChange={(event) => selectTtsProvider(event.target.value)}
                disabled={!sessionId || ttsSwitching}
                aria-label="选择语音模型"
              >
                {ttsProviderChoices.length === 0 ? (
                  <option value={ttsSelectorValue}>
                    {ttsProviderId || "正在读取 Runtime 配置"}
                  </option>
                ) : (
                  ttsProviderChoices.map((provider) => (
                    <option
                      value={provider.id}
                      key={provider.id}
                      disabled={provider.status === "unavailable"}
                    >
                      {provider.displayName}
                      {provider.modelLoaded ? " · 已加载" : ""}
                      {provider.status === "unavailable" ? " · 离线" : ""}
                    </option>
                  ))
                )}
              </select>
            </label>
            <label>
              <span>语音响应方式</span>
              <select
                value={voiceActivationMode}
                onChange={(event) =>
                  setVoiceActivationMode(
                    event.target.value as "push_to_talk" | "open_mic",
                  )
                }
                aria-label="语音响应方式"
              >
                <option value="push_to_talk">按住说话（推荐）</option>
                <option value="open_mic">自由对话（会听到附近人声）</option>
              </select>
            </label>
            <label>
              <span>输入设备{voiceConnected && " · 挂断后可更换"}</span>
              <select
                value={voiceDeviceId}
                onFocus={() => void refreshVoiceDevices()}
                onChange={(event) => setVoiceDeviceId(event.target.value)}
                disabled={
                  !mediaOwner || voiceConnected || voiceState === "unsupported"
                }
                aria-label="选择麦克风"
              >
                {voiceDevices.length === 0 ? (
                  <option value="">默认麦克风</option>
                ) : (
                  voiceDevices.map((device) => (
                    <option value={device.deviceId} key={device.deviceId}>
                      {device.label}
                    </option>
                  ))
                )}
              </select>
            </label>
            <div className="vn-mic-status">
              <div className="input-meter" aria-label="麦克风音量">
                <i style={{ transform: `scaleX(${voiceInputLevel})` }} />
              </div>
              <small>
                {mediaOwner
                  ? voiceStatusLabel(
                      voiceState,
                      voiceActivity,
                      voiceActivationMode,
                      voiceTransmitting,
                    )
                  : "桌宠窗口负责麦克风和语音播放，避免双窗口重叠播放"}
              </small>
            </div>
            <a className="vn-settings-link" href="/settings/data">
              对话数据
            </a>
          </aside>
        ) : null}

        <div className="conversation-notices vn-notices">
          {error ? (
            <div className="runtime-error" role="alert">
              <strong>连接提示</strong>
              <span>{error}</span>
              {connection === "offline" ? <code>make demo</code> : null}
            </div>
          ) : null}
          {voiceTranscript && voiceActivity !== "idle" ? (
            <div className="voice-transcript" aria-live="polite">
              <span>
                {voiceActivity === "transcribing" ? "转写中" : "听到"}
              </span>
              {voiceTranscript}
            </div>
          ) : null}
        </div>

        <section className="vn-dialogue" aria-label="当前对话">
          <div className="vn-nameplate">
            <small>{currentMessage?.role === "user" ? "PLAYER" : "NENE"}</small>
            <strong>{currentSpeaker}</strong>
          </div>
          <div className="vn-dialogue-copy" aria-live="polite">
            <p>
              {currentMessage?.role === "assistant"
                ? currentText.replace(/\n(?:[ \t]*\n)+/g, "\n")
                : currentText}
              {currentMessage?.pending ? <i className="typing-caret" /> : null}
            </p>
            <ProductIcon className="vn-continue" name="continue" />
          </div>
          <div className="vn-dialogue-actions">
            <button
              ref={voiceButton}
              className={"vn-voice-button" + (voiceConnected ? " active" : "")}
              type="button"
              onClick={() => void toggleVoice()}
              disabled={
                !mediaOwner ||
                !sessionId ||
                connection !== "connected" ||
                resetting ||
                voiceConnecting
              }
              aria-pressed={voiceConnected}
            >
              <ProductIcon name="microphone" />
              {voiceConnected
                ? "挂断"
                : voiceConnecting
                  ? "正在连接语音…"
                  : "开始语音"}
            </button>
            {mediaOwner && (canInterrupt || interrupting) && (
              <button
                type="button"
                disabled={interrupting}
                onClick={(event) => {
                  if (
                    event.detail === 0 &&
                    document.activeElement === event.currentTarget
                  )
                    (voiceConnected
                      ? voiceButton.current
                      : composer.current
                    )?.focus();
                  void interruptActive();
                }}
              >
                <ProductIcon name="stop" />
                {interrupting ? "正在打断…" : "打断回复"}
              </button>
            )}
            {mediaOwner && (
              <VoiceCallMenu
                call={voiceCall}
                disabled={!sessionId || connection !== "connected" || resetting}
                onSettings={() => {
                  if (onOpenVoiceSettings) onOpenVoiceSettings();
                  else window.location.assign("/settings/voice");
                }}
              />
            )}
            {voiceConnected &&
            !voiceCall.muted &&
            voiceActivationMode === "push_to_talk" ? (
              <button
                className={
                  "vn-push-to-talk" + (voiceTransmitting ? " transmitting" : "")
                }
                type="button"
                onPointerDown={(event) => {
                  event.currentTarget.setPointerCapture?.(event.pointerId);
                  beginPushToTalk();
                }}
                onPointerUp={endPushToTalk}
                onPointerCancel={endPushToTalk}
                onKeyDown={(event) => {
                  if (
                    !event.repeat &&
                    (event.key === " " || event.key === "Enter")
                  ) {
                    event.preventDefault();
                    beginPushToTalk();
                  }
                }}
                onKeyUp={(event) => {
                  if (event.key === " " || event.key === "Enter") {
                    event.preventDefault();
                    endPushToTalk();
                  }
                }}
                onBlur={endPushToTalk}
                aria-label="按住说话"
                aria-pressed={voiceTransmitting}
              >
                <ProductIcon name="pushToTalk" />
                {voiceTransmitting ? "松开发送" : "按住说话"}
              </button>
            ) : null}
            {interruptNotice && (
              <span className="vn-interrupt-status" role="status">
                {interruptNotice}
              </span>
            )}
          </div>
          {homeRequest?.sessionId === sessionId && homeRequest && (
            <HomeRequestPreview
              text={homeRequest.text}
              disabled={!canSend || sending || !voiceCall.canSendDuringVoice}
              onCancel={() => clearHomeRequest?.(homeRequest)}
              onSend={async () => {
                if (sending) return;
                setSending(true);
                try {
                  if (await sendMessage(homeRequest.text))
                    clearHomeRequest?.(homeRequest);
                } finally {
                  setSending(false);
                }
              }}
            />
          )}
          <form
            className="vn-composer"
            onSubmit={(event) => {
              event.preventDefault();
              void send();
            }}
          >
            <textarea
              ref={composer}
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  void send();
                }
              }}
              placeholder={`和${character?.display_name ?? "绫地宁宁"}说点什么…`}
              aria-label="Message"
              rows={1}
              disabled={!canSend}
            />
            <button
              type="submit"
              disabled={
                !canSend ||
                sending ||
                !voiceCall.canSendDuringVoice ||
                !draft.trim()
              }
              aria-label="Send message"
            >
              发送
              <ProductIcon name="send" />
            </button>
          </form>
        </section>

        {!minimalInterface ? (
          <div className="vn-disclosure">
            <span>
              {character?.content_notice ??
                "非官方角色 Demo；语音与记忆均由 ChatWaifu Runtime 处理。"}
            </span>
            {avatarManifest?.attribution ? (
              <span>
                Live2D 模型作者：
                {avatarManifest.attribution.modelAuthor ?? "资产未提供"}
              </span>
            ) : null}
          </div>
        ) : null}
        {music.scene ? (
          <MusicScene
            playback={music.scene}
            open={music.open}
            onDismiss={() => {
              music.dismiss();
              requestAnimationFrame(() => settingsButton.current?.focus());
            }}
          />
        ) : null}
      </section>
    </main>
  );
}

function voiceStatusLabel(
  state:
    | "unsupported"
    | "disconnected"
    | "requesting"
    | "connecting"
    | "reconnecting"
    | "connected"
    | "failed",
  activity: "idle" | "listening" | "transcribing" | "thinking",
  activationMode: "push_to_talk" | "open_mic",
  transmitting: boolean,
): string {
  if (state === "unsupported") return "当前浏览器不支持 WebRTC 麦克风";
  if (state === "requesting") return "等待麦克风权限";
  if (state === "connecting") return "正在建立本地 WebRTC";
  if (state === "reconnecting") return "设备或连接中断，正在自动恢复";
  if (state === "failed") return "连接失败，可再次尝试";
  if (state !== "connected") {
    return activationMode === "push_to_talk"
      ? "连接后按住说话，旁边聊天不会触发"
      : "自由监听会响应附近人声";
  }
  if (activationMode === "push_to_talk" && transmitting)
    return "正在发送；松开后由 VAD 自动结束";
  if (activity === "listening") return "正在聆听…";
  if (activity === "transcribing") return "本地转写中…";
  if (activity === "thinking") return "已自动结束回合";
  if (activationMode === "push_to_talk") return "按住“说话”时才会送入 VAD";
  return "自由监听中；附近人声也可能触发";
}
