export type WebSurface =
  | "application"
  | "avatar-lab"
  | "channels-settings"
  | "agent-settings"
  | "work"
  | "home"
  | "knowledge"
  | "settings";

export function resolveWebSurface(pathname: string): WebSurface {
  if (pathname === "/work") return "work";
  if (pathname === "/home") return "home";
  if (pathname === "/knowledge") return "knowledge";
  if (pathname === "/settings/agent") return "agent-settings";
  if (pathname === "/settings/channels") return "channels-settings";
  if (
    pathname === "/settings" ||
    /^\/settings\/(models|voice|extensions|memory|knowledge|personal-assistant|home-assistant|connection|data)$/.test(
      pathname,
    )
  )
    return "settings";
  return pathname === "/avatar-lab" ? "avatar-lab" : "application";
}
