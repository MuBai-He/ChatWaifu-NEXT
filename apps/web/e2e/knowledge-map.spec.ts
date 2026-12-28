import { test, expect, type Page } from "@playwright/test";

const session = "195cf097-5180-4c3b-ad3b-334e14b87f3c";
const source = {
  record_id: "source:fixture",
  room_id: "room:fixture",
  kind: "source",
  title: "青禾项目 · 合成资料",
  text: "小林负责设计稿。评审由周四改到周五。<script>window.fixtureExecuted=true</script>",
  state: "active",
  confirmed: false,
  occurred_at: 1791800000000,
  due_at: null,
  starts_at: null,
  ends_at: null,
  remind_at: null,
  timezone: "Asia/Shanghai",
  source_refs: [],
  sender_id: "person:fixture",
  sender_name: "小林",
  sent_by_owner: false,
  origin: {},
  revision: 1,
  deleted: false,
  updated_at: 1791800000000,
};
const item = {
  ...source,
  record_id: "work:fixture",
  kind: "todo",
  title: "青禾项目评审",
  text: "核对设计稿",
  state: "open",
  confirmed: true,
  source_refs: [{ record_id: source.record_id, revision: 1 }],
};
async function fixture(page: Page, conflict = false) {
  const events: { path: string; body: unknown }[] = [];
  await page.route("**/v1/knowledge/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/v1/knowledge", "");
    const body: unknown = request.postDataJSON();
    events.push({ path, body });
    let response: unknown = {};
    if (path === "/graph")
      response = {
        nodes: [
          {
            node_id: "person:fixture",
            kind: "person",
            label: "小林",
            room_id: "room:fixture",
          },
          {
            node_id: "project:fixture",
            kind: "project",
            label: "青禾项目",
            room_id: "room:fixture",
          },
        ],
        edges: [
          {
            relation_id: "edge:fixture",
            source: "person:fixture",
            target: "project:fixture",
            predicate: "responsible",
            description: "小林负责青禾项目设计稿",
            revision: 1,
            status: "proposed",
            valid_from: 1791800000000,
            valid_to: null,
            source_refs: item.source_refs,
          },
        ],
        revision: 1,
        policy_epoch: 0,
        truncated: false,
      };
    if (path === "/status")
      response = {
        records: 2,
        policy_epoch: 0,
        index: { done: 2 },
        devices: [],
      };
    if (path === "/records")
      response = {
        items: [item].filter(
          (entry) =>
            (!url.searchParams.get("kind") ||
              url.searchParams.get("kind") === entry.kind) &&
            (!url.searchParams.get("q") ||
              (entry.title + entry.text).includes(url.searchParams.get("q")!)),
        ),
        next_cursor: null,
      };
    if (path.startsWith("/records/"))
      response = path.endsWith("work%3Afixture") ? item : source;
    if (path === "/conflicts") response = { items: [] };
    if (path.startsWith("/entities/"))
      response = {
        node: {
          node_id: "person:fixture",
          kind: "person",
          label: "小林",
          room_id: "room:fixture",
        },
        sources: item.source_refs,
      };
    if (path === "/commands") {
      const command = body as { mutations: { operation_id: string }[] };
      response = {
        receipts: [
          {
            status: conflict ? "conflict" : "accepted",
            operation_id: command.mutations[0].operation_id,
          },
        ],
      };
    }
    if (path.endsWith("/correct")) response = { updated: true };
    if (path.endsWith("/history")) response = { items: [] };
    if (path === "/query")
      response = {
        claims: [
          {
            text: "评审已经改到周五。",
            sources: ["source:fixture:v1"],
            tentative: true,
          },
        ],
        limitations: "这是待核实的消息约定。",
        degraded: false,
        sources: [{ ...source, key: "source:fixture:v1" }],
      };
    await route.fulfill({ json: response });
  });
  await page.goto(`/knowledge?embedded=1&tab=map&session_id=${session}`);
  await expect(page.getByText("节点列表与合并（2）")).toBeVisible();
  return events;
}

