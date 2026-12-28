import type {
  MemoryProposal,
  MemoryRecord,
  MemorySource,
} from "@chatwaifu/protocol";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryControlCenter } from "./MemoryControlCenter";
import * as runtimeClient from "./runtimeClient";

vi.mock("./runtimeClient", () => ({
  correctMemory: vi.fn(),
  decideMemoryProposal: vi.fn(),
  forgetMemory: vi.fn(),
  getMemoryProposals: vi.fn(),
  getMemoryRecords: vi.fn(),
  getMemorySources: vi.fn(),
  setMemoryPinned: vi.fn(),
}));

const record = {
  memory_id: "00000000-0000-4000-8000-000000000101",
  namespace: "character/default/user/local",
  kind: "semantic.preference",
  subject_id: "user",
  predicate: "preference.like.蓝色",
  value: true,
  text: "我喜欢蓝色",
  source_event_ids: ["00000000-0000-4000-8000-000000000201"],
  observed_at: "2026-08-24T12:00:00Z",
  confidence: 0.86,
  importance: 0.72,
  sensitivity: "private",
  state: "active",
  pinned: false,
  created_at: "2026-08-24T12:00:00Z",
  updated_at: "2026-08-24T12:00:00Z",
} as MemoryRecord;

const proposal = {
  proposal_id: "00000000-0000-4000-8000-000000000301",
  operation: "add",
  candidate: {
    namespace: "character/default/user/local",
    kind: "semantic.preference",
    subject_id: "user",
    predicate: "preference.like.紫色",
    value: true,
    text: "我喜欢紫色",
    observed_at: "2026-08-24T12:00:00Z",
    confidence: 0.86,
    importance: 0.72,
    sensitivity: "private",
  },
  evidence_event_ids: ["00000000-0000-4000-8000-000000000401"],
  confidence: 0.86,
  rationale: "explicitly phrased user preference",
  status: "pending",
  created_at: "2026-08-24T12:00:00Z",
} as MemoryProposal;

