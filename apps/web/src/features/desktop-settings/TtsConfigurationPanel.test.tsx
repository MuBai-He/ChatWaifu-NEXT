import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as runtimeClient from "../chat/runtimeClient";
import type {
  TtsConfigurationRegistration,
  TtsConfigurationSnapshot,
  TtsProviderSnapshot,
} from "../chat/types";
import { VoiceSettingsSection } from "../settings/VoiceSettingsSection";
import type { CommonSettingsContext } from "../settings/SettingsRuntimeContext";

vi.mock("../chat/RealtimeConfigurationPanel", () => ({
  RealtimeConfigurationPanel: () => null,
}));

vi.mock("../chat/runtimeClient", () => ({
  getTtsConfiguration: vi.fn(),
  getTtsConfigurationRegistrations: vi.fn(),
  testTtsConfiguration: vi.fn(),
  updateTtsConfiguration: vi.fn(),
}));

describe("TtsConfigurationPanel", () => {
  beforeEach(() => {
    vi.mocked(runtimeClient.getTtsConfigurationRegistrations).mockResolvedValue(
      registrations(),
    );
    vi.mocked(runtimeClient.getTtsConfiguration).mockImplementation(
      (providerId) => Promise.resolve(configuration(providerId)),
    );
    vi.mocked(runtimeClient.updateTtsConfiguration).mockImplementation(
      (providerId) => Promise.resolve(configuration(providerId)),
    );
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("renders provider fields from the Runtime registry and switches entries", async () => {
    render(<VoiceSettingsSection context={voiceContext("cloud_beta_voice")} />);

    expect(
      await screen.findByRole("region", { name: "TTS Provider 设置" }),
    ).toBeTruthy();
    expect(screen.getAllByText("Cloud Beta Voice").length).toBeGreaterThan(0);
    expect(await screen.findByText("基础情绪指令")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Access Token"), {
      target: { value: "draft" },
    });
    const method = screen.getByRole("combobox", { name: "TTS 配置入口" });
    fireEvent.change(method, {
      target: { value: "cloud_alpha_voice" },
    });
    await screen.findByDisplayValue("alpha-v1");
    expect(screen.getByLabelText("Access Token")).toHaveProperty("value", "");
    expect(screen.queryByText("基础情绪指令")).toBeNull();
    fireEvent.change(screen.getByLabelText("TTS 配置入口"), {
      target: { value: "cloud_beta_voice" },
    });
    await screen.findByDisplayValue("beta-v2");
    expect(screen.getByLabelText("Access Token")).toHaveProperty("value", "");
    expect(
      runtimeClient.getTtsConfigurationRegistrations,
    ).toHaveBeenCalledOnce();
  });

  it("uses credential metadata for configured state and clear payload", async () => {
    render(
      <VoiceSettingsSection context={voiceContext("cloud_alpha_voice")} />,
    );

    expect(
      await screen.findByText("Access Token · 已在 Runtime 本地配置"),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByLabelText("移除此 Provider 单独保存的 Access Token"),
    );
    fireEvent.click(screen.getByRole("button", { name: "保存配置" }));

    await waitFor(() =>
      expect(runtimeClient.updateTtsConfiguration).toHaveBeenCalledWith(
        "cloud_alpha_voice",
        expect.objectContaining({ revoke_token: true }),
      ),
    );
    const payload = vi.mocked(runtimeClient.updateTtsConfiguration).mock
      .calls[0]?.[1];
    expect(payload).not.toHaveProperty("clear_api_key");
  });

  it.each(["empty", "unavailable"])(
    "keeps the editor closed when the registry is %s",
    async (state) => {
      const registry = vi.mocked(
        runtimeClient.getTtsConfigurationRegistrations,
      );
      if (state === "empty") registry.mockResolvedValueOnce([]);
      else registry.mockRejectedValueOnce(new Error("offline"));
      render(
        <VoiceSettingsSection context={voiceContext("cloud_alpha_voice")} />,
      );
      if (state === "unavailable")
        await screen.findByText(/语音配置入口暂时无法读取/);
      else await waitFor(() => expect(registry).toHaveBeenCalledOnce());
      expect(
        screen.queryByRole("region", { name: "TTS Provider 设置" }),
      ).toBeNull();
      expect(runtimeClient.getTtsConfiguration).not.toHaveBeenCalled();
    },
  );

  it("keeps a rejected draft editable without refreshing the provider list", async () => {
    const context = voiceContext("cloud_alpha_voice");
    vi.mocked(runtimeClient.updateTtsConfiguration).mockRejectedValueOnce(
      new Error("保存被拒绝"),
    );
    render(<VoiceSettingsSection context={context} />);
    fireEvent.change(await screen.findByLabelText("Access Token"), {
      target: { value: "retry-draft" },
    });
    fireEvent.click(screen.getByText("保存配置"));
    await screen.findByText("保存被拒绝");
    expect(screen.getByLabelText("Access Token")).toHaveProperty(
      "value",
      "retry-draft",
    );
    expect(screen.getByLabelText("选择角色语音")).toHaveProperty(
      "disabled",
      false,
    );
    expect(context.voice.refreshTtsProviders).not.toHaveBeenCalled();
  });

  it("opens an unavailable configurable voice without switching playback and clears its draft on departure", async () => {
    const context = voiceContext();
    render(<VoiceSettingsSection context={context} />);
    const choice = await screen.findByRole("option", { name: "Cloud Suite" });
    await waitFor(() => expect(choice).toHaveProperty("disabled", false));
    expect(
      screen.queryByRole("region", { name: "TTS Provider 设置" }),
    ).toBeNull();
    fireEvent.change(screen.getByRole("combobox", { name: "选择角色语音" }), {
      target: { value: "tts-provider-group:cloud_suite" },
    });
    expect(await screen.findByText("基础情绪指令")).toBeTruthy();
    expect(context.voice.changeTtsProvider).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "使用此语音" })).toHaveProperty(
      "disabled",
      true,
    );
    fireEvent.change(screen.getByLabelText("Access Token"), {
      target: { value: "synthetic-draft-must-clear" },
    });
    fireEvent.change(screen.getByRole("combobox", { name: "选择角色语音" }), {
      target: { value: "local_voice" },
    });
    expect(
      screen.queryByRole("region", { name: "TTS Provider 设置" }),
    ).toBeNull();
    fireEvent.change(screen.getByRole("combobox", { name: "选择角色语音" }), {
      target: { value: "tts-provider-group:cloud_suite" },
    });
    expect(await screen.findByLabelText("Access Token")).toHaveProperty(
      "value",
      "",
    );
    expect(context.voice.changeTtsProvider).not.toHaveBeenCalled();
  });

  it("does not reopen a configuration after a late read of a departed voice", async () => {
    let complete!: (value: TtsConfigurationSnapshot) => void;
    vi.mocked(runtimeClient.getTtsConfiguration).mockReturnValue(
      new Promise((resolve) => {
        complete = resolve;
      }),
    );
    render(<VoiceSettingsSection context={voiceContext()} />);
    const choice = await screen.findByRole("option", { name: "Cloud Suite" });
    await waitFor(() => expect(choice).toHaveProperty("disabled", false));
    fireEvent.change(screen.getByRole("combobox", { name: "选择角色语音" }), {
      target: { value: "tts-provider-group:cloud_suite" },
    });
    await waitFor(() =>
      expect(runtimeClient.getTtsConfiguration).toHaveBeenCalledWith(
        "cloud_beta_voice",
      ),
    );
    fireEvent.change(screen.getByRole("combobox", { name: "选择角色语音" }), {
      target: { value: "local_voice" },
    });
    await act(async () => {
      complete(configuration("cloud_beta_voice"));
      await Promise.resolve();
    });
    expect(
      screen.queryByRole("region", { name: "TTS Provider 设置" }),
    ).toBeNull();
  });

  it("activates the pending voice only after configuration becomes available and the user chooses it", async () => {
    const context = voiceContext();
    const rendered = render(<VoiceSettingsSection context={context} />);
    const option = await screen.findByRole("option", { name: "Cloud Suite" });
    await waitFor(() => expect(option).toHaveProperty("disabled", false));
    fireEvent.change(screen.getByRole("combobox", { name: "选择角色语音" }), {
      target: { value: "tts-provider-group:cloud_suite" },
    });
    const token = await screen.findByLabelText("Access Token");
    fireEvent.change(token, { target: { value: "save-draft" } });
    fireEvent.click(screen.getByRole("button", { name: "保存配置" }));
    await waitFor(() =>
      expect(context.voice.refreshTtsProviders).toHaveBeenCalled(),
    );
    expect(token).toHaveProperty("value", "");
    expect(context.voice.changeTtsProvider).not.toHaveBeenCalled();
    rendered.rerender(
      <VoiceSettingsSection
        context={{
          ...context,
          voice: {
            ...context.voice,
            ttsProviders: context.voice.ttsProviders.map((provider) =>
              provider.provider_id === "cloud_beta_voice"
                ? { ...provider, status: "ready" }
                : provider,
            ),
          },
        }}
      />,
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "使用此语音" })).toHaveProperty(
        "disabled",
        false,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "使用此语音" }));
    await waitFor(() =>
      expect(context.voice.changeTtsProvider).toHaveBeenCalledWith(
        "cloud_beta_voice",
      ),
    );
  });

  it("does not start an audio test after its pending save completes on an unmounted panel", async () => {
    let complete!: (value: TtsConfigurationSnapshot) => void;
    vi.mocked(runtimeClient.updateTtsConfiguration).mockReturnValue(
      new Promise((resolve) => {
        complete = resolve;
      }),
    );
    const context = voiceContext("cloud_alpha_voice");
    const rendered = render(<VoiceSettingsSection context={context} />);
    await screen.findByLabelText("Access Token");
    fireEvent.click(screen.getByRole("button", { name: "保存并试听" }));
    await waitFor(() =>
      expect(runtimeClient.updateTtsConfiguration).toHaveBeenCalled(),
    );
    expect(screen.getByLabelText("选择角色语音")).toHaveProperty(
      "disabled",
      true,
    );
    expect(screen.getByLabelText("TTS 配置入口")).toHaveProperty(
      "disabled",
      true,
    );
    rendered.unmount();
    await act(async () => {
      complete(configuration("cloud_alpha_voice"));
      await Promise.resolve();
    });
    expect(runtimeClient.testTtsConfiguration).not.toHaveBeenCalled();
    expect(context.voice.refreshTtsProviders).not.toHaveBeenCalled();
  });
});

