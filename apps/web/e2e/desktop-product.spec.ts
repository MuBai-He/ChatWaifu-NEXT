import { expect, test } from "@playwright/test";

test("connection form fits normal windows and only scrolls when cramped", async ({
  page,
}, info) => {
  await page.addInitScript(() => {
    sessionStorage.setItem(
      "chatwaifu.client.connection",
      JSON.stringify({
        mode: "remote",
        base_url: "https://runtime.example:18443",
        token: "synthetic-connection-layout-token-1234567890",
      }),
    );
  });
  await page.route("https://runtime.example:18443/**", (route) =>
    route.fulfill({
      status: 503,
      json: {},
      headers: { "Access-Control-Allow-Origin": "*" },
    }),
  );
  await page.goto("/desktop-settings");
  await expect(page.getByRole("heading", { name: "从这里开始" })).toBeVisible();
  await expect(page.getByRole("alert")).toBeVisible();
  await expect(page.getByLabel("服务器地址", { exact: true })).toHaveValue(
    "https://runtime.example:18443",
  );
  for (const size of [
    { width: 430, height: 650 },
    { width: 640, height: 650 },
    { width: 960, height: 700 },
    { width: 320, height: 480 },
  ]) {
    await page.setViewportSize(size);
    const metrics = await page
      .locator(".connection-card-main")
      .evaluate((main) => {
        const form = main.closest("form")!.getBoundingClientRect();
        const submit = document
          .querySelector(".connection-submit")!
          .getBoundingClientRect();
        return {
          top: form.top,
          bottom: form.bottom,
          submitBottom: submit.bottom,
          contentHeight: main.scrollHeight,
          visibleHeight: main.clientHeight,
          documentWidth: document.documentElement.scrollWidth,
        };
      });
    expect(metrics.top).toBeGreaterThanOrEqual(0);
    expect(metrics.bottom).toBeLessThanOrEqual(size.height);
    expect(metrics.submitBottom).toBeLessThanOrEqual(size.height);
    expect(metrics.documentWidth).toBeLessThanOrEqual(size.width);
    if (size.height >= 650)
      expect(metrics.contentHeight).toBeLessThanOrEqual(
        metrics.visibleHeight + 1,
      );
    else expect(metrics.contentHeight).toBeGreaterThan(metrics.visibleHeight);
  }
  await page.setViewportSize({ width: 640, height: 650 });
  await page.getByRole("combobox", { name: "登录方式" }).selectOption("token");
  await page
    .getByRole("combobox", { name: "登录方式" })
    .selectOption("password");
  await page.screenshot({ path: info.outputPath("connection-complete.png") });
});

