import { useRef } from "react";
import type { useVoiceInput } from "./useVoiceInput";
import type { VoiceEngine } from "./voiceClient";
import "./voice-call-menu.css";

const labels: Record<VoiceEngine, string> = {
  cascade: "传统语音",
  openai: "OpenAI Realtime",
  openai_live: "GPT‑Live",
  fake: "测试语音",
};

export function VoiceCallMenu({
  call,
  disabled,
  onSettings,
  onInterrupt,
}: {
  call: ReturnType<typeof useVoiceInput>;
  disabled: boolean;
  onSettings: () => void;
  onInterrupt: () => void;
}) {
  const details = useRef<HTMLDetailsElement>(null);
  const summary = useRef<HTMLElement>(null);
  const choose = (engine: VoiceEngine) => {
    call.selectEngine(engine);
    if (details.current) details.current.open = false;
    summary.current?.focus();
  };

  return (
    <div className="voice-call-menu" data-native-interactive="true">
      <details
        ref={details}
        onKeyDown={(event) => {
          if (event.key === "Escape" && details.current?.open) {
            event.stopPropagation();
            details.current.open = false;
            summary.current?.focus();
          }
        }}
      >
        <summary ref={summary} aria-label="选择本次通话方式">
          {call.connected && call.engine
            ? labels[call.engine]
            : call.selected
              ? labels[call.selected]
              : labels.cascade}
          <span aria-hidden="true">▾</span>
        </summary>
        <div className="voice-call-menu-options">
          <button
            type="button"
            disabled={disabled || call.switching}
            onClick={() => choose("cascade")}
          >
            传统语音 <small>日常对话 · 角色声线</small>
          </button>
          <button
            type="button"
            disabled={disabled || call.switching}
            onClick={() => choose("openai_live")}
          >
            GPT‑Live 连续通话 <small>连续收音并发送至 OpenAI</small>
          </button>
          {call.connected && (
            <button
              type="button"
              disabled={call.switching}
              onClick={() => {
                if (details.current) details.current.open = false;
                onInterrupt();
              }}
            >
              打断当前回复
            </button>
          )}
          <button type="button" onClick={onSettings}>
            通话设置
          </button>
        </div>
      </details>
      {call.connected && call.engine === "openai" && (
        <small className="voice-call-home-hint">
          家居控制可切到传统语音或 GPT‑Live。
        </small>
      )}
      {call.connected && (
        <button
          type="button"
          disabled={disabled || call.switching}
          aria-pressed={call.muted}
          onClick={() => call.setCallMuted(!call.muted)}
        >
          {call.muted ? "取消静音" : "静音"}
        </button>
      )}
      {call.pendingEngine && (
        <div className="voice-call-menu-status">
          <span role="status">这段说完后切到{labels[call.pendingEngine]}</span>
          <button
            type="button"
            onClick={() =>
              call.pendingEngine && call.switchNow(call.pendingEngine)
            }
          >
            立即切换
          </button>
          <button type="button" onClick={call.cancelSwitch}>
            取消
          </button>
        </div>
      )}
      {call.switching && (
        <span role="status">
          {call.connected ? "正在检查目标通话方式…" : "正在连接语音…"}
        </span>
      )}
      {call.switchError && (
        <div className="voice-call-menu-status">
          <span role="alert">{call.switchError}</span>
          <button type="button" onClick={onSettings}>
            去配置
          </button>
          {call.selected && (
            <button
              type="button"
              onClick={() => call.selected && call.switchNow(call.selected)}
            >
              重试
            </button>
          )}
          {!call.connected && (
            <button type="button" onClick={() => call.switchNow("cascade")}>
              返回传统语音
            </button>
          )}
        </div>
      )}
    </div>
  );
}