function voiceContext(
  selected = "local_voice",
): Pick<CommonSettingsContext, "voice"> {
  const provider = (id: string): TtsProviderSnapshot => ({
    provider_id: id,
    display_name: id === "local_voice" ? "Local Voice" : id,
    model: id,
    languages: ["zh"],
    supports_voice_cloning: true,
    supports_style: false,
    supports_speed: true,
    supports_pitch: false,
    native_streaming: true,
    local_only: id === "local_voice",
    status: id === "local_voice" || id === selected ? "ready" : "unavailable",
    model_loaded: false,
    queue_depth: 0,
    selected: id === selected,
    presentation:
      id === "local_voice"
        ? null
        : registrations().find((item) => item.provider_id === id)!.presentation,
  });
  return {
    voice: {
      sessionId: "voice-fixture",
      ttsProviderId: selected,
      ttsSwitching: false,
      ttsProviders: [
        provider("local_voice"),
        provider("cloud_alpha_voice"),
        provider("cloud_beta_voice"),
      ],
      changeTtsProvider: vi.fn(async () => {}),
      refreshTtsProviders: vi.fn(async () => {}),
    },
  };
}

function registrations(): TtsConfigurationRegistration[] {
  return [
    registration("cloud_alpha_voice", "Cloud Alpha Voice", [
      field("enabled", "启用", "toggle"),
      field("model", "模型", "text"),
      field("api_key", "Access Token", "secret"),
    ]),
    registration("cloud_beta_voice", "Cloud Beta Voice", [
      field("enabled", "启用", "toggle"),
      field("model", "模型", "text"),
      field("instruction", "基础情绪指令", "textarea"),
      field("api_key", "Access Token", "secret"),
    ]),
  ];
}

