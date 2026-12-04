import { useRef } from "react";
import { SettingsGroup } from "./SettingsPrimitives";

export function CalendarTargets({ ready }: { ready: boolean }) {
  const picker = useRef<HTMLDivElement>(null);
  function open(provider: "google" | "apple") {
    const surface = picker.current?.closest(".personal-assistant-settings");
    const panel = surface?.querySelector<HTMLElement>(
      '[data-calendar-provider="' + provider + '"]',
    );
    if (!panel) return;
    if (panel instanceof HTMLDetailsElement) panel.open = true;
    if (provider === "apple")
      panel
        .querySelector<HTMLButtonElement>('[aria-controls="organizer-apple"]')
        ?.click();
    requestAnimationFrame(() => {
      const controls = panel.querySelectorAll<HTMLElement>(
        "[data-default-destination],select,button,summary",
      );
      const target =
        [...controls].find(
          (c) =>
            c.hasAttribute("data-default-destination") &&
            !c.matches(":disabled") &&
            c.getClientRects().length,
        ) ??
        [...controls].find(
          (c) => !c.matches(":disabled") && c.getClientRects().length,
        ) ??
        panel;
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: "nearest" });
    });
  }
  return (
    <div ref={picker} tabIndex={-1} data-settings-target="calendar-target">
      <SettingsGroup
        title="默认写入目标"
        description="选择来源后，可将有写入权限的日历或待办列表设为默认。尚无来源时先连接账号或配对设备。"
      >
        <nav aria-label="选择日历来源" className="daily-nav">
          <button
            type="button"
            disabled={!ready}
            onClick={() => open("google")}
          >
            Google 账户与列表
          </button>
          <button type="button" disabled={!ready} onClick={() => open("apple")}>
            Apple 设备与来源
          </button>
        </nav>
      </SettingsGroup>
    </div>
  );
}
