import type { ReactNode } from "react";
import { AgentSettingsSection } from "../agent-settings/AgentSettingsSection";
import type { CommonSettingsContext } from "./SettingsRuntimeContext";

export function DailyPanels({
  selected,
  visited,
  active,
  context,
  records,
  openAccounts,
}: {
  selected: string;
  visited: ReadonlySet<string>;
  active: boolean;
  context: CommonSettingsContext;
  records: ReactNode;
  openAccounts: () => void;
}) {
  return (
    <>
      {visited.has("work-records") && (
        <div hidden={selected !== "work-records"}>{records}</div>
      )}
      {visited.has("work-agenda") && (
        <div hidden={selected !== "work-agenda"}>
          <button
            className="settings-return"
            type="button"
            onClick={openAccounts}
          >
            日历账户、默认写入目标与提醒设备
          </button>
        </div>
      )}
      {visited.has("work-tasks") && (
        <div hidden={selected !== "work-tasks"}>
          <AgentSettingsSection
            view="tasks"
            context={context}
            active={active && selected === "work-tasks"}
          />
        </div>
      )}
    </>
  );
}
