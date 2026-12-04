import { useEffect, type RefObject } from "react";
import type { SettingsSearchRequest } from "./settingsRegistry";

// Some controls appear only after the owning panel has read the current account.
export function useSettingFocus(
  root: RefObject<HTMLElement | null>,
  request?: SettingsSearchRequest,
) {
  useEffect(() => {
    const container = root.current;
    const target = request?.target;
    if (!container || !target || target === "home" || target === "records")
      return;
    function focus() {
      const node = container?.querySelector<HTMLElement>(
        `[data-settings-target="${target}"]`,
      );
      if (!node || node.matches(":disabled") || node.closest("[hidden]"))
        return false;
      for (
        let parent = node.parentElement;
        parent && container?.contains(parent);
        parent = parent.parentElement
      ) {
        if (parent instanceof HTMLDetailsElement) parent.open = true;
      }
      if (node instanceof HTMLDetailsElement) node.open = true;
      const control =
        node instanceof HTMLDetailsElement
          ? node.querySelector("summary")
          : node;
      control?.focus({ preventScroll: true });
      node.scrollIntoView?.({ block: "nearest" });
      return true;
    }
    if (focus()) return;
    const observer = new MutationObserver(() => {
      if (focus()) observer.disconnect();
    });
    observer.observe(container, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["hidden", "data-settings-target", "disabled"],
    });
    return () => observer.disconnect();
  }, [root, request]);
}
