import {
  type FormEvent,
  type ReactNode,
  useEffect,
  useRef,
  useState,
} from "react";
import { z } from "zod";
import {
  requestRuntime,
  RuntimeRequestError,
} from "../chat/runtime-client/http";
import {
  readRuntimeRequestContext,
  type RuntimeRequestContext,
} from "../chat/runtimeEndpoint";
import { SettingsGroup } from "./SettingsPrimitives";
import "./home-device-catalog.css";

const categories = {
  lighting: "照明",
  environment: "温湿度",
  climate: "空调",
  cover: "窗帘",
  outlet: "插座",
  speaker: "音箱",
  printer: "打印机",
  computer: "电脑与虚拟机",
  network: "网络",
  diagnostic: "更新与诊断",
  other: "其他",
} as const;

const labels: Record<string, string> = {
  read: "查询状态",
  on: "开启",
  off: "关闭",
  brightness: "设定亮度",
  temperature: "设定色温",
  mode: "切换模式",
  setpoint: "设定温度",
  open: "打开",
  close: "关闭",
  stop: "停止",
  position: "设定开度",
  fan_speed: "调风速",
  vertical_swing: "调上下风向",
  horizontal_swing: "调左右风向",
  dim: "调暗一点",
  brighten: "调亮一点",
  cooler: "调冷一点",
  warmer: "调暖一点",
  toggle: "切换开关",
  press: "按下",
};

const preferenceSchema = z.object({
  name: z.string().nullable(),
  category: z.string().nullable(),
  area: z.string().nullable(),
  priority: z.enum(["default", "favorite", "secondary"]),
});
const categorySchema = z.custom<keyof typeof categories>(
  (value) => typeof value === "string" && Object.hasOwn(categories, value),
);
const itemSchema = z.object({
  entity_id: z.string(),
  group: z.string(),
  group_name: z.string(),
  name: z.string(),
  aliases: z.array(z.string()),
  area: z.string().nullable(),
  category: categorySchema,
  secondary: z.boolean(),
  enabled: z.boolean(),
  available: z.boolean().nullable(),
  exposed: z.boolean().nullable(),
  actions: z.array(z.string()),
  connected: z.array(z.string()),
  granted: z.array(z.string()),
  options: z.array(z.string()),
  preference: preferenceSchema.extend({ category: categorySchema.nullable() }),
});
const catalogSchema = z.object({
  configured: z.boolean(),
  discovery_available: z.boolean(),
  revision: z.string(),
  assist_enabled: z.boolean(),
  voice_enabled: z.boolean(),
  live_enabled: z.boolean().default(false),
  items: z.array(itemSchema),
});

type Item = z.infer<typeof itemSchema>;
type Catalog = z.infer<typeof catalogSchema>;
type Preference = Item["preference"];
type Edit = { preference: Preference } | { granted: string[] };
const path = "/v1/home-assistant/catalog";

function groupDevices(items: Item[]) {
  const groups = new Map<string, Item[]>();
  for (const item of items) {
    const members = groups.get(item.group);
    if (members) members.push(item);
    else groups.set(item.group, [item]);
  }
  for (const members of groups.values()) {
    members.sort(
      (left, right) =>
        Number(right.entity_id.startsWith("climate.")) -
          Number(left.entity_id.startsWith("climate.")) ||
        Number(left.secondary) - Number(right.secondary),
    );
  }
  return [...groups.values()].sort((left, right) => {
    const favorite = (group: Item[]) =>
      group.some((item) => item.preference.priority === "favorite") ? 1 : 0;
    return (
      favorite(right) - favorite(left) ||
      left[0].group_name.localeCompare(right[0].group_name, "zh-CN")
    );
  });
}