test("desktop settings is an app-like control surface without chat ownership", async ({
  page,
}, testInfo) => {
  await page.route(
    `${process.env.VITE_RUNTIME_URL || "http://127.0.0.1:8765"}/v1/model-configurations*`,
    async (route) => {
      if (route.request().method() === "OPTIONS") {
        await route.fulfill({
          status: 204,
          headers: {
            "Access-Control-Allow-Headers": "content-type",
            "Access-Control-Allow-Origin": "*",
          },
        });
        return;
      }
      await route.fulfill({
        json: {
          items: [
            modelConfiguration("chat", "openai_compatible", "chat-model"),
            modelConfiguration("memory_extraction", "demo", "memory-demo"),
            modelConfiguration("memory_summary", "demo", "summary-demo"),
            modelConfiguration("embedding", "local_hash", "local-hash-64-v1"),
          ],
        },
        headers: { "Access-Control-Allow-Origin": "*" },
      });
    },
  );
  await page.setViewportSize({ width: 960, height: 700 });
  await page.goto("/desktop-settings");

  await expect(
    page.getByRole("heading", { level: 1, name: "桌宠" }),
  ).toBeVisible();
  await expect(
    page.getByRole("navigation", { name: "设置分类" }),
  ).toBeVisible();
  await expect(page.locator(".desktop-settings-app-icon img")).toBeVisible();
  await expect(
    page
      .getByRole("navigation", { name: "设置分类" })
      .getByRole("button", { name: /^连接与诊断/ }),
  ).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Message" })).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Conversation" })).toHaveCount(
    0,
  );

  await page.getByRole("button", { name: /新手引导/ }).click();
  const onboardingItem = page.locator(".desktop-onboarding-body li").first();
  await expect(onboardingItem).toBeVisible();
  const onboardingAlignment = await page.evaluate<{
    alignItems: string;
    iconOffset: number;
    textOffset: number;
  }>(`(() => {
    const item = document.querySelector(".desktop-onboarding-body li");
    if (!item) throw new Error("onboarding row is missing");
    const icon = item.querySelector("svg");
    const text = item.querySelector("span");
    if (!icon || !text) throw new Error("onboarding row content is missing");
    const rowRect = item.getBoundingClientRect();
    const iconRect = icon.getBoundingClientRect();
    const textRect = text.getBoundingClientRect();
    const center = (rect) => rect.top + rect.height / 2;
    return {
      alignItems: getComputedStyle(item).alignItems,
      iconOffset: Math.abs(center(iconRect) - center(rowRect)),
      textOffset: Math.abs(center(textRect) - center(rowRect)),
    };
  })()`);
  expect(onboardingAlignment.alignItems).toBe("center");
  expect(onboardingAlignment.iconOffset).toBeLessThan(1);
  expect(onboardingAlignment.textOffset).toBeLessThan(1);
  await page.getByRole("button", { name: "稍后继续新手引导" }).click();

  const subtitles = page.getByRole("switch", { name: "显示字幕" });
  await expect(subtitles).toBeEnabled();
  await subtitles.click();
  await expect(subtitles).not.toBeChecked();

  await page.getByRole("button", { name: /声音.*角色语音/ }).click();
  await expect(
    page.getByRole("heading", { level: 1, name: "声音" }),
  ).toBeVisible();
  await expect(page.getByText(/设置页不会建立第二条媒体链路/)).toBeVisible();

  await page
    .getByRole("button", { name: /模型.*聊天、行为决策与记忆路由/ })
    .click();
  await expect(
    page.getByRole("heading", { level: 1, name: "模型" }),
  ).toBeVisible();
  await expect(
    page.locator(".model-role-card input:not([type=checkbox])").first(),
  ).toBeVisible();
  const modelLayout = await page.evaluate<{
    panelDisplay: string;
    headingDisplay: string;
    panelGap: string;
    cardDisplay: string;
    inputWidth: string;
  }>(`
    (() => {
      const panel = document.querySelector(".model-settings");
      const heading = document.querySelector(".model-role-navigation");
      const card = document.querySelector(".model-role-card");
      const input = card?.querySelector("input:not([type=checkbox])");
      if (!panel || !heading || !card || !input) {
        throw new Error("model settings layout is missing");
      }
      const panelStyle = getComputedStyle(panel);
      return {
        panelDisplay: panelStyle.display,
        headingDisplay: getComputedStyle(heading).display,
        panelGap: panelStyle.gap,
        cardDisplay: getComputedStyle(card).display,
        inputWidth: getComputedStyle(input).width,
      };
    })()
  `);
  expect(modelLayout.panelDisplay).toBe("grid");
  expect(modelLayout.headingDisplay).toBe("flex");
  expect(modelLayout.panelGap).not.toBe("normal");
  expect(modelLayout.cardDisplay).toBe("grid");
  expect(Number.parseFloat(modelLayout.inputWidth)).toBeGreaterThan(200);

  const metrics = await page.evaluate<{
    pageHeight: number;
    viewportHeight: number;
    overflowY: string;
  }>(`
    (() => {
      const scroll = document.querySelector(".desktop-settings-scroll");
      if (!scroll) throw new Error("desktop settings scroll container is missing");
      return {
        pageHeight: document.documentElement.scrollHeight,
        viewportHeight: window.innerHeight,
        overflowY: getComputedStyle(scroll).overflowY,
      };
    })()
  `);
  expect(metrics.pageHeight).toBeLessThanOrEqual(metrics.viewportHeight + 1);
  expect(metrics.overflowY).toBe("auto");

  await page
    .getByRole("navigation", { name: "设置分类" })
    .getByRole("button", { name: /^记忆与资料/ })
    .click();
  const memoryOpener = page.getByRole("button", {
    name: "记忆中心",
    exact: true,
  });
  await expect(memoryOpener).toBeEnabled();
  await memoryOpener.click();
  const memoryDialog = page.getByRole("dialog", {
    name: "结构化记忆中心",
    exact: true,
  });
  await expect(memoryDialog).toBeVisible();
  const memoryOverlay = memoryDialog.locator("..");
  await expect(memoryOverlay).toHaveCSS("position", "fixed");
  await expect(memoryOverlay).toHaveCSS("top", "0px");
  await expect(memoryOverlay).toHaveCSS("display", "grid");
  const dialogBounds = await memoryDialog.boundingBox();
  expect(dialogBounds).not.toBeNull();
  expect(dialogBounds!.x).toBeGreaterThanOrEqual(0);
  expect(dialogBounds!.y).toBeGreaterThanOrEqual(0);
  expect(dialogBounds!.x + dialogBounds!.width).toBeLessThanOrEqual(960);
  expect(dialogBounds!.y + dialogBounds!.height).toBeLessThanOrEqual(700);
  await expect(memoryDialog).not.toHaveCSS("max-height", "none");
  await page.keyboard.press("Escape");
  await expect(memoryDialog).toHaveCount(0);
  await expect(memoryOpener).toBeFocused();

  const screenshot = await page.screenshot({
    animations: "disabled",
    path: testInfo.outputPath("desktop-settings.png"),
  });
  expect(screenshot.byteLength).toBeGreaterThan(10_000);
});