describe("MemoryControlCenter", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(runtimeClient.getMemoryRecords).mockResolvedValue([record]);
    vi.mocked(runtimeClient.getMemoryProposals).mockResolvedValue([proposal]);
    vi.mocked(runtimeClient.decideMemoryProposal).mockResolvedValue({
      ...proposal,
      status: "accepted",
    });
    vi.mocked(runtimeClient.getMemorySources).mockResolvedValue([]);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("clears the draft and sources when an edited record is forgotten in history", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    render(<MemoryControlCenter sessionId="chat" />);
    fireEvent.click(screen.getByRole("checkbox"));
    await screen.findByText(record.text);
    fireEvent.click(screen.getByText("查看来源"));
    await screen.findByText("收起来源");
    fireEvent.click(screen.getByText("修正"));
    vi.mocked(runtimeClient.getMemoryRecords).mockResolvedValue([
      { ...record, state: "tombstoned" },
    ]);
    fireEvent.click(screen.getByText("忘记"));
    await screen.findByText("已忘记的记忆不显示正文");
    expect(screen.queryByLabelText("修正记忆内容")).toBeNull();
    expect(screen.queryByText("收起来源")).toBeNull();
    expect(screen.getByText("查看来源")).toHaveProperty("disabled", true);
  });

  it("keeps stale records hidden when reopening fails partway", async () => {
    const panel = (active: boolean) => (
      <MemoryControlCenter active={active} sessionId="chat" />
    );
    const view = render(panel(true));
    fireEvent.click(await screen.findByText("修正"));
    view.rerender(panel(false));
    vi.mocked(runtimeClient.getMemoryRecords).mockResolvedValue([]);
    vi.mocked(runtimeClient.getMemoryProposals).mockRejectedValueOnce(
      new Error("offline"),
    );
    view.rerender(panel(true));
    await screen.findByText(/offline/);
    expect(screen.queryByLabelText("修正记忆内容")).toBeNull();
    expect(screen.queryByText(record.text)).toBeNull();
  });

  it("preserves a rejected draft but does not invite resubmission after a confirmed write", async () => {
    render(<MemoryControlCenter sessionId="chat" />);
    fireEvent.click(await screen.findByText("修正"));
    fireEvent.change(screen.getByLabelText("修正记忆内容"), {
      target: { value: "新的偏好" },
    });
    vi.mocked(runtimeClient.correctMemory).mockRejectedValueOnce(
      new Error("写入被拒绝"),
    );
    fireEvent.click(screen.getByText("保存修正"));
    await screen.findByText(/写入被拒绝/);
    expect(screen.getByLabelText("修正记忆内容")).toHaveProperty(
      "value",
      "新的偏好",
    );
    const replacement = {
      ...record,
      memory_id: "new",
      text: "新的偏好",
      supersedes: record.memory_id,
    };
    vi.mocked(runtimeClient.correctMemory).mockResolvedValue(replacement);
    vi.mocked(runtimeClient.getMemoryRecords).mockRejectedValueOnce(
      new Error("offline"),
    );
    fireEvent.click(screen.getByText("保存修正"));
    await screen.findByText(/已.*刷新/);
    expect(screen.queryByText("保存修正")).toBeNull();
    expect(screen.queryByText(record.text)).toBeNull();
    vi.mocked(runtimeClient.getMemoryRecords).mockResolvedValue([replacement]);
    fireEvent.click(screen.getByText("重新读取"));
    await screen.findByText(replacement.text);
    expect(runtimeClient.correctMemory).toHaveBeenCalledTimes(2);
  });

  it("discards drafts and late source responses when switching sessions", async () => {
    const pane = render(<MemoryControlCenter sessionId="first" />);
    fireEvent.click(await screen.findByText("修正"));
    fireEvent.click(screen.getByText("查看来源"));
    pane.rerender(<MemoryControlCenter sessionId="next" />);
    await screen.findByText(record.text);
    expect(screen.queryByLabelText("修正记忆内容")).toBeNull();
    expect(screen.queryByText("收起来源")).toBeNull();
  });

  it("reviews proposals and exposes structured record management", async () => {
    render(
      <MemoryControlCenter sessionId="00000000-0000-4000-8000-000000000501" />,
    );

    expect(await screen.findByText("我喜欢紫色")).toBeTruthy();
    expect(screen.getByText("我喜欢蓝色")).toBeTruthy();

    vi.mocked(runtimeClient.getMemoryProposals).mockResolvedValue([]);
    fireEvent.click(screen.getByRole("button", { name: "接受" }));
    await waitFor(() =>
      expect(runtimeClient.decideMemoryProposal).toHaveBeenCalledWith(
        "00000000-0000-4000-8000-000000000501",
        proposal.proposal_id,
        "accept",
      ),
    );

    await waitFor(() => expect(screen.queryByText("我喜欢紫色")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "查看来源" }));
    await waitFor(() =>
      expect(runtimeClient.getMemorySources).toHaveBeenCalledWith(
        record.memory_id,
        "00000000-0000-4000-8000-000000000501",
      ),
    );
  });

  it("shows a revision chain on demand and disables edits to superseded records", async () => {
    const predecessor = {
      ...record,
      memory_id: "00000000-0000-4000-8000-000000000111",
      text: "旧偏好",
      state: "superseded",
    } as MemoryRecord;
    const successor = {
      ...record,
      supersedes: predecessor.memory_id,
    } as MemoryRecord;
    const forgotten = {
      ...record,
      memory_id: "00000000-0000-4000-8000-000000000112",
      text: "已忘记的私密内容",
      state: "tombstoned",
    } as MemoryRecord;
    vi.mocked(runtimeClient.getMemoryRecords).mockImplementation((filters) =>
      Promise.resolve(
        filters?.includeTombstoned
          ? [successor, predecessor, forgotten]
          : [successor],
      ),
    );
    render(
      <MemoryControlCenter sessionId="00000000-0000-4000-8000-000000000501" />,
    );
    fireEvent.click(
      screen.getByRole("checkbox", { name: "显示修订与遗忘历史" }),
    );
    const oldText = await screen.findByText("旧偏好");
    const oldCard = oldText.closest("article");
    if (!oldCard) throw new Error("superseded memory card missing");
    expect(
      within(oldCard)
        .getByRole("button", { name: "修正" })
        .hasAttribute("disabled"),
    ).toBe(true);
    expect(
      screen
        .getByRole("link", { name: predecessor.memory_id.slice(0, 8) })
        .getAttribute("href"),
    ).toBe(`#memory-${predecessor.memory_id}`);
    expect(screen.queryByText(forgotten.text)).toBeNull();
    expect(screen.getByText("已忘记的记忆不显示正文")).toBeTruthy();
  });

  it("ignores an older record request after the history filter changes", async () => {
    let resolveOld: ((records: MemoryRecord[]) => void) | undefined;
    const oldRequest = new Promise<MemoryRecord[]>((resolve) => {
      resolveOld = resolve;
    });
    const revision = {
      ...record,
      memory_id: "00000000-0000-4000-8000-000000000113",
      text: "修订前的偏好",
      state: "superseded",
    } as MemoryRecord;
    vi.mocked(runtimeClient.getMemoryRecords).mockImplementation((filters) =>
      filters?.includeTombstoned
        ? Promise.resolve([record, revision])
        : oldRequest,
    );
    render(
      <MemoryControlCenter sessionId="00000000-0000-4000-8000-000000000501" />,
    );
    fireEvent.click(
      screen.getByRole("checkbox", { name: "显示修订与遗忘历史" }),
    );
    expect(await screen.findByText("修订前的偏好")).toBeTruthy();
    await act(async () => {
      resolveOld?.([record]);
      await oldRequest;
    });
    expect(screen.getByText("修订前的偏好")).toBeTruthy();
  });

  it("shows friendly channel provenance without exposing routing identifiers", async () => {
    const receivedAt = "2026-08-31T08:00:00Z";
    const expectedTime = new Date(receivedAt).toLocaleString("zh-CN");

    const channelSource: MemorySource = {
      source_id: "00000000-0000-4000-8000-000000000601",
      memory_id: record.memory_id,
      session_id: "00000000-0000-4000-8000-000000000501",
      source_event_id: "00000000-0000-4000-8000-000000000602",
      turn_id: "00000000-0000-4000-8000-000000000603",
      source_kind: "user_turn",
      created_at: "2026-08-31T08:00:01Z",
      channel_attribution: {
        schema_version: "1.0",
        provider_id: "weixin_ilink",
        connection_id: "00000000-0000-4000-8000-000000000604",
        account_key: "private-account-key",
        principal_scope: "private-principal-scope",
        chat_type: "direct",
        conversation_key: "private-conversation-key",
        sender_key: "private-sender-key",
        received_at: receivedAt,
        conversation_label: "不应优先显示的会话名",
        sender_display_name: "<b>木白</b>\n  私聊",
      },
    };

    const nonChannelSource: MemorySource = {
      source_id: "00000000-0000-4000-8000-000000000611",
      memory_id: record.memory_id,
      session_id: "00000000-0000-4000-8000-000000000501",
      source_event_id: "12345678-0000-4000-8000-000000000612",
      turn_id: "87654321-0000-4000-8000-000000000613",
      source_kind: "user_turn",
      created_at: "2026-08-31T08:00:01Z",
    };

    const groupSource: MemorySource = {
      ...channelSource,
      source_id: "00000000-0000-4000-8000-000000000621",
      source_event_id: "00000000-0000-4000-8000-000000000622",
      turn_id: "00000000-0000-4000-8000-000000000623",
      channel_attribution: {
        ...channelSource.channel_attribution!,
        chat_type: "group",
        sender_display_name: null,
        conversation_label: "粉丝群",
      },
    };

    const unknownProviderSource: MemorySource = {
      ...channelSource,
      source_id: "00000000-0000-4000-8000-000000000631",
      source_event_id: "00000000-0000-4000-8000-000000000632",
      turn_id: "00000000-0000-4000-8000-000000000633",
      channel_attribution: {
        ...channelSource.channel_attribution!,
        provider_id: "future_provider",
        sender_display_name: null,
        conversation_label: null,
      },
    };

    const prototypeProviderSource: MemorySource = {
      ...unknownProviderSource,
      source_id: "00000000-0000-4000-8000-000000000641",
      source_event_id: "00000000-0000-4000-8000-000000000642",
      turn_id: "00000000-0000-4000-8000-000000000643",
      channel_attribution: {
        ...unknownProviderSource.channel_attribution!,
        provider_id: "constructor",
      },
    };

    vi.mocked(runtimeClient.getMemorySources).mockResolvedValue([
      channelSource,
      groupSource,
      unknownProviderSource,
      prototypeProviderSource,
      nonChannelSource,
    ]);

    render(
      <MemoryControlCenter sessionId="00000000-0000-4000-8000-000000000501" />,
    );

    const panel = screen.getByRole("region", { name: "宁宁的记忆" });

    fireEvent.click(await screen.findByRole("button", { name: "查看来源" }));

    const friendlyLabel = `微信 · 私聊 · ${expectedTime} · <b>木白</b> 私聊`;
    const friendlySource = await screen.findByText(friendlyLabel);
    expect(friendlySource.querySelector("b")).toBeNull();
    expect(
      screen.getByText(`微信 · 群聊 · ${expectedTime} · 粉丝群`),
    ).toBeTruthy();
    expect(
      screen.getAllByText(`外部渠道 · 私聊 · ${expectedTime}`),
    ).toHaveLength(2);
    expect(
      screen.getByText("user_turn · event 12345678 · turn 87654321"),
    ).toBeTruthy();

    expect(runtimeClient.getMemoryRecords).toHaveBeenCalledTimes(1);
    expect(runtimeClient.getMemoryProposals).toHaveBeenCalledTimes(1);
    const forbiddenIdentifiers = [
      "00000000-0000-4000-8000-000000000604",
      "private-account-key",
      "private-principal-scope",
      "private-conversation-key",
      "private-sender-key",
      "00000000-0000-4000-8000-000000000602",
      "00000000-0000-4000-8000-000000000603",
      "00000000-0000-4000-8000-000000000622",
      "00000000-0000-4000-8000-000000000623",
      "00000000-0000-4000-8000-000000000632",
      "00000000-0000-4000-8000-000000000633",
      "00000000-0000-4000-8000-000000000642",
      "00000000-0000-4000-8000-000000000643",
      "不应优先显示的会话名",
      "future_provider",
      "constructor",
    ];
    for (const identifier of forbiddenIdentifiers) {
      expect(panel.textContent).not.toContain(identifier);
    }
  });
});
