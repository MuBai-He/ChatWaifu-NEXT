import {
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { ProductIcon } from "../../components/ProductIcon";
import { SettingsIcon } from "./SettingsIcon";
import type {
  SettingsSearchRequest,
  SettingsSectionDefinition,
} from "./settingsRegistry";
import { settingsSectionAvailability } from "./settingsRegistry";
import {
  findSettingTarget,
  matchingTargets,
  type SettingTarget,
} from "./settingsTargets";
import { useSettingFocus } from "./useSettingFocus";
import "./settings-shell.css";
import "./settings-glass.css";
import "./settings-directory.css";

import { dailyPages } from "./dailyNavigation";

const groups = [
  "对话与声音",
  "资料与日程",
  "智能家居",
  "工具与扩展",
  "服务与维护",
];
const commonTasks = ["voice", "microphone", "home"] as const;
const media = () => window.matchMedia?.("(max-width: 700px)");
const isNarrow = () => media()?.matches ?? false;
function listenWidth(notify: () => void) {
  const query = media();
  query?.addEventListener?.("change", notify);
  return () => query?.removeEventListener?.("change", notify);
}

export function SettingsShell<Context>({
  sections,
  selectedId,
  onSelect,
  context,
  connection,
  subtitle,
  footer,
  children,
  className = "",
  onTask,
  area = "settings",
  currentVoice,
  request,
  recordsHref,
  desktop = false,
}: {
  sections: readonly SettingsSectionDefinition<Context>[];
  selectedId: string;
  onSelect: (id: string, searchRequest?: SettingsSearchRequest) => void;
  context: Context;
  connection: "connected" | "connecting" | "offline";
  subtitle: string;
  footer?: ReactNode;
  children: ReactNode;
  className?: string;
  area?: "settings" | "work" | "home";
  onTask?: (target: SettingTarget) => void;
  currentVoice?: string;
  request?: SettingsSearchRequest;
  recordsHref?: string;
  desktop?: boolean;
}) {
  const [query, setQuery] = useState("");
  const input = useRef<HTMLInputElement>(null);
  const scroll = useRef<HTMLDivElement>(null);
  const positions = useRef(new Map<string, number>());
  const narrow = useSyncExternalStore(listenWidth, isNarrow);
  useLayoutEffect(() => {
    if (scroll.current)
      scroll.current.scrollTop = positions.current.get(selectedId) ?? 0;
  }, [selectedId]);
  useSettingFocus(scroll, request);
  const selected = sections.find((s) => s.id === selectedId);
  const home = area === "settings" && !selected;
  const business = (
    <nav aria-label="日常页面" className="daily-destinations">
      <button
        type="button"
        aria-current={area === "work" ? "page" : undefined}
        onClick={() => openSection("work-records")}
      >
        <ProductIcon name="story" />
        资料与事项
      </button>
      <button
        type="button"
        aria-current={area === "home" ? "page" : undefined}
        onClick={() => openSection("daily-home")}
      >
        <ProductIcon name="home" />
        家居
      </button>
      {area !== "settings" && (
        <button type="button" onClick={() => openSection("overview")}>
          <ProductIcon name="controlCenter" />
          所有设置
        </button>
      )}
    </nav>
  );
  const normalized =
    area === "settings" ? query.trim().toLocaleLowerCase() : "";
  const tasks = onTask
    ? matchingTargets(query).filter(
        (target) =>
          sections.some((s) => s.id === target.section) &&
          (!("product" in target) ||
            target.product === (desktop ? "desktop" : "web")),
      )
    : [];
  const results = sections.filter(
    (s) =>
      (Boolean(normalized) || !["memory", "knowledge"].includes(s.id)) &&
      !tasks.some((t) => t.section === s.id) &&
      (s.searchRequest?.(query) ||
        [s.label, s.description, s.group, ...(s.keywords ?? [])]
          .join(" ")
          .toLocaleLowerCase()
          .includes(normalized)),
  );
  function remember() {
    positions.current.set(selectedId, scroll.current?.scrollTop ?? 0);
    setQuery("");
  }
  function openSection(id: string, search?: SettingsSearchRequest) {
    remember();
    if (search) onSelect(id, search);
    else onSelect(id);
  }
  function taskRow(id: SettingTarget, common = false) {
    const target = findSettingTarget(id)!;
    const section = sections.find((s) => s.id === target.section);
    if (!section) return null;
    const availability = settingsSectionAvailability(section, context);
    const detail =
      availability.reason ??
      (id === "voice" && connection === "connected" && currentVoice
        ? "当前音色 · " + currentVoice
        : desktop && "desktopDetail" in target
          ? target.desktopDetail
          : target.detail);
    const content = (
      <>
        <SettingsIcon
          name={
            id === "microphone" || id === "talk-mode"
              ? "microphone"
              : section.icon
          }
        />
        <span>
          <strong>{target.label}</strong>
          <small>{detail}</small>
        </span>
      </>
    );
    if (id === "avatar-lab")
      return (
        <a
          key={id}
          href="/avatar-lab"
          target="_blank"
          rel="noopener noreferrer"
          onClick={remember}
        >
          {content}
        </a>
      );
    if (id === "records" && recordsHref && availability.enabled) {
      return (
        <a
          key={id}
          href={recordsHref}
          target={desktop ? "_blank" : undefined}
          rel={desktop ? "noopener noreferrer" : undefined}
          onClick={remember}
        >
          {content}
        </a>
      );
    }
    return (
      <button
        key={id}
        type="button"
        disabled={!availability.enabled}
        className={common ? "settings-common-row" : undefined}
        onClick={() => {
          remember();
          onTask?.(id);
        }}
      >
        {content}
      </button>
    );
  }
  const orderedGroups = [
    ...new Set([...groups, ...results.map((s) => s.group ?? "服务与维护")]),
  ];
  const directory = (
    <nav
      aria-label="设置分类"
      className="settings-navigation settings-directory"
    >
      {tasks.map((t) => taskRow(t.id))}
      {orderedGroups.map((group) => {
        const items = results.filter(
          (s) => (s.group ?? "服务与维护") === group,
        );
        return (
          items.length > 0 && (
            <div className="settings-nav-group" key={group}>
              <span className="settings-nav-caption">{group}</span>
              {items.map((s) => {
                const availability = settingsSectionAvailability(s, context);
                return (
                  <button
                    type="button"
                    key={s.id}
                    disabled={!availability.enabled}
                    title={availability.reason}
                    aria-label={
                      s.label + " " + (availability.reason ?? s.description)
                    }
                    aria-current={selectedId === s.id ? "page" : undefined}
                    onClick={() => openSection(s.id, s.searchRequest?.(query))}
                  >
                    <SettingsIcon name={s.icon} />
                    <span>
                      <strong>{s.label}</strong>
                      <small>{availability.reason ?? s.description}</small>
                    </span>
                  </button>
                );
              })}
            </div>
          )
        );
      })}
      {!results.length && !tasks.length && (
        <p className="settings-search-empty" role="status">
          没有匹配的设置。试试“麦克风”“风速”或“原文”。
        </p>
      )}
    </nav>
  );
  const directoryBack = selected && (
    <button
      type="button"
      className="settings-directory-back"
      onClick={() => openSection("overview")}
    >
      ‹ 设置目录
    </button>
  );
  return (
    <main
      data-area={area}
      className={`settings-shell settings-material settings-controls ${className}`}
    >
      <aside className="settings-sidebar">
        <header className="settings-brand">
          <span className="desktop-settings-app-icon">
            <SettingsIcon name="brand" />
          </span>
          <div>
            <strong>ChatWaifu NEXT</strong>
            <small>{area === "settings" ? subtitle : "日常"}</small>
          </div>
        </header>
        <label hidden={area !== "settings"} className="settings-search">
          <span>查找设置</span>
          <input
            ref={input}
            type="search"
            aria-label="查找设置"
            placeholder="搜麦克风、原文、风速…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                setQuery("");
                input.current?.focus();
              }
            }}
          />
        </label>
        {(!narrow || normalized) &&
          (area === "settings" || normalized ? directory : business)}
        {footer && <footer>{footer}</footer>}
      </aside>
      <section className="settings-workspace">
        <header className="settings-heading">
          <div className="settings-heading-inner settings-content-frame">
            <div>
              {narrow && area === "settings" && directoryBack}
              <h1>
                {area === "work"
                  ? "资料与事项"
                  : area === "home"
                    ? "家居"
                    : (selected?.label ?? "所有设置")}
              </h1>
              {area === "settings" && selected && <p>{selected.description}</p>}
            </div>
            {!narrow && area === "settings" && directoryBack}
            <span className={`settings-connection ${connection}`} role="status">
              <i />
              {connection === "connected"
                ? "宁宁服务已连接"
                : connection === "offline"
                  ? "宁宁服务已断开"
                  : "正在连接宁宁服务"}
            </span>
          </div>
        </header>
        <div ref={scroll} className="settings-scroll desktop-settings-scroll">
          <div className="settings-content-frame">
            {narrow && area !== "settings" && business}
            {area === "work" && (
              <nav className="work-tabs" aria-label="资料与事项栏目">
                {dailyPages.map((page) => (
                  <button
                    key={page.id}
                    type="button"
                    aria-current={page.id === selectedId ? "page" : undefined}
                    onClick={() => openSection(page.id)}
                  >
                    {page.label}
                  </button>
                ))}
              </nav>
            )}
            {home && (
              <div className="settings-overview">
                <h2>常用设置</h2>
                <div className="settings-common">
                  {commonTasks.map((id) => taskRow(id, true))}
                </div>
                {!normalized && (
                  <>
                    <h2>日常页面</h2>
                    {business}
                  </>
                )}
                {narrow && !normalized && (
                  <>
                    <h2>全部分类</h2>
                    {directory}
                  </>
                )}
              </div>
            )}
            {area === "settings" && selectedId === "agent" && (
              <button
                type="button"
                className="settings-return"
                onClick={() => openSection("work-tasks")}
              >
                查看宁宁的委托与运行记录
              </button>
            )}
            {area === "settings" && selectedId === "personal-assistant" && (
              <button
                type="button"
                className="settings-return"
                onClick={() => openSection("work-agenda")}
              >
                查看日程与提醒
              </button>
            )}
            {children}
          </div>
        </div>
      </section>
    </main>
  );
}
