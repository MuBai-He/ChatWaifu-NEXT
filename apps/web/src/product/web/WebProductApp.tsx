import { lazy, Suspense, useRef, useState, type MouseEvent } from "react";
import { ConversationScopeGate } from "../../features/chat/ConversationScopeGate";
import type { HomeRequest } from "../../features/settings/HomeRequest";
import { AvatarLabPage } from "../../features/avatar-lab/AvatarLabPage";
import {
  ChatDemoPage,
  type LiveChatReset,
} from "../../features/chat/ChatDemoPage";
import { resolveWebSurface, type WebSurface } from "./webSurface";
import { navigateWeb, useWebAddress } from "./webNavigation";

import { RuntimeConnectionGate } from "../../features/connection/RuntimeConnectionGate";
import { LocalWakeFeedback } from "./LocalWakeFeedback";

export function ConnectedProduct({
  surface,
  localWakeFeedback,
  musicModeAvailable = false,
}: {
  surface: WebSurface;
  localWakeFeedback: boolean;
  musicModeAvailable?: boolean;
}) {
  return (
    <RuntimeConnectionGate showSwitch={false}>
      <WebProductApp
        surface={surface}
        musicModeAvailable={musicModeAvailable}
      />
      {localWakeFeedback ? <LocalWakeFeedback /> : null}
    </RuntimeConnectionGate>
  );
}

const WebSettingsPage = lazy(() =>
  import("../../features/settings/WebSettingsPage").then((m) => ({
    default: m.WebSettingsPage,
  })),
);
const KnowledgePage = lazy(() =>
  import("../../features/knowledge/KnowledgePage").then((m) => ({
    default: m.KnowledgePage,
  })),
);

function followInternalLink(event: MouseEvent) {
  if (
    event.defaultPrevented ||
    event.button !== 0 ||
    event.metaKey ||
    event.ctrlKey ||
    event.shiftKey ||
    event.altKey
  )
    return;
  const link = (event.target as Element).closest<HTMLAnchorElement>("a[href]");
  if (!link || link.target || link.download || link.origin !== location.origin)
    return;
  if (!(
    link.pathname === "/" ||
    link.pathname === "/knowledge" ||
    link.pathname === "/work" ||
    link.pathname === "/home" ||
    link.pathname === "/settings" ||
    link.pathname.startsWith("/settings/")
  ))
    return;
  event.preventDefault();
  navigateWeb(link.pathname + link.search + link.hash);
}

export function WebProductApp({
  surface,
  musicModeAvailable = false,
}: {
  surface?: WebSurface;
  musicModeAvailable?: boolean;
}) {
  const address = useWebAddress();
  const url = new URL(address, location.origin);
  const current = resolveWebSurface(url.pathname);
  if (current === "avatar-lab" || surface === "avatar-lab")
    return <AvatarLabPage />;
  if (current === "knowledge" && url.searchParams.get("embedded") === "1")
    return (
      <Suspense>
        <KnowledgePage />
      </Suspense>
    );
  return (
    <ConversationScopeGate showSwitch={false}>
      <Workspace address={address} musicModeAvailable={musicModeAvailable} />
    </ConversationScopeGate>
  );
}

function Workspace({
  address,
  musicModeAvailable,
}: {
  address: string;
  musicModeAvailable: boolean;
}) {
  const url = new URL(address, location.origin);
  const surface = resolveWebSurface(url.pathname);
  const chat = surface === "application";
  const settings = !chat;
  const [visitedChat, setVisitedChat] = useState(chat);
  const [visitedSettings, setVisitedSettings] = useState(settings);
  const chatReset = useRef<LiveChatReset | null>(null);
  const [inCall, setInCall] = useState(false);
  const [homeRequest, setHomeRequest] = useState<HomeRequest | null>(null);
  if (chat && !visitedChat) setVisitedChat(true);
  if (settings && !visitedSettings) setVisitedSettings(true);
  return (
    <div onClick={followInternalLink}>
      {visitedChat && (
        <div hidden={!chat} inert={!chat}>
          <ChatDemoPage
            homeRequest={homeRequest}
            clearHomeRequest={(req) =>
              setHomeRequest((current) => (current === req ? null : current))
            }
            resetRef={chatReset}
            active={chat}
            musicModeAvailable={musicModeAvailable}
            quickSetting={chat ? url.searchParams.get("quick") : null}
            onCallChange={setInCall}
            onOpenVoiceSettings={() => navigateWeb("/settings/voice")}
          />
        </div>
      )}
      {visitedSettings && (
        <div hidden={!settings} inert={!settings}>
          <Suspense fallback={<main role="status">正在打开设置…</main>}>
            <WebSettingsPage
              onAskHome={(req) => {
                setHomeRequest(req);
                navigateWeb("/");
                return Promise.resolve();
              }}
              chatReset={chatReset}
              active={settings}
              address={address}
              inCall={inCall}
            />
          </Suspense>
        </div>
      )}
    </div>
  );
}
