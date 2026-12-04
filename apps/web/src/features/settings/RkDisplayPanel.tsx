import { useEffect, useRef, useState } from "react";
import { z } from "zod";
import {
  readRuntimeRequestContext,
  type RuntimeRequestContext,
} from "../chat/runtimeEndpoint";
import {
  requestRuntime,
  RuntimeRequestError,
} from "../chat/runtime-client/http";
import {
  SettingsGroup,
  SettingsToggle,
  SettingsStatus,
} from "./SettingsPrimitives";
import { useSettingsOperation } from "./useSettingsOperation";

const path = "/v1/devices/rk-display";
const schema = z.object({
  autostart: z.boolean(),
  running: z.boolean(),
  online: z.boolean(),
});
type DeviceState = z.infer<typeof schema>;

export function RkDisplayPanel() {
  const [state, setState] = useState<DeviceState>();
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const scope = useRef<{
    expectedContext: RuntimeRequestContext;
    signal: AbortSignal;
  } | null>(null);
  const { busy, run, notice } = useSettingsOperation<"autostart" | "reload">();

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    void (async () => {
      try {
        const expectedContext = await readRuntimeRequestContext();
        const value = await requestRuntime(path, schema, {
          signal,
          expectedContext,
        });
        if (!signal.aborted) {
          scope.current = { expectedContext, signal };
          setState(value);
          setError("");
        }
      } catch (reason) {
        if (!signal.aborted) {
          setState(undefined);
          setError(
            reason instanceof RuntimeRequestError && reason.status === 404
              ? ""
              : "无法读取板端状态",
          );
        }
      }
    })();
    return () => {
      controller.abort();
      scope.current = null;
    };
  }, [attempt]);

  async function apply(action: "autostart" | "reload", enabled?: boolean) {
    const current = scope.current;
    if (!current || current.signal.aborted) return;
    const reload = action === "reload";
    await run(
      action,
      async () => {
        const value = await requestRuntime(path + "/" + action, schema, {
          ...current,
          method: reload ? "POST" : "PUT",
          body: reload ? undefined : JSON.stringify({ enabled }),
          timeoutMs: 26000,
        });
        if (!current.signal.aborted) setState(value);
      },
      {
        pending: reload ? "等待电视重新载入页面…" : "正在更新板端自启设置…",
        success: reload
          ? "电视已重新载入桌宠页面。"
          : enabled
            ? "板端自启已开启。"
            : "板端自启已关闭。",
        error: "板端未确认操作结果。",
      },
      () => !current.signal.aborted,
    );
  }

  if (!state && !error) return null;
  return (
    <SettingsGroup
      title="RK3588 电视桌宠"
      description={
        state?.online
          ? "电视页面在线"
          : state?.running
            ? "桌宠服务已启动，等待页面连接"
            : state
              ? "桌宠服务已停止"
              : error
      }
    >
      {state && (
        <>
          <SettingsToggle
            label="登录后自启"
            description="板子进入图形桌面后，自动打开全屏桌宠。"
            checked={state.autostart}
            disabled={busy !== null}
            onChange={(enabled) => apply("autostart", enabled)}
          />
          <div className="settings-action-row">
            <div>
              <strong>重新载入电视页面</strong>
              <small>
                读取最新页面和已保存设置，当前页面未保存的输入会丢失。
              </small>
            </div>
            <button
              type="button"
              disabled={busy !== null || !state.online}
              onClick={() => void apply("reload")}
            >
              热重载
            </button>
          </div>
        </>
      )}
      <SettingsStatus notice={notice} className="settings-status" />
      {(!state?.online || notice?.tone === "error") && (
        <div>
          <button
            type="button"
            disabled={busy !== null}
            onClick={() => setAttempt((n) => n + 1)}
          >
            重新读取状态
          </button>
        </div>
      )}
    </SettingsGroup>
  );
}
