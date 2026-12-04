import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import {
  getTtsConfiguration,
  getTtsConfigurationRegistrations,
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
  preferredProviderId?: string;
  registrations?: TtsConfigurationRegistration[];
  onBusyChange?: (busy: boolean) => void;
  onProviderIdChange?: (providerId: string) => Promise<void> | void;
  onSaved: () => Promise<void>;
};

export function TtsConfigurationPanel(props: TtsConfigurationPanelProps) {
  return (
    <TtsConfigurationEditor
      key={props.preferredProviderId ?? "default"}
      {...props}
    />
  );
}

function TtsConfigurationEditor({
  preferredProviderId,
  registrations: providedRegistrations,
  onProviderIdChange,
  onBusyChange,
  onSaved,
}: TtsConfigurationPanelProps) {
  const [loadedRegistrations, setRegistrations] = useState<
    TtsConfigurationRegistration[]
  >([]);
  const [chosenProviderId, setProviderId] = useState(preferredProviderId ?? "");
  const registrations = providedRegistrations ?? loadedRegistrations;
  const providerId =
    chosenProviderId ||
    (preferredProviderId === undefined
      ? (registrations[0]?.provider_id ?? "")
      : "");
  const [storedConfiguration, setConfiguration] =
    useState<TtsConfigurationSnapshot | null>(null);
  const [secretValues, setSecretValues] = useState<Record<string, string>>({});
  const [clearedSecrets, setClearedSecrets] = useState<Set<string>>(
    () => new Set(),
  );
  const { busy, notice, setNotice, run } = useSettingsOperation<
    "save" | "test"
  >();

  const configuration =
    storedConfiguration?.provider_id === providerId
      ? storedConfiguration
      : null;
  const mounted = useRef(false);
  const currentProvider = useRef(providerId);
  useLayoutEffect(() => {
    currentProvider.current = providerId;
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, [providerId]);
  useEffect(() => {
    onBusyChange?.(Boolean(busy));
    return () => onBusyChange?.(false);
  }, [busy, onBusyChange]);

  useEffect(() => {
    if (providedRegistrations) return;
    let active = true;
    void getTtsConfigurationRegistrations()
      .then((items) => {
        if (!active) return;
        setRegistrations(items);
        setNotice(null);
      })
      .catch((error: unknown) => {
        if (!active) return;
        setNotice({
          tone: "error",
          text: errorMessage(error, "读取 TTS 配置注册表失败"),
        });
      });
    return () => {
      active = false;
    };
  }, [providedRegistrations, setNotice]);

  useEffect(() => {
    if (
      !providerId ||
      !registrations.some((item) => item.provider_id === providerId)
    )
      return;
    let active = true;
    void getTtsConfiguration(providerId)
      .then((item) => {
        if (active) setConfiguration(item);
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
  }, [providerId, registrations, setNotice]);

  const registration = useMemo(
    () => registrations.find((item) => item.provider_id === providerId) ?? null,
    [providerId, registrations],
  );

  const selectProvider = async (nextProviderId: string) => {
    setProviderId(nextProviderId);
    setConfiguration(null);
    setSecretValues({});
    setClearedSecrets(new Set());
    await onProviderIdChange?.(nextProviderId);
  };

  const change = (field: string, value: string | number | boolean) => {
    setConfiguration((current) =>
      current ? { ...current, [field]: value } : current,
    );
  };

  const persist = async () => {
    if (!configuration || !registration) throw new Error("TTS 配置尚未加载");
    const updated = await updateTtsConfiguration(
      registration.provider_id,
      editableConfiguration(
        configuration,
        registration.ui_schema.fields,
        registration.credential,
        secretValues,
        clearedSecrets,
      ),
    );
    if (!mounted.current || currentProvider.current !== updated.provider_id)
      return updated;
    setConfiguration(updated);
    setSecretValues({});
    setClearedSecrets(new Set());
    await onSaved();
    return updated;
  };

  const save = async () => {
    if (!configuration || !registration || busy) return;
    await run(
      "save",
      persist,
      {
        success: `${registration.display_name}配置已保存。`,
        error: "保存失败",
      },
      () => mounted.current && currentProvider.current === providerId,
    );
  };

  const test = async () => {
    if (!configuration || !registration || busy) return;
    await run(
      "test",
      async () => {
        const updated = await persist();
        if (!mounted.current || currentProvider.current !== updated.provider_id)
          throw new Error("配置目标已切换，请重新测试。");
        return testTtsConfiguration(updated.provider_id);
      },
      {
        pending: "正在保存配置并生成一小段测试语音…",
        success: (result) =>
          result.status === "ok"
            ? `连接、音色与实时音频可用（${result.duration_ms ?? 0} ms）。`
            : `测试结果：${result.status}`,
        error: "连接测试失败",
      },
      () => mounted.current && currentProvider.current === providerId,
    );
  };

  const preferredRegistration = registrations.find(
    (item) => item.provider_id === preferredProviderId,
  );
  const availableRegistrations = preferredRegistration
    ? registrations.filter((item) =>
        preferredRegistration.presentation?.group_id
          ? item.presentation?.group_id ===
            preferredRegistration.presentation.group_id
          : item.provider_id === preferredRegistration.provider_id,
      )
    : registrations;
  if (preferredProviderId !== undefined && !preferredRegistration) return null;

  return (
    <section className="tts-configuration-panel" aria-label="TTS Provider 设置">
      <header>
        <div>
          <h2>
            {registration?.presentation?.group_display_name ??
              registration?.display_name ??
              "语音服务"}
            设置
          </h2>
          <p>
            {registration?.display_name ?? "正在读取配置注册表"}
            {registration?.configuration_schema.description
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
              disabled={Boolean(busy) || !registrations.length}
              onChange={(event) =>
                void selectProvider(event.currentTarget.value)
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
          registration?.ui_schema.fields.some(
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

      {configuration && registration ? (
        <fieldset className="tts-configuration-fields" disabled={Boolean(busy)}>
          {regularFields(
            registration.ui_schema.fields,
            registration.credential,
          ).map((field) =>
            field.control === "secret" && registration.credential ? (
              <SettingsSecretField
                key={field.key}
                label={field.label}
                ariaLabel={field.label}
                configured={
                  configuration[registration.credential.configured_field] ===
                  true
                }
                value={secretValues[field.key] ?? ""}
                disabled={Boolean(busy)}
                help={field.help_text}
                onChange={(value) =>
                  setSecretValues((current) => ({
                    ...current,
                    [field.key]: value,
                  }))
                }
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
          {advancedFields(registration.ui_schema.fields).length ? (
            <details className="tts-configuration-wide-field">
              <summary>高级设置</summary>
              <div className="tts-configuration-fields">
                {advancedFields(registration.ui_schema.fields).map((field) => (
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

      {configuration && registration
        ? credentialField(registration)
            .filter(
              () =>
                registration.credential !== null &&
                configuration[registration.credential.configured_field] ===
                  true,
            )
            .map((field) => (
              <label
                className="tts-configuration-clear-key"
                key={`clear-${field.key}`}
              >
                <input
                  type="checkbox"
                  disabled={Boolean(busy)}
                  checked={clearedSecrets.has(field.key)}
                  onChange={(event) => {
                    const checked = event.currentTarget.checked;
                    setClearedSecrets((current) => {
                      const next = new Set(current);
                      if (checked) next.add(field.key);
                      else next.delete(field.key);
                      return next;
                    });
                  }}
                />
                移除此 Provider 单独保存的 {field.label}
              </label>
            ))
        : null}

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
  fields: TtsConfigurationUiField[],
  credential: TtsConfigurationCredential | null,
  secretValues: Record<string, string>,
  clearedSecrets: ReadonlySet<string>,
): Record<string, unknown> {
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
    const secret = secretValues[credential.field_key]?.trim();
    if (secret) payload[credential.field_key] = secret;
    if (clearedSecrets.has(credential.field_key)) {
      payload[credential.clear_field] = true;
    }
  }
  return payload;
}

function credentialField(
  registration: TtsConfigurationRegistration,
): TtsConfigurationUiField[] {
  const credential = registration.credential;
  if (!credential) return [];
  const field = registration.ui_schema.fields.find(
    (candidate) =>
      candidate.key === credential.field_key && candidate.control === "secret",
  );
  return field ? [field] : [];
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
