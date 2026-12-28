import type { SkillDefinition } from "@chatwaifu/protocol";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  act,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  getPlugins,
  getSkillRuns,
  getSkills,
  installExamplePlugin,
  invokeSkill,
} from "./runtimeClient";
import { SkillsControlCenter } from "./SkillsControlCenter";

vi.mock("./runtimeClient", () => ({
  cancelSkillRun: vi.fn(),
  getPlugins: vi.fn(),
  getSkillInstructions: vi.fn().mockResolvedValue("# Runtime Status"),
  getSkillRuns: vi.fn(),
  getSkills: vi.fn(),
  installExamplePlugin: vi.fn(),
  installLocalPlugin: vi.fn(),
  invokeSkill: vi.fn(),
  setPluginEnabled: vi.fn(),
  uninstallPlugin: vi.fn(),
}));

const runtimeSkill = {
  skill_id: "runtime.status",
  version: "1.2.0",
  name: "Runtime Status",
  description: "Read Runtime status",
  enabled: true,
  source: "builtin",
  capabilities: [
    {
      name: "read",
      description: "Read status",
      input_schema: { type: "object" },
      output_schema: { type: "object" },
      side_effect: "read",
      required_permissions: [],
      confirmation_required: false,
      timeout_seconds: 5,
    },
  ],
} as SkillDefinition;

describe("SkillsControlCenter", () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getSkills).mockResolvedValue([runtimeSkill]);
    vi.mocked(getPlugins).mockResolvedValue([]);
    vi.mocked(getSkillRuns).mockResolvedValue([]);
  });

  it("installs Local Echo from the plugins view and shows its Runtime sandbox", async () => {
    const { rerender } = render(
      <SkillsControlCenter sessionId="session-1" active view="skills" />,
    );
    await screen.findByRole("heading", { name: "Runtime Status" });
    rerender(
      <SkillsControlCenter sessionId="session-1" active view="plugins" />,
    );
    fireEvent.click(screen.getByText("开发测试"));
    vi.mocked(getPlugins).mockResolvedValue([
      {
        plugin_id: "local.echo",
        version: "1.0.0",
        name: "Local Echo",
        description: "测试插件",
        enabled: true,
        install_path: "/plugins/local.echo",
        trust_level: "untrusted",
        sandbox_mode: "required",
        network_policy: "deny",
        sandbox_backend: "macos_seatbelt",
        installed_at: "2026-08-29T00:00:00Z",
        updated_at: "2026-08-29T00:00:00Z",
      },
    ]);

    fireEvent.click(
      screen.getByRole("button", { name: "安装 Local Echo 测试插件" }),
    );
    expect(installExamplePlugin).toHaveBeenCalledOnce();
    expect(await screen.findByText("隔离：macos_seatbelt")).toBeTruthy();
    expect(screen.getByText(/隔离：macos_seatbelt · 网络：deny/)).toBeTruthy();
  });

  it("searches skills and invokes the selected capability only with valid arguments", async () => {
    render(<SkillsControlCenter sessionId="session-1" active view="skills" />);
    await screen.findByRole("heading", { name: "Runtime Status" });
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.change(screen.getByRole("searchbox", { name: "查找 Skill" }), {
      target: { value: "runtime.status" },
    });
    expect(
      screen.getByRole("button", { name: "选择 Runtime Status" }),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /read\s*只读/ }));
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", {
      name: "Skill JSON 参数",
    });
    expect(input.closest('[aria-label="Skill 详情"]')).toBeTruthy();
    fireEvent.change(input, { target: { value: "[]" } });
    fireEvent.click(screen.getByRole("button", { name: "运行 Skill" }));
    expect(screen.getByText("参数顶层必须是 JSON 对象。")).toBeTruthy();
    expect(invokeSkill).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "{}" } });
    fireEvent.click(screen.getByRole("button", { name: "运行 Skill" }));
    expect(invokeSkill).toHaveBeenCalledWith(
      "session-1",
      "runtime.status",
      "read",
      {},
    );
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    fireEvent.change(screen.getByRole("searchbox", { name: "查找 Skill" }), {
      target: { value: "missing" },
    });
    expect(screen.getByText("没有匹配的 Skill")).toBeTruthy();
    expect(screen.getByText("还没有运行记录")).toBeTruthy();
  });

  it("stops polling while hidden and rejects a late catalog response", async () => {
    vi.useFakeTimers();
    let resolve!: (items: SkillDefinition[]) => void;
    vi.mocked(getSkills).mockReturnValueOnce(
      new Promise((done) => {
        resolve = done;
      }),
    );
    const { rerender } = render(
      <SkillsControlCenter sessionId="session-1" active view="skills" />,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(getSkills).toHaveBeenCalledOnce();
    rerender(
      <SkillsControlCenter
        sessionId="session-1"
        view="skills"
        active={false}
      />,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(45_000);
    });
    expect(getSkills).toHaveBeenCalledOnce();
    vi.useRealTimers();
    rerender(
      <SkillsControlCenter sessionId="session-1" active view="skills" />,
    );
    await screen.findByRole("heading", { name: "Runtime Status" });
    await act(async () => {
      resolve([]);
      await Promise.resolve();
    });
    expect(
      screen.getByRole("heading", { name: "Runtime Status" }),
    ).toBeTruthy();
    expect(getSkills).toHaveBeenCalledTimes(2);
  });

  it("resets selection and arguments when Runtime session identity changes", async () => {
    const { rerender } = render(
      <SkillsControlCenter sessionId="session-1" active view="skills" />,
    );
    await screen.findByRole("heading", { name: "Runtime Status" });
    fireEvent.click(screen.getByRole("button", { name: /read\s*只读/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "Skill JSON 参数" }), {
      target: { value: '{"old":true}' },
    });
    rerender(
      <SkillsControlCenter sessionId="session-2" active view="skills" />,
    );
    await screen.findByRole("heading", { name: "Runtime Status" });
    expect(
      screen.queryByRole("textbox", { name: "Skill JSON 参数" }),
    ).toBeNull();
    expect(getSkillRuns).toHaveBeenLastCalledWith("session-2");
  });
});
