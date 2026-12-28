import { useEffect, useLayoutEffect, useRef, useState } from "react";

import {
  getTtsConfiguration,
  testTtsConfiguration,
  updateTtsConfiguration,
} from "../chat/runtimeClient";
import type {
  TtsConfigurationCredential,
  TtsConfigurationRegistration,
  TtsConfigurationSnapshot,
  TtsConfigurationUiField,
} from "../chat/types";
import { useSettingsOperation } from "../settings/useSettingsOperation";
import { SettingsSecretField, SettingsToggle } from "./SettingsPrimitives";
import "./tts-configuration.css";

const INTERNAL_FIELDS = new Set(["provider_id", "updated_at"]);

type TtsConfigurationPanelProps = {
  registration: TtsConfigurationRegistration;
  registrations: TtsConfigurationRegistration[];
  onBusyChange: (busy: boolean) => void;
  onProviderIdChange: (providerId: string) => void;
  onSaved: () => Promise<void>;
};

export function TtsConfigurationPanel({
  registration,
  registrations,
  onProviderIdChange,
  onBusyChange,
  onSaved,
}: TtsConfigurationPanelProps) {
  const {
    provider_id: providerId,
    credential,
    ui_schema: { fields },
  } = registration;
  const [configuration, setConfiguration] =
    useState<TtsConfigurationSnapshot | null>(null);
  const [secret, setSecret] = useState("");
  const [clearSecret, setClearSecret] = useState(false);
  const { busy, notice, setNotice, run } = useSettingsOperation<
    "save" | "test"
  >();

  const mounted = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useLayoutEffect(() => {
    if (!busy) return;
    onBusyChange(true);
    return () => onBusyChange(false);
  }, [busy, onBusyChange]);

  useEffect(() => {
    let active = true;
    void getTtsConfiguration(providerId)
      .then((item) => {
        if (!active) return;
        if (item.provider_id !== providerId)
          throw new Error("返回的配置与所选语音不符。");
        setConfiguration(item);
      })
      .catch((error: unknown) => {
        if (active)
          setNotice({
            tone: "error",
            text: errorMessage(error, "读取 TTS 配置失败"),
          });
      });
    return () => {
      active = false;
    };
  }, [providerId, setNotice]);

  const change = (field: string, value: string | number | boolean) => {
    setConfiguration((current) =>
      current ? { ...current, [field]: value } : current,
    );
  };

  const persist = async () => {
    if (!configuration) throw new Error("TTS 配置尚未加载");
    const updated = await updateTtsConfiguration(
      providerId,
      editableConfiguration(
        configuration,
        registration,
        secret.trim(),
        clearSecret,
      ),
    );
    if (!mounted.current) return;
    if (updated.provider_id !== providerId)
      throw new Error("返回的配置与所选语音不符。");
    setConfiguration(updated);
    setSecret("");
    setClearSecret(false);
    await onSaved();
  };

  const save = async () => {
    if (!configuration || busy) return;
    await run(
      "save",
      persist,
      {
        success: `${registration.display_name}配置已保存。`,
        error: "保存失败",
      },
      () => mounted.current,
    );
  };

  const test = async () => {
    if (!configuration || busy) return;
    await run(
      "test",
      async () => {
        await persist();
        if (!mounted.current) throw new Error("配置目标已切换，请重新测试。");
        return testTtsConfiguration(providerId);
      },
      {
        pending: "正在保存配置并生成一小段测试语音…",
        success: (result) =>
          result.status === "ok"
            ? `连接、音色与实时音频可用（${result.duration_ms ?? 0} ms）。`
            : `测试结果：${result.status}`,
        error: "连接测试失败",
      },
      () => mounted.current,
    );
  };

  const groupId = registration.presentation.group_id;
  const availableRegistrations = groupId
    ? registrations.filter((item) => item.presentation.group_id === groupId)
    : [registration];
  const secretField =
    credential && configuration?.[credential.configured_field] === true
      ? fields.find(
          (field) =>
            field.key === credential.field_key && field.control === "secret",
        )
      : undefined;
  const advanced = advancedFields(fields);

  return (
    <section className="tts-configuration-panel" aria-label="TTS Provider 设置">
      <header>
        <div>
          <h2>
            {registration.presentation.group_display_name ??
              registration.display_name}
            设置
          </h2>
          <p>
            {registration.display_name}
            {registration.configuration_schema.description
              ? `：${registration.configuration_schema.description}`
              : ""}
          </p>
        </div>
        <div className="tts-configuration-controls">
          <label className="tts-configuration-selector">
            <span>合成方式</span>
            <select
              aria-label="TTS 配置入口"
              value={providerId}
              disabled={Boolean(busy)}
              onChange={(event) =>
                onProviderIdChange(event.currentTarget.value)
              }
            >
              {availableRegistrations.map((item) => (
                <option value={item.provider_id} key={item.provider_id}>
                  {item.display_name}
                </option>
              ))}
            </select>
          </label>
          {configuration &&
          fields.some(
            (field) => field.key === "enabled" && field.control === "toggle",
          ) ? (
            <SettingsToggle
              label="启用语音服务"
              description=""
              checked={configuration.enabled === true}
              disabled={Boolean(busy)}
              onChange={(enabled) => change("enabled", enabled)}
            />
          ) : null}
        </div>
      </header>

      {configuration ? (
        <fieldset className="tts-configuration-fields" disabled={Boolean(busy)}>
          {regularFields(fields, credential).map((field) =>
            field.control === "secret" && credential ? (
              <SettingsSecretField
                key={field.key}
                label={field.label}
                ariaLabel={field.label}
                configured={configuration[credential.configured_field] === true}
                value={secret}
                disabled={Boolean(busy)}
                help={field.help_text}
                onChange={setSecret}
              />
            ) : (
              <ConfigurationField
                key={field.key}
                field={field}
                value={configuration[field.key]}
                onChange={(value) => change(field.key, value)}
              />
            ),
          )}
          {advanced.length ? (
            <details className="tts-configuration-wide-field">
              <summary>高级设置</summary>
              <div className="tts-configuration-fields">
                {advanced.map((field) => (
                  <ConfigurationField
                    key={field.key}
                    field={field}
                    value={configuration[field.key]}
                    onChange={(value) => change(field.key, value)}
                  />
                ))}
              </div>
            </details>
          ) : null}
        </fieldset>
      ) : (
        <p className="desktop-settings-empty">
          {notice?.text ?? "正在读取可配置的 TTS Provider…"}
        </p>
      )}

      {secretField && (
        <label className="tts-configuration-clear-key">
          <input
            type="checkbox"
            disabled={Boolean(busy)}
            checked={clearSecret}
            onChange={(event) => setClearSecret(event.currentTarget.checked)}
          />
          移除此 Provider 单独保存的 {secretField.label}
        </label>
      )}

      <footer data-settings-target="test-voice" tabIndex={-1}>
        <span role={notice ? "status" : undefined} data-tone={notice?.tone}>
          {notice?.text}
        </span>
        <div>
          <button
            type="button"
            disabled={Boolean(busy) || !configuration}
            onClick={() => void test()}
          >
            {busy === "test" ? "测试中…" : "保存并试听"}
          </button>
          <button
            type="button"
            disabled={Boolean(busy) || !configuration}
            onClick={() => void save()}
          >
            {busy === "save" ? "保存中…" : "保存配置"}
          </button>
        </div>
      </footer>
    </section>
  );
}