export function HomeDeviceCatalog({ legacy }: { legacy: ReactNode }) {
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [oldRuntime, setOldRuntime] = useState(false);
  const [search, setSearch] = useState("");
  const [secondary, setSecondary] = useState(false);
  const [opened, setOpened] = useState<string | null>(null);
  const [busy, setBusy] = useState(true);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const operation = useRef<AbortController | null>(null);
  const runtime = useRef<RuntimeRequestContext | null>(null);

  const load = async (
    edit?: { revision: string; entity_id: string } & Edit,
  ) => {
    if (operation.current) return;
    const controller = new AbortController();
    operation.current = controller;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const expectedContext = edit
        ? runtime.current
        : await readRuntimeRequestContext();
      if (!expectedContext || controller.signal.aborted) return;
      const next = await requestRuntime(path, catalogSchema, {
        ...(edit ? { method: "PATCH", body: JSON.stringify(edit) } : {}),
        expectedContext,
        signal: controller.signal,
      });
      if (!controller.signal.aborted) {
        runtime.current = expectedContext;
        setCatalog(next);
        if (edit) setMessage("已保存");
      }
    } catch (cause) {
      if (controller.signal.aborted) return;
      if (
        !edit &&
        cause instanceof RuntimeRequestError &&
        cause.status === 404
      ) {
        setOldRuntime(true);
      } else if (cause instanceof RuntimeRequestError && cause.status === 409) {
        setError("家居设置刚刚有更新。请重新载入，再保存。");
      } else {
        setError(
          cause instanceof Error ? cause.message : "暂时无法读取智能家居设置",
        );
      }
    } finally {
      if (operation.current === controller) {
        operation.current = null;
        setBusy(false);
      }
    }
  };

  useEffect(() => {
    void load();
    return () => {
      operation.current?.abort();
      operation.current = null;
    };
  }, []);

  if (oldRuntime) return legacy;
  const query = search.trim().normalize("NFKC").toLowerCase();
  const matchesSearch = (item: Item) => {
    const haystack = [
      item.name,
      item.group_name,
      item.area,
      item.entity_id,
      categories[item.category],
      ...item.aliases,
    ]
      .join(" ")
      .normalize("NFKC")
      .toLowerCase();
    return query.split(/\s+/).every((term) => haystack.includes(term));
  };
  const visibleItems = (catalog?.items ?? []).filter(
    (item) => secondary || !item.secondary,
  );
  const groups = groupDevices(visibleItems).filter((group) =>
    group.some(matchesSearch),
  );
  const save = (entity: Item, edit: Edit) => {
    if (catalog)
      void load({
        revision: catalog.revision,
        entity_id: entity.entity_id,
        ...edit,
      });
  };

  return (
    <SettingsGroup title="家里的设备" description="按设备查看能力和授权。">
      {catalog?.configured && (
        <>
          <div className="home-catalog-controls">
            <label className="home-catalog-search">
              {secondary ? "搜索全部设备" : "搜索家电"}
              <input
                type="search"
                value={search}
                onChange={(e) => setSearch(e.currentTarget.value)}
              />
            </label>
            <button
              type="button"
              aria-pressed={secondary}
              onClick={() => setSecondary(!secondary)}
            >
              {secondary ? "返回常用家电" : "查找电脑与其他设备"}
            </button>
            <button type="button" disabled={busy} onClick={() => void load()}>
              重新载入
            </button>
          </div>
          {!catalog.discovery_available && (
            <p role="status">
              HA 完整目录暂不可用，下面是 Runtime 已配置的设备。
            </p>
          )}
          <div className="home-catalog-groups">
            {(Object.keys(categories) as (keyof typeof categories)[]).map(
              (category) => {
                const entries = groups.filter(
                  (members) => members[0].category === category,
                );
                if (!entries.length) return null;
                return (
                  <section key={category}>
                    <h3>{categories[category]}</h3>
                    {entries.map((members) => (
                      <details
                        key={members[0].group}
                        className="home-catalog-device"
                        open={opened === members[0].group}
                        onToggle={(event) => {
                          const isOpen = event.currentTarget.open;
                          const id = members[0].group;
                          setOpened((previous) =>
                            isOpen ? id : previous === id ? null : previous,
                          );
                        }}
                      >
                        <summary>
                          {members[0].preference.name ??
                            (members[0].group === members[0].entity_id
                              ? members[0].name
                              : members[0].group_name)}
                          {members[0].area && <small>{members[0].area}</small>}
                        </summary>
                        {opened === members[0].group &&
                          members.map((item) => (
                            <DeviceDetails
                              key={JSON.stringify([
                                item.entity_id,
                                item.granted,
                                item.preference,
                              ])}
                              item={item}
                              busy={busy}
                              voice={catalog.voice_enabled}
                              live={catalog.live_enabled}
                              assist={catalog.assist_enabled}
                              save={(edit) => save(item, edit)}
                            />
                          ))}
                      </details>
                    ))}
                  </section>
                );
              },
            )}
          </div>
          {!groups.length && !busy && <p>没有找到设备。</p>}
        </>
      )}
      {catalog && !catalog.configured && (
        <p>当前 Runtime 尚未配置 Home Assistant 连接。</p>
      )}
      {busy && <p role="status">正在读取或保存家居设置…</p>}
      {message && <p role="status">{message}</p>}
      {error && <p role="alert">{error}</p>}
      {error && !catalog && (
        <button type="button" onClick={() => void load()}>
          重新载入
        </button>
      )}
    </SettingsGroup>
  );
}

