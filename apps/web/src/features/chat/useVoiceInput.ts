import { useCallback, useEffect, useRef, useState } from "react";
import {
  BrowserVoiceClient,
  type VoiceActivationMode,
  type VoiceConnectionState,
  type VoiceDevice,
  type VoiceEngine,
} from "./voiceClient";
import type { PlaybackAckReceipt } from "./runtimeClient";

interface VoiceInputOptions {
  sessionId: string | null;
  onError: (message: string) => void;
  onConnectionChange: (connected: boolean) => void;
  onPlaybackReceipt: (receipt: PlaybackAckReceipt) => void;
  shouldWaitForSwitch: (live: boolean) => boolean;
}

export function useVoiceInput({
  sessionId,
  onError,
  onConnectionChange,
  onPlaybackReceipt,
  shouldWaitForSwitch,
}: VoiceInputOptions) {
  const clientRef = useRef<BrowserVoiceClient | null>(null);
  const [state, setState] = useState<VoiceConnectionState>(() =>
    BrowserVoiceClient.supported() ? "disconnected" : "unsupported",
  );
  const [devices, setDevices] = useState<VoiceDevice[]>([]);
  const [deviceId, setDeviceId] = useState("");
  const [inputLevel, setInputLevel] = useState(0);
  const [activationMode, setActivationModeState] =
    useState<VoiceActivationMode>("push_to_talk");
  const [transmitting, setTransmitting] = useState(false);
  const [engine, setEngine] = useState<VoiceEngine | null>(null);
  const [selected, setSelected] = useState<VoiceEngine | null>(null);
  const [pendingEngine, setPendingEngine] = useState<VoiceEngine | null>(null);
  const [switching, setSwitching] = useState(false);
  const [muted, setMuted] = useState(false);
  const operation = useRef(0);
  const operationBusy = useRef(false);
  const [switchError, setSwitchError] = useState<string | null>(null);
  const effectiveActivation =
    engine === "openai_live" ? "open_mic" : activationMode;

  const invalidateOperation = useCallback(() => {
    operation.current++;
    operationBusy.current = false;
  }, []);

  const [selectionSession, setSelectionSession] = useState(sessionId);
  if (selectionSession !== sessionId) {
    setSelectionSession(sessionId);
    setSelected(null);
    setPendingEngine(null);
    setSwitchError(null);
    setSwitching(false);
  }

  useEffect(() => {
    const client = new BrowserVoiceClient({
      onStateChange: (next) => {
        setState(next);
        onConnectionChange(next === "connected");
      },
      onInputLevel: setInputLevel,
      onDevicesChange: (available, selected) => {
        setDevices(available);
        setDeviceId(selected);
      },
      onPlaybackReceipt,
      onError,
      onEngineChange: setEngine,
    });
    clientRef.current = client;
    return () => {
      clientRef.current = null;
      invalidateOperation();
      void client.dispose(sessionId ?? undefined);
    };
  }, [
    invalidateOperation,
    onConnectionChange,
    onError,
    onPlaybackReceipt,
    sessionId,
  ]);

  const refreshDevices = useCallback(async () => {
    const available = await clientRef.current?.listInputDevices();
    if (!available) return;
    setDevices(available);
    setDeviceId((current) =>
      available.some((device) => device.deviceId === current)
        ? current
        : (available[0]?.deviceId ?? ""),
    );
  }, []);

  const connect = useCallback(
    async (target: VoiceEngine, replacePcId?: string) => {
      const client = clientRef.current;
      if (!sessionId || !client || operationBusy.current) return;
      const epoch = ++operation.current;
      operationBusy.current = true;
      setSwitching(true);
      setSwitchError(null);
      try {
        const resolved = await client.checkEngine(sessionId, target);
        if (operation.current !== epoch) return;
        if (resolved !== target)
          throw new Error("通话方式与请求不符，请重新连接。");
        setTransmitting(false);
        const activation =
          resolved === "openai_live" ? "open_mic" : activationMode;
        client.setActivationMode(activationMode);
        client.setCaptureEnabled(!muted && activation === "open_mic");
        await client.connect(
          sessionId,
          deviceId || undefined,
          resolved,
          replacePcId,
        );
        if (operation.current === epoch) {
          setSelected(target);
          await refreshDevices();
        }
      } catch (error) {
        if (operation.current !== epoch) return;
        setSwitchError(error instanceof Error ? error.message : "通话连接失败");
        setSelected(target);
      } finally {
        if (operation.current === epoch) {
          operationBusy.current = false;
          setSwitching(false);
        }
      }
    },
    [activationMode, deviceId, muted, refreshDevices, sessionId],
  );

  const disconnect = useCallback(async () => {
    operation.current++;
    operationBusy.current = false;
    setSelected(null);
    setPendingEngine(null);
    setSwitchError(null);
    setSwitching(false);
    setMuted(false);
    setTransmitting(false);
    clientRef.current?.setCaptureEnabled(false);
    await clientRef.current?.disconnect(sessionId ?? undefined);
  }, [sessionId]);

  const setActivationMode = useCallback(
    (next: VoiceActivationMode) => {
      setActivationModeState(next);
      setTransmitting(false);
      clientRef.current?.setActivationMode(next);
      if (engine !== "openai_live") {
        clientRef.current?.setCaptureEnabled(!muted && next === "open_mic");
      }
    },
    [engine, muted],
  );

  const setCallMuted = (next: boolean) => {
    setMuted(next);
    setTransmitting(false);
    clientRef.current?.setCaptureEnabled(
      !next && effectiveActivation === "open_mic",
    );
  };

  const beginPushToTalk = useCallback(() => {
    if (
      state !== "connected" ||
      effectiveActivation !== "push_to_talk" ||
      muted ||
      switching
    )
      return;
    clientRef.current?.setCaptureEnabled(true);
    setTransmitting(true);
  }, [effectiveActivation, muted, state, switching]);

  const endPushToTalk = useCallback(() => {
    if (effectiveActivation !== "push_to_talk") return;
    clientRef.current?.setCaptureEnabled(false);
    setTransmitting(false);
  }, [effectiveActivation]);

  const toggle = useCallback(async () => {
    if (operationBusy.current && state !== "connected") return;
    if (
      state === "connected" ||
      state === "connecting" ||
      state === "reconnecting" ||
      state === "requesting"
    ) {
      await disconnect();
    } else {
      await connect(selected ?? "cascade");
    }
  }, [connect, disconnect, selected, state]);

  const switchNow = useCallback(
    (target: VoiceEngine) => {
      if (operationBusy.current) return;
      setPendingEngine(null);
      void connect(target, clientRef.current?.connection?.pcId);
    },
    [connect],
  );

  const selectEngine = (target: VoiceEngine) => {
    setSwitchError(null);
    if (operationBusy.current) return;
    if (state !== "connected") {
      setSelected(target);
      setPendingEngine(null);
    } else if (target === engine) {
      setPendingEngine(null);
    } else if (
      transmitting ||
      clientRef.current?.hasPendingMedia ||
      shouldWaitForSwitch(engine === "openai_live")
    ) {
      setPendingEngine(target);
    } else {
      switchNow(target);
    }
  };

  useEffect(() => {
    if (!pendingEngine || state !== "connected") return;
    const timer = window.setInterval(() => {
      if (
        !transmitting &&
        !clientRef.current?.hasPendingMedia &&
        !shouldWaitForSwitch(engine === "openai_live")
      ) {
        switchNow(pendingEngine);
      }
    }, 150);
    return () => window.clearInterval(timer);
  }, [
    engine,
    pendingEngine,
    shouldWaitForSwitch,
    state,
    switchNow,
    transmitting,
  ]);

  const getLivePcId = useCallback(() => {
    const connection = clientRef.current?.connection;
    return connection?.engine === "openai_live" ? connection.pcId : null;
  }, []);

  const stopLiveOutput = useCallback(
    () => clientRef.current?.stopLiveOutput(),
    [],
  );

  const stopRemotePlayback = useCallback(
    (generationId?: string) =>
      clientRef.current?.stopRemotePlayback(generationId, "interrupted"),
    [],
  );

  return {
    state,
    connected: state === "connected",
    canSendDuringVoice:
      !switching && (engine !== "openai_live" || state === "connected"),
    devices,
    deviceId,
    inputLevel,
    activationMode: effectiveActivation,
    engine,
    selected,
    pendingEngine,
    switching,
    switchError,
    muted,
    setCallMuted,
    selectEngine,
    switchNow,
    cancelSwitch: () => setPendingEngine(null),
    getLivePcId,
    stopLiveOutput,
    transmitting,
    setDeviceId,
    setActivationMode,
    beginPushToTalk,
    endPushToTalk,
    refreshDevices,
    toggle,
    disconnect,
    stopRemotePlayback,
  };
}