function modelConfiguration(
  role: "chat" | "memory_extraction" | "memory_summary" | "embedding",
  provider: "demo" | "openai_compatible" | "local_hash",
  model: string,
) {
  return {
    role,
    provider,
    model,
    base_url:
      provider === "openai_compatible" ? "http://127.0.0.1:9999/v1" : "",
    timeout_seconds: 60,
    context_window: 8192,
    enabled: true,
    api_key_configured: false,
    updated_at: "2026-08-31T00:00:00Z",
  };
}

test("desktop pet reveals its controls and composer while the pointer is over the pet", async ({
  page,
}, testInfo) => {
  await page.setViewportSize({ width: 430, height: 650 });
  await page.goto("/desktop-pet");

  const shell = page.locator(".desktop-pet-shell");
  const actions = page.getByRole("navigation", { name: "桌宠操作" });
  const composer = page.getByRole("textbox", { name: "桌宠文字消息" });

  // Establish pointer presence after React mounts before moving outside.
  // Moving outside before navigation completes does not guarantee that the
  // mounted shell receives a leave event in every Chromium environment.
  await expect(shell).toBeVisible();
  await page.mouse.move(10, 10);
  await expect(shell).toHaveAttribute("data-pointer-inside", "true");
  await page.mouse.move(-100, -100);
  await expect(shell).toHaveAttribute("data-pointer-inside", "false");
  await expect(actions).toHaveCSS("opacity", "0");
  await expect(actions).toHaveCSS("pointer-events", "none");
  await expect(composer.locator("..")).toHaveCSS("opacity", "0");
  await expect(composer.locator("..")).toHaveCSS("pointer-events", "none");

  // Empty transparent window space still reveals the rail; native capture is
  // decided separately from this window-presence signal.
  await page.mouse.move(10, 10);

  await expect(shell).toHaveAttribute("data-pointer-inside", "true");
  await expect(actions).toHaveCSS("opacity", "1");
  await expect(actions).toHaveCSS("pointer-events", "auto");
  await expect(actions).toHaveAttribute("data-native-interactive", "true");
  await expect(actions.locator("svg.lucide")).toHaveCount(3);
  await expect(composer.locator("..")).toHaveAttribute(
    "data-native-interactive",
    "true",
  );
  await expect(
    page.locator(".desktop-pet-composer svg.lucide-send"),
  ).toBeVisible();
  await expect(composer.locator("..")).toHaveCSS("opacity", "1");
  await expect(composer.locator("..")).toHaveCSS("pointer-events", "auto");

  const dialogueOverflow = await page.evaluate<{
    overflowY: string;
    lineClamp: string;
    scrollBehavior: string;
  }>(`
    (() => {
      const container = document.createElement("section");
      container.className = "desktop-pet-dialogue";
      const dialogue = document.createElement("p");
      container.append(dialogue);
      document.body.append(container);
      try {
        const style = getComputedStyle(dialogue);
        return {
          overflowY: style.overflowY,
          lineClamp: style.webkitLineClamp,
          scrollBehavior: style.scrollBehavior,
        };
      } finally {
        container.remove();
      }
    })()
  `);
  expect(dialogueOverflow.overflowY).toBe("auto");
  expect(dialogueOverflow.lineClamp).toBe("none");
  expect(dialogueOverflow.scrollBehavior).toBe("auto");

  const screenshot = await page.screenshot({
    animations: "disabled",
    path: testInfo.outputPath("desktop-pet-hover-composer.png"),
  });
  expect(screenshot.byteLength).toBeGreaterThan(10_000);
});