test("map source drawer and mobile layout preserve evidence as text", async ({
  page,
}, info) => {
  await page.setViewportSize({ width: 393, height: 852 });
  await fixture(page);
  await page.getByText("节点列表与合并（2）").click();
  await page.getByRole("button", { name: "小林", exact: true }).click();
  await page.getByRole("button", { name: "查看原文 · 版本 1" }).click();
  await expect(page.locator("pre")).toContainText("<script>");
  expect(await page.evaluate(() => "fixtureExecuted" in window)).toBe(false);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: info.outputPath("knowledge-mobile-source.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "关闭详情 ×" }).click();
  await page.screenshot({
    path: info.outputPath("knowledge-mobile-map.png"),
    fullPage: true,
  });
});

test("index retry reports the actual batch and respects a local-only refresh", async ({
  page,
}) => {
  await fixture(page);
  let retried = false;
  await page.route("**/v1/knowledge/status?*", (route) =>
    route.fulfill({
      json: {
        records: 2,
        policy_epoch: 0,
        devices: [],
        index: { pending: 3, leased: 1, failed: 48 },
        index_retry_limit: 20,
        local_only: retried,
      },
    }),
  );
  await page.route("**/v1/knowledge/index/retry?*", (route) => {
    expect(route.request().postDataJSON()).toEqual({ session_id: session });
    retried = true;
    return route.fulfill({ json: { queued: true, queued_count: 8 } });
  });
  await page.getByText("同步与处理状态").click();
  const panel = page.locator(".km-sync");
  await panel.getByRole("button", { name: "刷新" }).click();
  await expect(panel).toContainText("待索引 3");
  await panel.getByRole("button", { name: "重试最多 20 项" }).click();
  await expect(page.getByRole("status")).toContainText("已重新排队 8 项");
  await expect(panel).toContainText("图索引暂停");
  await expect(panel.getByRole("button", { name: /重试/ })).toHaveCount(0);
});

test("mixed evidence shows its span and privacy boundary without editing the record", async ({
  page,
}, info) => {
  await page.setViewportSize({ width: 393, height: 852 });
  await fixture(page);
  const memory = {
    ...item,
    record_id: "memo:fixture",
    kind: "memory",
    title: "青禾项目资料",
    state: "active",
    source_summary: {
      authors: "mixed",
      count: 2,
      earliest: 1791800000000,
      latest: 1791886400000,
      cross_room: true,
      restricted: true,
      needs_review: true,
    },
    source_refs: [
      ...item.source_refs,
      { record_id: "source:other", revision: 1 },
    ],
  };
  await page.route("**/v1/knowledge/records?**", (route) =>
    route.fulfill({ json: { items: [memory], next_cursor: null } }),
  );
  await page.getByRole("button", { name: "记忆与事项", exact: true }).click();
  await page.getByRole("button", { name: memory.title, exact: true }).click();
  const drawer = page.getByRole("dialog");
  await expect(drawer).toContainText("包含本人和他人的发言 · 2 条出处");
  await expect(drawer).toContainText("跨会话");
  await expect(drawer).toContainText("仅供本地核对");
  await expect(drawer).toContainText(" 至 ");
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({ path: info.outputPath("source-summary.png") });
});

test("web edit sends the original revision and typed record, then shows phone synchronization state", async ({
  page,
}) => {
  const events = await fixture(page);
  await page.getByRole("button", { name: "记忆与事项", exact: true }).click();
  await page.getByRole("button", { name: "编辑", exact: true }).click();
  await page.getByLabel("标题", { exact: true }).fill("青禾项目周五评审");
  await page.getByRole("button", { name: "保存修改" }).click();
  await expect(page.getByRole("status")).toContainText("手机同步后");
  const command = events.find((e) => e.path === "/commands")?.body as {
    mutations: { expected_revision: number; record: { title: string } }[];
  };
  expect(command.mutations[0].expected_revision).toBe(1);
  expect(command.mutations[0].record.title).toBe("青禾项目周五评审");
});

test("HTTP success containing a conflict never reports saved", async ({
  page,
}) => {
  await fixture(page, true);
  await page.getByRole("button", { name: "记忆与事项", exact: true }).click();
  await page.getByRole("button", { name: "编辑", exact: true }).click();
  await page.getByRole("button", { name: "保存修改" }).click();
  await expect(page.getByRole("status")).toContainText("双方版本已保留");
  await expect(
    page.getByRole("heading", { name: "双方修改都已保留" }),
  ).toBeVisible();
});

test("question answer retains tentative status and exact citation", async ({
  page,
}, info) => {
  await fixture(page);
  await page.getByRole("button", { name: "问宁宁", exact: true }).click();
  await page.getByLabel("想了解什么").fill("青禾项目的评审什么时候？");
  await page.getByRole("button", { name: "检索并回答" }).click();
  await expect(page.getByText("含待核实信息")).toBeVisible();
  await page.getByRole("button", { name: "查看原文 · 版本 1" }).click();
  await expect(page.locator("pre")).toContainText("周四改到周五");
  await page.screenshot({
    path: info.outputPath("knowledge-desktop-answer.png"),
    fullPage: true,
  });
});

test("human relation correction has explicit confirmation and an expected version", async ({
  page,
}) => {
  const events = await fixture(page);
  await page.getByText("关系列表（1）").click();
  await page
    .getByRole("button", { name: "查看关系：小林负责青禾项目设计稿" })
    .click();
  await page.getByText("更正这条关系", { exact: true }).click();
  await page
    .getByLabel("更正内容", { exact: true })
    .fill("小林协助青禾项目设计稿");
  await page.getByRole("button", { name: "确认并保存更正" }).click();
  await expect(page.getByRole("status")).toContainText("关系已更正");
  const request = events.find((e) => e.path.endsWith("/correct"))?.body as {
    expected_revision: number;
    description: string;
  };
  expect(request.expected_revision).toBe(1);
  expect(request.description).toBe("小林协助青禾项目设计稿");
});

test("content-first browsing preserves drafts through sources and returns keyboard focus", async ({
  page,
}, info) => {
  await page.setViewportSize({ width: 393, height: 852 });
  await fixture(page);
  await page.goto(`/knowledge?embedded=1&session_id=${session}`);
  await expect(
    page.getByRole("button", { name: "青禾项目评审", exact: true }),
  ).toBeVisible();
  await page.screenshot({
    path: info.outputPath("knowledge-mobile-records.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "编辑", exact: true }).click();
  const drawer = page.getByRole("dialog", { name: "详情", exact: true });
  await expect(drawer).toBeVisible();
  await expect(drawer.locator(".km-source-preview")).toContainText(
    "评审由周四改到周五",
  );
  expect(await page.evaluate(() => "fixtureExecuted" in window)).toBe(false);
  await expect(
    drawer.getByRole("button", { name: "保存修改" }),
  ).toBeInViewport();
  await page.setViewportSize({ width: 393, height: 500 });
  await expect
    .poll(() =>
      drawer
        .getByRole("button", { name: "保存修改" })
        .evaluate((button) =>
          Math.abs(window.innerHeight - button.getBoundingClientRect().bottom),
        ),
    )
    .toBeLessThan(40);
  await page.setViewportSize({ width: 393, height: 852 });
  await page.screenshot({
    path: info.outputPath("knowledge-mobile-editor.png"),
    fullPage: true,
  });
  await expect(
    drawer.getByRole("button", { name: "关闭详情 ×" }),
  ).toBeFocused();
  await page.getByLabel("标题", { exact: true }).fill("尚未保存的修改");
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "继续编辑" }).click();
  await expect(page.getByLabel("标题", { exact: true })).toHaveValue(
    "尚未保存的修改",
  );
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "放弃修改" }).click();
  await expect(drawer).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "编辑", exact: true }),
  ).toBeFocused();
  await page.getByRole("button", { name: "青禾项目评审", exact: true }).click();
  await expect
    .poll(() =>
      drawer
        .getByRole("button", { name: "编辑内容" })
        .evaluate((button) =>
          Math.abs(window.innerHeight - button.getBoundingClientRect().bottom),
        ),
    )
    .toBeLessThan(40);
  await drawer.getByRole("button", { name: "查看原文 · 版本 1" }).click();
  await expect(drawer.locator("pre")).toContainText("周四改到周五");
  await drawer.getByRole("button", { name: "返回详情" }).click();
  await expect(
    drawer.getByRole("heading", { name: "青禾项目评审" }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await page
    .getByRole("combobox", { name: "资料类型" })
    .selectOption("reference");
  await expect(page.getByText("没有符合条件的资料。")).toBeVisible();
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(
    page.getByRole("button", { name: "青禾项目评审", exact: true }),
  ).toBeVisible();
});

