export const dailyPages = [
  { id: "work-records", view: "records", label: "个人资料" },
  { id: "memory", view: "memory", label: "宁宁的记忆" },
  { id: "work-agenda", view: "agenda", label: "日程与提醒" },
  { id: "work-tasks", view: "tasks", label: "宁宁的委托" },
] as const;

export function workPageId(view: string | null) {
  return dailyPages.find((page) => page.view === view)?.id ?? "work-records";
}

export function dailyPath(id: string) {
  if (id === "daily-home") return "/home";
  const page = dailyPages.find((page) => page.id === id);
  return page
    ? "/work" + (page.view === "records" ? "" : "?view=" + page.view)
    : undefined;
}
