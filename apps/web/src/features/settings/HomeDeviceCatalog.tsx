import {
  type FormEvent,
  type ReactNode,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { z } from "zod";
import {
  ProductIcon,
  type ProductIconName,
} from "../../components/ProductIcon";
import {
  requestRuntime,
  RuntimeRequestError,
} from "../chat/runtime-client/http";
import {
  readRuntimeRequestContext,
  type RuntimeRequestContext,
} from "../chat/runtimeEndpoint";
import { SettingsGroup } from "./SettingsPrimitives";
import type { SettingsSearchRequest } from "./settingsRegistry";
import {
  homeCategories as categories,
  homeActionLabels as labels,
  homeActionNames,
  homeCategoryNames,
  homeSearchMatches,
  searchedHomeAction,
} from "./homeDeviceSearch";
import "./home-device-catalog.css";

const deviceIcons: Record<keyof typeof categories, ProductIconName> = {
  lighting: "lighting",
  environment: "temperature",
  climate: "climate",
  cover: "cover",
  outlet: "plugin",
  speaker: "voice",
  printer: "printer",
  computer: "device",
  network: "models",
  diagnostic: "display",
  other: "home",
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
type DeviceDraft = { preference?: Preference; granted?: string[] };
const path = "/v1/home-assistant/catalog";

import { HomeConversationActions } from "./HomeRequest";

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

export function HomeDeviceCatalog({
  daily = false,
  onAskHome,
  active,
  legacy,
  searchRequest,
}: {
  active: boolean;
  legacy: ReactNode;
  daily?: boolean;
  onAskHome?: (text: string) => Promise<void>;
  searchRequest?: SettingsSearchRequest;
}) {
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [oldRuntime, setOldRuntime] = useState(false);
  const [search, setSearch] = useState<{
    request?: SettingsSearchRequest;
    query: string;
  }>();
  const [includeSecondary, setIncludeSecondary] = useState(false);
  const [opened, setOpened] = useState<{
    request?: SettingsSearchRequest;
    group: string | null;
  }>();
  const [drafts, setDrafts] = useState<Record<string, DeviceDraft>>({});
  const results = useRef<HTMLDivElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const revealedRequest = useRef<SettingsSearchRequest | undefined>(undefined);
  const [busy, setBusy] = useState(true);
  const [message, setMessage] = useState<{
    entityId: string;
    text: string;
  } | null>(null);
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
    setMessage(null);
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
        if (edit) {
          setDrafts((previous) => {
            const updated = { ...previous[edit.entity_id] };
            if ("granted" in edit && updated.granted === edit.granted)
              delete updated.granted;
            if ("preference" in edit && updated.preference === edit.preference)
              delete updated.preference;
            return { ...previous, [edit.entity_id]: updated };
          });
          const device = next.items.find(
            (item) => item.entity_id === edit.entity_id,
          );
          const action =
            "granted" in edit ? "设备动作授权已保存" : "设备显示设置已保存";
          setMessage({
            entityId: edit.entity_id,
            text: device ? `${device.name} · ${action}` : action,
          });
        }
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

  const input =
    search && search.request === searchRequest
      ? search.query
      : (searchRequest?.query ?? "");
  const query = input.trim();
  const secondary = includeSecondary || Boolean(query);
  const groups = groupDevices(
    (catalog?.items ?? []).filter((item) => secondary || !item.secondary),
  ).filter((members) =>
    members.some((item) =>
      homeSearchMatches(query, [
        item.name,
        item.group_name,
        item.area,
        item.entity_id,
        ...homeCategoryNames(item.category),
        ...item.aliases,
        ...actionsFor(item).flatMap(homeActionNames),
      ]),
    ),
  );
  const fromSettings = Boolean(
    searchRequest && search?.request !== searchRequest,
  );
  const actionMatches = fromSettings
    ? groups.flatMap((members) =>
        members.flatMap((item) =>
          actionsFor(item)
            .filter((action) => searchedHomeAction(query, action))
            .map((action) => ({
              group: item.group,
              entity: item.entity_id,
              action,
            })),
        ),
      )
    : [];
  const target = actionMatches.length === 1 ? actionMatches[0] : undefined;
  const openGroup =
    opened && opened.request === searchRequest ? opened.group : target?.group;
  const noticeInOpenGroup = groups.some(
    (members) =>
      members[0].group === openGroup &&
      members.some((item) => item.entity_id === message?.entityId),
  );

  useLayoutEffect(() => {
    if (
      !active ||
      !catalog?.configured ||
      !searchRequest ||
      revealedRequest.current === searchRequest
    )
      return;
    const action =
      target &&
      Array.from(
        results.current?.querySelectorAll<HTMLElement>("[data-home-action]") ??
          [],
      ).find(
        (row) =>
          row.dataset.homeEntity === target.entity &&
          row.dataset.homeAction === target.action,
      );
    if (target && !action) return;
    revealedRequest.current = searchRequest;
    const destination = action || searchInput.current;
    destination?.focus({ preventScroll: true });
    destination?.scrollIntoView({ block: "nearest" });
    action
      ?.closest(".home-device-details")
      ?.querySelector("[data-home-save-grants]")
      ?.scrollIntoView({ block: "nearest" });
  }, [active, catalog, searchRequest, target]);

  if (oldRuntime) return legacy;
  const updateDraft = (item: Item, edit: Edit) => {
    setDrafts((previous) => ({
      ...previous,
      [item.entity_id]: { ...previous[item.entity_id], ...edit },
    }));
    setMessage(null);
  };
  const save = (entity: Item, edit: Edit) => {
    if (catalog)
      void load({
        revision: catalog.revision,
        entity_id: entity.entity_id,
        ...edit,
      });
  };

  const groupHeading = (members: Item[]) =>
    daily
      ? members[0].area?.trim() || "未分配房间"
      : categories[members[0].category];
  const headings = daily
    ? [...new Set(groups.map(groupHeading))]
    : Object.values(categories);
  return (
    <SettingsGroup
      title="家里的设备"
      description={
        daily ? "按房间选择设备，查看可用动作。" : "按设备查看能力和授权。"
      }
    >
      {catalog?.configured && (
        <>
          <div className="home-catalog-controls">
            <label className="home-catalog-search">
              搜索设备或动作
              <input
                type="search"
                ref={searchInput}
                placeholder="例如风速、窗帘、Ubuntu"
                value={input}
                onChange={(e) => {
                  setSearch({
                    request: searchRequest,
                    query: e.currentTarget.value,
                  });
                  setOpened({ request: searchRequest, group: null });
                }}
              />
            </label>
            <button
              type="button"
              aria-pressed={includeSecondary}
              onClick={() => {
                if (query || includeSecondary) {
                  setSearch({ request: searchRequest, query: "" });
                  setOpened({ request: searchRequest, group: null });
                  setIncludeSecondary(false);
                } else {
                  setIncludeSecondary(true);
                }
              }}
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
          {query && groups.length > 0 && (
            <p role="status">
              {target
                ? `已找到“${labels[target.action]}”的授权位置。`
                : `找到 ${groups.length} 台设备，选择房间或设备查看。`}
            </p>
          )}
          <div className="home-catalog-groups" ref={results}>
            {headings.map((category) => {
              const entries = groups.filter(
                (members) => groupHeading(members) === category,
              );
              if (!entries.length) return null;
              return (
                <section key={category}>
                  <h3>{category}</h3>
                  {entries.map((members) => (
                    <details
                      key={members[0].group}
                      className="home-catalog-device"
                      open={openGroup === members[0].group}
                    >
                      <summary
                        onClick={(event) => {
                          event.preventDefault();
                          const id = members[0].group;
                          setOpened({
                            request: searchRequest,
                            group: openGroup === id ? null : id,
                          });
                        }}
                      >
                        <ProductIcon name={deviceIcons[members[0].category]} />
                        <span>
                          {members[0].preference.name ??
                            (members[0].group === members[0].entity_id
                              ? members[0].name
                              : members[0].group_name)}
                        </span>
                        {!daily && members[0].area && (
                          <small>{members[0].area}</small>
                        )}
                        <ProductIcon
                          name="forward"
                          className="home-device-chevron"
                        />
                      </summary>
                      {openGroup === members[0].group &&
                        (target?.group === openGroup
                          ? members.toSorted(
                              (a, b) =>
                                Number(b.entity_id === target.entity) -
                                Number(a.entity_id === target.entity),
                            )
                          : members
                        ).map((item) => (
                          <DeviceDetails
                            key={item.entity_id}
                            daily={daily}
                            onAskHome={onAskHome}
                            draft={drafts[item.entity_id]}
                            notice={
                              message?.entityId === item.entity_id
                                ? message.text
                                : undefined
                            }
                            onDraft={(edit) => updateDraft(item, edit)}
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
            })}
          </div>
          {!groups.length && !busy && (
            <p role="status">
              {query
                ? `没有找到“${query}”。请检查设备是否已接入，或用房间、设备名再试。`
                : "暂无常用设备。"}
            </p>
          )}
        </>
      )}
      {catalog && !catalog.configured && (
        <p>当前 Runtime 尚未配置 Home Assistant 连接。</p>
      )}
      {busy && <p role="status">正在读取或保存家居设置…</p>}
      {message && !noticeInOpenGroup && <p role="status">{message.text}</p>}
      {error && <p role="alert">{error}</p>}
      {error && !catalog && (
        <button type="button" onClick={() => void load()}>
          重新载入
        </button>
      )}
    </SettingsGroup>
  );
}

function actionsFor(item: Item) {
  return [...new Set([...item.actions, ...item.connected, ...item.granted])];
}

function DeviceDetails({
  item,
  daily,
  onAskHome,
  draft,
  onDraft,
  notice,
  voice,
  live,
  assist,
  busy,
  save,
}: {
  item: Item;
  daily: boolean;
  onAskHome?: (text: string) => Promise<void>;
  draft?: DeviceDraft;
  onDraft: (edit: Edit) => void;
  notice?: string;
  voice: boolean;
  live: boolean;
  assist: boolean;
  busy: boolean;
  save: (update: Edit) => void;
}) {
  const selected = draft?.granted ?? item.granted;
  const preference = draft?.preference ?? item.preference;
  const setPreference = (value: Preference) => onDraft({ preference: value });
  const preferenceKey = JSON.stringify(item.preference);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    save({ preference });
  };
  const actions = actionsFor(item);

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
      {daily && onAskHome && (
        <HomeConversationActions
          name={
            item.area && !item.name.includes(item.area)
              ? item.area + "的" + item.name
              : item.name
          }
          actions={
            item.enabled && item.available !== false && item.exposed !== false
              ? item.granted.filter((a) => item.connected.includes(a))
              : []
          }
          options={item.options}
          onAsk={onAskHome}
        />
      )}
      <details open={!daily || undefined}>
        <summary>动作授权</summary>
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
              <li
                key={action}
                tabIndex={-1}
                data-home-entity={item.entity_id}
                data-home-action={action}
              >
                <label>
                  <input
                    type="checkbox"
                    checked={selected.includes(action)}
                    disabled={
                      busy || (!connected && !selected.includes(action))
                    }
                    onChange={(e) =>
                      onDraft({
                        granted: e.currentTarget.checked
                          ? [...selected, action]
                          : selected.filter((entry) => entry !== action),
                      })
                    }
                  />
                  <span>
                    {labels[action] ?? action} <small>授权</small>
                  </span>
                </label>
                <span>
                  {item.actions.includes(action) ? "HA 提供" : "HA 当前未报告"}
                  {" · "}
                  {connected
                    ? "CW2 已接入"
                    : "尚未接入，需要在 Home Assistant 配置"}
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
                      : connected &&
                          !granted &&
                          item.enabled &&
                          item.available !== false
                        ? "勾选并保存后可用"
                        : "当前入口不可用"}
                </small>
              </li>
            );
          })}
        </ul>
        {item.options.length > 0 && <p>HA 选项 · {item.options.join("、")}</p>}
        <button
          type="button"
          data-home-save-grants=""
          disabled={
            busy ||
            [...selected].sort().join(",") ===
              [...item.granted].sort().join(",")
          }
          onClick={() => save({ granted: selected })}
        >
          保存动作授权
        </button>
        {notice && <p role="status">{notice}</p>}
      </details>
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
