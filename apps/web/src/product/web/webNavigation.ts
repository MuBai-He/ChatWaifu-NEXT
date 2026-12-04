import { useSyncExternalStore } from "react";

function subscribe(notify: () => void) {
  window.addEventListener("popstate", notify);
  return () => window.removeEventListener("popstate", notify);
}

export function useWebAddress() {
  return useSyncExternalStore(
    subscribe,
    () => location.pathname + location.search + location.hash,
  );
}

export function navigateWeb(href: string) {
  if (href !== location.pathname + location.search + location.hash) {
    history.pushState(null, "", href);
  }
  window.dispatchEvent(new PopStateEvent("popstate"));
}
