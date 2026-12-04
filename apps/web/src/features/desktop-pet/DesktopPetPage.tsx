import { VoiceCallMenu } from "../chat/VoiceCallMenu";
import { OWNER_SCOPE, readConversationScope } from "../chat/conversationScope";
import { useCallback, useEffect, useRef, useState } from "react";
import { AssistantDelivery } from "../personal-assistant/AssistantDelivery";
import { ProductIcon } from "../../components/ProductIcon";
import { acquireNativeInteractionGuard } from "../../nativeInteractionGuard";
import { SkillConfirmationPrompt } from "../chat/SkillConfirmationPrompt";
import { useChatSession } from "../chat/useChatSession";
import {
  calculatePagedSubtitleScrollTop,
  countSubtitleTextUnits,
  normalizeDesktopSubtitle,
} from "../chat/subtitlePlayback";
import { useDesktopPreferences } from "./useDesktopPreferences";
import { useDesktopAvatarDrag } from "./useDesktopAvatarDrag";
import { isPointInsideDesktopPetChrome } from "./desktopPetInteractionRegions";
import { useDesktopPointerPresence } from "./useDesktopPointerPresence";
import {
  releaseDesktopOnboardingAutoOpen,
  shouldAutoOpenDesktopOnboarding,
} from "../desktop-settings/desktopOnboarding";

import { HomeRequestPreview, type HomeRequest } from "../settings/HomeRequest";

const nativeVoiceLabels: Record<string, string> = {
  standby: "待命 · 你好宁宁",
  muted: "麦克风已静音",
  unbound: "等待主人会话",
  connecting: "正在连接语音",
  listening: "正在聆听",
  transcribing: "正在识别",
  speaking: "宁宁正在说话",
  speaking_xiaoai: "小爱正在播报",
  follow_up: "可以继续说",
  live: "实时通话",
  call: "实时通话",
  live_disabled: "实时通话尚未启用",
  error: "语音连接暂不可用",
  offline: "语音终端离线",
};

