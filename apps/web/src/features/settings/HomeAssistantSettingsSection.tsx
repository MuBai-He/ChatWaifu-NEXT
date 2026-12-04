import {
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { z } from "zod";

import {
  requestRuntime,
  RuntimeRequestError,
} from "../chat/runtime-client/http";
import {
  getRuntimeContextRevision,
  readRuntimeRequestContext,
  subscribeRuntimeContext,
  type RuntimeRequestContext,
} from "../chat/runtimeEndpoint";
import { HomeDeviceCatalog } from "./HomeDeviceCatalog";
import { SettingsGroup } from "./SettingsPrimitives";
import type { SettingsSearchRequest } from "./settingsRegistry";
import { homeCategoryNames, homeSearchMatches } from "./homeDeviceSearch";

const actions = z.enum([
  "read",
  "on",
  "off",
  "brightness",
  "temperature",
  "mode",
  "setpoint",
  "open",
  "close",
  "stop",
  "position",
]);
type Action = z.infer<typeof actions>;
const actionLabels: Record<Action, string> = {
  read: "查状态",
  on: "开机",
  off: "关机",
  brightness: "调亮度",
  temperature: "调色温",
  mode: "调模式",
  setpoint: "设温度",
  open: "打开",
  close: "关闭",
  stop: "停止",
  position: "设开度",
};
const snapshotSchema = z.object({
  configured: z.boolean(),
  revision: z.string(),
  devices: z.array(
    z.object({
      entity_id: z.string(),
      name: z.string(),
      actions: z.array(actions),
      granted: z.array(actions),
    }),
  ),
});
type Snapshot = z.infer<typeof snapshotSchema>;
type Grants = Record<string, Action[]>;
const path = "/v1/home-assistant/lights";

export function HomeAssistantSettingsSection({
  active = true,
  searchRequest,
  daily = false,
  onAskHome,
}: {
  active?: boolean;
  daily?: boolean;
  onAskHome?: (text: string) => Promise<void>;
  searchRequest?: SettingsSearchRequest;
}) {
  const runtimeRevision = useSyncExternalStore(
    subscribeRuntimeContext,
    getRuntimeContextRevision,
    getRuntimeContextRevision,
  );
  return (
    <HomeDeviceCatalog
      daily={daily}
      onAskHome={onAskHome}
      key={runtimeRevision}
      active={active}
      searchRequest={searchRequest}
      legacy={<LightGrantsForm searchRequest={searchRequest} />}
    />
  );
}

function LightGrantsForm({
  searchRequest,
}: {
  searchRequest?: SettingsSearchRequest;
}) {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [grants, setGrants] = useState<Grants>({});
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [legacyRuntime, setLegacyRuntime] = useState(false);
  const [loading, setLoading] = useState(true);
  const operation = useRef<AbortController | null>(null);
  const context = useRef<RuntimeRequestContext | null>(null);

  const apply = useCallback((next: Snapshot) => {
    setSnapshot(next);
    setGrants(
      Object.fromEntries(next.devices.map((d) => [d.entity_id, d.granted])),
    );
  }, []);

  const load = useCallback(async () => {
    if (operation.current) return;
    const controller = new AbortController();
    operation.current = controller;
    setLoading(true);
    setError("");
    setNotice("");
    setLegacyRuntime(false);
    try {
      const expectedContext = await readRuntimeRequestContext();
      if (controller.signal.aborted) return;
      const result = await requestRuntime(path, snapshotSchema, {
        signal: controller.signal,
        expectedContext,
      });
      if (controller.signal.aborted) return;
      context.current = expectedContext;
      apply(result);
    } catch (cause) {
      if (!controller.signal.aborted) {
        if (cause instanceof RuntimeRequestError && cause.status === 404) {
          setLegacyRuntime(true);
        } else {
          setError(cause instanceof Error ? cause.message : "家居授权读取失败");
        }
      }
    } finally {
      if (operation.current === controller) {
        operation.current = null;
        setLoading(false);
      }
    }
  }, [apply]);

  useEffect(() => {
    let mounted = true;
    queueMicrotask(() => {
      if (mounted) void load();
    });
    return () => {
      mounted = false;
      operation.current?.abort();
      operation.current = null;
    };
  }, [load]);

  async function save() {
    if (!snapshot || !context.current || operation.current) return;
    const controller = new AbortController();
    operation.current = controller;
    setLoading(true);
    setError("");
    setNotice("");
    try {
      const result = await requestRuntime(path, snapshotSchema, {
        method: "PUT",
        body: JSON.stringify({ revision: snapshot.revision, grants }),
        signal: controller.signal,
        expectedContext: context.current,
      });
      if (controller.signal.aborted) return;
      apply(result);
      setNotice("家居授权已保存");
    } catch (cause) {
      if (!controller.signal.aborted)
        setError(cause instanceof Error ? cause.message : "家居授权保存失败");
    } finally {
      if (operation.current === controller) {
        operation.current = null;
        setLoading(false);
      }
    }
  }

  const [cleared, setCleared] = useState<SettingsSearchRequest>();
  const query = searchRequest === cleared ? "" : (searchRequest?.query ?? "");
  const matches = snapshot?.devices.filter((device) => {
    const domain = device.entity_id.split(".")[0];
    const category =
      domain === "light"
        ? "lighting"
        : domain === "climate"
          ? "climate"
          : "cover";
    return homeSearchMatches(query, [
      device.name,
      ...homeCategoryNames(category),
    ]);
  });
  const dirty = snapshot?.devices.some(
    (device) =>
      JSON.stringify([...grants[device.entity_id]].sort()) !==
      JSON.stringify([...device.granted].sort()),
  );

  return (
    <SettingsGroup
      title="家庭设备授权"
      description="勾选允许直接执行的动作，取消勾选并保存即可撤销。"
    >
      {query && snapshot?.configured && (
        <>
          <p role="status">
            {matches?.length
              ? `“${query}”匹配 ${matches.length} 台设备。当前 Runtime 使用旧版授权表。`
              : `当前 Runtime 的授权表没有“${query}”。风速、温湿度传感器和服务器监控需要设备目录支持。`}
          </p>
          <button type="button" onClick={() => setCleared(searchRequest)}>
            查看全部已接入设备
          </button>
        </>
      )}
      {snapshot?.configured ? (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void save();
          }}
        >
          <button
            type="button"
            hidden={Boolean(query)}
            disabled={
              loading ||
              snapshot.devices.every((device) =>
                device.actions.every((action) =>
                  grants[device.entity_id].includes(action),
                ),
              )
            }
            onClick={() =>
              setGrants(
                Object.fromEntries(
                  snapshot.devices.map((device) => [
                    device.entity_id,
                    device.actions,
                  ]),
                ),
              )
            }
          >
            勾选全部已接入设备的动作
          </button>
          {snapshot.devices.map((device) => (
            <fieldset
              key={device.entity_id}
              disabled={loading}
              hidden={Boolean(query && !matches?.includes(device))}
            >
              <legend>{device.name}</legend>
              {device.actions.map((action) => (
                <label className="desktop-settings-toggle-row" key={action}>
                  <span>
                    {device.entity_id.startsWith("light.") && action === "on"
                      ? "开灯"
                      : device.entity_id.startsWith("light.") &&
                          action === "off"
                        ? "关灯"
                        : actionLabels[action]}
                  </span>
                  <input
                    type="checkbox"
                    checked={grants[device.entity_id].includes(action)}
                    onChange={(event) => {
                      const checked = event.currentTarget.checked;
                      setGrants((old) => ({
                        ...old,
                        [device.entity_id]: checked
                          ? [...old[device.entity_id], action]
                          : old[device.entity_id].filter(
                              (item) => item !== action,
                            ),
                      }));
                    }}
                  />
                </label>
              ))}
            </fieldset>
          ))}
          <button type="submit" disabled={loading || !dirty}>
            保存授权
          </button>
        </form>
      ) : null}
      {legacyRuntime ? (
        <p>
          当前 Runtime 版本尚未支持家居授权。现有 Home Assistant MCP
          操作仍按次确认。
        </p>
      ) : null}
      {snapshot && !snapshot.configured ? (
        <p>当前 Runtime 尚未配置 Home Assistant 连接和设备清单。</p>
      ) : null}
      {loading ? <p role="status">正在处理家居授权…</p> : null}
      {notice ? <p role="status">{notice}</p> : null}
      {error ? (
        <>
          <p role="alert">{error}</p>
          <button type="button" disabled={loading} onClick={() => void load()}>
            重新载入
          </button>
        </>
      ) : null}
    </SettingsGroup>
  );
}
