import type { SettingsSearchRequest } from "./settingsRegistry";

export const homeCategories = {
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

export const homeActionLabels: Record<string, string> = {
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

const categoryAliases = {
  lighting: ["灯", "灯光", "台灯"],
  environment: ["温度", "湿度", "温湿度传感器", "几度"],
  climate: ["冷气", "暖气"],
  cover: ["百叶", "卷帘"],
  outlet: ["电源"],
  speaker: ["音响"],
  printer: ["拓竹"],
  computer: ["服务器", "服务器监控", "电脑"],
  network: ["路由器", "网络监控"],
  diagnostic: ["固件", "设备诊断"],
  other: [],
} satisfies Record<keyof typeof homeCategories, string[]>;

const actionAliases: Record<string, string[]> = {
  fan_speed: ["风速", "风量", "风档", "调风"],
  vertical_swing: ["上下摆风", "摆风", "风向"],
  horizontal_swing: ["左右摆风", "摆风", "风向"],
};

export function homeCategoryNames(category: keyof typeof homeCategories) {
  return [homeCategories[category], ...categoryAliases[category]];
}

export function homeActionNames(action: string) {
  return [homeActionLabels[action], ...(actionAliases[action] ?? [])];
}

function normalize(value: string) {
  return value.normalize("NFKC").trim().toLowerCase();
}

export function homeSearchMatches(
  query: string,
  words: (string | null | undefined)[],
) {
  const text = normalize(words.filter(Boolean).join(" "));
  const terms = normalize(query)
    .replace(/(风速|风量|风档|风向|温湿度|空调|窗帘)/g, " $1 ")
    .trim()
    .split(/\s+/);
  return terms.every(
    (term) => text.includes(term) || (term === "负载" && text.includes("load")),
  );
}

const householdWords = Object.keys(homeCategories)
  .flatMap((category) =>
    homeCategoryNames(category as keyof typeof homeCategories),
  )
  .filter((word) => word !== "其他");

export function homeSettingsSearch(
  query: string,
): SettingsSearchRequest | undefined {
  const normalized = normalize(query);
  const words = [
    ...householdWords,
    ...Object.values(actionAliases).flat(),
    "Ubuntu",
    "CPU",
    "负载",
    "Glances",
    "虚拟机",
  ];
  return normalized &&
    words.some((word) => normalized.includes(normalize(word)))
    ? { query: query.trim() }
    : undefined;
}

export function searchedHomeAction(query: string, action: string): boolean {
  const words = actionAliases[action];
  return Boolean(
    words?.some((word) => normalize(query).includes(normalize(word))),
  );
}