function registration(
  providerId: string,
  displayName: string,
  fields: TtsConfigurationRegistration["ui_schema"]["fields"],
): TtsConfigurationRegistration {
  return {
    provider_id: providerId,
    display_name: displayName,
    configuration_schema_version: "1.0",
    configuration_schema: { properties: {}, required: [] },
    ui_schema: { schema_version: "1.0", fields },
    credential: {
      kind: "api_key",
      field_key: "api_key",
      configured_field: "token_present",
      clear_field: "revoke_token",
      fallback_provider_id: null,
    },
    presentation: {
      group_id: "cloud_suite",
      group_display_name: "Cloud Suite",
      variant_label: providerId.includes("alpha") ? "Alpha" : "Beta",
      group_default: providerId.includes("beta"),
    },
    configuration: configuration(providerId),
  };
}

function field(
  key: string,
  label: string,
  control: TtsConfigurationRegistration["ui_schema"]["fields"][number]["control"],
): TtsConfigurationRegistration["ui_schema"]["fields"][number] {
  return {
    key,
    label,
    control,
    advanced: false,
    options: [],
    minimum: null,
    maximum: null,
    step: null,
    placeholder: "",
    help_text: "",
  };
}

function configuration(providerId: string): TtsConfigurationSnapshot {
  return {
    provider_id: providerId,
    enabled: true,
    model: providerId.includes("beta") ? "beta-v2" : "alpha-v1",
    instruction: providerId.includes("beta") ? "温柔" : "",
    token_present: true,
    updated_at: new Date(0).toISOString(),
  };
}