function ConfigurationField({
  field,
  value,
  onChange,
}: {
  field: TtsConfigurationUiField;
  value: unknown;
  onChange: (value: string | number | boolean) => void;
}) {
  if (field.control === "toggle") {
    return (
      <label>
        <span>{field.label}</span>
        <input
          type="checkbox"
          checked={value === true}
          onChange={(event) => onChange(event.currentTarget.checked)}
        />
        {field.help_text ? <small>{field.help_text}</small> : null}
      </label>
    );
  }
  if (field.control === "select") {
    return (
      <label>
        <span>{field.label}</span>
        <select
          value={scalarText(value)}
          onChange={(event) =>
            onChange(
              optionValue(field.options ?? [], event.currentTarget.value),
            )
          }
        >
          {field.options.map((option) => (
            <option value={String(option.value)} key={String(option.value)}>
              {option.label}
            </option>
          ))}
        </select>
        {field.help_text ? <small>{field.help_text}</small> : null}
      </label>
    );
  }
  if (field.control === "number") {
    return (
      <label>
        <span>{field.label}</span>
        <input
          type="number"
          value={typeof value === "number" ? value : ""}
          min={field.minimum ?? undefined}
          max={field.maximum ?? undefined}
          step={field.step ?? "any"}
          onChange={(event) => onChange(Number(event.currentTarget.value))}
        />
        {field.help_text ? <small>{field.help_text}</small> : null}
      </label>
    );
  }
  if (field.control === "textarea") {
    return (
      <label className="tts-configuration-wide-field">
        <span>{field.label}</span>
        <textarea
          rows={2}
          value={scalarText(value)}
          placeholder={field.placeholder}
          onChange={(event) => onChange(event.currentTarget.value)}
        />
        {field.help_text ? <small>{field.help_text}</small> : null}
      </label>
    );
  }
  return (
    <label>
      <span>{field.label}</span>
      <input
        value={scalarText(value)}
        placeholder={field.placeholder}
        onChange={(event) => onChange(event.currentTarget.value)}
      />
      {field.help_text ? <small>{field.help_text}</small> : null}
    </label>
  );
}

function regularFields(
  fields: TtsConfigurationUiField[],
  credential: TtsConfigurationCredential | null,
) {
  return fields.filter(
    (field) =>
      !field.advanced &&
      field.key !== "enabled" &&
      !INTERNAL_FIELDS.has(field.key) &&
      (field.control !== "secret" || field.key === credential?.field_key),
  );
}

function advancedFields(fields: TtsConfigurationUiField[]) {
  return fields.filter(
    (field) =>
      field.advanced &&
      field.control !== "secret" &&
      !INTERNAL_FIELDS.has(field.key),
  );
}

function editableConfiguration(
  configuration: TtsConfigurationSnapshot,
  registration: TtsConfigurationRegistration,
  secret: string,
  clearSecret: boolean,
): Record<string, unknown> {
  const {
    credential,
    ui_schema: { fields },
  } = registration;
  const payload = Object.fromEntries(
    fields
      .filter(
        (field) =>
          field.control !== "secret" &&
          !INTERNAL_FIELDS.has(field.key) &&
          field.key in configuration,
      )
      .map((field) => [field.key, configuration[field.key]]),
  );
  if (credential) {
    if (secret) payload[credential.field_key] = secret;
    if (clearSecret) payload[credential.clear_field] = true;
  }
  return payload;
}

function scalarText(value: unknown): string {
  return typeof value === "string" || typeof value === "number"
    ? String(value)
    : "";
}

function optionValue(
  options: Array<{ value: string | number | boolean }>,
  selected: string,
): string | number | boolean {
  return (
    options.find((option) => String(option.value) === selected)?.value ??
    selected
  );
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}
