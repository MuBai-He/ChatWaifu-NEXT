import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  deleteMcpConnection,
  getMcpCapabilities,
  getMcpConnections,
  testMcpConnection,
  updateMcpConnection,
  type McpCapabilitiesSnapshot,
  type McpConnectionSnapshot,
} from "../../chat/runtimeClient";
import { useMcpConnectionsController } from "./useMcpConnectionsController";

vi.mock("../../chat/runtimeClient", () => ({
  createMcpConnection: vi.fn(),
  deleteMcpConnection: vi.fn(),
  getMcpCapabilities: vi.fn(),
  getMcpConnections: vi.fn(),
  getMcpPrompt: vi.fn(),
  readMcpResource: vi.fn(),
  testMcpConnection: vi.fn(),
  updateMcpConnection: vi.fn(),
}));

function connection(id: string, name: string): McpConnectionSnapshot {
  return {
    connection_id: id,
    name,
    transport: "stdio",
    command: ["fixture"],
    enabled: true,
    allow_remote: false,
    timeout_seconds: 30,
    trust_level: "untrusted",
    sandbox_mode: "required",
    network_policy: "deny",
    bearer_token_configured: true,
    status: "ready",
    capabilities: {
      connection_id: id,
      protocol_version: "initial",
      tools: [],
      resources: [],
      resource_templates: [],
      prompts: [],
    },
    created_at: "2026-10-29T00:00:00Z",
    updated_at: "2026-10-29T00:00:00Z",
  };
}

function deferred<Value>() {
  let resolve!: (value: Value) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<Value>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

describe("MCP selection and request lifetimes", () => {
  const a = connection("11111111-1111-4111-8111-111111111111", "连接 A");
  const b = connection("22222222-2222-4222-8222-222222222222", "连接 B");
  const refreshed = { ...a.capabilities, protocol_version: "fresh" };

  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(getMcpConnections).mockResolvedValue([a, b]);
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("keeps the selected connection's capabilities and notice after an older refresh", async () => {
    const request = deferred<McpCapabilitiesSnapshot>();
    vi.mocked(getMcpCapabilities).mockReturnValue(request.promise);
    const { result } = renderHook(() =>
      useMcpConnectionsController(true, null),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));
    let pending!: Promise<void>;
    act(() => {
      pending = result.current.refreshCapabilities();
    });
    act(() => result.current.select(b));
    await act(async () => {
      request.resolve(refreshed);
      await pending;
    });
    expect(result.current.capabilities).toEqual(b.capabilities);
    expect(result.current.selectedId).toBe(b.connection_id);
    expect(result.current.notice).toBeNull();
  });

  it.each(["resolve", "reject"] as const)(
    "ignores a hidden panel's late %s and clears its pending notice",
    async (outcome) => {
      const request = deferred<McpCapabilitiesSnapshot>();
      vi.mocked(getMcpCapabilities).mockReturnValue(request.promise);
      const { result, rerender } = renderHook(
        ({ open }) => useMcpConnectionsController(open, null),
        { initialProps: { open: true } },
      );
      await waitFor(() => expect(result.current.loading).toBe(false));
      let pending!: Promise<void>;
      act(() => {
        pending = result.current.refreshCapabilities();
      });
      expect(result.current.notice?.tone).toBe("info");
      rerender({ open: false });
      expect(result.current.notice).toBeNull();
      await act(async () => {
        if (outcome === "resolve") request.resolve(refreshed);
        else request.reject(new Error("old connection failed"));
        await pending;
      });
      expect(result.current.capabilities).toEqual(a.capabilities);
      expect(result.current.notice).toBeNull();
      expect(result.current.busy).toBeNull();
    },
  );

  it.each(["save", "probe", "clearToken", "toggle"] as const)(
    "retains a completed %s in the list without switching the editor back",
    async (operation) => {
      const request = deferred<McpConnectionSnapshot>();
      vi.mocked(updateMcpConnection).mockReturnValue(request.promise);
      vi.mocked(testMcpConnection).mockReturnValue(request.promise);
      const { result } = renderHook(() =>
        useMcpConnectionsController(true, null),
      );
      await waitFor(() => expect(result.current.loading).toBe(false));
      let pending!: Promise<void>;
      act(() => {
        pending =
          operation === "toggle"
            ? result.current.toggle(a)
            : result.current[operation]();
      });
      act(() => result.current.select(b));
      const updated = {
        ...a,
        name: "已更新的连接 A",
        bearer_token_configured: false,
      };
      await act(async () => {
        request.resolve(updated);
        await pending;
      });
      expect(
        result.current.connections.find(
          (item) => item.connection_id === a.connection_id,
        ),
      ).toEqual(updated);
      expect(result.current.selectedId).toBe(b.connection_id);
      expect(result.current.draft.name).toBe(b.name);
      expect(result.current.notice).toBeNull();
    },
  );

  it("does not reset the selected connection's draft when deleting another connection", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    vi.mocked(deleteMcpConnection).mockResolvedValue(undefined);
    const { result } = renderHook(() =>
      useMcpConnectionsController(true, null),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));
    act(() => result.current.select(b));
    act(() => result.current.change("name", "B 的未保存草稿"));
    await act(async () => {
      await result.current.remove(a);
    });
    expect(result.current.connections).toEqual([b]);
    expect(result.current.draft.name).toBe("B 的未保存草稿");
  });

  it("removes a completed deletion from the list without replacing a newly opened draft", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const request = deferred<void>();
    vi.mocked(deleteMcpConnection).mockReturnValue(request.promise);
    const { result } = renderHook(() =>
      useMcpConnectionsController(true, null),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));
    let pending!: Promise<void>;
    act(() => {
      pending = result.current.remove(a);
    });
    act(() => result.current.createNew());
    await act(async () => {
      request.resolve();
      await pending;
    });
    expect(result.current.connections).toEqual([b]);
    expect(result.current.selectedId).toBeNull();
    expect(result.current.notice).toBeNull();
  });

  it("applies current results and selects a remaining connection after deleting the selected one", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    vi.mocked(getMcpCapabilities).mockResolvedValue(refreshed);
    vi.mocked(deleteMcpConnection).mockResolvedValue(undefined);
    const { result } = renderHook(() =>
      useMcpConnectionsController(true, null),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => {
      await result.current.refreshCapabilities();
    });
    expect(result.current.capabilities).toEqual(refreshed);
    expect(result.current.notice?.tone).toBe("success");
    await act(async () => {
      await result.current.remove(a);
    });
    expect(result.current.selectedId).toBe(b.connection_id);
    expect(result.current.connections).toEqual([b]);
  });
});
