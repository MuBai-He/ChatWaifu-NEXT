// The paired launcher marks its own browser session. Other loopback tabs stay independent.
export function startKioskReload() {
  const receipt = "chatwaifu.rk-display.reload";
  let ack: string | null;
  try {
    if (sessionStorage.getItem("chatwaifu.rk-display.kiosk") !== "1") return;
    ack = sessionStorage.getItem(receipt);
  } catch {
    return;
  }
  const page = crypto.randomUUID();
  let leaving = false;
  window.addEventListener(
    "pagehide",
    () => {
      leaving = true;
    },
    { once: true },
  );
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) location.reload();
  });

  async function heartbeat() {
    if (leaving) return;
    try {
      const response = await fetch("/display/v1/client", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CW2-Kiosk": "1" },
        body: JSON.stringify({ page, ack }),
        cache: "no-store",
        signal: AbortSignal.timeout(3500),
      });
      if (response.ok && !leaving) {
        const data: unknown = await response.json();
        if (!data || typeof data !== "object" || !("reload" in data))
          throw new Error("Invalid kiosk response");
        if (typeof data.reload === "string") {
          sessionStorage.setItem(receipt, data.reload);
          location.reload();
          return;
        }
        if (ack) {
          sessionStorage.removeItem(receipt);
          ack = null;
        }
      }
    } catch {
      // The private board service may restart independently of the page.
    }
    if (!leaving) window.setTimeout(heartbeat, 2000);
  }
  void heartbeat();
}
