import { useState, useRef } from "react";
import { ProductIcon } from "../../components/ProductIcon";
import { DataClearConfirmationDialog } from "./DataClearConfirmationDialog";
import { SettingsGroup } from "./SettingsPrimitives";
import type { CommonSettingsContext } from "./SettingsRuntimeContext";

export function ConversationDataSection({
  context,
  active = true,
}: {
  context: CommonSettingsContext;
  active?: boolean;
}) {
  const { data } = context;
  const [confirmFor, setConfirmFor] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const [notice, setNotice] = useState("");
  const lock = useRef(false);
  const [wasActive, setWasActive] = useState(active);
  if (wasActive !== active) {
    setWasActive(active);
    if (!active) setConfirmFor(null);
  }
  const confirm = async () => {
    if (lock.current || !confirmFor || confirmFor !== data.sessionId)
      return false;
    lock.current = true;
    setRunning(true);
    setNotice("");
    try {
      const ok = await context.resetConversationAndMemory();
      setNotice(
        ok
          ? "当前对话、记忆和生成语音已清除。"
          : "清除未完成，请检查连接后重试。",
      );
      return ok;
    } catch {
      setNotice("清除结果未确认，请重新读取当前对话后核对。");
      return false;
    } finally {
      lock.current = false;
      setRunning(false);
    }
  };
  return (
    <>
      <SettingsGroup
        title="当前对话数据"
        description="数据保存在当前连接的 Runtime，清理前请核对范围"
      >
        <div
          data-settings-target="conversation-data"
          tabIndex={-1}
          className="settings-action-row desktop-settings-danger-row"
        >
          <div>
            <strong>重置对话与记忆</strong>
            <small>清空当前对话、明确记忆和已生成语音，操作无法撤销。</small>
          </div>
          <button
            type="button"
            disabled={!data.sessionId || running || data.resetting}
            onClick={(event) => {
              event.currentTarget.focus();
              setConfirmFor(data.sessionId);
              setNotice("");
            }}
          >
            <ProductIcon name="trash" />
            {data.resetting ? "正在清除…" : "清除当前数据"}
          </button>
        </div>
      </SettingsGroup>

      {active && confirmFor && confirmFor === data.sessionId && (
        <DataClearConfirmationDialog
          open
          busy={running || data.resetting}
          onCancel={() => setConfirmFor(null)}
          failure={notice}
          onConfirm={confirm}
        />
      )}
      {notice && <p role="status">{notice}</p>}
    </>
  );
}
