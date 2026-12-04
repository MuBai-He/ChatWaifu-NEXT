import { selectSettingsSection } from "./settings-directory";
import { expect, test } from "@playwright/test";

for (const width of [1280, 390]) {
  test(`settings navigation and drafts at ${width}px`, async ({
    page,
  }, info) => {
    const desktop = info.project.name.startsWith("settings-desktop");
    const sockets: string[] = [];
    page.on("websocket", (socket) => sockets.push(socket.url()));
    await page.setViewportSize({ width, height: 900 });
    await page.goto(desktop ? "/desktop-settings" : "/settings/models");
    const nav = page.getByRole("navigation", { name: "设置分类" });
    await page.getByRole("searchbox", { name: "查找设置" }).fill("jev");
    await expect(nav.getByRole("button")).toHaveCount(1);
    await selectSettingsSection(page, /^模型 /);
    await expect(
      page.getByRole("heading", { level: 1, name: "模型" }),
    ).toBeVisible();
    await page
      .getByRole("button", { name: "行为决策模型", exact: true })
      .click();
    const provider = page.getByRole("combobox", {
      name: "行为决策模型 Provider",
    });
    await expect(provider).toBeEnabled();
    await provider.selectOption("typesafe");
    await expect(
      page.getByRole("textbox", { name: "行为决策模型 模型 ID" }),
    ).toHaveValue("jev-latest");
    await page
      .getByRole("textbox", { name: "行为决策模型 模型 ID" })
      .fill("jev-draft");
    await expect(
      page.getByText("有未保存的修改", { exact: true }),
    ).toBeVisible();
    await expect(page.locator(".settings-brand")).toBeInViewport();
    const brand = await page.locator(".settings-brand").boundingBox();
    expect(brand?.y).toBeGreaterThanOrEqual(0);
    await page.screenshot({
      path: info.outputPath(`settings-models-${width}.png`),
    });

    await page.getByRole("searchbox", { name: "查找设置" }).fill("记忆与资料");
    await selectSettingsSection(page, /记忆与资料/);
    await expect(
      page.getByRole("heading", { level: 1, name: "资料与事项" }),
    ).toBeVisible();
    await selectSettingsSection(page, /^模型 /);
    await expect(
      page.getByRole("textbox", { name: "行为决策模型 模型 ID" }),
    ).toHaveValue("jev-draft");

    await selectSettingsSection(page, /聊天与渠道/);
    await page.getByRole("button", { name: "交流与权限", exact: true }).click();
    const freeChat = page.getByRole("switch", { name: "QQ 自由交流" });
    await expect(freeChat).toBeEnabled();
    const previous = await freeChat.isChecked();
    await freeChat.setChecked(!previous);
    await selectSettingsSection(page, /声音.*角色语音/);
    await expect(
      page.getByRole("heading", { level: 1, name: "声音" }),
    ).toBeVisible();
    await expect(
      page.getByRole("combobox", { name: "选择角色语音" }),
    ).toBeVisible();
    await selectSettingsSection(page, /聊天与渠道/);
    await expect(freeChat).toBeChecked({ checked: !previous });
    await page.screenshot({
      path: info.outputPath(`settings-chat-${width}.png`),
    });

    for (const name of [
      /^工具与授权 /,
      /扩展与 MCP/,
      /日历账户与提醒设备/,
      /连接与诊断/,
    ]) {
      await selectSettingsSection(page, name);
      await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    }
    const layout = await page.evaluate(() => ({
      width: document.documentElement.scrollWidth,
      height: document.documentElement.scrollHeight,
      viewportWidth: window.innerWidth,
      viewportHeight: window.innerHeight,
    }));
    expect(layout.width).toBeLessThanOrEqual(layout.viewportWidth + 1);
    expect(layout.height).toBeLessThanOrEqual(layout.viewportHeight + 1);
    expect(sockets.filter((url) => /\/events|\/media/.test(url))).toEqual([]);
  });
}

test("opening settings from chat keeps the composer and its active session", async ({
  page,
}, info) => {
  test.skip(info.project.name.includes("desktop"));
  await page.setViewportSize({ width: 390, height: 844 });
  const streams: string[] = [];
  page.on("websocket", (socket) => {
    if (/\/v1\/(events|audio\/stream)/.test(new URL(socket.url()).pathname))
      streams.push(new URL(socket.url()).pathname);
  });
  await page.goto("/");
  const composer = page.getByRole("textbox", { name: "Message" });
  await composer.fill("未发送的草稿");
  await expect
    .poll(() => streams.sort())
    .toEqual(["/v1/audio/stream", "/v1/events"]);
  await page.getByRole("button", { name: /CONFIG.*设置/ }).click();
  await page.getByRole("link", { name: "所有设置" }).click();
  await expect(
    page.getByRole("heading", { name: "所有设置", exact: true }),
  ).toBeVisible();
  await page.getByRole("searchbox", { name: "查找设置" }).fill("权限");
  const nav = page.getByRole("navigation", { name: "设置分类" });
  await expect(nav.getByRole("button")).toHaveCount(3);
  await nav.getByRole("button", { name: /谁能给宁宁发消息/ }).click();
  await expect(page.getByRole("region", { name: "交流与权限" })).toBeVisible();
  await page.goBack();
  await expect(
    page.getByRole("heading", { name: "所有设置", exact: true }),
  ).toBeVisible();
  await page.getByRole("link", { name: "返回对话" }).click();
  await expect(composer).toHaveValue("未发送的草稿");
  expect(streams.sort()).toEqual(["/v1/audio/stream", "/v1/events"]);
});

test("group search requires an account choice before showing member permissions", async ({
  page,
}, info) => {
  const accounts = [1, 2].map((i) => ({
    configuration: {
      connection_id: "00000000-0000-4000-8000-00000000020" + i,
      provider_id: "qq_napcat",
      character_id: "default",
      name: "测试 QQ " + i,
      account_key: "sample-" + i,
      principal_scope: "local",
      enabled: true,
    },
    revision: 1,
    status: "ready",
    last_seen_at: null,
    created_at: "2026-10-03T11:00:00Z",
    updated_at: "2026-10-03T11:00:00Z",
  }));
  await page.route("**/v1/channel-connections", (r) =>
    r.fulfill({ json: { items: accounts, count: 2 } }),
  );
  const writes: string[] = [];
  page.on("request", (r) => {
    if (
      r.url().includes("/v1/channel-connections") &&
      ["POST", "PUT", "DELETE", "PATCH"].includes(r.method())
    )
      writes.push(r.url());
  });
  await page.goto(
    info.project.name.includes("desktop") ? "/desktop-settings" : "/settings",
  );
  await page.getByRole("searchbox", { name: "查找设置" }).fill("群路由");
  await page
    .getByRole("navigation", { name: "设置分类" })
    .getByRole("button", { name: /QQ群成员/ })
    .click();
  const picker = page.getByRole("region", { name: "选择绑定账号" });
  await expect(picker).toBeFocused();
  await picker.getByRole("button", { name: /测试 QQ 2/ }).click();
  await expect(
    page.getByRole("button", { name: "收起 QQ 群管理" }),
  ).toBeFocused();
  await page.getByRole("button", { name: "解除 QQ 绑定", exact: true }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "确认解除「测试 QQ 2」" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "保留绑定" }).click();
  expect(writes).toEqual([]);
});