test("historical map filters do not silently constrain current questions", async ({
  page,
}) => {
  const events = await fixture(page);
  await page.getByText("历史关系", { exact: true }).click();
  await page.getByLabel("查看当时的关系").fill("2026-10-01T12:00");
  await page.getByRole("button", { name: "问宁宁", exact: true }).click();
  await page.getByLabel("想了解什么").fill("当前评审时间？");
  await page.getByRole("button", { name: "检索并回答" }).click();
  await expect(page.getByText("含待核实信息")).toBeVisible();
  expect(
    (events.find((event) => event.path === "/query")?.body as { at: unknown })
      .at,
  ).toBeNull();
});

test("collection paging appends once and restarts after a policy change", async ({
  page,
}) => {
  await fixture(page);
  let invalidated = false;
  await page.route("**/v1/knowledge/records?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    expect(params.get("collection")).toBe("true");
    if (params.get("cursor")) {
      invalidated = true;
      await route.fulfill({
        status: 409,
        json: { detail: "records_policy_changed" },
      });
    } else {
      await route.fulfill({
        json: {
          items: invalidated ? [] : [item],
          next_cursor: invalidated ? null : "next-page",
        },
      });
    }
  });
  await page.getByRole("button", { name: "记忆与事项", exact: true }).click();
  await page.getByRole("button", { name: "加载更多" }).click();
  await expect(
    page.getByRole("button", { name: "青禾项目评审", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByText("确认后的记忆、资料和事项会出现在这里。"),
  ).toBeVisible();
});
