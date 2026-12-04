import { createContext } from "react";
import type { effectiveChannelPresentation } from "./channelPresentationDefaults";

export type ChannelCadenceDraft = {
  revision: number;
  draft: ReturnType<typeof effectiveChannelPresentation>;
  numbers: Record<string, string>;
  name: string;
  timeout: string;
};
export const ChannelCadenceDrafts = createContext<
  Map<string, ChannelCadenceDraft> | undefined
>(undefined);