function DeviceDetails({
  item,
  voice,
  live,
  assist,
  busy,
  save,
}: {
  item: Item;
  voice: boolean;
  live: boolean;
  assist: boolean;
  busy: boolean;
  save: (update: Edit) => void;
}) {
  const [selected, setSelected] = useState(item.granted);
  const [preference, setPreference] = useState(item.preference);
  const preferenceKey = JSON.stringify(item.preference);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    save({ preference });
  };
  const actions = [
    ...new Set([...item.actions, ...item.connected, ...item.granted]),
  ];

  return (
    <div className="home-device-details">
      <div className="home-device-name">
        <strong>{item.name}</strong>
        <small>{item.entity_id}</small>
      </div>
      <p>
        {item.enabled
          ? item.available === false
            ? "当前离线或无状态"
            : "实体已启用"
          : "实体在 HA 中已停用"}
        {" · "}
        {item.exposed === true
          ? "已向 Assist 暴露"
          : item.exposed === false
            ? "尚未向 Assist 暴露"
            : "Assist 暴露状态待检查"}
      </p>
      <ul className="home-device-actions">
        {actions.map((action) => {
          const connected = item.connected.includes(action);
          const granted = item.granted.includes(action);
          const available =
            connected &&
            granted &&
            item.exposed !== false &&
            item.enabled &&
            item.available !== false;
          return (
            <li key={action}>
              <label>
                <input
                  type="checkbox"
                  checked={selected.includes(action)}
                  disabled={busy || (!connected && !selected.includes(action))}
                  onChange={(e) =>
                    setSelected(
                      e.currentTarget.checked
                        ? [...selected, action]
                        : selected.filter((entry) => entry !== action),
                    )
                  }
                />
                <span>
                  {labels[action] ?? action} <small>授权</small>
                </span>
              </label>
              <span>
                {item.actions.includes(action) ? "HA 提供" : "HA 当前未报告"}
                {" · "}
                {connected ? "CW2 已接入" : "去 HA 配置 CW2 接入"}
                {" · "}
                {granted ? "已授权" : "待主人授权"}
              </span>
              <small>
                {available
                  ? [
                      "主人文字",
                      voice && "传统语音",
                      live && "GPT‑Live",
                      assist && "HA Assist",
                    ]
                      .filter(Boolean)
                      .join(" · ")
                  : item.exposed === false
                    ? "去 HA 开启 Assist 暴露"
                    : "当前入口不可用"}
              </small>
            </li>
          );
        })}
      </ul>
      {item.options.length > 0 && <p>HA 选项 · {item.options.join("、")}</p>}
      <button
        type="button"
        disabled={
          busy ||
          [...selected].sort().join(",") === [...item.granted].sort().join(",")
        }
        onClick={() => save({ granted: selected })}
      >
        保存动作授权
      </button>
      <details className="home-device-preferences">
        <summary>名称、分类和常用程度</summary>
        <form onSubmit={submit}>
          <label>
            名称
            <input
              placeholder={item.name}
              maxLength={64}
              value={preference.name ?? ""}
              onChange={(e) =>
                setPreference({
                  ...preference,
                  name: e.currentTarget.value || null,
                })
              }
            />
          </label>
          <label>
            房间
            <input
              placeholder={item.area ?? "跟随 HA"}
              maxLength={64}
              value={preference.area ?? ""}
              onChange={(e) =>
                setPreference({
                  ...preference,
                  area: e.currentTarget.value || null,
                })
              }
            />
          </label>
          <label>
            分类
            <select
              value={preference.category ?? ""}
              onChange={(e) =>
                setPreference({
                  ...preference,
                  category: (e.currentTarget.value ||
                    null) as Preference["category"],
                })
              }
            >
              <option value="">自动分类</option>
              {Object.entries(categories).map(([key, label]) => (
                <option key={key} value={key}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <label>
            常用程度
            <select
              value={preference.priority}
              onChange={(e) =>
                setPreference({
                  ...preference,
                  priority: e.currentTarget.value as Preference["priority"],
                })
              }
            >
              <option value="default">自动</option>
              <option value="favorite">常用</option>
              <option value="secondary">次级入口</option>
            </select>
          </label>
          <button
            disabled={busy || JSON.stringify(preference) === preferenceKey}
          >
            保存显示设置
          </button>
        </form>
      </details>
    </div>
  );
}
