import { useCallback, useRef, useState, type RefObject } from "react";

import {
  getMemory,
  getTtsProviders,
  interrupt,
  resetSession,
  selectTtsProvider,
  submitText,
} from "./runtimeClient";
import type { MemoryItem, TtsProviderSnapshot } from "./types";

interface ChatSessionCommandOptions {
  sessionId: string | null;
  connection: "connecting" | "connected" | "offline";
  getLivePcId: () => string | null;
  stopLiveOutput: () => void;
  voiceSwitching: boolean;
  activeGenerationRef: RefObject<string | null>;
  resetting: boolean;
  ttsSwitching: boolean;
  ttsProviderId: string;
  primePlayback: () => void;
  stopText: (generationId?: string) => void;
  stopAudio: (generationId?: string) => void;
  resetSubtitles: () => void;
  setError: (error: string | null) => void;
  setResetting: (resetting: boolean) => void;
  setTtsSwitching: (switching: boolean) => void;
  onTtsProviders: (providers: TtsProviderSnapshot[]) => void;
  onTtsSelected: (providerId: string) => void;
  onMemories: (memories: MemoryItem[]) => void;
  onReset: () => void;
  onInterruptResult: (generationId: string, notice: string) => void;
}

/**
 * Owns user-issued session commands and their cancellation ordering. Runtime
 * events remain in the reducer/socket layer, so commands cannot mutate event
 * state behind that boundary.
 */
export function useChatSessionCommands({
  sessionId,
  connection,
  activeGenerationRef,
  getLivePcId,
  stopLiveOutput,
  voiceSwitching,
  resetting,
  ttsSwitching,
  ttsProviderId,
  primePlayback,
  stopText,
  stopAudio,
  resetSubtitles,
  setError,
  setResetting,
  setTtsSwitching,
  onTtsProviders,
  onTtsSelected,
  onMemories,
  onReset,
  onInterruptResult,
}: ChatSessionCommandOptions) {
  const cancelActiveOutput = useCallback(() => {
    const generationId = activeGenerationRef.current;
    if (generationId) {
      stopText(generationId);
      stopAudio(generationId);
    }
    activeGenerationRef.current = null;
  }, [activeGenerationRef, stopAudio, stopText]);

  const pendingText = useRef<{ key: string; messageId: string } | null>(null);
  const send = useCallback(
    async (text: string) => {
      const normalized = text.trim();
      if (!sessionId || !normalized || voiceSwitching) return false;
      primePlayback();
      if (connection !== "connected") {
        setError("Runtime 事件通道尚未连接，请稍等片刻再发送。");
        return false;
      }
      setError(null);
      const pcId = getLivePcId();
      if (!pcId) cancelActiveOutput();
      try {
        if (pcId) {
          const key = JSON.stringify([sessionId, pcId, normalized]);
          if (pendingText.current?.key !== key) {
            pendingText.current = { key, messageId: crypto.randomUUID() };
          }
          await submitText(sessionId, normalized, {
            pcId,
            messageId: pendingText.current.messageId,
          });
          pendingText.current = null;
        } else {
          await submitText(sessionId, normalized);
        }
        return true;
      } catch (error: unknown) {
        setError(errorMessage(error, "消息发送失败"));
        return false;
      }
    },
    [
      cancelActiveOutput,
      connection,
      getLivePcId,
      primePlayback,
      sessionId,
      setError,
      voiceSwitching,
    ],
  );

  const interruptInFlight = useRef(false);
  const [interrupting, setInterrupting] = useState(false);
  const interruptActive = async (wasPlaying: boolean) => {
    const generationId = activeGenerationRef.current;
    if (
      !sessionId ||
      !generationId ||
      connection !== "connected" ||
      interruptInFlight.current
    )
      return;
    interruptInFlight.current = true;
    setInterrupting(true);
    setError(null);
    try {
      cancelActiveOutput();
      const pcId = getLivePcId();
      if (pcId) stopLiveOutput();
      const interrupted = await interrupt(sessionId, pcId ?? undefined);
      onInterruptResult(
        generationId,
        interrupted || wasPlaying ? "已打断回复" : "回复已结束",
      );
    } catch (error: unknown) {
      onInterruptResult(
        generationId,
        `打断失败：${errorMessage(error, "Runtime 未确认")}`,
      );
    } finally {
      interruptInFlight.current = false;
      setInterrupting(false);
    }
  };

  const changeTtsProvider = useCallback(
    async (providerId: string) => {
      if (!sessionId || ttsSwitching || providerId === ttsProviderId) return;
      setTtsSwitching(true);
      setError(null);
      cancelActiveOutput();
      try {
        const selected = await selectTtsProvider(sessionId, providerId);
        onTtsSelected(selected.provider_id);
      } catch (error: unknown) {
        setError(errorMessage(error, "切换语音模型失败"));
      } finally {
        setTtsSwitching(false);
      }
    },
    [
      cancelActiveOutput,
      onTtsSelected,
      sessionId,
      setError,
      setTtsSwitching,
      ttsProviderId,
      ttsSwitching,
    ],
  );

  const refreshTtsProviders = useCallback(async () => {
    if (!sessionId) return;
    const providers = await getTtsProviders(sessionId);
    onTtsProviders(providers);
    const selected = providers.find((provider) => provider.selected);
    if (selected) onTtsSelected(selected.provider_id);
  }, [onTtsProviders, onTtsSelected, sessionId]);

  const resetAll = useCallback(async (): Promise<boolean> => {
    if (!sessionId || resetting) return false;
    setResetting(true);
    setError(null);
    cancelActiveOutput();
    resetSubtitles();
    try {
      await resetSession(sessionId);
      onReset();
      return true;
    } catch (error: unknown) {
      setError(errorMessage(error, "重置失败"));
      return false;
    } finally {
      setResetting(false);
    }
  }, [
    cancelActiveOutput,
    onReset,
    resetSubtitles,
    resetting,
    sessionId,
    setError,
    setResetting,
  ]);

  const refreshMemories = useCallback(async () => {
    onMemories(await getMemory(sessionId));
  }, [onMemories, sessionId]);

  return {
    send,
    interruptActive,
    interrupting,
    changeTtsProvider,
    refreshTtsProviders,
    resetAll,
    refreshMemories,
  };
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}