export function DesktopPetPage() {
  const [nativeVoice, setNativeVoice] = useState<string | null>(null);
  const nativeVoicePlaying =
    nativeVoice !== null &&
    [
      "connecting",
      "listening",
      "transcribing",
      "speaking",
      "speaking_xiaoai",
      "follow_up",
      "live",
      "call",
    ].includes(nativeVoice);
  const {
    canvasRef,
    snapshot,
    rendererKind,
    avatarWarning,
    hitTest,
    touch,
    character,
    messages,
    connection,
    error,
    resetting,
    sessionId,
    voiceState,
    voiceCall,
    voiceConnected,
    voiceActivationMode,
    voiceTransmitting,
    subtitlePlayback,
    beginPushToTalk,
    endPushToTalk,
    toggleVoice,
    interruptActive,
    canInterrupt,
    interrupting,
    interruptNotice,
    send,
  } = useChatSession({ playbackEnabled: true, nativeVoicePlaying });
  const [controlError, setControlError] = useState<string | null>(null);
  const [displaySettingsOpen, setDisplaySettingsOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const [homeRequest, setHomeRequest] = useState<HomeRequest | null>(() => {
    if ("__TAURI_INTERNALS__" in window) return null;
    try {
      const raw = sessionStorage.getItem("cw2.preview.home-request");
      const value: unknown = raw ? JSON.parse(raw) : null;
      if (
        value &&
        typeof value === "object" &&
        "sessionId" in value &&
        typeof value.sessionId === "string" &&
        "text" in value &&
        typeof value.text === "string"
      )
        return { sessionId: value.sessionId, text: value.text };
    } catch {
      /* Browser session storage is optional. */
    }
    return null;
  });
  useEffect(() => {
    if (!("__TAURI_INTERNALS__" in window)) {
      try {
        sessionStorage.removeItem("cw2.preview.home-request");
      } catch {
        /* Storage unavailable. */
      }
      return;
    }
    let live = true;
    let stop: (() => void) | undefined;
    void import("@tauri-apps/api/event")
      .then(({ listen }) =>
        listen<HomeRequest>(
          "review-home-request",
          (e) => {
            if (live) setHomeRequest(e.payload);
          },
          { target: { kind: "WebviewWindow", label: "avatar-overlay" } },
        ),
      )
      .then((off) => {
        if (live) stop = off;
        else off();
      })
      .catch(() => {
        if (live) setControlError("暂时无法接收家居请求");
      });
    return () => {
      live = false;
      stop?.();
    };
  }, []);
  const [sending, setSending] = useState(false);
  const dialogueRef = useRef<HTMLParagraphElement>(null);
  const subtitleGenerationRef = useRef<string | null>(null);
  const pushToTalkGuardRef = useRef<(() => void) | null>(null);
  const {
    preferences,
    desktopHost,
    nativeVoiceConfigured,
    error: preferenceError,
    setDisplay,
  } = useDesktopPreferences();
  useEffect(() => {
    if (!nativeVoiceConfigured) return;
    let active = true;
    let timer: number | undefined;
    const ownerSession =
      connection === "connected" && !resetting && sessionId
        ? readConversationScope()
            .then((scope) =>
              scope.participant_id === OWNER_SCOPE.participant_id &&
              scope.scene_id === null
                ? sessionId
                : null,
            )
            .catch(() => null)
        : Promise.resolve(null);
    async function poll() {
      try {
        const [{ invoke }, boundSession] = await Promise.all([
          import("@tauri-apps/api/core"),
          ownerSession,
        ]);
        if (!active) return;
        const state = await invoke<string | null>("sync_voice_terminal", {
          sessionId: boundSession,
        });
        if (!active) return;
        setNativeVoice(
          typeof state === "string" && Object.hasOwn(nativeVoiceLabels, state)
            ? state
            : "offline",
        );
      } catch {
        if (active) setNativeVoice("offline");
      }
      if (active) timer = window.setTimeout(() => void poll(), 400);
    }
    void poll();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [nativeVoiceConfigured, sessionId, connection, resetting]);

  async function toggleNativeVoice() {
    try {
      const { invoke } = await import("@tauri-apps/api/core");
      setNativeVoice(
        await invoke<string | null>("sync_voice_terminal", {
          sessionId: null,
          muted: nativeVoice !== "muted",
        }),
      );
    } catch {
      setControlError("无法切换麦克风静音");
    }
  }

  const isInteractiveAtPoint = useCallback(
    (clientX: number, clientY: number) =>
      hitTest(clientX, clientY).length > 0 ||
      isPointInsideDesktopPetChrome(document, { x: clientX, y: clientY }),
    [hitTest],
  );
  const pointerPresence = useDesktopPointerPresence({ isInteractiveAtPoint });
  const avatarDrag = useDesktopAvatarDrag({
    hitTest,
    touch,
    onError: setControlError,
  });
  const latestAssistant = messages.findLast(
    (message) => message.role === "assistant",
  );
  const dialogue = latestAssistant
    ? latestAssistant.text
    : character?.greeting || "";
  const displayDialogue = normalizeDesktopSubtitle(dialogue);
  const pending = latestAssistant?.pending ?? false;
  const showDialogue =
    preferences.showSubtitles && Boolean(displayDialogue || pending);
  const noticeOutsideDialogue = showDialogue ? "" : interruptNotice;
  const voiceConnecting =
    !voiceConnected &&
    (voiceCall.switching ||
      ["requesting", "connecting", "reconnecting"].includes(voiceState));
  const canUseVoice = Boolean(
    sessionId && connection === "connected" && !resetting && !voiceConnecting,
  );
  const canSend = Boolean(
    sessionId && connection === "connected" && !resetting,
  );

  useEffect(() => {
    const dialogueElement = dialogueRef.current;
    if (!dialogueElement) return;
    const generationId = latestAssistant?.generationId;
    if (!generationId) {
      subtitleGenerationRef.current = null;
      dialogueElement.scrollTop = 0;
      return;
    }
    if (subtitleGenerationRef.current !== generationId) {
      subtitleGenerationRef.current = generationId;
      dialogueElement.scrollTop = 0;
    }
    if (subtitlePlayback?.generationId !== generationId) return;
    if (subtitlePlayback.playedTextUnits <= 0) {
      dialogueElement.scrollTop = 0;
      return;
    }
    const totalTextUnits = countSubtitleTextUnits(displayDialogue);
    if (totalTextUnits <= 0) return;
    const computedLineHeight = Number.parseFloat(
      window.getComputedStyle(dialogueElement).lineHeight,
    );
    const lineHeight =
      computedLineHeight > 4
        ? computedLineHeight
        : dialogueElement.clientHeight / 3;
    const nextScrollTop = calculatePagedSubtitleScrollTop({
      playedTextUnits: subtitlePlayback.playedTextUnits,
      totalTextUnits,
      scrollHeight: dialogueElement.scrollHeight,
      clientHeight: dialogueElement.clientHeight,
      lineHeight,
    });
    dialogueElement.scrollTop = Math.max(
      dialogueElement.scrollTop,
      nextScrollTop,
    );
  }, [displayDialogue, latestAssistant?.generationId, subtitlePlayback]);

  useEffect(
    () => () => {
      pushToTalkGuardRef.current?.();
      pushToTalkGuardRef.current = null;
    },
    [],
  );

  const beginDesktopPushToTalk = () => {
    pushToTalkGuardRef.current?.();
    pushToTalkGuardRef.current = acquireNativeInteractionGuard("push-to-talk");
    beginPushToTalk();
  };

  const endDesktopPushToTalk = () => {
    endPushToTalk();
    pushToTalkGuardRef.current?.();
    pushToTalkGuardRef.current = null;
  };

  const sendDraft = async () => {
    const text = draft.trim();
    if (!text || !canSend || sending || !voiceCall.canSendDuringVoice) return;
    setSending(true);
    try {
      if (await send(text))
        setDraft((current) => (current === draft ? "" : current));
    } finally {
      setSending(false);
    }
  };

  const openControlCenter = useCallback(
    async (section: "overview" | "voice" = "overview"): Promise<boolean> => {
      setControlError(null);
      try {
        if ("__TAURI_INTERNALS__" in window) {
          const { invoke } = await import("@tauri-apps/api/core");
          if (section === "overview") await invoke("show_control_center");
          else await invoke("show_control_center", { section });
          return true;
        }
        window.location.assign(
          section === "voice"
            ? "/desktop-settings?section=voice"
            : "/desktop-settings",
        );
        return true;
      } catch (openError: unknown) {
        const reason =
          openError instanceof Error ? openError.message : String(openError);
        setControlError(
          reason ? `无法打开桌宠设置：${reason}` : "无法打开桌宠设置",
        );
        return false;
      }
    },
    [],
  );

  useEffect(() => {
    if (!shouldAutoOpenDesktopOnboarding(desktopHost)) return;
    const autoOpen = async () => {
      try {
        const { invoke } = await import("@tauri-apps/api/core");
        await invoke("show_control_center");
      } catch {
        releaseDesktopOnboardingAutoOpen();
      }
    };
    void autoOpen();
  }, [desktopHost]);

  return (
    <main
      className="desktop-pet-shell"
      data-connection={connection}
      data-actions-active={
        displaySettingsOpen ||
        voiceTransmitting ||
        sending ||
        Boolean(draft.trim())
      }
      data-pointer-inside={pointerPresence.pointerInside}
      onPointerEnter={pointerPresence.onPointerEnter}
      onPointerMove={pointerPresence.onPointerMove}
      onPointerLeave={pointerPresence.onPointerLeave}
    >
      <AssistantDelivery />
      <SkillConfirmationPrompt sessionId={sessionId} />
      <button
        className="desktop-pet-avatar"
        type="button"
        onPointerDown={avatarDrag.onPointerDown}
        onPointerMove={avatarDrag.onPointerMove}
        onPointerUp={avatarDrag.onPointerUp}
        onPointerCancel={avatarDrag.onPointerCancel}
        aria-label="摸摸绫地宁宁"
        data-avatar-status={snapshot?.status ?? "loading"}
      >
        <canvas key={rendererKind} ref={canvasRef} />
      </button>

      {showDialogue ? (
        <section
          className="desktop-pet-dialogue"
          aria-live="polite"
          data-native-interactive="true"
        >
          <small>{character?.display_name ?? "绫地宁宁"}</small>
          <p ref={dialogueRef}>
            {displayDialogue}
            {pending ? <i className="typing-caret" /> : null}
          </p>
          {interruptNotice && (
            <span role="status" className="desktop-pet-reply-status">
              {interruptNotice}
            </span>
          )}
        </section>
      ) : null}

      {displaySettingsOpen ? (
        <fieldset
          className="desktop-pet-display-settings"
          data-native-interactive="true"
        >
          <legend>显示</legend>
          <label>
            <input
              type="checkbox"
              checked={preferences.showSubtitles}
              onChange={(event) =>
                void setDisplay({
                  showSubtitles: event.currentTarget.checked,
                })
              }
            />
            字幕
          </label>
        </fieldset>
      ) : null}

      {homeRequest && homeRequest.sessionId === sessionId && (
        <div className="desktop-home-request" data-native-interactive="true">
          <HomeRequestPreview
            text={homeRequest.text}
            onCancel={() => setHomeRequest(null)}
            disabled={!canSend || sending || !voiceCall.canSendDuringVoice}
            onSend={async () => {
              if (sending) return;
              setSending(true);
              try {
                if (await send(homeRequest.text))
                  setHomeRequest((current) =>
                    current === homeRequest ? null : current,
                  );
              } finally {
                setSending(false);
              }
            }}
          />
        </div>
      )}
      {homeRequest && sessionId && homeRequest.sessionId !== sessionId && (
        <div
          className="desktop-home-request home-request-preview"
          role="status"
          data-native-interactive="true"
        >
          对话已切换，请从当前会话重新选择家居设备。
          <button type="button" onClick={() => setHomeRequest(null)}>
            关闭
          </button>
        </div>
      )}
      <div className="desktop-pet-input-row">
        <form
          className="desktop-pet-composer"
          data-native-interactive="true"
          onSubmit={(event) => {
            event.preventDefault();
            void sendDraft();
          }}
        >
          <input
            type="text"
            value={draft}
            onChange={(event) => setDraft(event.currentTarget.value)}
            placeholder={`和${character?.display_name ?? "绫地宁宁"}说点什么…`}
            aria-label="桌宠文字消息"
            autoComplete="off"
            disabled={!canSend}
          />
          <button
            type="submit"
            aria-label="发送文字消息"
            title="发送"
            disabled={
              !canSend ||
              sending ||
              !voiceCall.canSendDuringVoice ||
              !draft.trim()
            }
          >
            <ProductIcon name="send" />
          </button>
        </form>

        <nav
          className="desktop-pet-actions"
          aria-label="桌宠操作"
          data-native-interactive="true"
        >
          <button
            type="button"
            onClick={() => void openControlCenter()}
            aria-label="所有设置"
            title="所有设置"
          >
            <ProductIcon name="controlCenter" />
          </button>
          <button
            className={displaySettingsOpen ? "active" : ""}
            type="button"
            onClick={() => setDisplaySettingsOpen((open) => !open)}
            aria-label="桌宠显示设置"
            aria-expanded={displaySettingsOpen}
            title="字幕与状态显示"
          >
            <ProductIcon name="captions" />
          </button>
          {nativeVoice !== null ? (
            <button
              className={nativeVoicePlaying ? "voice active" : "voice ready"}
              type="button"
              onClick={() => void toggleNativeVoice()}
              aria-label={
                nativeVoice === "muted" ? "恢复语音唤醒" : "静音语音终端"
              }
              aria-pressed={nativeVoice === "muted"}
              title={nativeVoiceLabels[nativeVoice] ?? "语音终端"}
            >
              <ProductIcon name="microphone" />
              <span className="desktop-pet-voice-status" role="status">
                {nativeVoiceLabels[nativeVoice] ?? "语音终端"}
              </span>
            </button>
          ) : (
            <>
              <button
                className={
                  "voice " +
                  (voiceConnected
                    ? "active"
                    : voiceState === "unsupported"
                      ? "unavailable"
                      : "ready")
                }
                type="button"
                onClick={() => void toggleVoice()}
                disabled={!canUseVoice}
                aria-label={
                  voiceConnected
                    ? "挂断"
                    : voiceConnecting
                      ? "正在连接语音…"
                      : voiceState === "unsupported"
                        ? "检查麦克风不可用原因"
                        : "开始语音"
                }
                aria-pressed={voiceConnected}
                title={
                  voiceConnected
                    ? "挂断"
                    : voiceConnecting
                      ? "正在连接语音…"
                      : voiceState === "unsupported"
                        ? "麦克风暂不可用，点击查看原因"
                        : "开始语音"
                }
              >
                <ProductIcon name="microphone" />
              </button>
              {(canInterrupt || interrupting) && (
                <button
                  type="button"
                  className="desktop-reply-interrupt"
                  disabled={interrupting}
                  aria-label={interrupting ? "正在打断…" : "打断回复"}
                  title="打断回复"
                  onClick={(event) => {
                    if (document.activeElement === event.currentTarget)
                      event.currentTarget.parentElement
                        ?.querySelector<HTMLButtonElement>("button.voice")
                        ?.focus();
                    void interruptActive();
                  }}
                >
                  <ProductIcon name="stop" />
                </button>
              )}
              <VoiceCallMenu
                call={voiceCall}
                disabled={!canUseVoice}
                onSettings={() => void openControlCenter("voice")}
              />
              {voiceConnected &&
              !voiceCall.muted &&
              voiceActivationMode === "push_to_talk" ? (
                <button
                  className={voiceTransmitting ? "active transmitting" : ""}
                  type="button"
                  onPointerDown={(event) => {
                    event.currentTarget.setPointerCapture?.(event.pointerId);
                    beginDesktopPushToTalk();
                  }}
                  onPointerUp={endDesktopPushToTalk}
                  onPointerCancel={endDesktopPushToTalk}
                  onBlur={endDesktopPushToTalk}
                  aria-label="按住说话"
                  aria-pressed={voiceTransmitting}
                  title="按住说话"
                >
                  <ProductIcon name="pushToTalk" />
                </button>
              ) : null}
            </>
          )}
        </nav>
      </div>

      {avatarWarning ||
      error ||
      preferenceError ||
      controlError ||
      noticeOutsideDialogue ||
      voiceConnecting ? (
        <p
          className="desktop-pet-notice"
          role="status"
          data-native-interactive="true"
        >
          {controlError ??
            preferenceError ??
            error ??
            (noticeOutsideDialogue ||
              (voiceConnecting ? "正在连接语音…" : null)) ??
            avatarWarning ??
            "Live2D 未就绪，已使用安全回退。"}
        </p>
      ) : null}
    </main>
  );
}
