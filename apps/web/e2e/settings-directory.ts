import { type Page } from "@playwright/test";

export async function openSettingsDirectory(page: Page) {
  const nav = page.getByRole("navigation", { name: "设置分类", exact: true });
  const business = page
    .getByRole("navigation", { name: "日常页面" })
    .getByRole("button", { name: "所有设置", exact: true });
  if (!(await nav.isVisible()) && (await business.isVisible()))
    await business.click();
  const back = page.getByRole("button", { name: "‹ 设置目录" });
  if (!(await nav.isVisible()) && (await back.isVisible())) await back.click();
  return nav;
}

export async function selectSettingsSection(
  page: Page,
  name: RegExp | string | number,
) {
  const directory = await openSettingsDirectory(page);
  const button =
    typeof name === "number"
      ? directory.getByRole("button").nth(name)
      : directory.getByRole("button", { name });
  await button.click();
}
